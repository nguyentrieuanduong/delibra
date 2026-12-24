"""`GET /events`: the one stream every chat page keeps open.

Run output stays on its round and Auto streams. This channel carries what is
not tied to one run: the page's project transfers (downloads, conversions,
access requests, workflow changes) and the account-wide quota. See app/events.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json

from fastapi import APIRouter, Request
from sse_starlette.sse import EventSourceResponse

from app.download_store import DownloadStore
from app.events import ACCOUNT_KINDS
from app.models import Project
from app.project_routing import request_project
from app.routes.conversions import conversions_revision
from app.routes.requests import access_state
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


async def page_events(request: Request, project: Project | None) -> AsyncIterator[dict[str, str]]:
    """Translate the hub's wake-ups into SSE events, reading only what changed."""

    hub, gate = request.app.state.events, request.app.state.restore_gate
    sent = None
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


@router.get("/events")
async def events(request: Request, project: str | None = None) -> EventSourceResponse:
    resolved = request_project(request, project) if project is not None else None
    return EventSourceResponse(page_events(request, resolved), ping=15)
