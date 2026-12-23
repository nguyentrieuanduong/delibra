"""Read-only project file browser routes."""

from __future__ import annotations

from collections.abc import Iterator
from html import escape
import os
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from app.attachments import attachment_disposition
from app.download_rules import safe_name
from app.image_view import MEDIA_TYPES, ImageRefused, ImageWaiting, image_kind
from app.security import is_loopback_client
from app.platform_support import converter_refusal
from app.project_routing import request_project
from app.storage import (
    ProjectStore,
    ProjectFileDisplayError,
    ProjectFileSecurityError,
    list_project_directory,
    open_project_file,
    project_path_parts,
    read_project_file,
)
from app.structured import StructuredKind, pretty_structured_text
from app.urls import image_url, project_url


router = APIRouter()
TEXT_EXTENSIONS = frozenset(
    {
        ".csv",
        ".json",
        ".log",
        ".markdown",
        ".md",
        ".py",
        ".toml",
        ".txt",
        ".yaml",
        ".yml",
    }
)
# Documents the panel offers to download (user, 2026-12-09: "markdown/text, PDF,
# microsoft office, ..."), besides the text and image types it shows. Anything
# else (.env, keys, archives, scripts) is never served: LAN clients see the panel.
DOCUMENT_EXTENSIONS = frozenset(
    {
        ".doc", ".docx", ".epub", ".odp", ".ods", ".odt", ".pdf",
        ".ppt", ".pptx", ".rtf", ".tsv", ".xls", ".xlsx",
    }
)
DOWNLOAD_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": "sandbox; default-src 'none'",
}
STRUCTURED_EXTENSIONS: dict[str, StructuredKind] = {
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
}


def _listing_url(project_name: str, path: str) -> str:
    query = urlencode({"path": path})
    return project_url(project_name, f"/files?{query}")


def _view_url(project_name: str, path: str) -> str:
    query = urlencode({"path": path})
    return project_url(project_name, f"/files/view?{query}")


def _focus_url(project_name: str, path: str) -> str:
    query = urlencode({"path": path})
    return project_url(project_name, f"/files/focus?{query}")


def downloadable(path: str) -> bool:
    suffix = PurePosixPath(path).suffix
    # ASCII only: "ſ" and the Kelvin sign casefold to "s" and "k" (review round 1, S1).
    if not suffix.isascii():
        return False
    suffix = suffix.lower()
    return suffix in TEXT_EXTENSIONS or suffix in DOCUMENT_EXTENSIONS or image_kind(path) is not None


def _openable(root: Path, path: str) -> bool:
    """Whether the reader's rules would serve this file (no symlink, regular, present)."""

    try:
        descriptor = open_project_file(root, path)
    except (ProjectFileSecurityError, ProjectFileDisplayError):
        return False
    os.close(descriptor)
    return True


def _download_url(project_name: str, path: str) -> str | None:
    if not downloadable(path):
        return None
    return project_url(project_name, f"/files/download?{urlencode({'path': path})}")


def _breadcrumbs(project_name: str, path: str) -> list[dict[str, str]]:
    parts = project_path_parts(path)
    breadcrumbs = [
        {
            "label": "Project root",
            "url": _listing_url(project_name, ""),
        }
    ]
    for index, part in enumerate(parts, start=1):
        breadcrumbs.append(
            {
                "label": part,
                "url": _listing_url(project_name, "/".join(parts[:index])),
            }
        )
    return breadcrumbs


@router.get("/projects/{project_id}/files", response_class=HTMLResponse)
async def list_files(
    request: Request,
    project_id: str,
    path: str = Query(""),
) -> HTMLResponse:
    project = request_project(request, project_id)
    try:
        entries = list_project_directory(Path(project.path), path)
        breadcrumbs = _breadcrumbs(project.name, path)
    except ProjectFileSecurityError as exc:
        raise HTTPException(status_code=422, detail="invalid project file path") from exc
    except ProjectFileDisplayError:
        entries = []
        breadcrumbs = _breadcrumbs(project.name, "")
        error = "This directory cannot be displayed."
    else:
        error = None
    entry_views = [
        {
            "entry": entry,
            "url": (
                _listing_url(project.name, entry.relative_path)
                if entry.kind == "directory"
                else _view_url(project.name, entry.relative_path)
            ),
        }
        for entry in entries
    ]
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_file_browser.html",
        context={
            "project": project,
            "entries": entry_views,
            "can_convert_here": (is_loopback_client(request) and converter_refusal() is None
                                 and ProjectStore(project).coding_policy().downloads.convert),
            "breadcrumbs": breadcrumbs,
            "file_error": error,
        },
    )


def _markdown_base(path: str) -> str:
    folder = PurePosixPath(path).parent.as_posix()
    return "" if folder == "." else folder


def _file_view_context(
    request: Request,
    project_id: str,
    path: str,
) -> dict[str, object]:
    project = request_project(request, project_id)
    try:
        project_path_parts(path)
    except ProjectFileSecurityError as exc:
        raise HTTPException(status_code=422, detail="invalid project file path") from exc
    suffix = PurePosixPath(path).suffix.casefold()
    structured_kind = STRUCTURED_EXTENSIONS.get(suffix)
    error: str | None = None
    text = ""
    truncated = False
    replacements = False
    structured_warning: str | None = None
    contents = None
    unreadable = False
    if suffix not in TEXT_EXTENSIONS:
        error = "This file type cannot be displayed."
        # Never read, so check that a Download link would work (review round 1, F2).
        unreadable = downloadable(path) and not _openable(Path(project.path), path)
    else:
        try:
            contents = read_project_file(
                Path(project.path),
                path,
                request.app.state.settings.file_view_limit,
            )
        except ProjectFileSecurityError as exc:
            raise HTTPException(status_code=422, detail="invalid project file path") from exc
        except ProjectFileDisplayError:
            error = "This file cannot be displayed."
            unreadable = True
        else:
            if b"\x00" in contents.data:
                error = "Binary files cannot be displayed."
            else:
                try:
                    text = contents.data.decode("utf-8")
                except UnicodeDecodeError:
                    text = contents.data.decode("utf-8", errors="replace")
                    replacements = True
                truncated = contents.truncated
    if error is None and structured_kind is not None:
        if truncated:
            structured_warning = (
                f"This {structured_kind.upper()} file is truncated; "
                "showing the original text without pretty formatting."
            )
        else:
            structured_view = pretty_structured_text(
                text,
                structured_kind,
                output_limit=request.app.state.settings.file_view_limit,
            )
            text = structured_view.text
            structured_warning = structured_view.warning
    return {
        "path": path,
        "text": text,
        "markdown": suffix in {".md", ".markdown"},
        # Links in the file resolve from its folder ("" is the project root).
        "markdown_base": _markdown_base(path),
        "structured_kind": structured_kind,
        "truncated": truncated,
        "replacements": replacements,
        "structured_warning": structured_warning,
        "file_error": error,
        "focus_url": _focus_url(project.name, path),
        "download_url": None if unreadable else _download_url(project.name, path),
        "project": project,
    }


IMAGE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
    "Cache-Control": "private, max-age=0, must-revalidate",
    # Review round 1 (S1): other sites may not embed or read project images.
    "Cross-Origin-Resource-Policy": "same-origin",
}
# Sec-Fetch-Site values a browser sends for Delibra's own pages and for a typed or
# bookmarked address; anything else (same-site, cross-site) is another site asking.
ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})
CROSS_SITE_REFUSAL = "Project files are shown only on Delibra's own pages."


def _from_another_site(request: Request) -> bool:
    """A browser request another site's page made: a GET here reads a file or starts sips,
    so it is refused (review rounds 1–2). No Sec-Fetch-Site (scripts, old browsers) passes."""

    site = request.headers.get("sec-fetch-site")
    return site is not None and site not in ALLOWED_FETCH_SITES


# allow-same-origin: a bare sandbox gives the page an opaque origin, so its own <img> looked
# cross-site and was refused (review round 2, R2-1). Never add allow-scripts.
SVG_PAGE_CSP = "sandbox allow-same-origin; default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"
SVG_VARY = {"Vary": "Sec-Fetch-Dest, Accept"}


def _wants_page(request: Request) -> bool:
    """A browser navigation, not an <img> fetch. Without Sec-Fetch-* (plain http from
    another machine is not a secure context) the Accept header tells them apart."""

    destination = request.headers.get("sec-fetch-dest")
    if destination is not None:
        return destination == "document"
    return request.headers.get("accept", "").startswith("text/html")


def _svg_page(image_url: str, path: str) -> bytes:
    """An SVG shown in <img> runs no script, loads nothing and follows no link; as a page
    a click on its links would navigate (CSP sandbox allows self-navigation; amendment A6)."""

    title = escape(path, quote=True)
    return (
        f'<!doctype html><meta charset="utf-8"><title>{title}</title>'
        f'<img src="{escape(image_url, quote=True)}" alt="{title}" style="max-width:100%;height:auto">'
    ).encode()


def _chunks(descriptor: int, size: int) -> Iterator[bytes]:
    offset = 0
    while offset < size:
        chunk = os.pread(descriptor, min(1024 * 1024, size - offset), offset)
        if not chunk:
            break
        offset += len(chunk)
        yield chunk


class _DescriptorResponse(StreamingResponse):
    """Streams an open file and closes it when the response ends, a client disconnect
    included. Starlette runs a sync iterator through a thread wrapper, so the iterator's
    own `finally` would wait for garbage collection (pre-mortem 2, seen 2026-11-24)."""

    def __init__(self, descriptor: int, size: int, media_type: str, headers: dict[str, str]) -> None:
        self._descriptor = descriptor
        try:
            super().__init__(_chunks(descriptor, size), media_type=media_type,
                             headers={**headers, "Content-Length": str(size)})
        except BaseException:
            os.close(descriptor)  # __call__'s finally never runs (review round 1, S1)
            raise

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # anyio waits for a running read thread before cancelling, so none still reads it.
            os.close(self._descriptor)


@router.get("/projects/{project_id}/files/image")
async def image_file(
    request: Request,
    project_id: str,
    path: str = Query(...),
    variant: Literal["preview", "full"] = Query("preview"),
) -> Response:
    if _from_another_site(request):
        return PlainTextResponse(CROSS_SITE_REFUSAL, status_code=403, headers=IMAGE_HEADERS)
    project = request_project(request, project_id)
    try:
        served = await request.app.state.image_service.serve(project.id, Path(project.path), path, variant)
    except ProjectFileSecurityError as exc:
        raise HTTPException(status_code=422, detail="invalid project file path", headers=IMAGE_HEADERS) from exc
    except ProjectFileDisplayError as exc:
        raise HTTPException(status_code=404, detail="file cannot be displayed", headers=IMAGE_HEADERS) from exc
    except ImageWaiting as exc:  # the page loads it again after the conversion (app.js)
        return PlainTextResponse(str(exc), status_code=503,
                                 headers={**IMAGE_HEADERS, "Cache-Control": "no-store"})
    except ImageRefused as exc:
        return PlainTextResponse(str(exc), status_code=422, headers=IMAGE_HEADERS)
    headers = {**IMAGE_HEADERS, "ETag": served.etag, "Content-Disposition": "inline"}
    if served.media_type == MEDIA_TYPES["svg"]:
        headers.update(SVG_VARY)
        if _wants_page(request):
            served.close()
            headers.update({"Content-Security-Policy": SVG_PAGE_CSP, "ETag": served.etag[:-1] + '-page"'})
            if request.headers.get("if-none-match") == headers["ETag"]:
                return Response(status_code=304, headers=headers)
            page = _svg_page(image_url(project.name, path, variant), path)
            return Response(page, media_type="text/html", headers=headers)
    if request.headers.get("if-none-match") == served.etag:
        served.close()
        return Response(status_code=304, headers=headers)
    if served.body is not None:
        return Response(served.body, media_type=served.media_type, headers=headers)
    descriptor, served.descriptor = served.descriptor, None
    return _DescriptorResponse(descriptor, served.size, served.media_type, headers)


async def _image_view_context(request: Request, project_id: str, path: str) -> dict[str, object]:
    project = request_project(request, project_id)
    context: dict[str, object] = {
        "path": path, "text": "", "markdown": False, "markdown_base": _markdown_base(path),
        "structured_kind": None, "truncated": False, "replacements": False,
        "structured_warning": None, "file_error": None, "image": None,
        "focus_url": _focus_url(project.name, path), "project": project,
        "download_url": _download_url(project.name, path),
    }
    try:
        info = await request.app.state.image_service.info(project.id, Path(project.path), path)
    except ProjectFileSecurityError as exc:
        raise HTTPException(status_code=422, detail="invalid project file path") from exc
    except ProjectFileDisplayError:
        context["file_error"] = "This file cannot be displayed."
        context["download_url"] = None
    except ImageRefused as exc:
        context["file_error"] = str(exc)
    else:
        context["image"] = {
            "preview_url": image_url(project.name, path, "preview"),
            "full_url": image_url(project.name, path, "full"),
            "caption": info.caption(),
        }
    return context


async def _view_context(request: Request, project_id: str, path: str) -> dict[str, object]:
    if image_kind(path) is not None:
        try:
            project_path_parts(path)
        except ProjectFileSecurityError as exc:
            raise HTTPException(status_code=422, detail="invalid project file path") from exc
        return await _image_view_context(request, project_id, path)
    context = _file_view_context(request, project_id, path)
    context["image"] = None
    return context


@router.get("/projects/{project_id}/files/download")
async def download_file(
    request: Request,
    project_id: str,
    path: str = Query(...),
) -> Response:
    """A document's original bytes, whole, as an attachment (2026-12-09)."""

    refuse_other_sites(request)
    project = request_project(request, project_id)
    try:
        allowed = bool(project_path_parts(path)) and downloadable(path)
    except ProjectFileSecurityError as exc:
        raise HTTPException(status_code=422, detail="invalid project file path") from exc
    if not allowed:
        raise HTTPException(status_code=404, detail="This file type cannot be downloaded.")
    return attachment_response(Path(project.path), path)


def refuse_other_sites(request: Request) -> None:
    """Another website's page may not start a download of a project file."""

    if _from_another_site(request):
        raise HTTPException(status_code=403, detail=CROSS_SITE_REFUSAL)


def attachment_response(project_root: Path, path: str) -> Response:
    """A project file's bytes as an attachment. The caller decides whether it may be served."""

    try:
        parts = project_path_parts(path)
        if not parts:
            raise HTTPException(status_code=404, detail="file not found")
        leaf = parts[-1]
        # Built before the file is opened: nothing after the open may fail.
        headers = {**DOWNLOAD_HEADERS, "Content-Disposition": attachment_disposition(safe_name(leaf), leaf)}
        descriptor = open_project_file(project_root, path)
    except ProjectFileSecurityError as exc:
        raise HTTPException(status_code=422, detail="invalid project file path") from exc
    except ProjectFileDisplayError as exc:
        raise HTTPException(status_code=404, detail="file not found") from exc
    try:
        size = os.fstat(descriptor).st_size
    except OSError:
        os.close(descriptor)
        raise
    return _DescriptorResponse(descriptor, size, "application/octet-stream", headers)


@router.get("/projects/{project_id}/files/view", response_class=HTMLResponse)
async def view_file(
    request: Request,
    project_id: str,
    path: str = Query(...),
) -> HTMLResponse:
    if _from_another_site(request):
        raise HTTPException(status_code=403, detail=CROSS_SITE_REFUSAL)
    context = await _view_context(request, project_id, path)
    context["focused"] = False
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_file_view.html",
        context=context,
    )


@router.get("/projects/{project_id}/files/focus", response_class=HTMLResponse)
async def focus_file(
    request: Request,
    project_id: str,
    path: str = Query(...),
) -> HTMLResponse:
    if _from_another_site(request):
        raise HTTPException(status_code=403, detail=CROSS_SITE_REFUSAL)
    context = await _view_context(request, project_id, path)
    context["focused"] = True
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_file_view.html",
        context=context,
    )
