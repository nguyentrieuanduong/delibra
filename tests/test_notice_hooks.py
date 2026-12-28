"""Every event is told once, by the code that decides it; what the user did or knows is not."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from functools import partial
import gc
import json
from pathlib import Path
from types import SimpleNamespace
import weakref

import pytest

from app.access_requests import AccessItem, AccessRequest, RequestStore
from app.convert_store import ConversionStore
from app.download_manager import DownloadManager
from app.download_store import DownloadStore
from app.events import EventHub
from app.models import AutoContextPolicy, RateLimitObservation
from app.notices import KINDS, Notices, save_switches
from app.questions import QuestionStore
from app.quota_notices import QuotaNotices
from app.storage import ProjectStore, StorageError
from app.usage import UsageMonitor
from app.workflow_runs import place_state, waiting_approvals
from app.workflows import Workflow
from tests import test_auto as auto
from tests import test_runner as chat
from tests.test_auto import PlannedOutput, _outbox, auto_manager_fixture, wait_for_auto_terminal
from tests.test_notices import due
from tests.test_download_manager import FakeFetcher, drain, drop, setup
from tests.test_workflow_branching import on_page, study
from tests.test_workflow_manager import LEAD, SECOND, bench, definition, say, task  # noqa: F401 (bench: fixture)

pytestmark = pytest.mark.asyncio


def listen(*reporters, registry=None, home=None, batch_seconds: float = 0.01) -> Notices:
    first = reporters[0]
    notices = Notices(home or first.settings.home, registry or first.registry, EventHub(), batch_seconds=batch_seconds)
    for reporter in reporters:
        reporter.notices = notices
    return notices


def told(notices: Notices) -> list[tuple[str, str]]:
    return [(item.kind, item.body) for item in due(notices, 0)]


def used_up(provider: str = "fake") -> RateLimitObservation:
    now = datetime.now(timezone.utc)
    return RateLimitObservation(provider=provider, account_key="default", window="five_hour", used_percent=94.0,
                                status="unknown", resets_at=now + timedelta(hours=1), observed_at=now,
                                source="codex_rollout_token_count")


async def run_auto(tmp_path, *outputs, before=lambda manager: None, max_cycles: int = 1,
                   preparation: bool = False):
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(tmp_path, list(outputs), run_timeout=30)
    notices = listen(manager, manager.runner)
    before(manager)
    created = await manager.create(project_id, topic="T", participant_ids=session_ids, agreement_policy="all_agree",
                                   max_cycles=max_cycles, preparation_enabled=preparation)
    return manager, notices, await wait_for_auto_terminal(manager, project_id, created.id)


@pytest.mark.parametrize("outputs, expected", [
    ([PlannedOutput("A", "agree"), PlannedOutput("B", "agree")], "Converged"),
    ([PlannedOutput("A"), PlannedOutput("B")], "Reached its cycle limit"),
    ([PlannedOutput("secret detail", provider_error=True)], "Failed"),
])
async def test_an_auto_run_tells_how_it_ended(tmp_path, outputs, expected) -> None:
    _, notices, _ = await run_auto(tmp_path, *outputs)
    assert told(notices) == [("ended", expected)]
    assert due(notices, 0)[0].title == "Auto manager · Auto 1"


@pytest.mark.parametrize("muted", [False, True])
async def test_a_blocking_question_is_told_when_asked_and_its_pause_is_silent(tmp_path, muted: bool) -> None:
    def before(manager) -> None:
        if muted:
            save_switches(manager.settings.home, {kind: kind != "input" for kind in KINDS})

    _, notices, record = await run_auto(tmp_path, PlannedOutput("A", outbox=_outbox(
        {"question": "Where?", "blocking": True}, {"question": "One?"}, {"question": "Two?"})),
        before=before, max_cycles=2)
    assert record.status == "stopped"
    assert told(notices) == [*([] if muted else [("input", "Agent 1 needs your answer to a question")]),
                             ("question", "Agent 1 asked several questions")]


async def test_a_question_is_told_while_the_turn_works_and_not_replayed_once_answered(tmp_path) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", outbox=_outbox({"question": "Where?", "blocking": True}), shell=auto._HOLD_TURN),
                   PlannedOutput("B")], run_timeout=30)
    notices = listen(manager, manager.runner)
    run = asyncio.create_task(auto._one_cycle(manager, project_id, session_ids))
    seen: list = []

    def answer(questions) -> None:
        seen.extend(told(notices))
        questions.answer("Q1", "Staging")

    await auto._settle_mid_turn(manager, store, session_ids[0], 1, answer)
    await run
    assert seen == [("input", "Agent 1 needs your answer to a question")]
    notices._clock = lambda: notices._kept[0].sent + 20
    assert "input" not in [kind for kind, _ in told(notices)]


async def test_what_the_user_stops_is_silent(tmp_path) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", shell=auto._HOLD_TURN)], run_timeout=30)
    notices = listen(manager, manager.runner)
    created = await manager.create(project_id, topic="T", participant_ids=session_ids, agreement_policy="all_agree",
                                   max_cycles=1, preparation_enabled=False)
    await asyncio.sleep(0.3)
    assert (await manager.stop(project_id, created.id)).status == "stopped"
    assert told(notices) == []


class Unwatched:
    """The question file is found only when the turn's end is collected."""

    @staticmethod
    async def watch(*_args, **_kwargs) -> None:
        await asyncio.Event().wait()


async def test_a_question_found_after_the_user_stopped_the_run_is_kept_and_silent(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.auto.watch_spool", Unwatched.watch)
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", outbox=_outbox({"question": "Where?", "blocking": True}), shell=auto._HOLD_TURN)],
        run_timeout=30)
    notices = listen(manager, manager.runner)
    created = await manager.create(project_id, topic="T", participant_ids=session_ids, agreement_policy="all_agree",
                                   max_cycles=1, preparation_enabled=False)
    await asyncio.sleep(0.5)
    assert (await manager.stop(project_id, created.id)).status == "stopped"
    assert [item.id for item in QuestionStore(store.root, 65536).load().questions] == ["Q1"]
    assert told(notices) == []


def asking(manager) -> DownloadManager:
    """A download manager that asks this Auto or workflow manager what the user stopped, as in the app."""

    downloads = DownloadManager(manager.settings, {}, fetcher=auto.StubFetcher())
    downloads.stopped_by_user = lambda project_id: partial(
        lambda store, item: manager.stopped_by_user(store, item.auto_run) if item.auto_run else
        manager.stopped_by_user(store, item.agent, item.round_n), ProjectStore(manager.registry.get(project_id)))
    return downloads


def waits_for_approval(downloads: DownloadManager, project: ProjectStore, session_id: str, *, round_n: int) -> None:
    store = DownloadStore(project.root)
    record = store.add("https://arxiv.org/pdf/1", purpose="", filename=None, flags=[], auto_run=None, cycle=None,
                       round_n=round_n, agent=session_id, agent_name="Alpha", folder="downloads")
    store.update(record.id, state="awaiting")
    downloads._awaiting(project.project.id, store, record.id)


async def held_run(manager, project_id: str, session_ids: list[str]):
    created = await manager.create(project_id, topic="T", participant_ids=session_ids, agreement_policy="all_agree",
                                   max_cycles=1, preparation_enabled=False)
    await asyncio.sleep(0.6)
    return created


async def test_an_access_request_found_after_the_user_stopped_the_run_is_kept_and_silent(tmp_path, monkeypatch) -> None:
    async def unwatched(_folder, _harvest, stop, **_options) -> None:
        await stop.wait()

    monkeypatch.setattr("app.runner.watch_spool", unwatched)
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(tmp_path, [
        PlannedOutput("A", access=auto._access(auto._write("corpus")), shell=auto._HOLD_TURN)], run_timeout=30)
    auto.enable_code(store, monkeypatch, session_ids[0])
    notices = listen(manager, manager.runner)
    created = await held_run(manager, project_id, session_ids)
    assert (await manager.stop(project_id, created.id)).terminal_reason == "stopped by user"
    assert [item.pending for item in RequestStore(store).load().requests] == [True]
    assert told(notices) == []


@pytest.mark.parametrize("found", ["before the stop", "after the stop"])
async def test_a_download_of_a_turn_the_user_stopped_waits_silently(tmp_path, monkeypatch, found: str) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(tmp_path, [
        PlannedOutput("A", downloads=(auto.request_file("https://arxiv.org/pdf/1"),), shell=auto._HOLD_TURN)],
        run_timeout=30)
    auto.enable_downloads(store, approval="manual")
    manager.downloads = manager.runner.downloads = asking(manager)
    if found == "after the stop":
        monkeypatch.setattr(DownloadManager, "_watch", Unwatched.watch)
    notices = listen(manager, manager.runner, manager.downloads, batch_seconds=1.5)
    created = await held_run(manager, project_id, session_ids)
    assert bool(DownloadStore(store.root).load().requests) is (found == "before the stop")
    await manager.stop(project_id, created.id)
    await asyncio.sleep(1.7)
    assert [item.state for item in DownloadStore(store.root).load().requests] == ["awaiting"]
    assert told(notices) == []


async def test_a_stop_also_silences_the_downloads_of_the_runs_earlier_turns(tmp_path) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(tmp_path, [
        PlannedOutput("A", downloads=(auto.request_file("https://arxiv.org/pdf/1"),)),
        PlannedOutput("B", shell=auto._HOLD_TURN)], run_timeout=30)
    auto.enable_downloads(store, approval="manual")
    manager.downloads = manager.runner.downloads = asking(manager)
    notices = listen(manager, manager.runner, manager.downloads, batch_seconds=2.5)
    created = await manager.create(project_id, topic="T", participant_ids=session_ids, agreement_policy="all_agree",
                                   max_cycles=1, preparation_enabled=False, pause_on_blocking_questions=False)
    async with asyncio.timeout(2):
        while (key := manager.get(project_id, created.id).active_key) is None or key.session_id != session_ids[1]:
            await asyncio.sleep(0.02)
    await asyncio.sleep(0.2)
    await manager.stop(project_id, created.id)
    assert [item.state for item in DownloadStore(store.root).load().requests] == ["awaiting"]
    await asyncio.sleep(2.7)
    assert told(notices) == []


@pytest.mark.parametrize("output, reason", [
    (dict(content="q", failure_mode="quota-stderr"), "paused: provider quota exhausted"),
    (dict(content="x", provider_error=True), ""),
    (dict(content="A"), "stopped after the current turn by user"),
], ids=["quota", "error", "no failure"])
async def test_a_turn_that_ends_after_a_graceful_stop_is_silent(tmp_path, output, reason: str) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput(**output, shell=auto._HOLD_TURN)], run_timeout=30)
    notices, waiting = listen(manager, manager.runner), []
    manager.quota_notices = SimpleNamespace(stopped=lambda **stop: waiting.append(stop))
    created = await held_run(manager, project_id, session_ids)
    await manager.request_stop_after_turn(project_id, created.id)
    (store.workspace_dir(session_ids[0]) / "release-turn").touch()
    record = await wait_for_auto_terminal(manager, project_id, created.id)
    assert record.status in ("stopped", "error") and record.terminal_reason.startswith(reason)
    assert (told(notices), waiting) == ([], [])


async def test_a_stop_whose_round_cannot_be_saved_is_silent(tmp_path, monkeypatch) -> None:
    async def broken(*_args) -> None:
        raise RuntimeError("disk full")

    (tmp_path / "auto").mkdir()
    manager, _factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path / "auto", [PlannedOutput("A", shell=auto._HOLD_TURN)], run_timeout=30)
    notices = listen(manager, manager.runner)
    created = await held_run(manager, project_id, session_ids)
    monkeypatch.setattr("app.runner.RunManager._finalize_locked", broken)
    with suppress(RuntimeError):
        await manager.stop(project_id, created.id)
    assert (await wait_for_auto_terminal(manager, project_id, created.id)).stop_requested
    assert told(notices) == []

    monkeypatch.setattr("app.runner.REPLY_SECONDS", 0.0)
    (tmp_path / "chat").mkdir()
    runner, project_id, session_id, _ = chat.setup_manager(tmp_path / "chat", mode="sleep")
    notices = listen(runner)
    key = await runner.start(project_id, session_id, "Hello")
    await asyncio.sleep(0.3)
    with suppress(RuntimeError):
        await runner.cancel(key)
    await asyncio.sleep(0.1)
    assert told(notices) == []


async def test_a_graceful_stop_during_the_quota_check_is_the_users_stop(tmp_path) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("must not run")], run_timeout=30)
    notices, waiting = listen(manager, manager.runner), []
    manager.quota_notices = SimpleNamespace(stopped=lambda **stop: waiting.append(stop))
    checking, answer = asyncio.Event(), asyncio.Event()

    async def held(*_args):
        checking.set()
        await answer.wait()
        return used_up()

    manager.runner.quota_pause_observation = held
    created = await manager.create(project_id, topic="T", participant_ids=session_ids, agreement_policy="all_agree",
                                   max_cycles=1, preparation_enabled=False)
    await checking.wait()
    await manager.request_stop_after_turn(project_id, created.id)
    answer.set()
    record = await wait_for_auto_terminal(manager, project_id, created.id)
    assert (record.status, record.terminal_reason, record.quota_pause) == (
        "stopped", "stopped after the current turn by user", None)
    assert (told(notices), waiting) == ([], [])


@pytest.mark.parametrize("refused", [False, True], ids=["known before the turn", "refused by the provider"])
async def test_a_quota_stop_is_told_and_waits_for_its_window(tmp_path, refused: bool) -> None:
    waiting: list = []

    def before(manager) -> None:
        manager.quota_notices = SimpleNamespace(stopped=lambda **stop: waiting.append(stop))
        manager.runner.usage.record(used_up())
        if refused:
            async def unknown(*_args):
                return None
            manager.runner.quota_pause_observation = unknown

    manager, notices, record = await run_auto(
        tmp_path, PlannedOutput("quota", failure_mode="quota-stderr"), before=before)
    assert told(notices) == [("quota_paused", "Stopped: quota limit reached")]
    entry = {"run": record.id, "project": record.project_id, "stop": waiting[0]["stop"]}
    assert waiting[0]["window"].key == ("fake", "default", "five_hour")
    assert manager.stopped_by_quota(entry)
    assert not manager.stopped_by_quota({**entry, "stop": "an earlier stop"})
    assert not manager.stopped_by_quota({**entry, "run": "f" * 32})

    # The run is what counts, not where its folder is: it can still be continued after a move.
    moved = tmp_path / "moved"
    Path(manager.registry.get(record.project_id).path).rename(moved)
    manager.registry.rebind(record.project_id, moved)
    assert manager.stopped_by_quota(entry)
    manager.registry.unregister(record.project_id)
    assert not manager.stopped_by_quota(entry)


async def test_quota_during_preparation_is_a_quota_stop(tmp_path) -> None:
    def before(manager) -> None:
        manager.quota_notices = SimpleNamespace(stopped=lambda **stop: waiting.append(stop))

    waiting: list = []
    manager, notices, record = await run_auto(
        tmp_path, PlannedOutput("quota", failure_mode="quota-stderr"), before=before, preparation=True)
    assert (record.status, told(notices)) == ("error", [("quota_paused", "Stopped: quota limit reached")])
    assert manager.stopped_by_quota({"run": record.id, "project": record.project_id, "stop": waiting[0]["stop"]})


async def test_quota_while_summarizing_waits_for_the_summarizers_window(tmp_path) -> None:
    asked: list = []
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A"), PlannedOutput("B"), PlannedOutput("quota", failure_mode="quota-stderr")],
        run_timeout=30, agents=("fake", "fake-two"))
    listen(manager, manager.runner)
    manager.quota_notices = SimpleNamespace(stopped=lambda **_: None)
    manager.runner.known_quota_stop = asked.append
    created = await manager.create(
        project_id, topic="T", participant_ids=session_ids, agreement_policy="all_agree", max_cycles=2,
        preparation_enabled=False, context_policy=AutoContextPolicy(
            mode="compact", unit="cycles", interval=1, summarizer=session_ids[1]))
    record = await wait_for_auto_terminal(manager, project_id, created.id)
    assert record.terminal_reason == "paused: provider quota exhausted during compaction"
    assert asked == ["fake-two"]


async def test_a_run_whose_round_could_not_be_saved_is_told_once(tmp_path, monkeypatch) -> None:
    save = ProjectStore.save_session

    def refuse_running(store, config, **options):
        if config.status == "running":
            raise StorageError("disk full")
        return save(store, config, **options)

    monkeypatch.setattr(ProjectStore, "save_session", refuse_running)
    _, notices, record = await run_auto(tmp_path, PlannedOutput("A"))
    await asyncio.sleep(0.05)
    assert (record.status, told(notices)) == ("error", [("ended", "Failed")])


async def test_a_notice_of_an_access_request_does_not_keep_its_contents(tmp_path) -> None:
    manager, _project_id, _session_id, store = chat.setup_manager(tmp_path)
    notices = listen(manager)
    request = AccessRequest("R1", "a", "Alpha", None, None, 1, "2026-12-28T00:00:00Z", True, [
        AccessItem("host", "a.example", "why", None, "pending")])
    manager._access_asked(SimpleNamespace(cancel_requested=False), store, request)
    seen = weakref.ref(request)
    del request
    gc.collect()
    assert told(notices) == [("input", "Alpha asks for access")] and seen() is None


async def test_a_broken_notice_changes_nothing_for_the_work(tmp_path) -> None:
    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("broken")

    def before(manager) -> None:
        manager.notices = manager.runner.notices = manager.quota_notices = Broken()

    manager, _, record = await run_auto(tmp_path, PlannedOutput("A", outbox=_outbox(
        {"question": "Where?", "blocking": True})), before=before, max_cycles=2)
    assert record.terminal_reason == "paused: Agent 1 needs input (Q1)"
    store = QuestionStore(ProjectStore(manager.registry.get(record.project_id)).root, 65536)
    assert [item.id for item in store.load().questions] == ["Q1"]


@pytest.mark.parametrize("mode, seconds, expected", [
    ("success", 0.0, [("reply", "runner test aaaa replied")]),
    ("quota-stderr", 0.0, [("reply", "runner test aaaa could not reply")]),
    ("success", 120.0, []),
])
async def test_only_a_long_chat_reply_is_told(tmp_path, monkeypatch, mode, seconds, expected) -> None:
    monkeypatch.setattr("app.runner.REPLY_SECONDS", seconds)
    manager, project_id, session_id, _store = chat.setup_manager(tmp_path, mode=mode)
    notices = listen(manager)
    await manager.wait(await manager.start(project_id, session_id, "Hello"))
    assert told(notices) == expected
    if expected:
        assert due(notices, 0)[0].url == f"/projects/Runner/chat?agent={session_id}"


async def test_a_long_reply_that_could_not_be_finalized_is_told_once(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.runner.REPLY_SECONDS", 0.0)
    manager, project_id, session_id, _store = chat.setup_manager(tmp_path)
    notices = listen(manager)
    key = await manager.start(project_id, session_id, "Hello")
    monkeypatch.setattr(manager, "_effective_roots", lambda *_: 1 / 0)  # from here on: only finalizing asks
    with pytest.raises(ZeroDivisionError):
        await manager.wait(key)
    await asyncio.sleep(0.05)
    assert told(notices) == [("reply", "runner test aaaa could not reply")]


async def test_downloads_ask_and_fail_in_one_notice_each(tmp_path) -> None:
    class Failing(FakeFetcher):
        async def fetch(self, *args, **kwargs):
            raise RuntimeError("gone")

    manager, turn = setup(tmp_path, fetcher=Failing())
    notices = listen(manager, registry=SimpleNamespace(get=lambda _id: SimpleNamespace(id="p", name="P")))
    manager.begin_turn(turn)
    for name in "ab":
        drop(turn, name, url=f"https://a.example/{name}.pdf", purpose="paper")
    manager.harvest(turn, final=False)
    await drain(manager)
    await asyncio.sleep(0.05)
    assert told(notices) == [("input", "Several downloads wait for your approval")]
    for rid in ("D1", "D2"):
        manager.approve(turn.project_root, turn.store_root, rid)
    await drain(manager)
    await asyncio.sleep(0.05)
    assert told(notices)[1:] == [("failed", "2 downloads failed")]
    await manager.stop_watch(turn)


async def test_a_download_approved_at_once_is_not_told_as_waiting(tmp_path) -> None:
    manager, turn = setup(tmp_path)
    notices = listen(manager, registry=SimpleNamespace(get=lambda _id: SimpleNamespace(id="p", name="P")),
                     batch_seconds=0.05)
    manager.begin_turn(turn)
    drop(turn, "a", url="https://a.example/a.pdf", purpose="paper")
    manager.harvest(turn, final=False)
    manager.approve(turn.project_root, turn.store_root, "D1")
    await drain(manager)
    await asyncio.sleep(0.1)
    assert "input" not in [kind for kind, _ in told(notices)]
    await manager.stop_watch(turn)


async def test_a_request_that_could_not_be_queued_is_told_as_failed(tmp_path, monkeypatch) -> None:
    manager, turn = setup(tmp_path)
    notices = listen(manager, registry=SimpleNamespace(get=lambda _id: SimpleNamespace(id="p", name="P")))
    monkeypatch.setattr(manager, "_after_checks", lambda *_: 1 / 0)
    manager.begin_turn(turn)
    drop(turn, "a", url="https://a.example/a.pdf", purpose="paper")
    manager.harvest(turn, final=False)
    await asyncio.sleep(0.05)
    assert told(notices) == [("failed", "1 download failed")]
    await manager.stop_watch(turn)


@pytest.mark.parametrize("way", ["approved", "model check", "conversion again"])
async def test_work_that_cannot_be_started_later_fails_and_is_told(tmp_path, monkeypatch, way: str) -> None:
    async def allow(_provider, _command, _model, items, *_args, **_kwargs):
        return {rid: ("allow", "") for rid, _url in items}

    manager, turn = setup(tmp_path, approval="automatic" if way == "model check" else "manual",
                          model_check=way == "model check", check=allow)
    notices = listen(manager, registry=SimpleNamespace(get=lambda _id: SimpleNamespace(id="p", name="P")))
    store = DownloadStore(turn.store_root)
    real = manager._start

    def refuse(coroutine):
        coroutine.close()
        raise RuntimeError("no task")

    manager.begin_turn(turn)
    if way != "conversion again":
        monkeypatch.setattr(manager, "_start", refuse)
    drop(turn, "a", url="https://a.example/a.pdf", purpose="paper")
    manager.harvest(turn, final=False)
    await drain(manager)
    if way != "model check":
        manager.approve(turn.project_root, turn.store_root, "D1", "p1")
        await drain(manager)
    if way == "conversion again":
        store.update("D1", convert_state="failed")
        monkeypatch.setattr(manager, "_start", refuse)
        manager.retry_conversion(turn.project_root, turn.store_root, "D1", "p1")
        assert store.get("D1").convert_state == "failed" and not manager.conversion_jobs(turn.store_root)
    else:
        assert store.get("D1").state == "failed"
    await asyncio.sleep(0.05)
    noun = "conversion" if way == "conversion again" else "download"
    assert [body for kind, body in told(notices) if kind == "failed"] == [f"1 {noun} failed"]
    monkeypatch.setattr(manager, "_start", real)
    await manager.stop_watch(turn)


@pytest.mark.parametrize("way", ["automatic", "again", "added file", "by hand"])
async def test_a_conversion_that_cannot_be_registered_fails_and_is_told(tmp_path, monkeypatch, way: str) -> None:
    manager, turn = setup(tmp_path)
    notices = listen(manager, registry=SimpleNamespace(get=lambda _id: SimpleNamespace(id="p", name="P")))
    store = DownloadStore(turn.store_root)
    manager.begin_turn(turn)
    drop(turn, "a", url="https://a.example/a.pdf", purpose="paper")
    manager.harvest(turn, final=False)
    await drain(manager)
    broken = [way == "automatic"]

    def changed() -> None:  # the panel is told after the job is listed
        if broken[0]:
            raise RuntimeError("no queue")

    monkeypatch.setattr(manager._queue, "_on_change", changed)
    store.update("D1", convert=way == "automatic")
    manager.approve(turn.project_root, turn.store_root, "D1", "p1")
    await drain(manager)
    if way in ("again", "added file"):
        store.update("D1", convert_state="failed")
        broken[0] = True
        if way == "again":
            manager.retry_conversion(turn.project_root, turn.store_root, "D1", "p1")
        else:  # what add_file does last
            manager._start_download_conversion("p1", turn.project_root, store, "D1")
    if way == "by hand":
        broken[0] = True
        with pytest.raises(StorageError):
            manager.convert_manual(turn.project_root, turn.store_root, "p1", "raw", "raw/b.pdf")
        assert [item.state for item in ConversionStore(turn.store_root).load()] == ["failed"]
    else:
        assert store.get("D1").convert_state == "failed"
    broken[0] = False
    assert not manager.conversion_jobs(turn.store_root)
    await asyncio.sleep(0.05)
    failed = [body for kind, body in told(notices) if kind == "failed"]
    assert failed == ([] if way == "by hand" else ["1 conversion failed"])
    await manager.stop_watch(turn)


# --- Workflows ----------------------------------------------------------------------------------

async def test_a_workflow_tells_its_waits_and_its_end(bench) -> None:  # noqa: F811
    notices = listen(bench.manager)
    bench.factory.outputs += say("HELLO", "NEXT")
    await bench.start(definition(task("a", "chat"), task("b", approval=True)))
    await bench.until_task("a", "chat")
    await bench.manager.approve(bench.project_id, 1, "a", shown=1)
    await bench.until_task("b", "approval")
    await bench.manager.approve(bench.project_id, 1, "b", shown=1)
    await bench.until(lambda run: run.status == "done")
    await bench.until_free()
    assert [kind for kind, _ in told(notices)] == ["input", "input", "ended"]
    assert due(notices, 0)[-1].body == "Finished"
    # Both waits are over, so a page that comes back hears only the end.
    assert [item.body for item in due(notices, 0, notices.position())] == ["Finished"]
    assert due(notices, 0)[0].url == "/projects/P/workflows/1"


async def test_a_workflow_task_that_stops_is_told_once_and_not_when_the_user_stops_it(bench) -> None:  # noqa: F811
    notices = listen(bench.manager)
    bench.factory.outputs += [PlannedOutput("x", provider_error=True), PlannedOutput("y", shell=auto._HOLD_TURN)]
    await bench.start(definition(task("a")))
    await bench.until_task("a", "paused")
    assert [kind for kind, _ in told(notices)] == ["ended"]
    await bench.manager.retry(bench.project_id, 1, "a")
    await bench.until(lambda run: len(run.tasks["a"].turns) == 2)
    await bench.manager.stop_task(bench.project_id, 1, "a")
    await bench.until_task("a", "paused")
    assert len(told(notices)) == 1


async def test_a_workflow_question_is_told_when_asked_only(bench) -> None:  # noqa: F811
    notices = listen(bench.manager)
    bench.factory.outputs += [PlannedOutput("x", outbox=_outbox({"question": "Where?", "blocking": True}))]
    await bench.start(definition(task("a")))
    await bench.until_task("a", "paused")
    assert [kind for kind, _ in told(notices)] == ["input"]


@pytest.mark.parametrize("how", ["end", "stop_task"])
async def test_a_workflow_question_found_after_a_stop_is_kept_and_silent(bench, monkeypatch, how: str) -> None:  # noqa: F811
    monkeypatch.setattr("app.workflow_manager.watch_spool", Unwatched.watch)
    notices = listen(bench.manager)
    bench.factory.outputs += [PlannedOutput(
        "x", outbox=_outbox({"question": "Where?", "blocking": True}), shell=auto._HOLD_TURN)]
    await bench.start(definition(task("a")))
    await bench.until(lambda run: run.tasks["a"].active())
    await asyncio.sleep(0.5)
    await (bench.manager.end(bench.project_id, 1) if how == "end" else bench.manager.stop_task(bench.project_id, 1, "a"))
    run = bench.manager.get(bench.project_id, 1)
    book = bench.manager.questions(bench.manager.files(bench.project_id), run).load()
    assert [item.id for item in book.questions] == ["Q1"]
    assert told(notices) == []


STOPS = ["nothing", "stop", "end", "end, paused", "decision", "decision, paused", "go back", "close path"]


@pytest.mark.parametrize("how", STOPS)
async def test_a_download_of_workflow_work_the_user_stopped_waits_silently(bench, how: str) -> None:  # noqa: F811
    manager, project_id = bench.manager, bench.project_id
    manager.runner.downloads = asking(manager)
    notices = listen(manager, manager.runner.downloads, batch_seconds=0.6)
    held, decision, task_id = how == "stop", how.startswith("decision"), "a"
    bench.factory.outputs += [PlannedOutput("A", shell=auto._HOLD_TURN)] if held else say("ONE", "TWO", "THREE", "FOUR")
    await bench.start(definition(task("a", "chat", decision=decision), task("b", "chat")))
    if held:
        await bench.until(lambda run: run.tasks["a"].active())
        await asyncio.sleep(0.3)
    else:
        await bench.until_task("a", "chat")
    if how.endswith("paused"):
        await manager.pause(project_id, 1)
        await bench.until_free()
    if how == "go back":
        await manager.approve(project_id, 1, "a", shown=1)
        await bench.until_task("b", "chat")
    if how == "close path":
        await manager.branch(project_id, 1, on_page(bench, "a"), "Second", "explore")
        task_id = "2__a"
        await bench.until_task(task_id, "chat")
    [session_id] = set(manager.get(project_id, 1).tasks[task_id].sessions.values())
    before = len(told(notices))
    store = ProjectStore(manager.registry.get(project_id))
    waits_for_approval(manager.runner.downloads, store, session_id, round_n=1)
    if how == "stop":
        await manager.stop_task(project_id, 1, "a")
    elif how.startswith("end"):
        await manager.end(project_id, 1)
    elif decision:
        await manager.approve(project_id, 1, "a", shown=1, choice="no", action="stop")
    elif how == "go back":
        await manager.go_back(project_id, 1, on_page(bench, "a"), "again", returns=0)
    elif how == "close path":
        await manager.close_path(project_id, 1, 2, "")
    await asyncio.sleep(0.8)
    new = [item for item in told(notices)[before:] if "download" in item[1]]
    assert new == ([("input", "1 download waits for your approval")] if how == "nothing" else [])


WAITS = [("input", "1 download waits for your approval")]


def downloads_told(notices: Notices) -> list[tuple[str, str]]:
    return [item for item in told(notices) if "download" in item[1]]


async def test_a_stopped_reply_in_an_open_workflow_chat_is_silent(bench) -> None:  # noqa: F811
    manager, project_id = bench.manager, bench.project_id
    manager.runner.downloads = asking(manager)
    notices = listen(manager, manager.runner.downloads, batch_seconds=0.6)
    bench.factory.outputs += [*say("ONE"), PlannedOutput("X", shell=auto._HOLD_TURN)]
    await bench.start(definition(task("a", "chat")))
    await bench.until_task("a", "chat")
    await manager.ask(project_id, 1, "a", None, "And?")
    await bench.until(lambda run: run.tasks["a"].active())
    await asyncio.sleep(0.3)
    [session_id] = manager.get(project_id, 1).tasks["a"].sessions.values()
    waits_for_approval(manager.runner.downloads, ProjectStore(manager.registry.get(project_id)), session_id, round_n=2)
    await manager.stop_task(project_id, 1, "a")
    assert manager.get(project_id, 1).tasks["a"].status == "chat"  # the task itself stays open
    await asyncio.sleep(0.8)
    assert downloads_told(notices) == []


@pytest.mark.parametrize("mode", ["chat", "debate"])
@pytest.mark.parametrize("ended", [False, True])
async def test_what_the_user_asks_for_after_a_stop_is_told(bench, mode: str, ended: bool) -> None:  # noqa: F811
    manager, project_id = bench.manager, bench.project_id
    manager.runner.downloads = asking(manager)
    notices = listen(manager, manager.runner.downloads, batch_seconds=0.4)
    bench.factory.outputs += [PlannedOutput("X", shell=auto._HOLD_TURN), *(
        say("Y") if ended else [PlannedOutput("Y", shell="sleep 1.2")])]
    await bench.start(definition(task("a", mode)))
    await bench.until(lambda run: run.tasks["a"].active())
    await asyncio.sleep(0.3)
    session_id = manager.get(project_id, 1).tasks["a"].active()[0].session_id
    store = ProjectStore(manager.registry.get(project_id))
    await manager.stop_task(project_id, 1, "a")
    waits_for_approval(manager.runner.downloads, store, session_id, round_n=1)
    await asyncio.sleep(0.6)
    assert downloads_told(notices) == []
    role = manager.get(project_id, 1).tasks["a"].turns[0].role
    await manager.ask(project_id, 1, "a", role if mode == "debate" else None, "Get the paper")
    await bench.until(lambda run: len(run.tasks["a"].turns) == 2 and (not ended or not run.tasks["a"].active()))
    waits_for_approval(manager.runner.downloads, store, session_id, round_n=2)
    await asyncio.sleep(0.6)
    assert downloads_told(notices) == WAITS


async def test_a_retried_task_wants_its_downloads_again(bench) -> None:  # noqa: F811
    manager, project_id = bench.manager, bench.project_id
    manager.runner.downloads = asking(manager)
    notices = listen(manager, manager.runner.downloads, batch_seconds=1.5)
    bench.factory.outputs += [*say("ONE"), PlannedOutput("TWO", shell=auto._HOLD_TURN),
                              PlannedOutput("TWO", shell="sleep 2")]
    await bench.start(definition(task("a", "debate")))
    await bench.until(lambda run: len(run.tasks["a"].turns) == 2)
    await asyncio.sleep(0.3)
    first = manager.get(project_id, 1).tasks["a"].turns[0]
    waits_for_approval(manager.runner.downloads, ProjectStore(manager.registry.get(project_id)), first.session_id,
                       round_n=first.round_n)
    await manager.stop_task(project_id, 1, "a")
    await manager.retry(project_id, 1, "a")
    await asyncio.sleep(1.6)
    assert downloads_told(notices) == WAITS


async def test_many_downloads_of_one_agent_are_looked_up_once(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store = chat.setup_manager(tmp_path)
    asked, downloads = [], DownloadManager(manager.settings, {}, fetcher=auto.StubFetcher())
    downloads.stopped_by_user = lambda project: asked.append(project) or (
        lambda item: asked.append((item.agent, item.round_n)) or False)
    notices = listen(manager, downloads, batch_seconds=0.2)
    for round_n in [1] * 20 + [2]:
        waits_for_approval(downloads, store, session_id, round_n=round_n)
    await asyncio.sleep(0.4)
    assert downloads_told(notices) == [("input", "Several downloads wait for your approval")]
    assert asked[:3] == [project_id, (session_id, 1), (session_id, 2)] and len(asked) % 3 == 0


@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_download_of_a_cancelled_chat_reply_waits_silently(tmp_path, cancelled: bool) -> None:
    manager, project_id, session_id, store = chat.setup_manager(tmp_path, mode="sleep" if cancelled else "success")
    downloads = DownloadManager(manager.settings, {}, fetcher=auto.StubFetcher())
    downloads.stopped_by_user = lambda _project_id: (
        lambda item: manager.stopped_by_user(store, item.agent, item.round_n))
    notices = listen(manager, downloads, batch_seconds=0.3)
    key = await manager.start(project_id, session_id, "Hello")
    waits_for_approval(downloads, store, session_id, round_n=key.round_n)
    await (manager.cancel(key) if cancelled else manager.wait(key))
    await asyncio.sleep(0.5)
    assert told(notices) == ([] if cancelled else [("input", "1 download waits for your approval")])


async def test_a_download_whose_run_cannot_be_read_is_told(tmp_path) -> None:
    manager, _project_id, session_id, store = chat.setup_manager(tmp_path)
    downloads = DownloadManager(manager.settings, {}, fetcher=auto.StubFetcher())
    downloads.stopped_by_user = lambda _project_id: lambda _item: 1 / 0
    notices = listen(manager, downloads, batch_seconds=0.05)
    waits_for_approval(downloads, store, session_id, round_n=1)
    await asyncio.sleep(0.2)
    assert told(notices) == [("input", "1 download waits for your approval")]


async def test_a_run_saved_before_waits_existed_opens_and_is_saved_again(bench) -> None:  # noqa: F811
    bench.factory.outputs += say("HELLO")
    run = await bench.start(definition(task("a", "chat")))
    await bench.until_task("a", "chat")
    await bench.manager.pause(bench.project_id, 1)
    await bench.until_free()
    files = bench.manager.files(bench.project_id)
    path = files.folder(run) / "run.json"
    old = json.loads(path.read_text())
    assert old["tasks"]["a"].pop("waits") == 1
    path.write_text(json.dumps(old))
    again = bench.manager.get(bench.project_id, 1)
    assert again.tasks["a"].waits == 0
    files.save(again)
    assert bench.manager.get(bench.project_id, 1).tasks["a"].status == "chat"


async def test_a_workflow_quota_stop_is_told_and_waits_for_its_window(bench) -> None:  # noqa: F811
    notices = listen(bench.manager)
    quota = QuotaNotices(notices, UsageMonitor(settings=bench.manager.settings, persist=False),
                         bench.manager.settings, bench.manager.stopped_by_quota)
    bench.manager.quota_notices = quota
    bench.manager.runner.usage.record(used_up())
    run = await bench.start(definition(task("a")))
    await bench.until_task("a", "paused")
    assert [kind for kind, _ in told(notices)] == ["quota_paused"]
    (entry,) = quota._waiting
    assert (entry["run"], entry["workflow"]) == (run.id, True) and bench.manager.stopped_by_quota(entry)

    # Retried while the quota is still out: another pause, and a page that comes back hears only that one.
    await bench.manager.retry(bench.project_id, 1, "a")
    await bench.until_task("a", "paused")
    await bench.until(lambda run: run.tasks["a"].waits == 2)
    assert not bench.manager.stopped_by_quota(entry) and bench.manager.stopped_by_quota(quota._waiting[-1])
    assert [item.kind for item in due(notices, 0, notices.position())] == ["quota_paused"]
    # The same pause after a restart, and none once the run has ended.
    await bench.manager.pause(bench.project_id, 1)
    await bench.until_free()
    bench.manager.recover(bench.store)
    assert bench.manager.stopped_by_quota(quota._waiting[-1])
    await bench.manager.end(bench.project_id, 1)
    assert not bench.manager.stopped_by_quota(quota._waiting[-1])
    assert due(notices, 0, notices.position()) == []


@pytest.mark.parametrize("how", ["end", "stop_task"])
async def test_a_stop_during_the_quota_check_is_silent(bench, monkeypatch, how: str) -> None:  # noqa: F811
    notices, waiting = listen(bench.manager), []
    bench.manager.quota_notices = SimpleNamespace(stopped=lambda **stop: waiting.append(stop))
    checking, answer = asyncio.Event(), asyncio.Event()

    async def held(*_args):
        checking.set()
        await answer.wait()
        return used_up()

    monkeypatch.setattr(bench.manager.runner, "quota_pause_observation", held)
    await bench.start(definition(task("a")))
    await checking.wait()
    stop = asyncio.create_task(bench.manager.end(bench.project_id, 1) if how == "end"
                               else bench.manager.stop_task(bench.project_id, 1, "a"))
    await asyncio.sleep(0.05)
    answer.set()
    await stop
    assert (told(notices), waiting) == ([], [])


async def test_a_chat_wait_is_over_once_the_message_is_accepted(bench, monkeypatch) -> None:  # noqa: F811
    notices = listen(bench.manager)
    bench.factory.outputs += say("HELLO", "AGAIN")
    await bench.start(definition(task("a", "chat")))
    await bench.until_task("a", "chat")
    waits = [("input", "A chat task waits for your message")]
    assert [(item.kind, item.body) for item in due(notices, 0, notices.position())] == waits
    going = asyncio.Event()

    async def held(*_args):
        await going.wait()

    monkeypatch.setattr(bench.manager.runner, "quota_pause_observation", held)
    await bench.manager.ask(bench.project_id, 1, "a", None, "And?")
    queued = due(notices, 0, notices.position())
    going.set()  # before any assertion, or the fixture's shutdown would wait for it
    assert queued == []
    await bench.until(lambda run: len(run.tasks["a"].turns) == 2 and run.tasks["a"].status == "chat")
    assert due(notices, 0, notices.position()) == []


async def test_a_question_to_an_agent_leaves_the_tasks_pause_as_it_was(bench) -> None:  # noqa: F811
    notices = listen(bench.manager)
    bench.factory.outputs += say("x", "y", "Because.")
    await bench.start(definition(task("a", "debate", max_cycles=1, prepare=False)))
    await bench.until_task("a", "paused")
    assert told(notices) == [("ended", "A task reached its cycle limit")]
    await bench.manager.ask(bench.project_id, 1, "a", "Lead", "Why?")
    await bench.until(lambda run: run.tasks["a"].completed("follow_up"))
    assert len(due(notices, 0, notices.position())) == 1


async def test_waits_of_an_ended_run_or_a_closed_path_are_not_replayed(bench) -> None:  # noqa: F811
    notices = listen(bench.manager)
    bench.factory.outputs += [*say("A"), PlannedOutput("E", sleep=True)]
    await bench.start(study())
    await bench.until(lambda run: run.tasks["e"].active())
    bench.factory.outputs += [PlannedOutput("x", outbox=_outbox({"question": "Where?", "blocking": True}))]
    await bench.manager.branch(bench.project_id, 1, on_page(bench, "a"), "Mine", "x")
    await bench.until_task("2__a", "paused")
    assert [item.kind for item in due(notices, 0, notices.position())] == ["input"]
    bench.factory.outputs += [PlannedOutput("E", outbox=_outbox({"question": "When?", "blocking": True}))]
    await bench.manager.close_path(bench.project_id, 1, 2, "")
    await bench.until_task("e", "paused")
    assert [item.seq for item in due(notices, 0, notices.position())] == [2]  # only the open path's
    await bench.manager.end(bench.project_id, 1)
    assert due(notices, 0, notices.position()) == []


@pytest.mark.parametrize("broken", ["_waiting_stages", "quota"])
async def test_a_notice_that_cannot_be_made_leaves_the_run_as_it_is(bench, monkeypatch, broken: str) -> None:  # noqa: F811
    listen(bench.manager)
    if broken == "quota":
        monkeypatch.setattr(bench.manager.runner.usage, "report", lambda *_: 1 / 0)
        bench.factory.outputs += [PlannedOutput("quota", failure_mode="quota-stderr")]

        async def unknown(*_args):
            return None
        monkeypatch.setattr(bench.manager.runner, "quota_pause_observation", unknown)
    else:
        monkeypatch.setattr(bench.manager, broken, lambda *_: 1 / 0)
        bench.factory.outputs += say("A")
    await bench.start(definition(task("a")))
    run = await bench.until_task("a", "paused", "done")
    assert (run.tasks["a"].status, run.tasks["a"].pause) == (("paused", "quota") if broken == "quota" else ("done", None))


async def test_a_notice_does_not_keep_its_run_in_memory(bench) -> None:  # noqa: F811
    notices = listen(bench.manager)
    bench.factory.outputs += [PlannedOutput("x", outbox=_outbox({"question": "Where?", "blocking": True})), *say("B")]
    run = weakref.ref(await bench.start(definition(task("a"), task("b", approval=True))))
    await bench.until_task("a", "paused")
    await bench.manager.answer(bench.project_id, 1, "Q1", "Here")
    bench.factory.outputs += say("B")
    await bench.until_task("b", "approval")
    await bench.manager.pause(bench.project_id, 1)
    await bench.until_free()
    await asyncio.sleep(0.05)
    gc.collect()
    assert len(notices._kept) >= 2 and run() is None


@pytest.mark.parametrize("fails", [False, True])
async def test_a_long_workflow_reply_is_told_also_when_it_fails(bench, monkeypatch, fails: bool) -> None:  # noqa: F811
    bench.factory.outputs += [*say("HELLO"), PlannedOutput("x", provider_error=fails)]
    await bench.start(definition(task("a", "chat")))
    await bench.until_task("a", "chat")
    notices = listen(bench.manager)
    monkeypatch.setattr("app.workflow_manager.REPLY_SECONDS", 0.0)
    await bench.manager.ask(bench.project_id, 1, "a", None, "And?")
    await bench.until_task("a", "chat")
    assert told(notices) == [("reply", "Lead could not reply" if fails else "Lead replied")]


async def test_a_stage_that_waits_is_told_once_and_not_replayed_once_approved(bench) -> None:  # noqa: F811
    notices = listen(bench.manager)
    bench.factory.outputs += say("A", "B")
    await bench.start(Workflow.from_dict({**definition(task("a")).to_dict(), "stages": [
        {"id": "s", "name": "S", "items": [task("a")], "approval": True},
        {"id": "t", "name": "T", "items": [task("b")]}]}))
    run = await bench.until(lambda run: waiting_approvals(run) == ["s"])
    await asyncio.sleep(0.05)
    assert told(notices) == [("input", "A stage waits for your approval")]
    await bench.manager.pause(bench.project_id, 1)
    await bench.until_free()
    await bench.manager.resume(bench.project_id, 1, local=True)
    await asyncio.sleep(0.05)
    assert len(told(notices)) == 1
    run = bench.manager.get(bench.project_id, 1)
    await bench.manager.approve_stage(bench.project_id, 1, "s", shown=place_state(run, "s"))
    await bench.until(lambda run: run.status == "done")
    assert [body for _, body in map(lambda item: (item.kind, item.body),
            due(notices, 0, notices.position()))] == ["Finished"]
