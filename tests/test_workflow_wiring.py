"""What a workflow blocks, and what resets, restarts and grants do to it."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
import re
import time
from urllib.parse import quote
import zipfile

from fastapi.testclient import TestClient
import pytest

from app.access_requests import Classified, Item, RequestStore
from app.config import Settings
from app.main import create_app
from app.models import SessionConfig
from app.project_reset import clear_project
from app.routes.requests import continue_refusal
from app.storage import ProjectStore, RegistryStore
from app.workflow_library import WorkflowLibrary
from app.workflow_runs import WorkflowRun, WorkflowRunStore
from app.workflows import FORMAT, Workflow
from tests.test_auto import PlannedOutput, RecordingAutoFactory

LOCAL, LAN = ("127.0.0.1", 5000), ("192.168.1.20", 5000)
ANN, BOB = "1" * 32, "2" * 32
CLI = {"claude": "/missing/claude", "codex": "/missing/codex"}


def task(item_id: str, mode: str = "single", **more) -> dict:
    return {"kind": "task", "id": item_id, "name": f"Task {item_id}", "mode": mode, **more}


def definition(*tasks: dict) -> Workflow:
    return Workflow.from_dict({"format": FORMAT, "id": "mine", "name": "Mine", "roles": ["Lead", "Second"],
                               "stages": [{"id": "s", "name": "S", "items": list(tasks)}]})


class Site:
    def __init__(self, tmp_path: Path, workflow: Workflow, outputs: list[PlannedOutput], *, code: bool = False) -> None:
        settings = Settings(home=tmp_path / "home", run_timeout=20, allowed_clients=("192.168.1.0/24",))
        folder = tmp_path / "project"
        folder.mkdir(parents=True)
        self.home = settings.home
        self.store = ProjectStore(RegistryStore(settings.home).register("Flow", folder))
        for session_id, name in ((ANN, "Ann"), (BOB, "Bob")):
            self.store.create_session(SessionConfig(
                id=session_id, name=name, agent="fake", model="success", effort="low", role_instructions="",
                cli_session_id=None, status="idle", created_at="2026-12-22T00:00:00Z",
                code_execution=code and session_id == BOB))
        WorkflowLibrary(settings.home).save(workflow)
        self.factory = RecordingAutoFactory(outputs)
        self.app = create_app(settings_override=settings, adapter_factory_override=self.factory, provider_commands=CLI)
        self.url = f"/projects/{quote('Flow')}/workflows"

    def client(self, address=LOCAL) -> TestClient:
        return TestClient(self.app, base_url="http://localhost", client=address, follow_redirects=False)

    def start(self, client: TestClient) -> WorkflowRun:
        """Start the saved workflow on the app's own event loop, as the start form does."""

        manager = self.app.state.workflow_manager
        return client.portal.call(partial(
            manager.start, self.store.project.id, WorkflowLibrary(self.home).get("mine"), "T",
            {"Lead": ANN, "Second": BOB}, local=True))

    def until(self, true: Callable[[WorkflowRun], object], number: int = 1) -> WorkflowRun:
        for _ in range(800):
            run = WorkflowRunStore(ProjectStore(self.store.project)).load(number)
            if true(run) and not self.app.state.workflow_manager.busy_tasks(self.store.project.id, number):
                return run
            time.sleep(0.01)
        raise AssertionError(f"never reached: {run}")


@pytest.fixture
def approval_site(tmp_path: Path) -> Site:
    return Site(tmp_path, definition(task("a", approval=True), task("b", agents=["Second"])),
                [PlannedOutput("RESULT <b>A</b>"), PlannedOutput("RESULT B")])


def test_a_running_workflow_blocks_chat_auto_and_reset_until_it_is_paused(approval_site: Site) -> None:
    site = approval_site
    project = site.url.removesuffix("/workflows")
    with site.client() as client:
        site.start(client)
        run = site.until(lambda run: run.tasks["a"].status == "approval")
        chat = client.post(f"{project}/sessions/{ANN}/run", data={"prompt": "hi"})
        auto = client.post(f"{project}/auto-runs", data={
            "topic": "T", "participant_id": [ANN, BOB], "agreement_policy": "first_agree", "max_cycles": "1",
            "turn_timeout_seconds": "10"})
        reset = client.post(f"{project}/reset", data={"scope": "history"})
        locked = client.get(f"{project}/settings/reset").text
        assert (chat.status_code, auto.status_code, reset.status_code) == (409, 409, 409)
        assert "pause it first" in chat.json()["detail"] and "until you pause it" in locked
        copy = run.tasks["a"].sessions["Lead"]
        assert client.portal.call(
            site.app.state.workflow_manager.pause, site.store.project.id, 1).status in ("pausing", "paused")
        for _ in range(200):
            if site.store.active_workflow_run_id() is None:
                break
            time.sleep(0.01)
        confirm = client.get(f"{project}/settings/reset").text
        assert confirm.count("Paused workflow run 1 can then no longer be resumed.") == 3
        direct = client.post(f"{project}/sessions/{copy}/run", data={"prompt": "hi"})
        assert direct.status_code == 409 and "belongs to a workflow" in direct.json()["detail"]
        assert client.post(f"{project}/reset", data={"scope": "history"}).status_code == 303
    assert site.store.list_all_sessions() == site.store.list_sessions()


def test_a_reset_while_a_workflow_agent_works_says_what_to_pause(approval_site: Site) -> None:
    site = approval_site
    with site.client() as client:
        # As while one of its turns runs: the run manager is busy too.
        site.app.state.manager.has_active_project = lambda _project: True
        site.app.state.workflow_manager.has_active_project = lambda _project: True
        reset = client.post(f"{site.url.removesuffix('/workflows')}/reset", data={"scope": "history"})
    assert reset.status_code == 409 and "pause it first" in reset.text


@pytest.mark.parametrize("scope", ["history", "agents"])
def test_clearing_archives_and_removes_runs_but_not_saved_workflows(tmp_path: Path, scope: str) -> None:
    site = Site(tmp_path, definition(task("a")), [PlannedOutput("x")])
    with site.client() as client:
        site.start(client)
        run = site.until(lambda run: run.status == "done")
    archive = clear_project(ProjectStore(site.store.project), scope, view_limit=20)

    names = zipfile.ZipFile(archive).namelist()
    assert "workflow-runs/run-1/run.json" in names
    assert any(name.endswith("rounds/round-01.md") and "W1" in name for name in names), names
    fresh = ProjectStore(site.store.project)
    assert fresh.list_workflow_sessions() == [] and WorkflowRunStore(fresh).list() == ([], [])
    assert WorkflowLibrary(site.home).get("mine") == run.workflow


def test_removing_an_agents_grant_reaches_its_workflow_copies(tmp_path: Path) -> None:
    site = Site(tmp_path, definition(task("a")), [PlannedOutput("x")])
    site.store.update_session_grants(ANN, lambda config: config.code_grants.append("corpus"))
    with site.client() as client:
        site.start(client)
        run = site.until(lambda run: run.status == "done")
        copy = run.tasks["a"].sessions["Lead"]
        fresh = ProjectStore(site.store.project)
        assert fresh.load_session(copy).code_grants == ["corpus"]
        client.post(f"/projects/Flow/sessions/{ANN}/code-grants", data={"kind": "write", "value": "corpus"})
        assert fresh.load_session(copy).code_grants == []


def test_an_app_restart_pauses_the_run_and_frees_the_project(tmp_path: Path) -> None:
    site = Site(tmp_path, definition(task("a")), [PlannedOutput("x", sleep=True)])
    with site.client() as client:
        site.start(client)
        for _ in range(500):
            if site.factory.created:
                break
            time.sleep(0.01)
    with site.client():
        run = WorkflowRunStore(ProjectStore(site.store.project)).load(1)
        assert (run.status, run.tasks["a"].status) == ("paused", "paused")
        assert ProjectStore(site.store.project).active_workflow_run_id() is None
        assert site.factory.created == 1


def test_a_grant_is_removed_from_the_copies_before_the_agent(tmp_path: Path, monkeypatch) -> None:
    """Interrupted half-way, the agent still shows the grant, so the user removes it again."""

    site = Site(tmp_path, definition(task("a")), [PlannedOutput("x")])
    site.store.update_session_grants(ANN, lambda config: config.code_grants.append("corpus"))
    form = {"kind": "write", "value": "corpus"}
    update = ProjectStore.update_session_grants

    def interrupted(self, session_id: str, change):
        if session_id == ANN:
            raise OSError("the power went off")
        return update(self, session_id, change)

    with site.client() as client:
        site.start(client)
        copy = site.until(lambda run: run.status == "done").tasks["a"].sessions["Lead"]
        monkeypatch.setattr(ProjectStore, "update_session_grants", interrupted)
        with pytest.raises(OSError):
            client.post(f"/projects/Flow/sessions/{ANN}/code-grants", data=form)
        monkeypatch.undo()
        fresh = ProjectStore(site.store.project)
        assert (fresh.load_session(ANN).code_grants, fresh.load_session(copy).code_grants) == (["corpus"], [])
        assert client.post(f"/projects/Flow/sessions/{ANN}/code-grants", data=form).status_code == 200
        assert fresh.load_session(ANN).code_grants == []


def test_chat_notes_cannot_reach_a_workflow_turn(tmp_path: Path) -> None:
    """They would pass the check for all agents of the run (R7); a task has its own notes."""

    site = Site(tmp_path, definition(task("a")), [PlannedOutput("x", sleep=True)], code=True)
    network = site.client(LAN)
    with site.client() as client:
        site.start(client)
        for _ in range(500):
            run = site.app.state.workflow_manager.get(site.store.project.id, 1)
            if run.tasks["a"].active():
                break
            time.sleep(0.01)
        copy = run.tasks["a"].sessions["Lead"]
        base = f"/projects/Flow/sessions/{copy}"
        for one in (network, client):
            for path, data in ((f"{base}/chat-notes/N1/edit", {"text": "x"}), (f"{base}/chat-notes/N1/delete", {}),
                               ("/projects/Flow/auto-notes", {"text": "x", "target": "chat", "session_id": copy})):
                answer = one.post(path, data=data)
                assert answer.status_code in (403, 409), (path, answer.text)
        assert client.get(f"{base}/chat-notes").text.count("<li") == 0
        assert "workflow" in client.post(f"{base}/chat-notes/N1/delete").json()["detail"]


@pytest.mark.parametrize("kind", ["write", "host"])
def test_a_removed_grant_does_not_come_back_from_a_recovery_copy(tmp_path: Path, kind: str) -> None:
    value = {"write": "corpus", "host": "example.org"}[kind]

    def held(config: SessionConfig) -> list[str]:
        return config.code_grants if kind == "write" else config.code_hosts

    site = Site(tmp_path, definition(task("a")), [PlannedOutput("x")])
    site.store.update_session_grants(ANN, lambda config: held(config).append(value))
    with site.client() as client:
        site.start(client)
        copy = site.until(lambda run: run.status == "done").tasks["a"].sessions["Lead"]
        assert held(ProjectStore(site.store.project).load_session(copy)) == [value]
        assert client.post(f"/projects/Flow/sessions/{ANN}/code-grants",
                           data={"kind": kind, "value": value}).status_code == 200
    for session_id in (ANN, copy):
        (ProjectStore(site.store.project).session_dir(session_id) / "config.json").write_text("{", encoding="utf-8")
        assert held(ProjectStore(site.store.project).load_session(session_id)) == []


@pytest.mark.parametrize("kind, target", [("write", "corpus"), ("host", "example.org")])
def test_access_approved_during_a_workflow_is_the_agents_to_show_and_remove(
        tmp_path: Path, kind: str, target: str) -> None:
    def held(session_id: str) -> list[str]:
        config = ProjectStore(site.store.project).load_session(session_id)
        return config.code_grants if kind == "write" else config.code_hosts

    site = Site(tmp_path, definition(task("a")), [PlannedOutput("x")])
    (site.store.project_path / "corpus").mkdir()
    with site.client() as client:
        site.start(client)
        copy = site.until(lambda run: run.status == "done").tasks["a"].sessions["Lead"]
        store = ProjectStore(site.store.project)
        RequestStore(store).add(store.load_session(copy), auto_run=None, cycle=None, round_n=1, blocking=False,
                                classified=[Classified(Item(kind, target, "needed"), "pending")])
        assert client.post("/projects/Flow/requests/R1/items/1", data={"decision": "approved_agent"}).status_code == 204
        assert (held(ANN), held(copy), held(BOB)) == ([target], [target], [])
        assert client.post(f"/projects/Flow/sessions/{ANN}/code-grants",
                           data={"kind": kind, "value": target}).status_code == 200
        assert (held(ANN), held(copy)) == ([], [])


def test_a_project_with_a_running_workflow_cannot_be_unregistered(tmp_path: Path) -> None:
    site = Site(tmp_path, definition(task("a")), [PlannedOutput("x", sleep=True)])
    with site.client() as client:
        site.start(client)
        for _ in range(500):
            if site.app.state.manager.has_active_project(site.store.project.id):
                break
            time.sleep(0.01)
        refused = client.post("/projects/Flow/unregister")
        assert refused.status_code == 409 and "pause it first" in refused.text
        assert client.get(f"{site.url}/1").status_code == 200
        assert client.post(f"{site.url}/1/end").status_code < 400
        assert client.post("/projects/Flow/unregister").status_code == 303


def test_a_workflow_agents_request_does_not_offer_continue(tmp_path: Path) -> None:
    site = Site(tmp_path, definition(task("a")), [PlannedOutput("x")])
    with site.client() as client:
        site.start(client)
        copy = site.until(lambda run: run.status == "done").tasks["a"].sessions["Lead"]
        store = ProjectStore(site.store.project)
        request = RequestStore(store).add(
            store.load_session(copy), auto_run=None, cycle=None, round_n=1, blocking=True,
            classified=[Classified(Item("host", "example.org", "needed"), "denied")])
        assert "workflow" in (continue_refusal(store, request) or "")
        answer = client.post("/projects/Flow/requests/R1/continue")
        assert answer.status_code == 409 and "workflow" in answer.text


def test_a_message_without_an_answer_is_offered_again(tmp_path: Path) -> None:
    site = Site(tmp_path, definition(task("a", "chat")),
                [PlannedOutput("HELLO"), PlannedOutput("x", provider_error=True), PlannedOutput("ANSWER")])
    with site.client() as client:
        site.start(client)
        site.until(lambda run: run.tasks["a"].status == "chat")
        for text, count in (("<b>my words</b>", 2), ("again", 3)):
            assert client.post(f"{site.url}/1/tasks/a/message", data={"text": text}).status_code == 204
            site.until(lambda run: len(run.tasks["a"].turns) == count)
            offered = "&lt;b&gt;my words&lt;/b&gt;</textarea>" in client.get(f"{site.url}/1").text
            assert offered is (count == 2)


def test_a_question_without_an_answer_is_offered_to_the_same_agent(tmp_path: Path) -> None:
    site = Site(tmp_path, definition(task("a", "debate", max_cycles=1)),
                [PlannedOutput("1", "continue"), PlannedOutput("2", "continue"), PlannedOutput("x", provider_error=True)])
    with site.client() as client:
        site.start(client)
        site.until(lambda run: run.tasks["a"].status == "paused")
        assert client.post(f"{site.url}/1/tasks/a/message", data={"text": "Why?", "role": "Second"}).status_code == 204
        site.until(lambda run: len(run.tasks["a"].turns) == 3)
        page = client.get(f"{site.url}/1").text
    assert "Why?</textarea>" in page and '<option value="Second" selected>' in page
    assert '<option value="Lead">' in page


def test_the_same_question_to_another_agent_is_offered_to_that_one(tmp_path: Path) -> None:
    """The page keeps what a field it already shows holds, so each agent needs a field of its own."""

    site = Site(tmp_path, definition(task("a", "debate", max_cycles=1)),
                [PlannedOutput("1", "continue"), PlannedOutput("2", "continue"),
                 PlannedOutput("x", provider_error=True), PlannedOutput("x", provider_error=True)])
    fields = []
    with site.client() as client:
        site.start(client)
        site.until(lambda run: run.tasks["a"].status == "paused")
        for count, role in ((3, "Second"), (4, "Lead")):
            assert client.post(f"{site.url}/1/tasks/a/message", data={"text": "Why?", "role": role}).status_code == 204
            site.until(lambda run: len(run.tasks["a"].turns) == count and run.tasks["a"].message_error)
            page = client.get(f"{site.url}/1").text
            assert f'<option value="{role}" selected>' in page
            fields.append(re.search(r'<select id="(role-a[^"]*)"', page)[1])
    assert len(set(fields)) == 2


def test_removing_a_grant_reaches_a_narrower_one_of_a_copy(tmp_path: Path) -> None:
    site = Site(tmp_path, definition(task("a")), [PlannedOutput("x")])
    with site.client() as client:
        site.start(client)
        copy = site.until(lambda run: run.status == "done").tasks["a"].sessions["Lead"]
        store = ProjectStore(site.store.project)
        store.update_session_grants(ANN, lambda config: config.code_grants.append("corpus"))
        store.update_session_grants(copy, lambda config: config.code_grants.extend(["corpus/sub", "corpus2"]))
        assert client.post(f"/projects/Flow/sessions/{ANN}/code-grants",
                           data={"kind": "write", "value": "corpus"}).status_code == 200
        assert ProjectStore(site.store.project).load_session(copy).code_grants == ["corpus2"]


def test_a_workflows_copy_is_no_agent_to_edit_name_or_delete(tmp_path: Path) -> None:
    """A chat page of a copy would steer the run around the check for all its agents (R7)."""

    site = Site(tmp_path, definition(task("a", approval=True)), [PlannedOutput("x")], code=True)
    with site.client() as client:
        site.start(client)
        copy = site.until(lambda run: run.tasks["a"].status == "approval").tasks["a"].sessions["Lead"]
        client.portal.call(site.app.state.workflow_manager.pause, site.store.project.id, 1)
        site.until(lambda run: run.status == "paused")
        before = ProjectStore(site.store.project).load_session(copy).to_dict()
        for one in (site.client(LAN), client):
            for action, data in (("edit", {"model": "other", "effort": "low"}), ("permanent-name", {"name": "New"}),
                                 ("delete", {}), ("context/clear", {})):
                answer = one.post(f"/projects/Flow/sessions/{copy}/{action}", data=data)
                assert answer.status_code == 409 and "belongs to a workflow" in answer.json()["detail"], (action, answer.text)
        assert ProjectStore(site.store.project).load_session(copy).to_dict() == before
