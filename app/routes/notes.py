"""The Chat page's notes box: guidance the user sends to an Auto run's agents."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from app.code_execution import note_run
from app.models import AutoRunRecord, Project, SessionConfig
from app.notes import NOTE_ID, NOTE_MAX_CHARS, Note, NoteStore, StaleNote, chat_note_store
from app.project_routing import request_project
from app.routes.auto import continue_cursor, project_auto_record
from app.routes.guards import require_local_for_agents, require_local_for_run
from app.security import (
    validate_field,
)
from app.storage import (
    TERMINAL_AUTO_STATUSES,
    ConflictError,
    NotFoundError,
    ProjectStore,
    validate_id,
)
from app.views import accepts_notes, auto_notes_context, chat_notes_context


router = APIRouter()

OTHER_RUN = "This page showed an earlier Auto run and is now up to date. Check your note, then send it again"
OTHER_RUN_NOTE = "This page showed an earlier Auto run and is now up to date. Check the notes, then try again"
IDLE_ONLY = "Notes can be edited only while no agent is running"


def _agent(store: ProjectStore, session_id: str) -> SessionConfig:
    """An agent of the project. A workflow's copy takes notes only on its task, where the check
    counts every agent of the run (R7)."""

    session = store.load_session(session_id)
    if session.workflow is not None:
        raise ConflictError("This conversation belongs to a workflow; write the note on its task")
    return session


def _outdated(detail: str, status_code: int = 409) -> HTTPException:
    """app.js re-reads the page on the trigger."""

    return HTTPException(status_code=status_code, detail=detail, headers={"HX-Trigger": "page-outdated"})


def _noted(store: ProjectStore, note_id: str, auto_id: str | None) -> tuple[Note, AutoRunRecord | None]:
    """The note and the run it belongs to; refused when the page showed the note under
    another run, as after a restore."""

    try:
        note = NoteStore(store.root).load().find(note_id)
    except NotFoundError as exc:
        raise _outdated(str(exc), 404) from exc
    owner = note_run(store, note.auto_run)
    if auto_id is not None and (owner is None or owner.id != auto_id):
        raise _outdated(OTHER_RUN_NOTE)
    return note, owner


def _render_list(request: Request, project: Project, record: AutoRunRecord | None = None) -> HTMLResponse:
    """`record`: the run whose list the page shows; else the one the project shows."""

    record = record or project_auto_record(request, project.id).record
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_auto_notes_list.html",
        # Out-of-band, so the list is found by id when the response lands: a
        # status update may have replaced the element this request started from.
        context={
            "project": project,
            **auto_notes_context(ProjectStore(project), record),
            "notes_oob": True,
        },
    )


@router.post("/projects/{project_id}/auto-notes", response_class=HTMLResponse)
async def post_note(
    request: Request,
    project_id: str,
    text: str = Form(...),
    target: str = Form("auto"),
    session_id: str | None = Form(None),
    auto_id: str | None = Form(None),
    must_read: bool = Form(False),
) -> HTMLResponse:
    text = validate_field(text, "Note", maximum=NOTE_MAX_CHARS)
    project = request_project(request, project_id)
    if target == "chat":  # one agent, no agreement to hold: `must_read` means nothing here
        return await _post_chat_note(request, project, session_id or "", text)
    async with request.app.state.locks.project_lock(project.id):
        record = project_auto_record(request, project.id).record
        if auto_id is not None and (record is None or record.id != auto_id):
            # Another run than the page showed, as after a restore: app.js re-reads the page on the
            # trigger and keeps the text (AR-15).
            raise _outdated(OTHER_RUN)
        if record is not None:
            # A note overrides the topic: the rule that guards starting or
            # continuing the run applies (build runs and code execution).
            require_local_for_run(request, ProjectStore(project), record)
        if not accepts_notes(record):
            raise ConflictError("no Auto run accepts notes; start Auto first")
        store = ProjectStore(project)
        # An ended run's note waits for Continue Auto. If the run can never
        # continue, the note is still kept, marked undelivered, not refused.
        undelivered = (
            record.status in TERMINAL_AUTO_STATUSES
            and continue_cursor(store, record) is None
        )
        NoteStore(store.root).add(text, auto_run=record.number, undelivered=undelivered, must_read=must_read)
    if must_read:
        _refresh_run(request, project, record.id)
    return _render_list(request, project)


def _refresh_run(request: Request, project: Project, auto_id: str) -> None:
    """The run's status names its unread must-read notes: open pages read it again."""

    request.app.state.auto_manager.publish_questions(project.id, auto_id)


@router.post("/projects/{project_id}/auto-notes/{note_id}/must-read", response_class=HTMLResponse)
async def set_must_read(
    request: Request, project_id: str, note_id: str, on: bool = Form(...), edits: int = Form(...),
    switches: int = Form(...), auto_id: str = Form(...),
) -> HTMLResponse:
    """The page sends the state it wants and the one it showed: a second click changes
    nothing, and an old page is refused and refreshed."""

    if not NOTE_ID.fullmatch(note_id):
        raise NotFoundError("note not found")
    project = request_project(request, project_id)
    async with request.app.state.locks.project_lock(project.id):
        store = ProjectStore(project)
        _, owner = _noted(store, note_id, auto_id)
        assert owner is not None  # `auto_id` named it
        require_local_for_run(request, store, owner)
        try:
            NoteStore(store.root).set_must_read(note_id, on, edits=edits, switches=switches)
        except ConflictError as exc:  # settled or changed since the page showed it
            raise _outdated(str(exc)) from exc
    _refresh_run(request, project, owner.id)
    return _render_list(request, project, owner)


@router.post("/projects/{project_id}/auto-notes/{note_id}/delete", response_class=HTMLResponse)
async def delete_note(
    request: Request, project_id: str, note_id: str, auto_id: str | None = Form(None),
    edits: int | None = Form(None), switches: int | None = Form(None),
) -> HTMLResponse:
    if not NOTE_ID.fullmatch(note_id):
        raise NotFoundError("note not found")
    project = request_project(request, project_id)
    async with request.app.state.locks.project_lock(project.id):
        store = ProjectStore(project)
        note, owner = _noted(store, note_id, auto_id)
        held = note.must_read and note.status == "pending" and owner is not None
        if held:
            # Deleting it lets the run end, so the rule for sending a note applies (AP-D9).
            require_local_for_run(request, store, owner)
            if edits is None or switches is None:
                raise _outdated(str(StaleNote(note_id)))  # a page from before must-read notes
        try:
            NoteStore(store.root).delete(note_id, edits=edits, switches=switches)
        except ConflictError as exc:  # settled or changed since the page showed it
            raise _outdated(str(exc)) from exc
    if held:
        _refresh_run(request, project, owner.id)
    return _render_list(request, project, owner if auto_id is not None else None)


def _require_project_idle(request: Request, store: ProjectStore, project_id: str) -> None:
    if (
        request.app.state.manager.has_active_project(project_id)
        or request.app.state.auto_manager.has_active_project(project_id)
        or request.app.state.workflow_manager.has_active_project(project_id)
    ):
        raise ConflictError(IDLE_ONLY)
    try:
        request.app.state.manager.require_all_quiescent_locked(store, project_id)
    except ConflictError as exc:
        raise ConflictError(IDLE_ONLY) from exc


@asynccontextmanager
async def _idle_project(request: Request, project: Project) -> AsyncIterator[ProjectStore]:
    """Every lock a turn takes to start, held while nothing runs: no agent
    can read a note halfway through its edit."""

    session_ids = [session.id for session in ProjectStore(project).list_sessions()]
    async with request.app.state.locks.registry_project_sessions(project.id, session_ids):
        store = ProjectStore(request.app.state.registry.get(project.id))
        if sorted(session.id for session in store.list_sessions()) != sorted(session_ids):
            raise ConflictError("Agents changed while editing; try again")
        _require_project_idle(request, store, project.id)
        yield store


@router.post("/projects/{project_id}/auto-notes/{note_id}/edit", response_class=HTMLResponse)
async def edit_note(
    request: Request, project_id: str, note_id: str, text: str = Form(...)
) -> HTMLResponse:
    if not NOTE_ID.fullmatch(note_id):
        raise NotFoundError("note not found")
    text = validate_field(text, "Note", maximum=NOTE_MAX_CHARS)
    project = request_project(request, project_id)
    async with _idle_project(request, project) as store:
        owner = note_run(store, NoteStore(store.root).load().find(note_id).auto_run)
        if owner is not None:
            require_local_for_run(request, store, owner)
        NoteStore(store.root).edit(note_id, text)
    return _render_list(request, project, owner)


def _render_chat_list(request: Request, project: Project, session_id: str) -> HTMLResponse:
    store = ProjectStore(project)
    record = project_auto_record(request, project.id).record
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_chat_notes_list.html",
        # Out-of-band, like the Auto list: found by id when the response lands.
        context={
            "project": project,
            **chat_notes_context(
                store,
                store.load_session(session_id),
                auto_active=store.active_auto_run_id() is not None,
                auto_open=accepts_notes(record),
            ),
            "notes_oob": True,
        },
    )


@router.get("/projects/{project_id}/sessions/{session_id}/chat-notes", response_class=HTMLResponse)
async def chat_notes_list(request: Request, project_id: str, session_id: str) -> HTMLResponse:
    validate_id(session_id, "session id")
    return _render_chat_list(request, request_project(request, project_id), session_id)


async def _post_chat_note(
    request: Request, project: Project, session_id: str, text: str
) -> HTMLResponse:
    """A note to the selected agent's running chat reply (design B)."""

    validate_id(session_id, "session id")
    async with request.app.state.locks.sessions(project.id, [session_id]):
        store = ProjectStore(project)
        session = _agent(store, session_id)
        require_local_for_agents(request, store, [session.id])
        # The page sent "chat" because it showed a reply; if that reply has
        # ended, refuse rather than send the note somewhere else.
        if not request.app.state.manager.replying(project.id, session_id):
            raise ConflictError(f"{session.name} is not replying; send a message instead")
        chat_note_store(store, session_id).add(text, name=session.name)
    return _render_chat_list(request, project, session_id)


@router.post(
    "/projects/{project_id}/sessions/{session_id}/chat-notes/{note_id}/delete",
    response_class=HTMLResponse,
)
async def delete_chat_note(
    request: Request, project_id: str, session_id: str, note_id: str
) -> HTMLResponse:
    validate_id(session_id, "session id")
    if not NOTE_ID.fullmatch(note_id):
        raise NotFoundError("note not found")
    project = request_project(request, project_id)
    async with request.app.state.locks.sessions(project.id, [session_id]):
        store = ProjectStore(project)
        _agent(store, session_id)
        chat_note_store(store, session_id).delete(note_id)
    return _render_chat_list(request, project, session_id)


@router.post(
    "/projects/{project_id}/sessions/{session_id}/chat-notes/{note_id}/edit",
    response_class=HTMLResponse,
)
async def edit_chat_note(
    request: Request, project_id: str, session_id: str, note_id: str, text: str = Form(...)
) -> HTMLResponse:
    validate_id(session_id, "session id")
    if not NOTE_ID.fullmatch(note_id):
        raise NotFoundError("note not found")
    text = validate_field(text, "Note", maximum=NOTE_MAX_CHARS)
    project = request_project(request, project_id)
    async with _idle_project(request, project) as store:
        _agent(store, session_id)  # an unknown agent is a 404
        require_local_for_agents(request, store, [session_id])
        chat_note_store(store, session_id).edit(note_id, text)
    return _render_chat_list(request, project, session_id)
