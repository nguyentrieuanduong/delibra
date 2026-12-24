"""What a project's workflow pages show, built from the saved workflows and runs."""

from __future__ import annotations

from collections.abc import Collection
from hashlib import sha256
from pathlib import Path
from typing import Any

from app.models import SessionConfig
from app.questions import Question
from app.storage import NotFoundError, ProjectStore
from app.views import round_dom_id
from app.workflow_library import WorkflowLibrary
from app.workflow_forms import FORMS, OPTION_TEXTS, RECORD_TEXTS
from app.workflow_runs import (
    TaskRun, TurnRef, WorkflowRun, WorkflowRunStore, can_review, current_form, doubtful, form_settled, interrupted,
    needed_forms, result_turns, upstream, visible_forms, waiting_approvals, writer_pending,
)
from app.workflows import (
    MAX_ITEMS, Instance, SubStage, Task, Workflow, built_in_workflows, fed_repeat, most_turns, plan, repeated_items,
    used_roles,
)

RUN_LABELS = {"running": "Running", "pausing": "Pausing after the current turns", "paused": "Paused",
              "done": "Finished", "stopped": "Ended"}
TASK_LABELS = {"pending": "Not started", "running": "Working", "chat": "Waiting for you",
               "approval": "Waiting for your approval", "paused": "Paused", "done": "Done"}
REPEAT_LABELS = {"separate": "once per item", "adaptive": "once per group of items"}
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
        "repeats": repeats, "max_items": MAX_ITEMS,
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

    fed = fed_repeat(run.workflow, item.task.id)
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
    fed = fed_repeat(run.workflow, item.task.id)
    groups = {entry.task.id: entry.group for entry in plan(run.workflow)}
    return [{"id": entry.id, "name": entry.name, "value": run.limit(entry)}
            for entry, _substage in repeated_items(run.workflow) if entry.repeat is not None
            and (fed is None or entry.id != fed[0].id)
            and groups[entry.tasks[0].id if isinstance(entry, SubStage) else entry.id] > item.group]


def _task(run: WorkflowRun, item: Instance, busy: Collection[str], waiting: Collection[str],
          questions: Collection[Question]) -> dict[str, Any]:
    task: TaskRun = run.tasks[item.id]
    mode, open_run = item.task.mode, run.status not in ("done", "stopped")
    idle = task.id not in busy
    limit = task.status == "paused" and task.pause == "limit"
    form = task.status == "paused" and task.pause == "form"
    live = run.status == "running"
    results = result_turns(run, task.id) if task.status in ("approval", "done", "chat") or limit or form else []
    turns = [_turn(run, turn, results) for turn in task.turns]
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
        "record": _record(run, item), "items": _items(run, item), "limits": _limits(run, item),
        "versions": [version for kind in needed_forms(run, item) for version in visible_forms(run, task.id, kind)],
        "questions": [entry for entry in questions if entry.asked_by in task.sessions.values()],
        "review_early": task.status == "paused" and not limit and not form,
        "status": status, "state": task.status, "reason": task.reason, "message_error": task.message_error,
        # Its own field per text and agent: a page keeps what is typed in a field it already shows.
        "unsent": task.unsent if task.message_error else None, "unsent_role": task.unsent_role,
        "unsent_key": _field_key(task),
        "cycles": f"{min(task.cycle, task.max_cycles)} of {task.max_cycles}" if mode == "debate" else None,
        "turns": turns, "turn_count": len(task.turns), "decision": task.decisions[-1] if task.decisions else None,
        "notes": [note for note in run.notes if note.task_id == task.id],
        "can_note": open_run and task.status != "done",
        "can_stop": not idle and run.status in ("running", "pausing"),
        "can_retry": open_run and idle and task.status == "paused" and not limit and not task.blocked_by,
        "can_add_cycles": open_run and idle and mode == "debate" and task.outcome is not None and task.status != "done",
        "can_approve": open_run and idle and can_review(run, task.id),
        "doubtful": any(doubtful(run, task.id, kind) for kind in needed_forms(run, item)),
        "asks_decision": item.task.decision, "blocked_by": task.blocked_by,
        "can_chat": live and idle and mode == "chat" and task.status in ("chat", "paused"),
        "can_ask": live and idle and mode == "debate" and task.status in ("paused", "approval"),
    }


def _open_repeats(run: WorkflowRun) -> list[dict[str, Any]]:
    """Repeats that need the user: a list to write, or items beyond the limit."""

    found: dict[str, dict[str, Any]] = {}
    for entry in run.expansion.open:
        assert entry.item.repeat is not None
        known = run.lists.get(entry.key)
        found.setdefault(entry.key, {
            "key": entry.key, "stage": entry.stage.id, "name": entry.item.name, "lane": entry.lane, "list": known,
            "grouping": entry.item.repeat.grouping, "agents_write": writer_pending(run, entry), "rows": [],
            "waiting": known.items[known.allowed:] if known is not None else ()})
    return list(found.values())


def _proposals(run: WorkflowRun) -> list[dict[str, Any]]:
    tasks = {task.id: task for stage in run.workflow.stages for entry in stage.items
             for task in ([entry, *entry.tasks] if isinstance(entry, SubStage) else [entry])}
    inside = {task.id: entry for stage in run.workflow.stages for entry in stage.items
              if isinstance(entry, SubStage) and entry.repeat is not None for task in entry.tasks}

    def note(change: dict[str, Any]) -> str:
        """What the user would not see from the change itself."""

        if change["action"] == "add" and (each := inside.get(change["after"])) is not None:
            known = run.lists.get(each.id)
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

    shown = []
    for proposal in run.proposals:
        if proposal.status != "pending":
            continue
        shown.append({"id": proposal.id, "role": proposal.role, "reason": proposal.reason,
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
    stages = []
    for stage in run.workflow.stages:
        parts: list[dict[str, Any]] = []
        for item in (entry for entry in run.expansion.tasks if entry.stage.id == stage.id):
            place = item.substage
            key = None if place is None else place.id if item.lane is None else f"{place.id}_{item.lane}"
            if not parts or parts[-1]["id"] != key:
                parts.append({"id": key, "name": place.name if place else None,
                              "item": item.parts[0].item if item.lane is not None else None,
                              "waiting": key in approvals, "tasks": []})
            parts[-1]["tasks"].append(_task(run, item, busy, waiting, questions))
        stages.append({"id": stage.id, "name": stage.name, "waiting": stage.id in approvals, "parts": parts,
                       "repeats": [entry for entry in repeats if entry["stage"] == stage.id]})
    done = sum(task.status == "done" for task in run.tasks.values())
    progress = f"{done} of {len(run.tasks)} tasks done{'; more follow from a list' if repeats else ''}"
    return {"run": run, "progress": progress, "run_status": RUN_LABELS[run.status], "stages": stages,
            "proposals": _proposals(run), "record_texts": RECORD_TEXTS, "option_texts": OPTION_TEXTS,
            "form_titles": {kind: form.title for kind, form in FORMS.items()}, "limits_max": MAX_ITEMS,
            "active": run.status in ("running", "pausing"), "open": run.status not in ("done", "stopped")}


def turn_of(run: WorkflowRun, session_id: str, round_n: int) -> TurnRef:
    for task in run.tasks.values():
        for turn in task.turns:
            if (turn.session_id, turn.round_n) == (session_id, round_n):
                return turn
    raise NotFoundError("turn not found")
