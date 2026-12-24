"""Going back, branching, closing a path and settling the comparison (D2, D6, D9, D10, R4, R5, R9).

Every function changes the record in memory at once, without awaiting, and returns the task records
it replaced; the caller stops their turns and saves. Each checks everything before it changes
anything.
"""

from __future__ import annotations

from collections.abc import Sequence
from copy import copy
from dataclasses import replace
from typing import Any

from app.storage import ConflictError, StorageError, utc_now
from app.workflow_forms import FormError
from app.workflow_paths import MAX_RETURNS, REPORTS, Review, RunPath, prefix
from app.workflow_runs import (
    BRANCHED, CHANGED, Focus, TaskRun, WorkflowRun, about, closed_paths, drop_approvals, key_fed_by, log_approval,
    unchanged_on_failure, versions,
)
from app.workflows import Instance, comparison, plan, repeated_items


def settle_versions(run: WorkflowRun, reason: str = CHANGED) -> list[TaskRun]:
    """Replace every task built on a result that is no longer current, directly or through another
    (R5). Work that did not use it stays as it is."""

    replaced: list[TaskRun] = []
    while True:
        known = len(run.history)
        run.match_tasks(reason)
        replaced += run.history[known:]
        shape = run.expansion
        for item in shape.tasks:  # inputs come before the tasks that use them
            task = run.tasks[item.id]
            if task.status != "pending" and task.inputs != versions(run, item.id):
                # A question it had not answered yet goes to the next attempt (R5).
                focus = None if task.status in ("approval", "done") else task.focus
                replaced.append(_replace(run, item, reason, focus))
                if run.expansion is not shape:
                    break
        else:
            break
    done = {place.id for place in run.expansion.places
            if not place.open and all(run.tasks[item.id].status == "done" for item in place.tasks)}
    drop_approvals(run, [key for key in run.approvals if key not in done])
    return replaced


def _replace(run: WorkflowRun, item: Instance, reason: str, focus: Focus | None = None) -> TaskRun:
    old = run.tasks[item.id]
    run.retire(old, reason)
    run.tasks[item.id] = TaskRun(item.id, item.task.max_cycles, attempt=old.attempt + 1, focus=focus, name=item.task.name,
                                 about=about(item))
    if item.task.compare:
        old.review, run.review = run.review, None  # what was chosen, and by whom, stays with what it was based on
    if (key := key_fed_by(run, item)) is not None and run.lists.pop(key, None) is not None:
        wanted = {name for name, _group in run.expansion.keys}  # lists inside the runs of that list go too
        run.lists = {name: found for name, found in run.lists.items() if name in wanted}
    return old


def _chosen(run: WorkflowRun, task_ids: Sequence[str]) -> list[Instance]:
    """The named tasks: at least one, on one open path, in one stage."""

    known = {item.id: item for item in run.expansion.tasks}
    if not task_ids:
        raise ConflictError("Choose at least one task")
    if unknown := [name for name in task_ids if name not in known]:
        raise ConflictError(f"This run has no task {unknown[0]}")
    items = [item for name, item in known.items() if name in set(task_ids)]
    if len({(item.path, item.shared) for item in items}) > 1:
        raise ConflictError("Choose tasks of one path only")
    if len({item.stage.id for item in items}) > 1:
        raise ConflictError("Choose tasks of one stage only")
    if run.is_closed(items[0]):
        raise ConflictError("This path is closed")
    return items


def returns_of(run: WorkflowRun, item: Instance) -> int:
    """The comparison and the reports, also separate ones, have a count of their own."""

    return run.returns if item.shared else run.path(item.path).returns


def go_back(run: WorkflowRun, task_ids: Sequence[str], question: str, by: str) -> list[TaskRun]:
    """Do finished tasks again on the same path. However many reopen, it is one return (R9)."""

    items = _chosen(run, task_ids)
    if waiting := [item for item in items if run.tasks[item.id].status != "done"]:
        raise ConflictError(f"“{waiting[0].task.name}” is not finished, so there is nothing to go back to")
    if items[0].shared:
        run.returns += 1
    else:
        run.path(items[0].path).returns += 1
    replaced = [_replace(run, item, "Done again with a new question", Focus(question, by)) for item in items]
    return replaced + settle_versions(run)


def split(run: WorkflowRun, task_ids: Sequence[str], name: str, question: str, by: str) -> tuple[RunPath, list[TaskRun]]:
    """A new path from the current state of another. It keeps the finished work up to now (D12) and
    does the named tasks anew; the path it came from does not change."""

    with unchanged_on_failure(run):
        return _split(run, task_ids, name, question, by)


def _split(run: WorkflowRun, task_ids: Sequence[str], name: str, question: str, by: str) -> tuple[RunPath, list[TaskRun]]:
    items = _chosen(run, task_ids)
    if items[0].shared:
        raise ConflictError("Choose work done before the paths are compared")
    parent = run.path(items[0].path)
    mine = [item for item in run.expansion.tasks if item.path == parent.n and not item.shared]
    source = parent.workflow or run.workflow
    old, number = prefix(parent.n, False), max(path.n for path in run.paths) + 1
    new = prefix(number, False)

    def moved(key: str) -> str:
        return new + key.removeprefix(old)

    child = RunPath(number, name, utc_now(), question, parent.n, by, source,
                    run.revision if parent.n == 1 else parent.revision, parent.returns)
    found = comparison(source)
    inside = {name for item in plan(source) if found is None or item.group < found.group
              for name in (item.task.id, item.substage.id if item.substage is not None else "")}
    run.lists |= {moved(key): value for key, value in run.lists.items()
                  if key.startswith(old) and ("__" in key) == bool(old)
                  and key.removeprefix(old).partition("_")[0] in inside}
    # As they are now, also when there is none: what the user later allows one path is not for the other.
    run.limits |= {new + item.id: run.limit(item, old) for item, _substage in repeated_items(source) if item.id in inside}
    approvals = {moved(place.id): run.approvals[place.id] for place in run.expansion.places
                 if place.path == parent.n and not place.shared and place.id in run.approvals}
    run.paths.append(child)
    run.match_tasks()
    copied = [item for item in mine if run.tasks[item.id].status in ("done", "approval")]
    for item in copied:
        task = copy(run.tasks[item.id])
        task.turns = [turn for turn in task.turns if turn.status != "running"]
        task.forms, task.decisions, task.blocked_by = [*task.forms], [*task.decisions], [*task.blocked_by]
        # New sessions for new turns: the parent goes on in its own.
        task.id, task.origin, task.attempt, task.sessions = moved(item.id), list(task.version), 1, {}
        task.focus = task.message_error = task.unsent = task.unsent_role = None
        run.tasks[task.id] = task
    for item in copied:
        run.tasks[moved(item.id)].inputs = versions(run, moved(item.id))
    run.approvals |= approvals
    replaced = settle_versions(run)
    for item in items:
        again = next((entry for entry in run.expansion.tasks if entry.id == moved(item.id)), None)
        if again is None:  # it came from a list that another of these tasks now writes again
            continue
        if run.tasks[again.id].status == "pending":
            run.tasks[again.id].focus = Focus(question, by)
        else:
            _replace(run, again, BRANCHED, Focus(question, by))
    settle_versions(run, BRANCHED)  # on the new path only: nothing else uses it yet
    for place_id, at in approvals.items():
        if place_id in run.approvals:
            log_approval(run, place_id, at)
    return child, replaced


def close(run: WorkflowRun, number: int, reason: str) -> list[TaskRun]:
    """Take a path out of the run. It stays readable, and no count goes down (R4)."""

    path = run.path(number)
    if path.closed_at is not None:
        raise ConflictError("This path is already closed")
    if len(run.paths) - len(closed_paths(run)) == 1:
        raise ConflictError("This is the last open path; end the run instead")
    path.closed_at, path.closed_reason = utc_now(), reason
    halted = [run.tasks[item.id] for item in run.expansion.tasks if item.path == number and not item.shared]
    for task in halted:
        if task.status == "running":
            task.status, task.reason, task.pause = "paused", "The path was closed", "stopped"
    for proposal in run.proposals:
        if proposal.status == "pending" and proposal.path == number:
            proposal.status, proposal.decided_at = "outdated", utc_now()
    return halted + settle_versions(run)


# --- The comparison ------------------------------------------------------------------------------


def check_review(run: WorkflowRun, content: dict[str, Any]) -> None:
    """Whether a review fits the run as it is now, or FormError."""

    still_open = {path.n for path in run.paths} - closed_paths(run)
    if {entry["path"] for entry in content["paths"]} != still_open:
        raise FormError(f"assess every open path exactly once: {', '.join(map(str, sorted(still_open)))}")
    if content["outcome"] == "proceed":
        return
    # Counted, not named: the reason goes into prompts and must not carry the agent's own words.
    if unknown := set(content["tasks"]) - set(run.tasks):
        raise FormError(f"{len(unknown)} of the named tasks {'is' if len(unknown) == 1 else 'are'} not in this run; use the "
                        "ids under “Paths of this run” in the material")
    try:
        items = _chosen(run, content["tasks"])
    except ConflictError as exc:
        raise FormError(str(exc)) from exc
    if items[0].shared:
        raise FormError("name tasks done before this comparison")
    if unfinished := [item for item in items if run.tasks[item.id].status != "done"]:
        raise FormError(f"{unfinished[0].id} is not finished")


def asks_user(run: WorkflowRun, content: dict[str, Any]) -> str | None:
    """Why the agents' review may not be followed without the user (D6, D10)."""

    if content["outcome"] == "return":
        path = run.path(run.planned(content["tasks"][0]).path)
        if path.returns >= MAX_RETURNS:
            return f"Path {path.n} has already gone back {path.returns} times. Decide whether it goes back again"
    if content["outcome"] == "branch":
        used = sum(path.by == "agents" for path in run.paths)
        if used >= run.auto_branches:
            return ("The agents propose a new branch" if not run.auto_branches else
                    f"The agents propose a new branch; they have used all {run.auto_branches} you allowed")
    return None


def approval_due(run: WorkflowRun, item: Instance) -> bool:
    """Whether this task is the last open one of a stage or sub-stage that needs the user's approval:
    then nothing may follow from it before (R2)."""

    return any(place.item.approval and place.id not in run.approvals and not place.open
               and item.id in {entry.id for entry in place.tasks}
               and all(run.tasks[entry.id].status == "done" for entry in place.tasks if entry.id != item.id)
               for place in run.expansion.places)


def accept(run: WorkflowRun, accepted: Sequence[int], report: str, by: str) -> None:
    """Go on to the report with these paths. The comparison itself is then done."""

    still_open = {path.n for path in run.paths} - closed_paths(run)
    chosen = sorted(set(accepted))
    if not chosen or not set(chosen) <= still_open:
        raise StorageError("Accept at least one open path")
    if report not in REPORTS:
        raise StorageError("Choose one report or separate reports")
    run.review = Review(chosen, report if len(chosen) > 1 else "joint", by, utc_now())
    run.match_tasks()


def stop_here(run: WorkflowRun, item: Instance, reason: str) -> list[TaskRun] | None:
    """The user's decision to stop, on this task's path or separate report only (D13). None: nothing
    else is open, so the run ends."""

    if item.path == 0:
        return None
    if not item.shared:
        return None if len(run.paths) - len(closed_paths(run)) == 1 else close(run, item.path, reason)
    assert run.review is not None
    if len(run.review.accepted) - len(run.review.stopped) == 1:
        return None
    run.review = replace(run.review, stopped=[*run.review.stopped, item.path])
    known = len(run.history)
    run.match_tasks(reason)
    return run.history[known:]


def follow(run: WorkflowRun, content: dict[str, Any], by: str) -> list[TaskRun]:
    """Carry out a review that sends work back or branches. The comparison then starts again."""

    if content["outcome"] == "return":
        return go_back(run, content["tasks"], content["question"], "agents")
    child, replaced = split(run, content["tasks"], content["name"], content["question"], "agents")
    child.by = by
    return replaced
