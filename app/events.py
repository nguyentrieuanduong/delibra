"""The page channel's fan-out: one subscriber per open page, typed wake-ups.

`GET /events` is the one stream every chat page keeps open (a second one per
tab would crowd the browser's six HTTP/1.1 connections per host). Run output
stays on its own round and Auto streams; this channel carries state that is
not tied to one run: a project's transfers (downloads, conversions, access
requests), a chat agent's note read marks, and the account-wide quota.

A wake carries only *kinds*, never data, so a page re-reads what changed and
nothing else: quota is read from memory, never from `usage.json`.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field


# Account-wide kinds reach every page, with or without a project.
ACCOUNT_KINDS = frozenset({"usage", "notices"})
# Project kinds reach only pages of their project.
PROJECT_KINDS = frozenset({"transfers", "notes", "workflow"})
# How long a wake carrying quota waits for the rest of its burst: parallel turns
# (several projects, several agents) record within moments of each other, and
# each badge fetch is a request. At most about two per second per page.
USAGE_COALESCE_SECONDS = 0.5


@dataclass(eq=False)
class _Page:
    project_id: str | None
    pending: set[str] = field(default_factory=set)
    wake: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def accepts(self) -> frozenset[str]:
        return ACCOUNT_KINDS if self.project_id is None else ACCOUNT_KINDS | PROJECT_KINDS


class EventHub:
    def __init__(self, *, coalesce_seconds: float = USAGE_COALESCE_SECONDS) -> None:
        self._coalesce_seconds = coalesce_seconds
        self._pages: set[_Page] = set()

    @property
    def subscriber_count(self) -> int:
        return len(self._pages)

    def publish(self, kind: str, project_id: str | None = None) -> None:
        """Mark ``kind`` pending: on one project's pages, or on every page that takes it."""

        if kind not in ACCOUNT_KINDS | PROJECT_KINDS:
            raise ValueError(f"unknown page event kind: {kind}")
        for page in list(self._pages):
            if kind not in page.accepts:
                continue
            if project_id is not None and page.project_id != project_id:
                continue
            page.pending.add(kind)
            page.wake.set()

    async def subscribe(self, project_id: str | None) -> AsyncIterator[set[str]]:
        """Yield the kinds pending since the last yield, however many publishes made them.

        The first yield holds every kind the page accepts: what the page
        rendered may already be stale by the time it subscribes.
        """

        page = _Page(project_id)
        page.pending.update(page.accepts)
        page.wake.set()
        self._pages.add(page)
        first = True
        try:
            while True:
                await page.wake.wait()
                # The first wake only catches up with what the page rendered.
                if not first and "usage" in page.pending and self._coalesce_seconds > 0:
                    await asyncio.sleep(self._coalesce_seconds)
                first = False
                page.wake.clear()
                kinds, page.pending = page.pending, set()
                yield kinds
        finally:
            self._pages.discard(page)
