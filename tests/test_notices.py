"""Browser notices: what is told, to whom, and what is never told twice."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

import app.routes.events as events_route
from app.config import Settings, write_config_file
from app.events import EventHub
from app.models import RateLimitObservation
from app.notices import KEPT, KINDS, Notices, read_switches, save_switches
from app.quota_notices import QuotaNotices
from app.security import AccessPolicy
from app.storage import RegistryStore
from app.usage import UsageMonitor
from tests.test_routes_events import _app

NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)


def due(notices: Notices, position: int, joined: int = 0) -> list:
    """What a page would get, with every project open."""

    return [item for item in notices.after(position) if notices._due(item, joined)]


async def deliver(notices: Notices, position: int, joined: int = 0) -> list:
    return [item for item in notices.after(position) if await notices.due(item, joined)]


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _notices(tmp_path: Path, **options) -> tuple[Notices, str, Clock]:
    home, folder, clock = tmp_path / "home", tmp_path / "project", Clock()
    folder.mkdir()
    registry = RegistryStore(home)
    project = registry.register("Demo", folder)
    return Notices(home, registry, EventHub(), clock=clock, **options), project.id, clock


def test_a_switched_off_kind_is_not_told_and_a_broken_config_means_the_defaults(tmp_path: Path) -> None:
    notices, project, _ = _notices(tmp_path)
    save_switches(notices.home, {kind: kind != "ended" for kind in KINDS})
    notices.send("ended", project, "Auto 1", "Converged")
    notices.send("question", project, "Auto 1", "Alpha asked a question")
    assert [item.kind for item in due(notices, 0)] == ["question"]

    save_switches(notices.home, {})
    assert due(notices, 0) == []  # switched off before a page got it

    write_config_file(notices.home, {"notifications": ["no"]})
    assert read_switches(notices.home) == {kind: on for kind, (_label, on) in KINDS.items()}
    assert not read_switches(notices.home)["quota_back"]


def test_a_page_goes_on_from_its_position_but_not_in_another_server_run(tmp_path: Path) -> None:
    notices, project, _ = _notices(tmp_path)
    before_any = notices.cursor(notices.position())
    notices.send("ended", project, "Auto 1", "Converged")

    assert [item.title for item in due(notices, notices.position(before_any))] == ["Demo · Auto 1"]
    for unknown in (None, "", "other:0", before_any.replace(":0", ":99"), before_any.replace(":0", ":x"),
                    before_any.replace(":0", ":" + "9" * 5_000)):
        assert due(notices, notices.position(unknown)) == []


def test_a_replay_leaves_out_what_is_settled_old_or_only_live(tmp_path: Path) -> None:
    notices, project, clock = _notices(tmp_path)
    waiting = {"open"}
    notices.send("input", project, "", "approve", current=lambda: "open" in waiting)
    notices.send("quota_back", project, "", "off by default")
    save_switches(notices.home, dict.fromkeys(KINDS, True))
    notices.send("quota_back", project, "", "back", replay=False)
    notices.send("ended", project, "", "Failed", current=lambda: 1 / 0)
    notices.send("ended", project, "", "Converged")
    assert [item.body for item in due(notices, 0)] == ["approve", "back", "Failed", "Converged"]

    clock.now += 20
    joined = notices.position()
    assert [item.body for item in due(notices, 0, joined)] == ["approve", "Converged"]
    waiting.clear()
    assert [item.body for item in due(notices, 0, joined)] == ["Converged"]
    clock.now += 41
    assert due(notices, 0, joined) == []


def test_memory_is_bounded_and_a_failure_never_reaches_the_caller(tmp_path: Path) -> None:
    notices, project, _ = _notices(tmp_path)
    for number in range(KEPT + 14):
        notices.send("ended", project, f"Auto {number}", "Converged")
    kept = due(notices, 0)
    assert (len(kept), kept[-1].seq) == (KEPT, KEPT + 14)

    notices.send("ended", "no-such-project", "Auto 1", "Converged")
    notices.send("no-such-kind", project, "", "")
    assert due(notices, kept[-1].seq) == []


@pytest.mark.asyncio
async def test_a_burst_of_failures_is_one_notice(tmp_path: Path) -> None:
    notices, project, _ = _notices(tmp_path, batch_seconds=0.02)
    for _ in range(3):
        notices.batch("failed", project, "download", f"D{_}", one="failed", many="failed")
    notices.batch("failed", project, "conversion", "C1", one="failed", many="failed")
    assert due(notices, 0) == []
    await asyncio.sleep(0.1)
    assert [item.body for item in due(notices, 0)] == ["3 downloads and 1 conversion failed"]


@pytest.mark.asyncio
async def test_what_was_settled_before_the_batch_goes_out_is_left_out(tmp_path: Path) -> None:
    notices, project, clock = _notices(tmp_path, batch_seconds=0.02)
    waiting = {"D2"}  # D1 was approved at once

    def ask(*ids: str) -> None:
        for item in ids:
            notices.batch("input", project, "download", item, one="waits", many="Several wait",
                          waiting=lambda ids: ids & waiting)

    ask("D1", "D2")
    await asyncio.sleep(0.1)
    ask("D1")
    await asyncio.sleep(0.1)
    assert [item.body for item in due(notices, 0)] == ["1 download waits"]
    waiting.clear()
    clock.now += 20
    assert due(notices, 0) == []

    waiting |= {"D3", "D4"}
    ask("D3", "D4")
    await asyncio.sleep(0.1)
    waiting.remove("D3")  # no number, so what a page that comes back reads is still right
    assert [item.body for item in due(notices, 0, notices.position())] == ["Several wait"]


@pytest.mark.asyncio
async def test_a_notice_that_comes_while_the_files_are_read_is_sent_next(tmp_path: Path) -> None:
    notices, project, _ = _notices(tmp_path)
    other_folder = tmp_path / "other"
    other_folder.mkdir()
    other = notices._registry.register("Other", other_folder).id
    notices.send("ended", project, "", "1")
    reading = asyncio.create_task(deliver(notices, 0))
    await asyncio.sleep(0)
    notices.send("ended", other, "", "2")
    notices.send("ended", project, "", "3")
    first = await reading
    then = await deliver(notices, first[-1].seq)
    assert [item.body for item in [*first, *then]] == ["1", "2", "3"]


@pytest.mark.asyncio
async def test_a_notice_of_a_project_that_left_while_it_was_read_is_void(tmp_path: Path) -> None:
    notices, project, _ = _notices(tmp_path)
    loop = asyncio.get_running_loop()

    def reads() -> bool:
        asyncio.run_coroutine_threadsafe(leave(), loop).result(5)
        return True

    async def leave() -> None:
        notices.forget(project)

    notices.send("input", project, "", "asks", current=reads)
    assert await deliver(notices, 0, notices.position()) == []


def test_a_replay_is_checked_however_young_it_is(tmp_path: Path) -> None:
    notices, project, _ = _notices(tmp_path)
    notices.send("input", project, "", "answered", current=lambda: False)
    notices.send("ended", project, "", "back", replay=False)
    notices.send("ended", project, "", "Converged")
    assert [item.body for item in due(notices, 0, notices.position())] == ["Converged"]


# --- The stream ---------------------------------------------------------------------------------

def _page(app, client: str, scheme: str = "http", host: str = "localhost") -> Request:
    return Request({"type": "http", "app": app, "method": "GET", "path": "/events", "headers": [(b"host", host.encode())],
                    "query_string": b"", "scheme": scheme, "server": ("localhost", 80), "client": (client, 1)})


async def _told(stream, quiet: float = 0.7) -> list[dict]:
    """The notices a stream sends until it is quiet."""

    told = []
    while True:
        waiting = asyncio.ensure_future(anext(stream))
        done, _ = await asyncio.wait({waiting}, timeout=quiet)
        if not done:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            return told
        try:
            event = waiting.result()
        except StopAsyncIteration:
            return told
        if event["event"] == "notice":
            told.append(json.loads(event["data"]))


@pytest.mark.asyncio
async def test_names_go_only_to_this_machine_or_over_https(tmp_path: Path) -> None:
    app, project = _app(tmp_path)
    other_folder = tmp_path / "other"
    other_folder.mkdir()
    async with app.router.lifespan_context(app):
        other = app.state.registry.register("Secret", other_folder)
        start = app.state.notices.cursor(0)
        app.state.notices.send("ended", other.id, "Auto 1", "Converged")
        app.state.notices.send("ended", project.id, "Auto 2", "Converged")

        async def seen(*page) -> list[dict]:
            return await _told(events_route.page_events(_page(app, *page), project, start))

        for page in (("127.0.0.1",), ("192.168.1.9", "https")):
            assert [item["title"] for item in await seen(*page)] == ["Secret · Auto 1", "Events · Auto 2"]
        app.state.notices.send("quota_paused", other.id, "Auto 1", "Stopped", view="quota")
        assert await seen("192.168.1.9") == [{"kind": "ended", "view": f"chat:{project.id}"},
                                             {"kind": "quota_paused", "view": "quota"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("last, policy", [
    ("ready", ((), ("127.0.0.1",))), ("restored", ((), ("127.0.0.1",))), ("downloads", ((), ("127.0.0.1",))),
    ("usage", ((), ("127.0.0.1",))), ("ready", (("other.example",), ("192.168.1.9",))),
], ids=["ready", "restored", "downloads", "usage", "its host only"])
async def test_a_client_or_host_removed_in_settings_hears_nothing_more(tmp_path: Path, last: str, policy) -> None:
    app, project = _app(tmp_path)
    async with app.router.lifespan_context(app):
        app.state.access.policy = AccessPolicy.build(("delibra.example",), ("192.168.1.9",))
        stream = events_route.page_events(_page(app, "192.168.1.9", "https", "delibra.example"), project)
        while (await anext(stream))["event"] != last:
            pass
        app.state.access.policy = AccessPolicy.build(*policy)
        app.state.notices.send("ended", project.id, "Auto 1", "Converged")
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(stream), 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("cut_after", [1, 2, 5])
async def test_a_stream_cut_at_any_point_goes_on_from_there(tmp_path: Path, cut_after: int) -> None:
    app, project = _app(tmp_path)
    async with app.router.lifespan_context(app):
        stream = events_route.page_events(_page(app, "127.0.0.1"), project)
        got = [await anext(stream) for _ in range(cut_after)]
        await stream.aclose()
        app.state.notices.send("ended", project.id, "Auto 1", "Converged")
        last_id = [event["id"] for event in got if "id" in event][-1]
        again = events_route.page_events(_page(app, "127.0.0.1"), project, last_id)
        assert [item["body"] for item in await _told(again)] == ["Converged"]


@pytest.mark.asyncio
async def test_a_project_being_restored_is_not_read_and_its_old_notices_are_void(tmp_path: Path) -> None:
    app, project = _app(tmp_path)
    async with app.router.lifespan_context(app):
        notices, gate, reads = app.state.notices, app.state.restore_gate, []
        start = notices.cursor(0)
        notices.send("input", project.id, "Auto 1", "asks", current=lambda: reads.append(1) or True)

        async def seen() -> list[dict]:
            return await _told(events_route.page_events(_page(app, "127.0.0.1"), None, start))

        await gate.close(project.id)
        assert (await seen(), reads) == ([], [])
        gate.open(project.id)
        assert (len(await seen()), reads) == (1, [1])
        notices.forget(project.id)  # what a finished restore does
        assert (await seen(), reads) == ([], [1])


@pytest.mark.asyncio
async def test_what_came_during_a_refused_restore_is_told_when_the_project_opens_again(tmp_path: Path) -> None:
    app, project = _app(tmp_path)
    async with app.router.lifespan_context(app):
        notices, gate = app.state.notices, app.state.restore_gate
        notices._batch_seconds = 0.1
        stream = events_route.page_events(_page(app, "127.0.0.1"), project)
        while (await anext(stream))["event"] != "usage":
            pass
        listening = asyncio.create_task(_told(stream, quiet=1.5))
        await asyncio.sleep(0)
        await gate.close(project.id)
        notices.batch("failed", project.id, "download", "D1", one="failed", many="failed")
        notices.batch("input", project.id, "download", "D2", one="waits", many="Several wait", waiting=lambda ids: ids & {"D2"})
        await asyncio.sleep(0.4)
        gate.open(project.id)  # refused: the old data is still there, and nothing was forgotten
        assert sorted(item["body"] for item in await listening) == ["1 download failed", "1 download waits"]


def test_quota_back_reaches_a_live_page_that_was_slow_but_never_a_late_one(tmp_path: Path) -> None:
    notices, _project, clock = _notices(tmp_path)
    save_switches(notices.home, {"quota_back": True})
    notices.send("quota_back", None, "Back", "1 stopped run can continue", replay=False)
    clock.now += 5
    assert len(due(notices, 0)) == 1
    assert due(notices, 0, notices.position()) == []
    clock.now += 60
    assert due(notices, 0) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["settled", "switched off", "too old", "being restored"])
async def test_a_replay_is_checked_again_just_before_each_notice_goes_out(tmp_path: Path, change: str) -> None:
    app, project = _app(tmp_path)
    async with app.router.lifespan_context(app):
        notices, waiting = app.state.notices, {"A", "B"}
        start = notices.cursor(0)
        for name in "AB":
            notices.send("input", project.id, "Auto 1", name, current=lambda name=name: name in waiting)
        stream = events_route.page_events(_page(app, "127.0.0.1"), None, start)
        while (event := await anext(stream))["event"] != "notice":
            pass
        assert json.loads(event["data"])["body"] == "A"  # the page is slow to take it; meanwhile:
        if change == "settled":
            waiting.clear()
        elif change == "switched off":
            save_switches(notices.home, {kind: kind != "input" for kind in KINDS})
        elif change == "too old":
            notices._clock = lambda: notices._kept[0].sent + 61
        else:
            await app.state.restore_gate.close(project.id)
        assert await _told(stream) == []


# --- Quota --------------------------------------------------------------------------------------

class QuotaWorld:
    """Quota notices with a clock; `restart` reads the same files again."""

    def __init__(self, tmp_path: Path) -> None:
        self.notices, self.project, _ = _notices(tmp_path)
        self.settings = Settings(home=self.notices.home)
        self.now, self.still, self.closed = NOW, {"A", "B"}, set()
        save_switches(self.notices.home, dict.fromkeys(KINDS, True))
        self.restart()

    def restart(self) -> None:
        def still(entry) -> bool:
            return entry["run"] in self.still

        self.usage = UsageMonitor(settings=self.settings, clock=lambda: self.now, persist=False)
        self.quota = QuotaNotices(self.notices, self.usage, self.settings, still, clock=lambda: self.now,
                                  closed=self.closed.__contains__)
        self.usage.on_change = self.quota.check_low

    def reading(self, used: float, reset: datetime | None, window: str = "five_hour",
                provider: str = "claude") -> RateLimitObservation:
        return RateLimitObservation(
            provider=provider, account_key="default", window=window, used_percent=used, status="unknown",
            resets_at=reset, observed_at=self.now, source="claude_rate_limit_event")

    def told(self, kind: str) -> list[str]:
        return [item.body for item in due(self.notices, 0) if item.kind == kind]

    def stop(self, run: str, reset: datetime | None, stop: str = "1") -> None:
        self.quota.stopped(run_id=run, workflow=False, project_id=self.project, number=1, stop=stop,
                           window=self.reading(99, reset))


def test_low_is_told_once_per_window_across_restarts_and_small_shifts(tmp_path: Path) -> None:
    world, reset = QuotaWorld(tmp_path), NOW + timedelta(hours=2)
    world.usage.record(world.reading(85, reset))
    world.usage.record(world.reading(88, reset))
    assert world.told("quota_low") == ["Claude 5-hour: 15% left"]

    world.restart()
    world.usage.record(world.reading(86, reset + timedelta(minutes=9)))
    assert len(world.told("quota_low")) == 1
    world.restart()
    world.usage.record(world.reading(86, reset + timedelta(minutes=10)))
    assert len(world.told("quota_low")) == 2
    # Another window or provider that resets at the same moment is a warning of its own. The
    # weekly window has no warning level, also when its provider sends one.
    world.usage.record(RateLimitObservation(
        provider="claude", account_key="default", window="seven_day", used_percent=20, status="warning",
        resets_at=reset, observed_at=world.now, source="claude_rate_limit_event"))
    assert len(world.told("quota_low")) == 2
    world.usage.record(world.reading(98, reset, "seven_day"))
    world.usage.record(world.reading(90, reset, provider="codex"))
    assert world.told("quota_low")[2:] == ["Claude weekly: 2% left", "Codex 5-hour: 10% left"]


def test_low_without_a_reset_time_is_told_once_per_window_length(tmp_path: Path) -> None:
    world = QuotaWorld(tmp_path)
    world.usage.record(world.reading(85, None))
    world.restart()
    world.usage.record(world.reading(90, None))
    assert len(world.told("quota_low")) == 1

    world.restart()
    world.usage.record(world.reading(10, None))
    world.usage.record(world.reading(86, None))
    assert len(world.told("quota_low")) == 1

    world.now += timedelta(hours=5)
    world.restart()
    world.usage.record(world.reading(85, None))
    assert len(world.told("quota_low")) == 2


def test_back_is_told_once_per_run_ever(tmp_path: Path) -> None:
    world, reset = QuotaWorld(tmp_path), NOW + timedelta(hours=1)
    world.stop("A", reset)
    world.restart()
    world.now = reset
    world.quota.windows_reset()
    assert world.told("quota_back") == ["Claude 5-hour quota is back; you can continue it"]

    # Continued, and stopped by quota again: still never a second one, also after a restart.
    world.restart()
    world.stop("A", reset + timedelta(hours=5), stop="2")
    world.now += timedelta(hours=5)
    world.quota.windows_reset()
    assert len(world.told("quota_back")) == 1


def test_a_full_list_of_told_runs_ends_the_notices_and_never_repeats_one(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("app.quota_notices.RUNS_KEPT", 1)
    world, reset = QuotaWorld(tmp_path), NOW + timedelta(hours=1)
    world.now = reset
    for run in ("A", "B", "A"):
        world.stop(run, reset)
        world.quota.windows_reset()
        world.restart()
    assert len(world.told("quota_back")) == 1


def test_runs_of_one_window_are_one_notice_when_its_reset_time_shifts(tmp_path: Path) -> None:
    world, reset = QuotaWorld(tmp_path), NOW + timedelta(hours=1)
    world.stop("A", reset)
    world.stop("B", reset + timedelta(seconds=30))
    world.now = reset
    world.quota.windows_reset()
    world.now += timedelta(minutes=1)
    world.quota.windows_reset()
    assert world.told("quota_back") == ["2 stopped runs can continue"]


def a_wait(run: str, **changes) -> dict:
    return {"run": run, "workflow": False, "project": "p", "number": 1, "stop": "1",
            "window": ["claude", "default", "five_hour"], "resets_at": NOW.isoformat(), **changes}


def _a_text_for_a_list(data: dict) -> dict:
    return {**data, "used": "".join(data["used"])}


@pytest.mark.parametrize("damage", [
    None, _a_text_for_a_list, lambda data: {**data, "used": {"A": 1}}, lambda data: {**data, "low": ""},
    lambda data: {**data, "waiting": {}}, lambda data: {**data, "more": 1}, lambda data: list(data),
    lambda data: {**data, "used": ["x"] * 5_001},
    lambda data: {**data, "waiting": [{
        "run": [], "workflow": False, "project": "p", "number": 1, "stop": "1",
        "window": ["claude", "default", "five_hour"], "resets_at": NOW.isoformat()}]},
    lambda data: {**data, "waiting": [a_wait("A")]}, lambda data: {**data, "used": ["A", "A"]},
    lambda data: {**data, "waiting": [a_wait("B", number=True)]},
], ids=["cut", "used: text", "used: object", "low: text", "waiting: object", "unknown field", "no object",
        "too many", "a bad wait", "told and waiting", "told twice", "number: true"])
def test_a_damaged_file_means_silence_and_never_a_second_notice(tmp_path: Path, damage) -> None:
    world, path = QuotaWorld(tmp_path), tmp_path / "home" / "notices.json"
    world.now = NOW
    world.stop("A", NOW)
    world.quota.windows_reset()
    saved = path.read_text()
    path.write_text(saved[:-9] if damage is None else json.dumps(damage(json.loads(saved))))
    broken = path.read_text()
    world.restart()
    assert world.quota.damaged
    world.stop("A", NOW, stop="2")
    world.stop("B", NOW)
    world.quota.windows_reset()
    world.usage.record(world.reading(85, NOW + timedelta(hours=2)))
    assert len(world.told("quota_back")) == 1 and world.told("quota_low") == []
    assert path.read_text() == broken  # kept for the user to look at

    path.unlink()
    world.restart()
    world.stop("B", NOW)
    world.quota.windows_reset()
    assert len(world.told("quota_back")) == 2


def test_a_reset_time_at_the_end_of_the_calendar_breaks_nothing(tmp_path: Path) -> None:
    world, last = QuotaWorld(tmp_path), datetime.max.replace(tzinfo=timezone.utc)
    world.usage.record(world.reading(85, last))
    world.stop("A", last)
    world.restart()  # Delibra wrote it, so it is no damage
    assert not world.quota.damaged
    world.usage.record(world.reading(90, NOW + timedelta(hours=1), provider="codex"))
    world.quota.windows_reset()
    assert (len(world.told("quota_low")), world.told("quota_back")) == (2, [])


def test_what_was_told_or_damaged_is_logged_without_paths_or_a_traceback(tmp_path: Path, caplog) -> None:
    world = QuotaWorld(tmp_path)
    (tmp_path / "home" / "notices.json").write_text("{")
    world.restart()
    (record,) = [item for item in caplog.records if item.name == "app.quota_notices"]
    assert record.exc_info is None and str(tmp_path) not in record.getMessage()
    assert "JSONDecodeError" in record.getMessage()


@pytest.mark.parametrize("late, still, expected", [(5, True, 1), (5, False, 0), (31, True, 0)],
                         ids=["the same stop", "another stop now", "too late"])
def test_a_reset_during_a_restore_waits_until_the_project_is_open(tmp_path: Path, late, still, expected) -> None:
    world = QuotaWorld(tmp_path)
    world.stop("A", NOW)
    world.closed.add(world.project)
    world.quota.windows_reset()
    assert world.told("quota_back") == []
    world.restart()  # it is kept in the file too
    world.closed.clear()
    world.now += timedelta(minutes=late)
    world.still = {"A"} if still else set()
    world.quota.windows_reset()
    world.quota.windows_reset()
    assert (len(world.told("quota_back")), world.quota._waiting) == (expected, [])


@pytest.mark.asyncio
async def test_the_watch_sleeps_while_a_project_is_restored_and_wakes_when_it_opens(tmp_path: Path, monkeypatch) -> None:
    app, project = _app(tmp_path)
    async with app.router.lifespan_context(app):
        quota, gate, checks = app.state.quota_notices, app.state.restore_gate, []
        save_switches(app.state.notices.home, dict.fromkeys(KINDS, True))
        monkeypatch.setattr(quota, "_still_stopped", lambda _entry: checks.append(1) or True)
        looks, real = [], quota.windows_reset
        monkeypatch.setattr(quota, "windows_reset", lambda: looks.append(1) or real())
        await gate.close(project.id)
        now = datetime.now(timezone.utc)
        quota.stopped(run_id="A", workflow=False, project_id=project.id, number=1, stop="1", window=RateLimitObservation(
            provider="claude", account_key="default", window="five_hour", used_percent=99, status="unknown",
            resets_at=now, observed_at=now, source="claude_rate_limit_event"))
        await asyncio.sleep(0.1)
        assert (looks, checks) == ([], [])
        gate.open(project.id)
        await asyncio.sleep(0.1)
        assert (len(looks), len(checks)) == (1, 1)
        assert [item.kind for item in due(app.state.notices, 0)] == ["quota_back"]


def test_a_pipe_in_place_of_the_file_does_not_hold_up_the_start(tmp_path: Path) -> None:
    world = QuotaWorld(tmp_path)
    os.mkfifo(tmp_path / "home" / "notices.json")
    # In a process of its own: a start that hangs must fail the test, not hold it up too.
    code = ("import sys; from pathlib import Path; from app.storage import read_owned_bytes, OwnershipError\n"
            "try: read_owned_bytes(Path(sys.argv[1]) / 'notices.json', Path(sys.argv[1]), 9)\n"
            "except OwnershipError: print('refused')")
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path / "home")], capture_output=True, text=True,
                          timeout=20, cwd=Path(__file__).parents[1])
    assert done.stdout == "refused\n"
    world.restart()
    assert world.quota.damaged
    world.notices.send("ended", world.project, "Auto 1", "Converged")
    assert world.told("ended") == ["Converged"]


def test_two_tasks_of_a_run_wait_for_their_own_window_and_are_told_once(tmp_path: Path) -> None:
    world, reset = QuotaWorld(tmp_path), NOW + timedelta(hours=1)
    world.stop("A", reset + timedelta(hours=9), stop="b:1:2")
    world.stop("A", reset, stop="a:1:1")
    world.now = reset
    world.quota.windows_reset()
    world.now += timedelta(hours=9)
    world.quota.windows_reset()
    assert len(world.told("quota_back")) == 1


def test_back_for_runs_of_one_window_is_one_notice_and_leaves_out_a_continued_run(tmp_path: Path) -> None:
    world, reset = QuotaWorld(tmp_path), NOW + timedelta(hours=1)
    for run in ("A", "B", "C"):  # C went on meanwhile
        world.stop(run, reset)
    world.now = reset
    world.quota.windows_reset()
    assert world.told("quota_back") == ["2 stopped runs can continue"]


@pytest.mark.parametrize("why", ["late", "off", "unsaved", "no reset time"])
def test_back_that_cannot_be_told_in_time_is_not_told_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str,
) -> None:
    world, reset = QuotaWorld(tmp_path), NOW + timedelta(hours=1)
    world.stop("A", None if why == "no reset time" else reset)
    world.now = reset + timedelta(minutes=31 if why == "late" else 0)
    if why == "off":
        save_switches(world.notices.home, {})
    if why == "unsaved":
        monkeypatch.setattr("app.quota_notices.atomic_write_owned_json", lambda *_: (_ for _ in ()).throw(OSError()))
    world.quota.windows_reset()
    save_switches(world.notices.home, dict.fromkeys(KINDS, True))
    world.quota.windows_reset()
    assert world.told("quota_back") == []


@pytest.mark.asyncio
async def test_the_watch_wakes_for_a_new_stop(tmp_path: Path) -> None:
    world = QuotaWorld(tmp_path)
    watch = asyncio.create_task(world.quota.watch())
    await asyncio.sleep(0)
    world.stop("A", NOW)
    await asyncio.sleep(0.05)
    watch.cancel()
    assert len(world.told("quota_back")) == 1


@pytest.mark.parametrize("change", ["rebind", "unregister"])
def test_notices_of_a_project_that_moves_or_leaves_are_void(tmp_path: Path, change: str) -> None:
    app, project = _app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1)) as client:
        notices = app.state.notices
        client.portal.call(notices.send, "ended", project.id, "Auto 1", "Converged")
        assert len(due(notices, 0)) == 1
        moved = tmp_path / "moved"
        (tmp_path / "project").rename(moved)
        answer = client.post(f"/projects/{project.id}/{change}", data={"path": str(moved)}, follow_redirects=False)
        assert (answer.status_code, due(notices, 0)) == (303, [])
