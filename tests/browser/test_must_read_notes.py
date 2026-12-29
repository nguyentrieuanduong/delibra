"""The Must read toggle in the Note box and on a pending note (AP2)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import expect

from app.notes import NoteStore
from tests.browser.conftest import LiveServer

AUTO_DIALOG = "[data-auto-setup-dialog]"


@pytest.mark.browser
def test_must_read_is_sent_once_switched_and_named_in_the_status(
    live_server: LiveServer, page: Any, tmp_path: Path
) -> None:
    app = live_server(["sleep"], tmp_path)
    page.goto(f"{app['base_url']}/projects/Verify/chat?auto_setup=1")
    expect(page.locator(AUTO_DIALOG)).to_be_visible(timeout=10_000)
    page.fill(f"{AUTO_DIALOG} [name=topic]", "Notes")
    page.click(f"{AUTO_DIALOG} form button[type=submit]")
    expect(page.locator('#auto-status[data-auto-notes-open="true"]')).to_have_count(1, timeout=10_000)

    box = page.locator(".note-must-read input")
    note, toggle, send = (page.locator(item).bounding_box() for item in (
        "#auto-note-text", ".note-must-read", "[data-auto-notes-form] button[type=submit]"))
    assert note["x"] + note["width"] <= toggle["x"] and toggle["x"] + toggle["width"] <= send["x"]
    assert abs((toggle["y"] + toggle["height"] / 2) - (send["y"] + send["height"] / 2)) < 4

    box.focus()
    page.keyboard.press("Space")
    expect(box).to_be_checked()
    page.fill("#auto-note-text", "Answer this")
    page.screenshot(path=str(tmp_path / "must-read-on.png"))
    page.get_by_role("button", name="Send note to agents").click()

    expect(page.locator("#auto-notes-list")).to_contain_text("must read")
    expect(box).not_to_be_checked()
    expect(page.locator("#auto-status")).to_contain_text("N1 (not yet by", timeout=10_000)
    page.reload()
    expect(page.locator(".auto-must-read-notes")).to_have_count(1, timeout=10_000)
    expect(page.locator("#auto-notes-list")).to_have_count(1)
    page.screenshot(path=str(tmp_path / "must-read-sent.png"))
    page.get_by_role("button", name="Must read N1").click()
    expect(page.locator("[aria-label='Must read N1']")).to_have_attribute("aria-pressed", "false")
    expect(page.locator("#auto-status")).not_to_contain_text("not yet by", timeout=10_000)
    assert not NoteStore(app["store"].root).load().find("N1").must_read
