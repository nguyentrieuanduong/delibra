"""Preview and restore a Clear-and-reset archive (AR), from this machine only."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import pi_sessions, restore
from app.models import Project
from app.pi_turns import known_servers
from app.project_routing import request_project
from app.restore_gate import closed_response
from app.routes.projects import render_project_settings, sentence
from app.security import require_loopback_client
from app.storage import ConflictError, NotFoundError, ProjectStore, StorageError
from app.urls import project_url

router = APIRouter()
LOGGER = logging.getLogger(__name__)
ONLY_HERE = "Only this machine can restore an archive"


@router.get("/projects/{project_id}/reset/archives/{name}", response_class=HTMLResponse)
async def preview_archive(request: Request, project_id: str, name: str, level: str | None = None) -> HTMLResponse:
    require_loopback_client(request, ONLY_HERE)
    project = request_project(request, project_id)
    # Counted until its thread ends, also when the page is closed: it reads what a restore replaces.
    shown = await request.app.state.restore_gate.read(
        project.id, asyncio.to_thread(
            restore.preview, ProjectStore(project), name, level, servers=known_servers(request.app.state.settings.home)))
    return request.app.state.templates.TemplateResponse(
        request=request, name="_archive_preview.html", context={"project": project, "preview": shown},
    )


def _refuse_active(app, project: Project) -> None:
    if any(manager.has_active_project(project.id) for manager in
           (app.state.manager, app.state.auto_manager, app.state.workflow_manager)):
        raise ConflictError("the project has active agent work")


async def _restore(app, project: Project, name: str, level: str, token: str, accept_unknown: bool) -> str:
    gate = app.state.restore_gate
    _refuse_active(app, project)  # at once, not after waiting for the page that shows the run
    await gate.close(project.id)
    try:
        backup = await _restore_closed(app, project, name, level, token, accept_unknown)
    except restore.RecoveryRequired as exc:
        gate.block(project.id, str(exc))
        raise
    except BaseException:
        gate.open(project.id)
        raise
    gate.count_restore(project.id)
    app.state.notices.forget(project.id)
    gate.open(project.id)
    return backup


async def _restore_closed(app, project: Project, name: str, level: str, token: str, accept_unknown: bool) -> str:
    session_ids = [session.id for session in await asyncio.to_thread(ProjectStore(project).list_all_sessions)]
    async with app.state.locks.registry_project_sessions(project.id, session_ids):
        _refuse_active(app, project)
        project = app.state.registry.get(project.id)
        store = ProjectStore(project)
        app.state.manager.require_all_quiescent_locked(store, project.id)
        prepared = await asyncio.to_thread(
            restore.prepare, store, name, level, token, accept_unknown=accept_unknown,
            servers=known_servers(app.state.settings.home),
        )
        await asyncio.to_thread(restore.swap, prepared)
        await asyncio.to_thread(pi_sessions.forget, app.state.settings.home, project=project.id)  # no agent goes on with one
        try:
            await asyncio.to_thread(restore.finish, prepared)
        except restore.RecoveryRequired:
            raise
        except (OSError, StorageError):
            # The restore is complete; the next start removes the leftovers.
            LOGGER.exception("Removing restore leftovers failed for project %s", project.id)
        return prepared.backup.name


@router.post("/projects/{project_id}/reset/restore")
async def restore_archive(
    request: Request, project_id: str, name: str = Form(...), level: str = Form(...), token: str = Form(...),
    accept_unknown: bool = Form(False),
):
    require_loopback_client(request, ONLY_HERE)
    project = request_project(request, project_id)
    tasks = request.app.state.restore_tasks
    task = asyncio.create_task(
        _restore(request.app, project, name, level, token, accept_unknown),
        name=f"delibra-restore-{project.id}",
    )
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    try:
        # A closed browser must not stop it half way; shutdown waits for it.
        backup = await asyncio.shield(task)
    except NotFoundError:
        raise
    except restore.RecoveryRequired:
        return closed_response(request.scope, request.app.state.restore_gate.reason(project.id))
    except StorageError as exc:
        gate = request.app.state.restore_gate
        if (closed := gate.reason(project.id)) is not None:  # by another restore: its page may not be drawn
            return closed_response(request.scope, closed)
        reason = sentence(str(exc).removeprefix("Nothing was restored: "))
        return await gate.read(project.id, render_project_settings(
            request, project, tab="reset", error=f"Nothing was restored: {reason}",
            status_code=409 if isinstance(exc, ConflictError) else 422,
        ))
    return RedirectResponse(project_url(project.name, f"/settings/reset?restored={backup}"), status_code=303)
