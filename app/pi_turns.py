"""Pi turns on the user's own model servers: which may run, on what, and in what order (design 2026-12-26 revision 5)."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager


class Unwanted(Exception):
    """The turn was cancelled while it waited."""


class Places:
    """How many turns each address gets at once, over all projects, in the order they came. One event loop owns this."""

    def __init__(self, limit: Callable[[str], int]) -> None:
        self._limit = limit  # read at every decision
        self.busy: dict[str, int] = {}
        self._waiting: dict[str, deque[asyncio.Future[None]]] = {}

    @asynccontextmanager
    async def place(self, url: str, unwanted: asyncio.Event, waits: Callable[[int], object]) -> AsyncIterator[None]:
        """`waits` is told how many turns are before this one, when there is no place yet."""

        turn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        line = self._waiting.setdefault(url, deque())
        line.append(turn)
        self.recheck()
        stop = asyncio.create_task(unwanted.wait())
        try:
            if not turn.done():
                waits(self.busy.get(url, 0) + line.index(turn))
            await asyncio.wait({turn, stop}, return_when=asyncio.FIRST_COMPLETED)
            if unwanted.is_set():
                raise Unwanted
            yield
        finally:
            stop.cancel()
            if turn.done():
                self.busy[url] -= 1
            else:
                line.remove(turn)
            self.recheck()

    def recheck(self) -> None:
        """Give out what is free. Also after a limit was changed."""

        for url, line in list(self._waiting.items()):
            while line and self.busy.get(url, 0) < self._limit(url):
                line.popleft().set_result(None)
                self.busy[url] = self.busy.get(url, 0) + 1
            if not line and not self.busy.get(url):
                del self._waiting[url]
                self.busy.pop(url, None)
