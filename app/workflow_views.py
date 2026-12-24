"""What a project's workflow pages show, built from the saved workflows and runs."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from hashlib import sha256
from pathlib import Path
from typing import Any

from app.models import SessionConfig
from app.questions import Question
from app.storage import NotFoundError, ProjectStore
from app.views import round_dom_id
from app.workflow_library import WorkflowLibrary
from app.workflow_forms import FORMS, OPTION_TEXTS, RECORD_TEXTS
from app.workflow_paths import MAX_RETURNS, RunPath, prefix
from app.workflow_prompts import corrected, path_state
from app.workflow_runs import (
    TaskRun, TurnRef, WorkflowRun, WorkflowRunStore, attempt_turns, can_review, closed_paths, closed_sessions, current_form, doubtful,
    form_settled, interrupted, list_state, needed_forms, place_state, result_turns, upstream, visible_forms,
    waiting_approvals, work_key, work_state, writer_pending,
)
from app.workflows import (
    MAX_ITEMS, Instance, SubStage, Task, Workflow, built_in_workflows, comparison, fed_repeat, most_turns, plan,
    repeated_items,
    used_roles,
)

RUN_LABELS = {"running": "Running", "pausing": "Pausing after the current turns", "paused": "Paused",
              "done": "Finished", "stopped": "Ended"}
TASK_LABELS = {"pending": "Not started", "running": "Working", "chat": "Waiting for you",
               "approval": "Waiting for your approval", "paused": "Paused", "done": "Done"}
REPEAT_LABELS = {"separate": "once per item", "adaptive": "once per group of items"}
PATH_LABELS = {"active": "in progress", "paused": "paused", "failed": "failed", "closed": "closed", "done": "done"}
MODE_LABELS = {"chat": "Chat", "single": "Single agent", "debate": "Debate"}


def alone_agents(store: ProjectStore, sessions: Collection[SessionConfig], access) -> list[str]:
    """Agents whose turns run alone because Delibra cannot limit what they write (R7)."""

    return [item.name for item in sessions if access(store, item) == "alone"]


def start_context(home: Path, store: ProjectStore, workflow_id: str | None) -> dict[str, Any]:
    library = WorkflowLibrary(home)
    choices = [*built_in_workflows(), *library.saved()[0]]
    chosen = next((item for item in choices if item.id == workflow_id), choices[0])
    runs, broken = WorkflowRunStore(store).list()
    active = store.active_workflow_run_id()
    for run in runs:
        if run.id != active:
            interrupted(run, "")
    repeats = [{"id": item.id, "name": item.name, "limit": item.repeat.limit, "label": REPEAT_LABELS[item.repeat.grouping],
                "more": most_turns(chosen, {item.id: 2}) - most_turns(chosen, {item.id: 1})}
               for item, _substage in repeated_items(chosen) if item.repeat is not None]
    return {
        "repeats": repeats, "max_items": MAX_ITEMS, "compares": comparison(chosen) is not None,
        "choices": choices, "chosen": chosen, "roles": used_roles(chosen), "most_turns": most_turns(chosen),
        "tasks": [{"name": item.task.name, "stage": item.stage.name, "mode": MODE_LABELS[item.task.mode],
                   "roles": item.roles} for item in plan(chosen)],
        "agents": sorted(store.list_sessions(), key=lambda item: item.name.casefold()),
        "runs": [{"number": run.number, "name": run.workflow.name, "status": RUN_LABELS[run.status],
                  "topic": run.topic, "created_at": run.created_at} for run in runs],
        "broken_runs": broken,
    }


def _turn(run: WorkflowRun, turn: TurnRef, results: list[TurnRef]) -> dict[str, Any]:
    label = {"preparation": "Preparation", "single": "Result", "chat": "Reply",
             "follow_up": "Direct answer", "form": "Settling the form"}.get(turn.phase, f"Cycle {turn.cycle}")
    return {
        "session_id": turn.session_id, "round_n": turn.round_n, "role": turn.role, "label": label,
        "status": turn.status, "agrees": turn.verdict == "agree", "question": turn.question, "warnings": turn.warnings,
        "result": turn in results, "dom_id": round_dom_id(turn.session_id, turn.round_n),
    }


def _field_key(task: TaskRun) -> str | None:
    if not task.unsent or not task.message_error:
        return None
    return sha256(f"{task.unsent_role}\n{task.unsent}".encode()).hexdigest()[:8]


def _record(run: WorkflowRun, item: Instance) -> dict[str, Any] | None:
    """The decision record to edit, or what the user saved, beside the agents' own version (D13)."""

    task = run.tasks[item.id]
    if not item.task.decision:
        return None
    version, decision = current_form(run, item.id, "decision"), task.decisions[-1] if task.decisions else None
    return {
        "version": version, "settled": form_settled(run, item.id, "decision") and task.outcome == "converged",
        "content": decision.record if decision else version.content if version else {},
        "edited": bool(decision and version and decision.record not in (None, version.content)),
    }


def _items(run: WorkflowRun, item: Instance) -> dict[str, Any] | None:
    """The list this task writes for a later repeat."""

    fed = fed_repeat(run.plan_of(item), item.task.id)
    if fed is None or fed[0].repeat is None:
        return None
    version = current_form(run, item.id, "items")
    return {"version": version, "settled": form_settled(run, item.id, "items"), "repeat": fed[0].name,
            "grouping": fed[0].repeat.grouping, "rows": version.content["items"] if version else []}


def _limits(run: WorkflowRun, item: Instance) -> list[dict[str, Any]]:
    """The repeats after a decision, whose number of runs the user sets with it (D3). Not the one whose
    list this task writes: what the user saves there runs in full."""

    if not item.task.decision:
        return []
    workflow, start = run.plan_of(item), prefix(item.path, item.shared)
    fed, shared = fed_repeat(workflow, item.task.id), comparison(workflow)
    # What follows the comparison belongs to all paths: a branch's own number would not reach it.
    last = shared.group if shared is not None and item.path > 1 and not item.shared else float("inf")
    groups = {entry.task.id: entry.group for entry in plan(workflow)}
    return [{"id": entry.id, "name": entry.name, "value": run.limit(entry, start)}
            for entry, _substage in repeated_items(workflow) if entry.repeat is not None
            and (fed is None or entry.id != fed[0].id)
            and item.group < groups[entry.tasks[0].id if isinstance(entry, SubStage) else entry.id] < last]


def _review(run: WorkflowRun, item: Instance) -> dict[str, Any] | None:
    """The comparison: what it covered, what the agents ask for, and the paths to accept (R4)."""

    if not item.task.compare:
        return None
    task, version = run.tasks[item.id], current_form(run, item.id, "review")
    content = version.content if version else {}
    wanted = {entry["path"] for entry in content.get("paths", []) if entry["accept"]} or set(item.sources)
    names = {entry.id: entry for entry in run.expansion.tasks}
    covered: dict[int, list[str]] = {}
    for name, attempt in (task.inputs or {}).items():
        if (entry := names.get(name)) is not None:
            covered.setdefault(entry.path, []).append(_named(entry) + (f" (version {attempt})" if attempt > 1 else ""))
    return {"version": version, "content": content, "settled": form_settled(run, item.id, "review"),
            "covered": covered, "choices": [
                {"n": path.n, "name": path.name, "accept": path.n in wanted} for path in run.paths if path.n in item.sources],
            "tasks": [_named(names[name]) for name in content.get("tasks", []) if name in names],
            "path": names[content["tasks"][0]].path if content.get("tasks") and content["tasks"][0] in names else None,
            "choice": run.review}


def _named(item: Instance) -> str:
    return item.task.name + "".join(f": {part.item.title}" for part in item.parts)


def _earlier(run: WorkflowRun, task: TaskRun, item: Instance | None) -> dict[str, Any]:
    """One replaced attempt, to read."""

    results = attempt_turns(item, task) if item is not None else []
    return {"id": f"{task.id}-v{task.attempt}", "name": task.name, "attempt": task.attempt, "reason": task.replaced,
            "at": task.replaced_at, "copied": _copied(run, task), "choice": task.review, "decision": task.decisions[-1] if task.decisions else None,
            "turns": [_turn(run, turn, results) for turn in _own_turns(task)]}


def _asked(questions: Collection[Question], attempts: Collection[TaskRun]) -> list[Question]:
    """What these attempts asked. Agents still read it after the work was replaced, so the user can still answer."""

    sessions = {session_id for task in attempts for session_id in task.sessions.values()}
    return [entry for entry in questions if entry.asked_by in sessions]


def _copied(run: WorkflowRun, task: TaskRun) -> dict[str, Any] | None:
    """Where the result this one was copied from is shown now: at its task, or among its earlier versions."""

    if not task.origin:
        return None
    name, attempt = task.origin
    current = name in run.tasks and run.tasks[name].attempt == attempt
    return {"attempt": attempt, "anchor": f"task-{name}" if current else f"earlier-{name}-v{attempt}"}


def _own_turns(task: TaskRun) -> list[TurnRef]:
    """A result copied to a branch is shown where it was made; here only what came after."""

    return [turn for turn in task.turns if not task.origin or turn.session_id in task.sessions.values()]


def _task(run: WorkflowRun, item: Instance, busy: Collection[str], waiting: Collection[str],
          questions: Collection[Question], history: Mapping[tuple[str, ...], list[TaskRun]]) -> dict[str, Any]:
    task: TaskRun = run.tasks[item.id]
    work = work_key(task.id, task.about)
    mode, open_run = item.task.mode, run.status not in ("done", "stopped") and not run.is_closed(item)
    idle = task.id not in busy
    limit = task.status == "paused" and task.pause == "limit"
    form = task.status == "paused" and task.pause == "form"
    live = run.status == "running" and open_run
    results = result_turns(run, task.id) if task.status in ("approval", "done", "chat") or limit or form else []
    turns = [_turn(run, turn, results) for turn in _own_turns(task)]
    status = TASK_LABELS[task.status]
    if any(session_id in waiting for session_id in task.sessions.values()):
        status = "Waiting for a free turn"
    elif not idle:
        status = "Working"
    elif task.status == "running" and run.status == "paused":
        status = "Continues when you resume"
    return {
        "id": task.id, "name": item.task.name, "parts": item.parts, "mode": MODE_LABELS[mode], "is_debate": mode == "debate",
        "instructions": item.task.instructions, "roles": item.roles, "roles_from": item.roles_from,
        "agents": [{"role": role, "agent": run.agents[role]} for role in item.roles],
        "inputs": list(dict.fromkeys(entry.task.name for entry in upstream(run, task.id))),
        "review": _review(run, item), "attempt": task.attempt, "revision": run.revision_of(item), "focus": task.focus, "open": open_run,
        "copied": _copied(run, task),
        "earlier": [_earlier(run, old, item) for old in history.get(work, [])],
        "record": _record(run, item), "items": _items(run, item), "limits": _limits(run, item),
        "versions": [version for kind in needed_forms(run, item) for version in visible_forms(run, task.id, kind)],
        "questions": _asked(questions, [*history.get(work, []), task]),
        "review_early": task.status == "paused" and not limit and not form,
        "status": status, "state": task.status, "reason": task.reason, "message_error": task.message_error,
        # Its own field per text and agent: a page keeps what is typed in a field it already shows.
        "unsent": task.unsent if task.message_error else None, "unsent_role": task.unsent_role,
        "unsent_key": _field_key(task),
        "cycles": f"{min(task.cycle, task.max_cycles)} of {task.max_cycles}" if mode == "debate" else None,
        "turns": turns, "turn_count": len(task.turns), "decision": task.decisions[-1] if task.decisions else None,
        "notes": [note for note in run.notes if work_key(note.task_id, note.about) == work],
        "can_note": open_run and task.status != "done",
        "can_stop": not idle and run.status in ("running", "pausing"),
        "can_retry": open_run and idle and task.status == "paused" and not limit and not task.blocked_by,
        "can_add_cycles": open_run and idle and mode == "debate" and task.outcome is not None and task.status != "done",
        "can_approve": open_run and idle and can_review(run, task.id),
        "doubtful": any(doubtful(run, task.id, kind) for kind in needed_forms(run, item)),
        "asks_decision": item.task.decision, "blocked_by": task.blocked_by, "stops": _stops(run, item),
        "can_follow": open_run and idle and item.task.compare and can_review(run, task.id)
        and (current := current_form(run, task.id, "review")) is not None and current.content["outcome"] != "proceed",
        "can_chat": live and idle and mode == "chat" and task.status in ("chat", "paused"),
        "can_ask": live and idle and mode == "debate" and task.status in ("paused", "approval"),
    }


def _stops(run: WorkflowRun, item: Instance) -> str:
    """What the decision to stop ends: only this path or report while others are open."""

    if item.shared:
        others = run.review is not None and item.path and len(run.review.accepted) - len(run.review.stopped) > 1
        return "this report" if others else "the workflow"
    return "this path" if len(run.paths) - len(closed_paths(run)) > 1 else "the workflow"


def _open_repeats(run: WorkflowRun) -> list[dict[str, Any]]:
    """Repeats that need the user: a list to write, or items beyond the limit."""

    found: dict[str, dict[str, Any]] = {}
    for entry in run.expansion.open:
        if run.is_closed(entry):
            continue
        assert entry.item.repeat is not None
        known = run.lists.get(entry.key)
        found.setdefault(entry.key, {
            "key": entry.key, "lane_of": (entry.path, entry.shared), "stage": entry.stage.id, "name": entry.item.name, "lane": entry.lane, "list": known,
            "grouping": entry.item.repeat.grouping, "agents_write": writer_pending(run, entry), "rows": [],
            "shown": list_state(run, entry.key) if known is not None else "",
            "waiting": known.items[known.allowed:] if known is not None else ()})
    return list(found.values())


def _proposals(run: WorkflowRun) -> list[dict[str, Any]]:
    shown = []
    for proposal in run.proposals:
        if proposal.status != "pending":
            continue
        workflow, start = run.path(proposal.path).workflow or run.workflow, prefix(proposal.path, False)
        tasks = {task.id: task for stage in workflow.stages for entry in stage.items
                 for task in ([entry, *entry.tasks] if isinstance(entry, SubStage) else [entry])}
        inside = {task.id: entry for stage in workflow.stages for entry in stage.items
                  if isinstance(entry, SubStage) and entry.repeat is not None for task in entry.tasks}

        def note(change: dict[str, Any]) -> str:
            """What the user would not see from the change itself."""

            if change["action"] == "add" and (each := inside.get(change["after"])) is not None:
                known = run.lists.get(start + each.id)
                runs = min(known.allowed, len(known.items)) if known is not None else 0
                count = f": {runs} run{'' if runs == 1 else 's'} now" if runs else ""
                return f"Runs once per item of “{each.name}”{count}."
            task = tasks.get(change.get("task", ""))
            if change["action"] == "remove" and isinstance(task, Task):
                if task.decision:
                    return "Your decision in it goes with it."
                if task.approval:
                    return "Your approval of its result goes with it."
            return ""

        shown.append({"id": proposal.id, "path": proposal.path if len(run.paths) > 1 else None,
                      "role": proposal.role, "reason": proposal.reason,
                      "changes": [{**change, "note": note(change), "mode": MODE_LABELS.get(change.get("mode", ""), ""),
                                   # An archive's change may name a task its plan does not have.
                                   "target": getattr(tasks.get(place), "name", place),
                                   "before": getattr(tasks.get(change.get("task", "")), "instructions", "")}
                                  for change in proposal.changes for place in [change.get("after") or change["task"]]]})
    return shown


def run_context(run: WorkflowRun, *, busy: Collection[str], waiting: Collection[str],
                questions: Collection[Question] = ()) -> dict[str, Any]:
    """`busy`: tasks with work under way; `waiting`: sessions whose turn waits for a slot."""

    approvals, repeats = waiting_approvals(run), _open_repeats(run)
    history: dict[tuple[str, ...], list[TaskRun]] = {}
    for old in (task for task in run.history if task.turns):  # others are kept for their question only
        history.setdefault(work_key(old.id, old.about), []).append(old)

    def tasks_of(item: Instance) -> dict[str, Any]:
        return _task(run, item, busy, waiting, questions, history)

    lanes = [(path.n, False) for path in run.paths] + [(0, True)]
    if run.review is not None and run.review.report == "separate":
        lanes += [(number, True) for number in run.review.accepted]
    sections = []
    for number, shared in lanes:
        stages = _stages(run, number, shared, approvals, repeats, tasks_of)
        if stages or not shared:
            sections.append({"path": _path(run, run.path(number)) if not shared else None, "report_of": number if shared else 0,
                             "number": number, "shared": shared, "stages": stages})
    shown = {work_key(task.id, task.about) for task in run.tasks.values()}
    open_run, shut = run.status not in ("done", "stopped"), closed_sessions(run)
    done = sum(task.status == "done" for task in run.tasks.values())
    return {"run": run, "progress": f"{done} of {len(run.tasks)} tasks done" + ("; more follow from a list" if repeats else ""),
            "run_status": RUN_LABELS[run.status], "sections": sections, "many_paths": len(run.paths) > 1,
            "dropped": [_earlier(run, task, None) | {"questions": _asked(questions, [task]),
                                                      "open": open_run and shut.isdisjoint(task.sessions.values())}
                for work, tasks in history.items() if work not in shown for task in tasks],
            "max_returns": MAX_RETURNS, "agent_branches": sum(path.by == "agents" for path in run.paths),
            "proposals": _proposals(run), "record_texts": RECORD_TEXTS, "option_texts": OPTION_TEXTS, "form_titles": {
                kind: form.title for kind, form in FORMS.items()}, "limits_max": MAX_ITEMS,
            "active": run.status in ("running", "pausing"), "open": open_run}


def _path(run: WorkflowRun, path: RunPath) -> dict[str, Any]:
    state, names = path_state(run, path), {item.id: item for item in run.expansion.tasks}
    return {"n": path.n, "name": path.name, "question": path.question, "parent": path.parent, "by": path.by,
            "state": PATH_LABELS[state], "closed": path.closed_at is not None, "closed_reason": path.closed_reason,
            "returns": path.returns, "corrected": [_named(names[name]) for name in corrected(run, path)]}


def change_context(run: WorkflowRun, number: int) -> dict[str, Any]:
    """The page to go back, branch or close: one path, or 0 for the work shared by all of them."""

    path = run.path(number) if number else None
    mine = [item for item in run.expansion.tasks if (item.shared if number == 0 else item.path == number and not item.shared)]

    def named(item: Instance) -> str:
        return _named(item) + (f" (report on path {item.path})" if item.shared and item.path else "")

    def by_stage(items: list[Instance]) -> list[dict[str, Any]]:
        stages: dict[str, dict[str, Any]] = {}
        for item in items:
            stages.setdefault(item.stage.id, {"name": item.stage.name, "tasks": []})["tasks"].append(
                {"id": item.id, "shown": work_state(run, item.id), "name": named(item), "status": TASK_LABELS[run.tasks[item.id].status]})
        return list(stages.values())

    return {"run": run, "path": _path(run, path) if path else None, "number": number,
            "back": by_stage([item for item in mine if run.tasks[item.id].status == "done"]),
            "anew": by_stage(mine if path else []),
            "returns": path.returns if path else run.returns, "max_returns": MAX_RETURNS,
            "can_close": path is not None and sum(item.closed_at is None for item in run.paths) > 1}


def _stages(run: WorkflowRun, number: int, shared: bool, approvals: Collection[str], repeats: list[dict[str, Any]],
            tasks_of) -> list[dict[str, Any]]:
    """One path's stages, or the shared ones, with what is in them."""

    start, stages = prefix(number, shared), []
    workflow = run.workflow if shared else run.path(number).workflow or run.workflow
    for place_number, stage in enumerate(workflow.stages, start=1):
        parts: list[dict[str, Any]] = []
        for item in (entry for entry in run.expansion.tasks
                     if entry.stage.id == stage.id and (entry.path, entry.shared) == (number, shared)):
            place = item.substage
            key = None if place is None else start + (place.id if item.lane is None else f"{place.id}_{item.lane}")
            if not parts or parts[-1]["id"] != key:
                parts.append({"id": key, "name": place.name if place else None,
                              "item": item.parts[0].item if item.lane is not None else None,
                              "tasks": [], **_waiting(run, key, approvals)})
            parts[-1]["tasks"].append(tasks_of(item))
        lists = [entry for entry in repeats if entry["stage"] == stage.id and entry["lane_of"] == (number, shared)]
        if parts or lists:
            stages.append({"id": start + stage.id, "number": place_number, "name": stage.name,
                           **_waiting(run, start + stage.id, approvals), "parts": parts, "repeats": lists})
    return stages


def _waiting(run: WorkflowRun, place_id: str | None, approvals: Collection[str]) -> dict[str, Any]:
    if place_id is None or place_id not in approvals:
        return {"waiting": False}
    return {"waiting": True, "shown": place_state(run, place_id), "earlier_approval": next(
        (entry.at for entry in reversed(run.approval_log) if entry.id == place_id), None)}


def turn_of(run: WorkflowRun, session_id: str, round_n: int) -> TurnRef:
    for task in [*run.tasks.values(), *run.history]:
        for turn in task.turns:
            if (turn.session_id, turn.round_n) == (session_id, round_n):
                return turn
    raise NotFoundError("turn not found")
