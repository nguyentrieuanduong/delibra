"""Workflow definitions and the saved library."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.storage import ConflictError, NotFoundError
from app.workflow_library import WorkflowLibrary
from app.workflows import (
    CLARIFY, FORMAT, Workflow, WorkflowError, built_in_workflows, copy_workflow, most_turns, plan, research_template,
)


def task(item_id: str, **more) -> dict:
    return {"kind": "task", "id": item_id, "name": item_id, "mode": "single", **more}


def workflow(*stages: dict, **more) -> dict:
    return {"format": FORMAT, "id": "one", "name": "One", "roles": ["Lead", "Second", "Third"],
            "stages": list(stages), **more}


def stage(item_id: str, *items: dict, **more) -> dict:
    return {"id": item_id, "name": item_id, "items": list(items), **more}


def test_built_in_workflows_round_trip_and_keep_the_approved_guidance() -> None:
    template, single = built_in_workflows()

    assert [Workflow.from_dict(item.to_dict()) for item in (template, single)] == [template, single]
    assert [item.task.mode for item in plan(template)] == ["debate"] * 7
    # Independent preparation before every debate, except for writing the draft (user, 2026-12-22).
    assert [item.task.id for item in plan(template) if not item.task.prepare] == ["draft"]
    for built_in in (template, single):  # the user sees the plan before the research starts
        assert [item.task.id for item in plan(built_in) if item.task.approval] == ["clarify", "plan", "evaluate"]
    assert plan(template)[0].task.instructions == CLARIFY
    assert [item.task.mode for item in plan(single)] == ["chat"] + ["single"] * 6


def test_the_workload_preview_counts_every_cycle_and_preparation() -> None:
    template, single = built_in_workflows()

    assert most_turns(template) == 7 * 2 * 3 + 6 * 2  # seven debates, two agents, three cycles, six with preparation
    assert most_turns(single) == 7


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
    ({"stages": [stage("s", task("a", repeat=3))]}, "unknown fields: repeat"),
    ({"stages": [stage("s", task("a", mode="debate", agreement="n_agree"))]}, "how many agents must agree"),
    ({"stages": [stage("s", task("a", mode="debate", agreement="n_agree", agreement_threshold=4))]}, "only 3 agents"),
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
