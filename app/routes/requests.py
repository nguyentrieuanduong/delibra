"""Access requests (P2): each item decided from this machine, then Continue.

Shown in three places: the Questions panel (every recent request), the Auto
status while a run is paused for one, and under the chat reply that made it.
Each place refreshes itself on `access-requests-changed`.
"""

from __future__ import annotations

import asyncio
from hashlib import sha256
from typing import Any, Literal

from fastapi import APIRouter, Form, Query, Request, Response
from fastapi.responses import HTMLResponse

from app.access_requests import (
    DECISIONS,
    OUTSIDE_SANDBOX_REASON,
    AccessItem,
    AccessRequest,
    RequestStore,
    CLEARED_CONTEXT,
    chat_continuation_prompt,
    grant_owners,
    sensitive_reason,
)
from app.auto import reconstruct_resume_cursor
from app.code_execution import RESUME_NEW_SANDBOX
from app.coding import CodingPolicy
from app.models import Project, SessionConfig
from app.project_routing import request_project
from app.prompts import load_prompts
from app.routes.auto import _status_response
from app.routes.runs import start_run_fragment
from app.security import CODING_ONLY_HERE, is_loopback_client, require_loopback_client
from app.urls import project_url
from app.storage import ConflictError, NotFoundError, ProjectStore, StorageError, validate_id

router = APIRouter()

APPROVE_HERE = "Only this machine can approve access."
DECIDE_FIRST = "Decide every item first."
NOT_PAUSED = "Auto is not paused for this request."
NOT_LATEST = "Only the agent's latest reply continues."
IN_WORKFLOW = "This agent works in a workflow; go on from its run page."
NOT_BLOCKING = "Only a blocking request continues a turn."
REPLYING = "The agent is replying; wait for it to finish."
SHOWN = 20
CHANGED = "access-requests-changed"
STATUS_LABELS = {
    "pending": "waiting for you", "approved_agent": "approved for this agent",
    "approved_project": "approved for the project", "denied": "denied",
    "auto_approved": "approved automatically", "auto_denied": "denied automatically",
}
Scope = Literal["all", "run", "round"]


def continue_refusal(store: ProjectStore, access: AccessRequest) -> str | None:
    """Why Continue is not possible now; None when it is. Continue never decides."""

    if not access.blocking:
        return NOT_BLOCKING
    if access.pending:
        return DECIDE_FIRST
    if access.auto_run is not None:
        try:
            record = store.load_auto_run_reference(str(access.auto_run))
        except NotFoundError:
            return NOT_PAUSED
        paused = (
            record.status == "stopped" and record.continuation_of == access.round
            and 0 <= record.next_participant < len(record.participants)
            and record.participants[record.next_participant].session_id == access.agent
        )
        return None if paused else NOT_PAUSED
    try:
        config = store.load_session(access.agent)
    except NotFoundError:
        return NOT_LATEST
    if config.workflow is not None:
        return IN_WORKFLOW
    if access.round <= config.context_baseline_round:
        return CLEARED_CONTEXT
    if max((item.n for item in config.rounds), default=0) != access.round:
        return NOT_LATEST
    return REPLYING if config.status == "running" else None


def listed(requests: list[AccessRequest]) -> list[AccessRequest]:
    """Every request with a waiting item (each must stay decidable), then the newest
    settled ones up to SHOWN; newest first."""

    newest = sorted(requests, key=lambda item: item.number, reverse=True)
    waiting = [item for item in newest if item.pending]
    settled = [item for item in newest if not item.pending][:max(0, SHOWN - len(waiting))]
    return sorted([*waiting, *settled], key=lambda item: item.number, reverse=True)


def _state(revision: str, refusals: dict[str, str | None]) -> str:
    # What a section shows beyond the history: Continue depends on the run and the replies.
    shown = "|".join([revision, *(f"{request_id}:{refusal}" for request_id, refusal in refusals.items())])
    return sha256(shown.encode()).hexdigest()[:16]


def access_state(store: ProjectStore) -> str:
    """The project list's state, as its section's `data-revision`: the page channel (`GET /events`)
    sends it, and the page refreshes only on a value it has not shown."""

    requests = RequestStore(store)
    revision = requests.revision()
    return _state(revision, {access.id: continue_refusal(store, access)
                             for access in listed(requests.load().requests)})


def _item_label(status: str, note: str | None) -> str:
    label = STATUS_LABELS[status]
    return f"{label} ({note})" if note and status.startswith("auto_") else label


def _sensitive(item: AccessItem) -> str | None:
    if item.kind != "write":
        return None
    return sensitive_reason(item.target) or (OUTSIDE_SANDBOX_REASON if item.sensitive else None)


def access_section(
    request: Request, project: Project, *, scope: Scope = "all", run: int | None = None,
    session: str | None = None, round_n: int | None = None,
) -> dict[str, Any]:
    """One place's requests, newest first, with what this client may do."""

    store = ProjectStore(project)
    requests = RequestStore(store)
    # Before the load: a save in between leaves an older revision, so the page refreshes.
    revision = requests.revision()
    book = requests.load()
    base = project_url(project.name, "/requests")
    if scope == "run":
        record = store.load_auto_run_reference(str(run))
        chosen = [item for item in book.requests if item.blocking and item.auto_run == run
                  and record.continuation_of is not None and item.round == record.continuation_of]
        container, refresh = "auto-access-requests", f"{base}?run={run}"
    elif scope == "round":
        chosen = [item for item in book.requests
                  if item.auto_run is None and item.agent == session and item.round == round_n]
        container, refresh = f"round-access-{session}-{round_n}", f"{base}?session={session}&round={round_n}"
    else:
        chosen = book.requests
        container, refresh = "access-requests", base
    views = []
    refusals = {access.id: continue_refusal(store, access) for access in listed(chosen)}
    for access in listed(chosen):
        refusal = refusals[access.id]
        views.append({
            "request": access,
            "dom_id": f"{container}-{access.id}",
            "items": [
                {"index": index, "item": item, "label": _item_label(item.status, item.note),
                 # From the target as it is read now; the stored flag adds the hooks folder.
                 "sensitive": _sensitive(item)}
                for index, item in enumerate(access.items, 1)
            ],
            "continue_refusal": refusal,
            "continue_target": "#auto-status" if access.auto_run is not None else ".chat-timeline",
            "continue_swap": "outerHTML" if access.auto_run is not None else "beforeend",
            "settled": not access.pending and refusal is not None,
        })
    state = _state(revision, refusals)
    return {
        "state": state,
        "container": container,
        "refresh_url": refresh,
        "base_url": base,
        "views": views,
        "pending": sum(1 for access in book.requests for item in access.items if item.status == "pending"),
        # The stream sends the main list's state (`access_state`): a change in what
        # Continue allows (a reply ended, a run paused) refreshes the page too.
        "revision": state,
        # Network clients see every control disabled; the routes refuse them too (backstop).
        "local": is_loopback_client(request),
        "compact": scope == "round",
    }


def round_access_sections(request: Request, project: Project, rounds: list[dict], session_id: str) -> None:
    """Attach each chat round's requests to its view, from one history read."""

    made = {
        item.round for item in RequestStore(ProjectStore(project)).load().requests
        if item.auto_run is None and item.agent == session_id
    }
    for view in rounds:
        if view["n"] in made:
            view["access"] = access_section(request, project, scope="round", session=session_id, round_n=view["n"])


def _publish(request: Request, project_id: str) -> None:
    downloads = getattr(request.app.state, "download_manager", None)
    if downloads is not None:
        downloads.publish(project_id)


@router.get("/projects/{project_id}/requests", response_class=HTMLResponse)
async def access_requests(
    request: Request, project_id: str, run: int | None = Query(None, ge=1),
    session: str | None = Query(None), round_n: int | None = Query(None, ge=1, alias="round"),
) -> HTMLResponse:
    project = request_project(request, project_id)
    if run is not None:
        section = access_section(request, project, scope="run", run=run)
    elif session is not None and round_n is not None:
        section = access_section(request, project, scope="round", session=validate_id(session, "session id"),
                                 round_n=round_n)
    else:
        section = access_section(request, project)
    return request.app.state.templates.TemplateResponse(
        request=request, name="_access_requests_list.html", context={"project": project, "access": section}
    )


@router.post("/projects/{project_id}/requests/{request_id}/items/{number}")
async def decide_item(
    request: Request, project_id: str, request_id: str, number: int, decision: str = Form(...)
) -> Response:
    require_loopback_client(request, APPROVE_HERE)
    if decision not in DECISIONS:
        raise StorageError("Choose Approve for this agent, Approve for the project or Deny.")
    project = request_project(request, project_id)
    requests = RequestStore(ProjectStore(project))
    locks = request.app.state.locks
    async with locks.project_lock(project.id):
        agent = requests.load().find(request_id).agent  # never changes once filed
    # An approval for the agent rewrites its config, which the runner saves at turn end
    # under the session lock only: hold both (project, then session, as elsewhere).
    owners = await asyncio.to_thread(grant_owners, requests.store, agent)
    async with locks.project_sessions(project.id, owners):
        await asyncio.to_thread(requests.decide, request_id, number - 1, decision)
    _publish(request, project.id)
    return Response(status_code=204, headers={"HX-Trigger": CHANGED})


@router.post("/projects/{project_id}/requests/{request_id}/continue", response_class=HTMLResponse)
async def continue_request(request: Request, project_id: str, request_id: str) -> HTMLResponse:
    require_loopback_client(request, APPROVE_HERE)
    project = request_project(request, project_id)
    store = ProjectStore(project)
    async with request.app.state.locks.project_lock(project.id):
        access = RequestStore(store).load().find(request_id)
        refusal = continue_refusal(store, access)
    if refusal is not None:
        raise ConflictError(refusal)
    if access.auto_run is not None:
        record = store.load_auto_run_reference(str(access.auto_run))
        cursor = reconstruct_resume_cursor(record)
        resumed = await request.app.state.auto_manager.resume(
            project.id, record.id, max_cycles=max(record.max_cycles, cursor.current_cycle),
            turn_timeout_seconds=record.future_turn_timeout_seconds,
            pause_on_blocking_questions=record.pause_on_blocking_questions, local=True,
        )
        response = _status_response(request, project.id, resumed, status_code=202, refresh_history_index=True)
    else:
        prompts = await asyncio.to_thread(load_prompts, request.app.state.settings.home, store)
        agent = store.load_session(access.agent).agent
        # A native resume keeps the conversation; only a CLI whose resume ignores the grown
        # sandbox (P2 Task 0) gets a stateless reply with the staged history instead.
        response = await start_run_fragment(
            request, project.id, access.agent, chat_continuation_prompt(prompts, access), chat_view=True,
            force_stateless=not RESUME_NEW_SANDBOX.get(agent, False), continues_round=access.round,
        )
    response.headers["HX-Trigger"] = CHANGED
    return response


# --- Approved access, listed and removable (P2 Task 9) -------------------------------------


def agent_grants_view(project: Project, config: SessionConfig, local: bool) -> dict[str, Any]:
    return {
        "dom_id": f"code-grants-{config.id}", "heading": "Approved for this agent",
        "url": project_url(project.name, f"/sessions/{config.id}/code-grants"),
        "paths": list(config.code_grants), "hosts": list(config.code_hosts), "local": local,
    }


def project_grants_view(project: Project, policy: CodingPolicy, local: bool) -> dict[str, Any]:
    return {
        # Approved hosts join the project network list above, where they are edited.
        "dom_id": "project-code-grants", "heading": "Folders and files every agent with code execution may write",
        "url": project_url(project.name, "/coding/code-grants"),
        "paths": list(policy.code_grants), "hosts": [], "local": local,
    }


def _grant_kind(kind: str) -> Literal["write", "host"]:
    if kind not in ("write", "host"):
        raise StorageError("Choose a write grant or a host to remove.")
    return kind  # type: ignore[return-value]


@router.post("/projects/{project_id}/sessions/{session_id}/code-grants", response_class=HTMLResponse)
async def remove_agent_grant(
    request: Request, project_id: str, session_id: str, kind: str = Form(...), value: str = Form(...)
) -> HTMLResponse:
    require_loopback_client(request, CODING_ONLY_HERE)
    kind = _grant_kind(kind)
    project = request_project(request, project_id)
    store = ProjectStore(project)

    def remove(config: SessionConfig) -> None:
        listed = config.code_grants if kind == "write" else config.code_hosts
        if value not in listed:
            raise NotFoundError(f"{value} is not approved for {config.name}")
        listed.remove(value)

    session_id = validate_id(session_id, "session id")
    # Workflow tasks run as copies of the agent: a removed grant is removed there too. The copies go
    # first, so after an interruption the agent still shows the grant and it can be removed again.
    # A copy can hold a narrower grant, inside a folder the agent has as a whole: that goes too.
    # The project lock keeps new copies from being made meanwhile.
    def covered(held: str) -> bool:
        return held == value or (kind == "write" and held.startswith(f"{value}/"))

    def remove_covered(config: SessionConfig) -> None:
        listed = config.code_grants if kind == "write" else config.code_hosts
        listed[:] = [held for held in listed if not covered(held)]

    locks = request.app.state.locks
    async with locks.project_lock(project.id):
        copies = [copy.id for copy in store.list_workflow_sessions()
                  if copy.workflow is not None and copy.workflow.source_id == session_id
                  and any(map(covered, copy.code_grants if kind == "write" else copy.code_hosts))]
        for copy_id in copies:
            async with locks.sessions(project.id, [copy_id]):
                await asyncio.to_thread(store.update_session_grants, copy_id, remove_covered)
        async with locks.sessions(project.id, [session_id]):
            config = await asyncio.to_thread(store.update_session_grants, session_id, remove)
    return request.app.state.templates.TemplateResponse(
        request=request, name="_code_grants.html", context={"grants": agent_grants_view(project, config, True)}
    )


@router.post("/projects/{project_id}/coding/code-grants", response_class=HTMLResponse)
async def remove_project_grant(
    request: Request, project_id: str, kind: str = Form(...), value: str = Form(...)
) -> HTMLResponse:
    require_loopback_client(request, CODING_ONLY_HERE)
    if _grant_kind(kind) != "write":
        raise StorageError("Approved hosts are edited in the project network list.")
    project = request_project(request, project_id)
    store = ProjectStore(project)
    async with request.app.state.locks.project_lock(project.id):
        policy = store.coding_policy()
        if value not in policy.code_grants:
            raise NotFoundError(f"{value} is not approved for the project")
        policy.code_grants = [item for item in policy.code_grants if item != value]
        store.replace_coding_policy(policy)
    return request.app.state.templates.TemplateResponse(
        request=request, name="_code_grants.html", context={"grants": project_grants_view(project, policy, True)}
    )

