"""The highest round and note numbers of agents that were removed, by agent id (AR-16).

An archive can bring an agent back after its folder, and the numbers in it, are gone. Without this
file its next round could take a number that was already used. It is never archived or restored.
"""

from __future__ import annotations

from collections.abc import Iterable
import json
import logging
import os
from pathlib import Path
import re
import stat
from typing import TYPE_CHECKING, Any

from app.storage import OwnershipError, StorageError, atomic_write_json_recovery_pair

if TYPE_CHECKING:
    from app.storage import ProjectStore

LOGGER = logging.getLogger(__name__)
COUNTERS_NAME = "agent-counters.json"
FORMAT = "delibra-agent-counters/1"
MAX_BYTES = 16 * 1024 * 1024  # about 200,000 removed agents


def _number(row: Any, key: str, least: int) -> int:
    value = row.get(key) if isinstance(row, dict) else None
    return value if type(value) is int and value > least else least


def _read(path: Path) -> bytes:
    """A small file of ours: never through a link, and never waiting for a pipe."""

    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise StorageError(f"{path.name} is not a file Delibra wrote; move it away first")
        return handle.read(MAX_BYTES)


def _load(store: ProjectStore) -> dict[str, Any]:
    path = store.root / COUNTERS_NAME
    for copy in (path, path.with_name(f"{COUNTERS_NAME}.bak")):
        try:
            data = json.loads(_read(copy))
        except FileNotFoundError:
            continue
        except OSError as exc:  # it may still hold numbers, which the next write would drop
            raise StorageError(f"{copy.name} cannot be read: {exc.strerror}") from exc
        except (ValueError, RecursionError):
            LOGGER.warning("%s is damaged", copy)
            continue
        if isinstance(data, dict) and data.get("format") == FORMAT and isinstance(data.get("agents"), dict):
            return data["agents"]
    return {}


def issued(store: ProjectStore, session_id: str) -> tuple[int, int]:
    """(highest round, next note number) this agent id has had when it was removed; (0, 1) if never."""

    row = _load(store).get(session_id)
    return _number(row, "rounds", 0), _number(row, "next_note", 1)


def _highest_round(store: ProjectStore, session_id: str) -> int:
    try:
        return store.allocate_round(session_id) - 1
    except (FileNotFoundError, OwnershipError):  # no rounds folder of ours: the agent's own record has the rest
        config = store.load_session(session_id)
        return max([record.n for record in config.rounds] + [config.context_baseline_round, config.round_floor])


def _next_note(store: ProjectStore, session_id: str) -> int:
    from app.notes import NoteStore

    notes = NoteStore(store.session_dir(session_id))
    try:
        return notes.load().next_id
    except StorageError:
        LOGGER.warning("%s is damaged", notes.history_path)
    # A damaged list must not keep the agent from being deleted: take the highest number still in it.
    found = [1]
    for copy in (notes.history_path, notes.history_path.with_name(f"{notes.history_path.name}.bak")):
        if copy.is_file() and not copy.is_symlink():
            data = copy.read_bytes()
            found += [int(number) for number in re.findall(rb'"next_id":\s*(\d{1,9})\b', data)]
            found += [int(number) + 1 for number in re.findall(rb'"N(\d{1,9})"', data)]
    return max(found)


def remember(store: ProjectStore, session_ids: Iterable[str]) -> None:
    """Call it before the agents' folders go. Raises StorageError when the numbers cannot be read or
    written; the folders must stay then, as nothing else holds the numbers."""

    agents = _load(store)
    changed = False
    for session_id in session_ids:
        rounds, note = issued(store, session_id)
        try:
            now = {"rounds": max(rounds, _highest_round(store, session_id)), "next_note": max(note, _next_note(store, session_id))}
        except OSError as exc:
            raise StorageError(f"the numbers of agent {session_id} cannot be read: {exc.strerror}") from exc
        if now not in ({"rounds": 0, "next_note": 1}, agents.get(session_id)):
            agents[session_id], changed = now, True
    if changed:
        atomic_write_json_recovery_pair(store.root / COUNTERS_NAME, {"format": FORMAT, "agents": agents})
