"""Listing and removing approved access (P2 Task 9): agent grants and project grants."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import SessionConfig
from app.security import CODING_ONLY_HERE
from app.storage import ProjectStore, RegistryStore

LOCAL = ("127.0.0.1", 5000)
LAN = ("192.168.1.20", 5000)
ALPHA = "1" * 32


def make_app(tmp_path: Path):
    settings = Settings(home=tmp_path / "home", run_timeout=10, allowed_clients=("192.168.1.0/24",))
    project_dir = tmp_path / "project"
    for folder in ("corpus", "shared"):
        (project_dir / folder).mkdir(parents=True)
    store = ProjectStore(RegistryStore(settings.home).register("Grants", project_dir))
    store.create_session(SessionConfig(
        id=ALPHA, name="Alpha", agent="claude", model="fake", effort="low", role_instructions="",
        cli_session_id=None, status="idle", created_at="2026-12-02T00:00:00Z", rounds=[], code_execution=True,
    ))
    store.update_session_grants(ALPHA, lambda config: (
        config.code_grants.extend(["corpus", ".env"]), config.code_hosts.append("api.example.org")))
    policy = store.coding_policy()
    policy.code_grants = ["shared"]
    store.replace_coding_policy(policy)
    app = create_app(settings_override=settings,
                     provider_commands={"claude": "/missing/claude", "codex": "/missing/codex"})
    return app, store, f"/projects/{quote(store.project.name, safe='')}"


def test_removing_an_agent_grant_or_host_from_this_machine(tmp_path) -> None:
    app, store, prefix = make_app(tmp_path)
    url = f"{prefix}/sessions/{ALPHA}/code-grants"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        removed = local.post(url, data={"kind": "write", "value": ".env"})
        host = local.post(url, data={"kind": "host", "value": "api.example.org"})
        missing = local.post(url, data={"kind": "write", "value": "nothere"})
        bad = local.post(url, data={"kind": "read", "value": "corpus"})
    assert removed.status_code == 200 and "corpus" in removed.text and ".env" not in removed.text
    assert host.status_code == 200 and "api.example.org" not in host.text
    assert missing.status_code == 404 and bad.status_code == 422
    config = store.load_session(ALPHA)
    assert (config.code_grants, config.code_hosts) == (["corpus"], [])


def test_removing_a_project_grant_from_this_machine(tmp_path) -> None:
    app, store, prefix = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        removed = local.post(f"{prefix}/coding/code-grants", data={"kind": "write", "value": "shared"})
    assert removed.status_code == 200 and "None yet" in removed.text
    assert store.coding_policy().code_grants == []


def test_network_clients_cannot_remove_approved_access(tmp_path) -> None:
    app, store, prefix = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        agent = lan.post(f"{prefix}/sessions/{ALPHA}/code-grants", data={"kind": "write", "value": "corpus"})
        project = lan.post(f"{prefix}/coding/code-grants", data={"kind": "write", "value": "shared"})
    for response in (agent, project):
        assert response.status_code == 403 and response.json()["detail"] == CODING_ONLY_HERE
    assert store.load_session(ALPHA).code_grants == [".env", "corpus"]
    assert store.coding_policy().code_grants == ["shared"]


def _remove_buttons(html: str, container: str) -> list[str]:
    block = html.split(f'id="{container}"', 1)[1].split("</div>", 1)[0]
    return re.findall(r"<button[^>]*>Remove</button>", block)


def test_the_lists_show_on_the_agent_form_and_the_code_execution_tab(tmp_path) -> None:
    app, store, prefix = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        chat = local.get(f"{prefix}/chat").text
        agents = local.get(f"{prefix}/settings/agents").text
        coding = local.get(f"{prefix}/settings/coding").text
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        lan_coding = lan.get(f"{prefix}/settings/coding").text
    for page in (chat, agents):
        buttons = _remove_buttons(page, f"code-grants-{ALPHA}")
        assert len(buttons) == 3 and not any(" disabled" in tag for tag in buttons)
    assert "Approved for the project" in coding
    assert len(_remove_buttons(coding, "project-code-grants")) == 1
    lan_buttons = _remove_buttons(lan_coding, "project-code-grants")
    assert len(lan_buttons) == 1 and all(" disabled" in tag for tag in lan_buttons)
