"""Who may act when code execution is involved (review round 1, 2026-11-25).

One place for the rule "only this machine, when an agent with code execution is
involved"; a research-only project keeps its LAN behaviour.
"""

from __future__ import annotations

from collections.abc import Iterable

from fastapi import Request

from app.code_execution import (
    agents_have_code_execution,
    code_execution_run_held,
    lan_code_execution_allowed,
    project_has_code_execution,
)
from app.models import AutoRunRecord
from app.security import is_loopback_client, require_code_execution_local
from app.storage import ProjectStore
from app.workflow_runs import WorkflowRun


def code_execution_allowed_here(request: Request) -> bool:
    """The one decision: this machine, or an allowed LAN client while the global
    opt-in is on (R1-LAN-OPTIN, read at request time). Configuration (flags,
    switch, environment, roots, lists, the opt-in itself) stays loopback-only."""

    if is_loopback_client(request):
        return True
    # Read once per request: every control on a page asks (review round 2).
    cached = getattr(request.state, "lan_code_execution", None)
    if cached is None:
        cached = lan_code_execution_allowed(request.app.state.settings.home)
        request.state.lan_code_execution = cached
    return cached


def code_local_only(request: Request, flagged: bool) -> bool:
    """A code-execution control this client may not use: shown disabled (U1)."""

    return bool(flagged) and not code_execution_allowed_here(request)


def _require(request: Request, involved: bool) -> None:
    require_code_execution_local(request, involved and not code_execution_allowed_here(request))


def require_local_for_agents(request: Request, store: ProjectStore, session_ids: Iterable[str]) -> None:
    _require(request, agents_have_code_execution(store, session_ids))


def require_local_for_run(request: Request, store: ProjectStore, record: AutoRunRecord) -> None:
    require_local_for_agents(request, store, (item.session_id for item in record.participants))


def require_local_for_holds(request: Request, store: ProjectStore) -> None:
    """Before all notes are deleted. This machine may always do it, so it needs no run to be readable."""

    if not code_execution_allowed_here(request):
        _require(request, code_execution_run_held(store))


def require_local_for_workflow(request: Request, store: ProjectStore, run: WorkflowRun) -> None:
    """Every action that starts or steers a turn of the run: all its agents count (R7)."""

    require_local_for_agents(request, store, {
        *(agent.session_id for agent in run.agents.values()),
        *(session_id for task in run.tasks.values() for session_id in task.sessions.values()),
    })


def require_local_for_project(request: Request, store: ProjectStore) -> None:
    _require(request, project_has_code_execution(store))
