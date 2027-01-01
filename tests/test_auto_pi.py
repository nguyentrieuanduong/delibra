"""Pi agents in an Auto run: approval at its start, waiting, stopping, and going on after a refusal."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest

from app.auto import AutoManager
from app.model_servers import remove_server
from app.models import AutoContextPolicy
from app.storage import ConflictError, ProjectStore, StorageError
from tests.pi_agents import Setup, calls, pass_test, pi_agent
from tests.test_auto import wait_for_active_auto_key, wait_for_auto_terminal
from tests.test_pi_sandbox import SERVER

NEW = replace(SERVER, url="http://192.168.1.11:8080/v1")
IDS = ["a" * 32, "b" * 32]


def auto(tmp_path: Path, monkeypatch) -> tuple[Setup, AutoManager]:
    setup = Setup(tmp_path, monkeypatch)
    setup.store.create_session(pi_agent("Two", "b"))
    runner = setup.runner
    return setup, AutoManager(registry=setup.registry, locks=runner.locks, settings=runner.settings, runner=runner)


async def create(setup: Setup, manager: AutoManager, topic: str = "Topic", **more):
    return await manager.create(setup.project.id, topic=topic, participant_ids=IDS, agreement_policy="all_agree",
                                **{"max_cycles": 1, "preparation_enabled": False, **more})


@pytest.mark.asyncio
async def test_a_run_of_pi_agents(tmp_path: Path, monkeypatch) -> None:
    setup, manager = auto(tmp_path, monkeypatch)
    await setup.reply("Hi")
    chat = setup.agent().cli_session_id
    record = await wait_for_auto_terminal(manager, setup.project.id, (await create(setup, manager, preparation_enabled=True)).id)
    assert (record.status, len(record.preparations), len(record.discussion)) == ("converged", 2, 2)
    assert [setup.agent(letter).server_url for letter in "ab"] == [SERVER.url] * 2
    # As for the other CLIs: a run's turns keep no session, and after a discussion the chat goes on from the saved history.
    assert all("--no-session" in call["argv"] for call in calls(tmp_path)[1:]) and setup.agent().cli_session_id is None
    await setup.reply("Go on")
    assert setup.agent().cli_session_id not in (None, chat)


@pytest.mark.asyncio
async def test_a_run_starts_only_when_every_pi_agent_can(tmp_path: Path, monkeypatch) -> None:
    setup, manager = auto(tmp_path, monkeypatch)
    pass_test(setup.home, SERVER, setup.tools, ok=False)
    with pytest.raises(StorageError, match="Pia: the last test of qwen .* failed"):
        await create(setup, manager)
    pass_test(setup.home, SERVER, setup.tools)
    agent = setup.agent("b")
    agent.server_url = NEW.url
    setup.store.save_session(agent)
    with pytest.raises(StorageError, match="Two: the address .* Continue here"):
        await create(setup, manager)
    assert setup.store.active_auto_run_id() is None and calls(tmp_path) == []
    assert setup.agent().server_url == ""  # nobody is changed by a refused start


@pytest.mark.asyncio
async def test_a_waiting_turn_of_a_run_can_be_stopped(tmp_path: Path, monkeypatch) -> None:
    setup, manager = auto(tmp_path, monkeypatch)
    other = setup.runner.pi.places.place(SERVER.url, asyncio.Event(), print)
    await other.__aenter__()  # another project's turn has the only place
    run = await create(setup, manager)
    key = await wait_for_active_auto_key(manager, setup.project.id, run.id)
    async with asyncio.timeout(5):
        while not setup.runner._active[key].replay:
            await asyncio.sleep(0.01)
        assert setup.runner.waiting(key)
        await manager.stop(setup.project.id, run.id)
    record = await wait_for_auto_terminal(manager, setup.project.id, run.id)
    assert (record.status, setup.agent().rounds[0].status, calls(tmp_path)) == ("stopped", "cancelled", [])
    await other.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_a_run_stopped_by_a_new_address_goes_on_when_the_user_agreed(tmp_path: Path, monkeypatch) -> None:
    setup, manager = auto(tmp_path, monkeypatch)
    run = await create(setup, manager, "HOLD", max_cycles=2)
    async with asyncio.timeout(10):
        while not calls(tmp_path):
            await asyncio.sleep(0.01)
    setup.save(NEW)
    pass_test(setup.home, NEW, setup.tools)
    (tmp_path / "tools/go").touch()
    record = await wait_for_auto_terminal(manager, setup.project.id, run.id)
    assert record.status == "error" and "Continue here" in record.terminal_reason and len(record.discussion) == 1

    async def go_on():
        return await manager.resume(setup.project.id, run.id, max_cycles=2, turn_timeout_seconds=60)

    with pytest.raises(StorageError, match="Continue here"):
        await go_on()
    setup.save(replace(NEW, on_change="continue"))
    await go_on()
    record = await wait_for_auto_terminal(manager, setup.project.id, run.id)
    assert record.status == "converged" and setup.agent("b").server_url == NEW.url
    remove_server(setup.home, SERVER.id)
    with pytest.raises(StorageError, match="was removed"):
        await create(setup, manager)


@pytest.mark.asyncio
async def test_a_stopped_run_goes_on_only_with_the_servers_it_was_started_with(tmp_path: Path, monkeypatch) -> None:
    setup, manager = auto(tmp_path, monkeypatch)
    away = replace(SERVER, id=f"server-{'b' * 32}", name="Away", url="http://192.168.1.12:8080/v1")
    setup.save(away)
    pass_test(setup.home, away, setup.tools)
    run = await create(setup, manager, "HOLD", max_cycles=2)
    async with asyncio.timeout(10):
        while not calls(tmp_path):
            await asyncio.sleep(0.01)
    await manager.stop(setup.project.id, run.id)
    record = await wait_for_auto_terminal(manager, setup.project.id, run.id)
    assert [(item.server, item.server_url) for item in record.participants] == [(SERVER.id, SERVER.url)] * 2
    (tmp_path / "tools/go").touch()

    def choose(server: str) -> None:  # as the page does for an agent without a round
        agent = setup.agent("b")
        assert agent.rounds == []
        agent.server, agent.server_url = server, ""
        setup.store.save_session(agent)

    async def go_on():
        return await manager.resume(setup.project.id, run.id, max_cycles=2, turn_timeout_seconds=60)

    choose(away.id)
    with pytest.raises(StorageError, match="Two now uses another model server"):
        await go_on()
    choose(SERVER.id)  # chosen again, but it has moved since, and nobody agreed to that for this run
    setup.save(NEW)
    pass_test(setup.home, NEW, setup.tools)
    assert (await setup.reply("Hi", "b")).status == "complete"  # its own first chat may go there; the run may not
    assert setup.agent("b").server_url == NEW.url
    made = len(calls(tmp_path))
    agree = partial(manager.continue_on_server, setup.project.id, run.id)
    with pytest.raises(StorageError, match="Pia: the address .* Continue Auto"):
        await go_on()
    await agree("a" * 32, NEW.url)
    assert setup.agent().server_url == NEW.url  # its chat is part of the run's material
    with pytest.raises(StorageError, match="Two: the address .* Continue Auto"):
        await go_on()
    with pytest.raises(ConflictError, match="changed again"):
        await agree("b" * 32, SERVER.url)
    with pytest.raises(StorageError, match="not in this run"):
        await agree("c" * 32, NEW.url)
    assert len(calls(tmp_path)) == made
    await agree("b" * 32, NEW.url)
    assert [item.server_url for item in manager.get(setup.project.id, run.id).participants] == [NEW.url] * 2
    await go_on()
    record = await wait_for_auto_terminal(manager, setup.project.id, run.id)
    assert record.status == "converged"


@pytest.mark.asyncio
@pytest.mark.parametrize("waits", [False, True])
async def test_a_run_remembers_an_address_it_went_to_by_itself(tmp_path: Path, monkeypatch, waits: bool) -> None:
    setup, manager = auto(tmp_path, monkeypatch)
    other = setup.runner.pi.places.place(SERVER.url, asyncio.Event(), print)
    if waits:  # moved while the first turn waits; otherwise between two turns
        await other.__aenter__()
    run = await create(setup, manager, "HOLD", max_cycles=2)
    async with asyncio.timeout(10):
        while not (calls(tmp_path) or waits and setup.runner._active):
            await asyncio.sleep(0.01)
    follows = replace(NEW, on_change="continue")
    setup.save(follows)
    pass_test(setup.home, follows, setup.tools)
    (tmp_path / "tools/go").touch()
    if waits:
        await other.__aexit__(None, None, None)
    record = await wait_for_auto_terminal(manager, setup.project.id, run.id)
    assert record.status == "converged"
    assert [item.server_url for item in record.participants] == [NEW.url if waits else SERVER.url, NEW.url]


@pytest.mark.asyncio
async def test_a_failed_summary_does_not_stop_a_run(tmp_path: Path, monkeypatch) -> None:
    # Nothing is lost by it, so the run goes on with the whole discussion, as for the other CLIs.
    setup, manager = auto(tmp_path, monkeypatch)
    setup.runner.settings = manager.settings = replace(setup.runner.settings, auto_turn_retries=0)
    (tmp_path / "tools/no-summary").touch()
    run = await create(setup, manager, "Not yet", max_cycles=2,
                       context_policy=AutoContextPolicy(mode="compact", unit="cycles", interval=1))
    record = await wait_for_auto_terminal(manager, setup.project.id, run.id)
    assert (record.status, len(record.discussion), record.summaries) == ("limit_reached", 4, [])
    assert [item.outcome for item in record.compaction_attempts] == ["failed"]
    assert "the server is full" in record.compaction_attempts[0].warning


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", ["context", "save_auto_run", "save_session"])
async def test_a_refused_turn_approves_no_address_for_the_chat(tmp_path: Path, monkeypatch, refused: str) -> None:
    setup, manager = auto(tmp_path, monkeypatch)
    await setup.reply("Hi")
    other = setup.runner.pi.places.place(SERVER.url, asyncio.Event(), print)
    await other.__aenter__()
    run = await create(setup, manager)
    key = await wait_for_active_auto_key(manager, setup.project.id, run.id)
    async with asyncio.timeout(5):
        while not setup.runner._active[key].replay:
            await asyncio.sleep(0.01)
    moved = replace(NEW, on_change="continue", context=NEW.context * (2 if refused == "context" else 1))
    setup.save(moved)
    pass_test(setup.home, moved, setup.tools)
    if refused != "context":
        real = getattr(ProjectStore, refused)

        def full(store: ProjectStore, saved, **more) -> None:
            if NEW.url in (item.server_url for item in getattr(saved, "participants", [saved])):
                raise StorageError("No space left")
            real(store, saved, **more)

        monkeypatch.setattr(ProjectStore, refused, full)
    await other.__aexit__(None, None, None)
    record = await wait_for_auto_terminal(manager, setup.project.id, run.id)
    assert record.status not in ("converged", "max_cycles") and len(calls(tmp_path)) == 1
    # The address was not accepted, or could not be saved: neither the run nor the chat may go there unasked later.
    assert record.participants[0].server_url == setup.agent().server_url == SERVER.url
