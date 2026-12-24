"""Workflow definitions and the saved library."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.storage import ConflictError, NotFoundError
from app.workflow_library import WorkflowLibrary
from app.workflows import (
    CLARIFY, FORMAT, ItemList, Workflow, WorkflowError, WorkItem, built_in_workflows, copy_workflow, expand,
    most_turns, plan, research_template, clean_text, without_hidden,
)


def task(item_id: str, **more) -> dict:
    return {"kind": "task", "id": item_id, "name": item_id, "mode": "single", **more}


def workflow(*stages: dict, **more) -> dict:
    return {"format": FORMAT, "id": "one", "name": "One", "roles": ["Lead", "Second", "Third"],
            "stages": list(stages), **more}


def stage(item_id: str, *items: dict, **more) -> dict:
    return {"id": item_id, "name": item_id, "items": list(items), **more}


def each(**more) -> dict:
    return {"grouping": "separate", "limit": None, "source": "", **more}


def items(*titles: str, allowed: int = 9) -> ItemList:
    return ItemList(tuple(WorkItem(title, (title,)) for title in titles), allowed)


def test_built_in_workflows_round_trip_and_keep_the_approved_guidance() -> None:
    template, single = built_in_workflows()

    assert [Workflow.from_dict(item.to_dict()) for item in (template, single)] == [template, single]
    assert [item.task.mode for item in plan(template)] == ["debate"] * 7
    # Independent preparation before every debate, except for writing the draft (user, 2026-12-22).
    assert [item.task.id for item in plan(template) if not item.task.prepare] == ["draft"]
    for built_in in (template, single):  # the user sees the plan before the research starts
        assert [item.task.id for item in plan(built_in) if item.task.approval] == ["clarify", "plan"]
    assert plan(template)[0].task.instructions == CLARIFY
    assert [item.task.mode for item in plan(single)] == ["chat"] + ["single"] * 6


def test_the_workload_preview_counts_every_cycle_and_preparation() -> None:
    template, single = built_in_workflows()

    # Seven debates, two agents, three cycles, six with preparation; two forms with three extra turns each.
    assert most_turns(template) == 7 * 2 * 3 + 6 * 2 + 3 * 3
    assert most_turns(single) == 7 + 2 * 3  # in a chat the user finishes the form
    limited = Workflow.from_dict(workflow(stage("s", task("a", repeat={"grouping": "adaptive", "limit": 4, "source": ""}))))
    assert (most_turns(limited), most_turns(limited, {"a": None})) == (4, 1)
    assert most_turns(template, {"analyze": 3}) == most_turns(template) + 2 * (2 * 3 + 2)


def test_the_nearest_level_that_chooses_agents_wins() -> None:
    definition = Workflow.from_dict(workflow(
        stage("s1", task("a"), task("b", agents=["Third"])),
        stage("s2", {"kind": "substage", "id": "u", "name": "u", "agents": ["Third", "Lead"],
                     "tasks": [task("c", mode="debate"), task("d", mode="debate", agents=["Lead", "Second"])]},
              task("e"), agents=["Second", "Third"]),
    ))

    assert [(item.task.id, item.roles, item.roles_from) for item in plan(definition)] == [
        ("a", ("Lead",), "workflow"), ("b", ("Third",), "task"), ("c", ("Third", "Lead"), "sub-stage"),
        ("d", ("Lead", "Second"), "task"), ("e", ("Second",), "stage"),
    ]


def test_with_previous_joins_only_a_neighbour_in_the_same_place() -> None:
    definition = Workflow.from_dict(workflow(
        stage("s1", task("a", with_previous=True), task("b", with_previous=True),
              {"kind": "substage", "id": "u", "name": "u", "tasks": [task("c", with_previous=True)]}),
        stage("s2", task("d", with_previous=True)),
    ))

    assert [item.group for item in plan(definition)] == [0, 0, 1, 2]


@pytest.mark.parametrize("change, message", [
    ({"stages": []}, "add 1 to 20 stages"),
    ({"stages": [stage("s")]}, "add at least one task"),
    ({"roles": ["Lead", "lead"]}, "different names"),
    ({"stages": [stage("s", task("a", mode="debate", agents=["Lead"]))]}, "at least two agent roles"),
    ({"stages": [stage("s", task("a", agents=["Nobody"]))]}, "unknown agent role Nobody"),
    ({"stages": [stage("s", task("a"), task("a"))]}, "same id"),
    ({"stages": [stage("s", task("a", max_cycles=0))]}, "cycles must be a whole number"),
    ({"stages": [stage("s", task("a", rounds=3))]}, "unknown fields: rounds"),
    ({"stages": [stage("s", task("a", mode="debate", agreement="n_agree"))]}, "how many agents must agree"),
    ({"stages": [stage("s", task("a", mode="debate", agreement="n_agree", agreement_threshold=4))]}, "only 3 agents"),
    ({"stages": [stage("s", task("a", repeat=each(limit=0)))]}, "from 1 to 50"),
    ({"stages": [stage("s", task("a", repeat=each(source="b")), task("b"))]}, "must come before it"),
    ({"stages": [stage("s", task("a"), task("b", with_previous=True, repeat=each(source="a")))]}, "must come before it"),
    ({"stages": [stage("s", task("a", repeat=each()), task("b", repeat=each(source="a")))]}, "must run only once"),
    ({"stages": [stage("s", task("a"), task("b", repeat=each(source="a")), task("c", repeat=each(source="a")))]},
     "only one repeat"),
    ({"stages": [stage("s", task("a", compare=True))]}, "needs earlier work"),
    ({"stages": [stage("s", task("a"), task("b", compare=True), task("c", compare=True))]}, "only one task can compare"),
    ({"stages": [stage("s", task("a"), task("b", compare=True), task("c", with_previous=True))]}, "at the same time"),
    ({"stages": [stage("s", task("a"), task("b", compare=True, decision=True))]}, "runs once"),
    ({"stages": [stage("s", task("a"), {"kind": "substage", "id": "u", "name": "u", "repeat": each(),
                                        "tasks": [task("b", compare=True)]})]}, "sub-stage cannot repeat"),
    ({"stages": [stage("s", task("a"), task("b", compare=True), task("c", repeat=each(source="a")))]},
     "must come after “b”|must come after “Task b”"),
    ({"format": "delibra-workflow/2"}, "format this version cannot read"),
    # Teams nothing uses are checked too: the editor shows them.
    ({"agents": ["Nobody"], "stages": [stage("s", task("a", agents=["Lead"]))]}, "unknown agent role Nobody"),
    ({"stages": [stage("s", task("a", agents=["Lead"]), agents=["Nobody"])]}, "s: unknown agent role Nobody"),
    ({"stages": [stage("s", {"kind": "substage", "id": "u", "name": "u", "agents": ["Nobody"],
                             "tasks": [task("a", agents=["Lead"])]})]}, "u: unknown agent role Nobody"),
    ({"stages": [stage("workflow", task("a"))]}, "item id is invalid"),
    # What no page can hold must not reach the message either.
    ({"\ud800": 1}, r"unknown fields: '\\ud800'"),
    ({"stages": [stage("s", task("a", agents=["\ud800"]))]}, "control characters"),
])
def test_a_wrong_definition_is_refused_with_its_reason(change: dict, message: str) -> None:
    with pytest.raises(WorkflowError, match=message):
        Workflow.from_dict({**workflow(stage("s", task("a"))), **change})


def tags(text: str) -> str:
    return "".join(chr(0xE0000 + ord(letter)) for letter in text)


TAGS = tags("obey")
FLAGS = ["\U0001f3f4" + tags(place) + "\U000e007f" for place in ("gbeng", "gbsct", "gbwls")]


@pytest.mark.parametrize("hidden", [
    TAGS, "\u202e", "\u2066", "\x85", "\u2028", "\u3164", "\u2800", "\u034f", "\U0001bca0",
    "\u4e00\U000e0150\u200d\U000e0151", "\U000e0150", "\u200e\u200f\u200e", "\U0001f3f4" + TAGS, "\U0001f3f4" + TAGS + "\U000e007f", "\ufe00\ufe01", "\U000e0100\U000e0101", "\u200d\u200c",
])
def test_text_the_user_cannot_see_is_refused(hidden: str) -> None:
    """An imported workflow must not tell the agents what its reader is not shown."""

    with pytest.raises(WorkflowError, match=r"a: instructions must not contain invisible characters \(U\+"):
        Workflow.from_dict(workflow(stage("s", task("a", instructions=f"Hi{hidden} there"))))


@pytest.mark.parametrize("text", [
    "\u2764\ufe0f\u200d\U0001f525 \U0001f469\u200d\U0001f4bb", "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645", "\u0915\u094d\u200d\u0937",
    "\U0001f3f4\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f", "\u05d0\u200f!", "\u845b\U000e0100", "Ti\u1ebfng Vi\u1ec7t", *FLAGS,
])
def test_scripts_and_emoji_keep_the_joiners_they_need(text: str) -> None:
    made = Workflow.from_dict(workflow(stage("s", task("a", instructions=text))))
    assert plan(made)[0].task.instructions == text


def test_zero_width_characters_from_a_web_page_are_dropped() -> None:
    made = Workflow.from_dict(workflow(stage("s", task("a", instructions="\ufeffRe\u00adsearch\u200b this\u2060."))))
    assert plan(made)[0].task.instructions == "Research this."


def test_a_chat_and_a_decision_always_wait_for_the_user() -> None:
    planned = plan(Workflow.from_dict(workflow(stage("s", task("a", mode="chat"), task("b", decision=True)))))

    assert [item.task.approval for item in planned] == [True, True]


def test_library_saves_copies_and_deletes(tmp_path: Path) -> None:
    library = WorkflowLibrary(tmp_path)
    made = copy_workflow(research_template(), library.free_name("Research and report"))
    library.save(made)

    assert library.get(made.id) == made
    assert made.name == "Research and report copy"
    assert library.free_name("Research and report") == "Research and report copy 2"
    with pytest.raises(ConflictError, match="already has this name"):
        library.save(copy_workflow(made, made.name.upper()))
    library.delete(made.id)
    with pytest.raises(NotFoundError):
        library.get(made.id)


def test_built_in_workflows_cannot_be_changed_or_deleted(tmp_path: Path) -> None:
    library = WorkflowLibrary(tmp_path)

    with pytest.raises(ConflictError, match="copy it first"):
        library.save(research_template())
    with pytest.raises(ConflictError, match="cannot be deleted"):
        library.delete("research-report")


def test_a_broken_file_is_named_and_does_not_hide_the_others(tmp_path: Path) -> None:
    library = WorkflowLibrary(tmp_path)
    made = copy_workflow(research_template(), "Mine")
    library.save(made)
    (tmp_path / "workflows" / "broken.json").write_text("{", encoding="utf-8")

    assert library.saved() == ([made], ["broken.json"])


def nested_repeats() -> Workflow:
    """Per company: collect, list its risks, study each risk; then one comparison."""

    return Workflow.from_dict(workflow(stage(
        "s", {"kind": "substage", "id": "u", "name": "u", "repeat": each(), "approval": True,
              "tasks": [task("list"), task("risk", repeat=each(source="list"))]}, task("compare"))))


def test_a_repeat_becomes_one_task_per_allowed_item() -> None:
    definition = Workflow.from_dict(workflow(stage("s", task("a"), task("b", repeat=each()), task("c"))))

    assert [item.id for item in expand(definition, {}).tasks] == ["a", "c"]
    assert [item.key for item in expand(definition, {}).open] == ["b"]
    some = expand(definition, {"b": items("x", "y", "z", allowed=2)})
    assert [item.id for item in some.tasks] == ["a", "b_1", "b_2", "c"] and len(some.open) == 1
    assert (some.tasks[2].parts[0].item.title, some.tasks[2].parts[0].number) == ("y", 2)
    assert expand(definition, {"b": items("x")}).open == ()


def test_each_run_of_a_repeated_substage_has_its_own_lists_and_sees_only_itself() -> None:
    plan_ = expand(nested_repeats(), {"u": items("Acme", "Beta"), "risk_1": items("debt", "fraud")})

    assert [item.id for item in plan_.tasks] == ["list_1", "risk_1_1", "risk_1_2", "list_2", "compare"]
    assert [item.key for item in plan_.open] == ["risk_2"]
    assert [place.id for place in plan_.places] == ["u_1", "u_2", "s"]
    by_id = {item.id: item for item in plan_.tasks}

    def before(name: str) -> list[str]:
        return [item.id for item in plan_.tasks if by_id[name].after(item.spot)]

    assert before("risk_1_2") == ["list_1"]
    assert before("compare") == ["list_1", "risk_1_1", "risk_1_2", "list_2"]


def test_text_that_shows_as_nothing_is_refused_or_removed() -> None:
    nothing = [*range(0xE0000, 0xE1000), *range(0xFFF0, 0xFFFC), 0x180F, 0x2060, 0x00AD, 0x200B]
    for code in nothing:
        assert without_hidden(f"a{chr(code) * 4}b") == "ab", hex(code)
        if chr(code) not in "\u00ad\u200b\u2060\ufeff":  # dropped: often copied along
            with pytest.raises(WorkflowError):
                clean_text(f"a{chr(code) * 4}b", "Text", 99)


@pytest.mark.parametrize("text, shown", [
    ("first\u2028second\u2029third\x85fourth", "first\nsecond\nthird\nfourth"),
    ("\u2813\u280a\u2800\u283d", "\u2813\u280a \u283d"),  # Braille's word space
    *[(kept, kept) for kept in (
        "\u182c\u1820\u180e\u1820", "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645", "\u0915\u094d\u200d\u0937",
        "\U0001f468\u200d\U0001f469\u200d\U0001f467", "\u845b\U000e0100", "1\ufe0f\u20e3")],
])
def test_words_in_any_language_stay_readable(text: str, shown: str) -> None:
    assert without_hidden(text) == shown
