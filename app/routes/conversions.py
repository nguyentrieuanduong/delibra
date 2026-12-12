"""The Chat page's Conversions panel: requested files and downloads, the queue, Cancel."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
import re
import time
import unicodedata

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from starlette.requests import ClientDisconnect
from fastapi.responses import HTMLResponse, JSONResponse

from app import converter_env
from app.convert_store import ACTIVE, ConversionStore
from app.download_rules import RequestError, parse_convert_request
from app.download_manager import conversion_state, unlock_target
from app.download_store import DownloadStore
from app.models import Project
from app.platform_support import converter_refusal, turn_download_policy
from app.project_routing import request_project
from app.security import is_loopback_client, require_loopback_client
from app.storage import RESERVED_SHARED_ROOTS, open_project_file, NotFoundError, ProjectStore, StorageError

router = APIRouter()
_CONVERSION_ID = re.compile(r"[CD][1-9][0-9]{0,8}")
CONVERSIONS_SHOWN = 50
RETRYABLE = ("cancelled", "failed")  # a download's conversion; a requested file is simply asked for again


def plain_text(value: str) -> str:
    """`value` with control and format characters (newlines, escapes, bidi marks) as
    spaces: for the Cancel confirmation and the button's label (security review)."""

    return "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in value)


@dataclass(frozen=True)
class ConversionRow:
    id: str
    origin: str  # "request" (an agent asked for a project file) or "download"
    path: str
    state: str
    reason: str | None
    output: str | None
    updated_at: str
    manual: bool = False
    unlock_revision: str | None = None
    unlock_destination: str | None = None
    position: int | None = None  # 1 is next; queued only
    started_at: float | None = None  # epoch seconds; converting only
    limit: float | None = None  # seconds, once the file type is known
    cancelling: bool = False  # cancelled; its worker has not ended yet

    @property
    def shown_path(self) -> str:
        return plain_text(self.path)

    @property
    def elapsed(self) -> float:
        """Seconds since it took the slot, to 0.1 s: the page counts on from it."""

        return round(max(0.0, time.time() - self.started_at), 1) if self.started_at is not None else 0.0


def _rows(store: ProjectStore, project: Project, folder: str, selected: converter_env.Selected | None) -> tuple[list[ConversionRow] | None, list[ConversionRow] | None]:
    """(requested files, download conversions); None for a store that is unreadable."""

    def unlock_fields(record) -> dict[str, str]:
        target = unlock_target(project, record, folder, selected)
        if not target:
            return {}
        return {"unlock_revision": target.revision, "unlock_destination": plain_text(target.destination)}

    try:
        requested = [
            ConversionRow(r.id, "request", r.path, r.state, r.reason, r.output, r.updated_at, manual=r.manual, **unlock_fields(r))
            for r in ConversionStore(store.root).load()
        ]
    except StorageError:
        requested = None
    try:
        downloads = [
            ConversionRow(r.id, "download", r.path or "", r.convert_state, r.convert_reason, r.converted_path,
                          r.updated_at, **unlock_fields(r))
            for r in DownloadStore(store.root).load().requests if r.convert_state is not None
        ]
    except StorageError:
        downloads = None
    return requested, downloads


def _downloads_revision(store: ProjectStore) -> tuple[int, str]:
    book = DownloadStore(store.root).load()
    return book.revision, book.epoch


def conversions_revision(request: Request, store: ProjectStore) -> tuple[int, str]:
    """One number for the panel: both stores and the server's queue each only grow, so
    any change makes the sum newer; the epoch changes when any of them restarts."""

    manager = request.app.state.download_manager
    parts = [manager.conversion_queue_revision() if manager is not None else (0, "")]
    for read in (_downloads_revision, lambda s: ConversionStore(s.root).revision()):
        try:
            parts.append(read(store))
        except StorageError:
            parts.append((0, ""))
    return sum(number for number, _epoch in parts), ".".join(epoch for _number, epoch in parts)


def conversions_panel_context(request: Request, project: Project) -> dict:
    store = ProjectStore(project)
    policy = store.coding_policy().downloads
    local = is_loopback_client(request)
    selected = converter_env.current_state().selected if local and policy.convert and not converter_refusal() else None
    requested, downloads = _rows(store, project, policy.folder, selected)
    manager = request.app.state.download_manager
    jobs = manager.conversion_jobs(store.root) if manager is not None else {}
    rows = []
    for row in [*(requested or []), *(downloads or [])]:
        job = jobs.get(row.id) if row.state in ACTIVE else None
        if job is not None:
            row = replace(row, position=job.position, started_at=job.started_at, limit=job.limit,
                          cancelling=job.cancelling)
        rows.append(row)
    active = sorted((r for r in rows if r.state in ACTIVE),
                    key=lambda r: (r.state != "converting", r.position or 0))
    ended = sorted((r for r in rows if r.state not in ACTIVE), key=lambda r: r.updated_at, reverse=True)
    revision, epoch = conversions_revision(request, store)
    return {
        "project": project,
        "rows": [*active, *ended][:CONVERSIONS_SHOWN],
        "converting_count": sum(1 for r in active if r.state == "converting"),
        "queued_count": sum(1 for r in active if r.state == "queued"),
        "requests_unreadable": requested is None,
        "downloads_unreadable": downloads is None,
        # Ubuntu U1: the saved switch, unless this OS cannot run the converter (then why not).
        "convert_enabled": turn_download_policy(store.coding_policy().downloads).convert,
        "convert_unavailable": converter_refusal(),
        "slot_busy": manager is not None and manager.conversion_slot_busy_elsewhere(),
        "retryable": RETRYABLE,
        "local": local,
        "revision": revision,
        "epoch": epoch,
    }


def _render_list(request: Request, project: Project) -> HTMLResponse:
    # The summary's counts sit outside the list: refresh them out of band.
    context = {"conversions_panel": conversions_panel_context(request, project), "project": project,
               "oob_summary": True}
    return request.app.state.templates.TemplateResponse(
        request=request, name="_conversions_list.html", context=context
    )


@router.get("/projects/{project_id}/conversions/list", response_class=HTMLResponse)
async def conversions_list(request: Request, project_id: str) -> HTMLResponse:
    return _render_list(request, request_project(request, project_id))


def _known(store: ProjectStore, cid: str) -> bool:
    return _CONVERSION_ID.fullmatch(cid) is not None and conversion_state(store.root, cid) is not None


@router.post("/projects/{project_id}/conversions/{cid}/cancel", response_class=HTMLResponse)
async def cancel_conversion(request: Request, project_id: str, cid: str):
    # This machine only, the same rule as every Downloads action.
    require_loopback_client(request, "Only this machine may cancel conversions")
    project = request_project(request, project_id)
    store = ProjectStore(project)
    try:
        if not _known(store, cid):
            raise NotFoundError("conversion not found")
        await request.app.state.download_manager.cancel_conversion(store.root, cid)
    except NotFoundError:
        raise
    except StorageError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    return _render_list(request, project)


@router.post("/projects/{project_id}/conversions/{rid}/retry", response_class=HTMLResponse)
async def retry_conversion(request: Request, project_id: str, rid: str):
    """Convert a download again after its conversion was cancelled or failed."""

    require_loopback_client(request, "Only this machine may retry conversions")
    project = request_project(request, project_id)
    store = ProjectStore(project)
    try:
        if not rid.startswith("D") or not _known(store, rid):
            raise NotFoundError("conversion not found")
        if (refusal := converter_refusal()) is not None:
            raise StorageError(refusal)
        if not store.coding_policy().downloads.convert:
            raise StorageError("Document conversion is off for this project (Settings → General)")
        request.app.state.download_manager.retry_conversion(store.project_path, store.root, rid, project.id)
    except NotFoundError:
        raise
    except StorageError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    return _render_list(request, project)


@router.post("/projects/{project_id}/conversions/manual", response_class=HTMLResponse)
async def manual_conversion(request: Request, project_id: str):
    require_loopback_client(request, "Only this machine may convert files")
    form = await request.form()
    project = request_project(request, project_id)
    store = ProjectStore(project)
    policy = store.coding_policy().downloads
    if converter_refusal() or not policy.convert:
        return JSONResponse({"detail": "Document conversion is unavailable"}, status_code=409)
    try:
        if len(form.multi_items()) != 1 or not isinstance(form.get("path"), str):
            raise RequestError("Expected one path")
        path = parse_convert_request(json.dumps({"path": form["path"]}, ensure_ascii=False).encode())
        if any(part.casefold() in RESERVED_SHARED_ROOTS or part in ("", ".", "..") for part in path.split("/")):
            raise RequestError("Invalid file")
        os.close(open_project_file(store.project_path, path))
    except (ValueError, StorageError, OSError):
        return JSONResponse({"detail": "Invalid project file"}, status_code=422)
    try:
        request.app.state.download_manager.convert_manual(
            store.project_path, store.root, project.id, policy.folder, path)
    except StorageError:
        return JSONResponse({"detail": "Conversion unavailable or already in progress"}, status_code=409)
    return _render_list(request, project)


async def read_secret(request: Request) -> bytearray:
    if request.headers.get("content-type") != "application/octet-stream":
        raise HTTPException(415, "Invalid PDF input")
    if len(request.headers.getlist("content-type")) != 1 or len(request.headers.getlist("content-length")) != 1:
        raise HTTPException(422)
    size = request.headers.get("content-length", "")
    if not re.fullmatch(r"[1-9][0-9]{0,2}", size) or int(size) > 512:
        raise HTTPException(422, "Invalid PDF input")
    secret = bytearray()
    try:
        async for chunk in request.stream():
            if len(secret) + len(chunk) > int(size):
                raise HTTPException(422, "Invalid PDF input")
            secret.extend(chunk)
        if len(secret) != int(size):
            raise HTTPException(422, "Invalid PDF input")
        secret.decode("utf-8")
        return secret
    except BaseException:
        secret[:] = bytes(len(secret))
        raise


@router.post("/projects/{project_id}/conversions/{cid}/unlock")
async def unlock_pdf(request: Request, project_id: str, cid: str) -> Response:
    def reply(status: int, message: str = "") -> Response:
        return Response(message, status_code=status, headers={"Cache-Control": "no-store"})

    if not is_loopback_client(request):
        return reply(403)
    if request.scope.get("query_string"):
        return reply(422)
    revision = request.headers.get("x-conversion-revision", "")
    if len(request.headers.getlist("x-conversion-revision")) != 1 or not re.fullmatch("[0-9a-f]{64}", revision):
        return reply(422)
    manager = request.app.state.download_manager
    try:
        project = request_project(request, project_id)
        if not _known(ProjectStore(project), cid):
            return reply(409, "stale")
        refusal, _ = manager.unlock_candidate(project, cid, revision)
        if refusal:
            return reply(409, refusal)
        secret = await read_secret(request)
    except HTTPException as exc:
        return reply(exc.status_code)
    except (UnicodeError, ClientDisconnect):
        return reply(422)
    except (OSError, StorageError):
        return reply(409, "stale")
    accepted = False
    try:
        if request_project(request, project_id) != project:
            return reply(409, "stale")
        refusal = await manager.start_unlock(project, cid, revision, secret)
        accepted = refusal is None
        return reply(202) if accepted else reply(409, refusal)
    except Exception:
        return reply(409, "disabled")
    finally:
        if not accepted:
            secret[:] = bytes(len(secret))
        del secret
