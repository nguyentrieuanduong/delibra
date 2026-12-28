"""Browser notices (NT): what the user is told about, decided once on the server.

A notice is a short plain text made of names the user gave (project, agent),
never of what an agent wrote. The last ones stay in memory, so a page whose
stream was cut for a moment can catch up; nothing here is saved. Pages receive them
on `GET /events`. Only the event loop touches this, and nothing here ever raises into
the run, chat or download that reports something.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import wraps
import logging
import secrets
import time
from typing import TYPE_CHECKING

from app.config import read_config_file, write_config_file
from app.models import Project
from app.restore_gate import RestoreGate
from app.urls import project_url

if TYPE_CHECKING:
    from app.events import EventHub
    from app.questions import Question
    from app.storage import RegistryStore

LOGGER = logging.getLogger(__name__)
CONFIG_KEY = "notifications"
# kind -> (its switch in Settings, on by default)
KINDS: dict[str, tuple[str, bool]] = {
    "input": ("Delibra needs you: a question that stops the work, an approval, a waiting workflow task", True),
    "ended": ("An Auto or workflow run ended, or stopped by itself", True),
    "quota_paused": ("Quota stopped a run", True),
    "quota_low": ("Quota is running low (once per quota window)", True),
    "reply": ("A chat reply that took 2 minutes or more is ready", True),
    "question": ("An agent asked a question and works on", True),
    "failed": ("Downloads or conversions failed", True),
    "quota_back": ("Quota is back for a run it stopped (once per run, ever)", False),
}
KEPT = 50
REPLAY_SECONDS = 60.0
# Older than this, also a live notice is checked again before a page gets it: it may be settled.
FRESH_SECONDS = 2.0
BATCH_SECONDS = 10.0
REPLY_SECONDS = 120.0
NAME_MAX = 60


def read_switches(home) -> dict[str, bool]:
    try:
        saved = read_config_file(home).get(CONFIG_KEY)
    except ValueError:
        saved = None
    saved = saved if isinstance(saved, dict) else {}
    return {kind: saved[kind] if isinstance(saved.get(kind), bool) else default
            for kind, (_label, default) in KINDS.items()}


def save_switches(home, chosen: Mapping[str, bool]) -> None:
    data = read_config_file(home)
    data[CONFIG_KEY] = {kind: bool(chosen.get(kind)) for kind in KINDS}
    write_config_file(home, data)


def short(name: str) -> str:
    text = " ".join(name.split())
    return text if len(text) <= NAME_MAX else text[: NAME_MAX - 1] + "…"


def count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def never_raises[**P](report: Callable[P, None]) -> Callable[P, None]:
    """For whatever reports something: the work it tells about is saved and goes on."""

    @wraps(report)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> None:
        try:
            report(*args, **kwargs)
        except Exception:
            LOGGER.warning("a notice could not be given (%s)", report.__qualname__, exc_info=True)

    return guarded


@dataclass(frozen=True, eq=False)
class Notice:
    seq: int
    kind: str
    project: Project | None  # None: account-wide (quota)
    title: str
    body: str
    url: str
    view: str  # what a page must be showing to blink instead
    sent: float
    replay: bool
    current: Callable[[], bool] | None


class Notices:
    def __init__(self, home, registry: "RegistryStore", events: "EventHub", gate: RestoreGate | None = None, *,
                 clock: Callable[[], float] = time.monotonic, batch_seconds: float = BATCH_SECONDS) -> None:
        self.home, self._registry, self._events = home, registry, events
        self._gate = gate or RestoreGate()
        self._clock, self._batch_seconds = clock, batch_seconds
        self._instance = secrets.token_hex(6)  # a page's position in another server run means nothing here
        self._seq = 0
        self._kept: deque[Notice] = deque(maxlen=KEPT)
        self._batches: dict[tuple[str, str], dict[str, set[str]]] = {}  # (project, kind) -> noun -> ids

    # --- Reporting ---------------------------------------------------------------------------

    @never_raises
    def send(self, kind: str, project_id: str | None, what: str, body: str, *, path: str = "/chat",
             view: str | None = None, replay: bool = True, current: Callable[[], bool] | None = None) -> None:
        """`what`: the run, or "" for the project itself. `path`: in the project, or of the site.
        `current`: whether it still matters; it may read the project's files."""

        if not read_switches(self.home)[kind]:
            return
        project = None if project_id is None else self._registry.get(project_id)
        title = what if project is None else " · ".join(filter(None, (short(project.name), what)))
        now = self._clock()
        while self._kept and now - self._kept[0].sent > REPLAY_SECONDS:
            self._kept.popleft()
        self._seq += 1
        self._kept.append(Notice(
            self._seq, kind, project, title, body, path if project is None else project_url(project.name, path),
            view or f"chat:{project_id}", now, replay, current))
        self._events.publish("notices")

    @never_raises
    def batch(self, kind: str, project_id: str, noun: str, item_id: str, *, one: str, many: str,
              waiting: Callable[[], set[str]] | None = None) -> None:
        """Things that come in bursts: one notice for all of the next seconds, "2 downloads and
        1 conversion" + many. `waiting`: which ids still need the user, asked again at the end and
        before a replay; as some may be settled by then, `many` is the whole text and names no number."""

        key = (project_id, kind)
        if (batch := self._batches.get(key)) is not None:
            batch.setdefault(noun, set()).add(item_id)
            return
        loop = asyncio.get_running_loop()
        batch = self._batches[key] = {noun: {item_id}}

        @never_raises
        def send() -> None:
            if self._batches.get(key) is not batch:
                return  # its project was restored meanwhile
            if waiting is not None and any(batch.values()) and self._gate.reason(project_id) is not None:
                loop.call_later(self._batch_seconds, send)  # a refused restore leaves the old data in place
                return
            del self._batches[key]
            if waiting is not None:
                batch[noun] &= waiting()
            number = sum(map(len, batch.values()))
            if not number:
                return
            things = " and ".join(count(len(ids), name) for name, ids in batch.items())
            self.send(kind, project_id, "", f"{things} {one}" if number == 1 else
                      f"{things} {many}" if waiting is None else many,
                      current=None if waiting is None else lambda: bool(batch[noun] & waiting()))

        loop.call_later(self._batch_seconds, send)

    def withdraw(self, kind: str, project_id: str, noun: str, ids: Iterable[str]) -> None:
        """Take things out of a batch that has not gone out yet."""

        self._batches.get((project_id, kind), {}).get(noun, set()).difference_update(ids)

    def forget(self, project_id: str) -> None:
        """The project's data was replaced by a restore, or the project moved or was removed: what
        was told about the old data is void, also for a page that is being served now."""

        self._kept = deque((item for item in self._kept if item.project is None or item.project.id != project_id),
                           maxlen=KEPT)
        for key in [key for key in self._batches if key[0] == project_id]:
            del self._batches[key]

    @never_raises
    def asked(self, project_id: str, what: str, questions: "list[Question]", waits: Callable[[set[str]], bool],
              *, path: str = "/chat", view: str | None = None) -> None:
        """Questions saved together are one notice per kind, however many they are. `waits`: whether
        any of them still waits for an answer."""

        for kind, blocking in (("input", True), ("question", False)):
            ids = {item.id for item in questions if item.blocking is blocking}
            if not ids:
                continue
            asker = short(questions[0].asked_by_name)
            text = "a question" if len(ids) == 1 else "several questions"
            body = f"{asker} needs your answer to {text}" if blocking else f"{asker} asked {text}"
            self.send(kind, project_id, what, body, path=path, view=view,
                      current=lambda ids=ids: waits(ids))

    # --- Delivery ----------------------------------------------------------------------------

    def position(self, after: str | None = None) -> int:
        """Where a page's stream starts: after `after`, or from now for a new page or another run."""

        instance, _, number = (after or "").partition(":")
        if (instance == self._instance and number.isascii() and number.isdigit() and len(number) <= 15
                and int(number) <= self._seq):
            return int(number)
        return self._seq

    def cursor(self, position: int) -> str:
        return f"{self._instance}:{position}"

    def after(self, position: int) -> list[Notice]:
        """What a page may still get. One that comes while these go out waits for its next wake."""

        return [item for item in self._kept if item.seq > position]

    async def due(self, item: Notice, joined: int) -> bool:
        """Whether a page gets it now. Asked right before each one goes out: a slow page can take
        long over the ones before it. `joined`: the last notice when the page's stream began; that one
        and older ones are a replay. The files of a project that is being restored are not read."""

        project = item.project
        wanted = await self._gate.read_open([] if project is None else [project], lambda opened: (
            project is None or bool(opened)) and self._due(item, joined))
        # Its project may have been restored, closed or removed while its files were read.
        return wanted and item in self._kept and (project is None or self._gate.reason(project.id) is None)

    def _due(self, item: Notice, joined: int) -> bool:
        """Reads files (the switches, `current`), so it runs off the event loop."""

        return read_switches(self.home)[item.kind] and self._matters(
            item, self._clock() - item.sent, live=item.seq > joined)

    @staticmethod
    def _matters(item: Notice, age: float, *, live: bool) -> bool:
        if live and age <= FRESH_SECONDS:
            return True
        if (not live and not item.replay) or age > REPLAY_SECONDS:
            return False
        try:
            return item.current is None or item.current()
        except Exception:
            LOGGER.warning("a %s notice could not be checked", item.kind, exc_info=True)
            return False
