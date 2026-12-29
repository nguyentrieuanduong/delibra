"""One-time removal of the retired Build format, under the project and session locks."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any
from uuid import uuid4

from app.convert_store import ACTIVE as ACTIVE_CONVERSIONS, ConversionStore
from app.download_store import DownloadStore
from app.models import AUTO_FORMAT, SessionConfig
from app.notes import NoteStore
from app.questions import QuestionStore
from app.storage import (
    ACTIVE_AUTO_STATUSES, AUTO_CREATING_PATTERN, AUTO_INDEX_FORMAT, AUTO_STATUSES, CANONICAL_AUTO_NUMBER, ID_PATTERN,
    TERMINAL_AUTO_STATUSES, AutoMigrationIssue, BuildRemoval, ConflictError, OwnershipError,
    ProjectFileDisplayError, ProjectFileSecurityError, ProjectStore, StorageError, _fsync_directory,
    _remove_owned_entry, atomic_write_json_recovery_pair, load_owned_json_recover,
    open_project_directory, utc_now, validate_id,
)

LOGGER = logging.getLogger(__name__)
_DISCARD = re.compile(r"\.discard-[0-9a-f]{32}")


@dataclass(frozen=True)
class _Run:
    path: Path
    id: str
    number: int | None
    data: dict[str, Any]


def _scan(
    store: ProjectStore, indexed_runs: dict[str, int], *, clean_discard: bool = False,
) -> tuple[list[_Run], set[str], int]:
    runs = []
    unresolved = set()
    ids: dict[str, set[str]] = defaultdict(set)
    numbers: dict[int, set[str]] = defaultdict(set)
    for path in store.auto_runs_root.iterdir():
        name = path.name
        if name.startswith("."):
            creating = AUTO_CREATING_PATTERN.fullmatch(name)
            if creating:
                numbers[int(creating.group(2))].add(name)
                ids[creating.group(1)].add(name)
            elif clean_discard and _DISCARD.fullmatch(name):
                try:
                    _remove_owned_entry(path)
                    _fsync_directory(path.parent)
                except OSError:
                    unresolved.add(name)
            continue
        uuid_name = ID_PATTERN.fullmatch(name) is not None
        numeric_name = CANONICAL_AUTO_NUMBER.fullmatch(name) is not None
        if uuid_name:
            ids[name].add(name)
        if numeric_name or (not uuid_name and re.fullmatch(r"0+[0-9]+", name)):
            numbers[int(name)].add(name)
        try:
            data = load_owned_json_recover(path / "config.json", store.root)
            if not isinstance(data, dict) or data.get("format") != AUTO_FORMAT or data.get("project_id") != store.project.id:
                raise OwnershipError("invalid Auto identity")
            number = data.get("number")
            if type(number) is int and number > 0:
                numbers[number].add(name)
            run_id = validate_id(data.get("id"), "Auto run id")
            ids[run_id].add(name)
            if number is not None and (type(number) is not int or number < 1):
                raise OwnershipError("invalid Auto run number")
            if name not in (run_id, str(number)) or not (numeric_name or uuid_name):
                raise OwnershipError("Auto identity does not match directory")
            if data.get("kind") == "build":
                status = data.get("status")
                if not isinstance(status, str) or status not in AUTO_STATUSES:
                    raise OwnershipError("invalid retired Build status")
            runs.append(_Run(path, run_id, number, data))
        except (OSError, TypeError, ValueError, StorageError):
            unresolved.add(name)
    # A persisted mapping connects UUID and number even when that UUID's
    # config is unreadable. A dangling mapping still reserves its number.
    for run_id, number in indexed_runs.items():
        numbers[number].update(ids.get(run_id, ()))
    indexed_owners: dict[int, set[str]] = defaultdict(set)
    for run_id, number in indexed_runs.items():
        indexed_owners[number].add(run_id)
    for run in runs:
        if run.id in indexed_runs and run.number is not None and indexed_runs[run.id] != run.number:
            unresolved.add(run.path.name)
        # The index gives this number to another run, even one whose
        # directory is gone: histories tagged with it may be that run's.
        if run.number is not None and indexed_owners.get(run.number, set()) - {run.id}:
            unresolved.add(run.path.name)
    for owners in (*ids.values(), *numbers.values()):
        if len(owners) > 1:
            unresolved.update(owners)
    return runs, unresolved, max(numbers, default=0)


def legacy_assignment_floor(store: ProjectStore, indexed_runs: dict[str, int]) -> tuple[int, tuple[AutoMigrationIssue, ...]]:
    """Reserve every number and verify identities before renaming a legacy discussion."""
    _, unresolved, highest = _scan(store, indexed_runs)
    return highest + 1, tuple(
        AutoMigrationIssue(child, "Auto run ownership needs input") for child in sorted(unresolved)
    )


def stop_retired_run(store: ProjectStore, reference: str) -> None:
    runs, unresolved, _ = _scan(store, _removal_index(store).get("runs", {}))
    for run in runs:
        if run.path.name in unresolved or reference not in (run.id, str(run.number)):
            continue
        if run.data.get("kind") != "build" or run.data.get("status") not in ACTIVE_AUTO_STATUSES:
            continue
        if store.retired_runs_to_stop().get(run.path.name) != run.id:
            break
        if store.active_auto_run_id() not in (None, run.id):
            raise ConflictError("another Auto run holds the project reservation")
        run.data.update(status="stopped", finished_at=utc_now(), terminal_reason="stopped by user")
        atomic_write_json_recovery_pair(run.path / "config.json", run.data)
        manifest = store._load_manifest()
        if manifest.get("active_auto_run_id") == run.id:
            manifest.pop("active_auto_run_id")
        manifest["build_removal_stop"].pop(run.path.name)
        atomic_write_json_recovery_pair(store.manifest_path, manifest)
        return
    raise ConflictError("The retired run changed. Retry Auto migration in project settings.")


def _removal_index(store: ProjectStore) -> dict:
    try:
        return store._load_auto_index()
    except (ProjectFileSecurityError, ProjectFileDisplayError):
        raise
    except StorageError:
        return {}


def _owned_rounds(run: _Run, sessions: dict[str, SessionConfig]) -> dict[str, set[int]]:
    by_session: dict[str, set[int]] = defaultdict(set)
    turns = run.data.get("discussion", [])
    if not isinstance(turns, list):
        raise OwnershipError("invalid Build turn list")
    for turn in turns:
        if not isinstance(turn, dict):
            raise OwnershipError("invalid Build turn")
        session_id = validate_id(turn.get("session_id"), "Build session id")
        n = turn.get("round_n")
        if type(n) is not int or n < 1:
            raise OwnershipError("invalid Build round number")
        by_session[session_id].add(n)
    for session in sessions.values():
        for row in session.rounds:
            if row.auto and row.auto.auto_id == run.id:
                by_session[session.id].add(row.n)
            elif row.n in by_session.get(session.id, ()):
                raise OwnershipError("the Build turn names a round with a different owner")
    return by_session


def _remove_round_files(store: ProjectStore, session: SessionConfig, numbers: set[int]) -> None:
    rounds = store.rounds_dir(session.id)
    workspace = store.workspace_dir(session.id)
    with open_project_directory(store.root, rounds.relative_to(store.root).parts) as parent:
        for n in numbers:
            for suffix in ("md", "prompt.md", "partial.md", "system.md"):
                try:
                    os.unlink(f"round-{n:02d}.{suffix}", dir_fd=parent)
                except FileNotFoundError:
                    pass
    with open_project_directory(store.root, workspace.relative_to(store.root).parts) as parent:
        try:
            inputs = os.open("inputs", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        except FileNotFoundError:
            return
        try:
            for n in numbers:
                name = f"round-{n:02d}"
                try:
                    info = os.stat(name, dir_fd=inputs, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    shutil.rmtree(name, dir_fd=inputs)
                else:
                    os.unlink(name, dir_fd=inputs)
        finally:
            os.close(inputs)


def _drop_transfers(root: Path, numbers: set[int], pairs: set[tuple[str, int]]) -> None:
    downloads = DownloadStore(root)
    conversions = ConversionStore(root)
    book = downloads.load()
    for item in book.requests:
        if item.auto_run not in numbers and (item.agent, item.round_n) not in pairs:
            continue
        if (item.state in {"checking", "queued", "downloading"}
                or item.convert_state in ACTIVE_CONVERSIONS or item.id in book.reservations):
            raise ConflictError("Wait for the download to finish, then retry Auto migration.")
    for item in conversions.load():
        if (item.auto_run in numbers or (item.agent, item.round_n) in pairs) and item.state in ACTIVE_CONVERSIONS:
            raise ConflictError("Wait for the conversion to finish, then retry Auto migration.")
    downloads.drop_runs(numbers, pairs)
    conversions.drop_runs(numbers, pairs)


_DropTransfers = Callable[[Path, set[int], set[tuple[str, int]]], None]


def _remove_run(
    store: ProjectStore, run: _Run, next_number: int, view_limit: int, drop_transfers: _DropTransfers,
) -> None:
    if run.number is None:
        raise OwnershipError("Build run has no number")
    sessions = {session.id: session for session in store.list_sessions()}
    by_session = _owned_rounds(run, sessions)
    pairs = {(sid, n) for sid, numbers in by_session.items() for n in numbers}
    numbers = {run.number}
    questions = QuestionStore(store.root, view_limit)
    notes = NoteStore(store.root)
    # Validate every source before deleting any record. Session/project locks
    # protect histories, and transfer writers share the event loop.
    question_book = questions.load()
    note_book = notes.load()
    drop_transfers(store.root, numbers, pairs)
    questions.drop_runs(numbers, question_book)
    notes.drop_runs(numbers, next_number, note_book)
    for sid, numbers in by_session.items():
        session = sessions.get(sid)
        if session is None:
            continue  # An agent may already have been deleted.
        _remove_round_files(store, session, numbers)
        session.round_floor = max(session.round_floor, *numbers)
        session.rounds = [r for r in session.rounds if r.n not in numbers]
        if session.context_observation and session.context_observation.round_n in numbers:
            session.context_observation = None
        store.save_session(session, replace_recovery=True)

    discard = run.path.with_name(f".discard-{uuid4().hex}")
    os.rename(run.path, discard)
    _fsync_directory(run.path.parent)
    _remove_owned_entry(discard)
    _fsync_directory(run.path.parent)


async def remove_build_runs_locked(store: ProjectStore, question_view_limit: int) -> BuildRemoval:
    """Keep directory I/O off-loop; transfer writers run synchronously on the server loop."""
    loop = asyncio.get_running_loop()

    async def prune(root: Path, numbers: set[int], pairs: set[tuple[str, int]]) -> None:
        _drop_transfers(root, numbers, pairs)

    def on_loop(root: Path, numbers: set[int], pairs: set[tuple[str, int]]) -> None:
        asyncio.run_coroutine_threadsafe(prune(root, numbers, pairs), loop).result()

    task = asyncio.create_task(asyncio.to_thread(
        remove_build_runs, store, question_view_limit, reconcile_interrupted=True, drop_transfers=on_loop,
    ))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Keep the caller's project and session locks until the worker exits.
        await task
        raise


def remove_build_runs(
    store: ProjectStore, question_view_limit: int, *, reconcile_interrupted: bool,
    drop_transfers: _DropTransfers = _drop_transfers,
) -> BuildRemoval:
    manifest = store._load_manifest()
    if manifest.get("build_runs_removed") is True:
        return BuildRemoval(0, [])
    try:
        index = _removal_index(store)
    except (ProjectFileSecurityError, ProjectFileDisplayError):
        runs, unresolved, _ = _scan(store, {})
        unresolved.add(store.auto_index_path.name)
        unresolved.update(run.path.name for run in runs if run.data.get("kind") == "build")
        manifest.pop("build_removal_stop", None)
        manifest["build_removal_issues"] = sorted(unresolved)
        atomic_write_json_recovery_pair(store.manifest_path, manifest)
        return BuildRemoval(0, sorted(unresolved))
    runs, unresolved, highest = _scan(store, index.get("runs", {}), clean_discard=True)
    entries = dict(index["runs"]) if index else {
        r.id: r.number for r in runs if r.path.name == str(r.number) and r.path.name not in unresolved
    }
    next_number = max(index.get("next_number", 1), highest + 1)
    reserved = {"format": AUTO_INDEX_FORMAT, "next_number": next_number, "runs": entries}
    if index != reserved:
        atomic_write_json_recovery_pair(store.auto_index_path, reserved)
    active = store.active_auto_run_id()
    builds = [r for r in runs if r.data.get("kind") == "build" and r.path.name not in unresolved]
    stopping = [r for r in builds if r.data.get("status") in ACTIVE_AUTO_STATUSES]
    if stopping:
        if not reconcile_interrupted:
            raise ConflictError("Stop the retired run before retrying Auto migration.")
        manifest["build_removal_stop"] = {r.path.name: r.id for r in stopping}
        unresolved.update(r.path.name for r in stopping)
        manifest["build_removal_issues"] = sorted(unresolved)
        atomic_write_json_recovery_pair(store.manifest_path, manifest)
        return BuildRemoval(0, sorted(unresolved))
    manifest.pop("build_removal_stop", None)
    if active and reconcile_interrupted:
        if any(r.id == active and r.data.get("status") in TERMINAL_AUTO_STATUSES for r in builds):
            manifest.pop("active_auto_run_id", None)
            atomic_write_json_recovery_pair(store.manifest_path, manifest)
    if unresolved and store.active_auto_run_id() is not None:
        manifest["build_removal_issues"] = sorted(unresolved)
        atomic_write_json_recovery_pair(store.manifest_path, manifest)
        return BuildRemoval(0, sorted(unresolved))
    store.require_auto_inactive()
    removed = 0
    for run in builds:
        try:
            _remove_run(store, run, next_number, question_view_limit, drop_transfers)
        except (OSError, TypeError, ValueError, StorageError):
            LOGGER.warning("Build removal needs input for project %s directory %s", store.project.id, run.path.name,
                           exc_info=True)
            unresolved.add(run.path.name)
            continue
        entries.pop(run.id, None)
        atomic_write_json_recovery_pair(store.auto_index_path, reserved)
        removed += 1
    store._invalidate_auto_directory_cache()
    remaining, problems, _ = _scan(store, entries)
    unresolved.update(problems)
    unresolved.update(r.path.name for r in remaining if r.data.get("kind") == "build")
    unresolved.update(issue.child for issue in store.scan_auto_runs().issues)
    if unresolved:
        manifest["build_removal_issues"] = sorted(unresolved)
    else:
        manifest.pop("build_removal_issues", None)
        manifest["build_runs_removed"] = True
        store._publish_rebuilt_auto_index(recovery_pair=True)
    atomic_write_json_recovery_pair(store.manifest_path, manifest)
    return BuildRemoval(removed, sorted(unresolved))
