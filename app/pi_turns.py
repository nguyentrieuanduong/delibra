"""Pi turns on the user's own model servers: which may run, on what, and in what order (design 2026-12-26 revision 5)."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from app import platform_support
from app.model_servers import ModelServer, read_servers

REMOVED = "removed server"


def known_servers(home: Path) -> dict[str, ModelServer]:
    """For pages: a damaged config.json shows as no servers here, and says why in Settings."""

    try:
        return read_servers(home)[0]
    except ValueError:
        return {}


def split_choice(choice: str) -> tuple[str, str]:
    """What an agent form sends: "claude", or "pi:<server id>"."""

    agent, _, server = choice.partition(":")
    return agent, server


def agent_choice(agent: str, server: str) -> str:
    return f"{agent}:{server}" if server else agent


def pi_choices(home: Path, selected: str) -> list[tuple[str, str]]:
    """The entries for Pi in an agent form's list. The saved one stays, also when its server is gone."""

    here = platform_support.capabilities().os_name == "macOS"
    choices = {agent_choice("pi", item.id): f"Pi · {item.name}" for item in known_servers(home).values()} if here else {}
    if split_choice(selected)[0] == "pi":
        choices.setdefault(selected, f"Pi · {REMOVED}")
    return list(choices.items())


def model_label(home: Path, model: str, agent: str = "", server: str = "") -> str:
    if agent != "pi":
        return model or "CLI default"
    if not server:  # what a run kept of an agent
        return model or "the server's model"
    known = known_servers(home).get(server)
    return f"{known.name} · {model or known.model}" if known is not None else " · ".join(filter(None, (REMOVED, model)))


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
