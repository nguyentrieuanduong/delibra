"""Who may act when code execution is involved (review round 1, 2026-11-25).

One place for the rule "only this machine, when an agent with code execution is
involved"; a research-only project keeps its LAN behaviour.
"""

from __future__ import annotations

from collections.abc import Iterable

from fastapi import Request

from app.code_execution import agents_have_code_execution, project_has_code_execution
from app.models import AutoRunRecord
from app.security import require_code_execution_local
from app.storage import ProjectStore


def require_local_for_agents(request: Request, store: ProjectStore, session_ids: Iterable[str]) -> None:
    require_code_execution_local(request, agents_have_code_execution(store, session_ids))


def require_local_for_run(request: Request, store: ProjectStore, record: AutoRunRecord) -> None:
    require_local_for_agents(request, store, (item.session_id for item in record.participants))


def require_local_for_project(request: Request, store: ProjectStore) -> None:
    require_code_execution_local(request, project_has_code_execution(store))
