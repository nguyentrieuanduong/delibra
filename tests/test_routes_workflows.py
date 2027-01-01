"""A project's workflow pages and actions over HTTP."""

from __future__ import annotations

from dataclasses import replace
from html.parser import HTMLParser
import json
from pathlib import Path
import re

from fastapi.testclient import TestClient
import pytest
from starlette.requests import Request

from app.code_execution import set_lan_code_execution
from app.security import CODE_EXECUTION_HERE
from app.workflow_runs import WorkflowRunStore, list_state, paused_runs
from tests.test_auto import PlannedOutput
from tests.test_workflow_branching import back, new, review
from tests.test_workflow_manager import say
from tests.test_workflow_requests import files
from tests.test_workflow_runs import definition as stages
from tests.test_workflow_wiring import (  # noqa: F401  (approval_site is a fixture)
    ANN, BOB, LAN, Site, approval_site, definition, task,
)

STEERING = [
    ("resume", {}), ("approve/s", {"shown": "x"}), ("tasks/a/retry", {}), ("tasks/a/cycles", {"cycles": "1"}),
    ("tasks/a/message", {"text": "hi", "role": "Lead"}), ("tasks/a/note", {"text": "hi"}),
    ("questions/Q1", {"answer": "x"}), ("lists/b", {}), ("lists/b/extra", {"shown": "x"}), ("changes/1", {}),
    ("return", {"task": "a", "question": "x"}), ("branch", {"task": "a", "name": "N", "question": "x"}),
    ("paths/1/close", {}), ("tasks/a/follow", {"shown": "1", "attempt": "1"}),
    ("tasks/a/approve", {"shown": "1", "attempt": "1"}), ("continue-here", {"role": "Lead", "address": "x"}),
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
        assert client.post(f"{site.url}/1/tasks/a/approve", data={"shown": "1", "attempt": "1"}).status_code == 204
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
        typed = {"shown": "1", "attempt": "1", "next_step": "approve", "record_question": "Q", "record_recommendation": "MY TEXT", **texts,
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
        shown = list_state(run, "c")
        assert f'name="shown" value="{shown}"' in page
        assert client.post(f"{site.url}/1/lists/c/extra", data={"shown": shown}).status_code == 204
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
        assert 'id="limit-e-1-c-0"' in page and '<input type="hidden" name="limit_was.c" value="">' in page
        typed = {"shown": "1", "attempt": "1", "next_step": "other", "choice": "Yes", "record_question": "Q", "record_recommendation": "R",
                 **{f"record_{key}": "" for key in ("constraints", "objection", "uncertainty", "would_change")},
                 "option_name": "Buy", "option_sources": "",
                 **{f"option_{key}": "" for key in ("solves", "shortfalls", "costs", "risks")}, "limit_was.c": ""}
        assert client.post(f"{site.url}/1/tasks/d/approve", data={**typed, "limit.c": "1"}).status_code == 204
        assert 'id="limit-e-1-c-1"' in client.get(f"{site.url}/1/status").text  # another field: the new number shows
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


def box(client: TestClient, site: Site, task_id: str) -> str:
    """The value of a task's box on the page to go back or branch."""

    path = task_id.partition("__")[0] if "__" in task_id else "1"
    return re.search(rf'value="({task_id}:[^"]+)"', client.get(f"{site.url}/1/paths/{path}").text)[1]


def test_paths_are_made_shown_and_compared_on_the_pages(tmp_path: Path) -> None:
    outputs = [PlannedOutput("RESULT ONE"), files("x", review=back("a")), PlannedOutput("RESULT AGAIN"),
               files("y", review=new("a", name="<b>Other</b>"))]
    site = Site(tmp_path, definition(task("a"), task("e", compare=True, approval=True), task("d")), outputs)
    with site.client() as client:
        assert "without asking me" in client.get(site.url, params={"workflow": "mine"}).text
        typed = {"workflow": "mine", "topic": "T", "agent_0": ANN, "branches": "true"}
        refused = client.post(site.url, data={**typed, "auto_branches": "many"})
        assert refused.status_code == 422 and "whole number" in refused.text and 'value="many"' in refused.text
        assert client.post(site.url, data={**typed, "auto_branches": "2"}).status_code == 303
        site.until(lambda run: run.tasks["e"].status == "approval")
        page = client.get(f"{site.url}/1").text
        assert "Go back as proposed" in page and "RECHECK THIS" in page and "Path 2" not in page
        assert client.post(f"{site.url}/1/tasks/e/follow", data={"shown": "1"}).status_code == 422
        assert client.post(f"{site.url}/1/tasks/e/follow", data={"shown": "1", "attempt": "1"}).status_code == 204
        run = site.until(lambda run: run.tasks["e"].status == "approval" and run.tasks["e"].attempt == 2)
        assert run.auto_branches == 2
        page = client.get(f"{site.url}/1").text
        assert "version 1 · Done again with a new question" in page and "Create this branch" in page
        old = run.history[0].turns[0]
        assert "RESULT ONE" in client.get(f"{site.url}/1/turns/{old.session_id}/{old.round_n}").text

        site.factory.outputs += [PlannedOutput("RESULT TWO"), files("z", review=review("proceed", 1, 2)), PlannedOutput("D1"),
                                 PlannedOutput("D2")]
        choices = client.get(f"{site.url}/1/paths/1").text
        assert 'name="returns" value="1"' in choices and "the comparison and any report work stop" in choices
        made = client.post(f"{site.url}/1/branch", data={"task": box(client, site, "a"), "name": "<b>Mine</b>", "question": "WHAT IF?"})
        assert (made.status_code, made.headers["hx-redirect"]) == (204, f"{site.url}/1")
        site.until(lambda run: len(run.paths) == 2 and run.tasks["e"].status == "approval")
        page = client.get(f"{site.url}/1").text
        assert _Fields(client.get(f"{site.url}/1/status").text).lost == []
        assert "Path 2: &lt;b&gt;Mine&lt;/b&gt;" in page and "from path 1, created by you" in page
        assert "Compares 2 paths" in page and 'id="path-2"' in page
        accepted = {"shown": "1", "attempt": "3", "accept": ["1", "2"], "report": "separate"}
        assert client.post(f"{site.url}/1/tasks/e/approve", data=accepted).status_code == 204
        site.until(lambda run: run.status == "done")
        page = client.get(f"{site.url}/1").text
        assert "You accepted paths 1, 2" in page and "Report on path 2" in page and "Go back or branch" not in page
        assert client.get(f"{site.url}/1/paths/1").status_code == 303


def test_a_page_approves_only_what_it_showed(tmp_path: Path) -> None:
    """A tab left open while the work was done again."""

    each = {"grouping": "separate", "limit": 5, "source": "a"}
    first, second = ({"items": [{"title": title} for title in titles]} for titles in (("Acme", "Bolt"), ("New", "Acme")))
    site = Site(tmp_path, replace(stages(
        {"id": "s1", "name": "S1", "approval": True, "items": [task("a"), task("b", repeat=each)]},
        {"id": "s2", "name": "S2", "items": [task("c", "chat", decision=True)]}), id="mine"), [
        files("x", items=first), *say("ON ACME", "ON BOLT"), *say("OPTIONS"), files("x", items=second),
        *say("ON NEW", "ACME AGAIN")])

    def shown(page: str) -> str:
        return page.split("/1/approve/s1", 1)[1].split('name="shown" value="', 1)[1].split('"', 1)[0]

    with site.client() as client:
        site.start(client)
        site.until(lambda run: "b_2" in run.tasks and run.tasks["b_2"].status == "done")
        old = shown(client.get(f"{site.url}/1").text)
        assert client.post(f"{site.url}/1/approve/s1", data={"shown": old}).status_code == 204
        site.until(lambda run: run.tasks["c"].status == "chat")
        assert "Stop the workflow here" in client.get(f"{site.url}/1").text
        assert client.post(f"{site.url}/1/return", data={"task": box(client, site, "a"), "question": "x", "returns": "0"}).status_code == 204
        run = site.until(lambda run: "b_2" in run.tasks and run.tasks["b_2"].status == "done")
        refused = client.post(f"{site.url}/1/approve/s1", data={"shown": old})
        assert refused.status_code == 409 and "has changed since" in refused.text
        page = client.get(f"{site.url}/1").text
        earlier = page.split("You approved an earlier version on", 1)[1][:200]
        assert "data-local-time" in earlier and shown(page) != old  # in the reader's own time zone
        new, acme = (page.split(f'id="task-{name}"', 1)[1].split("</article>", 1)[0] for name in ("b_1", "b_2"))
        assert "workflow-earlier" not in new and "workflow-earlier" in acme  # its result came from position 1
        assert 'id="earlier-b_2-v1"' in page.split("Replaced work", 1)[1]  # Bolt is in no list any more
        site.factory.outputs += say("OPTIONS", "OTHER OPTIONS")
        assert client.post(f"{site.url}/1/approve/s1", data={"shown": shown(page)}).status_code == 204
        site.until(lambda run: run.tasks["c"].status == "chat")
        assert client.post(f"{site.url}/1/branch", data={"task": box(client, site, "c"), "name": "N", "question": "x"}).status_code == 204
        site.until(lambda run: "2__c" in run.tasks and run.tasks["2__c"].status == "chat")
        assert client.get(f"{site.url}/1").text.count("Stop this path here") == 2


def test_a_copied_result_links_to_the_version_it_was_copied_from(tmp_path: Path) -> None:
    site = Site(tmp_path, definition(task("a"), task("b", approval=True)), say("OLD", "b", "child b", "NEW", "b again", "child again"))
    with site.client() as client:
        site.start(client)
        site.until(lambda run: run.tasks["b"].status == "approval")
        old = box(client, site, "a")
        # Nothing is compared yet; it may be by the time this page is used.
        assert "the comparison and any report work stop" in client.get(f"{site.url}/1/paths/1").text
        assert client.post(f"{site.url}/1/branch", data={"task": box(client, site, "b"), "name": "N", "question": "x"}).status_code == 204
        site.until(lambda run: run.tasks["2__b"].status == "approval")
        assert "see the result there" in (page := client.get(f"{site.url}/1").text) and 'href="#task-a"' in page
        assert client.post(f"{site.url}/1/return", data={"task": old, "question": "x", "returns": "0"}).status_code == 204
        site.until(lambda run: run.tasks["a"].attempt == 2 and run.tasks["b"].status == "approval")
        page = client.get(f"{site.url}/1").text
        assert 'href="#earlier-a-v1"' in page and 'id="earlier-a-v1"' in page and 'href="#task-a"' not in page
        stale = client.post(f"{site.url}/1/return", data={"task": old, "question": "x", "returns": "1"})
        assert stale.status_code == 409 and "has changed since" in stale.text
        # Done again on the branch too: its archived copy still names the same version.
        assert client.post(f"{site.url}/1/return", data={
            "task": box(client, site, "2__a"), "question": "x", "returns": "0"}).status_code == 204
        site.until(lambda run: run.tasks["2__a"].attempt == 2 and run.tasks["2__a"].status == "done")
        page = client.get(f"{site.url}/1").text
        assert page.count('href="#earlier-a-v1"') == 1 and 'id="earlier-2__a-v1"' in page


def test_the_same_aspect_of_two_companies_can_be_told_apart(tmp_path: Path) -> None:
    companies = {"items": [{"title": "Acme"}, {"title": "Bolt"}]}
    aspect = {"items": [{"title": "Debt"}]}
    part = {"kind": "substage", "id": "p", "name": "P", "repeat": {"grouping": "separate", "limit": 2, "source": "a"},
            "tasks": [task("m"), task("n", repeat={"grouping": "separate", "limit": 2, "source": "m"})]}
    site = Site(tmp_path, definition(task("a"), part, task("z", "chat")), [
        files("x", items=companies), *(files("m or n", items=aspect) for _ in range(4)), *say("z")])
    with site.client() as client:
        site.start(client)
        site.until(lambda run: run.tasks.get("z") and run.tasks["z"].status == "chat")
        page = client.get(f"{site.url}/1/paths/1").text
        assert "Task n: Acme: Debt" in page and "Task n: Bolt: Debt" in page


def test_a_doubtful_review_says_so_beside_the_button_that_follows_it(tmp_path: Path) -> None:
    site = Site(tmp_path, definition(task("a"), task("e", compare=True, approval=True)),
                [PlannedOutput("ONE"), files("x", review=back("a"))])
    with site.client() as client:
        site.start(client)
        run = site.until(lambda run: run.tasks["e"].status == "approval")
        client.app.state.workflow_manager.get(run.project_id, 1).tasks["e"].forms[-1].confirmed = False
        page = client.get(f"{site.url}/1/status").text
        warning = page.index("could not match this review")
        assert page.count("could not match") == 1 and warning < page.index("Go back as proposed")


def test_a_list_saved_by_wf2_goes_on_from_the_page(tmp_path: Path) -> None:
    site = Site(tmp_path, definition(task("a"), task("b", repeat={"grouping": "separate", "limit": 1, "source": "a"})), [
        files("x", items={"items": [{"title": "X"}, {"title": "Y"}]}), *say("ON X", "ON Y")])
    with site.client() as client:
        site.start(client)
        site.until(lambda run: "b_1" in run.tasks and run.tasks["b_1"].status == "done")
        assert client.post(f"{site.url}/1/pause").status_code == 204
        site.until(lambda run: run.status == "paused")
        path = WorkflowRunStore(site.store).root / "run-1/run.json"
        site.until(lambda _run: not site.app.state.workflow_manager.has_active_project(site.store.project.id))
        data = json.loads(path.read_text(encoding="utf-8"))
        del data["lists"]["b"]["made"]
        path.write_text(json.dumps(data), encoding="utf-8")
        shown = client.get(f"{site.url}/1").text.split("/1/lists/b/extra", 1)[1].split('name="shown" value="', 1)[1].split('"', 1)[0]
        assert client.post(f"{site.url}/1/lists/b/extra", data={"shown": shown, "allow": "true"}).status_code == 204
        assert client.post(f"{site.url}/1/resume").status_code == 204
        site.until(lambda run: run.status == "done")


def test_a_question_of_replaced_work_can_still_be_answered_on_the_page(tmp_path: Path) -> None:
    def asking(question: str, **forms: dict) -> PlannedOutput:
        return PlannedOutput("x", outbox=json.dumps({"questions": [
            {"question": question, "assumption": "yes", "blocking": False}]}), shell=files("", **forms).shell if forms else None)

    lists = [{"items": [{"title": title}]} for title in ("Old", "New")]
    site = Site(tmp_path, definition(
        task("a"), task("b", repeat={"grouping": "separate", "limit": 5, "source": "a"}), task("c", approval=True)), [
        asking("ASKED BY A", items=lists[0]), asking("ASKED ON OLD"), *say("C"), files("x", items=lists[1]), *say("ON NEW", "C2")])
    with site.client() as client:
        site.start(client)
        site.until(lambda run: run.tasks["c"].status == "approval")
        assert client.post(f"{site.url}/1/return", data={"task": box(client, site, "a"), "question": "x", "returns": "0"}).status_code == 204
        site.until(lambda run: run.tasks["c"].status == "approval" and run.tasks["c"].attempt == 2)
        page = client.get(f"{site.url}/1").text
        article, replaced = page.split('id="task-a"', 1)[1].split("</article>", 1)[0], page.split("Replaced work", 1)[1]
        assert "ASKED BY A" in article and "/questions/Q1" in article
        assert "ASKED ON OLD" in replaced and "/questions/Q2" in replaced
        assert page.count('id="question-Q1"') == page.count('id="question-Q2"') == 1
        for name in ("Q1", "Q2"):
            assert client.post(f"{site.url}/1/questions/{name}", data={"answer": f"ANSWER {name}"}).status_code == 204
        page = client.get(f"{site.url}/1").text
        assert "Your answer: ANSWER Q1" in page and "Your answer: ANSWER Q2" in page
