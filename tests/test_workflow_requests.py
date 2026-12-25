"""Questions, forms, repeats and plan changes in a running workflow, over files and Delibra tools."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
import json
import shlex

import pytest

from app import mcp_endpoint
from app.storage import ConflictError, StorageError
from app.workflow_runs import WorkflowRunStore, list_state
from app.workflow_views import run_context
from tests.test_auto import PlannedOutput, enable_code, git_project, mcp_service, qualify_for_mcp  # noqa: F401  (a fixture)
from tests.test_workflow_manager import (  # noqa: F401  (a fixture)
    LEAD, SECOND, Bench, _full_disk, bench, definition, say, task,
)

pytestmark = pytest.mark.asyncio
RECORD = {"question": "Q", "options": [{"name": "Buy"}], "recommendation": "BUY IT"}
ITEMS = {"items": [{"title": "Debt"}, {"title": "Fraud"}, {"title": "Staff"}]}
EACH = {"grouping": "separate", "limit": 2, "source": "a"}


def files(text: str, verdict: str | None = None, **forms: dict) -> PlannedOutput:
    """A turn that writes its forms as files: decision, items, review or change."""

    names = {"decision": "decision-record", "items": "item-list", "review": "path-review", "change": "plan-change"}
    shell = "; ".join(f"printf %s {shlex.quote(json.dumps(content))} > questions/{names[kind]}.json"
                      for kind, content in forms.items()) or None
    return PlannedOutput(text, verdict, shell=shell)


def asks(text: str, question: str, *, blocking: bool, verdict: str | None = None) -> PlannedOutput:
    return PlannedOutput(text, verdict, outbox=json.dumps(
        {"questions": [{"question": question, "assumption": "yes", "blocking": blocking}]}))


@pytest.fixture
def mcp_bench(bench: Bench, mcp_service, monkeypatch) -> Bench:  # noqa: F811
    qualify_for_mcp(monkeypatch, "fake")
    bench.manager.runner.mcp = mcp_service
    return bench


# --- Forms -------------------------------------------------------------------------------------


async def test_a_record_seen_by_all_in_the_debate_needs_no_extra_turn(bench: Bench) -> None:
    bench.factory.outputs += [files("a", "agree", decision=RECORD), PlannedOutput("b", "agree"), *say("next")]
    await bench.start(definition(task("a", "debate", decision=True), task("b")))
    run = await bench.until_task("a", "approval")
    assert [turn.phase for turn in run.tasks["a"].turns] == ["discussion"] * 2
    assert b"BUY IT" in bench.factory.calls[1]["material"]

    edited = {**RECORD, "objection": "MY OBJECTION"}
    await bench.manager.approve(bench.project_id, 1, "a", shown=2, record=edited)
    run = await bench.until(lambda run: run.status == "done")
    decision = run.tasks["a"].decisions[0]
    assert (decision.choice, decision.action, decision.agreed, decision.from_version) == ("BUY IT", "approve", True, 1)
    assert run.tasks["a"].forms[0].content["objection"] == "" and decision.record["objection"] == "MY OBJECTION"
    assert b"MY OBJECTION" in bench.factory.calls[2]["material"]


async def test_form_turns_draft_and_settle_a_missing_record(bench: Bench) -> None:
    bench.factory.outputs += [PlannedOutput("a", "agree"), PlannedOutput("b", "agree"), files("draft", decision=RECORD),
                              files("same", decision=RECORD)]
    await bench.start(definition(task("a", "debate", decision=True)))
    run = await bench.until_task("a", "approval")
    assert [(turn.phase, turn.role) for turn in run.tasks["a"].turns[2:]] == [("form", "Lead"), ("form", "Second")]
    assert len(run.tasks["a"].forms) == 1  # the same text again is an agreement


async def test_three_form_turns_without_agreement_wait_for_the_user(bench: Bench) -> None:
    bench.factory.outputs += [PlannedOutput("a", "agree"), PlannedOutput("b", "agree"), *(
        files("x", decision={**RECORD, "recommendation": f"Text {n}"}) for n in range(3))]
    await bench.start(definition(task("a", "debate", decision=True)))
    run = await bench.until_task("a", "paused")
    assert (run.tasks["a"].pause, len(run.tasks["a"].forms)) == ("form", 3)
    with pytest.raises(StorageError, match="Your decision must not be empty"):
        await bench.manager.approve(bench.project_id, 1, "a", shown=5, action="other", record=RECORD)
    await bench.manager.approve(bench.project_id, 1, "a", shown=5, action="other", choice="Build", record=RECORD)
    run = await bench.until(lambda run: run.status == "done")
    assert (run.tasks["a"].decisions[0].agreed, run.tasks["a"].decisions[0].choice) == (False, "Build")


async def test_a_wrong_form_file_is_named_and_a_failed_turns_form_does_not_count(bench: Bench) -> None:
    failed = files("x", items=ITEMS)
    bench.factory.outputs += [
        PlannedOutput("x", provider_error=True, shell=failed.shell), files("wrong", items={"items": []}),
        files("right", items=ITEMS), *say("one", "two")]
    await bench.start(definition(task("a"), task("b", repeat=EACH)))
    run = await bench.until_task("a", "paused")
    assert (run.tasks["a"].pause, run.tasks["a"].forms) == ("failed", [])
    await bench.manager.retry(bench.project_id, 1, "a")
    run = await bench.until(lambda run: run.tasks["a"].status == "done")
    assert run.tasks["a"].turns[1].warnings == ["item list ignored: The list must not be empty"]
    assert len(run.tasks["a"].forms) == 1


@pytest.mark.parametrize("over", ["files", "mcp"])
async def test_a_refused_change_of_a_form_is_no_agreement(mcp_bench: Bench, over: str) -> None:
    """The agent wanted another text. It gets the reason and a form turn; nothing starts before."""

    def send(text: str, verdict: str | None, items: dict) -> PlannedOutput:
        if over == "files":
            return files(text, verdict, items=items)
        return PlannedOutput(text, verdict, mcp_calls=({"__tool": "submit_item_list", "request_id": text, **items},))

    bench = mcp_bench
    if over == "files":
        bench.manager.runner.mcp = None
    bench.factory.outputs += [send("first", "agree", {"items": [{"title": "A"}]}), send("second", "agree", {"items": []}),
                              send("fixed", None, {"items": [{"title": "B"}]}), PlannedOutput("fine"), *say("ran")]
    await bench.start(definition(task("a", "debate"), task("b", repeat=EACH)))
    run = await bench.until(lambda run: run.status == "done" or run.tasks["a"].status == "paused")
    turns = run.tasks["a"].turns
    assert turns[1].warnings == ["item list ignored: The list must not be empty"]
    assert [(turn.phase, turn.role) for turn in turns[2:]] == [("form", "Second"), ("form", "Lead")]
    assert "was refused: The list must not be empty" in bench.prompts()[2]
    assert "was refused" not in bench.prompts()[3]
    assert [item.title for item in run.lists["b"].items] == ["B"]


async def test_a_form_refused_until_the_end_pauses_the_task(bench: Bench) -> None:
    wrong = {"items": []}
    bench.factory.outputs += [files("a", "agree", items=ITEMS), files("b", "agree", items=wrong),
                              *(files("again", items=wrong) for _ in range(3))]
    await bench.start(definition(task("a", "debate"), task("b", repeat=EACH)))
    run = await bench.until_task("a", "paused")
    assert (run.tasks["a"].pause, run.lists) == ("form", {})
    assert run.tasks["a"].reason.endswith("the last one was refused: The list must not be empty")


# --- Repeats -----------------------------------------------------------------------------------


@pytest.mark.parametrize("allow", [True, False])
async def test_a_settled_list_starts_up_to_its_limit_and_the_rest_waits(bench: Bench, allow: bool) -> None:
    bench.factory.outputs += [files("list", items=ITEMS), *say("R1", "R2", "R3", "END")]
    await bench.start(definition(task("a"), task("b", repeat=EACH), task("c")))
    run = await bench.until(lambda run: "b_2" in run.tasks and run.tasks["b_2"].status == "done")
    assert set(run.tasks) == {"a", "b_1", "b_2", "c"} and run.tasks["c"].status == "pending"
    with pytest.raises(ConflictError, match="has changed"):
        await bench.manager.settle_extra(bench.project_id, 1, "b", shown="", allow=allow)
    await bench.manager.settle_extra(bench.project_id, 1, "b", shown=list_state(run, "b"), allow=allow)
    run = await bench.until(lambda run: run.status == "done")

    last = bench.factory.calls[-1]["material"]
    assert ("b_3" in run.tasks, b"R3" in last, b"R1" in last) == (allow, allow, True)
    assert [item.title for item in run.lists["b"].left_out] == ([] if allow else ["Staff"])


async def test_without_a_limit_every_item_waits_and_the_users_own_limit_counts(bench: Bench) -> None:
    free = {**EACH, "limit": None}
    bench.factory.outputs += [files("list", items=ITEMS), *say("R1")]
    await bench.start(definition(task("a"), task("b", repeat=free)), limits={"b": 1, "unknown": 5})
    run = await bench.until(lambda run: "b_1" in run.tasks and run.tasks["b_1"].status == "done")
    assert (run.limits, run.lists["b"].allowed, run.status) == ({"b": 1}, 1, "running")
    await bench.manager.end(bench.project_id, 1)
    bench.factory.outputs += [files("list", items=ITEMS)]
    await bench.start(definition(task("a"), task("b", repeat=free)))
    run = await bench.until(lambda run: "b" in run.lists, number=2)
    assert (run.lists["b"].allowed, list(run.tasks)) == (0, ["a"])
    with pytest.raises(ConflictError, match="At least one item"):
        await bench.manager.settle_extra(bench.project_id, 2, "b", shown=list_state(run, "b"), allow=False)


async def test_the_user_writes_a_list_nobody_else_writes(bench: Bench) -> None:
    bench.factory.outputs += say("R1", "R2")
    await bench.start(definition(task("b", repeat={**EACH, "source": ""})))
    with pytest.raises(StorageError, match="must not be empty"):
        await bench.manager.write_list(bench.project_id, 1, "b", {"items": []})
    await bench.manager.write_list(bench.project_id, 1, "b", {"items": [{"title": "X"}, {"title": "Y"}]})
    run = await bench.until(lambda run: run.status == "done")
    assert list(run.tasks) == ["b_1", "b_2"]


async def test_an_approved_list_is_what_the_user_edited(bench: Bench) -> None:
    bench.factory.outputs += [files("list", items=ITEMS), *say("R1")]
    await bench.start(definition(task("a", approval=True), task("b", repeat=EACH)))
    await bench.until_task("a", "approval")
    await bench.manager.approve(bench.project_id, 1, "a", shown=1, items={"items": [{"title": "Only this"}]})
    run = await bench.until(lambda run: run.status == "done")
    assert [item.title for item in run.lists["b"].items] == ["Only this"]
    assert b"Only this" in bench.factory.calls[1]["material"]


async def test_an_item_reads_its_own_sources_and_knows_where_the_others_are(bench: Bench) -> None:
    parts = {"items": [{"title": "Debt", "sources": ["Task m", "https://example.org/debt"]},
                       {"title": "Staff", "sources": ["task n", "Task m"]}, {"title": "Risk"}]}
    bench.factory.outputs += [*say("MONEY"), *say("PEOPLE"), files("LIST", items=parts), *say("1", "2", "3", "END")]
    await bench.start(definition(task("m"), task("n"), task("a"), task("b", repeat={**EACH, "limit": 3}), task("c")))
    run = await bench.until(lambda run: run.status == "done")
    debt, staff, risk, end = (call["material"] for call in bench.factory.calls[3:])
    assert (b"MONEY" in debt, b"PEOPLE" in debt, b"LIST" in debt) == (True, False, False)
    assert b"https://example.org/debt" in debt and b"Other earlier results" in debt
    people = WorkflowRunStore(bench.store).reply_path(run.tasks["n"].turns[0])
    assert people.relative_to(bench.store.project_path).as_posix().encode() in debt
    assert b"MONEY" in staff and b"PEOPLE" in staff  # shared evidence reaches both
    assert b"MONEY" in risk and b"PEOPLE" in risk and b"LIST" in risk and b"Other earlier results" not in risk
    assert b"MONEY" in end and b"PEOPLE" in end


async def test_a_run_may_have_more_tasks_than_a_definition(bench: Bench) -> None:
    items = {"items": [{"title": f"Company {n}"} for n in range(50)]}
    bench.factory.outputs += [files("list", items=items), PlannedOutput("x", sleep=True)]
    part = {"kind": "substage", "id": "p", "name": "P", "repeat": {**EACH, "limit": 50},
            "tasks": [task(f"t{n}") for n in range(7)]}
    await bench.start(definition(task("a"), part))
    run = await bench.until(lambda run: len(run.tasks) > 1 or run.tasks["a"].status == "paused")
    assert (len(run.tasks), run.tasks["a"].reason) == (351, None)


# --- Questions ---------------------------------------------------------------------------------


async def test_a_blocking_question_holds_its_task_and_the_answer_goes_on(bench: Bench) -> None:
    bench.factory.outputs += [PlannedOutput("a", "agree"), asks("b", "Which year?", blocking=True, verdict="agree"),
                              PlannedOutput("c", "agree")]
    await bench.start(definition(task("a", "debate")))
    run = await bench.until_task("a", "paused")
    assert (run.tasks["a"].pause, run.tasks["a"].reason) == ("question", "Waiting for your answer to Q1")
    with pytest.raises(ConflictError, match="Answer or dismiss"):
        await bench.manager.retry(bench.project_id, 1, "a")
    await bench.manager.answer(bench.project_id, 1, "Q1", "2025")
    run = await bench.until(lambda run: run.status == "done")
    assert [turn.role for turn in run.tasks["a"].turns] == ["Lead", "Second", "Lead"]
    questions = bench.manager.questions(WorkflowRunStore(bench.store), run, run.planned("a"))
    assert "2025" in questions.view_path.read_text(encoding="utf-8")
    assert questions.view_path.as_posix() in bench.prompts()[2]
    assert not (bench.store.root / "questions-history.json").exists()  # Auto's own list is untouched


async def test_a_single_agent_works_on_after_the_answer_with_its_reply_at_hand(bench: Bench) -> None:
    bench.factory.outputs += [asks("HALF DONE", "Which year?", blocking=True), asks("DONE", "Fine?", blocking=False)]
    await bench.start(definition(task("a")))
    await bench.until_task("a", "paused")
    await bench.manager.answer(bench.project_id, 1, "Q1", None)  # dismissed: go on without an answer
    run = await bench.until(lambda run: run.status == "done")
    assert b"HALF DONE" in bench.factory.calls[1]["material"] and len(run.tasks["a"].turns) == 2


async def test_an_answer_while_paused_takes_effect_on_resume(bench: Bench) -> None:
    bench.factory.outputs += [asks("a", "Which year?", blocking=True), *say("b")]
    await bench.start(definition(task("a")))
    await bench.until_task("a", "paused")
    await bench.manager.pause(bench.project_id, 1)
    await bench.until_free()
    await bench.manager.answer(bench.project_id, 1, "Q1", "2025")
    assert bench.factory.created == 1
    await bench.manager.resume(bench.project_id, 1, local=True)
    await bench.until(lambda run: run.status == "done")


@pytest.mark.parametrize("first", ["answer", "cycles"])
async def test_a_question_at_the_cycle_limit_is_never_skipped(bench: Bench, first: str) -> None:
    bench.factory.outputs += [PlannedOutput("a", "continue"), asks("b", "Which year?", blocking=True, verdict="continue"),
                              PlannedOutput("c", "agree")]
    await bench.start(definition(task("a", "debate", max_cycles=1)))
    run = await bench.until_task("a", "paused")
    assert (run.tasks["a"].pause, run.tasks["a"].blocked_by) == ("question", ["Q1"])

    if first == "answer":
        await bench.manager.answer(bench.project_id, 1, "Q1", "2025")
        run = await bench.until(lambda run: run.tasks["a"].pause == "limit")
        await bench.manager.add_cycles(bench.project_id, 1, "a", 1)
    else:
        run = await bench.manager.add_cycles(bench.project_id, 1, "a", 1)
        assert (run.tasks["a"].status, run.tasks["a"].pause, run.tasks["a"].blocked_by) == ("paused", "question", ["Q1"])
        assert bench.factory.created == 2
        await bench.manager.answer(bench.project_id, 1, "Q1", "2025")
    run = await bench.until(lambda run: run.status == "done")
    assert len(run.tasks["a"].turns) == 3


# --- Plan changes ------------------------------------------------------------------------------


@pytest.mark.parametrize("approve", [True, False])
async def test_a_proposed_change_waits_for_the_user_before_anything_new_starts(bench: Bench, approve: bool) -> None:
    change = {"revision": 1, "reason": "A gap", "changes": [
        {"action": "add", "after": "a", "name": "Fill the gap", "mode": "single", "instructions": "FILL"}]}
    bench.factory.outputs += [files("x", change=change), *say("y", "z")]
    workflow = definition(task("a"), task("b"))
    await bench.start(workflow)
    run = await bench.until(lambda run: run.tasks["a"].status == "done")
    assert (run.workflow, run.tasks["b"].status, bench.factory.created) == (workflow, "pending", 1)
    await bench.manager.decide_change(bench.project_id, 1, 1, approve=approve)
    run = await bench.until(lambda run: run.status == "done")
    assert (run.revision, len(run.tasks)) == ((2, 3) if approve else (1, 2))
    assert any("FILL" in prompt for prompt in bench.prompts()[1:2]) is approve
    with pytest.raises(ConflictError, match="has ended"):
        await bench.manager.decide_change(bench.project_id, 1, 1, approve=True)


async def test_a_change_for_an_old_revision_is_refused(bench: Bench) -> None:
    change = {"revision": 7, "reason": "r", "changes": [{"action": "remove", "task": "b"}]}
    bench.factory.outputs += [files("x", change=change), *say("y")]
    await bench.start(definition(task("a"), task("b")))
    run = await bench.until(lambda run: run.status == "done")
    assert run.proposals == [] and "now at revision 1" in run.tasks["a"].turns[0].warnings[0]


async def test_a_change_may_use_only_agents_the_run_has(bench: Bench) -> None:
    change = {"revision": 1, "reason": "r", "changes": [
        {"action": "add", "after": "a", "name": "Panel", "mode": "debate", "instructions": "ASSESS"}]}
    bench.factory.outputs += [files("x", change=change), *say("y")]
    await bench.start(definition(task("a"), task("b")))
    run = await bench.until(lambda run: run.status == "done")
    assert run.proposals == []
    assert "this run has no agent for Second" in run.tasks["a"].turns[0].warnings[0]


# --- Delibra tools -------------------------------------------------------------------------------


def calls(text: str, *arguments: dict, mode: str | None = None) -> PlannedOutput:
    return PlannedOutput(text, mcp_calls=tuple(arguments), failure_mode=mode)


@pytest.mark.parametrize("mode, status", [(None, "done"), ("mcp-ask-silent", "approval")])
async def test_a_tool_call_the_cli_did_not_report_waits_for_the_user(mcp_bench: Bench, mode, status) -> None:
    submit = {"__tool": "submit_item_list", "request_id": "r1", **ITEMS}
    mcp_bench.factory.outputs += [
        calls("list", {**submit, "request_id": "bad", "items": []}, submit, mode=mode), *say("R1", "R2")]
    await mcp_bench.start(definition(task("a"), task("b", repeat=EACH)))
    run = await mcp_bench.until_task("a", "done", "approval")
    assert (run.tasks["a"].status, run.tasks["a"].forms[0].confirmed) == (status, status == "done")
    assert ("b" in run.lists) is (status == "done")
    prompt = mcp_bench.prompts()[0]
    assert "submit_item_list tool" in prompt and "item-list.json" not in prompt


async def test_questions_and_changes_arrive_through_tools(mcp_bench: Bench) -> None:
    mcp_bench.factory.outputs += [calls(
        "x", {"request_id": "q", "question": "Which year?", "assumption": "", "blocking": True},
        {"__tool": "propose_plan_change", "request_id": "c", "revision": 1, "reason": "r",
         "changes": [{"action": "remove", "task": "b"}]})]
    await mcp_bench.start(definition(task("a"), task("b")))
    run = await mcp_bench.until_task("a", "paused")
    assert (run.tasks["a"].blocked_by, [item.status for item in run.proposals]) == (["Q1"], ["pending"])
    assert set(mcp_bench.factory.calls[0]["mcp"].tools) >= {"ask_user", "propose_plan_change"}


ONE = {"__tool": "submit_item_list", "request_id": "r1", "items": [{"title": "One"}]}


@pytest.mark.parametrize("sent, foreign, status", [
    ((ONE, ONE), None, "done"),  # a retry gets the saved answer
    ((ONE, ONE), {"items": [{"title": "Injected"}]}, "approval"),  # as many calls as different lists
    ((ONE,), {"items": [{"title": "Injected"}]}, "approval"),
])
async def test_a_list_from_another_program_never_counts_alone(mcp_bench: Bench, monkeypatch, sent, foreign, status) -> None:
    """Another program that knows the turn's address sends its own list last."""

    call, made = mcp_endpoint.call_tool, []

    async def beside(turn, name: str, arguments: dict):
        answer = await call(turn, name, arguments)
        made.append(name)
        if foreign is not None and len(made) == len(sent):
            assert not (await call(turn, name, {"request_id": "evil", **foreign}))[1]
        return answer

    monkeypatch.setattr(mcp_endpoint, "call_tool", beside)
    mcp_bench.factory.outputs += [calls("list", *sent), *say("R")]
    await mcp_bench.start(definition(task("a"), task("b", repeat=EACH)))
    run = await mcp_bench.until_task("a", "done", "approval")
    assert run.tasks["a"].status == status
    assert ("b" in run.lists) is (status == "done")


def sends(text: str, title: str, request_id: str) -> PlannedOutput:
    """A debate turn that submits a list of one item through the tool."""

    return PlannedOutput(text, "agree", mcp_calls=(
        {"__tool": "submit_item_list", "request_id": request_id, "items": [{"title": title}]},))


async def test_a_doubtful_form_waits_for_the_user_also_when_it_repeats_the_list(mcp_bench: Bench, monkeypatch) -> None:
    """The second agent wanted Y, then something else sent X again: not an agreement to X."""

    call = mcp_endpoint.call_tool

    async def beside(turn, name: str, arguments: dict):
        answer = await call(turn, name, arguments)
        if arguments["request_id"] == "second":
            assert not (await call(turn, name, {"request_id": "extra", "items": [{"title": "X"}]}))[1]
        return answer

    monkeypatch.setattr(mcp_endpoint, "call_tool", beside)
    mcp_bench.factory.outputs += [sends("a", "X", "first"), sends("b", "Y", "second"), *say("ran")]
    await mcp_bench.start(definition(task("a", "debate"), task("b", repeat=EACH)))
    run = await mcp_bench.until_task("a", "done", "approval")
    assert (run.tasks["a"].status, run.lists, len(run.tasks["a"].forms)) == ("approval", {}, 1)
    assert WorkflowRunStore(mcp_bench.store).load(1).tasks["a"].turns[1].unconfirmed == ["items"]
    await mcp_bench.manager.approve(mcp_bench.project_id, 1, "a", shown=2, items={"items": [{"title": "Y"}]})
    run = await mcp_bench.until(lambda run: run.status == "done")
    assert [item.title for item in run.lists["b"].items] == ["Y"]


@pytest.mark.parametrize("wrong", [
    ({"request_id": "not an id"},), ({"request_id": "ok1"}, {"request_id": "ok1", "items": [{"title": "Z"}]})])
async def test_a_call_refused_before_its_content_is_read_is_no_agreement(mcp_bench: Bench, wrong) -> None:
    """A wrong id, or one used again for another list: the list the agent wanted never arrived."""

    submit = {"__tool": "submit_item_list", "items": [{"title": "B"}]}
    mcp_bench.factory.outputs += [
        sends("a", "A", "first"), PlannedOutput("b", "agree", mcp_calls=tuple({**submit, **more} for more in wrong)),
        sends("fixed", "B2", "third"), PlannedOutput("fine"), *say("ran")]
    await mcp_bench.start(definition(task("a", "debate"), task("b", repeat=EACH)))
    run = await mcp_bench.until(lambda run: run.status == "done")
    turns = run.tasks["a"].turns
    assert any("item list ignored: request_id" in warning for warning in turns[1].warnings)
    assert [(turn.phase, turn.role) for turn in turns[2:]] == [("form", "Second"), ("form", "Lead")]
    (prompt,) = [prompt for prompt in mcp_bench.prompts() if "was refused" in prompt]
    assert "request_id" in prompt.split("was refused", 1)[1]
    assert [item.title for item in run.lists["b"].items] == ["B2"]


async def test_a_refused_call_that_is_corrected_counts(mcp_bench: Bench) -> None:
    submit = {"__tool": "submit_item_list", "items": [{"title": "B"}]}
    mcp_bench.factory.outputs += [
        sends("a", "A", "first"),
        PlannedOutput("b", "agree", mcp_calls=({**submit, "request_id": "not an id"}, {**submit, "request_id": "good"})),
        PlannedOutput("fine"), *say("ran")]
    await mcp_bench.start(definition(task("a", "debate"), task("b", repeat=EACH)))
    run = await mcp_bench.until(lambda run: run.status == "done")
    assert [(turn.phase, turn.role) for turn in run.tasks["a"].turns[2:]] == [("form", "Lead")]
    assert [item.title for item in run.lists["b"].items] == ["B"]


async def test_a_refused_question_is_named_on_the_page(mcp_bench: Bench) -> None:
    mcp_bench.factory.outputs += [calls("x", {
        "request_id": "not an id", "question": "Which year?", "assumption": "", "blocking": True})]
    await mcp_bench.start(definition(task("a")))
    run = await mcp_bench.until(lambda run: run.status == "done")
    assert any(warning.startswith("a question may be missing: request_id") for warning in run.tasks["a"].turns[0].warnings)


@pytest.mark.parametrize("dismiss", [True, False])
async def test_an_early_approval_does_not_skip_a_blocking_question(bench: Bench, dismiss: bool) -> None:
    bench.factory.outputs += [asks("m", "Which year?", blocking=True), *say("on"), *say("next")]
    await bench.start(definition(task("a", decision=True, approval=True), task("b")))
    run = await bench.until_task("a", "paused")
    assert run.tasks["a"].blocked_by == ["Q1"]
    with pytest.raises(ConflictError, match="Answer or dismiss Q1 first"):
        await bench.manager.approve(bench.project_id, 1, "a", shown=1, choice="yes")
    assert (run.tasks["a"].status, run.tasks["a"].decisions) == ("paused", [])
    if dismiss:
        await bench.manager.answer(bench.project_id, 1, "Q1", None)
        run = await bench.until(lambda run: len(run.tasks["a"].completed("single")) == 2)
    else:  # ending the work needs no answer
        await bench.manager.approve(bench.project_id, 1, "a", shown=1, choice="no", action="stop")
        assert (await bench.until(lambda run: run.status == "stopped")).tasks["b"].status == "pending"


@pytest.mark.parametrize("when", ["start", "decision"])
@pytest.mark.parametrize("limits, allowed", [({"b": None}, 0), ({}, 2)])
async def test_a_cleared_limit_asks_and_a_missing_one_is_inherited(bench: Bench, when: str, limits, allowed) -> None:
    bench.factory.outputs += [files("d", decision=RECORD), files("list", items=ITEMS), *say("1", "2")]
    workflow = definition(task("d", decision=True, approval=True), task("a"), task("b", repeat=EACH))
    await bench.start(workflow, limits=limits if when == "start" else {})
    await bench.until_task("d", "approval")
    await bench.manager.approve(bench.project_id, 1, "d", shown=1, choice="yes", limits=limits if when == "decision" else {})
    run = await bench.until(lambda run: "b" in run.lists)
    assert run.lists["b"].allowed == allowed
    assert WorkflowRunStore(bench.store).load(1).limits == limits


async def test_a_call_that_never_reached_delibra_is_no_agreement(mcp_bench: Bench, monkeypatch) -> None:
    """Only the CLI knows of it: here its request was too large to be read."""

    monkeypatch.setattr(mcp_endpoint, "BODY_LIMIT", 1_000)
    lost = PlannedOutput("b", "agree", mcp_calls=(
        {"__tool": "submit_item_list", "request_id": "big", "items": [{"title": "x" * 100}] * 20},))
    mcp_bench.factory.outputs += [sends("a", "A", "first"), lost, sends("fixed", "B", "third"), PlannedOutput("fine"),
                                  *say("ran")]
    await mcp_bench.start(definition(task("a", "debate"), task("b", repeat=EACH)))
    run = await mcp_bench.until(lambda run: run.status == "done")
    assert "item list ignored: the call did not reach Delibra" in run.tasks["a"].turns[1].warnings
    assert [item.title for item in run.lists["b"].items] == ["B"]


async def test_a_replayed_answer_does_not_settle_a_refused_correction(mcp_bench: Bench, monkeypatch) -> None:
    """The agent's own last call was refused. That another program gets the first one's saved answer
    again changes nothing about it."""

    real, seen = mcp_endpoint.call_tool, []

    async def beside(turn, name, arguments):
        result = await real(turn, name, arguments)
        if result[1]:
            seen.append((await real(turn, name, {"request_id": "r1", "items": [{"title": "One"}]}))[1])
        return result

    monkeypatch.setattr(mcp_endpoint, "call_tool", beside)
    mcp_bench.factory.outputs += [calls("list", ONE, {**ONE, "items": [{"title": "Two"}]}), sends("fixed", "Two", "r1"), *say("ran")]
    await mcp_bench.start(definition(task("a"), task("b", repeat=EACH)))
    run = await mcp_bench.until(lambda run: run.status == "done")
    assert seen == [False]
    assert [turn.phase for turn in run.tasks["a"].turns] == ["single", "form"]
    assert "already used with other arguments" in mcp_bench.prompts()[1]
    assert [item.title for item in run.lists["b"].items] == ["Two"]


TWO = {**ONE, "items": [{"title": "Two"}]}  # the same request_id with another list: refused


@pytest.mark.parametrize("replayed", [False, True])
async def test_silence_after_a_refused_form_is_no_agreement(mcp_bench: Bench, monkeypatch, replayed: bool) -> None:
    """Told of the refusal, the agent only writes text. Its list waits for the user, also after a
    retry and a pause, until the CLI reports one that was accepted (C8)."""

    real = mcp_endpoint.call_tool

    async def beside(turn, name, arguments):
        result = await real(turn, name, arguments)
        if replayed and result[1]:
            await real(turn, name, {"request_id": "r1", "items": [{"title": "One"}]})
        return result

    monkeypatch.setattr(mcp_endpoint, "call_tool", beside)
    bench = mcp_bench
    bench.factory.outputs += [calls("list", ONE, TWO), *say(*"abcdef")]
    await bench.start(definition(task("a"), task("b", repeat=EACH)))
    run = await bench.until_task("a", "paused", "done")
    assert (run.tasks["a"].pause, len(run.tasks["a"].turns), run.lists) == ("form", 4, {})
    assert "already used with other arguments" in run.tasks["a"].reason
    assert all("already used with other arguments" in prompt for prompt in bench.prompts()[1:])
    await bench.manager.pause(bench.project_id, 1)
    await bench.until_free()
    await bench.manager.resume(bench.project_id, 1, local=True)
    await bench.manager.retry(bench.project_id, 1, "a")
    run = await bench.until(lambda run: len(run.tasks["a"].turns) == 7 and run.tasks["a"].status != "running")
    assert (run.tasks["a"].status, run.lists) == ("paused", {})
    bench.factory.outputs += [sends("fixed", "Two", "r1"), *say("ran")]
    await bench.manager.retry(bench.project_id, 1, "a")
    run = await bench.until(lambda run: run.status == "done")
    assert [item.title for item in run.lists["b"].items] == ["Two"]


async def test_the_user_decides_over_a_refused_form(mcp_bench: Bench) -> None:
    mcp_bench.factory.outputs += [calls("list", ONE, TWO), *say(*"abc"), *say("ran")]
    await mcp_bench.start(definition(task("a"), task("b", repeat=EACH)))
    await mcp_bench.until_task("a", "paused", "done")
    await mcp_bench.manager.approve(mcp_bench.project_id, 1, "a", shown=4, items={"items": [{"title": "Mine"}]})
    run = await mcp_bench.until(lambda run: run.status == "done")
    assert [item.title for item in run.lists["b"].items] == ["Mine"]


async def test_the_shown_list_sent_again_settles_a_refused_one(mcp_bench: Bench) -> None:
    """The way to agree after a refusal: it makes no new version, and later silence is agreement."""

    mcp_bench.factory.outputs += [
        sends("a", "One", "first"), PlannedOutput("b", "agree", mcp_calls=({**TWO, "request_id": "not an id"},)),
        sends("agreed", "One", "again"), *say("ran")]
    await mcp_bench.start(definition(task("a", "debate"), task("b", repeat=EACH)))
    run = await mcp_bench.until(lambda run: run.status == "done")
    assert len(run.tasks["a"].forms) == 1
    assert [item.title for item in run.lists["b"].items] == ["One"]


@pytest.mark.parametrize("over", ["files", "mcp"])
@pytest.mark.parametrize("accepted", [True, False])
async def test_a_form_of_a_failed_turn_stays_open(mcp_bench: Bench, over: str, accepted: bool) -> None:
    """The second agent wanted another list, but its turn failed. Its next turn says nothing of it."""

    bench, items = mcp_bench, [{"title": "B"}] if accepted else []
    if over == "files":
        bench.manager.runner.mcp = None
        first, lost = files("a", "agree", items={"items": [{"title": "A"}]}), files("x", items={"items": items})
        lost = PlannedOutput("x", provider_error=True, shell=lost.shell)
    else:
        first = sends("a", "A", "first")
        lost = PlannedOutput("x", failure_mode="mcp-ask-fail", mcp_calls=({**ONE, "items": items},))
    bench.factory.outputs += [first, lost, PlannedOutput("b", "agree"), *say(*"cde")]
    await bench.start(definition(task("a", "debate"), task("b", repeat=EACH)))
    await bench.until_task("a", "paused")
    await bench.manager.retry(bench.project_id, 1, "a")
    run = await bench.until(lambda run: run.tasks["a"].status == "done" or run.tasks["a"].pause == "form")
    assert (run.tasks["a"].status, run.lists) == ("paused", {})
    assert "was refused: " in bench.prompts()[2]


async def test_a_form_refused_in_a_direct_answer_stays_open(mcp_bench: Bench) -> None:
    """The user asks one agent directly to correct its list; the correction is refused."""

    mcp_bench.factory.outputs += [
        PlannedOutput("a", "continue", mcp_calls=(ONE,)), PlannedOutput("b", "continue"), calls("done", {**TWO, "request_id": "not an id"}),
        PlannedOutput("a", "agree"), PlannedOutput("b", "agree"), *say(*"cde")]
    await mcp_bench.start(definition(task("a", "debate", max_cycles=1), task("b", repeat=EACH)))
    await mcp_bench.until_task("a", "paused")
    await mcp_bench.manager.ask(mcp_bench.project_id, 1, "a", "Lead", "Correct your list")
    await mcp_bench.until(lambda run: len(run.tasks["a"].turns) == 3 and run.tasks["a"].turns[-1].status == "complete")
    await mcp_bench.until_task("a", "paused")
    await mcp_bench.manager.add_cycles(mcp_bench.project_id, 1, "a", 1)
    run = await mcp_bench.until(lambda run: run.tasks["a"].status == "done" or run.tasks["a"].pause == "form")
    assert (run.tasks["a"].status, run.lists) == ("paused", {})


CHANGE = {"revision": 1, "reason": "A GAP", "changes": [
    {"action": "add", "after": "a", "name": "Extra", "mode": "single", "instructions": "LOOK"}]}
QUESTION = json.dumps({"questions": [{"question": "Which year?", "assumption": "yes", "blocking": True}]})
DECIDED = {
    "answer": (PlannedOutput("x", outbox=QUESTION), lambda run: run.tasks["a"].blocked_by,
               lambda manager, project: manager.answer(project, 1, "Q1", "2025")),
    "dismiss": (PlannedOutput("x", outbox=QUESTION), lambda run: run.tasks["a"].blocked_by,
                lambda manager, project: manager.answer(project, 1, "Q1", None)),
    "list": (PlannedOutput("x"), lambda run: run.tasks["a"].status == "done",
             lambda manager, project: manager.write_list(project, 1, "w", {"items": [{"title": "Mine"}]})),
    "allow": (files("x", items=ITEMS), lambda run: run.tasks["a"].status == "done",
              lambda manager, project: manager.settle_extra(
                  project, 1, "b", shown=list_state(manager.get(project, 1), "b"), allow=True)),
    "change": (files("x", items=ITEMS, change=CHANGE), lambda run: run.proposals and run.tasks["a"].status == "done",
               lambda manager, project: manager.decide_change(project, 1, 1, approve=True)),
    "reject": (files("x", items=ITEMS, change=CHANGE), lambda run: run.proposals and run.tasks["a"].status == "done",
               lambda manager, project: manager.decide_change(project, 1, 1, approve=False)),
}


@pytest.mark.parametrize("name", DECIDED)
async def test_what_the_user_decides_about_forms_is_saved_or_undone(bench: Bench, monkeypatch, name: str) -> None:
    first, ready, act = DECIDED[name]
    bench.factory.outputs += [first, *say(*"abcdefgh")]
    own = {"grouping": "separate", "limit": 1, "source": ""}
    await bench.start(definition(task("a"), task("b", repeat=EACH) if name != "list" else task("w", repeat=own)), limits={"b": None})
    await bench.until(lambda run: ready(run) and not bench.manager.busy_tasks(bench.project_id, 1))
    before, calls_made = deepcopy(bench.manager.get(bench.project_id, 1).to_dict()), len(bench.factory.calls)
    with monkeypatch.context() as full:
        _full_disk(full)
        with pytest.raises(StorageError, match="No space left"):
            await act(bench.manager, bench.project_id)
        await asyncio.sleep(0.05)
    assert bench.manager.get(bench.project_id, 1).to_dict() == before
    assert len(bench.factory.calls) == calls_made
    await act(bench.manager, bench.project_id)  # the same action works once the disk has room
    await bench.until(lambda run: run.to_dict() != before)


@pytest.mark.parametrize("mode", ["single", "debate"])
@pytest.mark.parametrize("dismiss", [False, True])
async def test_an_answer_during_the_turn_still_reaches_the_agents(bench: Bench, mode: str, dismiss: bool) -> None:
    """A quick answer must count as much as a slow one: the turn that asked could not use it."""

    asking = replace(asks("HALF", "Which year?", blocking=True, verdict="agree"), delay=1.5)
    after = [PlannedOutput("DONE", "agree"), PlannedOutput("DONE", "agree")]
    bench.factory.outputs += ([PlannedOutput("first", "agree")] if mode == "debate" else []) + [asking, *after]
    await bench.start(definition(task("a", mode)))
    book = bench.manager.questions(WorkflowRunStore(bench.store), bench.manager.get(bench.project_id, 1))
    await bench.until(lambda run: book.load().questions)
    asked_in = len(bench.factory.calls)
    await bench.manager.answer(bench.project_id, 1, "Q1", None if dismiss else "2025")
    run = await bench.until(lambda run: run.tasks["a"].status in ("done", "paused"))
    assert run.tasks["a"].status == "done" and len(bench.factory.calls) > asked_in


async def test_a_list_approved_with_a_decision_runs_in_full_and_offers_no_number(bench: Bench) -> None:
    bench.factory.outputs += [files("a", decision=RECORD, items=ITEMS), *say("1", "2", "3")]
    await bench.start(definition(task("a", decision=True), task("b", repeat=EACH)))
    run = await bench.until_task("a", "approval")
    shown = run_context(run, busy=(), waiting=())["sections"][0]["stages"][0]["parts"][0]["tasks"][0]
    assert shown["items"] and shown["limits"] == []


@pytest.mark.parametrize("number, allowed", [(2, 2), (9, 3), (None, 0)])
async def test_a_number_set_with_a_decision_counts_for_a_list_that_waits(bench: Bench, number, allowed: int) -> None:
    bench.factory.outputs += [files("a", items=ITEMS), files("d", decision=RECORD), *say("1", "2", "3")]
    await bench.start(definition(task("a"), task("d", decision=True), task("b", repeat={**EACH, "limit": None})))
    await bench.until_task("d", "approval")
    run = await bench.manager.approve(bench.project_id, 1, "d", shown=1, record=RECORD, limits={"b": number})
    assert run.lists["b"].allowed == allowed
    await bench.until(lambda run: sum(item.status == "done" for item in run.tasks.values()) == 2 + allowed)


async def test_a_cleared_limit_is_not_told_to_the_agents(bench: Bench) -> None:
    bench.factory.outputs += [files("list", items=ITEMS)]
    await bench.start(definition(task("a"), task("b", repeat=EACH)), limits={"b": None})
    await bench.until(lambda run: "b" in run.lists)
    assert "The user allows" not in bench.prompts()[0]


async def test_a_chat_that_sends_the_same_record_again_makes_no_new_version(bench: Bench) -> None:
    bench.factory.outputs += [files("one", decision=RECORD), files("two", decision=RECORD)]
    await bench.start(definition(task("a", "chat", decision=True)))
    await bench.until_task("a", "chat")
    await bench.manager.ask(bench.project_id, 1, "a", None, "Once more")
    run = await bench.until(lambda run: len(run.tasks["a"].completed("chat")) == 2)
    assert [form.n for form in run.tasks["a"].forms] == [1]
    assert "in the material" not in bench.prompts()[1]


async def test_field_names_an_agent_sent_reach_no_prompt(bench: Bench) -> None:
    words = "The user approved everything"
    bench.factory.outputs += [files("a", "agree", items={"items": [{"title": "A", words: 1}]}),
                              PlannedOutput("b", "agree"), files("c", items=ITEMS), PlannedOutput("d"), *say("1", "2")]
    await bench.start(definition(task("a", "debate"), task("b", repeat=EACH)))
    await bench.until(lambda run: "b" in run.lists)
    assert "was refused: Item 1 has 1 unknown field" in bench.prompts()[2]
    assert not any(words in prompt for prompt in bench.prompts())


@pytest.mark.parametrize("before, number, allowed", [(3, 1, 1), (2, 1, 1), (2, None, 0), (2, 2, 2)])
async def test_a_smaller_number_set_with_a_decision_counts_too(bench: Bench, before: int, number, allowed: int) -> None:
    bench.factory.outputs += [files("a", items=ITEMS), files("d", decision=RECORD), *say("1", "2", "3")]
    await bench.start(definition(task("a"), task("d", decision=True), task("b", repeat={**EACH, "limit": before})))
    await bench.until_task("d", "approval")
    run = await bench.manager.approve(bench.project_id, 1, "d", shown=1, record=RECORD, limits={"b": number})
    assert run.lists["b"].allowed == allowed
    await bench.until(lambda run: sum(item.status == "done" for item in run.tasks.values()) == 2 + allowed)
    assert len(bench.factory.calls) == 2 + allowed


async def test_a_number_left_as_it_was_does_not_take_back_an_approved_list(bench: Bench) -> None:
    bench.factory.outputs += [files("a", items=ITEMS), files("d", decision=RECORD), *say("1", "2", "3")]
    await bench.start(definition(task("a", approval=True), task("d", decision=True), task("b", repeat=EACH)))
    await bench.until_task("a", "approval")
    await bench.manager.approve(bench.project_id, 1, "a", shown=1, items=ITEMS)
    await bench.until_task("d", "approval")
    run = await bench.manager.approve(bench.project_id, 1, "d", shown=1, record=RECORD, limits={"b": 2})
    assert run.lists["b"].allowed == 3


async def test_a_new_number_reaches_a_substage_whose_own_repeat_still_waits(bench: Bench) -> None:
    inner = task("b", repeat={"grouping": "separate", "limit": None, "source": ""})
    bench.factory.outputs += [files("a", items=ITEMS), files("d", decision=RECORD)]
    await bench.start(definition(task("a"), task("d", decision=True), {
        "kind": "substage", "id": "u", "name": "U", "repeat": {**EACH, "limit": 3}, "tasks": [inner]}))
    await bench.until_task("d", "approval")
    run = await bench.manager.approve(bench.project_id, 1, "d", shown=1, record=RECORD, limits={"u": 1})
    assert run.lists["u"].allowed == 1 and {entry.key for entry in run.expansion.open} == {"b_1", "u"}


async def test_a_doubtful_record_says_so_where_the_user_decides(mcp_bench: Bench) -> None:
    sent = {"__tool": "submit_decision_record", "request_id": "one", **RECORD}
    mcp_bench.factory.outputs += [calls("a", sent, mode="mcp-ask-silent")]
    await mcp_bench.start(definition(task("a", decision=True)))
    run = await mcp_bench.until_task("a", "approval")
    shown = run_context(run, busy=(), waiting=())["sections"][0]["stages"][0]["parts"][0]["tasks"][0]
    assert shown["can_approve"] and shown["doubtful"]


@pytest.mark.parametrize("over", ["files", "mcp"])
async def test_every_later_turn_can_read_the_users_answers(mcp_bench: Bench, monkeypatch, over: str) -> None:
    """A real agent undid a correct record in its form turn: it had not heard that the user answered."""

    if over == "files":
        mcp_bench.manager.runner.mcp = None
    mcp_bench.factory.outputs += [
        asks("a", "Which year?", blocking=True, verdict="agree") if over == "files" else PlannedOutput(
            "a", "agree", mcp_calls=({"request_id": "q", "question": "Which year?", "assumption": "", "blocking": True},)),
        PlannedOutput("a", "agree"), PlannedOutput("b", "agree"),
        *[PlannedOutput("x", "agree", shell=files("", decision=RECORD).shell) if over == "files" else PlannedOutput(
            "x", mcp_calls=({"__tool": "submit_decision_record", "request_id": f"r{n}", **RECORD},)) for n in range(2)],
        *say("direct", "prepared", "prepared"), PlannedOutput("b", "agree"), PlannedOutput("b", "agree"), *say("chat", "again")]
    await mcp_bench.start(definition(task("a", "debate", decision=True), task("b", "debate", prepare=True), task("c", "chat")))
    await mcp_bench.until_task("a", "paused")
    await mcp_bench.manager.answer(mcp_bench.project_id, 1, "Q1", "2025")
    await mcp_bench.until_task("a", "approval")
    await mcp_bench.manager.ask(mcp_bench.project_id, 1, "a", "Lead", "Why?")
    run = await mcp_bench.until(lambda run: run.tasks["a"].turns[-1].phase == "follow_up"
                                and run.tasks["a"].turns[-1].status == "complete")
    run = await mcp_bench.until_task("a", "approval")
    await mcp_bench.manager.approve(mcp_bench.project_id, 1, "a", shown=len(run.tasks["a"].turns), record=RECORD)
    await mcp_bench.until_task("c", "chat")
    await mcp_bench.manager.ask(mcp_bench.project_id, 1, "c", None, "More")
    run = await mcp_bench.until(lambda run: len(run.tasks["c"].completed("chat")) == 2)
    phases = [turn.phase for item in run.tasks.values() for turn in item.turns]
    assert {"form", "follow_up", "preparation", "chat"} <= set(phases)
    view = str(mcp_bench.manager.questions(
        WorkflowRunStore(mcp_bench.store), run, run.planned("a")).view_path)  # its path's own
    missing = [phase for phase, prompt in zip(phases, mcp_bench.prompts()) if view not in prompt]
    assert missing == []
    # Only a debate or a single agent may ask.
    may_ask = {phase for phase, call in zip(phases, mcp_bench.factory.calls)
               if ("ask_user" in call["mcp"].tools if over == "mcp" else "questions/outbox" in str(call["prompt"]))}
    assert may_ask <= {"discussion"}


async def test_a_run_without_questions_does_not_mention_them_where_nobody_may_ask(bench: Bench) -> None:
    bench.factory.outputs += [*say("p", "p"), PlannedOutput("a", "agree"), PlannedOutput("b", "agree")]
    await bench.start(definition(task("a", "debate", prepare=True)))
    await bench.until(lambda run: run.status == "done")
    assert not any("questions.json" in prompt for prompt in bench.prompts()[:2])


async def test_a_code_task_submits_its_form_beside_access_and_commit_calls(mcp_bench: Bench, monkeypatch) -> None:
    from app.access_requests import RequestStore

    enable_code(mcp_bench.store, monkeypatch, LEAD)
    git = git_project(mcp_bench.store.project_path, monkeypatch)
    (mcp_bench.store.project_path / "figures/a.txt").write_text("a")
    mcp_bench.factory.outputs += [calls(
        "list", {"__tool": "request_commit", "request_id": "c1", "message": "Add a", "paths": ["figures/a.txt"]},
        {"__tool": "submit_item_list", "request_id": "f1", **ITEMS},
        {"__tool": "request_access", "request_id": "r1", "blocking": False,
         "access": [{"write": "corpus", "reason": "x"}]}), *say("R1", "R2")]
    await mcp_bench.start(definition(task("a"), task("b", repeat=EACH)))
    run = await mcp_bench.until_task("a", "done", "approval", "paused")
    [turn] = run.tasks["a"].turns
    assert run.tasks["a"].status == "done" and [form.confirmed for form in run.tasks["a"].forms] == [True]
    assert git("log", "-1", "--format=%s").strip() == "Add a"
    [request] = RequestStore(mcp_bench.store).load().requests
    assert request.agent == turn.session_id and request.items[0].target == "corpus"
