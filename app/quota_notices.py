"""Quota notices that must never repeat (NT): "low" once per window, "back" once per run, ever.

What was announced is kept in `<home>/notices.json`, saved before a notice goes out: when it
cannot be saved, nothing is sent. The runs waiting for a window are listed there too, so a
start reads this one file and no run history.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from typing import Any

from app.config import Settings
from app.models import RateLimitObservation
from app.notices import Notices, count, never_raises, read_switches
from app.storage import atomic_write_owned_json, read_owned_bytes
from app.usage import UsageMonitor, quota_verdict

LOGGER = logging.getLogger(__name__)
FORMAT = "delibra-notices/1"
FILE_LIMIT = 512 * 1024
# Run ids that are never announced again. None is ever forgotten: when the list is full, nothing
# more is announced (years of daily quota stops), as silence is better than a second notice.
RUNS_KEPT = 5_000
WAITING_KEPT = 100  # stops waiting for a reset; beyond that the oldest is not announced
SAME_WINDOW = timedelta(minutes=10)
TOO_LATE = timedelta(minutes=30)
# The event loop's clock stands still while a Mac sleeps, so a long wait is taken in steps.
STEP_SECONDS = 300.0
WINDOWS = {"five_hour": ("5-hour", timedelta(hours=5)), "seven_day": ("weekly", timedelta(days=7))}


LOW_MARK = {"window": list, "announced_at": str, "resets_at": str | None}
WAITING = {"run": str, "workflow": bool, "project": str, "number": int, "stop": str, "window": list, "resets_at": str}


def _checked(entry: dict[str, Any], shape: dict[str, Any]) -> dict[str, Any]:
    """A saved entry; raises when any part of it is not what Delibra writes."""

    if not isinstance(entry, dict) or set(entry) != set(shape) or not all(
            isinstance(entry[key], kind) and (kind is bool or not isinstance(entry[key], bool))  # True is an int too
            for key, kind in shape.items()):
        raise ValueError("an entry has an invalid shape")
    if len(entry["window"]) != 3 or not all(isinstance(part, str) for part in entry["window"]):
        raise ValueError("a window is invalid")
    for key in ("announced_at", "resets_at"):
        if entry.get(key) is not None and datetime.fromisoformat(entry[key]).tzinfo is None:
            raise ValueError("a time is invalid")
    return entry


def window_name(provider: str, window: str) -> str:
    return f"{provider.title()} {WINDOWS[window][0] if window in WINDOWS else window}"


def _when(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


class QuotaNotices:
    """`still_stopped(entry)`: whether the run is stopped by that same quota stop. It must not
    wait for anything: checking, saving and sending are one step, so no run can go on in between.
    `closed(project_id)`: whether a restore holds the project, so nobody can tell yet; `wake` follows."""

    def __init__(self, notices: Notices, usage: UsageMonitor, settings: Settings,
                 still_stopped: Callable[[dict[str, Any]], bool], *,
                 closed: Callable[[str], object] = lambda _project_id: False,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 step_seconds: float = STEP_SECONDS) -> None:
        self._notices, self._usage, self._settings, self._still_stopped = notices, usage, settings, still_stopped
        self._closed, self._clock, self._step = closed, clock, step_seconds
        self._path = settings.home / "notices.json"
        self.damaged = False  # its file cannot be read, so what was announced is unknown: silence
        self._low, self._waiting, self._used = self._load()
        self._wake = asyncio.Event()

    # --- Quota is low ------------------------------------------------------------------------

    def check_low(self) -> None:
        """Called on every shown change of the quota; never raises (the monitor logs what does)."""

        now, before = self._clock(), json.dumps(self._low)
        self._low = [mark for mark in self._low if self._open(mark, now)]
        new = []
        for item in self._usage.current():
            # The weekly window has no warning level of Delibra's own, so only its pause level counts.
            if quota_verdict(item, settings=self._settings) not in (
                    ("pause",) if item.window == "seven_day" else ("warning", "pause")):
                continue
            known = next((mark for mark in self._low
                          if tuple(mark["window"]) == item.key and self._same(mark, item)), None)
            if known is None:
                self._low.append({"window": list(item.key), "announced_at": now.isoformat(),
                                  "resets_at": item.resets_at and item.resets_at.isoformat()})
                new.append(item)
            elif known["resets_at"] is None and item.resets_at is not None:
                known["resets_at"] = item.resets_at.isoformat()
        if json.dumps(self._low) == before or not self._save():
            return
        for item in new:
            left = item.remaining_percent
            self._notices.send("quota_low", None, "Quota is low", window_name(item.provider, item.window)
                               + (f": {left:.0f}% left" if left is not None else " limit is close"),
                               path="", view="quota")

    @staticmethod
    def _same(mark: dict[str, Any], item: RateLimitObservation) -> bool:
        # Against the first reset time announced, so many small shifts never add up to a new window.
        reset = _when(mark["resets_at"])
        return reset is None or item.resets_at is None or abs(item.resets_at - reset) < SAME_WINDOW

    @staticmethod
    def _open(mark: dict[str, Any], now: datetime) -> bool:
        """Whether the window can still be the current one."""

        # Only differences: a provider's reset time may lie at the end of the calendar.
        reset, window = _when(mark["resets_at"]), mark["window"][2]
        if reset is not None:
            return now - reset < SAME_WINDOW
        length = WINDOWS[window][1] if window in WINDOWS else timedelta(days=7)
        return now - datetime.fromisoformat(mark["announced_at"]) < length

    # --- Quota is back -----------------------------------------------------------------------

    @never_raises
    def stopped(self, *, run_id: str, workflow: bool, project_id: str, number: int, stop: str,
                window: RateLimitObservation | None) -> None:
        """Quota stopped a run, or a task of a workflow run: each task waits for its own window.
        `stop` tells this stop from every other one of the run. A stop that is over stays listed
        until its reset, and is then found to be over."""

        if self.damaged or window is None or window.resets_at is None or run_id in self._used:
            return
        kept = [entry for entry in self._waiting if (entry["run"], entry["stop"]) != (run_id, stop)]
        if len(kept) >= WAITING_KEPT:
            LOGGER.warning("too many stopped runs wait for a quota reset; the oldest is not announced")
        self._waiting = [*kept[-(WAITING_KEPT - 1):], {
            "run": run_id, "workflow": workflow, "project": project_id, "number": number, "stop": stop,
            "window": list(window.key), "resets_at": window.resets_at.isoformat()}]
        self._save()
        self._wake.set()

    def wake(self) -> None:
        """A project is open again: its runs can be looked at."""

        self._wake.set()

    def _askable(self) -> list[dict[str, Any]]:
        return [entry for entry in self._waiting if not self._closed(entry["project"])]

    async def watch(self) -> None:
        """One task for all windows; it sleeps while no run waits for one."""

        while True:
            self._wake.clear()
            if not (askable := self._askable()):
                await self._wake.wait()
                continue
            until = min(datetime.fromisoformat(entry["resets_at"]) for entry in askable) - self._clock()
            if until > timedelta(0):
                try:
                    async with asyncio.timeout(min(until.total_seconds() + 0.01, self._step)):
                        await self._wake.wait()
                except TimeoutError:
                    pass
                continue
            try:
                self.windows_reset()
            except Exception:
                LOGGER.exception("the quota-back check failed")
                await asyncio.sleep(self._step)

    def windows_reset(self) -> None:
        now, askable = self._clock(), self._askable()
        over = [entry for entry in askable if datetime.fromisoformat(entry["resets_at"]) <= now]
        # Readings of one window name times that differ a little: its runs go together, as one notice.
        due = [entry for entry in askable if any(
            entry["window"] == first["window"] and datetime.fromisoformat(entry["resets_at"])
            - datetime.fromisoformat(first["resets_at"]) < SAME_WINDOW for first in over)]
        wanted = read_switches(self._notices.home)["quota_back"]
        stopped: dict[str, dict[str, Any]] = {}  # by run: two of its tasks are still one notice
        for entry in due if wanted else ():
            if entry["run"] not in stopped and entry["run"] not in self._used and self._still_stopped(entry):
                stopped[entry["run"]] = entry
        if len(self._used) + len(stopped) > RUNS_KEPT:
            LOGGER.warning("the list of runs told about is full; quota-back notices have ended")
            stopped = {}
        self._waiting = [entry for entry in self._waiting if entry not in due and entry["run"] not in stopped]
        # Used up even when nobody hears it (no page open, or too late): never sent afterwards.
        self._used = [*self._used, *stopped]
        if not self._save():
            return
        groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        for entry in stopped.values():
            if now - datetime.fromisoformat(entry["resets_at"]) <= TOO_LATE:
                groups.setdefault(tuple(entry["window"]), []).append(entry)
        for (provider, _account, window), entries in groups.items():
            back = f"{window_name(provider, window)} quota is back"
            first = entries[0]
            run = f"{'Run' if first['workflow'] else 'Auto'} {first['number']}"
            if len(entries) == 1:
                path = f"/workflows/{first['number']}" if first["workflow"] else "/chat"
                self._notices.send("quota_back", first["project"], run, f"{back}; you can continue it",
                                   path=path, view="quota", replay=False)
            else:
                self._notices.send("quota_back", None, back,
                                   f"{count(len(entries), 'stopped run')} can continue", path="/", view="quota",
                                   replay=False)

    # --- The file ----------------------------------------------------------------------------

    def _save(self) -> bool:
        if self.damaged:
            return False
        try:
            atomic_write_owned_json(self._path, self._settings.home, {
                "format": FORMAT, "low": self._low, "waiting": self._waiting, "used": self._used})
            return True
        except Exception as exc:
            LOGGER.warning("notices.json could not be saved (%s); the quota notice is skipped", type(exc).__name__)
            return False

    def _load(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
        if not os.path.lexists(self._path):
            return [], [], []
        try:
            contents = read_owned_bytes(self._path, self._settings.home, FILE_LIMIT)
            if contents.truncated:
                raise ValueError("too large")
            raw = json.loads(contents.data.decode("utf-8"))
            if not isinstance(raw, dict) or set(raw) != {"format", "low", "waiting", "used"} or raw["format"] != FORMAT:
                raise ValueError("unknown contents")
            low, waiting, used = raw["low"], raw["waiting"], raw["used"]
            if not all(isinstance(part, list) for part in (low, waiting, used)):  # a text can be gone through too
                raise ValueError("a list is invalid")
            if len(waiting) > WAITING_KEPT or len(used) > RUNS_KEPT or not all(isinstance(run, str) for run in used):
                raise ValueError("the runs are invalid")
            told = set(used)
            if len(told) < len(used) or any(isinstance(entry, dict) and entry.get("run") in told for entry in waiting):
                raise ValueError("a run was told twice, or still waits after it was told")
            return [_checked(mark, LOW_MARK) for mark in low], [_checked(entry, WAITING) for entry in waiting], used
        except Exception as exc:
            # Starting empty could announce a run a second time. The file stays as it is.
            self.damaged = True
            LOGGER.warning("notices.json in Delibra's home folder cannot be read (%s); no quota notices until it "
                           "is deleted and Delibra restarted", type(exc).__name__)
            return [], [], []
