"""Final review, item 3: an agent whose folder check could not complete is blocked
until the user, from this machine only, allows its turns again."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.models import CheckBlock
from tests.test_code_execution_lan import ALPHA, LAN, lan_app

LOCAL = ("127.0.0.1", 5000)
BLOCK = CheckBlock("figures", "stopped after 1000000 entries", "2026-12-03T00:00:00Z", others=1)
WORDING = ("Code execution blocked for Alpha: Delibra could not finish checking figures and 1 more: stopped after "
           "1000000 entries. Look there for new .git or .delibra entries and folders git would open as a "
           "repository, then allow its turns again.")


def _block(store) -> None:
    config = store.load_session(ALPHA)
    config.check_block = BLOCK
    store.save_session(config)


def test_the_block_survives_a_save_and_a_reload(tmp_path) -> None:
    _app, store, _prefix = lan_app(tmp_path, code=True)
    _block(store)
    assert store.load_session(ALPHA).check_block == BLOCK
    assert store.list_sessions()[0].check_block == BLOCK


def test_this_machine_allows_turns_again(tmp_path) -> None:
    app, store, prefix = lan_app(tmp_path, code=True)
    _block(store)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        response = local.post(f"{prefix}/sessions/{ALPHA}/check-block/clear", data={"return_to": "settings"},
                              follow_redirects=False)
    assert response.status_code == 303
    assert store.load_session(ALPHA).check_block is None


def test_a_network_client_cannot_allow_turns_again(tmp_path) -> None:
    for code in (True, False):
        app, store, prefix = lan_app(tmp_path / str(code), code=code)
        _block(store)
        with TestClient(app, base_url="http://localhost", client=LAN) as lan:
            response = lan.post(f"{prefix}/sessions/{ALPHA}/check-block/clear", follow_redirects=False)
        assert response.status_code == 403 and "Only this machine" in response.json()["detail"]
        assert store.load_session(ALPHA).check_block == BLOCK


def test_a_running_agent_keeps_its_block(tmp_path) -> None:
    app, store, prefix = lan_app(tmp_path, code=True)
    _block(store)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        config = store.load_session(ALPHA)  # after start-up recovery, which settles stale runs
        config.status = "running"
        store.save_session(config)
        response = local.post(f"{prefix}/sessions/{ALPHA}/check-block/clear", follow_redirects=False)
    assert response.status_code == 409
    assert store.load_session(ALPHA).check_block == BLOCK


def test_a_blocked_chat_turn_is_refused_with_the_reason(tmp_path) -> None:
    app, store, prefix = lan_app(tmp_path, code=False)
    _block(store)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        response = local.post(f"{prefix}/sessions/{ALPHA}/run", data={"prompt": "Hello"})
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail == WORDING.replace("Code execution blocked", "Turns blocked")
    assert store.load_session(ALPHA).rounds == []


def test_allowing_turns_from_the_card_returns_the_sidebar_without_the_block(tmp_path) -> None:
    app, store, prefix = lan_app(tmp_path, code=True)
    _block(store)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        response = local.post(f"{prefix}/sessions/{ALPHA}/check-block/clear?agent={ALPHA}",
                              data={"return_to": "chat"}, headers={"HX-Request": "true"})
        settings = local.post(f"{prefix}/sessions/{ALPHA}/check-block/clear",
                              data={"return_to": "settings"}, headers={"HX-Request": "true"})
    assert response.status_code == 200 and 'id="agent-sidebar"' in response.text
    assert "blocked" not in response.text.split('id="agent-sidebar"', 1)[1].split("chat-composer")[0]
    assert settings.status_code == 204 and settings.headers["HX-Refresh"] == "true"
