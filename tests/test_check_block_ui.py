"""Final review, item 3 (UI): the blocked agent's red line and its loopback-only control
on the agent card, the composer, the Settings agents tab and a paused Auto run."""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.test_check_block import LOCAL, WORDING, _block
from tests.test_code_execution_lan import ALPHA, LAN, lan_app


def test_the_agent_card_composer_and_settings_show_the_block_and_its_control(tmp_path) -> None:
    app, store, prefix = lan_app(tmp_path, code=True)
    _block(store)
    for client, enabled in ((LOCAL, True), (LAN, False)):
        with TestClient(app, base_url="http://localhost", client=client) as browser:
            chat = browser.get(f"{prefix}/chat?agent={ALPHA}").text
            settings = browser.get(f"{prefix}/settings/agents").text
        for page in (chat, settings):
            assert WORDING in page  # one wording: the card, the composer, the settings tab
            assert f"/sessions/{ALPHA}/check-block/clear" in page
            button = page[page.index(f"/sessions/{ALPHA}/check-block/clear"):]
            button = button[:button.index("</button>")]
            assert ("disabled" in button) is not enabled, client
        assert f'id="composer-check-block">{WORDING}</p>' in chat and "data-refusal-popup" in chat


def test_a_paused_auto_run_names_the_blocked_participant_with_its_control(tmp_path) -> None:
    from tests.test_auto import seed_durable_auto

    app, store, prefix = lan_app(tmp_path, code=True)
    _block(store)
    seed_durable_auto(store, auto_id="6" * 32, status="stopped", publish=False)
    record = store.load_auto_run_reference("1")
    record.terminal_reason = f"paused: {WORDING}"
    store.save_auto_run(record)
    for client, enabled in ((LOCAL, True), (LAN, False)):
        with TestClient(app, base_url="http://localhost", client=client) as browser:
            page = browser.get(f"{prefix}/chat?agent={ALPHA}").text
            page = page[page.index('id="auto-status"'):]
        assert 'class="auto-terminal-reason error"' in page
        assert f"paused: {WORDING}" in page and 'value="auto"' in page
        assert page.count(WORDING) == 1  # the reason says it; the control does not repeat it
        button = page[page.index(f"/sessions/{ALPHA}/check-block/clear"):]
        assert ("disabled" in button[:button.index("</button>")]) is not enabled
