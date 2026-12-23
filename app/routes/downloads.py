"""The Chat page's Downloads panel: list and actions (its live events: app/routes/events.py)."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Literal
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from app.download_store import DownloadBook, DownloadRecord, DownloadStore
from app.models import Project
from app.project_routing import request_project
from app.routes.files import attachment_response, refuse_other_sites
from app.security import RequestBodyTooLarge, is_loopback_client
from app.storage import NotFoundError, ProjectStore, StorageError, project_path_parts, writable_root_parts

router = APIRouter()
_DOWNLOAD_ID = re.compile(r"D[1-9][0-9]{0,8}")


def downloads_panel_context(request: Request, project: Project) -> dict:
    store = ProjectStore(project)
    # Awaiting, then flagged (both need the user), then newest first; sorted() is stable.
    try:
        book = DownloadStore(store.root).load()
    except StorageError:
        # Never take the Chat page down with it; Auto turns commits off (B5).
        book, unreadable = DownloadBook(), True
    else:
        unreadable = False
    records = sorted(reversed(book.requests), key=lambda r: 0 if r.state == "awaiting" else 1 if r.can_allow else 2)
    return {
        "project": project,
        "unreadable": unreadable,
        "revision": book.revision,
        "epoch": book.epoch,
        "downloads": records,
        "awaiting_count": sum(1 for r in records if r.state == "awaiting"),
        "flagged_count": sum(1 for r in records if r.can_allow),
        "downloads_enabled": store.coding_policy().downloads.enabled,
    }


def _require_local(request: Request) -> None:
    # Downloads reach any public host from this machine, outside the sandbox.
    if not is_loopback_client(request):
        raise HTTPException(
            status_code=403,
            detail="Only this machine may act on downloads or reveal their URLs",
        )


def _render(request: Request, name: str, context: dict) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request=request, name=name, context=context
    )


def _record(project: Project, rid: str):
    if not _DOWNLOAD_ID.fullmatch(rid):
        raise NotFoundError("download not found")
    for record in DownloadStore(ProjectStore(project).root).load().requests:
        if record.id == rid:
            return record
    raise NotFoundError("download not found")


@router.get("/projects/{project_id}/downloads", response_class=HTMLResponse)
async def downloads_panel(request: Request, project_id: str) -> HTMLResponse:
    project = request_project(request, project_id)
    return _render(request, "_downloads_panel.html", downloads_panel_context(request, project))


@router.get("/projects/{project_id}/downloads/list", response_class=HTMLResponse)
async def downloads_list(request: Request, project_id: str) -> HTMLResponse:
    project = request_project(request, project_id)
    return _render(request, "_downloads_list.html", _list_context(request, project))


@router.get("/projects/{project_id}/downloads/{rid}/url", response_class=PlainTextResponse)
async def download_full_url(request: Request, project_id: str, rid: str) -> PlainTextResponse:
    """The raw URL and the model's note, never on ordinary surfaces (B3)."""

    _require_local(request)
    record = _record(request_project(request, project_id), rid)
    note = (
        f"\n\nModel check note (untrusted model text): {record.check_note}"
        if record.check_note
        else ""
    )
    return PlainTextResponse(record.url + note)


def _list_context(request: Request, project: Project) -> dict:
    # The summary's awaiting count sits outside the list: refresh it out of band.
    return {**downloads_panel_context(request, project), "oob_summary": True}


async def _act(request: Request, project_id: str, rid: str | None, action: str):
    _require_local(request)
    project = request_project(request, project_id)
    store = ProjectStore(project)
    manager = request.app.state.download_manager
    try:
        if rid is None:
            manager.approve_all(store.project_path, store.root, project.id)
        else:
            _record(project, rid)
            getattr(manager, action)(store.project_path, store.root, rid, project.id)
    except NotFoundError:
        raise
    except StorageError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    return _render(request, "_downloads_list.html", _list_context(request, project))


@router.post("/projects/{project_id}/downloads/approve-all", response_class=HTMLResponse)
async def approve_all_downloads(request: Request, project_id: str) -> HTMLResponse:
    return await _act(request, project_id, None, "approve_all")


@router.post("/projects/{project_id}/downloads/{rid}/approve", response_class=HTMLResponse)
async def approve_download(request: Request, project_id: str, rid: str) -> HTMLResponse:
    return await _act(request, project_id, rid, "approve")


@router.post("/projects/{project_id}/downloads/{rid}/refuse", response_class=HTMLResponse)
async def refuse_download(request: Request, project_id: str, rid: str) -> HTMLResponse:
    return await _act(request, project_id, rid, "refuse")


@router.post("/projects/{project_id}/downloads/{rid}/allow", response_class=HTMLResponse)
async def allow_download(request: Request, project_id: str, rid: str) -> HTMLResponse:
    return await _act(request, project_id, rid, "allow")


@router.post("/projects/{project_id}/downloads/{rid}/retry", response_class=HTMLResponse)
async def retry_download(request: Request, project_id: str, rid: str) -> HTMLResponse:
    return await _act(request, project_id, rid, "retry")


@router.post("/projects/{project_id}/downloads/{rid}/file")
async def add_download_file(request: Request, project_id: str, rid: str) -> Response:
    """The user's own copy of a file Delibra could not get. The body is the file itself, so
    it streams into the project without a second copy; its name comes in a header."""

    _require_local(request)
    project = request_project(request, project_id)
    store = ProjectStore(project)
    manager = request.app.state.download_manager
    _record(project, rid)
    try:
        name = unquote(request.headers.get("x-file-name", ""), errors="strict").strip()[:1024]
    except UnicodeDecodeError:
        return JSONResponse({"detail": "The file name cannot be read"}, status_code=422)
    try:
        record = manager.claim_file(store.project_path, store.root, rid, name)
    except StorageError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    try:
        await manager.add_file(project.id, store.project_path, store.root, record, name,
                               request.headers.get("content-length", ""), request.stream())
    except RequestBodyTooLarge:
        return JSONResponse({"detail": "file is over the 100 MB limit"}, status_code=413)
    except StorageError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    finally:
        manager.drop_claim(store.root, rid)
    return Response(status_code=204)  # the page refreshes its list


@router.get("/projects/{project_id}/downloads/{rid}/page/{part}")
async def captured_page_file(
    request: Request, project_id: str, rid: str, part: Literal["finished", "copy", "original"]
) -> Response:
    """One file of a captured page, as an attachment, on this machine only: the file panel
    serves no web page to anyone, and that stays so (DL2, step 4)."""

    _require_local(request)
    refuse_other_sites(request)
    project = request_project(request, project_id)
    record = _record(project, rid)
    path = _page_path(record, part)
    if path is None:
        raise HTTPException(status_code=404, detail="file not found")
    return attachment_response(Path(project.path), path)


def _page_path(record: DownloadRecord, part: str) -> str | None:
    """The file `record` names for `part`. A record can be edited, so only a visible file below a
    folder downloads may use counts, of the kind Delibra saved (a server's file may have any name)."""

    if record.capture is None:
        return None
    file = {"path": record.path} if part == "finished" else record.capture["copy" if part == "copy" else "source"]
    path = file and file["path"]
    if not isinstance(path, str) or not path.lower().endswith({"finished": ".html", "copy": ".mhtml", "original": ""}[part]):
        return None
    try:
        folder, parts = writable_root_parts(record.folder), project_path_parts(path)
    except StorageError:
        return None
    inside = parts[len(folder):]
    if parts[: len(folder)] != folder or not inside or any(name.startswith(".") for name in inside):
        return None
    return path
