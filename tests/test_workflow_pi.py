"""Pi agents in a workflow: the run keeps the address it may use, and a waiting turn is part of the run."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path

import pytest
import pytest_asyncio

from app import pi_sessions
from app.model_servers import remove_server
from app.storage import ConflictError, StorageError
from app.turn_setup import STATELESS_CONTINUATION_WARNING
from app.workflow_manager import WorkflowManager
from app.workflow_runs import Decision, WorkflowRunStore
from tests.pi_agents import Setup, calls, closed_files, pass_test, pi_agent, rules
from tests.test_pi_sandbox import SERVER
from tests.test_workflow_manager import Bench, bench, definition, say, task  # noqa: F401
from tests.test_workflow_runs import record

pytestmark = pytest.mark.asyncio
NEW = replace(SERVER, url="http://192.168.1.11:8080/v1")


@pytest_asyncio.fixture
async def pi(tmp_path: Path, monkeypatch):
    setup = Setup(tmp_path, monkeypatch)
    for name, letter in (("Ann", "1"), ("Bob", "2")):
        setup.store.create_session(pi_agent(name, letter))
    manager = WorkflowManager(registry=setup.registry, locks=setup.runner.locks, settings=setup.runner.settings,
                              runner=setup.runner, backoff=lambda _attempt: 0.01)
    yield setup, Bench(manager, None, setup.store, setup.home)
    await manager.shutdown()
    await setup.runner.shutdown()


async def test_a_run_works_on_the_server_it_was_started_with(pi, tmp_path: Path) -> None:
    setup, bench = pi
    run = await bench.start(definition(task("a", "debate"), task("b", agents=["Second"])))
    assert [(item.server, item.server_url) for item in run.agents.values()] == [(SERVER.id, SERVER.url)] * 2
    changed = setup.agent("2")
    changed.server_url = NEW.url  # what the user does with the agent later does not steer the run
    setup.store.save_session(changed)
    run = await bench.until(lambda run: run.status == "done")
    assert len(calls(tmp_path)) == 3 and {turn.verdict for turn in run.tasks["a"].turns} == {"agree"}
    copies = setup.store.list_workflow_sessions()
    assert {(copy.server, copy.server_url) for copy in copies} == {(SERVER.id, SERVER.url)}
    assert setup.agent("1").rounds == []


async def test_a_run_starts_only_when_every_pi_agent_can(pi, tmp_path: Path) -> None:
    setup, bench = pi
    remove_server(setup.home, SERVER.id)
    with pytest.raises(StorageError, match="Ann: its model server was removed"):
        await bench.start(definition(task("a")))
    assert not bench.manager.has_active_project(setup.project.id) and calls(tmp_path) == []


async def test_the_user_lets_a_run_go_on_at_a_new_address(pi, tmp_path: Path) -> None:
    setup, bench = pi
    await bench.start(definition(task("a"), task("b")))
    async with asyncio.timeout(10):
        while not calls(tmp_path):
            await asyncio.sleep(0.01)
    setup.save(NEW)
    pass_test(setup.home, NEW, setup.tools)
    run = await bench.until(lambda run: "paused" in {item.status for item in run.tasks.values()})
    paused = next(key for key, item in run.tasks.items() if item.status == "paused")
    assert "Continue here" in run.tasks[paused].reason and NEW.url in run.tasks[paused].reason
    with pytest.raises(ConflictError, match="changed again"):
        await bench.manager.continue_on_server(setup.project.id, 1, "Lead", SERVER.url)
    await bench.manager.continue_on_server(setup.project.id, 1, "Lead", NEW.url)
    await bench.manager.retry(setup.project.id, 1, paused)
    run = await bench.until(lambda run: run.status == "done")
    assert run.agents["Lead"].server_url == NEW.url and setup.agent("1").server_url == SERVER.url


async def test_a_turn_that_waits_for_the_server_follows_the_run(pi, tmp_path: Path) -> None:
    setup, bench = pi
    other = setup.runner.pi.places.place(SERVER.url, asyncio.Event(), print)
    await other.__aenter__()
    (tmp_path / "project/out").mkdir()
    lead = setup.agent("1")
    lead.writable_roots = ["out"]
    setup.store.save_session(lead)
    await bench.start(definition(task("a")))
    run = await bench.until(lambda run: run.tasks.get("a") and run.tasks["a"].active())
    lead = setup.agent("1")
    lead.writable_roots = []
    setup.store.save_session(lead)  # access taken away while the turn waits
    await other.__aexit__(None, None, None)
    run = await bench.until_task("a", "paused")
    assert "What this agent may use was changed" in run.tasks["a"].reason and calls(tmp_path) == []
    await bench.manager.retry(setup.project.id, 1, "a")
    await bench.until(lambda run: run.status == "done")


async def test_every_file_that_a_turn_is_told_to_read_is_open_to_it(pi, tmp_path: Path) -> None:
    setup, bench = pi
    # Two earlier results: one too long for the material, which then names its file, and the run's own questions.
    setup.runner.settings = bench.manager.settings = replace(setup.runner.settings, stateless_history_limit=1_500)
    await bench.start(definition(task("a", instructions="LONG"), task("b", "chat")))
    await bench.until(lambda run: "b" in run.tasks and run.tasks["b"].status == "chat")
    assert "Left out because of the size limit" in next(Path(calls(tmp_path)[1]["cwd"], "inputs").rglob("*.md")).read_text()
    assert closed_files(tmp_path) == []
    await bench.manager.ask(setup.project.id, 1, "b", None, "More")
    await bench.until(lambda run: len(run.tasks["b"].completed("chat")) == 2)
    assert calls(tmp_path)[2]["prompt"].startswith("More") and closed_files(tmp_path) == []
    first = calls(tmp_path)[0]["cwd"]  # only the reply itself is open, not the other agent's workspace
    assert not any(first.startswith(item + "/") or item == first for item in rules(tmp_path)["filesystem"]["allowRead"][1:]
                   if item != str(tmp_path / "project"))


async def test_a_chat_opens_only_the_files_its_session_was_told_of(pi, tmp_path: Path) -> None:
    setup, bench = pi
    # The earlier result fits into the material now; beside a longer conversation it would not.
    setup.runner.settings = bench.manager.settings = replace(setup.runner.settings, stateless_history_limit=3_400)
    await bench.start(definition(task("a", instructions="LONG"), task("b", "chat")))
    run = await bench.until(lambda run: "b" in run.tasks and run.tasks["b"].status == "chat")
    turn = run.tasks["a"].turns[0]
    reply = str(setup.store.rounds_dir(turn.session_id) / f"round-{turn.round_n:02d}.md")
    assert "Left out" not in next(Path(calls(tmp_path)[1]["cwd"], "inputs").rglob("*.md")).read_text()
    for number in range(2, 7):
        await bench.manager.ask(setup.project.id, 1, "b", None, "More, in some more words than one " * 3)
        await bench.until(lambda run: len(run.tasks["b"].completed("chat")) == number)
        assert reply not in rules(tmp_path)["filesystem"]["allowRead"], number


async def test_a_decision_too_long_for_the_material_is_opened_alone(pi, tmp_path: Path) -> None:
    setup, bench = pi
    setup.runner.settings = bench.manager.settings = replace(setup.runner.settings, stateless_history_limit=2_500)
    await bench.start(definition(task("a", "chat"), task("b", "chat", agents=["Second"])))
    run = await bench.until_task("a", "chat")
    run.tasks["a"].decisions.append(Decision("approve", "yes", "", "", "now", record=record("LONG " * 700)))
    await bench.manager.approve(setup.project.id, 1, "a", shown=1)
    await bench.until(lambda run: "b" in run.tasks and run.tasks["b"].status == "chat")

    def opened() -> list[str]:
        return [Path(item).name for item in rules(tmp_path)["filesystem"]["allowRead"] if "/workflow-runs/" in item]

    kept = next(file for file in (setup.store.root / "workflow-runs/run-1/contexts").iterdir() if file.read_text().startswith("{"))
    assert kept.name in opened() and "run.json" not in opened() and closed_files(tmp_path) == []
    await bench.manager.ask(setup.project.id, 1, "b", None, "More")
    await bench.until(lambda run: len(run.tasks["b"].completed("chat")) == 2)
    assert kept.name in opened() and "run.json" not in opened()


async def test_an_older_version_can_read_a_run_without_pi(bench, tmp_path: Path) -> None:
    bench.factory.outputs += say("x")
    await bench.start(definition(task("a")))
    await bench.until(lambda run: run.status == "done")
    saved = json.loads((tmp_path / "project/.delibra/workflow-runs/run-1/run.json").read_text())
    assert all("server" not in item and "server_url" not in item for item in saved["agents"].values())
    assert all("files" not in turn for turn in saved["tasks"]["a"]["turns"])


async def test_a_run_remembers_every_address_it_went_to(pi, tmp_path: Path) -> None:
    setup, bench = pi

    def move(url: str, on_change: str) -> None:
        server = replace(SERVER, url=url, on_change=on_change)
        setup.save(server)
        pass_test(setup.home, server, setup.tools)

    def saved() -> str:
        return bench.manager.files(setup.project.id).load(1).agents["Lead"].server_url

    await bench.start(definition(task("a", "chat"), task("b")))
    await bench.until_task("a", "chat")
    move(NEW.url, "continue")
    await bench.manager.ask(setup.project.id, 1, "a", None, "More")
    await bench.until(lambda run: len(run.tasks["a"].completed("chat")) == 2)
    assert saved() == NEW.url
    move(SERVER.url, "ask")  # back to the first address, which needs the user's word again
    await bench.until_task("a", "chat")
    await bench.manager.ask(setup.project.id, 1, "a", None, "Again")
    run = await bench.until(lambda run: run.tasks["a"].message_error)
    assert "Continue here" in run.tasks["a"].message_error
    await bench.manager.approve(setup.project.id, 1, "a", shown=2)
    run = await bench.until_task("b", "paused")  # a task that had no turn yet
    assert "Continue here" in run.tasks["b"].reason and len(calls(tmp_path)) == 2
    await bench.manager.continue_on_server(setup.project.id, 1, "Lead", SERVER.url)
    await bench.manager.retry(setup.project.id, 1, "b")
    await bench.until(lambda run: run.status == "done")
    assert len(calls(tmp_path)) == 3 and saved() == SERVER.url


@pytest.mark.parametrize("by", ["user", "itself"])
async def test_an_address_that_could_not_be_saved_is_not_approved(pi, tmp_path: Path, monkeypatch, by: str) -> None:
    setup, bench = pi
    await bench.start(definition(task("a", "chat")))
    await bench.until_task("a", "chat")
    follows = replace(NEW, on_change="ask" if by == "user" else "continue")
    setup.save(follows)
    pass_test(setup.home, follows, setup.tools)
    real = WorkflowRunStore.save

    def full(files: WorkflowRunStore, run) -> None:
        if run.agents["Lead"].server_url == NEW.url:
            raise StorageError("the disk is full")
        real(files, run)

    async def ask() -> str:
        await bench.manager.ask(setup.project.id, 1, "a", None, "More")
        return (await bench.until(lambda run: run.tasks["a"].message_error)).tasks["a"].message_error

    with monkeypatch.context() as broken:
        broken.setattr(WorkflowRunStore, "save", full)
        if by == "user":
            with pytest.raises(StorageError, match="disk is full"):
                await bench.manager.continue_on_server(setup.project.id, 1, "Lead", NEW.url)
        else:
            assert "disk is full" in await ask()
        assert bench.manager.get(setup.project.id, 1).agents["Lead"].server_url == SERVER.url
    setup.save(NEW)
    assert "Continue here" in await ask() and len(calls(tmp_path)) == 1


async def test_a_waiting_turn_follows_the_address_of_its_run(pi, tmp_path: Path) -> None:
    setup, bench = pi
    other = setup.runner.pi.places.place(SERVER.url, asyncio.Event(), print)
    await other.__aenter__()
    await bench.start(definition(task("a")))
    run = await bench.until(lambda run: run.tasks.get("a") and run.tasks["a"].active())
    run.agents["Lead"].server_url = NEW.url  # as a turn beside it leaves it
    await other.__aexit__(None, None, None)
    run = await bench.until_task("a", "paused")
    assert "Continue here" in run.tasks["a"].reason and calls(tmp_path) == []


async def test_a_lost_session_of_a_workflow_chat_goes_on_from_the_saved_history(pi, tmp_path: Path) -> None:
    setup, bench = pi
    await bench.start(definition(task("a", "chat")))
    await bench.until_task("a", "chat")
    copy, = setup.store.list_workflow_sessions()
    for file in pi_sessions.folder(setup.home, SERVER.id, setup.project.id, copy.id).iterdir():
        file.unlink()
    await bench.manager.ask(setup.project.id, 1, "a", None, "More")
    await bench.until(lambda run: len(run.tasks["a"].completed("chat")) == 2)
    after = setup.store.load_session(copy.id)
    assert STATELESS_CONTINUATION_WARNING in after.rounds[1].warnings and after.cli_session_id not in (None, copy.cli_session_id)
    assert "Staged history files" in calls(tmp_path)[1]["prompt"]


async def test_a_comma_in_an_agents_name_opens_nothing_else(pi, tmp_path: Path) -> None:
    setup, bench = pi
    for name, letter in (("Bea", "3"), ("Bea, QA", "4")):
        setup.store.create_session(pi_agent(name, letter))
    setup.runner.settings = bench.manager.settings = replace(setup.runner.settings, stateless_history_limit=1_500)
    await bench.manager.start(setup.project.id, definition(task("a", instructions="LONG"), task("b", agents=["Second"])), "Topic",
                              {"Lead": "4" * 32, "Second": "3" * 32}, local=True)
    await bench.until(lambda run: run.status == "done")
    turn = bench.manager.get(setup.project.id, 1).tasks["a"].turns[0]
    reply = setup.store.rounds_dir(turn.session_id) / f"round-{turn.round_n:02d}.md"
    folders = [item for item in rules(tmp_path)["filesystem"]["allowRead"] if "/sessions/Bea" in item]
    assert "Bea, QA" in str(reply) and str(reply) in folders and closed_files(tmp_path) == []
    assert not any(item.endswith("/sessions/Bea") for item in folders)
