"""The switch on an agent, and who reads web pages first."""

from __future__ import annotations

from pathlib import Path
import re

from fastapi.testclient import TestClient
import pytest

from app.config import read_web_pages_first
from tests.test_routes_pi_agents import AWAY, HOME, agents, local, make


def test_the_switch_is_saved_for_pi_only(tmp_path: Path, monkeypatch) -> None:
    app = make(tmp_path, monkeypatch, HOME, AWAY)
    with local(app) as client:
        store, create = agents(client, tmp_path)
        assert create(web_access="true").status_code == 303
        session, = store.list_sessions()
        assert session.web_access
        assert create(name="C", agent="claude", effort="high", web_access="true").status_code == 303
        claude = next(item for item in store.list_sessions() if item.name == "C")
        assert not claude.web_access and "web_access" not in claude.to_dict()

        def edit(**data: str) -> bool:
            assert client.post(f"/projects/P/sessions/{session.id}/edit", data={"return_to": "settings", **data}, follow_redirects=False).status_code == 303
            return store.load_session(session.id).web_access

        assert edit(effort="high") is True  # a form without the box changes nothing
        assert edit(web_access_shown="1") is False
        assert edit(web_access_shown="1", web_access="true") is True
        assert edit(web_access_shown="1", web_access="false") is False
        assert edit(web_access="true") is True
        for wrong in ({"web_access_shown": "1", "web_access": "perhaps"}, {"web_access": ""}):
            client.post(f"/projects/P/sessions/{session.id}/edit", data={"return_to": "settings", **wrong}, follow_redirects=False)
            assert store.load_session(session.id).web_access is ("perhaps" in wrong.values())
            edit(web_access_shown="1", web_access="true")
        for page, said in (("chat", "high · web access"), ("settings/agents", 'name="web_access" value="true" checked'),
                           ("auto/setup", '<span class="hint">web access</span>')):
            assert said in client.get(f"/projects/P/{page}").text, page
        assert edit(agent="claude", model="opus", effort="max", web_access_shown="1", web_access="true") is False


def test_the_box_is_hidden_by_the_server_for_other_types(tmp_path: Path, monkeypatch) -> None:
    """Chat puts a new sidebar in place after every choice of an agent, and no script runs over its forms then."""

    app = make(tmp_path, monkeypatch, HOME)
    with local(app) as client:
        _, create = agents(client, tmp_path)
        create()
        answer = client.post("/projects/P/sessions", headers={"HX-Request": "true"}, data={
            "name": "C", "agent": "claude", "model": "", "effort": "high"}).text
        # A new agent is Claude at first, then the cards of C and of the Pi agent.
        assert sorted(re.findall(r"<div data-pi-only[^>]*>", answer)) == ["<div data-pi-only hidden>"] * 2 + ["<div data-pi-only>"]
        page = client.get("/projects/P/settings/agents").text
        assert sorted(re.findall(r"<div data-pi-only[^>]*>", page)) == ["<div data-pi-only hidden>"] * 2 + ["<div data-pi-only>"]


@pytest.mark.parametrize("off", [{"web_access_shown": "1"}, {"web_access_shown": "1", "web_access": "false"},
                                 {"agent": "claude", "model": "opus", "effort": "max"}])
def test_web_access_switched_off_stays_off_when_the_file_is_damaged(tmp_path: Path, monkeypatch, off: dict[str, str]) -> None:
    app = make(tmp_path, monkeypatch, HOME)
    with local(app) as client:
        store, create = agents(client, tmp_path)
        create(web_access="true")
        session, = store.list_sessions()
        assert client.post(f"/projects/P/sessions/{session.id}/edit", data={"return_to": "settings", **off}, follow_redirects=False).status_code == 303
        file = store.rounds_dir(session.id).parent / "config.json"
        for damaged in (False, True):
            if damaged:
                file.write_text("{")
            assert store.load_session(session.id).web_access is False


def test_the_order_of_readers_is_set_on_this_machine_only(tmp_path: Path, monkeypatch) -> None:
    app = make(tmp_path, monkeypatch, HOME)
    with local(app) as client:
        page = client.get("/settings/agents").text
        assert '<option value="direct" selected>This Mac first, then Exa</option>' in page
        assert client.post("/settings/web-pages", data={"first": "exa"}, follow_redirects=False).status_code == 303
        assert read_web_pages_first(tmp_path / "home") == "exa"
        assert '<option value="exa" selected>Exa first, then this Mac</option>' in client.get("/settings/agents").text
        refused = client.post("/settings/web-pages", data={"first": "both"})
        assert refused.status_code == 422 and "Nothing was saved" in refused.text
        other = TestClient(app, client=("192.168.1.50", 50_000), base_url="http://127.0.0.1")
        assert other.post("/settings/web-pages", data={"first": "direct"}).status_code in (403, 404)
        assert read_web_pages_first(tmp_path / "home") == "exa"
