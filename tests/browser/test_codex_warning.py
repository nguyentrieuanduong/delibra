"""Browser feedback for a failed Linux sandbox probe."""

import pytest
from playwright.sync_api import expect

from app import platform_support as ps
from tests.platform_marks import qualified_linux


@pytest.mark.browser
@pytest.mark.parametrize("tab,provider,state", [
    ("chat", "codex", ps.BWRAP_BLOCKED),
    ("settings/agents", "codex", ps.BWRAP_WEAK),
    ("chat", "claude", ps.BWRAP_BLOCKED),
    ("chat", "codex", "ok"),
], ids=["chat", "settings", "claude", "working"])
def test_agent_creation_warns_without_blocking(live_server, page, tmp_path, monkeypatch, tab, provider, state) -> None:
    app = live_server(["success"], tmp_path)
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    qualified_linux(monkeypatch, state=state)
    messages = []

    def accept(dialog):
        messages.append(dialog.message)
        dialog.accept()

    page.on("dialog", accept)
    page.goto(f"{app['base_url']}/projects/Verify/{tab}")
    page.get_by_text("Create agent" if tab == "chat" else "Create session", exact=True).first.click()
    form = page.locator("form[data-agent-defaults]").first
    form.locator("[name=name]").fill("Gamma")
    form.locator("[name=agent]").select_option(provider)
    with page.expect_response(lambda r: r.url.endswith("/sessions") and r.request.method == "POST"):
        form.locator("button[type=submit]").click()
    assert any(s.name == "Gamma" and s.agent == provider for s in app["store"].list_sessions())
    if provider == "codex" and state != "ok":
        assert len(messages) == 1
        assert '"unsandboxed_providers": ["codex"]' in messages[0]
        assert "config.json" in messages[0] and "restart Delibra" in messages[0]
    else:
        assert messages == []


@pytest.mark.browser
def test_auto_shows_codex_refusal_without_losing_the_topic(live_server, page, tmp_path, monkeypatch) -> None:
    app = live_server(["success"], tmp_path)
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    qualified_linux(monkeypatch, state=ps.BWRAP_BLOCKED)
    monkeypatch.setattr(ps, "read_host", lambda: ps.Host("ubuntu", "24.04", "aarch64"))
    session = app["store"].load_session(app["session_ids"][0])
    session.agent = "codex"
    app["store"].save_session(session)

    async def version(agent):
        return "codex-cli 0.175.0" if agent == "codex" else "2.1.345"

    monkeypatch.setattr(app["app"].state.auto_manager, "_build_version", version)
    page.goto(f"{app['base_url']}/projects/Verify/chat?auto_setup=1")
    setup = page.locator("[data-auto-setup-dialog]")
    setup.locator("[name=topic]").fill("Keep this topic")
    messages = []

    def accept(dialog):
        messages.append(dialog.message)
        dialog.accept()

    page.on("dialog", accept)
    with page.expect_event("dialog", timeout=6000):
        setup.locator("button[type=submit]").click()
    [message] = messages
    assert 'Alpha' in message and '"unsandboxed_providers": ["codex"]' in message
    assert "config.json" in message and "restart Delibra" in message
    expect(setup).to_be_visible()
    expect(setup.locator("[name=topic]")).to_have_value("Keep this topic")
    assert not app["store"].list_auto_runs()
