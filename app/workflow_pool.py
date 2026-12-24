"""Which workflow turns may run now: the two CLI pools and one writer per folder (R7, R8).

One event loop owns this; every method that changes state runs without awaiting. Tickets are
granted in arrival order, except that a ticket which cannot run yet does not hold up others
unless they would keep it waiting forever (see `_blocked_by_earlier`).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Literal
import unicodedata

# none: no shared write access. shared: writes project folders. alone: unsandboxed, so it counts
# as writing everywhere. save: Delibra saves a requested conversion (not a turn, uses no slot).
Access = Literal["none", "shared", "alone", "save"]


class NoLongerWanted(Exception):
    """The run was paused or the task stopped while its turn waited for a slot."""


@dataclass(eq=False)
class _Ticket:
    project_id: str
    session_id: str
    access: Access
    wanted: Callable[[], bool]
    # For "shared" and "save": the project folders and files it may write; None: any.
    roots: tuple[str, ...] | None = None
    granted: asyncio.Event = field(default_factory=asyncio.Event)
    dropped: bool = False


def _parts(root: str) -> tuple[str, ...]:
    """Names that one disk may treat as the same are the same here."""

    # Again after the folding, which can take a letter with accents apart.
    return PurePosixPath(unicodedata.normalize("NFC", unicodedata.normalize("NFC", root).casefold())).parts


def overlap(one: tuple[str, ...] | None, other: tuple[str, ...] | None) -> bool:
    """Whether two sets of folders share anything: the same one, or one inside the other."""

    if one is None or other is None:
        return True
    return any(first[:len(second)] == second[:len(first)]
               for first in map(_parts, one) for second in map(_parts, other))


class TurnPool:
    def __init__(self, limits: Callable[[], tuple[int, int]]) -> None:
        self._limits = limits  # (global, per project), read at every decision
        self._active: list[_Ticket] = []
        self._waiting: list[_Ticket] = []

    def waiting_sessions(self, project_id: str) -> set[str]:
        return {item.session_id for item in self._waiting if item.project_id == project_id and item.access != "save"}

    @staticmethod
    def _conflict(one: _Ticket, other: _Ticket) -> bool:
        if one.project_id != other.project_id:
            return False
        kinds = {one.access, other.access}
        if "save" in kinds:
            # A turn's own conversions never wait for that turn (Codex round 3, C3), nor for one that
            # cannot write their file: two writers could otherwise wait for each other.
            return one.session_id != other.session_id and (
                "alone" in kinds or ("shared" in kinds and overlap(one.roots, other.roots)))
        return "alone" in kinds or (kinds == {"shared"} and overlap(one.roots, other.roots))

    def _fits(self, ticket: _Ticket) -> bool:
        if any(self._conflict(ticket, item) for item in self._active):
            return False
        if ticket.access == "save":
            return True
        total, per_project = self._limits()
        turns = [item for item in self._active if item.access != "save"]
        return len(turns) < total and sum(item.project_id == ticket.project_id for item in turns) < per_project

    def _blocked_by_earlier(self, ticket: _Ticket, earlier: list[_Ticket]) -> bool:
        """Later turns must not overtake a conflicting ticket again and again."""

        return any(self._conflict(ticket, item) for item in earlier)

    def recheck(self) -> None:
        """Grant what fits. Call after a release, a limit change, a pause or a stop."""

        earlier: list[_Ticket] = []
        # Saves first: they are short, and a running turn may be waiting for one.
        for ticket in sorted(self._waiting, key=lambda item: item.access != "save"):
            if not ticket.wanted():
                ticket.dropped = True
            elif not self._fits(ticket) or self._blocked_by_earlier(ticket, earlier):
                earlier.append(ticket)
                continue
            else:
                self._active.append(ticket)
            self._waiting.remove(ticket)
            ticket.granted.set()

    @asynccontextmanager
    async def slot(
        self, project_id: str, session_id: str, access: Access, wanted: Callable[[], bool] = lambda: True,
        roots: tuple[str, ...] | None = None,
    ) -> AsyncIterator[None]:
        ticket = _Ticket(project_id, session_id, access, wanted, roots)
        self._waiting.append(ticket)
        self.recheck()
        try:
            await ticket.granted.wait()
            if ticket.dropped:
                raise NoLongerWanted
            yield
        finally:
            if ticket in self._active:
                self._active.remove(ticket)
            if ticket in self._waiting:
                self._waiting.remove(ticket)
            self.recheck()

    def saving(self, project_id: str, session_id: str, path: str) -> AbstractAsyncContextManager[None]:
        return self.slot(project_id, session_id, "save", roots=(path,))
