"""Round execution, cancellation, and browser-facing SSE transport."""

from __future__ import annotations

from datetime import UTC, datetime
from html import escape
import math

from fastapi import APIRouter, Form, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sse_starlette.sse import EventSourceResponse
from starlette.responses import Response

from app.auto import ACTIVE_AUTO_STATUSES
from app.models import RunKey, SourceDescriptor
from app.project_routing import request_project
from app.routes.usage import usage_badge_context
from app.routes.guards import (
    code_execution_allowed_here, require_local_for_agents, require_local_for_run, require_local_for_workflow,
)
from app.security import validate_field, validate_pass_prompt_template_field
from app.storage import ConflictError, NotFoundError, ProjectStore, validate_id
from app.views import agent_views, round_dom_id
from app.workflow_runs import WorkflowRunStore


router = APIRouter()


def _event_data(kind: str, data: str) -> str:
    """Encode provider-controlled text before HTMX inserts it into the DOM."""
    escaped = escape(data, quote=True)
    if kind == "progress":
        return f'<span class="progress-item">{escaped}</span>'
    if kind in {"warning", "error"}:
        return f'<span class="{kind}">{escaped}</span>'
    if kind in {"text_delta", "snapshot"}:
        # htmx parses bare text as a whole document, which drops a chunk's
        # leading spaces and any chunk that is only line breaks. Inside an
        # element the whitespace is kept.
        return f"<span>{escaped}</span>"
    return escaped


def validated_round_key(
    request: Request,
    project_id: str,
    session_id: str,
    round_n: int,
) -> RunKey:
    validate_id(session_id, "session id")
    if round_n < 1:
        raise HTTPException(status_code=422, detail="Round must be positive")
    project = request_project(request, project_id)
    resolved_project_id = project.id
    config = ProjectStore(project).load_session(session_id)
    if not any(record.n == round_n for record in config.rounds):
        raise NotFoundError(f"round not found: {round_n}")
    return RunKey(resolved_project_id, session_id, round_n)


def render_timeout_controls(request: Request, key: RunKey) -> HTMLResponse:
    manager = request.app.state.manager
    timeout = manager.timeout_snapshot(key)
    active = manager.active_key(key.project_id, key.session_id) == key
    project = request.app.state.registry.get(key.project_id)
    store = ProjectStore(project)
    session = store.load_session(key.session_id)
    round_record = next(item for item in session.rounds if item.n == key.round_n)
    auto_record = None
    if (
        active
        and round_record.auto is not None
        and store.active_auto_run_id() == round_record.auto.auto_id
    ):
        candidate = store.load_auto_run(round_record.auto.auto_id)
        if (
            candidate.status in ACTIVE_AUTO_STATUSES
            and candidate.active_key == key
            and candidate.active_timeout == timeout
            and not candidate.stop_requested
        ):
            auto_record = candidate
    deadline = datetime.fromisoformat(timeout.deadline_at.replace("Z", "+00:00"))
    remaining_seconds = (
        max(0, math.ceil((deadline - datetime.now(UTC)).total_seconds()))
        if active
        else 0
    )
    maximum_addition_seconds = timeout.hard_cap_seconds - timeout.effective_seconds
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_timeout_controls.html",
        context={
            "project": project,
            "key": key,
            "timeout": timeout,
            "remaining_seconds": remaining_seconds,
            "maximum_addition_seconds": maximum_addition_seconds,
            "maximum_addition_minutes": min(240, maximum_addition_seconds // 60),
            "timeout_active": active,
            "waiting": manager.waiting(key),
            "auto_scope_available": auto_record is not None and not manager.own_limit(key),
            "own_limit": auto_record is not None and manager.own_limit(key),
            "auto_future_timeout_seconds": (
                auto_record.future_turn_timeout_seconds
                if auto_record is not None
                else None
            ),
        },
    )


@router.get(
    "/projects/{project_id}/sessions/{session_id}/rounds/{round_n}/timeout",
    response_class=HTMLResponse,
)
async def timeout_fragment(
    request: Request,
    project_id: str,
    session_id: str,
    round_n: int,
) -> HTMLResponse:
    key = validated_round_key(request, project_id, session_id, round_n)
    return render_timeout_controls(request, key)


def _require_local_for_round(request: Request, project_id: str, session_id: str, round_n: int) -> None:
    """More time is more shell time: this machine only for an agent with code
    execution, or a turn of an Auto run or a workflow that has one (review round 1)."""

    validate_id(session_id, "session id")
    store = ProjectStore(request_project(request, project_id))
    config = store.load_session(session_id)
    require_local_for_agents(request, store, [session_id])
    round_record = next((item for item in config.rounds if item.n == round_n), None)
    if round_record is not None and round_record.auto is not None:
        require_local_for_run(request, store, store.load_auto_run(round_record.auto.auto_id))
    if config.workflow is not None:
        require_local_for_workflow(request, store, WorkflowRunStore(store).by_id(config.workflow.run_id))


@router.post(
    "/projects/{project_id}/sessions/{session_id}/rounds/{round_n}/timeout/extend",
    response_class=HTMLResponse,
)
async def extend_timeout(
    request: Request,
    project_id: str,
    session_id: str,
    round_n: int,
    minutes: int = Form(...),
    scope: str = Form(...),
    expected_timeout_version: int = Form(...),
) -> Response:
    _require_local_for_round(request, project_id, session_id, round_n)
    key = validated_round_key(request, project_id, session_id, round_n)
    try:
        result = await request.app.state.manager.extend_timeout(
            key,
            minutes,
            scope,
            expected_timeout_version,
        )
    except ConflictError as exc:
        return JSONResponse(
            {"detail": str(exc)},
            status_code=409,
            headers={"HX-Trigger": "timeout-refresh"},
        )
    if result.auto_id is not None:
        request.app.state.auto_manager.publish_current_status(
            key.project_id,
            result.auto_id,
        )
    return render_timeout_controls(request, key)


async def start_run_fragment(
    request: Request,
    project_id: str,
    session_id: str,
    prompt: str,
    *,
    chat_view: bool,
    force_stateless: bool = False,
    continues_round: int | None = None,
):
    project = request.app.state.registry.get(project_id)
    require_local_for_agents(request, ProjectStore(project), [session_id])
    key = await request.app.state.manager.start(
        project_id, session_id, prompt, local=code_execution_allowed_here(request),
        **({"force_stateless": True} if force_stateless else {}),
        **({"continues_round": continues_round} if continues_round is not None else {}),
    )
    project = request.app.state.registry.get(project_id)
    store = ProjectStore(project)
    session = store.load_session(session_id)
    # The start already persisted status="running"; the sidebar must say so
    # before the operator can type a second prompt into an enabled composer.
    # Project only the affected card: agent_views reads each supplied session's
    # latest output artifact, so passing every session adds unrelated I/O.
    card = agent_views(store, [session], None)[0] if chat_view else None
    # Starting the run re-read the provider's quota (5g); the chat view is the
    # only page carrying `#usage-badge`, so only it gets the refreshed badge
    # back out of band.
    badge = usage_badge_context(request, oob=True) if chat_view else {}
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_live.html",
        context={
            "project": project,
            "key": key,
            "session": session,
            "dom_id": round_dom_id(session_id, key.round_n),
            "chat_view": chat_view,
            "agent_card_oob": chat_view,
            "agent_view": card,
            **badge,
        },
        status_code=202,
    )


@router.post(
    "/projects/{project_id}/sessions/{session_id}/run",
    response_class=HTMLResponse,
    status_code=202,
)
async def run_session(
    request: Request,
    project_id: str,
    session_id: str,
    prompt: str = Form(...),
):
    prompt = validate_field(prompt, "Prompt", maximum=100_000)
    project = request_project(request, project_id)
    return await start_run_fragment(
        request,
        project.id,
        session_id,
        prompt,
        chat_view=False,
    )


@router.post(
    "/projects/{project_id}/sessions/{session_id}/context/compact",
    response_class=HTMLResponse,
    status_code=202,
)
async def compact_session_context(
    request: Request,
    project_id: str,
    session_id: str,
    view: str | None = None,
) -> HTMLResponse:
    """Summarize this session's unretired rounds into one durable briefing."""

    validate_id(session_id, "session id")
    project = request_project(request, project_id)
    resolved_project_id = project.id
    key = await request.app.state.manager.compact(resolved_project_id, session_id)
    project = request.app.state.registry.get(resolved_project_id)
    session = ProjectStore(project).load_session(session_id)
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_live.html",
        context={
            "project": project,
            "key": key,
            "session": session,
            "dom_id": round_dom_id(session_id, key.round_n),
            "chat_view": view == "chat",
        },
        status_code=202,
    )


@router.post(
    "/projects/{project_id}/sessions/{source_session_id}/pass",
    response_class=HTMLResponse,
    status_code=202,
)
async def pass_round(
    request: Request,
    project_id: str,
    source_session_id: str,
    source_round: int = Form(...),
    target_session_id: str = Form(...),
    pass_prompt_template: str = Form(...),
    view: str | None = None,
):
    validate_id(source_session_id, "source session id")
    validate_id(target_session_id, "target session id")
    if source_round < 1:
        raise HTTPException(status_code=422, detail="Source round must be positive")
    pass_prompt_template = validate_pass_prompt_template_field(pass_prompt_template)
    project = request_project(request, project_id)
    resolved_project_id = project.id
    store = ProjectStore(project)
    sessions = {session.id: session for session in store.list_sessions()}
    source_config = sessions.get(source_session_id)
    if source_config is None:
        raise HTTPException(status_code=404, detail="source session not found")
    if target_session_id not in sessions:
        raise HTTPException(
            status_code=422,
            detail="target session must belong to the same project",
        )
    source_record = next(
        (item for item in source_config.rounds if item.n == source_round),
        None,
    )
    if source_record is None:
        raise HTTPException(status_code=404, detail="source round not found")
    if source_record.status != "complete":
        raise ConflictError("only a complete round can be passed")
    require_local_for_agents(request, store, [target_session_id])
    descriptor = SourceDescriptor(
        type="pass",
        from_session=source_session_id,
        from_round=source_round,
    )
    key = await request.app.state.manager.start(
        resolved_project_id,
        target_session_id,
        pass_prompt_template,
        source=descriptor,
        local=code_execution_allowed_here(request),
    )
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_live.html",
        context={
            "project": project,
            "key": key,
            # Reloaded: the copy read before the start lacks the new round,
            # whose start time the header shows.
            "session": store.load_session(target_session_id),
            "dom_id": round_dom_id(target_session_id, key.round_n),
            "chat_view": view == "chat",
        },
        status_code=202,
    )


@router.post(
    "/projects/{project_id}/sessions/{session_id}/rounds/{round_n}/retry",
    response_class=HTMLResponse,
    status_code=202,
)
async def retry_round(
    request: Request,
    project_id: str,
    session_id: str,
    round_n: int,
    view: str | None = None,
):
    validate_id(session_id, "session id")
    if round_n < 1:
        raise HTTPException(status_code=422, detail="Round must be positive")
    project = request_project(request, project_id)
    resolved_project_id = project.id
    require_local_for_agents(request, ProjectStore(project), [session_id])
    key = await request.app.state.manager.retry(
        resolved_project_id,
        session_id,
        round_n,
        local=code_execution_allowed_here(request),
    )
    project = request.app.state.registry.get(resolved_project_id)
    session = ProjectStore(project).load_session(session_id)
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_live.html",
        context={
            "project": project,
            "key": key,
            "session": session,
            "dom_id": round_dom_id(session_id, key.round_n),
            "chat_view": view == "chat",
        },
        status_code=202,
    )


@router.get("/projects/{project_id}/sessions/{session_id}/rounds/{round_n}/stream")
async def round_stream(
    request: Request,
    project_id: str,
    session_id: str,
    round_n: int,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
):
    validate_id(session_id, "session id")
    if round_n < 1:
        raise HTTPException(status_code=422, detail="Round must be positive")
    project = request_project(request, project_id)
    resolved_project_id = project.id
    config = ProjectStore(project).load_session(session_id)
    if not any(record.n == round_n for record in config.rounds):
        raise HTTPException(status_code=404, detail="round not found")
    key = RunKey(resolved_project_id, session_id, round_n)

    async def events():
        async for event in request.app.state.manager.subscribe(key, last_event_id):
            data = (
                round_dom_id(session_id, round_n)
                if event.kind == "reset"
                else event.data
            )
            yield {
                "id": str(event.event_id),
                "event": event.kind,
                "data": _event_data(event.kind, data),
            }

    return EventSourceResponse(events(), ping=15)


@router.post("/projects/{project_id}/sessions/{session_id}/cancel")
async def cancel_session(request: Request, project_id: str, session_id: str):
    validate_id(session_id, "session id")
    project = request_project(request, project_id)
    resolved_project_id = project.id
    ProjectStore(project).load_session(session_id)
    manager = request.app.state.manager
    key = manager.active_key(resolved_project_id, session_id)
    if key is None:
        raise HTTPException(status_code=409, detail="session has no running agent")
    await manager.cancel(key)
    return {"status": "cancelled", "round": key.round_n}
