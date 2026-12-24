"""Returns, branches and the comparison in a running workflow (D2, D6, D9, D10, D12, R4, R5, R9, C9)."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import re

import pytest

from app.config import save_workflow_pools
from app.storage import ConflictError, StorageError
from app.workflow_runs import WorkflowRunStore, list_state, place_state, waiting_approvals, work_state
from app.workflows import Workflow
from tests.test_auto import PlannedOutput, mcp_service  # noqa: F401  (a fixture)
from tests.test_workflow_manager import Bench, _full_disk, bench, definition, say, task  # noqa: F401  (a fixture)
from tests.test_workflow_requests import EACH, RECORD, asks, files, mcp_bench  # noqa: F401  (a fixture)
from tests.test_workflow_runs import definition as stages

pytestmark = pytest.mark.asyncio


def review(outcome: str = "proceed", *paths: int, **more) -> dict:
    return {"outcome": outcome, "summary": "S", "paths": [
        {"path": number, "accept": True, "assessment": "OK"} for number in paths or (1,)], **more}


def back(*tasks: str, paths: tuple[int, ...] = (1,)) -> dict:
    return review("return", *paths, tasks=list(tasks), question="RECHECK THIS")


def new(*tasks: str, paths: tuple[int, ...] = (1,), name: str = "Other") -> dict:
    return review("branch", *paths, tasks=list(tasks), question="WHAT IF?", name=name)


def study(**evaluate) -> Workflow:
    return definition(task("a"), task("e", compare=True, **evaluate), task("d"))


def on_page(bench: Bench, *names: str) -> dict[str, str]:  # noqa: F811
    """Tasks to go back to or branch on, as the page shows them now."""

    run = bench.manager.get(bench.project_id, 1)
    return {name: work_state(run, name) for name in names}


def statuses(run) -> dict[str, tuple[str, int]]:
    return {name: (item.status, item.attempt) for name, item in run.tasks.items()}


async def test_the_agents_send_work_back_and_then_go_on(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [*say("OLD"), files("gap", review=back("a")), *say("NEW"), files("fine", review=review()),
                              *say("DRAFT")]
    await bench.start(study())
    run = await bench.until(lambda run: run.status == "done")

    assert statuses(run) == {"a": ("done", 2), "e": ("done", 2), "d": ("done", 1)}
    assert (run.paths[0].returns, run.review.accepted, run.review.by) == (1, [1], "agents")
    assert "RECHECK THIS" not in bench.prompts()[2] and b"RECHECK THIS" in bench.factory.calls[2]["material"]
    assert b"OLD" in bench.factory.calls[2]["material"]
    assert b"NEW" in bench.factory.calls[4]["material"] and b"OLD" not in bench.factory.calls[4]["material"]
    assert [(item.id, item.attempt) for item in run.history] == [("a", 1), ("e", 1)]
    assert WorkflowRunStore(bench.store).load(1).history[1].forms[0].content["outcome"] == "return"


async def test_a_debate_settles_its_review_before_anything_moves(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [*say("A"), files("x", "agree", review=back("a")), files("y", "agree", review=review()),
                              PlannedOutput("agreed"), *say("DRAFT")]
    await bench.start(definition(task("a"), task("e", "debate", compare=True), task("d")))
    run = await bench.until(lambda run: run.status == "done")
    assert [turn.phase for turn in run.tasks["e"].turns] == ["discussion", "discussion", "form"]
    assert run.paths[0].returns == 0


async def test_a_fourth_return_waits_for_the_user_also_after_a_restart(bench: Bench) -> None:  # noqa: F811
    for _ in range(4):
        bench.factory.outputs += [*say("A"), files("gap", review=back("a"))]
    await bench.start(study())
    run = await bench.until_task("e", "approval")
    assert run.paths[0].returns == 3 and "already gone back 3 times" in run.tasks["e"].reason
    await bench.manager.pause(bench.project_id, 1)
    await bench.until_free()
    bench.manager.recover(bench.store)
    saved = bench.manager.get(bench.project_id, 1)
    assert (saved.paths[0].returns, saved.tasks["e"].status) == (3, "approval")

    with pytest.raises(ConflictError, match="gone back 3 times"):
        await bench.manager.go_back(bench.project_id, 1, on_page(bench, "a"), "again", returns=2)
    bench.factory.outputs += [*say("A"), files("fine", review=review()), *say("D")]
    await bench.manager.resume(bench.project_id, 1, local=True)
    await bench.manager.follow_review(bench.project_id, 1, "e", shown=1, attempt=4)
    run = await bench.until(lambda run: run.status == "done")
    assert run.paths[0].returns == 4


async def test_agents_branch_within_the_allowance_and_ask_beyond_it(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [*say("A"), files("x", review=new("a")), *say("A2"),
                              files("y", review=new("2__a", paths=(1, 2), name="Third"))]
    await bench.start(study(), auto_branches=1)
    run = await bench.until_task("e", "approval")
    assert [(path.n, path.parent, path.by) for path in run.paths] == [(1, None, "user"), (2, 1, "agents")]
    assert "used all 1" in run.tasks["e"].reason
    assert (WorkflowRunStore(bench.store).folder(run) / "plans" / "path-2-plan-1.json").is_file()

    bench.factory.outputs += say("DRAFT 1", "DRAFT 2")
    with pytest.raises(StorageError, match="at least one open path"):
        await bench.manager.approve(bench.project_id, 1, "e", shown=1, attempt=2)
    await bench.manager.approve(bench.project_id, 1, "e", shown=1, attempt=2, accepted=[1, 2], report="separate")
    run = await bench.until(lambda run: run.status == "done")
    assert {"1__d", "2__d"} <= set(run.tasks) and run.review.by == "user"
    drafts = [call["material"] for call in bench.factory.calls[-2:]]
    assert b"A2" in drafts[1] and b"A2" not in drafts[0]


async def test_without_permission_the_user_creates_the_proposed_branch(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [*say("A"), files("x", review=new("a"))]
    await bench.start(study())
    run = await bench.until_task("e", "approval")
    assert run.tasks["e"].reason == "The agents propose a new branch" and len(run.paths) == 1
    bench.factory.outputs += [*say("A2"), files("ok", review=review("proceed", 1, 2)), *say("JOINT")]
    with pytest.raises(ConflictError, match="newer reply"):
        await bench.manager.follow_review(bench.project_id, 1, "e", shown=0)
    await bench.manager.follow_review(bench.project_id, 1, "e", shown=1)
    run = await bench.until(lambda run: run.status == "done")
    assert run.path(2).by == "user" and set(run.tasks) == {"a", "2__a", "e", "d"}


async def test_correcting_a_stops_what_uses_it_and_leaves_the_rest_running(bench: Bench) -> None:  # noqa: F811
    """R5's check: A and B are independent and both feed C. C is running on the old A."""

    save_workflow_pools(bench.home, 1, 1)  # one after the other, so that a_1 takes the first output
    bench.factory.outputs += [PlannedOutput("A1", delay=0.4), PlannedOutput("B1", delay=1.2), PlannedOutput("X", sleep=True)]
    each = {"grouping": "separate", "limit": None, "source": ""}
    await bench.start(definition({"kind": "substage", "id": "u", "name": "U", "repeat": each,
                                  "tasks": [task("a"), task("c")]}, task("z")))
    await bench.manager.write_list(bench.project_id, 1, "u", {"items": [{"title": "One"}, {"title": "Two"}]})
    await bench.until(lambda run: "a_1" in run.tasks and run.tasks["a_1"].active())
    save_workflow_pools(bench.home, 4, 4)
    bench.manager.pool.recheck()
    run = await bench.until(lambda run: run.tasks["c_1"].active()
                            and run.tasks["a_2"].status == "running")
    old = run.tasks["c_1"]
    bench.factory.outputs += say("A2", "R", "R", "END")
    await bench.manager.go_back(bench.project_id, 1, on_page(bench, "a_1"), "again", returns=0)
    assert run.tasks["a_2"].attempt == 1 and run.tasks["a_2"].status == "running"
    run = await bench.until(lambda run: run.status == "done")

    assert statuses(run) == {"a_1": ("done", 2), "c_1": ("done", 2), "a_2": ("done", 1), "c_2": ("done", 1),
                             "z": ("done", 1)}
    assert old in run.history and [turn.status for turn in old.turns] == ["cancelled"]


async def test_a_late_result_is_kept_and_moves_nothing(bench: Bench, monkeypatch) -> None:  # noqa: F811
    """The turn ends by itself before the stop reaches it."""

    bench.factory.outputs += [PlannedOutput("A1"), replace(files("late", review=review()), delay=0.4), *say("A2")]
    await bench.start(study())
    run = await bench.until(lambda run: run.tasks["e"].active())

    async def no_stop(*_args) -> None:
        return None

    monkeypatch.setattr(bench.manager, "_cancel_turns", no_stop)
    late = run.tasks["e"]
    bench.factory.outputs += [files("fine", review=review()), *say("D")]
    await bench.manager.go_back(bench.project_id, 1, on_page(bench, "a"), "again", returns=0)
    run = await bench.until(lambda run: run.status == "done")
    assert late.turns[0].status == "complete" and late in run.history and late.status != "done"
    assert run.tasks["e"].attempt == 2 and b"A2" in bench.factory.calls[-1]["material"]


async def test_a_manual_branch_during_the_draft_reopens_the_comparison(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [*say("A"), files("ok", review=review()), PlannedOutput("D", sleep=True)]
    await bench.start(study())
    await bench.until(lambda run: run.tasks["d"].active())
    bench.factory.outputs += [*say("A2"), files("ok", review=review("proceed", 1, 2)), *say("FINAL")]
    run = await bench.manager.branch(bench.project_id, 1, on_page(bench, "a"), "Mine", "WHAT IF?")
    assert run.review is None and "e" not in {name for name, item in run.tasks.items() if item.status == "done"}
    run = await bench.until(lambda run: run.status == "done")
    assert [item.id for item in run.history if not item.origin] == ["e", "d"]
    assert "WHAT IF?" in bench.prompts()[3] and "you work on path 2" in bench.prompts()[3]


async def test_closing_a_failed_path_lets_the_comparison_start(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [*say("A"), PlannedOutput("E", sleep=True)]
    await bench.start(study())
    await bench.until(lambda run: run.tasks["e"].active())
    bench.factory.outputs += [PlannedOutput("x", provider_error=True), files("ok", review=review()), *say("D")]
    await bench.manager.branch(bench.project_id, 1, on_page(bench, "a"), "Mine", "x")
    run = await bench.until_task("2__a", "paused")
    assert run.tasks["e"].status == "pending"
    await bench.manager.close_path(bench.project_id, 1, 2, "no data")
    run = await bench.until(lambda run: run.status == "done")
    assert b"no data" in bench.factory.calls[-1]["material"]
    with pytest.raises(ConflictError, match="has ended"):
        await bench.manager.close_path(bench.project_id, 1, 1, "")


async def test_a_closed_path_takes_no_more_work(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [*say("A"), files("x", review=new("a"))]
    await bench.start(study())
    await bench.until_task("e", "approval")
    bench.factory.outputs += [PlannedOutput("A2", sleep=True), PlannedOutput("E", sleep=True)]
    await bench.manager.branch(bench.project_id, 1, on_page(bench, "a"), "Mine", "x")
    await bench.until(lambda run: run.tasks["2__a"].active())
    await bench.manager.close_path(bench.project_id, 1, 2, "")
    run = await bench.until(lambda run: run.tasks["e"].active())
    assert [turn.status for turn in run.tasks["2__a"].turns] == ["cancelled"]
    for action in (bench.manager.retry(bench.project_id, 1, "2__a"), bench.manager.note(bench.project_id, 1, "2__a", "x"),
                   bench.manager.go_back(bench.project_id, 1, on_page(bench, "2__a"), "x", returns=0)):
        with pytest.raises(ConflictError, match="path is closed"):
            await action


async def test_an_unfitting_or_missing_review_waits_for_the_user(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [*say("A"), files("x", review=back("nothing")), *say("no", "no", "no")]
    await bench.start(study())
    run = await bench.until_task("e", "paused")
    refusal = "1 of the named tasks is not in this run; use the ids under “Paths of this run” in the material"
    assert run.tasks["e"].turns[0].warnings == [f"review of the paths ignored: {refusal}"]
    assert run.tasks["e"].reason == (
        f"The agents submitted no review of the paths; the last one was refused: {refusal}")
    bench.factory.outputs += say("D")
    await bench.manager.approve(bench.project_id, 1, "e", shown=4, accepted=[1])
    await bench.until(lambda run: run.status == "done")


async def test_a_refused_review_correction_spends_no_return(mcp_bench: Bench) -> None:  # noqa: F811
    """The agent took its “return” back, but that call was refused, and later turns only write text (C8)."""

    call = {"__tool": "submit_path_review", "request_id": "r1"}
    mcp_bench.factory.outputs += [*say("A"), PlannedOutput("x", mcp_calls=({**call, **back("a")}, {**call, **review()})),
                                  *say(*"bcd")]
    await mcp_bench.start(study())
    run = await mcp_bench.until(lambda run: run.tasks["e"].pause == "form" or run.paths[0].returns)
    assert (run.paths[0].returns, run.tasks["a"].attempt, run.tasks["d"].status) == (0, 1, "pending")


async def test_an_approval_holds_the_agents_review_too(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [*say("A"), files("x", review=back("a"))]
    await bench.start(study(approval=True))
    run = await bench.until_task("e", "approval")
    assert (run.paths[0].returns, run.tasks["a"].attempt) == (0, 1)


async def test_the_user_goes_back_while_the_run_is_paused(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [*say("A"), PlannedOutput("E", delay=0.3, shell=files("x", review=review()).shell)]
    await bench.start(study())
    await bench.until(lambda run: run.tasks["e"].active())
    await bench.manager.pause(bench.project_id, 1)
    await bench.until_free()
    run = await bench.manager.go_back(bench.project_id, 1, on_page(bench, "a"), "again", returns=0)
    assert statuses(run)["a"] == ("pending", 2) and len(bench.factory.calls) == 2
    bench.factory.outputs += [*say("A2"), files("ok", review=review()), *say("D")]
    await bench.manager.resume(bench.project_id, 1, local=True)
    await bench.until(lambda run: run.status == "done")


# --- What the user saw, and what one path may change (Codex round 5) -------------------------------


async def test_a_page_that_shows_an_older_version_approves_nothing(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [*say("A"), files("E1", review=new("a")), *say("A2"),
                              files("E2", review=new("a", paths=(1, 2)))]
    await bench.start(study(approval=True))
    await bench.until_task("e", "approval")
    await bench.manager.branch(bench.project_id, 1, on_page(bench, "a"), "Mine", "x")
    run = await bench.until(lambda run: run.tasks["e"].attempt == 2 and run.tasks["e"].status == "approval")
    with pytest.raises(ConflictError, match="done again since"):
        await bench.manager.approve(bench.project_id, 1, "e", shown=1, accepted=[1])
    with pytest.raises(ConflictError, match="done again since"):
        await bench.manager.follow_review(bench.project_id, 1, "e", shown=1)
    assert run.review is None and len(run.paths) == 2
    bench.factory.outputs += say("D")
    await bench.manager.approve(bench.project_id, 1, "e", shown=1, attempt=2, accepted=[1])
    await bench.until(lambda run: run.status == "done")


async def test_a_stage_is_approved_as_it_was_shown(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += say("A", "A2", "END")
    await bench.start(stages({"id": "s1", "name": "S1", "approval": True, "items": [task("a")]},
                             {"id": "s2", "name": "S2", "items": [task("b")]}))
    run = await bench.until_task("a", "done")
    seen = place_state(run, "s1")
    await bench.manager.go_back(bench.project_id, 1, on_page(bench, "a"), "again", returns=0)
    run = await bench.until(lambda run: waiting_approvals(run) == ["s1"])
    with pytest.raises(ConflictError, match="has changed"):
        await bench.manager.approve_stage(bench.project_id, 1, "s1", shown=seen)
    await bench.manager.approve_stage(bench.project_id, 1, "s1", shown=place_state(run, "s1"))
    run = await bench.until(lambda run: run.status == "done")
    assert [item.tasks for item in run.approval_log] == [{"a": 2}]


async def test_more_items_are_allowed_only_for_the_list_that_was_shown(bench: Bench) -> None:  # noqa: F811
    one, two = ({"items": [{"title": title} for title in titles]} for titles in (("A", "B"), ("A", "C")))
    bench.factory.outputs += [files("first", items=one), *say("ran")]
    await bench.start(definition(task("a"), task("b", repeat={**EACH, "limit": 1}), task("c")))
    run = await bench.until(lambda run: "b_1" in run.tasks and run.tasks["b_1"].status == "done")
    seen = list_state(run, "b")
    bench.factory.outputs += [files("second", items=two), *say("ran")]
    await bench.manager.go_back(bench.project_id, 1, on_page(bench, "a"), "again", returns=0)
    run = await bench.until(lambda run: "b_1" in run.tasks and run.tasks["b_1"].status == "done")
    with pytest.raises(ConflictError, match="has changed"):
        await bench.manager.settle_extra(bench.project_id, 1, "b", shown=seen, allow=True)
    assert run.lists["b"].allowed == 1


async def test_a_path_is_shown_only_its_own_questions(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [asks("A", "ASKED BEFORE", blocking=False), files("x", review=new("a")),
                              asks("child", "CHILD ASKS", blocking=True), *say("B"),
                              files("y", review=review("proceed", 1, 2))]
    await bench.start(study(approval=True), auto_branches=1)
    await bench.until_task("e", "approval")
    await bench.manager.follow_review(bench.project_id, 1, "e", shown=1)
    await bench.until(lambda run: "2__a" in run.tasks and run.tasks["2__a"].pause == "question")
    await bench.manager.answer(bench.project_id, 1, "Q2", "BRANCH ONLY")
    run = await bench.until_task("e", "approval")
    bench.factory.outputs += [*say("A2"), files("z", review=review("proceed", 1, 2))]
    await bench.manager.go_back(bench.project_id, 1, on_page(bench, "a"), "again", returns=0)
    run = await bench.until(lambda run: run.tasks["e"].attempt == 3 and run.tasks["e"].status == "approval")

    def view(place: int) -> str:
        (found,) = [line for line in map(Path, re.findall(r"/\S*/questions\S*\.json", bench.prompts()[place]))]
        return found.read_text(encoding="utf-8")

    copy = bench.manager.questions(WorkflowRunStore(bench.store), run, run.planned("a")).refresh_view().data
    assert b"ASKED BEFORE" in copy and b"BRANCH ONLY" not in copy  # what an agent without access to the folder gets
    first, child, last = view(5), view(3), view(6)
    assert "ASKED BEFORE" in first and "CHILD ASKS" not in first and "BRANCH ONLY" not in first
    assert "ASKED BEFORE" in child and "BRANCH ONLY" in child  # the branch began from the first answer
    assert "BRANCH ONLY" in last and "ASKED BEFORE" in last  # the comparison reads all paths


async def test_stopping_at_a_decision_ends_only_its_path(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += say("ONE", "REPORT", "TWO")
    await bench.start(definition(task("a", "chat", decision=True), task("b", approval=True)))
    await bench.until_task("a", "chat")
    await bench.manager.branch(bench.project_id, 1, on_page(bench, "a"), "Second", "explore")  # from work under way
    run = await bench.until_task("2__a", "chat", "paused")
    assert run.tasks["2__a"].status == "chat", run.tasks["2__a"].reason
    await bench.manager.approve(bench.project_id, 1, "a", shown=1, choice="go")
    await bench.until_task("b", "approval")
    run = await bench.manager.approve(bench.project_id, 1, "2__a", shown=1, action="stop", choice="NO USE")
    assert (run.status, run.path(2).closed_at is not None, run.tasks["2__a"].decisions[0].action) == ("running", True, "stop")
    assert run.path(2).closed_reason == "Stopped by your decision: NO USE"
    await bench.manager.approve(bench.project_id, 1, "b", shown=1)
    await bench.until(lambda run: run.status == "done")


async def test_stopping_one_of_two_reports_leaves_the_other(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [*say("A"), files("ok", review=review()), PlannedOutput("D", sleep=True)]
    await bench.start(definition(task("a"), task("e", compare=True, approval=True), task("d", "chat", decision=True)))
    await bench.until_task("e", "approval")
    bench.factory.outputs[-1:] = [*say("A2"), files("ok", review=review("proceed", 1, 2)), *say("D1", "D2")]
    await bench.manager.branch(bench.project_id, 1, on_page(bench, "a"), "Second", "explore")
    await bench.until(lambda run: run.tasks["e"].attempt == 2 and run.tasks["e"].status == "approval")
    await bench.manager.approve(bench.project_id, 1, "e", shown=1, attempt=2, accepted=[1, 2], report="separate")
    await bench.until_task("1__d", "chat")
    await bench.until_task("2__d", "chat")
    run = await bench.manager.approve(bench.project_id, 1, "1__d", shown=1, action="stop", choice="no")
    assert (run.status, run.review.accepted, run.review.stopped, set(run.tasks)) == (
        "running", [1, 2], [1], {"a", "2__a", "e", "2__d"})
    assert run.history[-1].decisions[0].choice == "no"
    run = await bench.manager.approve(bench.project_id, 1, "2__d", shown=1, action="stop", choice="no")
    assert run.status == "stopped"


async def test_the_agents_branch_changes_nothing_when_it_fails(bench: Bench, monkeypatch) -> None:  # noqa: F811
    from app import workflow_branches

    real = workflow_branches.settle_versions

    def fails(run, *reason):
        if len(run.paths) > 1:
            raise ConflictError("NO ROOM")
        return real(run, *reason)

    monkeypatch.setattr(workflow_branches, "settle_versions", fails)
    bench.factory.outputs += [*say("A"), files("x", review=new("a"))]
    await bench.start(study(), auto_branches=1)
    run = await bench.until_task("e", "paused")
    assert (len(run.paths), run.tasks["e"].reason, run.review) == (1, "NO ROOM", None)
    assert len(WorkflowRunStore(bench.store).load(1).paths) == 1


# --- After Codex's second review of the plans ------------------------------------------------------


@pytest.mark.parametrize("write", ["keep_plan", "save"])
@pytest.mark.parametrize("how", ["user", "review", "agents"])
async def test_a_branch_that_cannot_be_saved_leaves_everything_as_it_was(  # noqa: F811
        bench: Bench, monkeypatch, write: str, how: str) -> None:
    """Also on the disk, and the work under way goes on; the same action then works."""

    bench.factory.outputs += [*say("A"), files("x", review=new("a")), PlannedOutput("CHILD", sleep=True)]
    await bench.start(study(approval=how != "agents"), auto_branches=1)
    real = getattr(WorkflowRunStore, write)

    def fails(self, run, *more):
        if len(run.paths) > 1:
            raise StorageError("disk full")
        return real(self, run, *more)

    monkeypatch.setattr(WorkflowRunStore, write, fails)
    run = await bench.until_task("e", "paused" if how == "agents" else "approval")
    before = run.to_dict()

    async def act() -> None:
        if how == "user":
            await bench.manager.branch(bench.project_id, 1, on_page(bench, "a"), "Mine", "x")
        elif how == "review":
            await bench.manager.follow_review(bench.project_id, 1, "e", shown=1)
        else:
            await bench.manager.retry(bench.project_id, 1, "e")

    if how == "agents":
        assert (run.tasks["e"].pause, run.tasks["e"].reason) == ("failed", "disk full")
    else:
        with pytest.raises(StorageError, match="disk full"):
            await act()
        assert run.to_dict() == before
    assert WorkflowRunStore(bench.store).load(1).to_dict() == before
    assert (len(run.paths), run.auto_branches) == (1, 1) and run.tasks["e"].forms
    monkeypatch.undo()
    await act()
    run = await bench.until(lambda run: "2__a" in run.tasks and run.tasks["2__a"].active())
    assert [path.by for path in run.paths] == ["user", "agents" if how == "agents" else "user"]
    assert (bench.store.root / "workflow-runs/run-1/plans/path-2-plan-1.json").is_file()


@pytest.mark.parametrize("wanted", ["return", "branch"])
async def test_a_stage_approval_comes_before_the_agents_review_is_followed(bench: Bench, wanted: str) -> None:  # noqa: F811
    bench.factory.outputs += [*say("A"), files("x", review=back("a") if wanted == "return" else new("a")), *say("AGAIN"),
                              files("y", review=review("proceed", *((1,) if wanted == "return" else (1, 2)))), *say("END")]
    await bench.start(stages({"id": "s1", "name": "S1", "items": [task("a")]},
                             {"id": "s2", "name": "S2", "approval": True, "items": [task("e", compare=True)]},
                             {"id": "s3", "name": "S3", "items": [task("d")]}), auto_branches=1)
    run = await bench.until_task("e", "approval")
    assert (run.paths[0].returns, len(run.paths), bench.factory.created) == (0, 1, 2)
    assert "needs your approval" in run.tasks["e"].reason
    await bench.manager.follow_review(bench.project_id, 1, "e", shown=1)
    run = await bench.until(lambda run: run.tasks["e"].attempt == 2 and waiting_approvals(run) == ["s2"])
    assert (run.paths[0].returns, len(run.paths)) == ((1, 1) if wanted == "return" else (0, 2))
    await bench.manager.approve_stage(bench.project_id, 1, "s2", shown=place_state(run, "s2"))
    await bench.until(lambda run: run.status == "done")


async def test_a_review_inside_a_stage_goes_on_before_the_stage_is_finished(bench: Bench) -> None:  # noqa: F811
    """The stage's approval is due only with its last task."""

    bench.factory.outputs += [*say("A"), files("x", review=back("a")), *say("AGAIN"), files("y", review=review()), *say("END")]
    await bench.start(stages({"id": "s1", "name": "S1", "items": [task("a")]},
                             {"id": "s2", "name": "S2", "approval": True, "items": [task("e", compare=True), task("d")]}))
    run = await bench.until(lambda run: waiting_approvals(run) == ["s2"])
    assert (run.paths[0].returns, run.tasks["d"].status) == (1, "done")


async def test_the_same_list_written_again_needs_a_new_permission(bench: Bench) -> None:  # noqa: F811
    items = {"items": [{"title": "A"}, {"title": "B"}]}
    bench.factory.outputs += [files("old evidence", items=items), *say("1"), files("new evidence", items=items), *say("2", "3")]
    await bench.start(definition(task("a"), task("b", repeat={**EACH, "limit": 1}), task("c")))
    run = await bench.until(lambda run: "b_1" in run.tasks and run.tasks["b_1"].status == "done")
    seen = list_state(run, "b")
    assert seen == list_state(WorkflowRunStore(bench.store).load(1), "b")  # the same after a restart
    await bench.manager.go_back(bench.project_id, 1, on_page(bench, "a"), "again", returns=0)
    run = await bench.until(lambda run: run.tasks["a"].attempt == 2 and "b_1" in run.tasks and run.tasks["b_1"].status == "done")
    with pytest.raises(ConflictError, match="has changed"):
        await bench.manager.settle_extra(bench.project_id, 1, "b", shown=seen, allow=True)
    assert run.lists["b"].allowed == 1


async def test_a_return_or_branch_is_only_for_the_work_that_was_shown(bench: Bench) -> None:  # noqa: F811
    one, two = ({"items": [{"title": title}]} for title in "AB")
    bench.factory.outputs += [files("1", items=one), *say("about A", "c"), files("2", items=two), *say("about B", "c")]
    await bench.start(definition(task("a"), task("b", repeat=EACH), task("c", approval=True)))
    await bench.until_task("c", "approval")
    old = on_page(bench, "b_1")
    await bench.manager.go_back(bench.project_id, 1, on_page(bench, "a"), "again", returns=0)
    run = await bench.until(lambda run: "b_1" in run.tasks and run.tasks["b_1"].about == ["B"] and run.tasks["c"].status == "approval")
    before = run.to_dict()
    for wrong in (old, {"b_1": ""}, {**on_page(bench, "b_1"), "gone": "x"}):
        with pytest.raises(ConflictError, match="has changed|has no task"):
            await bench.manager.go_back(bench.project_id, 1, wrong, "about A", returns=1)
        with pytest.raises(ConflictError, match="has changed|has no task"):
            await bench.manager.branch(bench.project_id, 1, wrong, "N", "about A")
    assert run.to_dict() == before
    run = await bench.manager.go_back(bench.project_id, 1, on_page(bench, "b_1"), "about B", returns=1)
    assert run.paths[0].returns == 2


async def test_a_branch_keeps_the_answers_it_began_with(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [asks("A", "ONE?", blocking=False), asks("B", "TWO?", blocking=False), *say("c", "child c", "third c")]
    await bench.start(definition(task("a"), task("b"), task("c", approval=True)))
    await bench.until_task("c", "approval")
    await bench.manager.answer(bench.project_id, 1, "Q1", "BEFORE")
    await bench.manager.branch(bench.project_id, 1, on_page(bench, "c"), "Child", "x")
    await bench.until_task("2__c", "approval")
    await bench.manager.answer(bench.project_id, 1, "Q1", "AFTER")
    await bench.manager.answer(bench.project_id, 1, "Q2", "AFTER")
    await bench.manager.branch(bench.project_id, 1, on_page(bench, "2__c"), "Child of the child", "x")
    await bench.until_task("3__c", "approval")

    files_, run = WorkflowRunStore(bench.store), WorkflowRunStore(bench.store).load(1)
    parent, child, third = (bench.manager.questions(files_, run, run.planned(name)).refresh_view().data
                            for name in ("c", "2__c", "3__c"))
    assert b"AFTER" in parent and b"BEFORE" not in parent
    for view in (child, third):
        assert b"BEFORE" in view and b"TWO?" in view and b"AFTER" not in view


async def test_a_review_is_followed_only_after_its_question_is_answered(bench: Bench) -> None:  # noqa: F811
    asking = replace(files("review", review=new("a")), outbox=asks("", "SURE?", blocking=True).outbox)
    bench.factory.outputs += [*say("one"), asking]
    await bench.start(definition(task("a"), task("e", compare=True)))
    run = await bench.until_task("e", "paused")
    with pytest.raises(ConflictError, match="Answer or dismiss Q1 first"):
        await bench.manager.follow_review(bench.project_id, 1, "e", shown=1)
    assert len(run.paths) == 1


async def test_both_paths_own_decisions_are_compared(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [files("choice", decision=RECORD), *say("one", "two"),
                              files("review", review=review("proceed", 1, 2))]
    await bench.start(definition(task("a", decision=True), task("b"), task("e", compare=True, approval=True)))
    await bench.until_task("a", "approval")
    await bench.manager.branch(bench.project_id, 1, on_page(bench, "b"), "Other", "x")
    for name, words in (("a", "FIRST"), ("2__a", "SECOND")):
        await bench.manager.approve(bench.project_id, 1, name, shown=1, choice=f"{words} CHOICE",
                                    record={**RECORD, "objection": f"{words} OBJECTION"})
    await bench.until_task("e", "approval")
    material, prompt = bench.factory.calls[-1]["material"], bench.prompts()[-1]
    assert re.search(rb"Path 1: Decision record.*?FIRST OBJECTION", material, re.S)
    assert re.search(rb"Path 2: Decision record.*?SECOND OBJECTION", material, re.S)
    assert "on path 1 the user decided:\nFIRST CHOICE" in prompt and "on path 2 the user decided:\nSECOND CHOICE" in prompt


async def test_one_decision_that_two_paths_share_is_shown_once(bench: Bench) -> None:  # noqa: F811
    bench.factory.outputs += [files("choice", decision=RECORD), *say("one", "two"),
                              files("review", review=review("proceed", 1, 2))]
    await bench.start(definition(task("a", decision=True), task("b", approval=True), task("e", compare=True, approval=True)))
    await bench.until_task("a", "approval")
    await bench.manager.approve(bench.project_id, 1, "a", shown=1, choice="ONE CHOICE", record=RECORD)
    await bench.until_task("b", "approval")
    await bench.manager.branch(bench.project_id, 1, on_page(bench, "b"), "Other", "x")
    await bench.until_task("2__b", "approval")
    await bench.manager.approve(bench.project_id, 1, "b", shown=1)
    await bench.manager.approve(bench.project_id, 1, "2__b", shown=1, attempt=2)
    await bench.until_task("e", "approval")
    assert bench.prompts()[-1].count("ONE CHOICE") == 1
    assert bench.factory.calls[-1]["material"].count(b"Decision record of") == 1


PATHS = {
    "return": lambda bench: bench.manager.go_back(bench.project_id, 1, on_page(bench, "a"), "AGAIN", returns=0),
    "branch": lambda bench: bench.manager.branch(bench.project_id, 1, on_page(bench, "b"), "Third", "WHY"),
    "close": lambda bench: bench.manager.close_path(bench.project_id, 1, 2, "no"),
}


@pytest.mark.parametrize("name", PATHS)
async def test_a_change_of_the_paths_is_saved_or_undone(bench: Bench, monkeypatch, name: str) -> None:  # noqa: F811
    bench.factory.outputs += say("A", "B", "child b", *"cdefg")
    await bench.start(definition(task("a"), task("b", approval=True)))
    await bench.until_task("b", "approval")
    await bench.manager.branch(bench.project_id, 1, on_page(bench, "b"), "Other", "WHAT IF")
    await bench.until_task("2__b", "approval")
    before = deepcopy(bench.manager.get(bench.project_id, 1).to_dict())
    with monkeypatch.context() as full:
        _full_disk(full)
        with pytest.raises(StorageError, match="No space left"):
            await PATHS[name](bench)
    assert bench.manager.get(bench.project_id, 1).to_dict() == before
    await PATHS[name](bench)
    assert WorkflowRunStore(bench.store).load(1).to_dict() != before


@pytest.mark.parametrize("text", ["AFTER CLOSING", None])
async def test_a_question_of_a_closed_path_can_only_be_read(bench: Bench, text) -> None:  # noqa: F811
    bench.factory.outputs += [asks("A", "Before?", blocking=False), *say("b", "child b")]
    await bench.start(definition(task("a"), task("b", approval=True)))
    await bench.until_task("b", "approval")
    await bench.manager.branch(bench.project_id, 1, on_page(bench, "b"), "Other", "WHAT IF")
    await bench.until_task("2__b", "approval")
    await bench.manager.close_path(bench.project_id, 1, 1, "")
    store = WorkflowRunStore(bench.store)
    kept = {file.name: file.read_bytes() for file in store.folder(store.load(1)).glob("questions*.json")}
    assert len(kept) >= 3
    with pytest.raises(ConflictError, match="closed; it can only be read"):
        await bench.manager.answer(bench.project_id, 1, "Q1", text)
    assert {name: (store.folder(store.load(1)) / name).read_bytes() for name in kept} == kept
