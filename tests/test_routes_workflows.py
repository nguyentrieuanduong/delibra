"""A project's workflow pages and actions over HTTP."""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.security import CODE_EXECUTION_HERE
from app.workflow_runs import WorkflowRunStore, paused_runs
from tests.test_auto import PlannedOutput
from tests.test_workflow_wiring import (  # noqa: F401  (approval_site is a fixture)
    ANN, BOB, LAN, Site, approval_site, definition, task,
)

STEERING = [
    ("resume", {}), ("approve/s", {}), ("tasks/a/retry", {}), ("tasks/a/cycles", {"cycles": "1"}),
    ("tasks/a/message", {"text": "hi", "role": "Lead"}), ("tasks/a/note", {"text": "hi"}),
    ("tasks/a/approve", {"shown": "1"}),
]


def start(client: TestClient, site: Site, **more: str):
    return client.post(site.url, data={"workflow": "mine", "topic": "T", "agent_0": ANN, "agent_1": BOB, **more})


def test_a_run_from_the_start_form_to_the_end(approval_site: Site) -> None:
    site = approval_site
    with site.client() as client:
        assert "Task a" in client.get(site.url, params={"workflow": "mine"}).text
        started = start(client, site)
        assert (started.status_code, started.headers["location"]) == (303, f"{site.url}/1")
        run = site.until(lambda run: run.tasks["a"].status == "approval")
        page = client.get(f"{site.url}/1").text
        assert "Waiting for your approval" in page and "Approve and continue" in page
        turn = run.tasks["a"].turns[0]
        reply = client.get(f"{site.url}/1/turns/{turn.session_id}/{turn.round_n}").text
        assert "RESULT" in reply and "Pass to" not in reply
        assert client.post(f"{site.url}/1/tasks/a/approve", data={"shown": "1"}).status_code == 204
        site.until(lambda run: run.status == "done")
        assert "Finished" in client.get(f"{site.url}/1/status").text


def test_a_refused_start_keeps_what_was_typed(approval_site: Site) -> None:
    with approval_site.client() as client:
        refused = start(client, approval_site, topic="MY LONG TOPIC", agent_1=ANN)
    assert refused.status_code == 422
    assert "MY LONG TOPIC" in refused.text and "Choose a different agent for each role" in refused.text


@pytest.mark.parametrize("code", [True, False])
def test_every_steering_action_counts_all_agents_of_the_run(tmp_path: Path, code: bool) -> None:
    """Task a uses only Ann, but Bob, bound to a later task, may run code (R7)."""

    site = Site(tmp_path, definition(task("a", approval=True), task("b", agents=["Second"])),
                [PlannedOutput("x")] * 3, code=code)
    with site.client() as client:
        start(client, site)
        run = site.until(lambda run: run.tasks["a"].status == "approval")
        turn = run.tasks["a"].turns[0]
        lan = TestClient(site.app, base_url="http://localhost", client=LAN, follow_redirects=False)
        started = start(lan, site)
        answers = {action: lan.post(f"{site.url}/1/{action}", data=data) for action, data in STEERING}
        extend = lan.post(f"/projects/{site.store.project.id}/sessions/{turn.session_id}/rounds/1/timeout/extend",
                          data={"minutes": "5", "scope": "turn", "expected_timeout_version": "0"})
    for action, answer in {**answers, "start": started, "extend": extend}.items():
        refused = answer.status_code == 403 and answer.json()["detail"] == CODE_EXECUTION_HERE
        assert refused is code, (action, answer.status_code, answer.text[:200])


class _Fields(HTMLParser):
    """The fields a user fills in that an update of the page would set back."""

    EMPTY = {"input", "br", "hr", "img", "link", "meta", "source", "wbr"}

    def __init__(self, html: str) -> None:
        super().__init__()
        self.kept, self.lost, self.open = 0, [], []
        self.feed(html)

    def handle_starttag(self, tag, attrs) -> None:
        data = dict(attrs)
        kept = any(self.open) or (data.get("hx-preserve") == "true" and bool(data.get("id")))
        if tag in ("input", "select", "textarea") and data.get("type") != "hidden":
            self.kept += kept
            if not kept:
                self.lost.append(data.get("name"))
        if tag not in self.EMPTY:
            self.open.append(kept)

    def handle_endtag(self, tag) -> None:
        if tag not in self.EMPTY:
            self.open.pop()


def test_an_update_keeps_every_field_the_user_filled_in(tmp_path: Path) -> None:
    site = Site(tmp_path, definition(task("a", "debate", max_cycles=1), task("b", "chat", decision=True, with_previous=True, agents=["Second"])),
                [PlannedOutput("x", "continue")] * 3)
    with site.client() as client:
        start(client, site)
        site.until(lambda run: (run.tasks["a"].status, run.tasks["b"].status) == ("paused", "chat"))
        fields = _Fields(client.get(f"{site.url}/1/status").text)
    assert (fields.lost, fields.open, fields.kept >= 9) == ([], [], True)


def test_a_run_that_could_not_save_its_end_can_be_resumed(approval_site: Site) -> None:
    site = approval_site
    with site.client() as client:
        start(client, site)
        site.until(lambda run: run.tasks["a"].status == "approval")
        client.post(f"{site.url}/1/pause")
        site.until(lambda run: run.status == "paused")
        files = WorkflowRunStore(site.store)
        run = files.load(1)
        run.status = "running"
        files.save(run)
        assert paused_runs(site.store) == [1]  # Clear and reset asks before it removes the run
        assert "Running" not in client.get(site.url).text
        page = client.get(f"{site.url}/1").text
        assert "could not save how far this run got" in page and f"{site.url}/1/resume" in page
