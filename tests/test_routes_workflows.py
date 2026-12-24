"""A project's workflow pages and actions over HTTP."""

from __future__ import annotations

from html.parser import HTMLParser
import json
import re
from pathlib import Path

from fastapi.testclient import TestClient
import pytest
from starlette.requests import Request

from app.code_execution import set_lan_code_execution
from app.security import CODE_EXECUTION_HERE
from app.workflow_runs import WorkflowRunStore, paused_runs
from tests.test_auto import PlannedOutput
from tests.test_workflow_requests import files
from tests.test_workflow_wiring import (  # noqa: F401  (approval_site is a fixture)
    ANN, BOB, LAN, Site, approval_site, definition, task,
)

STEERING = [
    ("resume", {}), ("approve/s", {}), ("tasks/a/retry", {}), ("tasks/a/cycles", {"cycles": "1"}),
    ("tasks/a/message", {"text": "hi", "role": "Lead"}), ("tasks/a/note", {"text": "hi"}),
    ("questions/Q1", {"answer": "x"}), ("lists/b", {}), ("lists/b/extra", {"shown": "1"}), ("changes/1", {}),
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


FORM = {"question": "Q", "options": [{"name": "Buy", "sources": ["https://example.org"]}], "recommendation": "BUY <b>IT</b>"}


def test_the_user_edits_the_agents_record_and_sets_the_number_of_runs(tmp_path: Path) -> None:
    repeat = {"grouping": "adaptive", "limit": None, "source": "b"}
    site = Site(tmp_path, definition(task("a", decision=True), task("b"), task("c", repeat=repeat)), [
        files("OPTIONS", decision=FORM), files("PLAN", items={"items": [
            {"title": "Money", "aspects": ["debt", "cash"]}, {"title": "People"}]}), PlannedOutput("R1")])
    with site.client() as client:
        assert "runs once per group of items" in client.get(site.url, params={"workflow": "mine"}).text
        started = client.post(site.url, data={"workflow": "mine", "topic": "T", "agent_0": ANN})
        assert started.status_code == 303, started.text[-500:]
        site.until(lambda run: run.tasks["a"].status == "approval")
        page = client.get(f"{site.url}/1").text
        assert _Fields(client.get(f"{site.url}/1/status").text).lost == []
        assert "BUY &lt;b&gt;IT&lt;/b&gt;" in page and 'name="limit.c"' in page
        assert "The agents recommend: BUY &lt;b&gt;IT" in page  # in full, whatever fits in the field
        texts = {f"record_{key}": "" for key in ("constraints", "objection", "uncertainty", "would_change")}
        cells = {f"option_{key}": ["", ""] for key in ("solves", "shortfalls", "costs", "risks")}
        typed = {"shown": "1", "next_step": "approve", "record_question": "Q", "record_recommendation": "MY TEXT", **texts,
                 "option_name": ["Buy", ""], **cells, "option_sources": ["one\ntwo", ""], "limit.c": "1"}
        refused = client.post(f"{site.url}/1/tasks/a/approve", data={**typed, "limit.c": "many"})
        assert refused.status_code in (400, 422) and "whole number" in refused.text
        assert client.post(f"{site.url}/1/tasks/a/approve", data=typed).status_code == 204
        run = site.until(lambda run: "c_1" in run.tasks and run.tasks["c_1"].status == "done")
        decision = run.tasks["a"].decisions[0]
        assert (decision.choice, decision.record["options"][0]["sources"]) == ("MY TEXT", ["one", "two"])
        page = client.get(f"{site.url}/1/status").text
        assert "tasks done; more follow from a list" in page
        assert "1 of 2 may run" in page and "you changed the agents' version" in page and "Task c: Money" in page
        assert client.post(f"{site.url}/1/lists/c/extra", data={"shown": "2"}).status_code == 204
        site.until(lambda run: run.status == "done")


def test_an_early_review_shows_what_an_empty_choice_accepts(tmp_path: Path) -> None:
    asking = PlannedOutput("x", outbox=json.dumps({"questions": [
        {"question": "Year?", "assumption": "", "blocking": True}]}), shell=files("", decision=FORM).shell)
    site = Site(tmp_path, definition(task("a", decision=True)), [asking])
    with site.client() as client:
        assert client.post(site.url, data={"workflow": "mine", "topic": "T", "agent_0": ANN}).status_code == 303
        site.until(lambda run: run.tasks["a"].status == "paused")
        assert "The agents recommend: BUY &lt;b&gt;IT&lt;/b&gt;" in client.get(f"{site.url}/1/status").text


def test_questions_lists_and_changes_are_handled_on_the_page(tmp_path: Path) -> None:
    change = {"revision": 1, "reason": "A GAP", "changes": [
        {"action": "add", "after": "a", "name": "Extra", "mode": "single", "instructions": "LOOK"},
        {"action": "change", "task": "b", "name": "Renamed", "instructions": "NEW WORDS"}]}
    asking = PlannedOutput("x", outbox=json.dumps({"questions": [
        {"question": "WHICH <i>YEAR</i>?", "assumption": "", "blocking": True}]}), shell=files("", change=change).shell)
    site = Site(tmp_path, definition(task("a"), task("b", repeat={"grouping": "adaptive", "limit": 2, "source": ""})),
                [asking, *[PlannedOutput("y")] * 3])
    with site.client() as client:
        assert client.post(site.url, data={"workflow": "mine", "topic": "T", "agent_0": ANN}).status_code == 303
        site.until(lambda run: run.tasks["a"].status == "paused")
        page = client.get(f"{site.url}/1").text
        assert _Fields(client.get(f"{site.url}/1/status").text).lost == []
        assert "WHICH &lt;i&gt;YEAR&lt;/i&gt;?" in page and "Needs its list" in page
        assert "Add “Extra” (Single agent) after “Task a”" in page and "rename it to “Renamed”" in page
        assert re.search(r'<details id="change-1-2"[^>]* open>', page)  # what is approved is in sight
        assert 'id="about-a-1"' in page
        for path, data in (("questions/Q1", {"answer": "2025"}), ("changes/1", {"approve": "true"}),
                           ("lists/b", {"item_title": ["Money", ""], "item_aspects": ["debt\ncash", ""],
                                         "item_sources": ["Task a\nhttps://example.org", ""]})):
            assert client.post(f"{site.url}/1/{path}", data=data).status_code == 204, path
        run = site.until(lambda run: run.status == "done")
        assert [(item.title, item.aspects) for item in run.lists["b"].items] == [("Money", ("debt", "cash"))]
        page = client.get(f"{site.url}/1").text
        assert 'id="about-a-2"' in page  # a page already open gets the new instructions
        assert "Your answer: 2025" in page and "Renamed" in page and "Save answer" not in page
        assert client.post(f"{site.url}/1/questions/Q1", data={"answer": "2026"}).status_code == 409


@pytest.mark.parametrize("action, data", [
    ("tasks/a/approve", {"shown": "1"}), ("lists/c", {"item_title": "X", "item_aspects": "", "item_sources": ""})])
def test_access_is_checked_after_the_form_has_arrived(tmp_path: Path, monkeypatch, action: str, data: dict) -> None:
    """A slow sender: the opt-in was on when the request began, and off when its form was complete."""

    each = {"grouping": "separate", "limit": 1, "source": ""}
    site = Site(tmp_path, definition(task("a", approval=True), task("c", repeat=each), task("b", agents=["Second"])),
                [PlannedOutput("x")] * 3, code=True)
    with site.client() as client:
        start(client, site)
        site.until(lambda run: run.tasks["a"].status == "approval")
        before = client.get(f"{site.url}/1/status").text
        set_lan_code_execution(site.home, True)
        read = Request._get_form

        async def slow(self, *args, **more):
            set_lan_code_execution(site.home, False)
            return await read(self, *args, **more)

        monkeypatch.setattr(Request, "_get_form", slow)
        answer = site.client(LAN).post(f"{site.url}/1/{action}", data=data)
        assert (answer.status_code, answer.json()["detail"]) == (403, CODE_EXECUTION_HERE)
        assert client.get(f"{site.url}/1/status").text == before


def test_an_edited_item_is_what_runs(tmp_path: Path) -> None:
    """One run per aspect: the title is the aspect, unless the agents named another one."""

    agents = [{"title": "Cost"}, {"title": "Risk", "aspects": ["legal risk"]}]
    site = Site(tmp_path, definition(task("a", approval=True), task("b", repeat={"grouping": "separate", "limit": 5, "source": "a"})),
                [files("list", items={"items": agents}), *[PlannedOutput("y")] * 2])
    with site.client() as client:
        start(client, site)
        site.until(lambda run: run.tasks["a"].status == "approval")
        form = _Typed(client.get(f"{site.url}/1").text).fields
        assert form["item_title"][:2] == ["Cost", "Risk"] and form["item_aspects"][:3] == ["", "legal risk", ""]
        form["item_title"][0], form["item_aspects"][1] = "Time", "health risk"
        assert client.post(f"{site.url}/1/tasks/a/approve", data=form).status_code == 204
        run = site.until(lambda run: run.status == "done")
    assert [(item.title, item.aspects) for item in run.lists["b"].items] == [("Time", ("Time",)), ("Risk", ("health risk",))]


class _Typed(HTMLParser):
    """What a page's list form would send."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.fields: dict[str, list[str]] = {"shown": ["1"], "attempt": ["1"]}
        self.area = ""
        self.feed(html)

    def handle_starttag(self, tag, attrs) -> None:
        data = dict(attrs)
        name = data.get("name") or ""
        if name.startswith("item_"):
            self.fields.setdefault(name, []).append(data.get("value") or "")
            self.area = name if tag == "textarea" else ""

    def handle_data(self, data) -> None:
        if self.area:
            self.fields[self.area][-1] += data

    def handle_endtag(self, tag) -> None:
        self.area = ""


def test_a_number_set_in_one_decision_is_not_undone_by_another(tmp_path: Path) -> None:
    """Two decisions are open. The second page may still hold the number from before the first one."""

    repeat = {"grouping": "adaptive", "limit": None, "source": "a"}
    items = {"items": [{"title": "A"}, {"title": "B"}, {"title": "C"}]}
    site = Site(tmp_path, definition(task("a"), task("d", decision=True), task("e", decision=True, with_previous=True),
                                     task("c", repeat=repeat)),
                [files("LIST", items=items), files("D", decision=FORM), files("E", decision=FORM), PlannedOutput("R")])
    with site.client() as client:
        assert client.post(site.url, data={"workflow": "mine", "topic": "T", "agent_0": ANN}).status_code == 303
        site.until(lambda run: run.tasks["d"].status == run.tasks["e"].status == "approval")
        page = client.get(f"{site.url}/1/status").text
        assert 'id="limit-e-c-0"' in page and '<input type="hidden" name="limit_was.c" value="">' in page
        typed = {"shown": "1", "next_step": "other", "choice": "Yes", "record_question": "Q", "record_recommendation": "R",
                 **{f"record_{key}": "" for key in ("constraints", "objection", "uncertainty", "would_change")},
                 "option_name": "Buy", "option_sources": "",
                 **{f"option_{key}": "" for key in ("solves", "shortfalls", "costs", "risks")}, "limit_was.c": ""}
        assert client.post(f"{site.url}/1/tasks/d/approve", data={**typed, "limit.c": "1"}).status_code == 204
        assert 'id="limit-e-c-1"' in client.get(f"{site.url}/1/status").text  # another field: the new number shows
        assert client.post(f"{site.url}/1/tasks/e/approve", data={**typed, "limit.c": ""}).status_code == 204
        run = site.until(lambda run: "c_1" in run.tasks and run.tasks["c_1"].status == "done")
        assert (run.limits, run.lists["c"].allowed) == ({"c": 1}, 1)


def test_a_long_title_is_shown_in_full_beside_its_field(tmp_path: Path) -> None:
    title = "A very long title " * 8 + "with its end"
    site = Site(tmp_path, definition(task("a", approval=True), task("c", repeat={
        "grouping": "adaptive", "limit": None, "source": "a"})), [files("LIST", items={"items": [{"title": title}]})])
    with site.client() as client:
        assert client.post(site.url, data={"workflow": "mine", "topic": "T", "agent_0": ANN}).status_code == 303
        site.until(lambda run: run.tasks["a"].status == "approval")
        assert f"In full: {title}" in client.get(f"{site.url}/1/status").text
