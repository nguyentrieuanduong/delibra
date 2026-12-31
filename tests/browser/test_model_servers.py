"""Settings, Agents: every Test server button works again when a test ends, also after a reload."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.model_servers import ModelServer, read_servers, save_server
from app.pi_check import Step
from app.pi_server_test import TestRecord as Record, fingerprint, system_version
from tests.browser.conftest import LiveServer


@pytest.mark.browser
def test_the_other_server_can_be_tested_when_a_test_ends(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    live = live_server(["success"], tmp_path)
    app, ended = live["app"], asyncio.Event()
    for letter in "ab":
        save_server(app.state.settings.home, ModelServer(f"server-{letter * 32}", letter, f"http://127.0.0.1:1/{letter}", "m"))

    async def run(_home: Path, server: ModelServer, _projects: object) -> Record:
        while not ended.is_set():
            await asyncio.sleep(0.05)
        return Record(server.model, fingerprint(server), "", system_version(), "2026-12-31T00:00:00Z", (Step("Programs", False, "gone"),))

    app.state.run_model_server_test = run
    page.goto(f"{live['base_url']}/settings/agents")
    first, second = (page.locator(f"#test-server-{letter * 32}") for letter in "ab")
    first.locator("button").click()
    second.locator("button[disabled]").wait_for()  # learns of the start
    page.reload()
    second.locator("button[disabled]").wait_for()
    ended.set()
    first.get_by_text("Test failed").wait_for()
    second.locator("button:not([disabled])").wait_for()


@pytest.mark.browser
def test_enter_saves_and_a_refused_test_says_why(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    live = live_server(["success"], tmp_path)
    app, messages = live["app"], []
    home = app.state.settings.home
    for letter in "ab":
        save_server(home, ModelServer(f"server-{letter * 32}", letter, f"http://127.0.0.1:1/{letter}", "m"))

    async def endless(*_args: object) -> Record:
        await asyncio.Event().wait()
        raise AssertionError

    app.state.run_model_server_test = endless
    page.on("dialog", lambda dialog: (messages.append(dialog.message), dialog.accept()))
    page.goto(f"{live['base_url']}/settings/agents")
    row = page.locator("article.model-server").first
    row.locator("summary").first.click()
    row.locator("input[name=name]").fill("renamed")
    with page.expect_navigation():
        row.locator("input[name=name]").press("Enter")
    assert read_servers(home)[0][f"server-{'a' * 32}"].name == "renamed" and messages == []

    other = page.context.new_page()  # tests the other server, which this page can't know
    other.goto(f"{live['base_url']}/settings/agents")
    other.locator(f"#test-server-{'b' * 32} button").click()
    other.get_by_text("Testing…").wait_for()
    with page.expect_event("dialog"):
        page.locator(f"#test-server-{'a' * 32} button").click()
    assert messages == ["A model server is being tested; wait until it ends"]
