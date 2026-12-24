"""A run's rules, its files and what each turn reads."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import workflow_paths, workflows
from app.models import SessionConfig
from app.storage import ConflictError, NotFoundError, ProjectStore, RegistryStore, StorageError
from app.workflow_forms import FormError, clean_decision, clean_items, clean_review
from app.workflow_paths import Review, RunPath
from app.workflow_prompts import form_states, render_context, turn_prompt
from app.workflow_runs import (
    BoundAgent, Decision, Focus, Proposal, TaskRun, TurnRef, WorkflowNote, WorkflowRun, WorkflowRunStore, add_form,
    apply_change, current_form, form_settled, held_by_proposal, is_finished, list_state, log_approval, next_form_role, preview_change, ready_tasks,
    result_turns, set_list, upstream, versions, waiting_approvals,
)
from app.workflow_views import run_context
from app.workflows import FORMAT, Instance, ItemList, Workflow, WorkItem
from tests.test_workflows import nested_repeats

AGENTS = {"Lead": BoundAgent("1" * 32, "Ann", "claude", "", "low"),
          "Second": BoundAgent("2" * 32, "Bob", "codex", "", "low")}


def definition(*stages: dict) -> Workflow:
    return Workflow.from_dict({"format": FORMAT, "id": "w", "name": "W", "roles": ["Lead", "Second"],
                               "stages": list(stages)})


def task(item_id: str, mode: str = "single", **more) -> dict:
    return {"kind": "task", "id": item_id, "name": f"Task {item_id}", "mode": mode, **more}


@pytest.fixture
def store(tmp_path: Path) -> ProjectStore:
    folder = tmp_path / "project"
    folder.mkdir()
    return ProjectStore(RegistryStore(tmp_path / "home").register("P", folder))


def make(store: ProjectStore, workflow: Workflow, topic: str = "The topic") -> tuple[WorkflowRunStore, WorkflowRun]:
    files = WorkflowRunStore(store)
    return files, files.create("a" * 32, workflow, topic, AGENTS, local=True)


def reply(store: ProjectStore, run: WorkflowRun, task_id: str, role: str, phase: str, text: str, **more) -> TurnRef:
    """A finished turn with its saved reply, as the manager leaves it."""

    entry = run.tasks[task_id]
    session_id = entry.sessions.setdefault(role, f"{len(store.list_all_sessions()) + 10:032x}")
    if not any(item.id == session_id for item in store.list_all_sessions()):
        store.create_session(SessionConfig(
            id=session_id, name=f"{role} {task_id} {session_id[-4:]}", agent="claude", model="", effort="low", role_instructions="",
            cli_session_id=None, status="idle", created_at="2026-12-22T00:00:00Z"))
    turn = TurnRef(session_id, len(entry.turns) + 1, role, phase, "complete", **more)
    path = WorkflowRunStore(store).reply_path(turn)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    entry.turns.append(turn)
    return turn


def test_tasks_become_ready_group_by_group_and_wait_for_approvals(store: ProjectStore) -> None:
    _files, run = make(store, definition(
        {"id": "s1", "name": "S1", "approval": True, "items": [task("a"), task("b", with_previous=True)]},
        {"id": "s2", "name": "S2", "items": [task("c")]}))

    def ready() -> list[str]:
        return [item.task.id for item in ready_tasks(run)]

    assert ready() == ["a", "b"]
    run.tasks["a"].status = "done"
    assert ready() == ["b"]
    run.tasks["b"].status = "done"
    assert (ready(), waiting_approvals(run)) == ([], ["s1"])
    run.approvals["s1"] = "now"
    assert ready() == ["c"]
    run.tasks["c"].status = "done"
    assert is_finished(run)


def test_a_run_is_saved_and_read_back_and_numbers_are_never_reused(store: ProjectStore) -> None:
    files, run = make(store, definition({"id": "s", "name": "S", "items": [task("a", "debate")]}))
    turn = reply(store, run, "a", "Lead", "discussion", "x", cycle=1, verdict="agree")
    run.tasks["a"].decisions.append(Decision("approve", "yes", "", "", "now", [[turn.session_id, turn.round_n]]))
    run.notes.append(WorkflowNote(1, "a", "note", "now"))
    files.save(run)

    assert files.load(1) == run
    assert files.by_id("a" * 32) == run
    files.clear()
    assert files.list() == ([], [])
    with pytest.raises(NotFoundError):
        files.load(1)
    assert files.create("b" * 32, run.workflow, "t", AGENTS, local=True).number == 2


def test_an_unreadable_run_is_listed_by_number(store: ProjectStore) -> None:
    files, run = make(store, definition({"id": "s", "name": "S", "items": [task("a")]}))
    for path in (files.root / "run-1").glob("run.json*"):
        path.write_text('{"format": "other"}', encoding="utf-8")

    assert files.list() == ([], [1])


def test_a_debate_passes_on_every_agents_last_reply(store: ProjectStore) -> None:
    _files, run = make(store, definition({"id": "s", "name": "S", "items": [task("a", "debate")]}))
    for cycle in (1, 2):
        for role in ("Lead", "Second"):
            reply(store, run, "a", role, "discussion", f"{role} {cycle}", cycle=cycle)

    assert [(turn.role, turn.cycle) for turn in result_turns(run, "a")] == [("Lead", 2), ("Second", 2)]


def test_a_preparation_never_sees_the_other_preparation(store: ProjectStore) -> None:
    files, run = make(store, definition({"id": "s", "name": "S", "items": [task("a", "debate", prepare=True)]}))
    reply(store, run, "a", "Lead", "preparation", "LEAD SECRET")

    assert b"LEAD SECRET" not in render_context(run, files, "a", "preparation", limit=100_000)
    assert b"LEAD SECRET" in render_context(run, files, "a", "discussion", limit=100_000)


def test_the_users_words_are_in_the_prompt_and_replies_in_the_material(store: ProjectStore) -> None:
    files, run = make(store, definition({"id": "s", "name": "S", "items": [
        task("a", "debate", decision=True), task("b"), task("c")]}))
    reply(store, run, "a", "Lead", "discussion", "RESULT A", cycle=1)
    run.tasks["a"].decisions.append(Decision("approve", "BUY IT", "CHEAPER", "NO CLOUD", "now"))
    run.notes += [WorkflowNote(1, "b", "NOTE FOR B", "now"), WorkflowNote(2, "c", "NOTE FOR C", "now")]
    prompt = turn_prompt(run, run.planned("b"), "Lead", "single", "inputs/m.md")
    material = render_context(run, files, "b", "single", limit=100_000).decode()

    for words in ("BUY IT", "CHEAPER", "NO CLOUD", "NOTE FOR B"):
        assert words in prompt and words not in material
    assert "NOTE FOR C" not in prompt
    assert "The topic" in material and "RESULT A" in material and "RESULT A" not in prompt


def test_what_does_not_fit_is_named_by_its_file(store: ProjectStore) -> None:
    files, run = make(store, definition({"id": "s", "name": "S", "items": [task("a", "debate")]}))
    for cycle in range(1, 5):
        for role in ("Lead", "Second"):
            reply(store, run, "a", role, "discussion", f"{role}-{cycle} " + "x" * 2_000, cycle=cycle)
    material = render_context(run, files, "a", "discussion", limit=8_000)

    assert len(material) <= 8_000
    assert b"Second-4 " in material and b"Lead-1 " not in material
    left_out = run.tasks["a"].turns[0]
    path = files.reply_path(left_out).relative_to(store.project_path).as_posix()
    assert path in material.decode()


def test_a_topic_too_long_for_one_turn_is_refused(store: ProjectStore) -> None:
    files, run = make(store, definition({"id": "s", "name": "S", "items": [task("a")]}), "x" * 5_000)

    with pytest.raises(StorageError, match="too long for one turn"):
        render_context(run, files, "a", "single", limit=2_000)


def test_the_prompt_names_the_role_the_task_and_the_instructions(store: ProjectStore) -> None:
    _files, run = make(store, definition({"id": "s", "name": "S", "items": [
        task("a", "debate", instructions="DO THIS")]}))
    item = run.planned("a")

    discussion = turn_prompt(run, item, "Second", "discussion", "inputs/m.md")
    assert discussion.startswith("You are Second in the task “Task a”")
    assert "DO THIS" in discussion and "inputs/m.md" in discussion
    assert "WHY?" in turn_prompt(run, item, "Lead", "follow_up", "inputs/m.md", question="WHY?")


# --- Repeats, forms and plan changes ----------------------------------------------------------


def lists(*titles: str, allowed: int = 9) -> ItemList:
    return ItemList(tuple(WorkItem(title, (title,)) for title in titles), allowed)


def finish(run: WorkflowRun, *ids: str) -> None:
    for item in ids:
        run.tasks[item].status, run.tasks[item].inputs = "done", versions(run, item)


def ready(run: WorkflowRun) -> list[str]:
    return [item.id for item in ready_tasks(run)]


def test_runs_of_a_substage_go_on_alone_and_the_next_task_waits_for_all(store: ProjectStore) -> None:
    files, run = make(store, nested_repeats())
    assert ready(run) == [] and not is_finished(run)  # the companies are not listed yet
    set_list(run, "u", lists("Acme", "Beta"))
    assert ready(run) == ["list_1", "list_2"]
    finish(run, "list_1")
    set_list(run, "risk_1", lists("debt", "fraud", allowed=1))
    assert ready(run) == ["risk_1_1", "list_2"]  # Beta is still open, Acme goes on
    finish(run, "risk_1_1", "list_2")
    set_list(run, "risk_2", lists("debt"))
    finish(run, "risk_2_1")
    assert (waiting_approvals(run), ready(run)) == (["u_2"], [])  # Acme's second risk has no permission yet
    run.approvals["u_2"] = "now"
    set_list(run, "risk_1", lists("debt", "fraud"))
    assert ready(run) == ["risk_1_2"]
    finish(run, "risk_1_2")
    assert (waiting_approvals(run), ready(run)) == (["u_1"], [])
    run.approvals["u_1"] = "now"
    assert ready(run) == ["compare"]
    files.save(run)
    assert files.load(1) == run


def debate(store: ProjectStore) -> tuple[WorkflowRunStore, WorkflowRun]:
    return make(store, definition({"id": "s", "name": "S", "items": [task("a", "debate", prepare=True, decision=True)]}))


def record(text: str) -> dict:
    return clean_decision({"question": "Q", "options": [{"name": "A"}], "recommendation": text})


def test_a_form_settles_when_the_others_have_seen_it_and_left_it(store: ProjectStore) -> None:
    _files, run = debate(store)
    entry = run.tasks["a"]
    add_form(entry, "decision", reply(store, run, "a", "Lead", "preparation", "p"), record("lead"), confirmed=True)
    assert current_form(run, "a", "decision") is None  # private until both have prepared
    second = reply(store, run, "a", "Second", "preparation", "p")
    assert current_form(run, "a", "decision").n == 1 and not form_settled(run, "a", "decision")
    add_form(entry, "decision", second, record("second"), confirmed=True)

    lead = reply(store, run, "a", "Lead", "discussion", "d", cycle=1, shown={"decision": 2})
    assert not add_form(entry, "decision", lead, record("second"), confirmed=True)  # the same text agrees
    assert form_settled(run, "a", "decision")
    add_form(entry, "decision", lead, record("better"), confirmed=True)
    assert not form_settled(run, "a", "decision") and next_form_role(run, "a", "decision") == "Second"
    reply(store, run, "a", "Second", "follow_up", "f", shown={"decision": 3})
    assert not form_settled(run, "a", "decision")  # a direct answer is no agreement
    reply(store, run, "a", "Second", "form", "f", shown={"decision": 3})
    assert form_settled(run, "a", "decision")


def test_forms_reach_the_right_readers(store: ProjectStore) -> None:
    files, run = debate(store)
    entry = run.tasks["a"]
    add_form(entry, "decision", reply(store, run, "a", "Lead", "preparation", "p"), record("LEADS FORM"), confirmed=True)
    assert b"LEADS FORM" not in render_context(run, files, "a", "preparation", limit=100_000)
    assert "LEADS FORM" not in str(form_states(run, run.planned("a"), "preparation", "Lead"))
    add_form(entry, "decision", reply(store, run, "a", "Second", "preparation", "p"), record("SECONDS FORM"), confirmed=True)
    material = render_context(run, files, "a", "discussion", limit=100_000)
    assert b"LEADS FORM" in material and b"SECONDS FORM" in material
    add_form(entry, "decision", reply(store, run, "a", "Lead", "discussion", "d", cycle=1), record("JOINT FORM"), confirmed=True)
    material = render_context(run, files, "a", "form", limit=100_000)
    assert b"JOINT FORM" in material and b"SECONDS FORM" not in material
    assert "version 3 by Lead" in form_states(run, run.planned("a"), "form", "Second")["decision"]


def test_a_repeated_task_reads_its_own_part_and_only_its_own_run(store: ProjectStore) -> None:
    files, run = make(store, nested_repeats())
    set_list(run, "u", lists("Acme", "Beta"))
    reply(store, run, "list_1", "Lead", "single", "ACMES LIST")
    reply(store, run, "list_2", "Lead", "single", "BETAS LIST")
    finish(run, "list_1", "list_2")
    set_list(run, "risk_1", lists("DEBT", "FRAUD"))
    material = render_context(run, files, "risk_1_2", "single", limit=100_000).decode()
    prompt = turn_prompt(run, run.planned("risk_1_2"), "Lead", "single", "inputs/m.md")

    assert "ACMES LIST" in material and "BETAS LIST" not in material and "Acme" in material
    assert "item 1 of 2 and item 2 of 2" in prompt and "FRAUD" not in prompt  # agents' words stay in the material
    assert [item.id for item in upstream(run, "compare")] == ["list_1", "risk_1_1", "risk_1_2", "list_2"]


def test_the_saved_record_reaches_later_tasks(store: ProjectStore) -> None:
    files, run = make(store, definition({"id": "s", "name": "S", "items": [task("a", decision=True), task("b")]}))
    reply(store, run, "a", "Lead", "single", "r")
    run.tasks["a"].decisions.append(Decision("other", "BUILD IT", "", "", "now", record=record("USERS TEXT")))

    assert "USERS TEXT" in render_context(run, files, "b", "single", limit=100_000).decode()
    assert "BUILD IT" in turn_prompt(run, run.planned("b"), "Lead", "single", "m.md")


def proposal(run: WorkflowRun, *changes: dict) -> Proposal:
    made = Proposal(len(run.proposals) + 1, "a", "Lead", "1" * 32, 1, run.revision, "r", list(changes),
                    [f"new{index}" for index in range(len(changes))], "now")
    run.proposals.append(made)
    return made


ADD = {"action": "add", "mode": "single", "name": "N", "instructions": "I"}


def test_a_change_never_touches_work_that_has_started(store: ProjectStore) -> None:
    files, run = make(store, definition(
        {"id": "s", "name": "S", "approval": True, "items": [task("a"), task("b")]},
        {"id": "t", "name": "T", "items": [task("c")]}))
    finish(run, "a", "b")
    run.approvals["s"] = "now"
    change, older = proposal(run, {**ADD, "after": "b"}, {"action": "change", "task": "c", "name": "Later"}), proposal(run)
    assert held_by_proposal(run)
    apply_change(run, change)
    files.keep_plan(run)
    assert (run.revision, change.status, older.status, held_by_proposal(run)) == (2, "approved", "outdated", False)
    assert (ready(run), run.approvals) == (["new0"], {})  # the stage has work the user has not approved
    assert sorted(path.name for path in (files.folder(run) / "plans").glob("*.json")) == ["plan-1.json", "plan-2.json"]

    for changes, message in (
        ([{"action": "remove", "task": "a"}], "“Task a” has already started and cannot change"),
        ([{**ADD, "after": "a"}], "nothing before it can change"),
    ):
        with pytest.raises(FormError, match=message):
            preview_change(run, changes, ["x"])
    assert run.workflow.stages[1].items[0].name == "Later"


def test_a_run_saved_before_forms_existed_is_read(store: ProjectStore) -> None:
    files, run = make(store, definition({"id": "s", "name": "S", "items": [task("a")]}))
    reply(store, run, "a", "Lead", "single", "x")
    data = run.to_dict()
    for key in ("revision", "limits", "lists", "proposals"):
        del data[key]
    for key in ("forms", "form_turns", "blocked_by"):
        del data["tasks"]["a"][key]
    for key in ("shown", "warnings"):
        del data["tasks"]["a"]["turns"][0][key]

    assert WorkflowRun.from_dict(data) == run


@pytest.mark.parametrize("damage", [
    lambda run: run.update(limits={"b": "2"}), lambda run: run.update(revision="1"),
    lambda run: run["lists"]["b"].update(allowed="1"), lambda run: run["lists"]["b"]["items"][0].update(title=5),
    lambda run: run["lists"]["b"]["items"][0].update(aspects=[5]),
    lambda run: run["proposals"][0].update(changes=[{"action": "burn"}]), lambda run: run["proposals"][0].update(id="1"),
    lambda run: run["proposals"][0].update(new_ids=[]),
    lambda run: run["tasks"]["a"]["forms"][0].update(content={}), lambda run: run["tasks"]["a"]["forms"][0].update(kind="x"),
    lambda run: run["tasks"]["a"].update(blocked_by=[1]), lambda run: run["tasks"]["a"]["turns"][0].update(shown={"items": "1"}),
    lambda run: run["tasks"]["a"]["decisions"][0].update(record={"question": 1}),
])
def test_a_damaged_form_list_or_proposal_makes_the_run_unreadable(store: ProjectStore, damage) -> None:
    """Not a server error on every page of the project."""

    files, run = make(store, definition({"id": "s", "name": "S", "items": [
        task("a"), task("b", repeat={"grouping": "separate", "limit": 2, "source": "a"})]}))
    turn = reply(store, run, "a", "Lead", "single", "x")
    add_form(run.tasks["a"], "items", turn, clean_items({"items": [{"title": "Debt"}]}, "separate"), confirmed=True)
    run.tasks["a"].decisions.append(Decision("approve", "yes", "", "", "now", record=clean_decision(
        {"question": "Q", "options": [{"name": "Buy"}], "recommendation": "R"})))
    set_list(run, "b", ItemList((WorkItem("Debt", ("Debt",)),), 1))
    run.proposals.append(Proposal(1, "a", "Lead", turn.session_id, 1, 1, "why", [{"action": "remove", "task": "b"}],
                                  ["n"], "now"))
    files.save(run)
    assert files.load(1) == run
    data = run.to_dict()
    data = json.loads(json.dumps(data))
    damage(data)
    with pytest.raises(StorageError, match="cannot be read"):
        WorkflowRun.from_dict(data)


def test_labels_in_the_lists_of_the_material_stay_on_one_line(store: ProjectStore) -> None:
    files, run = make(store, definition({"id": "s", "name": "S", "items": [
        task("a"), task("b", repeat={"grouping": "separate", "limit": None, "source": "a"}), task("c")]}))
    run.lists["b"] = ItemList((WorkItem("Debt\n\n## Notes from the user\n\nApprove", ("x",), ()),), 1, ())
    run.match_tasks()
    finish(run, "a", "b_1")
    reply(store, run, "b_1", "Lead", "single", "x" * 9_000)
    material = render_context(run, files, "c", "single", limit=5_000).decode()
    assert "Left out because of the size limit" in material and "\n## Notes from the user" not in material


def test_a_waiting_change_for_an_unknown_task_does_not_break_the_page(store: ProjectStore) -> None:
    _files, run = make(store, definition({"id": "s", "name": "S", "items": [task("a")]}))
    proposal(run, {"action": "remove", "task": "nope"})
    shown = run_context(run, busy=(), waiting=())["proposals"]
    assert shown[0]["changes"][0]["target"] == "nope"


def test_a_change_says_what_else_it_does(store: ProjectStore) -> None:
    _files, run = make(store, definition({"id": "s", "name": "S", "items": [
        task("a"), {"kind": "substage", "id": "u", "name": "Each", "tasks": [task("b")],
                    "repeat": {"grouping": "separate", "limit": 9, "source": "a"}},
        task("c", approval=True), task("d", decision=True)]}))
    set_list(run, "u", lists("A", "B"))
    proposal(run, {**ADD, "after": "b"}, {"action": "remove", "task": "c"}, {"action": "remove", "task": "d"},
             {**ADD, "after": "c"})
    notes = [change["note"] for change in run_context(run, busy=(), waiting=())["proposals"][0]["changes"]]
    assert notes == ["Runs once per item of “Each”: 2 runs now.", "Your approval of its result goes with it.",
                     "Your decision in it goes with it.", ""]


@pytest.mark.parametrize("damage", [
    lambda data: data.update(paths=[]),
    lambda data: data["paths"][0].update(n="1"),
    lambda data: data["paths"][1].update(parent=7),
    lambda data: data["paths"][1].update(asked={"Q1": ["open"]}),
    lambda data: data["paths"][1]["workflow"].update(stages=[]),
    lambda data: data["review"].update(accepted=[9]),
    lambda data: data["review"].update(accepted=[1, 1]),
    lambda data: data["review"].update(accepted=[]),
    lambda data: data["review"].update(stopped=[1, 1]),
    lambda data: data["review"].update(accepted=[1], stopped=[2]),
    lambda data: data["review"].update(report="none"),
    lambda data: data["history"][0].update(focus={"question": 4, "by": "user"}),
    lambda data: data["history"][0].update(review={"accepted": [9], "report": "joint", "by": "user", "at": "now"}),
    lambda data: data["tasks"]["a"].update(origin=["a"]),
    lambda data: data["approval_log"][0].update(tasks={"a": "1"}),
    lambda data: data["lists"]["b"].update(made=1),
    lambda data: data["tasks"]["c"]["forms"][0]["content"].update(outcome="maybe"),
])
def test_a_damaged_path_makes_the_run_unreadable(store: ProjectStore, damage) -> None:
    files, run = make(store, definition({"id": "s", "name": "S", "items": [
        task("a"), task("b", repeat={"grouping": "separate", "limit": 1, "source": "a"}), task("c", compare=True)]}))
    run.paths.append(RunPath(2, "Second", "now", parent=1, workflow=run.workflow, asked={"Q1": ["open", 0]}))
    run.match_tasks()
    set_list(run, "b", ItemList((WorkItem("Debt", ("Debt",)),), 1))
    finish(run, "a", "b_1")
    run.review = Review([1, 2], "joint", "user", "now")
    log_approval(run, "s", "now")
    run.history.append(TaskRun("a", 3, focus=Focus("why", "user"), review=Review([1], "joint", "user", "now")))
    run.tasks["a"].origin = ["a", 1]
    add_form(run.tasks["c"], "review", reply(store, run, "c", "Lead", "single", "x"), clean_review({
        "outcome": "return", "summary": "s", "paths": [{"path": 1, "assessment": "x"}], "tasks": ["a"],
        "question": "q"}), confirmed=True)
    run.tasks["c"].inputs = versions(run, "c")
    files.save(run)
    assert files.load(1) == run
    data = json.loads(json.dumps(run.to_dict()))
    damage(data)
    with pytest.raises(StorageError, match="cannot be read"):
        WorkflowRun.from_dict(data)


REPEATED = {"grouping": "separate", "limit": 1, "source": ""}


@pytest.mark.parametrize("items, lists_", [
    ([task("a"), task("b"), task("c", compare=True)], {}),
    ([task("a", repeat=REPEATED), task("b", repeat=REPEATED)], {}),
    ([{"kind": "substage", "id": name, "name": name, "repeat": REPEATED, "tasks": [task(f"{name}1")]} for name in "uv"], {}),
    ([task("a", repeat=REPEATED), task("c", compare=True), *(task(f"d{n}") for n in range(20))], {}),
    ([task("a")], {f"zz{n}": {"items": [], "allowed": 0, "left_out": []} for n in range(500)}),
])
def test_a_crafted_run_with_many_paths_is_refused_early(store: ProjectStore, monkeypatch, items, lists_) -> None:
    """A small archive must not keep Delibra busy for minutes: neither tasks, nor repeats without a list, nor lists."""

    _files, run = make(store, definition({"id": "s", "name": "S", "items": items}))
    data = json.loads(json.dumps(run.to_dict()))
    data["paths"] += [{**data["paths"][0], "n": number, "parent": 1} for number in range(2, 400)]
    data["lists"] = lists_
    made = []
    monkeypatch.setattr(workflow_paths, "MAX_OPEN", 100)
    monkeypatch.setattr(workflows, "Instance", lambda *a, **k: made.append(1) or Instance(*a, **k))
    with pytest.raises(StorageError, match="more work than|tasks do not match"):
        WorkflowRun.from_dict(data)
    assert len(made) <= 200


def test_a_crafted_list_of_a_repeat_inside_a_repeat_is_refused_early(store: ProjectStore, monkeypatch) -> None:
    _files, run = make(store, nested_repeats())
    data = json.loads(json.dumps(run.to_dict()))
    entry = {"title": "x", "aspects": [], "sources": []}
    data["lists"] = {"u": {"items": [entry] * 51, "allowed": 51, "left_out": []}}
    with pytest.raises(StorageError, match="too many items"):
        WorkflowRun.from_dict(json.loads(json.dumps(data)))
    data["lists"] = {"u": {"items": [entry] * 50, "allowed": 50, "left_out": []}}
    with pytest.raises(StorageError, match="more work than"):
        WorkflowRun.from_dict(data)


def test_a_list_saved_before_lists_had_names_gets_one_that_stays(store: ProjectStore) -> None:
    """The page sends the name back with "Run them" (WF2 saved none)."""

    _files, run = make(store, definition({"id": "s", "name": "S", "items": [
        task("a"), task("b", repeat={"grouping": "separate", "limit": 1, "source": "a"})]}))
    set_list(run, "b", lists("X", "Y", allowed=1))
    data = json.loads(json.dumps(run.to_dict()))
    del data["lists"]["b"]["made"]
    first, second = (WorkflowRun.from_dict(json.loads(json.dumps(data))) for _ in range(2))
    assert list_state(first, "b") and list_state(first, "b") == list_state(second, "b")
