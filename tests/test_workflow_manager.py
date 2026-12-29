"""Running workflows with scripted providers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.code_execution import set_lan_code_execution
from app.config import Settings, save_workflow_pools
from app.models import SessionConfig
import app.runner as runner_module
from app.runner import RunManager
from app.storage import ConflictError, LockCoordinator, ProjectStore, RegistryStore, StorageError
from app.workflow_manager import WorkflowManager
from app.workflow_runs import WorkflowRun, WorkflowRunStore, interrupted, place_state, waiting_approvals
from app.workflows import FORMAT, Workflow
from tests.test_auto import PlannedOutput, RecordingAutoFactory

pytestmark = pytest.mark.asyncio
LEAD, SECOND = "1" * 32, "2" * 32


def task(item_id: str, mode: str = "single", **more) -> dict:
    return {"kind": "task", "id": item_id, "name": f"Task {item_id}", "mode": mode, **more}


def definition(*tasks: dict, **stage) -> Workflow:
    return Workflow.from_dict({"format": FORMAT, "id": "w", "name": "W", "roles": ["Lead", "Second"],
                               "stages": [{"id": "s", "name": "S", "items": list(tasks), **stage}]})


@dataclass
class Bench:
    manager: WorkflowManager
    factory: RecordingAutoFactory
    store: ProjectStore
    home: Path

    @property
    def project_id(self) -> str:
        return self.store.project.id

    async def start(self, workflow: Workflow, **more) -> WorkflowRun:
        return await self.manager.start(
            self.project_id, workflow, "Topic", {"Lead": LEAD, "Second": SECOND}, **{"local": True, **more})

    async def until(self, true: Callable[[WorkflowRun], object], number: int = 1) -> WorkflowRun:
        for _ in range(800):
            run = self.manager.get(self.project_id, number)
            if true(run):
                return run
            await asyncio.sleep(0.01)
        states = {key: (item.status, item.reason) for key, item in run.tasks.items()}
        raise AssertionError(f"never reached: {run.status} {run.reason} {states}")

    async def until_task(self, task_id: str, *statuses: str) -> WorkflowRun:
        return await self.until(lambda run: run.tasks[task_id].status in statuses
                                and task_id not in self.manager.busy_tasks(self.project_id, run.number))

    async def until_free(self) -> None:
        for _ in range(800):
            if not self.manager.has_active_project(self.project_id):
                return
            await asyncio.sleep(0.01)
        raise AssertionError("the run was never released")

    def prompts(self) -> list[str]:
        return [str(call["prompt"]) for call in self.factory.calls]


@pytest_asyncio.fixture
async def bench(tmp_path: Path):
    settings = Settings(home=tmp_path / "home", run_timeout=20)
    folder = tmp_path / "project"
    folder.mkdir()
    registry = RegistryStore(settings.home)
    store = ProjectStore(registry.register("P", folder))
    for session_id, name in ((LEAD, "Ann"), (SECOND, "Bob")):
        store.create_session(SessionConfig(
            id=session_id, name=name, agent="fake", model="success", effort="low", role_instructions=f"I am {name}",
            cli_session_id=f"native-{name}", status="idle", created_at="2026-12-22T00:00:00Z"))
    locks, factory = LockCoordinator(), RecordingAutoFactory([])
    runner = RunManager(registry=registry, locks=locks, settings=settings, adapter_factory=factory,
                        codex_executable="/missing/codex")
    manager = WorkflowManager(registry=registry, locks=locks, settings=settings, runner=runner,
                              backoff=lambda _attempt: 0.01)
    yield Bench(manager, factory, store, settings.home)
    await manager.shutdown()
    await runner.shutdown()


def say(*texts: str) -> list[PlannedOutput]:
    return [PlannedOutput(text) for text in texts]


async def test_tasks_run_in_order_and_receive_earlier_results(bench: Bench) -> None:
    bench.factory.outputs += say("FIRST RESULT", "SECOND RESULT")
    await bench.start(definition(task("a"), task("b", agents=["Second"])))
    run = await bench.until(lambda run: run.status == "done")
    await bench.until_free()

    assert b"FIRST RESULT" in bench.factory.calls[1]["material"]
    assert b"FIRST RESULT" not in bench.factory.calls[0]["material"]
    assert [run.tasks[key].sessions for key in "ab"] == [
        {"Lead": run.tasks["a"].turns[0].session_id}, {"Second": run.tasks["b"].turns[0].session_id}]
    assert bench.store.active_workflow_run_id() is None


async def test_the_projects_agents_keep_their_own_chats(bench: Bench) -> None:
    bench.factory.outputs += say("x")
    before = [bench.store.load_session(item).to_dict() for item in (LEAD, SECOND)]
    await bench.start(definition(task("a")))
    await bench.until(lambda run: run.status == "done")

    assert [bench.store.load_session(item).to_dict() for item in (LEAD, SECOND)] == before
    assert {item.id for item in bench.store.list_sessions()} == {LEAD, SECOND}
    (copy,) = bench.store.list_workflow_sessions()
    assert (copy.role_instructions, copy.workflow.source_id) == ("I am Ann", LEAD)


async def test_a_debate_prepares_discusses_and_stops_on_agreement(bench: Bench) -> None:
    bench.factory.outputs += [*say("PREP", "PREP"), PlannedOutput("one", "continue"), PlannedOutput("two", "continue"),
                              PlannedOutput("three", "agree"), *say("after")]
    await bench.start(definition(task("a", "debate", prepare=True), task("b")))
    run = await bench.until(lambda run: run.status == "done")

    assert [(turn.phase, turn.cycle, turn.role, turn.verdict) for turn in run.tasks["a"].turns[2:]] == [
        ("discussion", 1, "Lead", "continue"), ("discussion", 1, "Second", "continue"),
        ("discussion", 2, "Lead", "agree")]
    material = bench.factory.calls[5]["material"]
    assert b"three" in material and b"two" in material and b"one" not in material


async def test_the_cycle_limit_waits_and_added_cycles_are_exact(bench: Bench) -> None:
    bench.factory.outputs += [PlannedOutput(str(index), "continue") for index in range(6)]
    await bench.start(definition(task("a", "debate", max_cycles=1)))
    run = await bench.until_task("a", "paused")
    assert (run.tasks["a"].pause, len(run.tasks["a"].turns)) == ("limit", 2)
    with pytest.raises(ConflictError, match="nothing to retry"):
        await bench.manager.retry(bench.project_id, 1, "a")
    await bench.manager.add_cycles(bench.project_id, 1, "a", 2)
    run = await bench.until(lambda run: len(run.tasks["a"].turns) == 6 and run.tasks["a"].status == "paused")
    assert run.tasks["a"].reason == "No agreement after 3 cycles"


async def test_cycles_added_after_an_early_agreement_are_exact(bench: Bench) -> None:
    bench.factory.outputs += [PlannedOutput("a", "continue"), PlannedOutput("b", "continue"), PlannedOutput("c", "agree"),
                              *(PlannedOutput(str(index), "continue") for index in range(4))]
    await bench.start(definition(task("a", "debate", max_cycles=9, approval=True)))
    await bench.until_task("a", "approval")
    await bench.manager.add_cycles(bench.project_id, 1, "a", 2)
    run = await bench.until_task("a", "paused")
    assert [turn.cycle for turn in run.tasks["a"].turns] == [1, 1, 2, 3, 3, 4, 4]


async def test_a_decision_is_recorded_and_given_to_later_tasks(bench: Bench) -> None:
    bench.factory.outputs += say("OPTIONS", "no form", "no form", "no form", "PLAN")
    await bench.start(definition(task("a", decision=True), task("b")))
    run = await bench.until_task("a", "paused")
    assert run.tasks["a"].reason == "The agents submitted no decision record"
    with pytest.raises(StorageError, match="Your decision must not be empty"):
        await bench.manager.approve(bench.project_id, 1, "a", shown=4)
    await bench.manager.approve(bench.project_id, 1, "a", shown=4, choice="USE THE TOOL", constraints="FREE")
    await bench.until(lambda run: run.status == "done")
    assert "USE THE TOOL" in bench.prompts()[4] and "FREE" in bench.prompts()[4]


async def test_a_decision_can_stop_the_workflow(bench: Bench) -> None:
    bench.factory.outputs += say("OPTIONS")
    await bench.start(definition(task("a", "chat", decision=True), task("b")))
    await bench.until_task("a", "chat")
    run = await bench.manager.approve(bench.project_id, 1, "a", shown=1, choice="Buy it instead", action="stop")

    assert (run.status, run.reason, run.tasks["b"].status) == ("stopped", "Stopped by your decision", "pending")
    assert not bench.manager.has_active_project(bench.project_id)


async def test_an_approval_must_have_seen_the_newest_reply(bench: Bench) -> None:
    bench.factory.outputs += [PlannedOutput("a", "agree"), PlannedOutput("b", "agree"), *say("ANSWER")]
    await bench.start(definition(task("a", "debate", approval=True)))
    await bench.until_task("a", "approval")
    await bench.manager.ask(bench.project_id, 1, "a", "Second", "WHY?")
    run = await bench.until(lambda run: len(run.tasks["a"].completed("follow_up")) == 1)
    await bench.until_task("a", "approval")
    assert "WHY?" in bench.prompts()[2] and run.tasks["a"].turns[2].question == "WHY?"
    with pytest.raises(ConflictError, match="newer reply"):
        await bench.manager.approve(bench.project_id, 1, "a", shown=2)
    await bench.manager.approve(bench.project_id, 1, "a", shown=3)
    await bench.until(lambda run: run.status == "done")


async def test_a_chat_goes_on_until_the_user_finishes_it(bench: Bench) -> None:
    bench.factory.outputs += say("HELLO", "ANSWER", "NEXT")
    await bench.start(definition(task("a", "chat"), task("b")))
    await bench.until_task("a", "chat")
    await bench.manager.note(bench.project_id, 1, "a", "MY NOTE")
    await bench.manager.ask(bench.project_id, 1, "a", None, "MY MESSAGE")
    await bench.until(lambda run: len(run.tasks["a"].completed("chat")) == 2)
    await bench.until_task("a", "chat")
    assert "MY MESSAGE\n\nFrom Delibra, about this turn:" in bench.prompts()[1] and "MY NOTE" in bench.prompts()[1]
    await bench.manager.approve(bench.project_id, 1, "a", shown=2)
    await bench.until(lambda run: run.status == "done")
    assert b"ANSWER" in bench.factory.calls[2]["material"]


async def test_pause_lets_the_turn_finish_frees_the_project_and_resume_goes_on(bench: Bench) -> None:
    bench.factory.outputs += [PlannedOutput("a", "continue", delay=0.2), PlannedOutput("b", "agree")]
    await bench.start(definition(task("a", "debate", max_cycles=1)))
    await bench.until(lambda run: run.tasks["a"].active())
    with pytest.raises(ConflictError, match="A workflow is running"):
        bench.store.require_auto_inactive()
    await bench.manager.pause(bench.project_id, 1)
    await bench.until_free()
    run = bench.manager.get(bench.project_id, 1)
    assert (run.status, [turn.status for turn in run.tasks["a"].turns]) == ("paused", ["complete"])
    bench.store.require_auto_inactive()
    await bench.manager.resume(bench.project_id, 1, local=True)
    run = await bench.until(lambda run: run.status == "done")
    assert [turn.role for turn in run.tasks["a"].turns] == ["Lead", "Second"]


async def test_stopping_a_task_keeps_its_result_and_retry_repeats_only_that_turn(bench: Bench) -> None:
    bench.factory.outputs += [PlannedOutput("a", "continue"), PlannedOutput("b", sleep=True), PlannedOutput("b", "agree")]
    await bench.start(definition(task("a", "debate")))
    await bench.until(lambda run: len(run.tasks["a"].turns) == 2)
    run = await bench.manager.stop_task(bench.project_id, 1, "a")
    assert (run.tasks["a"].status, run.tasks["a"].reason, run.status) == ("paused", "Stopped by you", "running")
    await bench.manager.retry(bench.project_id, 1, "a")
    run = await bench.until(lambda run: run.status == "done")
    assert [(turn.role, turn.status) for turn in run.tasks["a"].turns] == [
        ("Lead", "complete"), ("Second", "cancelled"), ("Second", "complete")]


async def test_ending_a_run_stops_its_turn_and_it_cannot_resume(bench: Bench) -> None:
    bench.factory.outputs += [PlannedOutput("a", sleep=True)]
    await bench.start(definition(task("a")))
    await bench.until(lambda run: run.tasks["a"].active())
    run = await bench.manager.end(bench.project_id, 1)

    assert run.status == "stopped" and not run.tasks["a"].active()
    with pytest.raises(ConflictError, match="has ended"):
        await bench.manager.resume(bench.project_id, 1, local=True)


async def test_a_failure_pauses_only_its_task(bench: Bench) -> None:
    save_workflow_pools(bench.home, 2, 2)
    bench.factory.outputs += [PlannedOutput("x", provider_error=True)] * 1 + say("fine")
    await bench.start(definition(task("a"), task("b", with_previous=True, agents=["Second"])))
    run = await bench.until(lambda run: {run.tasks["a"].status, run.tasks["b"].status} == {"paused", "done"})

    failed = next(item for item in run.tasks.values() if item.status == "paused")
    assert failed.pause == "failed" and "failed" in failed.reason
    assert run.status == "running"


async def test_tasks_side_by_side_follow_the_project_limit(bench: Bench) -> None:
    pair = definition(task("a"), task("b", with_previous=True, agents=["Second"]))
    bench.factory.outputs += [PlannedOutput("x", delay=0.1)] * 4
    await bench.start(pair)
    await bench.until(lambda run: run.status == "done")
    await bench.until_free()
    assert bench.factory.maximum_active == 1
    save_workflow_pools(bench.home, 2, 2)
    await bench.start(pair)
    await bench.until(lambda run: run.status == "done", number=2)
    assert bench.factory.maximum_active == 2


async def test_a_note_reaches_the_next_turn_of_its_task(bench: Bench) -> None:
    bench.factory.outputs += [PlannedOutput("a", "continue", delay=0.2), PlannedOutput("b", "agree")]
    await bench.start(definition(task("a", "debate")))
    await bench.until(lambda run: run.tasks["a"].active())
    await bench.manager.note(bench.project_id, 1, "a", "CHECK THE DATE")
    await bench.until(lambda run: run.status == "done")
    assert ["CHECK THE DATE" in prompt for prompt in bench.prompts()] == [False, True]


async def test_a_restart_repeats_nothing_by_itself(bench: Bench) -> None:
    bench.factory.outputs += [PlannedOutput("a", sleep=True), *say("again")]
    await bench.start(definition(task("a")))
    run = await bench.until(lambda run: run.tasks["a"].active())
    await bench.manager.shutdown()
    saved = WorkflowRunStore(bench.store).load(1)
    assert (saved.status, saved.reason, saved.tasks["a"].status) == ("paused", "Delibra restarted", "paused")

    # The same after a crash: the record still says "running" and the reservation is held.
    saved.status = saved.tasks["a"].status = saved.tasks["a"].turns[0].status = "running"
    WorkflowRunStore(bench.store).save(saved)
    bench.store.set_active_workflow_run(run.id)
    bench.manager.recover(bench.store)
    saved = WorkflowRunStore(bench.store).load(1)
    assert (saved.status, saved.tasks["a"].pause) == ("paused", "interrupted")
    assert bench.store.active_workflow_run_id() is None
    assert bench.factory.created == 1


async def test_a_second_run_and_a_deleted_agent_are_refused(bench: Bench) -> None:
    bench.factory.outputs += say("a")
    workflow = definition(task("a", approval=True), task("b"))
    await bench.start(workflow)
    await bench.until_task("a", "approval")
    with pytest.raises(ConflictError, match="pause it first"):
        await bench.start(workflow)
    await bench.manager.pause(bench.project_id, 1)
    await bench.until_free()
    await bench.manager.approve(bench.project_id, 1, "a", shown=1)  # saved while paused
    bench.store.delete_session(LEAD)
    await bench.manager.resume(bench.project_id, 1, local=True)
    run = await bench.until_task("b", "paused")
    assert run.tasks["b"].reason == "The agent Ann was deleted"


async def test_roles_need_different_agents(bench: Bench) -> None:
    with pytest.raises(StorageError, match="different agent for each role"):
        await bench.manager.start(bench.project_id, definition(task("a", "debate")), "T",
                                  {"Lead": LEAD, "Second": LEAD}, local=True)
    assert bench.store.active_workflow_run_id() is None


async def test_a_network_users_run_pauses_when_the_opt_in_is_off(bench: Bench) -> None:
    config = bench.store.load_session(SECOND)
    config.code_execution = True
    bench.store.save_session(config)
    await bench.start(definition(task("a"), task("b", agents=["Second"])), local=False)
    run = await bench.until_task("a", "paused")

    assert (run.tasks["a"].pause, bench.factory.created) == ("blocked", 0)


async def test_writing_and_unsandboxed_agents_get_the_right_access(bench: Bench, monkeypatch) -> None:
    config = bench.store.load_session(LEAD)
    assert bench.manager.access(bench.store, config) == "none"
    monkeypatch.setattr("app.workflow_manager.code_execution_in_effect", lambda _store, _config: True)
    assert bench.manager.access(bench.store, config) == "shared"
    monkeypatch.setattr("app.workflow_manager.provider_sandbox_off", lambda _agent: True)
    assert bench.manager.access(bench.store, config) == "alone"


async def test_retry_repeats_only_the_failed_preparation(bench: Bench) -> None:
    bench.factory.outputs += [*say("GOOD"), PlannedOutput("x", provider_error=True), *say("LATER"),
                              PlannedOutput("a", "agree"), PlannedOutput("b", "agree")]
    await bench.start(definition(task("a", "debate", prepare=True)))
    run = await bench.until_task("a", "paused")
    assert [(turn.role, turn.status) for turn in run.tasks["a"].turns] == [("Lead", "complete"), ("Second", "error")]
    await bench.manager.retry(bench.project_id, 1, "a")
    run = await bench.until(lambda run: run.status == "done")
    assert [turn.role for turn in run.tasks["a"].completed("preparation")] == ["Lead", "Second"]
    material = bench.factory.calls[3]["material"]
    assert b"GOOD" in material and b"LATER" in material


async def test_a_quota_limit_holds_only_that_providers_tasks(bench: Bench, monkeypatch) -> None:
    limited = bench.store.load_session(LEAD)
    limited.agent = "claude"
    bench.store.save_session(limited)

    async def observation(provider: str):
        return SimpleNamespace(window="five_hour") if provider == "claude" else None

    monkeypatch.setattr(bench.manager.runner, "quota_pause_observation", observation)
    bench.factory.outputs += say("fine")
    await bench.start(definition(task("a"), task("b", with_previous=True, agents=["Second"])))
    run = await bench.until(lambda run: run.tasks["b"].status == "done" and run.tasks["a"].status == "paused")
    assert (run.tasks["a"].pause, run.tasks["a"].reason) == ("quota", "Claude 5-hour limit reached")
    assert run.status == "running"


def during_setup(bench: Bench, monkeypatch, agent: str, change: Callable[[], object], after=lambda run: True) -> list[str]:
    """Run `change` once, when this agent's turn has its slot and has not started yet."""

    prepare, seen = bench.manager.runner._chat_docker_lease, []

    async def lease(project_id: str, session_id: str, **more):
        if not seen and ProjectStore(bench.store.project).load_session(session_id).workflow.source_id == agent:
            seen.append(session_id)
            await bench.until(after)
            change()
        return await prepare(project_id, session_id, **more)

    monkeypatch.setattr(bench.manager.runner, "_chat_docker_lease", lease)
    return seen


async def test_a_reader_that_may_write_by_now_waits_for_the_writer(bench: Bench, monkeypatch) -> None:
    save_workflow_pools(bench.home, 2, 2)
    (bench.store.project_path / "notes").mkdir()

    def allow(agent: str) -> None:
        config = bench.store.load_session(agent)
        config.writable_roots = ["notes"]
        bench.store.save_session(config)

    allow(LEAD)
    seen = during_setup(bench, monkeypatch, SECOND, lambda: allow(SECOND), lambda run: run.tasks["a"].active())
    bench.factory.outputs += [PlannedOutput("writer", delay=0.4), *say("reader")]
    await bench.start(definition(task("a"), task("b", with_previous=True, agents=["Second"])))
    run = await bench.until(lambda run: run.status == "done")
    assert seen and bench.factory.maximum_active == 1
    assert len(run.tasks["b"].turns) == 1  # nothing was started and thrown away
    assert ProjectStore(bench.store.project).load_session(run.tasks["b"].sessions["Second"]).writable_roots == ["notes"]


async def test_the_network_opt_in_is_checked_again_when_the_turn_starts(bench: Bench, monkeypatch) -> None:
    config = bench.store.load_session(SECOND)
    config.code_execution = True
    bench.store.save_session(config)
    set_lan_code_execution(bench.home, True)
    seen = during_setup(bench, monkeypatch, LEAD, lambda: set_lan_code_execution(bench.home, False))
    await bench.start(definition(task("a"), task("b", agents=["Second"])), local=False)
    run = await bench.until_task("a", "paused")
    assert seen and (run.tasks["a"].pause, run.tasks["a"].turns, bench.factory.created) == ("blocked", [], 0)


async def test_a_reply_and_what_follows_from_it_are_saved_together(bench: Bench, monkeypatch) -> None:
    """A crash between two saves must not repeat a finished turn: no saved record shows a reply
    without its effect."""

    save, early = WorkflowRunStore.save, []

    def checked(self, run: WorkflowRun) -> None:
        save(self, run)
        single, debate = run.tasks["a"], run.tasks["b"]
        if single.completed("single") and single.status == "running" and single.outcome is None:
            early.append("single")
        done = len(debate.completed("discussion"))
        if debate.status == "running" and done != (debate.cycle - 1) * 2 + debate.position:
            early.append(f"debate {done}")

    monkeypatch.setattr(WorkflowRunStore, "save", checked)
    bench.factory.outputs += [*say("a"), PlannedOutput("1", "continue"), PlannedOutput("2", "continue"),
                              PlannedOutput("3", "agree")]
    await bench.start(definition(task("a"), task("b", "debate")))
    await bench.until(lambda run: run.status == "done")
    assert early == []


def at_the_last_wait(monkeypatch, change: Callable[[], object]) -> list[str]:
    """Run `change` once, during the last thing a research turn waits for before its CLI starts."""

    seen, watch = [], runner_module.PrivateWatch.for_research

    def beside(*args, **more):
        if not seen:
            seen.append("changed")
            change()
        return watch(*args, **more)

    monkeypatch.setattr(runner_module, "private_folders_unguarded", lambda _agent: True)
    monkeypatch.setattr(runner_module.PrivateWatch, "for_research", beside)
    return seen


async def test_the_network_opt_in_is_checked_after_the_last_wait(bench: Bench, monkeypatch) -> None:
    """Also when another agent of the run is the one with code execution."""

    config = bench.store.load_session(SECOND)
    config.code_execution = True
    bench.store.save_session(config)
    set_lan_code_execution(bench.home, True)
    seen = at_the_last_wait(monkeypatch, lambda: set_lan_code_execution(bench.home, False))
    await bench.start(definition(task("a"), task("b", agents=["Second"])), local=False)
    run = await bench.until_task("a", "paused")
    copy = ProjectStore(bench.store.project).load_session(run.tasks["a"].sessions["Lead"])
    assert seen and (run.tasks["a"].pause, run.tasks["a"].turns, bench.factory.created) == ("blocked", [], 0)
    assert (copy.status, copy.rounds) == ("idle", [])
    assert not list((ProjectStore(bench.store.project).workspace_dir(copy.id) / "inputs").glob("*"))  # nothing prepared is left


async def test_a_folder_added_at_the_last_wait_is_used_by_the_turn_that_starts(bench: Bench, monkeypatch) -> None:
    (bench.store.project_path / "notes").mkdir()

    def allow() -> None:
        config = bench.store.load_session(LEAD)
        config.writable_roots = ["notes"]
        bench.store.save_session(config)

    seen = at_the_last_wait(monkeypatch, allow)
    bench.factory.outputs += say("x")
    await bench.start(definition(task("a")))
    run = await bench.until(lambda run: run.status == "done")
    assert seen and (bench.factory.created, len(run.tasks["a"].turns)) == (1, 1)
    assert ProjectStore(bench.store.project).load_session(run.tasks["a"].sessions["Lead"]).writable_roots == ["notes"]


async def test_a_run_keeps_the_role_instructions_it_started_with(bench: Bench) -> None:
    bench.factory.outputs += say("one", "two")
    await bench.start(definition(task("a", approval=True), task("b")))
    await bench.until_task("a", "approval")
    config = bench.store.load_session(LEAD)
    config.role_instructions = "Somebody else's words"
    bench.store.save_session(config)
    await bench.manager.approve(bench.project_id, 1, "a", shown=1)
    run = await bench.until(lambda run: run.status == "done")
    assert ProjectStore(bench.store.project).load_session(run.tasks["b"].sessions["Lead"]).role_instructions == "I am Ann"
    assert WorkflowRunStore(bench.store).load(1).agents["Lead"].role_instructions == "I am Ann"


async def test_access_taken_away_is_not_in_the_recovery_copy(bench: Bench) -> None:
    (bench.store.project_path / "notes").mkdir()

    def write(folders: list[str]) -> None:
        config = bench.store.load_session(LEAD)
        config.writable_roots = folders
        bench.store.save_session(config)

    write(["notes"])
    bench.factory.outputs += [PlannedOutput("1", "continue"), PlannedOutput("2", "continue"), *say("3")]
    await bench.start(definition(task("a", "debate", max_cycles=1)))
    run = await bench.until_task("a", "paused")
    write([])
    await bench.manager.ask(bench.project_id, 1, "a", "Lead", "Why?")
    await bench.until(lambda run: run.tasks["a"].completed("follow_up"))
    copy = ProjectStore(bench.store.project).session_dir(run.tasks["a"].sessions["Lead"]) / "config.json"
    assert json.loads(copy.read_text())["writable_roots"] == []
    assert json.loads(copy.with_name("config.json.bak").read_text())["writable_roots"] == []


@pytest.mark.parametrize("access", ["code", "folders"])
async def test_a_chat_starts_a_new_cli_session_when_access_is_taken_away(bench: Bench, access: str) -> None:
    """The old one was opened with what the agent may no longer do."""

    (bench.store.project_path / "notes").mkdir()

    def allow(allowed: bool) -> None:
        config = ProjectStore(bench.store.project).load_session(LEAD)
        config.code_execution = allowed and access == "code"
        config.writable_roots = ["notes"] if allowed and access == "folders" else []
        bench.store.save_session(config)

    allow(True)
    bench.factory.outputs += say("HELLO", "ANSWER", "MORE")
    await bench.start(definition(task("a", "chat")))
    await bench.until_task("a", "chat")
    allow(False)
    for count, message in ((2, "MSG"), (3, "NEXT")):
        await bench.manager.ask(bench.project_id, 1, "a", None, message)
        await bench.until(lambda run: len(run.tasks["a"].completed("chat")) == count)
        await bench.until_task("a", "chat")
    calls = bench.factory.calls
    assert b"HELLO" in calls[1]["material"] and "conversation so far" in calls[1]["prompt"]
    assert calls[2]["message"].startswith("NEXT\n\nFrom Delibra, about this turn:")  # and that one goes on


async def test_missing_folders_are_no_longer_created_once_the_user_says_so(bench: Bench) -> None:
    folder = bench.store.project_path / "notes"
    folder.mkdir()
    config = bench.store.load_session(LEAD)
    config.writable_roots, config.create_missing_writable_roots = ["notes"], True
    bench.store.save_session(config)
    bench.factory.outputs += say("HELLO", "ANSWER")
    await bench.start(definition(task("a", "chat")))
    run = await bench.until_task("a", "chat")
    config = ProjectStore(bench.store.project).load_session(LEAD)
    config.create_missing_writable_roots = False
    bench.store.save_session(config)
    folder.rmdir()
    await bench.manager.ask(bench.project_id, 1, "a", None, "MSG")
    await bench.until(lambda _run: not bench.manager.busy_tasks(bench.project_id, 1))
    copy = ProjectStore(bench.store.project).load_session(run.tasks["a"].sessions["Lead"])
    assert (copy.create_missing_writable_roots, folder.exists()) == (False, False)


@pytest.mark.parametrize("change", ["flag", "folder"])
async def test_a_folder_is_not_created_for_a_turn_that_waited_while_access_changed(bench: Bench, change: str) -> None:
    folder = bench.store.project_path / "notes"
    folder.mkdir()
    config = bench.store.load_session(LEAD)
    config.writable_roots, config.create_missing_writable_roots = ["notes"], True
    bench.store.save_session(config)
    bench.factory.outputs += say("HELLO", "ANSWER")
    await bench.start(definition(task("a", "chat")))
    await bench.until_task("a", "chat")
    async with bench.manager.pool.slot("p2", "z" * 32, "none"), bench.manager.pool.slot("p3", "y" * 32, "none"):
        await bench.manager.ask(bench.project_id, 1, "a", None, "MSG")
        await asyncio.sleep(0.1)
        config = ProjectStore(bench.store.project).load_session(LEAD)
        config.create_missing_writable_roots = False
        if change == "folder":
            config.writable_roots = []
        bench.store.save_session(config)
        folder.rmdir()
    await bench.until(lambda _run: not bench.manager.busy_tasks(bench.project_id, 1))
    assert not folder.exists()


async def test_a_folder_written_another_way_does_not_keep_a_turn_from_starting(bench: Bench) -> None:
    (bench.store.project_path / "notes").mkdir()
    path = bench.store.session_dir(LEAD) / "config.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "writable_roots": ["notes/"]}))
    bench.factory.outputs += say("x")
    await bench.start(definition(task("a")))
    try:
        await bench.until(lambda run: run.status == "done")
    finally:
        await asyncio.wait_for(bench.manager.shutdown(), 10)


async def test_a_message_that_got_no_answer_is_kept_until_it_has_one(bench: Bench) -> None:
    bench.factory.outputs += [*say("HELLO"), PlannedOutput("x", provider_error=True), *say("ANSWER")]
    await bench.start(definition(task("a", "chat")))
    await bench.until_task("a", "chat")
    async with bench.manager.pool.slot("p2", "z" * 32, "none"), bench.manager.pool.slot("p3", "y" * 32, "none"):
        await bench.manager.ask(bench.project_id, 1, "a", None, "LONG TYPED TEXT")
        saved = WorkflowRunStore(bench.store).load(1)
        assert saved.tasks["a"].unsent == "LONG TYPED TEXT"  # also while it waits: Delibra may be killed
        assert interrupted(saved, "Delibra restarted") and "Send your message again" in saved.tasks["a"].message_error
        await bench.manager.pause(bench.project_id, 1)
        await bench.until_free()
    kept = WorkflowRunStore(bench.store).load(1).tasks["a"]
    assert (kept.unsent, kept.message_error) == ("LONG TYPED TEXT", "Your message was not sent; send it again")

    await bench.manager.resume(bench.project_id, 1, local=True)
    await bench.manager.ask(bench.project_id, 1, "a", None, "SECOND")
    run = await bench.until(lambda run: run.tasks["a"].message_error)
    assert run.tasks["a"].unsent == "SECOND"
    await bench.until(lambda _run: not bench.manager.busy_tasks(bench.project_id, 1))
    await bench.manager.ask(bench.project_id, 1, "a", None, "THIRD")
    await bench.until(lambda run: len(run.tasks["a"].completed("chat")) == 2)
    await bench.until(lambda _run: not bench.manager.busy_tasks(bench.project_id, 1))
    done = WorkflowRunStore(bench.store).load(1).tasks["a"]
    assert (done.unsent, done.message_error) == (None, None)


@pytest.mark.parametrize("paused", [True, False])
async def test_a_decision_to_stop_and_the_end_are_one_save(bench: Bench, monkeypatch, paused: bool) -> None:
    bench.factory.outputs += say("ONE", "PLANNING RAN")
    await bench.start(definition(task("a", "chat", decision=True), task("b")))
    await bench.until_task("a", "chat")
    if paused:
        await bench.manager.pause(bench.project_id, 1)
        await bench.until_free()
    save, seen = WorkflowRunStore.save, []

    def watched(self, run: WorkflowRun) -> None:
        seen.append((run.tasks["a"].status, run.status))
        save(self, run)

    monkeypatch.setattr(WorkflowRunStore, "save", watched)
    await bench.manager.approve(bench.project_id, 1, "a", shown=1, choice="no", action="stop")
    await bench.until_free()
    run = WorkflowRunStore(bench.store).load(1)
    assert set(seen) == {("done", "stopped")}
    assert (run.reason, run.tasks["b"].status, bool(run.finished_at)) == ("Stopped by your decision", "pending", True)
    assert bench.store.active_workflow_run_id() is None and bench.factory.created == 1


async def test_a_project_that_could_not_be_freed_is_freed_later(bench: Bench, monkeypatch) -> None:
    clear, left = ProjectStore.clear_active_workflow_run, [3]

    def failing(self, run_id: str) -> None:
        if left[0]:
            left[0] -= 1
            raise StorageError("disk full")
        clear(self, run_id)

    monkeypatch.setattr(ProjectStore, "clear_active_workflow_run", failing)
    bench.factory.outputs += say("x")
    await bench.start(definition(task("a")))
    await bench.until(lambda run: run.status == "done")
    await bench.until_free()
    for _ in range(300):
        if bench.store.active_workflow_run_id() is None:
            break
        await asyncio.sleep(0.01)
    assert left == [0]
    bench.store.require_auto_inactive()


def _full_disk(monkeypatch, method: str = "save", *, when: Callable[[WorkflowRun], object] = lambda run: True,
               once: bool = False) -> list[int]:
    """Saving a run fails while `when` holds; the list counts the failures."""

    owner = WorkflowRunStore if method == "save" else ProjectStore
    real, failed = getattr(owner, method), []

    def write(self, subject):
        if (method != "save" or when(subject)) and not (once and failed):
            failed.append(1)
            raise StorageError("No space left on device")
        return real(self, subject)

    monkeypatch.setattr(owner, method, write)
    return failed


@pytest.mark.parametrize("method", ["save", "set_active_workflow_run"])
async def test_a_run_that_cannot_be_launched_leaves_the_project_free(bench: Bench, monkeypatch, method: str) -> None:
    bench.factory.outputs += say("DONE")
    tries: list[int] = []
    with monkeypatch.context() as full:
        # The new run's own folder is written; what fails is the launch.
        failed = _full_disk(full, method, when=lambda run: tries.append(1) or len(tries) > 1)
        with pytest.raises(StorageError, match="No space left"):
            await bench.start(definition(task("a")))
        assert failed
    bench.store.require_auto_inactive()
    assert not bench.manager.has_active_project(bench.project_id)
    assert bench.manager.get(bench.project_id, 1).status == "paused"
    await bench.manager.resume(bench.project_id, 1, local=True)
    await bench.until(lambda run: run.status == "done")


async def test_a_turn_that_cannot_be_recorded_keeps_its_slot_until_its_cli_is_gone(bench: Bench, monkeypatch) -> None:
    bench.factory.outputs += [PlannedOutput("a", sleep=True), *say("B", "A AGAIN")]
    failed = _full_disk(monkeypatch, when=lambda run: run.tasks["a"].active(), once=True)
    working: list[bool] = []
    real = bench.manager.runner.start_workflow_turn

    async def start(*args, **more):
        working.append(bench.manager.runner.has_active_project(bench.project_id))
        return await real(*args, **more)

    monkeypatch.setattr(bench.manager.runner, "start_workflow_turn", start)
    await bench.start(definition(task("a"), task("b", with_previous=True, agents=["Second"])))
    await bench.until_task("b", "done")
    run = await bench.until_task("a", "paused")
    assert failed and working == [False, False]
    assert ("No space left" in run.tasks["a"].reason, run.tasks["a"].turns[0].status) == (True, "cancelled")
    await bench.manager.retry(bench.project_id, 1, "a")
    await bench.until(lambda run: run.status == "done")


ACTIONS = {
    "note": (task("a", approval=True), "approval", lambda manager, project: manager.note(project, 1, "a", "N")),
    "approve": (task("a", "chat", decision=True), "chat",
                lambda manager, project: manager.approve(project, 1, "a", shown=1, choice="C")),
    "stop": (task("a", "chat", decision=True), "chat",
             lambda manager, project: manager.approve(project, 1, "a", shown=1, choice="C", action="stop")),
    "ask": (task("a", "chat"), "chat", lambda manager, project: manager.ask(project, 1, "a", None, "M")),
    "cycles": (task("a", "debate", max_cycles=1), "paused", lambda manager, project: manager.add_cycles(project, 1, "a", 2)),
    "retry": (task("a"), "paused", lambda manager, project: manager.retry(project, 1, "a")),
}


@pytest.mark.parametrize("name", ACTIONS)
async def test_what_the_user_decides_is_saved_or_undone(bench: Bench, monkeypatch, name: str) -> None:
    first, status, act = ACTIONS[name]
    bench.factory.outputs += ([PlannedOutput("x", provider_error=True)] if name == "retry" else
                              [PlannedOutput("x", "continue"), PlannedOutput("y", "continue")] if name == "cycles" else say("x"))
    bench.factory.outputs += say("NEVER")
    await bench.start(definition(first, task("b")))
    run = await bench.until_task("a", status)
    before, calls = deepcopy(run.to_dict()), len(bench.factory.calls)
    with monkeypatch.context() as full:
        _full_disk(full)
        with pytest.raises(StorageError, match="No space left"):
            await act(bench.manager, bench.project_id)
        await asyncio.sleep(0.05)
    assert bench.manager.get(bench.project_id, 1).to_dict() == before
    assert (len(bench.factory.calls), bench.manager.busy_tasks(bench.project_id, 1)) == (calls, set())


async def test_a_stage_approval_that_was_not_saved_does_not_hold(bench: Bench, monkeypatch) -> None:
    bench.factory.outputs += say("A")
    workflow = Workflow.from_dict({**definition(task("a")).to_dict(), "stages": [
        {"id": "s", "name": "S", "items": [task("a")], "approval": True}, {"id": "t", "name": "T", "items": [task("b")]}]})
    await bench.start(workflow)
    await bench.until(lambda run: waiting_approvals(run) == ["s"])
    with monkeypatch.context() as full:
        _full_disk(full)
        with pytest.raises(StorageError, match="No space left"):
            await bench.manager.approve_stage(bench.project_id, 1, "s", shown=place_state(bench.manager.get(bench.project_id, 1), "s"))
    await bench.manager.pause(bench.project_id, 1)
    await bench.until_free()
    await bench.manager.resume(bench.project_id, 1, local=True)
    await asyncio.sleep(0.05)
    run = bench.manager.get(bench.project_id, 1)
    assert (waiting_approvals(run), run.tasks["b"].status) == (["s"], "pending")


@pytest.mark.parametrize("stop", ["pause", "end"])
async def test_a_stop_holds_also_when_it_cannot_be_saved(bench: Bench, monkeypatch, stop: str) -> None:
    bench.factory.outputs += [PlannedOutput("a", delay=0.2), *say("B")]
    await bench.start(definition(task("a"), task("b")))
    await bench.until(lambda run: run.tasks["a"].active())
    with monkeypatch.context() as full:
        _full_disk(full)
        _full_disk(full, "clear_active_workflow_run")
        await getattr(bench.manager, stop)(bench.project_id, 1)
        await bench.until_free()
    run = bench.manager.get(bench.project_id, 1)
    assert (run.status, run.reason, len(bench.factory.calls)) == (
        "paused", "Delibra could not save how far this run got", 1)
    await bench.manager.end(bench.project_id, 1)
    assert (bench.manager.get(bench.project_id, 1).status, bench.store.active_workflow_run_id()) == ("stopped", None)


async def test_only_a_turn_without_code_execution_is_held_to_its_folders(bench: Bench, monkeypatch) -> None:
    for name in ("notes", "data"):
        (bench.store.project_path / name).mkdir()
    ann = bench.store.load_session(LEAD)
    ann.writable_roots = ["notes", "data"]
    bench.store.save_session(ann)
    assert set(bench.manager.written(bench.store, ann)) == {"notes", "data"}
    monkeypatch.setattr("app.workflow_manager.code_execution_in_effect", lambda *_args: True)
    assert bench.manager.written(bench.store, ann) is None
