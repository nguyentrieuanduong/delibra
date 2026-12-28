"""Account-level quota state: one merged view per provider, account and window.

Delibra permits runs in different projects at once, so an older turn can finish
after a newer one. Every write therefore goes through a conservative merge that
cannot erase a warning or a pause, and every read applies expiry and staleness
so a closed window can never make Delibra believe it is still over limit.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import time

from app.config import Settings
from app.models import RateLimitObservation
from app.storage import atomic_write_owned_json, read_owned_bytes


# `rejected > warning > healthy > unknown`, the strength order the merge and the
# status-only providers both rank by.
STATUS_STRENGTH = {"unknown": 0, "healthy": 1, "warning": 2, "rejected": 3}

_VERDICT_STRENGTH = {"unknown": 0, "ok": 1, "warning": 2, "pause": 3}

LOGGER = logging.getLogger(__name__)
USAGE_FORMAT = "delibra-usage/1"
USAGE_FILE_LIMIT = 256 * 1024
# ``usage.json`` is written at most this often (user, 2026-12-10: every 5-60 s,
# not configurable). Memory is never throttled, so the badge and Auto always read
# the newest state; a crash can lose at most this window of advisory readings.
USAGE_PERSIST_MIN_SECONDS = 10.0
USAGE_PERSISTENCE_WARNING = (
    "quota state could not be persisted; it will not survive a restart"
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def merge_rate_limit(
    stored: RateLimitObservation | None, incoming: RateLimitObservation
) -> RateLimitObservation:
    """Combine two live observations of the same window, never losing a signal.

    The caller must have dropped an expired ``stored`` entry first: merging into
    a window that has already closed would preserve its reset instant and then
    report the strongest observation the monitor ever receives as ``unknown``.
    """

    if stored is None:
        return incoming
    if stored.key != incoming.key:
        raise ValueError("rate-limit observations of different windows cannot merge")
    if incoming.observed_at < stored.observed_at:
        return stored
    if stored.resets_at is not None and incoming.resets_at is not None:
        if incoming.resets_at > stored.resets_at:
            return incoming
        if incoming.resets_at < stored.resets_at:
            return stored
    percentages = [
        value
        for value in (stored.used_percent, incoming.used_percent)
        if value is not None
    ]
    strongest = max(
        (stored.status, incoming.status), key=lambda status: STATUS_STRENGTH[status]
    )
    return RateLimitObservation(
        provider=incoming.provider,
        account_key=incoming.account_key,
        window=incoming.window,
        used_percent=max(percentages) if percentages else None,
        status=strongest,
        # An observation without a reset instant can raise the used figure or
        # strengthen the status, and can never extend or clear a live expiry.
        resets_at=stored.resets_at if incoming.resets_at is None else incoming.resets_at,
        observed_at=incoming.observed_at,
        source=incoming.source,
    )


def quota_verdict(
    observation: RateLimitObservation | None, *, settings: Settings
) -> str:
    """Grade one window as ``ok``, ``warning``, ``pause`` or ``unknown``.

    modifications.md:4 states both thresholds as *remaining* capacity, so the
    comparison is strict: exactly 20 % or 8 % remaining has not fallen below
    the limit and must not fire. The 20 % warning is a five-hour rule; the
    weekly window is stated with a pause threshold only.
    """

    if observation is None:
        return "unknown"
    status_verdict = {
        "rejected": "pause",
        "warning": "warning",
        "healthy": "ok",
        "unknown": "unknown",
    }[observation.status]

    remaining = observation.remaining_percent
    if remaining is None:
        return status_verdict
    if observation.window == "seven_day":
        percent_verdict = (
            "pause"
            if remaining < settings.usage_weekly_pause_remaining_percent
            else "ok"
        )
    elif remaining < settings.usage_pause_remaining_percent:
        percent_verdict = "pause"
    elif remaining < settings.usage_warn_remaining_percent:
        percent_verdict = "warning"
    else:
        percent_verdict = "ok"
    return max(
        (status_verdict, percent_verdict), key=lambda verdict: _VERDICT_STRENGTH[verdict]
    )


def _shown(observation: RateLimitObservation | None) -> tuple | None:
    """What the badge renders of one window; ``observed_at`` alone moves nothing."""

    if observation is None:
        return None
    return (observation.used_percent, observation.status, observation.resets_at)


class UsageMonitor:
    """The single account-wide quota view, shared by the runner and Auto."""

    def __init__(
        self,
        *,
        settings: Settings,
        clock: Callable[[], datetime] = _utc_now,
        persist: bool = True,
        persist_min_seconds: float = USAGE_PERSIST_MIN_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._persist = persist
        self._persist_min_seconds = persist_min_seconds
        self._monotonic = monotonic
        self._last_write: float | None = None
        # The trailing write that covers every reading recorded inside the gap.
        self._pending: asyncio.TimerHandle | None = None
        # Told when a record changes what the badge shows (main.py wires it to
        # the page channel). Never told about the file.
        self.on_change: Callable[[], None] | None = None
        self._path = settings.home / "usage.json"
        self.durability_degraded = False
        self._entries = self._load() if persist else {}

    def record(self, observation: RateLimitObservation) -> str | None:
        """Merge a reading at once; write the file at once or after the gap.

        Only an immediate write can hand a failure back to the run recording
        it. A deferred one sets ``durability_degraded``, which the badge shows.
        """

        before = self._live(self._entries.get(observation.key))
        merged = merge_rate_limit(before, observation)
        self._entries[observation.key] = merged
        if _shown(before) != _shown(merged):
            self._notify()
        if not self._persist or self._pending is not None:
            return None
        if self._last_write is not None:
            gap = self._persist_min_seconds - (self._monotonic() - self._last_write)
            if gap > 0:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    # No loop to defer on (a synchronous caller): write now.
                    loop = None
                if loop is not None:
                    self._pending = loop.call_later(gap, self._write_pending)
                    return None
        return self._write()

    def _notify(self) -> None:
        if self.on_change is None:
            return
        try:
            self.on_change()
        except Exception:
            # Advisory display only: the run that recorded must never fail on it.
            LOGGER.warning("Quota change listener failed", exc_info=True)

    def flush(self) -> str | None:
        """Write what the gap held back; for shutdown, before the loop closes."""

        if self._pending is None:
            return None
        self._pending.cancel()
        self._pending = None
        return self._write()

    def _write_pending(self) -> None:
        self._pending = None
        self._write()

    def _write(self) -> str | None:
        self._last_write = self._monotonic()
        try:
            atomic_write_owned_json(
                self._path,
                self._settings.home,
                {
                    "format": USAGE_FORMAT,
                    "observations": [
                        item.to_dict()
                        for _, item in sorted(self._entries.items())
                        if self._live(item) is not None
                    ],
                },
            )
        except Exception:
            self.durability_degraded = True
            LOGGER.warning("Quota state persistence failed", exc_info=True)
            return USAGE_PERSISTENCE_WARNING
        self.durability_degraded = False
        return None

    def report(
        self, provider: str, window: str, account_key: str = "default"
    ) -> RateLimitObservation | None:
        """The current observation, or ``None`` when quota state is unknown."""

        return self._live(self._entries.get((provider, account_key, window)))

    def current(self) -> list[RateLimitObservation]:
        """Every window whose state is known now."""

        return [item for item in self._entries.values() if self._live(item) is not None]

    def verdict(
        self, provider: str, window: str, account_key: str = "default"
    ) -> str:
        return quota_verdict(
            self.report(provider, window, account_key), settings=self._settings
        )

    def _live(
        self, observation: RateLimitObservation | None
    ) -> RateLimitObservation | None:
        if observation is None:
            return None
        now = self._clock()
        if observation.resets_at is not None and now > observation.resets_at:
            return None
        staleness = timedelta(seconds=self._settings.usage_staleness_seconds)
        if now - observation.observed_at > staleness:
            return None
        return observation

    def _load(self) -> dict[tuple[str, str, str], RateLimitObservation]:
        if not os.path.lexists(self._path):
            return {}
        try:
            contents = read_owned_bytes(
                self._path, self._settings.home, USAGE_FILE_LIMIT
            )
            if contents.truncated:
                raise ValueError("usage state exceeds its byte limit")
            raw = json.loads(contents.data.decode("utf-8"))
            if (
                not isinstance(raw, dict)
                or set(raw) != {"format", "observations"}
                or raw.get("format") != USAGE_FORMAT
                or not isinstance(raw.get("observations"), list)
            ):
                raise ValueError("usage state has an invalid shape")
            entries: dict[tuple[str, str, str], RateLimitObservation] = {}
            for item in raw["observations"]:
                if not isinstance(item, dict):
                    raise ValueError("usage observation has an invalid shape")
                required = {
                    "provider",
                    "account_key",
                    "window",
                    "status",
                    "observed_at",
                    "source",
                }
                if not required.issubset(item) or not set(item).issubset(
                    required | {"used_percent", "resets_at"}
                ):
                    raise ValueError("usage observation has an invalid shape")
                observation = RateLimitObservation.from_dict(item)
                if observation.key in entries:
                    raise ValueError("usage state repeats one quota window")
                if self._live(observation) is not None:
                    entries[observation.key] = observation
            return entries
        except Exception:
            LOGGER.warning("Discarding unavailable quota state", exc_info=True)
            return {}
