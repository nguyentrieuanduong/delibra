"""`GET /events`: the page channel's SSE translation, against the real app."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

import app.routes.events as events_route
from app.config import Settings
from app.main import create_app
from app.models import RateLimitObservation
from app.storage import RegistryStore


def _app(tmp_path: Path):
    settings = Settings(home=tmp_path / "home")
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("Events", project_dir)
    app = create_app(
        settings_override=settings,
        provider_commands={"claude": "/missing/claude", "codex": "/missing/codex"},
    )
    return app, project


def _request(app) -> Request:
    return Request({"type": "http", "app": app, "method": "GET", "path": "/events",
                    "headers": [(b"host", b"localhost")], "query_string": b""})


def _reading(provider: str, used: float) -> RateLimitObservation:
    now = datetime.now(timezone.utc)
    return RateLimitObservation(
        provider=provider, account_key="default", window="five_hour", used_percent=used,
        status="unknown", resets_at=now + timedelta(hours=2), observed_at=now,
        source="claude_rate_limit_event" if provider == "claude" else "codex_app_server",
    )


async def _names(stream, count: int) -> list[str]:
    return [(await asyncio.wait_for(anext(stream), 2))["event"] for _ in range(count)]


@pytest.mark.asyncio
async def test_a_project_page_first_gets_its_transfers_and_the_quota(tmp_path: Path) -> None:
    app, project = _app(tmp_path)
    async with app.router.lifespan_context(app):
        stream = events_route.page_events(_request(app), project)

        assert await _names(stream, 1) == ["ready"]  # its id is where a cut stream goes on
        second = await anext(stream)  # the page compares it with its own mark (AR-20)
        assert second == {"event": "restored", "data": app.state.restore_gate.mark(project.id)}
        assert await _names(stream, 6) == ["downloads", "conversions", "access", "notes", "workflow", "usage"]
        await stream.aclose()


@pytest.mark.asyncio
async def test_quota_from_parallel_turns_reaches_the_page_once_without_a_file_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, project = _app(tmp_path)
    async with app.router.lifespan_context(app):
        stream = events_route.page_events(_request(app), project)
        await _names(stream, 8)

        def no_file_read(*_args, **_kwargs):
            raise AssertionError("a quota event must not re-read project files")

        monkeypatch.setattr(events_route, "_transfer_events", no_file_read)
        # Two providers' turns, both windows each, within moments of each other.
        for provider, used in (("claude", 93.0), ("codex", 40.0), ("claude", 94.0)):
            app.state.usage_monitor.record(_reading(provider, used))

        # 93 % used is also the one "quota is low" notice.
        assert sorted(await _names(stream, 2)) == ["notice", "usage"]
        quiet = asyncio.ensure_future(anext(stream))
        done, _ = await asyncio.wait({quiet}, timeout=0.8)
        assert not done
        quiet.cancel()
        await asyncio.gather(quiet, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_page_without_a_project_gets_only_the_quota(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)
    async with app.router.lifespan_context(app):
        stream = events_route.page_events(_request(app), None)

        assert await _names(stream, 2) == ["ready", "usage"]
        app.state.download_manager.publish("any-project")
        app.state.usage_monitor.record(_reading("claude", 50.0))
        assert await _names(stream, 1) == ["usage"]
        await stream.aclose()


def test_an_unknown_project_is_refused(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        response = client.get("/events", params={"project": "no-such-project"})

    assert response.status_code == 404


def test_the_old_downloads_stream_path_is_gone(tmp_path: Path) -> None:
    app, project = _app(tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        response = client.get(f"/projects/{project.name}/downloads/stream")

    assert response.status_code == 404
