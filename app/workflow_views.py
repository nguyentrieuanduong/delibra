"""What a project's workflow pages show, built from the saved workflows and runs."""

from __future__ import annotations

from collections.abc import Collection
from hashlib import sha256
from pathlib import Path
from typing import Any

from app.models import SessionConfig
from app.storage import NotFoundError, ProjectStore
from app.views import round_dom_id
from app.workflow_library import WorkflowLibrary
from app.workflow_runs import (
    TaskRun, TurnRef, WorkflowRun, WorkflowRunStore, interrupted, result_turns, upstream, waiting_approvals,
)
from app.workflows import PlannedTask, Workflow, built_in_workflows, most_turns, plan, used_roles

RUN_LABELS = {"running": "Running", "pausing": "Pausing after the current turns", "paused": "Paused",
              "done": "Finished", "stopped": "Ended"}
TASK_LABELS = {"pending": "Not started", "running": "Working", "chat": "Waiting for you",
               "approval": "Waiting for your approval", "paused": "Paused", "done": "Done"}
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
    return {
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
             "follow_up": "Direct answer"}.get(turn.phase, f"Cycle {turn.cycle}")
    return {
        "session_id": turn.session_id, "round_n": turn.round_n, "role": turn.role, "label": label,
        "status": turn.status, "agrees": turn.verdict == "agree", "question": turn.question,
        "result": turn in results, "dom_id": round_dom_id(turn.session_id, turn.round_n),
    }


def _field_key(task: TaskRun) -> str | None:
    if not task.unsent or not task.message_error:
        return None
    return sha256(f"{task.unsent_role}\n{task.unsent}".encode()).hexdigest()[:8]


def _task(run: WorkflowRun, item: PlannedTask, busy: Collection[str], waiting: Collection[str]) -> dict[str, Any]:
    task: TaskRun = run.tasks[item.task.id]
    mode, open_run = item.task.mode, run.status not in ("done", "stopped")
    idle = task.id not in busy
    limit = task.status == "paused" and task.pause == "limit"
    live = run.status == "running"
    results = result_turns(run, task.id) if task.status in ("approval", "done", "chat") or limit else []
    turns = [_turn(run, turn, results) for turn in task.turns]
    status = TASK_LABELS[task.status]
    if any(session_id in waiting for session_id in task.sessions.values()):
        status = "Waiting for a free turn"
    elif not idle:
        status = "Working"
    elif task.status == "running" and run.status == "paused":
        status = "Continues when you resume"
    return {
        "id": task.id, "name": item.task.name, "mode": MODE_LABELS[mode], "is_debate": mode == "debate",
        "instructions": item.task.instructions, "roles": item.roles, "roles_from": item.roles_from,
        "agents": [{"role": role, "agent": run.agents[role]} for role in item.roles],
        "inputs": [entry.task.name for entry in upstream(run, task.id)],
        "status": status, "state": task.status, "reason": task.reason, "message_error": task.message_error,
        # Its own field per text and agent: a page keeps what is typed in a field it already shows.
        "unsent": task.unsent if task.message_error else None, "unsent_role": task.unsent_role,
        "unsent_key": _field_key(task),
        "cycles": f"{min(task.cycle, task.max_cycles)} of {task.max_cycles}" if mode == "debate" else None,
        "turns": turns, "turn_count": len(task.turns), "decision": task.decisions[-1] if task.decisions else None,
        "notes": [note for note in run.notes if note.task_id == task.id],
        "can_note": open_run and task.status != "done",
        "can_stop": not idle and run.status in ("running", "pausing"),
        "can_retry": open_run and idle and task.status == "paused" and not limit,
        "can_add_cycles": open_run and idle and mode == "debate" and task.outcome is not None and task.status != "done",
        "can_approve": open_run and idle and (
            task.status == "approval" or limit or (task.status == "chat" and bool(task.completed("chat")))),
        "asks_decision": item.task.decision,
        "can_chat": live and idle and mode == "chat" and task.status in ("chat", "paused"),
        "can_ask": live and idle and mode == "debate" and task.status in ("paused", "approval"),
    }


def run_context(run: WorkflowRun, *, busy: Collection[str], waiting: Collection[str]) -> dict[str, Any]:
    """`busy`: tasks with work under way; `waiting`: sessions whose turn waits for a slot."""

    approvals = waiting_approvals(run)
    stages = []
    for stage in run.workflow.stages:
        parts: list[dict[str, Any]] = []
        for item in (entry for entry in plan(run.workflow) if entry.stage.id == stage.id):
            place = item.substage
            if not parts or parts[-1]["id"] != (place.id if place else None):
                parts.append({"id": place.id if place else None, "name": place.name if place else None,
                              "waiting": place is not None and place.id in approvals, "tasks": []})
            parts[-1]["tasks"].append(_task(run, item, busy, waiting))
        stages.append({"id": stage.id, "name": stage.name, "waiting": stage.id in approvals, "parts": parts})
    done = sum(task.status == "done" for task in run.tasks.values())
    return {"run": run, "progress": f"{done} of {len(run.tasks)} tasks done", "run_status": RUN_LABELS[run.status],
            "stages": stages,
            "active": run.status in ("running", "pausing"), "open": run.status not in ("done", "stopped")}


def turn_of(run: WorkflowRun, session_id: str, round_n: int) -> TurnRef:
    for task in run.tasks.values():
        for turn in task.turns:
            if (turn.session_id, turn.round_n) == (session_id, round_n):
                return turn
    raise NotFoundError("turn not found")
