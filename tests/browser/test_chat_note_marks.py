"""A chat note an agent marks read shows it without a reload (MCP step 3)."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

import pytest
from playwright.sync_api import expect

from app.notes import chat_note_store
from tests.browser.conftest import LiveServer


@pytest.mark.browser
def test_a_live_mark_refreshes_the_chat_notes(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success"], tmp_path)
    session_id = app["session_ids"][0]
    notes = chat_note_store(app["store"], session_id)
    notes.add("Prefer SQLite", name="Alpha")
    page.goto(f"{app['base_url']}/projects/Verify/chat?session={session_id}")
    title = page.locator("#chat-notes-list .auto-note-title")
    expect(title).to_have_text("N1 · pending")
    page.wait_for_timeout(500)  # the first events after connecting have been handled

    async def mark() -> None:
        notes.store.mark_read(0, session_id, ["N1"])
        app["app"].state.events.publish("notes", app["project_id"])

    app["run"](mark())
    expect(title).to_have_text("N1 · pending · marked read", timeout=3_000)


@pytest.mark.browser
def test_a_mark_during_a_refresh_is_shown_too(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success"], tmp_path)
    session_id = app["session_ids"][0]
    notes = chat_note_store(app["store"], session_id)
    for text in ("A", "B"):
        notes.add(text, name="Alpha")
    page.goto(f"{app['base_url']}/projects/Verify/chat?session={session_id}")
    page.wait_for_timeout(500)
    held: list[Any] = []
    page.route("**/chat-notes", lambda route: held.append(route) if not held else route.continue_())

    async def mark(note: str) -> None:
        notes.store.mark_read(0, session_id, [note])
        app["app"].state.events.publish("notes", app["project_id"])

    with page.expect_request("**/chat-notes"):
        app["run"](mark("N1"))
    page.wait_for_timeout(100)
    first = held[0].fetch()  # rendered before N2 is marked
    app["run"](mark("N2"))
    page.wait_for_timeout(300)
    held[0].fulfill(response=first)
    titles = page.locator("#chat-notes-list .auto-note-title")
    expect(titles).to_have_text([re.compile("marked read")] * 2, timeout=3_000)
