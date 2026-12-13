"""Quota notices on the live Auto panel."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import expect

from app.models import RateLimitObservation
from tests.browser.conftest import LiveServer
from tests.browser.test_auto_timeline_swaps import _start_auto


def _set_quota(app: dict[str, Any], used: float) -> None:
    now = datetime.now(timezone.utc)
    app["app"].state.auto_manager.runner.usage.record(
        RateLimitObservation(
            provider="claude", account_key="default", window="five_hour",
            used_percent=used, status="unknown", resets_at=now + timedelta(hours=1),
            observed_at=now, source="claude_rate_limit_event",
        )
    )


@pytest.mark.browser
def test_low_quota_stays_silent_while_auto_runs(
    live_server: LiveServer, page: Any, tmp_path: Path,
) -> None:
    app = live_server(["sleep"], tmp_path)
    _set_quota(app, used=85.0)
    notices = []

    def acknowledge(dialog: Any) -> None:
        notices.append(dialog.message)
        dialog.accept()

    page.on("dialog", acknowledge)
    _start_auto(page, app["base_url"], app["session_ids"], "Warning only")
    expect(page.locator("section.live-round")).to_be_visible(timeout=10000)
    expect(page.locator("#auto-status")).to_have_attribute("data-auto-active", "true")
    assert notices == []


@pytest.mark.browser
def test_auto_quota_notice_only_informs_once_per_pause(
    live_server: LiveServer, page: Any, tmp_path: Path,
) -> None:
    app = live_server(["quota-stderr"], tmp_path)
    _set_quota(app, used=94.0)
    notices = []

    def acknowledge(dialog: Any) -> None:
        notices.append((dialog.type, dialog.message))
        dialog.accept()

    page.on("dialog", acknowledge)
    with page.expect_event("dialog", timeout=10000):
        _start_auto(page, app["base_url"], app["session_ids"], "Quota notice")
    expect(page.locator("#auto-status.stopped")).to_be_visible()
    assert len(notices) == 1
    kind, text = notices[0]
    assert kind == "alert"
    assert "Claude 5-hour" in text and "6% remaining" in text and "Resets" in text
    assert not app["dispatched"]

    page.reload()
    # The setup URL reopens the setup dialog on reload.
    page.keyboard.press("Escape")
    resume = page.locator("#auto-status .auto-resume")
    resume.locator("summary").click()
    assert len(notices) == 1
    assert not app["dispatched"]
    with page.expect_event("dialog", timeout=10000):
        resume.get_by_role("button", name="Continue and spend quota").click()
    expect(page.locator("#auto-status.stopped")).to_be_visible()
    assert len(notices) == 2
    assert "provider" in notices[1][1] and "quota" in notices[1][1]
    assert len(app["dispatched"]) == 1
