"""Keeps a project's pages and requests out while its files are being swapped (AR)."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Coroutine, Iterable, Iterator
from contextlib import contextmanager
import html
import logging
import os
from pathlib import Path
import secrets
from typing import Any

from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.types import Message, Scope, Send

from app.models import Project
from app.restore import JOURNAL, RESTORE_DIR, recover
from app.storage import ConflictError, StorageError

LOGGER = logging.getLogger(__name__)
IN_PROGRESS = "Restore in progress. This project opens again when it is done."
DRAIN_SECONDS = 10.0
MARK_HEADER = b"x-delibra-restore"


type ProjectWork[T] = Callable[[list[Project]], T]


class RestoreGate:
    """One per app. Only the event loop touches it."""

    def __init__(self, on_open: Callable[[str], None] = lambda _project_id: None) -> None:
        """`on_open`: called when a restore ends, however it ended, as pages missed events meanwhile."""

        self._on_open, self._settling = on_open, dict[str, asyncio.Lock]()
        self._closed: dict[str, str] = {}
        self._requests: Counter[str] = Counter()
        self._drained: dict[str, asyncio.Event] = {}
        self._reads: set[asyncio.Task[Any]] = set()
        self._run, self._restores = secrets.token_hex(4), Counter[str]()

    def mark(self, project_id: str) -> str:
        """Which data an answer was made from: this server run, and the restores done in it."""

        return f"{self._run}.{self._restores[project_id]}"

    def count_restore(self, project_id: str) -> None:
        self._restores[project_id] += 1

    def reason(self, project_id: str) -> str | None:
        return self._closed.get(project_id)

    def hold(self, project_id: str) -> Callable[[], None]:
        """Count one reader of the project's files; the result ends it, and may be called twice."""

        self._requests[project_id] += 1
        held = True

        def release() -> None:
            nonlocal held
            if not held:
                return
            held = False
            self._requests[project_id] -= 1
            if not self._requests[project_id]:
                del self._requests[project_id]
                if (drained := self._drained.get(project_id)) is not None:
                    drained.set()

        return release

    @contextmanager
    def request(self, project_id: str) -> Iterator[None]:
        release = self.hold(project_id)
        try:
            yield
        finally:
            release()

    async def read[T](self, project_id: str, work: Coroutine[Any, Any, T]) -> T:
        """One read of a page's stream. A closed page cancels the caller, but not a thread that is
        already reading, so the read counts until it has really ended."""

        return await self._counted([project_id], work)

    async def read_open[T](self, projects: Iterable[Project], work: ProjectWork[T]) -> T:
        """For a page about several projects: `work` runs in a thread on those that are not closed."""

        chosen = [project for project in projects if project.id not in self._closed]
        return await self._counted([project.id for project in chosen], asyncio.to_thread(work, chosen))

    async def _counted[T](self, project_ids: list[str], work: Coroutine[Any, Any, T]) -> T:
        releases, task = [self.hold(project_id) for project_id in project_ids], asyncio.create_task(work)
        self._reads.add(task)

        def ended(done: asyncio.Task[T]) -> None:
            self._reads.discard(done)
            for release in releases:
                release()
            if not done.cancelled():
                done.exception()  # the caller may be gone; it is not an unhandled error then

        task.add_done_callback(ended)
        return await asyncio.shield(task)

    async def close(self, project_id: str) -> None:
        """Refuse new requests, then wait for those already running. Call it before taking
        any lock: a request being waited for may itself be waiting for that lock."""

        if project_id in self._closed:
            raise ConflictError("the project is already being restored")
        self._closed[project_id] = IN_PROGRESS
        if not self._requests[project_id]:
            return
        drained = self._drained[project_id] = asyncio.Event()
        try:
            await asyncio.wait_for(drained.wait(), DRAIN_SECONDS)
        except TimeoutError:
            self.open(project_id)
            raise ConflictError("another page or download of this project is still running; try again") from None
        except BaseException:
            self.open(project_id)
            raise
        finally:
            del self._drained[project_id]

    def open(self, project_id: str) -> None:
        self._closed.pop(project_id, None)
        self._on_open(project_id)

    async def settle(self, project: Project) -> None:
        """Undo or finish an interrupted restore that start-up could not see, as its drive was not there.
        For an open project only: while it is closed, the journal belongs to a running restore."""

        root = Path(project.path) / ".delibra"
        journal = root / RESTORE_DIR / JOURNAL
        if not os.path.lexists(journal):
            return
        async with self._settling.setdefault(project.id, asyncio.Lock()):
            if project.id in self._closed or not os.path.lexists(journal):
                return
            try:
                await self.read(project.id, asyncio.to_thread(recover, root))
            except (OSError, StorageError) as exc:
                LOGGER.exception("Interrupted restore could not be settled for project %s", project.id)
                self.block(project.id, str(exc))

    def block(self, project_id: str, reason: str) -> None:
        """Stays closed until Delibra restarts and settles the interrupted restore."""

        self._closed[project_id] = (
            f"This project needs recovery. {reason}. Nothing was deleted. Restart Delibra to try again."
        )


def until_first_part(send: Send, release: Callable[[], None]) -> Send:
    """A run's stream stays open, but reads the project's files only up to its first event."""

    async def sending(message: Message) -> None:
        await send(message)
        if message["type"] == "http.response.body":
            release()

    return sending


def marked(send: Send, mark: str) -> Send:
    """Every answer says which data it was made from, so an open page can drop one from before a restore."""

    async def sending(message: Message) -> None:
        if message["type"] == "http.response.start":
            message = {**message, "headers": [*message.get("headers", ()), (MARK_HEADER, mark.encode())]}
        await send(message)

    return sending


def closed_response(scope: Scope, reason: str) -> Response:
    headers = {name.lower(): value for name, value in scope.get("headers", [])}
    if b"hx-request" in headers or b"text/html" not in headers.get(b"accept", b""):
        return JSONResponse({"detail": reason}, status_code=503)
    again = '<meta http-equiv="refresh" content="5">' if reason == IN_PROGRESS and scope.get("method") == "GET" else ""
    return HTMLResponse(
        f'<!doctype html><html lang="en"><head><meta charset="utf-8">{again}<title>Delibra</title></head>'
        f'<body><p>{html.escape(reason)}</p><p><a href="/">All projects</a></p></body></html>', status_code=503)
