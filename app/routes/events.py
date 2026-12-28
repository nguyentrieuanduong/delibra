"""`GET /events`: the one stream every chat page keeps open.

Run output stays on its round and Auto streams. This channel carries what is
not tied to one run: the page's project transfers (downloads, conversions,
access requests, workflow changes) and the account-wide quota. See app/events.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
import json

from fastapi import APIRouter, Request
from sse_starlette.sse import EventSourceResponse

from app.download_store import DownloadStore
from app.events import ACCOUNT_KINDS
from app.models import Project
from app.notices import Notice
from app.project_routing import request_project
from app.routes.conversions import conversions_revision
from app.routes.requests import access_state
from app.security import access_refusal, is_loopback_client
from app.storage import ProjectStore, StorageError

router = APIRouter()


async def _transfer_events(request: Request, project: Project) -> list[dict[str, str]]:
    # Each event carries the revision its list renders, so the page re-fetches
    # only what it has not shown (plan review S1).
    project_store = ProjectStore(project)
    events: list[dict[str, str]] = []
    try:
        book = DownloadStore(project_store.root).load()
    except StorageError:
        pass
    else:
        events.append(
            {"event": "downloads", "data": json.dumps({"revision": book.revision, "epoch": book.epoch})}
        )
    revision, epoch = conversions_revision(request, project_store)
    events.append({"event": "conversions", "data": json.dumps({"revision": revision, "epoch": epoch})})
    try:
        state = await asyncio.to_thread(access_state, project_store)
    except StorageError:
        return events
    events.append({"event": "access", "data": json.dumps({"revision": state})})
    return events


def _notice_data(request: Request, project: Project | None, notice: Notice) -> dict[str, str] | None:
    """What this page may know of it. Names travel only to this machine or over HTTPS; a page
    on plain HTTP can show no notification anyway, so it gets what a blink needs, for its own
    project and the account's quota."""

    if is_loopback_client(request) or request.url.scheme == "https":
        return {"kind": notice.kind, "view": notice.view, "title": notice.title,
                "body": notice.body, "url": notice.url}
    if notice.view == "quota" or (project is not None and notice.project is not None
                                  and project.id == notice.project.id):
        return {"kind": notice.kind, "view": notice.view}
    return None


async def page_events(
    request: Request, project: Project | None, after: str | None = None,
) -> AsyncIterator[dict[str, str]]:
    """The page's events, as long as its client and Host may use Delibra: one removed in Settings while
    the stream is open gets nothing more, and its reconnect is refused."""

    async with aclosing(_page_events(request, project, after)) as found:
        async for event in found:
            if access_refusal(request.app.state.access.policy, request.scope) is not None:
                return
            yield event


async def _page_events(
    request: Request, project: Project | None, after: str | None,
) -> AsyncIterator[dict[str, str]]:
    """Translate the hub's wake-ups into SSE events, reading only what changed."""

    hub, gate, notices = request.app.state.events, request.app.state.restore_gate, request.app.state.notices
    sent, position, joined = None, notices.position(after), notices.position()
    # First of all, so that a stream cut at any later point can go on from here.
    yield {"event": "ready", "id": notices.cursor(position), "data": ""}
    async for kinds in hub.subscribe(project.id if project is not None else None):
        if project is not None and gate.reason(project.id) is not None:
            kinds = kinds & ACCOUNT_KINDS  # its files are being swapped; a restore wakes the page again
        elif project is not None and gate.mark(project.id) != sent:
            # Also on every connect: a restore may have been finished by a restart, and only the page
            # knows from which data it was made. It re-reads what it shows when the mark is another.
            sent = gate.mark(project.id)
            yield {"event": "restored", "data": sent}
            if gate.reason(project.id) is not None:
                kinds = kinds & ACCOUNT_KINDS
        if "transfers" in kinds and project is not None:
            for event in await gate.read(project.id, _transfer_events(request, project)):
                yield event
        if "notes" in kinds:
            yield {"event": "notes", "data": ""}  # the page re-reads the list it shows
        if "workflow" in kinds and project is not None:
            # No data: an open workflow page fetches its own fragment.
            yield {"event": "workflow", "data": ""}
        if "usage" in kinds:
            # No data and no file read: the page fetches /usage/badge, which
            # renders the monitor's memory.
            yield {"event": "usage", "data": ""}
        if "notices" in kinds:
            for notice in notices.after(position):
                if not await notices.due(notice, joined):
                    continue
                position = notice.seq
                if (data := _notice_data(request, project, notice)) is not None:
                    yield {"event": "notice", "id": notices.cursor(position), "data": json.dumps(data)}


@router.get("/events")
async def events(request: Request, project: str | None = None, after: str | None = None) -> EventSourceResponse:
    resolved = request_project(request, project) if project is not None else None
    return EventSourceResponse(
        # The browser's own reconnect names the last id it got; a stream app.js replaced says it in the URL.
        page_events(request, resolved, request.headers.get("last-event-id") or after), ping=15)
