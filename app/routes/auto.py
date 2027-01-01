"""Project-scoped Auto setup, status, stream, and Stop routes."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
import json

from fastapi import APIRouter, Form, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sse_starlette.sse import EventSourceResponse
from starlette.responses import Response

from app.auto import (
    ACTIVE_AUTO_STATUSES,
    AUTO_MAX_LIFETIME_CYCLES,
    ResumeCursor,
    TERMINAL_AUTO_STATUSES,
    reconstruct_resume_cursor,
)
from app.models import (
    AutoContextPolicy,
    AutoRunRecord,
    AutoTurn,
    Project,
    SessionConfig,
)
from app.pi_turns import moved
from app.project_routing import request_project
from app.questions import QuestionStore
from app.code_execution import agents_have_code_execution
from app.routes.guards import (
    code_execution_allowed_here,
    code_local_only,
    require_local_for_agents,
    require_local_for_run,
)
from app.security import (
    require_loopback_client, validate_field,
)
from app.storage import ConflictError, ProjectStore, StorageError, parse_auto_reference, validate_id
from app.urls import project_url
from app.views import agent_views, auto_notes_context, auto_run_usage, undelivered_notes


router = APIRouter()


@dataclass(frozen=True)
class ProjectAutoProjection:
    record: AutoRunRecord | None
    warning: str | None
    history: tuple[AutoRunRecord, ...]
    migration_complete: bool


def _load_auto_reference(
    store: ProjectStore,
    value: str,
) -> tuple[AutoRunRecord, int | str]:
    try:
        reference = parse_auto_reference(value)
        return store.load_auto_run_reference(value), reference
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="Auto run reference is invalid",
        ) from exc


def project_auto_record(
    request: Request,
    project_id: str,
) -> ProjectAutoProjection:
    store = ProjectStore(request.app.state.registry.get(project_id))
    status = store.auto_migration_status()
    history = auto_history_records(status.readable_records)
    active_id = store.active_auto_run_id()
    warning = status.issues[0].message if status.issues else None
    if active_id is not None:
        by_id = {record.id: record for record in history}
        record = by_id.get(active_id)
        return ProjectAutoProjection(
            record,
            warning if record is None else None,
            tuple(history),
            status.complete,
        )
    return ProjectAutoProjection(
        history[0] if history else None,
        warning,
        tuple(history),
        status.complete,
    )


def _decode_text(contents: bytes, label: str) -> str:
    try:
        return contents.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StorageError(f"{label} is not valid UTF-8") from exc


def auto_history_records(
    records: Iterable[AutoRunRecord],
) -> list[AutoRunRecord]:
    records = list(records)
    if any(record.number is None for record in records):
        return sorted(
            records,
            key=lambda item: (item.created_at, item.id),
            reverse=True,
        )
    return sorted(
        records,
        key=lambda item: item.number or 0,
        reverse=True,
    )


def _preparation_focus_available(
    request: Request,
    store: ProjectStore,
    auto_id: str,
    turn: AutoTurn,
) -> bool:
    try:
        session = store.load_session(turn.session_id)
        round_record = next(
            (item for item in session.rounds if item.n == turn.round_n),
            None,
        )
        if (
            round_record is None
            or round_record.auto is None
            or round_record.auto.auto_id != auto_id
            or round_record.auto.phase != "preparation"
        ):
            return False
        prompt = store.load_round_artifact(
            turn.session_id,
            turn.round_n,
            "prompt",
            request.app.state.settings.request_body_limit,
        )
        output = store.load_round_artifact(
            turn.session_id,
            turn.round_n,
            "output",
            request.app.state.settings.captured_output_limit,
        )
        _decode_text(prompt, "Auto preparation prompt")
        _decode_text(output, "Auto preparation output")
    except StorageError:
        return False
    return sha256(output).hexdigest() == turn.output_sha256


def _auto_material_context(
    request: Request,
    store: ProjectStore,
    record: AutoRunRecord,
) -> dict:
    try:
        topic = _decode_text(
            store.load_auto_artifact(
                record.id,
                record.topic,
                request.app.state.settings.request_body_limit,
            ),
            "Auto topic",
        )
    except StorageError:
        topic = None
    participants = {item.session_id: item for item in record.participants}
    preparations = []
    for turn in record.preparations:
        try:
            output = _decode_text(
                store.load_auto_preparation(
                    record.id,
                    turn.session_id,
                    turn.output_sha256,
                    request.app.state.settings.captured_output_limit,
                ),
                "Auto preparation output",
            )
        except StorageError:
            output = None
        preparations.append(
            {
                "turn": turn,
                "participant": participants[turn.session_id],
                "output": output,
                "output_unavailable": output is None,
                "focus_available": (
                    output is not None
                    and _preparation_focus_available(
                        request,
                        store,
                        record.id,
                        turn,
                    )
                ),
            }
        )
    return {
        "topic": topic,
        "preparations": preparations,
        **_context_policy_context(request, store, record),
    }


def _context_policy_context(
    request: Request,
    store: ProjectStore,
    record: AutoRunRecord,
) -> dict:
    """What this run retires, what stands in for it, and what went wrong."""

    policy = record.context_policy
    summary = record.latest_summary
    text = None
    if summary is not None:
        try:
            text = _decode_text(
                store.load_auto_summary(
                    record.id,
                    summary,
                    request.app.state.settings.captured_output_limit,
                ),
                "Auto summary",
            )
        except StorageError:
            text = None
    if policy is None or policy.mode == "off":
        sentence = None
    elif policy.unit == "context":
        sentence = (
            f"{policy.mode} at {policy.threshold_percent}% of the Auto prompt "
            "byte budget"
        )
    else:
        sentence = f"{policy.mode} every {policy.interval} {policy.unit}"
    return {
        "context_policy_sentence": sentence,
        "context_summary": summary,
        "context_summary_text": text,
        "context_summary_unavailable": summary is not None and text is None,
        "latest_compaction_attempt": (
            record.compaction_attempts[-1] if record.compaction_attempts else None
        ),
        "compaction_disabled_reason": record.compaction_disabled_reason,
    }


def _run_questions(request: Request, store: ProjectStore, record: AutoRunRecord) -> list:
    return [
        question
        for question in QuestionStore(
            store.root, request.app.state.settings.auto_questions_view_limit
        ).load().questions
        if record.number is not None and question.auto_run == record.number
    ]


def continue_cursor(store: ProjectStore, record: AutoRunRecord) -> ResumeCursor | None:
    """Where the Continue control can resume this run in the current project."""

    cursor = ended_run_cursor(record)
    return cursor if cursor is not None and store.active_auto_run_id() is None else None


def ended_run_cursor(record: AutoRunRecord) -> ResumeCursor | None:
    """The ended run's durable resume point, independent of project occupancy."""

    if record.status not in TERMINAL_AUTO_STATUSES:
        return None
    try:
        cursor = reconstruct_resume_cursor(record)
    except StorageError:
        # An inconsistent record is genuinely not resumable, and a run past
        # the lifetime cap is terminal for good. Hide the control rather than
        # offering a button that can only fail.
        return None
    return cursor if cursor.current_cycle <= AUTO_MAX_LIFETIME_CYCLES else None


def _resume_context(
    request: Request,
    store: ProjectStore,
    record: AutoRunRecord,
) -> dict:
    """Decide whether Continue Auto may be offered, and with what bounds."""

    cursor = continue_cursor(store, record)
    resumable = cursor is not None
    quota_resume = None
    if resumable and record.quota_pause is not None:
        observation = record.quota_pause.observation
        remaining = observation.remaining_percent
        quota_resume = {
            "provider": observation.provider.title(),
            "window": (
                "5-hour" if observation.window == "five_hour" else "weekly"
            ),
            "remaining_percent": round(remaining) if remaining is not None else None,
            "status": observation.status,
            "resets_at": observation.resets_at,
        }
    return {
        "auto_resumable": resumable,
        # A network client sees this run's turn-starting controls disabled (review
        # U1), wherever the status or history is rendered (R3-Q3-1).
        "run_local_only": code_local_only(
            request, agents_have_code_execution(store, (item.session_id for item in record.participants))
        ),
        "quota_resume": quota_resume,
        "resume_cycle": max(cursor.current_cycle, 1) if resumable else None,
        "resume_max_additional_cycles": (
            AUTO_MAX_LIFETIME_CYCLES - max(cursor.current_cycle, 1) + 1
            if resumable
            else None
        ),
        "resume_turn_timeout_seconds": record.future_turn_timeout_seconds,
        "max_turn_timeout_seconds": request.app.state.settings.max_run_timeout,
        "resume_pause_on_blocking": record.pause_on_blocking_questions,
        "resume_blocking_questions": (
            [
                question
                for question in _run_questions(request, store, record)
                if question.blocking
                and any(question.id in (turn.asked or []) for turn in record.discussion)
            ]
            if resumable
            else []
        ),
    }


def auto_history_detail_context(
    request: Request,
    project: Project,
    store: ProjectStore,
    record: AutoRunRecord,
) -> dict:
    return {
        "project": project,
        "auto": record,
        "auto_usage": auto_run_usage(store, record.id),
        **_auto_material_context(request, store, record),
        **_resume_context(request, store, record),
    }


def _durable_topic(
    request: Request,
    store: ProjectStore,
    auto_records: Iterable[AutoRunRecord],
) -> str | None:
    candidates = []
    for session in store.list_sessions():
        for record in session.rounds:
            if (
                record.source.type == "user"
                and record.retry_of is None
                and record.auto is None
            ):
                candidates.append((record.started_at, session.id, record.n))
    for _, session_id, round_n in sorted(candidates):
        try:
            prompt = store.load_round_artifact(
                session_id,
                round_n,
                "prompt",
                request.app.state.settings.request_body_limit,
            )
        except StorageError:
            continue
        return _decode_text(prompt, "recorded prompt")

    for record in reversed(tuple(auto_records)):
        try:
            topic = store.load_auto_artifact(
                record.id,
                record.topic,
                request.app.state.settings.request_body_limit,
            )
        except StorageError:
            continue
        return _decode_text(topic, "Auto topic")
    return None


def _participant_cards(
    store: ProjectStore,
    record: AutoRunRecord,
) -> list[dict]:
    """Card fields for this run's participants, for out-of-band refresh.

    Empty while the run is live: the cards are refreshed turn by turn from the
    round fragments, and a mid-run swap would only repeat what those did.
    """

    if record.status in ACTIVE_AUTO_STATUSES:
        return []
    participant_ids = {item.session_id for item in record.participants}
    participants = [
        session
        for session in store.list_sessions()
        if session.id in participant_ids
    ]
    return agent_views(store, participants, None)


def _access_section(request: Request, project: Project, **scope) -> dict:
    from app.routes.requests import access_section  # app.routes.requests imports this module

    return access_section(request, project, **scope)


def auto_status_context(
    request: Request,
    project_id: str,
    record: AutoRunRecord,
    *,
    clear_setup: bool = False,
    refresh_history_index: bool = False,
    refresh_history_status: bool = False,
    refresh_agent_cards: bool = False,
) -> dict:
    project = request_project(request, project_id)
    store = ProjectStore(project)
    material = _auto_material_context(request, store, record)
    notes = auto_notes_context(store, record)
    run_questions = _run_questions(request, store, record)
    current_participant = (
        record.participants[record.next_participant]
        if record.status in ACTIVE_AUTO_STATUSES
        and 0 <= record.next_participant < len(record.participants)
        else None
    )
    return {
        "project": project,
        "auto": record,
        "auto_active": record.status in ACTIVE_AUTO_STATUSES,
        "extend_max_cycles": AUTO_MAX_LIFETIME_CYCLES - record.max_cycles,
        **_resume_context(request, store, record),
        **material,
        "preparing_number": min(
            len(record.preparations) + 1,
            len(record.participants),
        ),
        "hidden_preparation_key": (
            record.active_key if record.status == "preparing" else None
        ),
        "current_participant": current_participant,
        "auto_usage": auto_run_usage(store, record.id),
        "clear_auto_setup": clear_setup,
        "auto_history_oob_runs": (
            auto_history_records(
                store.auto_migration_status().readable_records
            )
            if refresh_history_index
            else None
        ),
        "auto_history_status_oob": refresh_history_status,
        "auto_agent_cards": (
            _participant_cards(store, record) if refresh_agent_cards else []
        ),
        "auto_notes_open": notes["notes_open"],
        "auto_notes": notes,
        # Apart from `auto_notes`: the full page passes no `auto_notes`, which would add the
        # out-of-band list beside the one it already has.
        "must_read_waiting": notes["must_read_waiting"],
        "notes_unreadable": notes["notes_unreadable"],
        "undelivered_notes": (
            undelivered_notes(store, record)
            if record.status in TERMINAL_AUTO_STATUSES
            else []
        ),
        "run_open_questions": sum(
            1 for question in run_questions if question.status == "open"
        ),
        # Paused for an access request (P2): its items and Continue, here too.
        "auto_access": (
            _access_section(request, project, scope="run", run=record.number)
            if record.status == "stopped" and record.continuation_of is not None and record.number
            else None
        ),
        # OOB labels for questions already on screen; partial responses only,
        # like auto_agent_cards, so the full page never carries OOB spans.
        "auto_question_outcomes": (
            [question for question in run_questions if question.turn_outcome]
            if refresh_agent_cards
            else []
        ),
    }


def _status_response(
    request: Request,
    project_id: str,
    record: AutoRunRecord,
    *,
    status_code: int = 200,
    clear_setup: bool = False,
    refresh_history_index: bool = False,
    **more: object,
) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_auto_status.html",
        context=auto_status_context(
            request,
            project_id,
            record,
            clear_setup=clear_setup,
            refresh_history_index=refresh_history_index,
            refresh_history_status=not refresh_history_index,
            refresh_agent_cards=True,
        ) | more,
        status_code=status_code,
    )


def projected_auto_setup_context(
    request: Request,
    project: Project,
    store: ProjectStore,
    sessions: list[SessionConfig],
    auto_records: Iterable[AutoRunRecord],
) -> dict:
    auto_records = list(auto_records)
    ordered_sessions = sorted(
        sessions,
        key=lambda item: (item.name.casefold(), item.id),
    )
    topic = _durable_topic(request, store, auto_records)
    latest = max(
        (record for record in auto_records if record.number is not None),
        key=lambda record: record.number,
        default=None,
    )
    settings = request.app.state.settings
    return {
        "project": project,
        "sessions": ordered_sessions,
        "topic": topic or "",
        "topic_source": "durable" if topic is not None else "composer",
        "turn_timeout_seconds": store.effective_turn_timeout_seconds(
            settings.run_timeout,
            maximum=settings.max_run_timeout,
        ),
        "max_turn_timeout_seconds": settings.max_run_timeout,
        "context_interval": AutoContextPolicy.interval,
        "context_threshold_percent": settings.auto_context_trigger_percent,
        "stateless_history_limit": settings.stateless_history_limit,
        "pending_notes": undelivered_notes(store, latest),
        "pending_notes_run": latest.number if latest is not None else None,
    }


def _threshold(policy: str | None, sent: str) -> int | None:
    """N as the form sent it; other modes ignore the field, a bad number becomes 0 (refused)."""

    if policy != "n_agree":
        return None
    sent = sent.strip()
    return int(sent) if sent.isascii() and sent.isdigit() and len(sent) <= 4 else 0


def auto_setup_context(request: Request, project_id: str) -> dict:
    project = request_project(request, project_id)
    store = ProjectStore(project)
    status = store.require_auto_migration_complete()
    return projected_auto_setup_context(
        request,
        project,
        store,
        store.list_sessions(),
        auto_history_records(status.readable_records),
    )


@router.get("/projects/{project_id}/auto/setup", response_class=HTMLResponse)
async def auto_setup(request: Request, project_id: str) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_auto_setup.html",
        context=auto_setup_context(request, project_id),
    )


@router.get(
    "/projects/{project_id}/auto-runs/{auto_id}/history",
    response_class=HTMLResponse,
)
async def auto_history_detail(
    request: Request,
    project_id: str,
    auto_id: str,
) -> Response:
    project = request_project(request, project_id)
    store = ProjectStore(project)
    record, reference = _load_auto_reference(store, auto_id)
    if isinstance(reference, str) and record.number is not None:
        return RedirectResponse(
            project_url(
                project.name,
                f"/auto-runs/{record.number}/history",
            ),
            status_code=302,
        )
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_auto_history_detail.html",
        context=auto_history_detail_context(request, project, store, record),
    )


@router.post(
    "/projects/{project_id}/auto-runs",
    response_class=HTMLResponse,
    status_code=202,
)
async def start_auto(
    request: Request,
    project_id: str,
    topic: str = Form(...),
    participant_id: list[str] = Form(...),
    agreement_policy: str = Form(...),
    max_cycles: int = Form(...),
    turn_timeout_seconds: int = Form(...),
    prepare_first: bool = Form(False),
    context_mode: str = Form("off"),
    context_unit: str = Form("cycles"),
    context_interval: int = Form(AutoContextPolicy.interval),
    context_threshold_percent: int = Form(AutoContextPolicy.threshold_percent),
    context_summarizer: str = Form("next"),
    kind: str = Form("discussion"),
    pause_on_blocking_questions: bool = Form(False),
    agreement_threshold: str = Form(""),
) -> HTMLResponse:
    if kind == "build":
        # P1a: the Build choice is gone; agents get code execution instead.
        raise StorageError("Build runs were removed; give agents code execution instead.")
    topic = validate_field(topic, "Topic", maximum=100_000)
    project = request_project(request, project_id)
    resolved_project_id = project.id
    require_local_for_agents(request, ProjectStore(project), participant_id)
    try:
        context_policy = AutoContextPolicy(
            mode=context_mode,
            unit=context_unit,
            interval=context_interval,
            threshold_percent=context_threshold_percent,
            summarizer=context_summarizer,
        )
    except ValueError as exc:
        raise StorageError(str(exc)) from exc
    record = await request.app.state.auto_manager.create(
        resolved_project_id,
        topic=topic,
        participant_ids=participant_id,
        agreement_policy=agreement_policy,
        agreement_threshold=_threshold(agreement_policy, agreement_threshold),
        max_cycles=max_cycles,
        preparation_enabled=prepare_first,
        turn_timeout_seconds=turn_timeout_seconds,
        context_policy=context_policy,
        kind=kind,
        pause_on_blocking_questions=pause_on_blocking_questions,
        local=code_execution_allowed_here(request),
    )
    return _status_response(
        request,
        resolved_project_id,
        request.app.state.auto_manager.get(resolved_project_id, record.id),
        status_code=202,
        clear_setup=True,
        refresh_history_index=True,
    )


@router.api_route(
    "/projects/{project_id}/auto-runs/{auto_id}",
    methods=["GET", "HEAD"],
    response_class=HTMLResponse,
)
async def auto_status(
    request: Request,
    project_id: str,
    auto_id: str,
) -> Response:
    project = request_project(request, project_id)
    resolved_project_id = project.id
    store = ProjectStore(project)
    record, reference = _load_auto_reference(store, auto_id)
    if isinstance(reference, str):
        if record.number is None:
            store.require_auto_migration_complete()
        assert record.number is not None
        return RedirectResponse(
            project_url(
                project.name,
                f"/auto-runs/{record.number}",
            ),
            status_code=302,
        )
    return _status_response(
        request,
        resolved_project_id,
        request.app.state.auto_manager.get(resolved_project_id, record.id),
    )


@router.get("/projects/{project_id}/auto-runs/{auto_id}/stream")
async def auto_stream(
    request: Request,
    project_id: str,
    auto_id: str,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
) -> EventSourceResponse:
    project = request_project(request, project_id)
    resolved_project_id = project.id
    record, _ = _load_auto_reference(ProjectStore(project), auto_id)
    request.app.state.auto_manager.get(resolved_project_id, record.id)

    async def events():
        async for event in request.app.state.auto_manager.subscribe(
            resolved_project_id,
            record.id,
            last_event_id,
        ):
            yield {
                "id": str(event.event_id),
                "event": event.kind,
                "data": json.dumps(
                    {"auto_id": event.auto_id, "status": event.status},
                    separators=(",", ":"),
                ),
            }

    return EventSourceResponse(events())


@router.post(
    "/projects/{project_id}/auto-runs/{auto_id}/stop",
    response_class=HTMLResponse,
)
async def stop_auto(
    request: Request,
    project_id: str,
    auto_id: str,
) -> HTMLResponse:
    project = request_project(request, project_id)
    resolved_project_id = project.id
    store = ProjectStore(project)
    stops = store.retired_runs_to_stop()
    if auto_id in stops or auto_id in stops.values():
        require_loopback_client(request, "Only this machine may stop a retired run.")
        async with request.app.state.locks.registry_project_sessions(resolved_project_id):
            from app.remove_build_runs import stop_retired_run

            if (request.app.state.manager.has_active_project(resolved_project_id)
                    or request.app.state.auto_manager.has_active_project(resolved_project_id)):
                raise ConflictError("project has active work")
            store = ProjectStore(request.app.state.registry.get(resolved_project_id))
            stop_retired_run(store, auto_id)
        return RedirectResponse(project_url(project.name, "/settings"), status_code=303)
    record, _ = _load_auto_reference(store, auto_id)
    record = await request.app.state.auto_manager.stop(
        resolved_project_id,
        record.id,
    )
    return _status_response(request, resolved_project_id, record)


@router.post(
    "/projects/{project_id}/auto-runs/{auto_id}/stop-after-turn",
    response_class=HTMLResponse,
)
async def stop_auto_after_turn(
    request: Request,
    project_id: str,
    auto_id: str,
) -> HTMLResponse:
    project = request_project(request, project_id)
    resolved_project_id = project.id
    record, _ = _load_auto_reference(ProjectStore(project), auto_id)
    record = await request.app.state.auto_manager.request_stop_after_turn(
        resolved_project_id,
        record.id,
    )
    return _status_response(request, resolved_project_id, record)


@router.post(
    "/projects/{project_id}/auto-runs/{auto_id}/stop-after-turn/cancel",
    response_class=HTMLResponse,
)
async def cancel_stop_auto_after_turn(
    request: Request,
    project_id: str,
    auto_id: str,
) -> HTMLResponse:
    project = request_project(request, project_id)
    resolved_project_id = project.id
    record, _ = _load_auto_reference(ProjectStore(project), auto_id)
    # Keep going is more turns, as Continue Auto is (review round 1).
    require_local_for_run(request, ProjectStore(project), record)
    record = await request.app.state.auto_manager.withdraw_stop_after_turn(
        resolved_project_id,
        record.id,
    )
    return _status_response(request, resolved_project_id, record)


@router.post(
    "/projects/{project_id}/auto-runs/{auto_id}/cycles",
    response_class=HTMLResponse,
)
async def extend_auto_cycles(
    request: Request,
    project_id: str,
    auto_id: str,
    additional_cycles: int = Form(...),
) -> HTMLResponse:
    project = request_project(request, project_id)
    resolved_project_id = project.id
    record, _ = _load_auto_reference(ProjectStore(project), auto_id)
    # More cycles is more shell time, as Continue Auto is (build runs included).
    require_local_for_run(request, ProjectStore(project), record)
    record = await request.app.state.auto_manager.extend_cycles(
        resolved_project_id,
        record.id,
        additional_cycles=additional_cycles,
    )
    return _status_response(request, resolved_project_id, record)


@router.post("/projects/{project_id}/auto-runs/{auto_id}/continue-here", response_class=HTMLResponse)
async def continue_here(
    request: Request, project_id: str, auto_id: str, agent: str = Query(...), address: str = Form(...),
) -> HTMLResponse:
    """The user agreed that one agent's work in this run goes to the new address of its model server."""

    project = request_project(request, project_id)
    record, _ = _load_auto_reference(ProjectStore(project), auto_id)
    require_local_for_run(request, ProjectStore(project), record)
    record = await request.app.state.auto_manager.continue_on_server(
        project.id, record.id, validate_id(agent, "session id"), address)
    chat = ProjectStore(project).load_session(agent)
    settled = moved(request.app.state.settings.home, chat.server, chat.server_url) is None
    return _status_response(request, project.id, record, keep_open=True, settled_agent=agent if settled else None)


@router.post(
    "/projects/{project_id}/auto-runs/{auto_id}/resume",
    response_class=HTMLResponse,
    status_code=202,
)
async def resume_auto(
    request: Request,
    project_id: str,
    auto_id: str,
    additional_cycles: int = Form(...),
    turn_timeout_seconds: int = Form(...),
    pause_on_blocking_questions: bool = Form(False),
    agreement_policy: str | None = Form(None),
    agreement_threshold: str = Form(""),
) -> HTMLResponse:
    project = request_project(request, project_id)
    resolved_project_id = project.id
    record, _ = _load_auto_reference(ProjectStore(project), auto_id)
    require_local_for_run(request, ProjectStore(project), record)
    # The form asks for cycles to add; the manager stores a cumulative limit.
    # Translate here so the two never have to mean the same number.
    cursor = reconstruct_resume_cursor(record)
    resume_cycle = max(cursor.current_cycle, 1)
    if resume_cycle > AUTO_MAX_LIFETIME_CYCLES:
        raise StorageError(
            "Auto run reached the lifetime cycle limit of "
            f"{AUTO_MAX_LIFETIME_CYCLES} and cannot continue"
        )
    max_additional_cycles = AUTO_MAX_LIFETIME_CYCLES - resume_cycle + 1
    if not 1 <= additional_cycles <= max_additional_cycles:
        raise StorageError(
            "Additional Auto cycles must be from 1 through "
            f"{max_additional_cycles} to continue this run"
        )
    max_cycles = resume_cycle + additional_cycles - 1
    record = await request.app.state.auto_manager.resume(
        resolved_project_id,
        record.id,
        max_cycles=max_cycles,
        turn_timeout_seconds=turn_timeout_seconds,
        pause_on_blocking_questions=pause_on_blocking_questions,
        agreement_policy=agreement_policy,
        agreement_threshold=_threshold(agreement_policy, agreement_threshold),
        local=code_execution_allowed_here(request),
    )
    return _status_response(
        request,
        resolved_project_id,
        record,
        status_code=202,
        refresh_history_index=True,
    )
