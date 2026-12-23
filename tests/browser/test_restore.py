"""Preview, refuse and restore an archive from the Reset tab (AR)."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

import pytest
from playwright.sync_api import expect

from app import restore
from app.notes import NoteStore, chat_note_store
from app.project_reset import clear_project
from app.questions import ProposedQuestion, QuestionStore
from tests.browser.conftest import LiveServer
from tests.test_remove_build_runs import write_legacy_run
from tests.test_storage import session_config


@pytest.mark.browser
def test_an_archive_is_previewed_and_restored(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success"], tmp_path)
    store = app["store"]
    NoteStore(store.root).add("Old note", auto_run=1)
    clear_project(store, "history", view_limit=1000)
    page.goto(f"{app['base_url']}/projects/Verify/settings/reset")
    page.get_by_role("button", name="Preview").click()
    preview = page.locator(".archive-preview")
    expect(preview.locator("tr", has_text="Auto notes").locator("td").first).to_have_text("1")
    asked: list[str] = []
    page.on("dialog", lambda dialog: (asked.append(dialog.message), dialog.accept()))
    preview.get_by_role("button", name="Restore").click()
    expect(page.get_by_role("status")).to_contain_text("before-restore-history")
    assert asked and "at the History level" in asked[0]
    assert [note.text for note in NoteStore(store.root).load().notes] == ["Old note"]


@pytest.mark.browser
def test_a_refused_preview_pops_up(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success"], tmp_path)
    archive = clear_project(app["store"], "history", view_limit=1000)
    page.goto(f"{app['base_url']}/projects/Verify/settings/reset")
    archive.write_bytes(b"not a zip")
    with page.expect_event("dialog") as shown:
        page.on("dialog", lambda dialog: dialog.accept())
        page.get_by_role("button", name="Preview").click()
    assert "damaged" in shown.value.message


@pytest.mark.browser
def test_an_answer_from_before_the_restore_cannot_replace_the_restored_lists(
    live_server: LiveServer, page: Any, tmp_path: Path
) -> None:
    app = live_server(["success"], tmp_path)
    store, session_id = app["store"], app["session_ids"][0]
    questions, notes = QuestionStore(store.root, 96 * 1024), chat_note_store(store, session_id)

    def ask(text: str) -> None:
        questions.add([ProposedQuestion(text, "", False)], asked_by=session_id, asked_by_name="Alpha",
                      auto_run=None, cycle=None, round_n=1)

    ask("Restored question?")
    notes.add("Restored note", name="Alpha")
    archive = clear_project(store, "history", view_limit=1000)
    ask("Replaced question?")
    notes.add("Replaced note", name="Alpha")
    base = "/projects/Verify"
    page.goto(f"{app['base_url']}{base}/chat?session={session_id}")
    panel, chat_notes = page.locator("#questions-panel"), page.locator("#chat-notes-list")
    expect(panel).to_contain_text("Replaced question?")
    page.wait_for_timeout(500)  # the first events after connecting have been handled
    held: list[Any] = []

    def hold(route: Any) -> None:
        if len(held) < 3:
            held.append((route, route.fetch()))  # the server has answered; the page has not heard it
        else:
            route.continue_()

    page.route(re.compile(r"/questions(/new.*)?$|/chat-notes$"), hold)
    page.evaluate("""([base, session]) => {
        const by = () => document.body.appendChild(document.createElement("i"));
        htmx.ajax("GET", `${base}/questions`, {target: "#questions-panel", swap: "outerHTML", source: by()});
        htmx.ajax("GET", `${base}/questions/new?after=0`, {target: "#questions-list", swap: "afterbegin", source: by()});
        htmx.ajax("GET", `${base}/sessions/${session}/chat-notes`, {swap: "none", source: by()});
    }""", [base, session_id])
    page.wait_for_timeout(300)
    assert len(held) == 3 and all("Replaced" in answer.text() for _route, answer in held)
    shown = restore.preview(store, archive.name)
    answer = page.request.post(f"{app['base_url']}{base}/reset/restore", form={
        "name": archive.name, "level": shown.level, "token": shown.token, "accept_unknown": "true"})
    assert answer.ok
    for place, text in ((panel, "Restored question?"), (chat_notes, "Restored note")):
        expect(place).to_contain_text(text, timeout=5_000)  # the open page shows the restored lists by itself
    asked: list[str] = []
    page.on("request", lambda request: asked.append(request.url))
    run, _, count = page.locator("#transfer-panels").get_attribute("data-restore").partition(".")
    page.evaluate("""(mark) => document.getElementById("transfer-panels").dispatchEvent(new CustomEvent(
        "htmx:sseBeforeMessage", {bubbles: true, cancelable: true, detail: {type: "restored", data: mark}}))""",
                  f"{run}.{int(count) - 1}")  # a late event of an earlier restore changes nothing
    for route, old in held:
        route.fulfill(response=old)
    page.wait_for_timeout(500)
    assert not any(url.endswith("/questions") for url in asked)
    for place, text in ((panel, "Restored question?"), (chat_notes, "Restored note")):
        expect(place).to_contain_text(text)
        expect(place).not_to_contain_text("Replaced")


@pytest.mark.browser
def test_an_open_page_follows_a_restore_to_another_run(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    """The run, its notes, the conversation and the agents change together, a typed note stays, and a
    note for a run that is no longer the project's is refused, not sent to another (AR-15)."""

    app = live_server(["success"], tmp_path)
    store, session_id = app["store"], app["session_ids"][0]
    notes = NoteStore(store.root)
    first = write_legacy_run(store, 1, "discussion")
    notes.add("Restored Auto note", auto_run=1)
    archive = clear_project(store, "agents", view_limit=1000)
    store.create_session(session_config("e" * 32, "Newcomer"))
    second = write_legacy_run(store, 2, "discussion")
    notes.add("Replaced Auto note", auto_run=2)
    base = f"{app['base_url']}/projects/Verify"
    page.goto(f"{base}/chat?agent={'e' * 32}")
    status, listed, typed = page.locator("#auto-status"), page.locator("#auto-notes-list"), page.locator("#auto-note-text")
    expect(status).to_have_attribute("data-auto-id", second)
    expect(listed).to_contain_text("Replaced Auto note")
    typed.fill("Half a thought")
    page.locator("#chat-composer textarea").fill("Half a message")

    # Sent before the page has heard of the restore: its events are held back.
    page.evaluate("""() => document.addEventListener("htmx:sseBeforeMessage", (event) => {
        if (window.deaf) { event.preventDefault(); event.stopImmediatePropagation(); } }, true)""")
    page.evaluate("window.deaf = true")
    shown = restore.preview(store, archive.name)
    assert page.request.post(f"{base}/reset/restore", form={
        "name": archive.name, "level": shown.level, "token": shown.token}).ok
    page.get_by_role("button", name="Send note to agents").click()
    expect(page.locator("#chat-errors")).to_contain_text("This page showed an earlier Auto run")
    expect(status).to_have_attribute("data-auto-id", first)
    expect(listed).to_contain_text("Restored Auto note")
    expect(listed).not_to_contain_text("Replaced")
    expect(page.locator("#agent-sidebar")).to_contain_text("Alpha")
    expect(page.locator("#agent-sidebar")).not_to_contain_text("Newcomer")
    expect(page.locator("#chat-composer")).to_have_attribute("data-session-id", session_id)
    expect(page.locator("#chat-composer textarea")).to_have_value("Half a message")
    expect(typed).to_have_value("Half a thought")
    assert [note.text for note in notes.load().notes] == ["Restored Auto note"]
    page.get_by_role("button", name="Send note to agents").click()  # the same draft, now to the run on the page
    expect(listed).to_contain_text("Half a thought")
    expect(typed).to_have_value("")
    assert [(note.text, note.auto_run) for note in notes.load().notes][-1] == ("Half a thought", 1)

    # The event alone does the same: undo the restore.
    page.evaluate("window.deaf = false")
    backup = next(path for path in (store.root / "archive").iterdir() if "-before-restore-" in path.name)
    shown = restore.preview(store, backup.name)
    assert page.request.post(f"{base}/reset/restore", form={
        "name": backup.name, "level": shown.level, "token": shown.token}).ok
    expect(status).to_have_attribute("data-auto-id", second)
    expect(listed).to_contain_text("Replaced Auto note")
    expect(page.locator("#agent-sidebar")).to_contain_text("Newcomer")
    expect(page.locator("[data-notes-auto]")).to_have_value(second)


@pytest.mark.browser
def test_a_page_that_missed_a_restore_and_a_restart_follows_on_reconnect(
    live_server: LiveServer, page: Any, tmp_path: Path
) -> None:
    """The new server run counts no restore, but the page was made by an earlier one (AR-20)."""

    app = live_server(["success"], tmp_path)
    store, notes = app["store"], NoteStore(app["store"].root)
    first = write_legacy_run(store, 1, "discussion")
    notes.add("Restored Auto note", auto_run=1)
    archive = clear_project(store, "history", view_limit=1000)
    second = write_legacy_run(store, 2, "discussion")
    notes.add("Replaced Auto note", auto_run=2)
    page.goto(f"{app['base_url']}/projects/Verify/chat")
    status, listed, typed = page.locator("#auto-status"), page.locator("#auto-notes-list"), page.locator("#auto-note-text")
    expect(status).to_have_attribute("data-auto-id", second)
    typed.fill("Half a thought")
    page.locator("#chat-composer textarea").fill("Half a message")
    page.wait_for_timeout(500)  # the first events after connecting change nothing
    expect(listed).to_contain_text("Replaced Auto note")

    shown = restore.preview(store, archive.name)  # what a start-up finishes: no server run counts it
    prepared = restore.prepare(store, archive.name, shown.level, shown.token)
    restore.swap(prepared)
    restore.finish(prepared)
    page.evaluate("""() => {
        const old = document.getElementById("transfer-panels"), fresh = old.cloneNode(true);
        fresh.dataset.restore = "0badcafe.3";  // the run of the server that stopped
        old.replaceWith(fresh);
        htmx.process(fresh);
    }""")
    expect(status).to_have_attribute("data-auto-id", first)
    expect(listed).to_contain_text("Restored Auto note")
    expect(listed).not_to_contain_text("Replaced")
    expect(typed).to_have_value("Half a thought")
    expect(page.locator("#chat-composer textarea")).to_have_value("Half a message")
