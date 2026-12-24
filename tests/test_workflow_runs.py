"""A run's rules, its files and what each turn reads."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.models import SessionConfig
from app.storage import NotFoundError, ProjectStore, RegistryStore, StorageError
from app.workflow_prompts import render_context, turn_prompt
from app.workflow_runs import (
    BoundAgent, Decision, TurnRef, WorkflowNote, WorkflowRun, WorkflowRunStore, is_finished, ready_tasks,
    result_turns, waiting_approvals,
)
from app.workflows import FORMAT, Workflow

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
            id=session_id, name=f"{role} {task_id}", agent="claude", model="", effort="low", role_instructions="",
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
