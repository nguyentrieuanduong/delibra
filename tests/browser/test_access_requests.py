"""Access requests are decided item by item, then Continue resumes the paused run (P2 Task 5)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import expect

from app.access_requests import RequestStore
from app.auto import AutoManager
from app.coding import CODE_EXECUTION_VERIFIED_VERSIONS, CodingEnvState
from tests.browser.conftest import LiveServer


def enable_code(store, monkeypatch: pytest.MonkeyPatch, session_id: str) -> None:
    store.set_coding_enabled(True)
    store.set_coding_env(CodingEnvState(status="ready", tool="existing", dir=".venv"))
    (store.project_path / ".venv" / "bin").mkdir(parents=True)
    config = store.load_session(session_id)
    config.code_execution = True
    store.save_session(config)
    monkeypatch.setitem(CODE_EXECUTION_VERIFIED_VERSIONS, "claude", "1")

    async def build_version(self, agent: str) -> str:
        return "1"

    monkeypatch.setattr(AutoManager, "_build_version", build_version)


def wait_for(predicate, timeout: float = 20.0) -> None:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("condition not reached")


@pytest.mark.browser
def test_continue_waits_for_every_item_and_resumes_with_the_decisions_unchanged(
    live_server: LiveServer, page: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = live_server(["access-request-sensitive", "success", "success"], tmp_path)
    store, (alpha, beta) = app["store"], app["session_ids"]
    enable_code(store, monkeypatch, alpha)
    manager = app["app"].state.auto_manager
    created = app["run"](manager.create(app["project_id"], topic="Crawl the filings", participant_ids=[alpha, beta],
                                        agreement_policy="all_agree", max_cycles=1, preparation_enabled=False))
    wait_for(lambda: manager.get(app["project_id"], created.id).status == "stopped")
    assert manager.get(app["project_id"], created.id).terminal_reason == "paused: Alpha needs access (R1)"

    page.goto(f"{app['base_url']}/projects/Verify/chat")
    paused = page.locator("#auto-access-requests")
    expect(paused).to_contain_text("R1")
    expect(paused.locator(".access-sensitive")).to_have_text("Sensitive: may hold secrets")
    continue_button = paused.get_by_role("button", name="Continue")
    expect(continue_button).to_be_disabled()
    # The narrow Auto box keeps an item's three buttons on one row (user decision 2026-12-02).
    boxes = [button.bounding_box() for button in paused.locator("#auto-access-requests-R1-2 .access-actions button").all()]
    section = paused.bounding_box()
    assert len({round(box["y"]) for box in boxes}) == 1, boxes
    assert boxes[-1]["x"] + boxes[-1]["width"] <= section["x"] + section["width"], (boxes[-1], section)

    paused.locator("#auto-access-requests-R1-1").get_by_role("button", name="Approve for this agent").click()
    expect(page.locator("#access-requests-R1-1 .access-status")).to_have_text("approved for this agent")
    expect(continue_button).to_be_disabled()
    panel = page.locator("#access-requests")
    panel.locator("#access-requests-R1-2").get_by_role("button", name="Deny").click()
    # As a person does: see the result before the next click (a click whose press and release
    # straddle a section refresh is lost; reported as a residual race).
    expect(panel.locator("#access-requests-R1-2 .access-status")).to_have_text("denied")
    panel.locator("#access-requests-R1-3").get_by_role("button", name="Deny").click()
    expect(page.locator("#auto-access-requests-R1-3 .access-status")).to_have_text("denied")
    expect(continue_button).to_be_enabled()

    continue_button.click()
    wait_for(lambda: manager.get(app["project_id"], created.id).status == "limit_reached")
    record = manager.get(app["project_id"], created.id)
    assert [(turn.session_id, turn.continues) for turn in record.discussion] == [
        (alpha, None), (alpha, record.discussion[0].round_n), (beta, None)]
    assert [item.status for item in RequestStore(store).load().find("R1").items] == [
        "approved_agent", "denied", "denied"]
    assert store.load_session(alpha).code_grants == ["corpus"]
    expect(page.locator("#auto-status")).to_contain_text("limit_reached", timeout=10_000)


@pytest.mark.browser
def test_decisions_clicked_right_after_each_refresh_all_land(
    live_server: LiveServer, page: Any, tmp_path: Path
) -> None:
    """htmx attaches handlers to swapped-in buttons only when it settles; a click
    in that window used to do nothing (screenshot run 2026-12-02)."""

    from app.access_requests import Item, classify

    app = live_server(["success"], tmp_path)
    store, (alpha, _beta) = app["store"], app["session_ids"]
    config = store.load_session(alpha)
    items = [Item("write", f"folder{index}", "needed", "folder") for index in range(1, 7)]
    RequestStore(store).add(config, auto_run=None, cycle=None, round_n=1, blocking=False,
                            classified=[classify(store, config, item, global_roots=[]) for item in items])

    page.goto(f"{app['base_url']}/projects/Verify/chat")
    panel = page.locator("#access-requests")
    for number in range(1, 7):
        panel.locator(f"#access-requests-R1-{number}").get_by_role("button", name="Deny").click()
        expect(panel.locator(f"#access-requests-R1-{number} .access-status")).to_have_text("denied", timeout=3_000)
    assert [item.status for item in RequestStore(store).load().find("R1").items] == ["denied"] * 6


@pytest.mark.browser
def test_chat_continue_becomes_available_when_the_reply_that_filed_the_request_ends(
    live_server: LiveServer, page: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply ending changes no request, so only the Continue state tells the page
    to refresh (review round 1: Continue stayed disabled)."""

    from app.runner import RunManager

    app = live_server(["access-request-hold"], tmp_path)
    store, (alpha, _beta) = app["store"], app["session_ids"]
    enable_code(store, monkeypatch, alpha)

    async def cli_version(self, agent: str) -> str:
        return "1"

    monkeypatch.setattr(RunManager, "_cli_version", cli_version)
    app["run"](app["app"].state.manager.start(app["project_id"], alpha, "Crawl it"))
    wait_for(lambda: bool(RequestStore(store).load().requests))

    page.goto(f"{app['base_url']}/projects/Verify/chat")
    panel = page.locator("#access-requests")
    panel.locator("#access-requests-R1-1").get_by_role("button", name="Approve for this agent").click()
    expect(panel.locator("#access-requests-R1-1 .access-status")).to_have_text("approved for this agent")
    panel.locator("#access-requests-R1-2").get_by_role("button", name="Deny").click()
    expect(panel.locator("#access-requests-R1-2 .access-status")).to_have_text("denied")
    continue_button = panel.locator("#access-requests-R1 button.access-continue")
    expect(continue_button).to_be_disabled()  # the reply is still running

    (store.workspace_dir(alpha) / "release").write_text("done")
    wait_for(lambda: store.load_session(alpha).status == "idle")
    expect(continue_button).to_be_visible(timeout=10_000)
    expect(continue_button).to_be_enabled()
