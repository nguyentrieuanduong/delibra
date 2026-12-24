"""The branches of a turn's start that no other test reaches (core restructure, RS-D4)."""

from __future__ import annotations

import asyncio
from hashlib import sha256
from pathlib import Path

import pytest

from app import runner as runner_module
from app.models import RunKey, SourceDescriptor
from app.runner import RunManager, RunRequest, SessionBusy
from app.storage import OwnershipError, ProjectStore, StorageError
from tests.test_runner import (
    RecordingDownloads, auto_run_request, code_project, create_runner_auto_record, enable_chat_downloads, mcp_service,
    qualify_chat_for_mcp, session, setup_manager,
)

__all__ = ["mcp_service"]  # the fixture


def refuse_running_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    """The disk is full when the new round is saved into its agent."""

    save = ProjectStore.save_session

    def refuse(store, config, **options):
        if config.status == "running":
            raise StorageError("disk full")
        return save(store, config, **options)

    monkeypatch.setattr(ProjectStore, "save_session", refuse)


def assert_no_round(manager, store: ProjectStore, session_id: str, round_n: int) -> None:
    assert not manager._active
    saved = store.load_session(session_id)
    assert saved.status != "running" and all(record.n != round_n for record in saved.rounds)
    assert not list(store.rounds_dir(session_id).glob(f"round-{round_n:02d}.*"))
    assert not (store.workspace_dir(session_id) / "inputs" / f"round-{round_n:02d}").exists()


@pytest.mark.asyncio
async def test_a_chat_round_that_cannot_be_saved_leaves_nothing_behind(tmp_path: Path, monkeypatch) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    await manager.wait(await manager.start(project_id, session_id, "First"))
    refuse_running_sessions(monkeypatch)

    with pytest.raises(StorageError, match="disk full"):
        await manager.start(project_id, session_id, "Second", force_stateless=True)  # stages history

    assert_no_round(manager, store, session_id, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("rollback_fails", [False, True])
async def test_an_auto_round_that_cannot_be_saved_ends_the_run(
    tmp_path: Path, monkeypatch, caplog, rollback_fails: bool,
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    record = create_runner_auto_record(store, session_id, status="preparing")
    refuse_running_sessions(monkeypatch)
    save = ProjectStore.save_auto_run

    def refuse_the_rollback(self, run):
        if rollback_fails and run.status == "error":
            raise StorageError("disk still full")
        return save(self, run)

    monkeypatch.setattr(ProjectStore, "save_auto_run", refuse_the_rollback)
    async with manager.locks.registry_project_sessions(project_id, [session_id]):
        with pytest.raises(StorageError, match="disk full"):  # the first reason, not the rollback's
            await manager.start_auto_locked(
                project_id, session_id, auto_run_request(store, record, phase="preparation"))

    assert_no_round(manager, store, session_id, 1)
    saved = store.load_auto_run(record.id)
    if rollback_fails:
        assert "Failed to roll back Auto state" in caplog.text
    else:
        assert (saved.status, saved.terminal_reason) == ("error", "failed to persist Auto round")
        assert saved.active_key is None and saved.active_timeout is None


async def _retry_of_a_pass(tmp_path: Path, **source):
    manager, project_id, session_id, store = setup_manager(tmp_path)
    other = session("b" * 32)
    store.create_session(other)
    await manager.wait(await manager.start(project_id, other.id, "Source"))
    digest = sha256((store.rounds_dir(other.id) / "round-01.md").read_bytes()).hexdigest()
    staged = "inputs/round-01/source.md"
    fields = {"type": "pass", "from_session": other.id, "from_round": 1, "staged_file": staged,
              "source_sha256": digest, **source}
    request = RunRequest(prompt=f"Read {staged}", source=SourceDescriptor(**fields), force_stateless=True,
                         expected_source_sha256=digest)

    async def start():
        async with manager.locks.registry_project_sessions(project_id, [session_id, other.id]):
            return await manager._start_locked(project_id, session_id, request)

    return manager, store, session_id, start


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [{"type": "user"}, {"source_sha256": "0" * 64}, {"staged_file": None}])
async def test_a_retry_with_an_incomplete_source_is_refused(tmp_path: Path, source) -> None:
    manager, store, session_id, start = await _retry_of_a_pass(tmp_path, **source)

    with pytest.raises(StorageError, match="retry source provenance is incomplete"):
        await start()

    assert_no_round(manager, store, session_id, 1)


@pytest.mark.asyncio
async def test_a_retry_whose_source_cannot_be_read_safely_is_refused(tmp_path: Path, monkeypatch) -> None:
    manager, store, session_id, start = await _retry_of_a_pass(tmp_path)

    def refuse(*_args, **_options):
        raise OwnershipError("a link")

    monkeypatch.setattr(runner_module, "safe_copy_file", refuse)
    with pytest.raises(StorageError, match="retry source is unavailable"):
        await start()

    assert_no_round(manager, store, session_id, 1)


@pytest.mark.asyncio
async def test_a_codex_code_chat_runs_from_history_when_its_cli_cannot_resume_with_the_profile(
    tmp_path: Path, monkeypatch,
) -> None:
    from app.coding import CODE_EXECUTION_VERIFIED_VERSIONS

    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)
    monkeypatch.setitem(CODE_EXECUTION_VERIFIED_VERSIONS, "codex", "1")
    monkeypatch.setattr(runner_module, "CODEX_RESUME_WITH_PROFILE", False)
    config = store.load_session(session_id)
    config.agent, config.cli_session_id = "codex", "native-session"
    store.save_session(config)

    await manager.wait(await manager.start(project_id, session_id, "Plot it"))

    assert (contexts[0].resume_strategy, contexts[0].resume_id) == ("stateless", None)


@pytest.mark.asyncio
async def test_nothing_runs_between_the_channel_decision_and_the_registration(
    tmp_path: Path, monkeypatch, mcp_service,
) -> None:
    """R15: the listener state and the setting that decided are the ones registered."""

    qualify_chat_for_mcp(monkeypatch, "fake")
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="mcp-ask")
    enable_chat_downloads(store)
    manager.downloads, manager.mcp = RecordingDownloads(), mcp_service
    decide, register = manager._chat_channel, mcp_service.register
    other_work: list[str] = []
    seen: list[list[str]] = []

    async def decided(*args):
        choice = await decide(*args)
        asyncio.get_running_loop().call_soon(other_work.append, "ran")
        return choice

    def registering(**options):
        seen.append(list(other_work))
        return register(**options)

    monkeypatch.setattr(manager, "_chat_channel", decided)
    monkeypatch.setattr(mcp_service, "register", registering)
    await manager.wait(await manager.start(project_id, session_id, "Hi"))

    assert seen == [[]]


@pytest.mark.asyncio
async def test_tools_registered_before_a_failed_start_are_forgotten(tmp_path: Path, monkeypatch, mcp_service) -> None:
    qualify_chat_for_mcp(monkeypatch, "fake")
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="mcp-ask")
    enable_chat_downloads(store)
    manager.downloads, manager.mcp = RecordingDownloads(), mcp_service
    registered = []
    register = mcp_service.register
    monkeypatch.setattr(mcp_service, "register", lambda **options: registered.append(register(**options)) or registered[-1])
    refuse_running_sessions(monkeypatch)

    with pytest.raises(StorageError, match="disk full"):
        await manager.start(project_id, session_id, "Hi")

    assert len(registered) == 1 and mcp_service._turns == {}
    assert_no_round(manager, store, session_id, 1)


@pytest.mark.asyncio
async def test_a_docker_warning_is_dropped_when_the_reply_runs_no_code(tmp_path: Path) -> None:
    """Code execution was switched off between the lease and the lock."""

    manager, project_id, session_id, _store = setup_manager(tmp_path)
    async with manager.locks.registry_project_sessions(project_id, [session_id]):
        key = await manager._start_locked(
            project_id, session_id, RunRequest(prompt="Hi", docker_warning="Docker unavailable: x"))

    assert (await manager.wait(key)).warnings == []


def lose_the_agents_folder_after_the_save(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every folder lookup fails from the save of the new round until its turn is supervised."""

    armed: list[str] = []
    save, locate, supervise = ProjectStore.save_session, ProjectStore.session_dir, RunManager._spawn_and_supervise

    def saved(store, config, **options):
        result = save(store, config, **options)
        if config.status == "running":
            armed.append(config.id)
        return result

    def lookup(store, session_id):
        if armed:
            raise StorageError("folder check failed")
        return locate(store, session_id)

    async def supervised(self, *args, **kwargs):
        reached.extend(armed)
        armed.clear()
        return await supervise(self, *args, **kwargs)

    reached: list[str] = []
    monkeypatch.setattr(ProjectStore, "save_session", saved)
    monkeypatch.setattr(ProjectStore, "session_dir", lookup)
    monkeypatch.setattr(RunManager, "_spawn_and_supervise", supervised)
    return reached


@pytest.mark.asyncio
async def test_a_saved_chat_round_always_gets_its_supervisor(tmp_path: Path, monkeypatch) -> None:
    """Nothing that can fail may run between the save and the active turn: the agent would stay busy."""

    manager, project_id, session_id, store = setup_manager(tmp_path)
    reached = lose_the_agents_folder_after_the_save(monkeypatch)

    for prompt in ("First", "Second"):
        record = await manager.wait(await manager.start(project_id, session_id, prompt))
        assert record.status == "complete"

    assert reached == [session_id, session_id]
    assert store.load_session(session_id).status == "idle" and not manager._active


@pytest.mark.asyncio
async def test_a_saved_auto_round_always_gets_its_supervisor(tmp_path: Path, monkeypatch) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    run = create_runner_auto_record(store, session_id, status="preparing")
    reached = lose_the_agents_folder_after_the_save(monkeypatch)

    async with manager.locks.registry_project_sessions(project_id, [session_id]):
        key = await manager.start_auto_locked(project_id, session_id, auto_run_request(store, run, phase="preparation"))
        assert store.load_auto_run(run.id).active_key == key and key in manager._active
    assert (await manager.wait(key)).status == "complete"

    assert reached == [session_id]
    assert store.load_session(session_id).status == "idle" and not manager._active


@pytest.mark.asyncio
async def test_a_round_starts_when_its_setup_is_done(tmp_path: Path, monkeypatch) -> None:
    """The round's start time is taken after the project's time limit is read, not before."""

    manager, project_id, session_id, _store = setup_manager(tmp_path)
    clock, limit = ["2026-01-01T00:00:00Z"], ProjectStore.effective_turn_timeout_seconds

    def slow_limit(store, *args, **options):
        clock[0] = "2026-01-01T00:00:05Z"
        return limit(store, *args, **options)

    monkeypatch.setattr(ProjectStore, "effective_turn_timeout_seconds", slow_limit)
    monkeypatch.setattr(runner_module, "utc_now", lambda: clock[0])

    record = await manager.wait(await manager.start(project_id, session_id, "Hi"))

    assert record.started_at == "2026-01-01T00:00:05Z"


@pytest.mark.asyncio
async def test_an_agent_with_an_active_turn_is_busy_whatever_its_saved_status(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    manager._active[RunKey(project_id, session_id, 1)] = object()  # only its key is read
    assert store.load_session(session_id).status == "idle"

    async with manager.locks.registry_project_sessions(project_id, [session_id]):
        with pytest.raises(SessionBusy, match="already has a running agent"):
            await manager._start_locked(project_id, session_id, RunRequest(prompt="Hi"))

    assert not store.load_session(session_id).rounds


@pytest.mark.asyncio
async def test_a_retry_that_names_no_source_is_refused(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    async with manager.locks.registry_project_sessions(project_id, [session_id]):
        with pytest.raises(StorageError, match="retry source provenance is incomplete"):
            await manager._start_locked(
                project_id, session_id, RunRequest(prompt="Hi", expected_source_sha256="0" * 64))

    assert_no_round(manager, store, session_id, 1)
