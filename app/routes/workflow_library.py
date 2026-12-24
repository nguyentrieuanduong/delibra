"""The global workflow library and editor (Settings → Workflows), this machine only."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.datastructures import UploadFile

from app.routes.settings import GLOBAL_TABS, _require_local, _sentence, _settings_page
from app.storage import StorageError
from app.workflow_form import edit, editor_view, new_workflow, parse_form
from app.workflow_library import WorkflowLibrary
from app.workflows import BUILT_IN_IDS, Workflow, WorkflowError, copy_workflow

router = APIRouter()
LIBRARY_URL = "/settings/workflows"


def _library(request: Request) -> WorkflowLibrary:
    return WorkflowLibrary(request.app.state.settings.home)


def _editor(request: Request, draft: dict[str, Any], *, fragment: bool = False, error: str | None = None,
            status_code: int = 200) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request=request, name="_workflow_form.html" if fragment else "workflow_editor.html", status_code=status_code,
        context={**editor_view(draft), "read_only": draft["id"] in BUILT_IN_IDS, "error": error,
                 "tab": "workflows", "settings_tabs": GLOBAL_TABS},
    )


@router.post(LIBRARY_URL)
async def create_workflow(request: Request, name: str = Form("")):
    _require_local(request)
    try:
        workflow = Workflow.from_dict(new_workflow(name))
        async with request.app.state.global_settings_lock:
            await asyncio.to_thread(_library(request).save, workflow)
    except (WorkflowError, StorageError) as exc:
        settings = request.app.state.settings
        return _settings_page(
            request, "workflows", None, settings.allowed_clients, settings.allowed_hosts,
            error=f"Nothing was saved: {_sentence(str(exc))}", status_code=422, workflow_name_typed=name)
    return RedirectResponse(f"{LIBRARY_URL}/{workflow.id}", status_code=303)


# Not under LIBRARY_URL: "import" could be a workflow's id there.
@router.post("/settings/workflow-import")
async def import_workflow(request: Request):
    _require_local(request)
    try:
        async with request.form(max_files=1) as form:
            file = form.get("file")
            if not isinstance(file, UploadFile):
                raise WorkflowError("choose a workflow file")
            content = await file.read()
        async with request.app.state.global_settings_lock:
            workflow = await asyncio.to_thread(_library(request).add, content)
    except (WorkflowError, StorageError) as exc:
        settings = request.app.state.settings
        return _settings_page(
            request, "workflows", None, settings.allowed_clients, settings.allowed_hosts,
            error=f"Nothing was imported: {_sentence(str(exc))}", status_code=422)
    return RedirectResponse(f"{LIBRARY_URL}/{workflow.id}", status_code=303)


@router.get(LIBRARY_URL + "/{workflow_id}", response_class=HTMLResponse)
async def edit_workflow(request: Request, workflow_id: str):
    _require_local(request)
    workflow = await asyncio.to_thread(_library(request).get, workflow_id)
    return _editor(request, workflow.to_dict())


@router.post(LIBRARY_URL + "/{workflow_id}/draft", response_class=HTMLResponse)
async def change_draft(request: Request, workflow_id: str):
    """One edit button: the form comes back changed; nothing is saved."""

    _require_local(request)
    form = await request.form()
    try:
        draft = parse_form(workflow_id, form)
        edit(draft, str(form.get("operation", "refresh")))
    except WorkflowError as exc:
        raise StorageError(_sentence(str(exc))) from exc
    return _editor(request, draft, fragment=True)


@router.post(LIBRARY_URL + "/{workflow_id}", response_class=HTMLResponse)
async def save_workflow(request: Request, workflow_id: str):
    _require_local(request)
    library = _library(request)
    await asyncio.to_thread(library.get, workflow_id)  # deleted in another tab: do not bring it back
    draft: dict[str, Any] | None = None
    try:
        draft = parse_form(workflow_id, await request.form())
        async with request.app.state.global_settings_lock:
            await asyncio.to_thread(library.save, Workflow.from_dict(draft))
    except (WorkflowError, StorageError) as exc:
        if draft is None:
            raise StorageError(_sentence(str(exc))) from exc
        return _editor(request, draft, error=f"Nothing was saved: {_sentence(str(exc))}", status_code=422)
    return RedirectResponse(f"{LIBRARY_URL}/{workflow_id}", status_code=303)


@router.post(LIBRARY_URL + "/{workflow_id}/copy")
async def copy_saved_workflow(request: Request, workflow_id: str):
    _require_local(request)
    library = _library(request)

    def copy() -> Workflow:
        source = library.get(workflow_id)
        made = copy_workflow(source, library.free_name(source.name))
        library.save(made)
        return made

    async with request.app.state.global_settings_lock:
        made = await asyncio.to_thread(copy)
    return RedirectResponse(f"{LIBRARY_URL}/{made.id}", status_code=303)


@router.post(LIBRARY_URL + "/{workflow_id}/delete")
async def delete_workflow(request: Request, workflow_id: str):
    _require_local(request)
    async with request.app.state.global_settings_lock:
        await asyncio.to_thread(_library(request).delete, workflow_id)
    return RedirectResponse(LIBRARY_URL, status_code=303)
