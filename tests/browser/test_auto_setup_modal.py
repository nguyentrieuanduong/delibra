"""The Start Auto dialog is a modal at the Message box, wholly inside the viewport."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import expect

from tests.browser.conftest import LiveServer

AUTO_DIALOG = "[data-auto-setup-dialog]"


def open_auto_setup(page: Any, base_url: str, height: int) -> Any:
    page.set_viewport_size({"width": 1400, "height": height})
    page.goto(f"{base_url}/projects/Verify/chat")
    page.click("[data-auto-open]")
    dialog = page.locator(AUTO_DIALOG)
    expect(dialog).to_be_visible(timeout=10_000)
    return dialog


@pytest.mark.browser
def test_start_auto_opens_as_a_modal_at_the_message_box(
    live_server: LiveServer,
    page: Any,
    tmp_path: Path,
) -> None:
    app = live_server(["success"], tmp_path)
    dialog = open_auto_setup(page, app["base_url"], 900)

    assert dialog.evaluate("node => node.matches(':modal')")
    box = dialog.bounding_box()
    composer = page.locator("#chat-composer").bounding_box()
    assert abs(box["y"] - composer["y"]) <= 1, (box, composer)
    assert abs(box["x"] - composer["x"]) <= 1, (box, composer)
    assert box["y"] + box["height"] <= 900, box

    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)


@pytest.mark.browser
def test_start_auto_fits_a_short_viewport(
    live_server: LiveServer,
    page: Any,
    tmp_path: Path,
) -> None:
    app = live_server(["success"], tmp_path)
    dialog = open_auto_setup(page, app["base_url"], 600)

    box = dialog.bounding_box()
    assert box["y"] >= 0 and box["y"] + box["height"] <= 600, box
    submit = page.locator(f"{AUTO_DIALOG} form button[type=submit]")
    submit.scroll_into_view_if_needed()
    expect(submit).to_be_in_viewport()


@pytest.mark.browser
def test_start_auto_has_no_build_choice_and_marks_code_execution_agents(
    live_server: LiveServer,
    page: Any,
    tmp_path: Path,
) -> None:
    from app.coding import CodingEnvState

    app = live_server(["success"], tmp_path)
    store = app["store"]
    # A project ready for build runs offered the Build choice before P1a.
    store.set_coding_enabled(True)
    store.set_coding_env(CodingEnvState(status="ready", tool="existing"))
    alpha = store.load_session(app["session_ids"][0])
    alpha.code_execution = True
    store.save_session(alpha)
    dialog = open_auto_setup(page, app["base_url"], 900)

    assert dialog.locator("input[name=kind][value=build]").count() == 0
    rows = dialog.locator("[data-auto-order-item]")
    texts = [rows.nth(index).inner_text() for index in range(rows.count())]
    assert [("code execution" in text) for text in texts] == [True, False], texts


@pytest.mark.browser
def test_with_one_agent_start_stays_disabled_after_a_change(
    live_server: LiveServer,
    page: Any,
    tmp_path: Path,
) -> None:
    app = live_server(["success"], tmp_path)
    page.set_viewport_size({"width": 1400, "height": 900})
    page.goto(f"{app['base_url']}/projects/Verify/chat")
    # Another tab deletes Beta: this page still offers Auto, and the dialog the
    # server sends now has one agent, so its Start comes disabled.
    app["store"].delete_session(app["session_ids"][1])
    page.click("[data-auto-open]")
    dialog = page.locator(AUTO_DIALOG)
    expect(dialog).to_be_visible(timeout=10_000)
    start = dialog.get_by_role("button", name="Start Auto", exact=True)
    expect(start).to_be_disabled()

    # R2-Q2-1 / R3-Q3-4: the dialog's change handler keeps the server's own reason.
    dialog.locator("[name=topic]").fill("One agent")
    dialog.locator("form").evaluate("form => form.dispatchEvent(new Event('change', {bubbles: true}))")
    for box in dialog.locator("input[name=participant_id]").all():
        box.click()
        box.click()

    expect(start).to_be_disabled()


@pytest.mark.browser
def test_more_than_half_sets_n_for_the_ticked_agents(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success"], tmp_path)
    dialog = open_auto_setup(page, app["base_url"], 900)
    number = dialog.locator("[name=agreement_threshold]")
    number.evaluate("field => { field.value = '1'; }")
    expect(number).to_be_disabled()
    dialog.get_by_role("button", name="More than half").click()
    expect(dialog.locator("[name=agreement_policy][value=n_agree]")).to_be_checked()
    expect(number).to_be_enabled()
    expect(number).to_have_value("2")
    expect(dialog).to_be_visible()  # the button submits nothing


@pytest.mark.browser
def test_continue_auto_shows_each_agreement_radio_beside_its_text(
    live_server: LiveServer, page: Any, tmp_path: Path
) -> None:
    app = live_server(["success"], tmp_path)
    started = httpx.post(f"{app['base_url']}/projects/Verify/auto-runs", data={
        "topic": "T", "participant_id": app["session_ids"], "agreement_policy": "n_agree",
        "agreement_threshold": "2", "max_cycles": "1", "turn_timeout_seconds": "60"})
    assert started.status_code == 202, started.text
    page.set_viewport_size({"width": 1400, "height": 900})
    page.goto(f"{app['base_url']}/projects/Verify/chat")
    form = page.locator("#auto-status details.auto-resume")
    expect(form).to_be_visible(timeout=20_000)
    form.locator("summary").click()
    rows = form.locator("[data-agreement] label")
    expect(rows).to_have_count(3)
    for row in rows.all():
        radio, text = row.evaluate("""label => {
            const words = document.createRange();
            words.selectNodeContents(label.lastChild);
            return [label.querySelector("input"), words].map((item) => {
                const box = item.getBoundingClientRect();
                return { middle: box.y + box.height / 2, left: box.x, right: box.right };
            });
        }""")
        assert abs(radio["middle"] - text["middle"]) <= 4 and radio["right"] <= text["left"] + 1, (radio, text)
    page.set_viewport_size({"width": 1000, "height": 900})  # a narrow panel: the N row wraps
    panel = page.locator("#auto-status").bounding_box()
    for part in (form.locator("[data-agreement]"), form.get_by_role("button", name="More than half")):
        box = part.bounding_box()
        assert box["x"] + box["width"] <= panel["x"] + panel["width"] + 1, (box, panel)


@pytest.mark.browser
def test_n_follows_the_chosen_radio_and_the_ticked_agents(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success"], tmp_path)
    dialog = open_auto_setup(page, app["base_url"], 900)
    number = dialog.locator("[name=agreement_threshold]")
    dialog.locator("[name=agreement_policy][value=n_agree]").check()
    expect(number).to_be_enabled()
    expect(number).to_have_attribute("max", "2")
    dialog.locator("input[name=participant_id]").last.uncheck()
    expect(number).to_have_attribute("max", "1")
    dialog.locator("[name=agreement_policy][value=all_agree]").check()
    expect(number).to_be_disabled()
