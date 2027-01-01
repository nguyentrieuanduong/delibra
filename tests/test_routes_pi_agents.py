"""Choosing Pi and a model server for an agent."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import re

import pytest
from fastapi.testclient import TestClient

from app import pi_sessions, platform_support
from app.config import Settings
from app.main import create_app
from app.model_servers import ModelServer, remove_server, save_server
from app.models import SessionConfig
from app.storage import ProjectStore, StorageError

HOME = ModelServer("server-" + "a" * 32, "Home", "http://127.0.0.1:9/v1", "qwen", context=32_768)
AWAY = ModelServer("server-" + "b" * 32, "Away", "http://127.0.0.1:10/v1", "glm", context=32_768)
CHOICE = f"pi:{HOME.id}"


def make(tmp_path: Path, monkeypatch, *servers: ModelServer):
    monkeypatch.setattr(platform_support, "current_system", lambda: "darwin")
    app = create_app(settings_override=Settings(home=tmp_path / "home"))
    for server in servers:
        save_server(tmp_path / "home", server)
    return app


def agents(client: TestClient, tmp_path: Path):
    (tmp_path / "project").mkdir(exist_ok=True)
    project = client.app.state.registry.register("P", tmp_path / "project")
    store = ProjectStore(project)

    def create(**more: str):
        return client.post("/projects/P/sessions", follow_redirects=False, data={
            "name": "Me", "agent": CHOICE, "model": "", "effort": "low", "return_to": "settings", **more})

    return store, create


def local(app) -> TestClient:
    return TestClient(app, client=("127.0.0.1", 50_000), base_url="http://127.0.0.1")


def test_an_agent_gets_pi_and_one_of_the_users_servers(tmp_path: Path, monkeypatch) -> None:
    app = make(tmp_path, monkeypatch, HOME, AWAY)
    with local(app) as client:
        store, create = agents(client, tmp_path)
        assert create().status_code == 303
        session, = store.list_sessions()
        assert (session.agent, session.server, session.server_url, session.model) == ("pi", HOME.id, "", "")
        page = client.get("/projects/P/settings/agents").text
        assert f'<option value="{CHOICE}" selected>Pi · Home</option>' in page and "Pi · Away" in page
        assert "Home · qwen" in page and "CLI default · low" not in page
        chat = client.get("/projects/P/chat").text
        assert "Home · qwen" in chat and f'<option value="{CHOICE}">Pi · Home</option>' in chat

        def edit(**data: str):
            return client.post(f"/projects/P/sessions/{session.id}/edit", data={"return_to": "settings", **data}, follow_redirects=False)

        saved = store.load_session(session.id)
        saved.server_url = HOME.url  # approved for that server only
        store.save_session(saved)
        assert edit(agent=f"pi:{AWAY.id}", model="other", effort="high").status_code == 303
        changed = store.load_session(session.id)
        assert (changed.server, changed.server_url, changed.model, changed.effort) == (AWAY.id, "", "other", "high")
        assert edit(agent="claude", model="opus", effort="max").status_code == 303
        assert store.load_session(session.id).server == ""


def test_what_cannot_be_a_pi_agent_is_refused(tmp_path: Path, monkeypatch) -> None:
    app = make(tmp_path, monkeypatch, HOME)
    with local(app) as client:
        store, create = agents(client, tmp_path)
        for data, said in (({"agent": "pi"}, "Choose a model server"), ({"agent": f"pi:{AWAY.id}"}, "no longer exists"),
                           ({"effort": "max"}, "Effort for pi"), ({"code_execution": "true"}, "no shell")):
            refused = create(**data)
            assert refused.status_code in (409, 422) and said in refused.text, data
        assert store.list_sessions() == []
        assert create().status_code == 303
        session, = store.list_sessions()
        on = client.post(f"/projects/P/sessions/{session.id}/edit",
                         data={"return_to": "settings", "writable_roots": "", "code_execution": "true"})
        assert "no shell" in on.text and not store.load_session(session.id).code_execution


def test_a_removed_server_leaves_its_agents_readable(tmp_path: Path, monkeypatch) -> None:
    app = make(tmp_path, monkeypatch, HOME)
    with local(app) as client:
        store, create = agents(client, tmp_path)
        create()
        session, = store.list_sessions()
        remove_server(tmp_path / "home", HOME.id)
        for page in ("/projects/P/chat", "/projects/P/settings/agents"):
            shown = client.get(page)
            assert shown.status_code == 200 and "removed server" in shown.text, page
        # The rest of the agent can still be edited.
        assert client.post(f"/projects/P/sessions/{session.id}/edit", follow_redirects=False,
                           data={"return_to": "settings", "agent": CHOICE, "effort": "high"}).status_code == 303
        assert store.load_session(session.id).effort == "high"


def test_pi_is_offered_only_where_it_can_run(tmp_path: Path, monkeypatch) -> None:
    app = make(tmp_path, monkeypatch, HOME)
    with local(app) as client:
        agents(client, tmp_path)
        monkeypatch.setattr(platform_support, "current_system", lambda: "linux")
        assert "Pi · Home" not in client.get("/projects/P/settings/agents").text


def test_agents_of_the_other_types_are_saved_as_before() -> None:
    config = SessionConfig("a" * 32, "Me", "claude", "opus", "high", "", None, "idle", "2026-12-31T00:00:00Z")
    assert "server" not in config.to_dict() and "server_url" not in config.to_dict()
    config.agent, config.server, config.server_url = "pi", HOME.id, HOME.url
    again = SessionConfig.from_dict(config.to_dict())
    assert (again.server, again.server_url) == (HOME.id, HOME.url)


def test_the_default_thinking_level_for_new_pi_agents_can_be_changed(tmp_path: Path, monkeypatch) -> None:
    app = make(tmp_path, monkeypatch, HOME)
    with local(app) as client:
        page = client.get("/settings/agents").text
        assert 'name="effort_pi"' in page and 'name="model_pi"' not in page
        sent = {"model_claude": "opus", "effort_claude": "high", "model_codex": "", "effort_codex": "high", "effort_pi": "off"}
        assert client.post("/settings/agents", data=sent, follow_redirects=False).status_code == 303
        agents(client, tmp_path)
        assert "&#34;pi&#34;: {&#34;effort&#34;: &#34;off&#34;" in client.get("/projects/P/chat").text.replace(
            "{&#34;model&#34;: &#34;&#34;, &#34;effort&#34;: &#34;off&#34;", "{&#34;effort&#34;: &#34;off&#34;")


def test_a_removed_agent_project_or_server_takes_pis_chats_with_it(tmp_path: Path, monkeypatch) -> None:
    app = make(tmp_path, monkeypatch, HOME, AWAY)
    home = tmp_path / "home"

    def chat(server: ModelServer, project: str, agent: str, session: str = "3d7bd495-e947-44ff-8c58-676b9d4b2ace") -> Path:
        file = pi_sessions.folder(home, server.id, project, agent) / f"2026_{session}.jsonl"
        file.write_text("{}")
        return file

    with local(app) as client:
        store, create = agents(client, tmp_path)
        assert create().status_code == create(name="You").status_code == create(name="They").status_code == 303
        project = store.project.id
        first, second, third = (session.id for session in store.list_sessions())
        files = [chat(HOME, project, agent) for agent in (first, second, third)]
        away = chat(AWAY, project, "f" * 32)
        assert client.post(f"/projects/P/sessions/{first}/delete", follow_redirects=False).status_code == 303
        assert [file.exists() for file in files] == [False, True, True] and away.exists()
        monkeypatch.setattr(app.state.manager, "server_in_use", lambda server: server == AWAY.id)
        assert "An agent is using this model server" in client.post(f"/settings/model-servers/{AWAY.id}/remove").text
        assert away.exists()
        assert client.post(f"/settings/model-servers/{HOME.id}/remove", follow_redirects=False).status_code == 303
        assert away.exists() and not files[1].exists()
        kept = store.load_session(second)
        kept.server, kept.cli_session_id = AWAY.id, "4d7bd495-e947-44ff-8c58-676b9d4b2ace"
        store.save_session(kept)
        old, new = chat(AWAY, project, second), chat(AWAY, project, second, kept.cli_session_id)
        unknown = chat(AWAY, "e" * 32, second)
    with local(make(tmp_path, monkeypatch)) as client:  # the next start removes what no agent goes on with
        assert [file.exists() for file in (old, new, away, unknown)] == [False, True, False, False]
        assert client.post("/projects/P/unregister", follow_redirects=False).status_code == 303
        assert not new.exists()


def test_removing_an_entry_lets_waiting_turns_go_on(tmp_path: Path, monkeypatch) -> None:
    both = replace(AWAY, url=HOME.url, parallel=2)
    app = make(tmp_path, monkeypatch, HOME, both)
    with local(app) as client:
        places, limits = app.state.manager.pi.places, []
        assert places._limit(HOME.url) == 1  # the lowest one counts
        monkeypatch.setattr(places, "recheck", lambda: limits.append(places._limit(HOME.url)))
        assert client.post(f"/settings/model-servers/{HOME.id}/remove", follow_redirects=False).status_code == 303
        assert limits == [2]


@pytest.mark.parametrize("scope", ["history", "agents", "full"])
def test_a_reset_and_a_restore_take_pis_chats_with_them(tmp_path: Path, monkeypatch, scope: str) -> None:
    app = make(tmp_path, monkeypatch, HOME)
    with local(app) as client:
        store, create = agents(client, tmp_path)
        create()
        agent, = store.list_sessions()

        def chat(project: str, copy: str = agent.id) -> Path:
            file = pi_sessions.folder(tmp_path / "home", HOME.id, project, copy) / "2026_3d7bd495-e947-44ff-8c58-676b9d4b2ace.jsonl"
            file.write_text("{}")
            return file

        files, other = [chat(store.project.id), chat(store.project.id, "c" * 32)], chat("e" * 32)  # an agent, a run's copy of one

        def reset():
            return client.post("/projects/P/reset", data={"scope": scope}, follow_redirects=False)

        with monkeypatch.context() as broken:
            def full(*_args, **_more):
                raise StorageError("the disk is full")

            broken.setattr("app.project_reset.write_archive", full)
            assert "Nothing was cleared" in reset().text
        assert all(file.exists() for file in files)  # as long as nothing was cleared, the chat goes on
        assert reset().status_code == 303
        assert not any(file.exists() for file in files) and other.exists()

        chat(store.project.id)
        archive, = (store.root / "archive").glob("*.zip")
        shown = client.get(f"/projects/P/reset/archives/{archive.name}").text
        sent = dict(re.findall(r'name="(name|level|token)" value="([^"]*)"', shown))
        done = client.post("/projects/P/reset/restore", data={**sent, "accept_unknown": "true"}, follow_redirects=False)
        assert done.status_code == 303 and "restored=" in done.headers["location"]
        assert not files[0].exists() and other.exists()
