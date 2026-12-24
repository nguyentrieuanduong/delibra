"""The workflow editor and a run's page in a real browser."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import expect

from app.workflow_library import WorkflowLibrary
from app.workflows import FORMAT, Workflow
from tests.browser.conftest import LiveServer


def _save(app: dict[str, Any], *tasks: dict[str, Any]) -> None:
    WorkflowLibrary(app["app"].state.settings.home).save(Workflow.from_dict({
        "format": FORMAT, "id": "mine", "name": "Mine", "roles": ["Lead", "Second"],
        "stages": [{"id": "s", "name": "First stage", "items": list(tasks)}]}))


def _alert_after(page: Any, click: Any) -> str:
    """The pop-up a click leads to, however late the answer comes."""

    alerts: list[str] = []
    page.once("dialog", lambda dialog: (alerts.append(dialog.message), dialog.accept()))
    click()
    for _ in range(100):
        if alerts:
            break
        page.wait_for_timeout(50)
    assert alerts, "no pop-up"
    return alerts[0]


def _settled(page: Any) -> None:
    """htmx wires new buttons a moment after it inserts them; a script can click before that."""

    page.wait_for_function("!document.querySelector('.htmx-request, .htmx-swapping, .htmx-settling, .htmx-added')")


def _task(item_id: str, mode: str = "single", **more: Any) -> dict[str, Any]:
    return {"kind": "task", "id": item_id, "name": f"Task {item_id}", "mode": mode, **more}


@pytest.mark.browser
def test_editing_keeps_unsaved_text_and_a_refused_save_pops_up(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success"], tmp_path)
    _save(app, _task("a"), _task("b"))
    page.goto(f"{app['base_url']}/settings/workflows/mine")
    page.fill("[name='a.instructions']", "Look at two sources")
    page.select_option("[name='a.mode']", "debate")
    expect(page.locator("[name='a.agreement']")).to_be_visible()
    _settled(page)
    expect(page.locator("[name='a.instructions']")).to_have_value("Look at two sources")
    page.get_by_role("button", name="Remove").nth(2).click()
    expect(page.locator("[name='b.name']")).to_have_count(0)
    _settled(page)

    page.fill("[name='a.name']", "")
    message = _alert_after(page, page.get_by_role("button", name="Save workflow").click)
    assert message == "Nothing was saved: Task name must not be empty"
    expect(page.locator("[name='a.instructions']")).to_have_value("Look at two sources")
    page.fill("[name='a.name']", "Compare")
    page.get_by_role("button", name="Save workflow").click()
    expect(page.locator("[name='a.name']")).to_have_value("Compare")
    saved = WorkflowLibrary(app["app"].state.settings.home).get("mine")
    assert [(item.name, item.mode) for item in saved.stages[0].items] == [("Compare", "debate")]


@pytest.mark.browser
def test_a_run_updates_by_itself_and_keeps_text_being_typed(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success"], tmp_path, delay=0.3)
    _save(app, _task("a", "chat"), _task("b", decision=True), _task("c"))
    page.goto(f"{app['base_url']}/projects/Verify/workflows?workflow=mine")
    page.fill("[name='topic']", "Which tool?")
    page.get_by_role("button", name="Start workflow").click()
    first = page.locator("#task-a")
    expect(first).to_contain_text("Waiting for you", timeout=15_000)
    expect(first.locator(".workflow-turn[open] .output")).to_be_visible(timeout=10_000)

    first.get_by_label("Message").fill("half a mess")
    app["run"](app["app"].state.workflow_manager.note(app["project_id"], 1, "a", "Another tab's note"))
    expect(first).to_contain_text("Another tab's note", timeout=10_000)
    expect(first.get_by_label("Message")).to_have_value("half a mess")
    first.get_by_label("Message").fill("What about cost?")
    first.get_by_role("button", name="Send").click()
    expect(first.locator(".workflow-turn")).to_have_count(2, timeout=15_000)
    expect(first.get_by_label("Message")).to_have_value("")
    first.get_by_role("button", name="Approve and continue").click()

    second = page.locator("#task-b")
    choice = second.get_by_label("What do you choose?")
    expect(choice).to_be_visible(timeout=15_000)
    choice.fill("The small tool")
    second.get_by_role("button", name="Save my decision").click()
    expect(page.locator("#workflow-status")).to_contain_text("Finished", timeout=15_000)
    expect(second).to_contain_text("The small tool")


@pytest.mark.browser
def test_stopping_a_working_agent_and_a_refusal_pops_up(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["sleep", "success"], tmp_path)
    _save(app, _task("a", approval=True))
    page.goto(f"{app['base_url']}/projects/Verify/workflows?workflow=mine")
    page.fill("[name='topic']", "T")
    page.get_by_role("button", name="Start workflow").click()
    card = page.locator("#task-a")
    expect(card.locator(".live-round")).to_be_visible(timeout=10_000)
    expect(card.locator(".live-round").get_by_role("button", name="Cancel")).to_have_count(0)
    card.get_by_role("button", name="Stop").click()
    expect(card).to_contain_text("Stopped by you", timeout=10_000)
    card.get_by_role("button", name="Retry").click()
    approve = card.get_by_role("button", name="Approve and continue")
    expect(approve).to_be_visible(timeout=15_000)

    card.locator("[name='shown']").evaluate("field => { field.value = '1'; }")
    assert "newer reply" in _alert_after(page, approve.click)


@pytest.mark.browser
def test_leaving_the_editor_warns_about_a_changed_draft(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success"], tmp_path)
    _save(app, _task("a"))
    page.goto(f"{app['base_url']}/settings/workflows/mine")
    page.get_by_role("button", name="Add stage").click()
    expect(page.locator(".workflow-stage")).to_have_count(2)
    _settled(page)
    kinds: list[str] = []
    page.once("dialog", lambda dialog: (kinds.append(dialog.type), dialog.accept()))
    page.get_by_role("link", name="All workflows").click()
    expect(page).to_have_url(f"{app['base_url']}/settings/workflows")
    assert kinds == ["beforeunload"]


@pytest.mark.browser
def test_a_button_clicked_before_htmx_wired_it_still_works(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["sleep"], tmp_path)
    _save(app, _task("a"))
    page.goto(f"{app['base_url']}/projects/Verify/workflows?workflow=mine")
    page.fill("[name='topic']", "T")
    page.get_by_role("button", name="Start workflow").click()
    expect(page.locator("#task-a .live-round")).to_be_visible(timeout=10_000)
    _settled(page)
    # A copy has no listeners: the state of every form for a moment after a status update.
    page.locator("form[hx-confirm]").first.evaluate("form => form.replaceWith(form.cloneNode(true))")
    asked = _alert_after(page, page.get_by_role("button", name="End run").click)
    assert asked.startswith("End this run")
    expect(page.locator("#workflow-status")).to_contain_text("Ended by you", timeout=10_000)


@pytest.mark.browser
def test_an_update_does_not_interrupt_typing(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["sleep"], tmp_path)
    _save(app, _task("a"), _task("b", "chat"))
    page.goto(f"{app['base_url']}/projects/Verify/workflows?workflow=mine")
    page.fill("[name='topic']", "T")
    page.get_by_role("button", name="Start workflow").click()
    expect(page.locator("#task-a .live-round")).to_be_visible(timeout=10_000)
    _settled(page)
    page.locator("#task-b summary", has_text="Add a note").click()
    note = page.locator("#task-b [name='text']")
    note.click()
    page.keyboard.type("Look 2025")
    for _ in range(4):
        page.keyboard.press("ArrowLeft")
    with page.expect_response(lambda response: response.url.endswith("/1/status")):
        page.evaluate("fetch(location.pathname + '/tasks/b/note', {method: 'POST', body: new URLSearchParams({text: 'other tab'})})")
    _settled(page)
    page.keyboard.type("at ")
    expect(note).to_have_value("Look at 2025")


@pytest.mark.browser
def test_a_choice_survives_an_update_from_another_tab(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success"], tmp_path)
    _save(app, _task("a", decision=True), _task("b"))
    page.goto(f"{app['base_url']}/projects/Verify/workflows?workflow=mine")
    page.fill("[name='topic']", "Which tool?")
    page.get_by_role("button", name="Start workflow").click()
    card = page.locator("#task-a")
    stop = card.locator("[name='next_step'][value='stop']")
    expect(stop).to_be_visible(timeout=15_000)
    _settled(page)
    card.locator("[name='choice']").fill("Do not continue")
    stop.check()
    manager = app["app"].state.workflow_manager
    for text in ("One", "Two"):
        app["run"](manager.note(app["project_id"], 1, "a", f"{text} from another tab"))
        expect(card).to_contain_text(f"{text} from another tab", timeout=10_000)
        _settled(page)
        expect(stop).to_be_checked()
        assert card.locator("[name='next_step']:checked").count() == 1
    card.get_by_role("button", name="Save my decision").click()
    expect(page.locator("#workflow-status")).to_contain_text("Stopped by your decision", timeout=10_000)
    run = manager.get(app["project_id"], 1)
    assert (run.tasks["a"].decisions[-1].action, run.tasks["b"].status) == ("stop", "pending")


@pytest.mark.browser
def test_answers_records_and_lists_keep_what_is_typed(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["workflow-record-question", "workflow-record", "workflow-list", "success"], tmp_path)
    _save(app, _task("a", decision=True), _task("b"),
          _task("c", repeat={"grouping": "adaptive", "limit": None, "source": "b"}))
    page.goto(f"{app['base_url']}/projects/Verify/workflows?workflow=mine")
    page.fill("[name='topic']", "Which tool?")
    page.get_by_role("button", name="Start workflow").click()
    first, manager = page.locator("#task-a"), app["app"].state.workflow_manager
    answer = first.locator("[name='answer']")
    expect(answer).to_be_visible(timeout=15_000)
    answer.fill("Last ye")
    app["run"](manager.note(app["project_id"], 1, "a", "Another tab's note"))
    expect(first).to_contain_text("Another tab's note", timeout=10_000)
    expect(answer).to_have_value("Last ye")
    answer.fill("Last year")
    first.get_by_role("button", name="Save answer").click()

    advice = first.locator("[name='record_recommendation']")
    expect(first.locator(".workflow-turn")).to_have_count(2, timeout=15_000)
    expect(advice).to_have_value("Use the small tool", timeout=15_000)
    expect(first).to_contain_text("Your answer: Last year")
    _settled(page)
    advice.fill("Use the small tool for a year")
    app["run"](manager.note(app["project_id"], 1, "a", "One more note"))
    expect(first).to_contain_text("One more note", timeout=10_000)
    expect(advice).to_have_value("Use the small tool for a year")
    first.locator("[name='option_name']").first.fill("")
    _settled(page)
    assert "name" in _alert_after(page, first.get_by_role("button", name="Save my decision").click)
    expect(advice).to_have_value("Use the small tool for a year")
    first.locator("[name='option_name']").first.fill("Small tool")
    first.locator("[name='limit.c']").fill("1")
    first.get_by_role("button", name="Save my decision").click()

    waiting = page.locator("#list-c")
    expect(waiting).to_contain_text("1 of 2 may run", timeout=15_000)
    expect(page.locator("#task-c_1")).to_contain_text("Cost")
    _settled(page)
    waiting.get_by_role("button", name="Leave them out").click()
    expect(page.locator("#workflow-status")).to_contain_text("Finished", timeout=15_000)
    expect(first).to_contain_text("Use the small tool for a year")


@pytest.mark.browser
def test_a_list_takes_as_many_items_as_a_run_may_have(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success"], tmp_path)
    _save(app, _task("b", repeat={"grouping": "adaptive", "limit": None, "source": ""}))
    page.goto(f"{app['base_url']}/projects/Verify/workflows?workflow=mine")
    page.fill("[name='topic']", "Which company?")
    page.get_by_role("button", name="Start workflow").click()
    rows, add = page.locator("#list-b .workflow-item-head"), page.get_by_role("button", name="Add a row")
    expect(rows).to_have_count(3, timeout=15_000)
    for place in range(4):
        if place == 3:
            add.click()
        rows.nth(place).locator("[name='item_title']").fill(f"Company {place + 1}")
        rows.nth(place).locator("[name='item_sources']").fill("https://example.org")
    assert rows.nth(3).locator("label").first.inner_text().splitlines()[0].strip() == "Group 4"  # on one line
    for _ in range(46):
        add.click()
    expect(rows).to_have_count(50)
    expect(add).to_be_hidden()
    page.get_by_role("button", name="Save the list").click()
    expect(page.locator("#task-b_4")).to_contain_text("Company 4", timeout=15_000)


def test_going_back_and_branching_from_the_run_page(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success"], tmp_path)
    _save(app, _task("a"), _task("b", approval=True))
    page.goto(f"{app['base_url']}/projects/Verify/workflows?workflow=mine")
    page.fill("[name='topic']", "T")
    page.get_by_role("button", name="Start workflow").click()
    expect(page.locator("#task-b").get_by_role("button", name="Approve and continue")).to_be_visible(timeout=15_000)

    page.get_by_role("link", name="Go back or branch").click()
    form = page.locator("form.workflow-change").first
    form.get_by_label("What should they look at?").fill("Check the second source")
    messages: list[str] = []

    def answer(dialog: Any) -> None:
        messages.append(dialog.message)
        dialog.accept()

    page.on("dialog", answer)
    form.get_by_role("button", name="Go back").click()
    page.wait_for_function("() => !document.querySelector('.htmx-request')")
    for _ in range(100):
        if len(messages) == 2:
            break
        page.wait_for_timeout(50)
    assert "built on them again" in messages[0] and "Choose at least one task" in messages[1]
    expect(form.get_by_label("What should they look at?")).to_have_value("Check the second source")
    form.get_by_label("Task a").check()
    form.get_by_role("button", name="Go back").click()
    expect(page.locator("#task-a")).to_contain_text("version 2", timeout=15_000)
    expect(page.locator("#task-a")).to_contain_text("Check the second source")
    expect(page.locator("#task-b").get_by_role("button", name="Approve and continue")).to_be_visible(timeout=15_000)

    page.get_by_role("link", name="Go back or branch").click()
    branch = page.locator("form.workflow-change").nth(1)
    branch.get_by_label("Task b").check()
    branch.get_by_label("Name").fill("Second view")
    branch.get_by_label("What does it explore?").fill("What if the source is wrong?")
    branch.get_by_role("button", name="Create the branch").click()
    expect(page.locator("#path-2")).to_contain_text("Second view", timeout=15_000)
    expect(page.locator("#task-2__a")).to_contain_text("Done before this path branched off")
    expect(page.locator("#task-2__b").get_by_role("button", name="Approve and continue")).to_be_visible(timeout=15_000)


@pytest.mark.browser
def test_the_agents_proposal_to_go_back_is_followed_with_one_button(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success", "workflow-return", "success"], tmp_path)
    _save(app, _task("a"), _task("e", compare=True, approval=True))
    page.goto(f"{app['base_url']}/projects/Verify/workflows?workflow=mine")
    page.fill("[name='topic']", "T")
    page.get_by_role("button", name="Start workflow").click()
    card = page.locator("#task-e")
    expect(card).to_contain_text("Is the 2024 price still valid?", timeout=15_000)
    _settled(page)
    message = _alert_after(page, card.get_by_role("button", name="Go back as proposed").click)
    assert message.startswith("Do this now?")
    expect(page.locator("#task-a")).to_contain_text("version 2", timeout=15_000)
    expect(page.locator("#task-a")).to_contain_text("Is the 2024 price still valid?")
