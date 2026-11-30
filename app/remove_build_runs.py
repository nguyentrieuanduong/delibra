"""One-time removal of the retired Build format, under the project and session locks."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any
from uuid import uuid4

from app.convert_store import ConversionStore
from app.download_store import DownloadStore
from app.models import AUTO_FORMAT, SessionConfig
from app.notes import NoteStore
from app.questions import QuestionStore
from app.storage import (
    AUTO_INDEX_FORMAT, CANONICAL_AUTO_NUMBER, ID_PATTERN, BuildRemoval, OwnershipError,
    ProjectStore, StorageError, _assert_no_symlink_components, _fsync_directory,
    _remove_owned_entry, atomic_write_json_recovery_pair, load_json_recover,
    open_project_directory, validate_id,
)

LOGGER = logging.getLogger(__name__)
_DISCARD = re.compile(r"\.discard-[0-9a-f]{32}")


@dataclass(frozen=True)
class _Run:
    path: Path
    id: str
    number: int | None
    data: dict[str, Any]


def _scan(store: ProjectStore) -> tuple[list[_Run], set[str]]:
    runs = []
    unresolved = set()
    for path in store.auto_runs_root.iterdir():
        if path.name.startswith("."):
            if _DISCARD.fullmatch(path.name):
                try:
                    _remove_owned_entry(path)
                    _fsync_directory(path.parent)
                except OSError:
                    unresolved.add(path.name)
            continue
        try:
            if not (CANONICAL_AUTO_NUMBER.fullmatch(path.name) or ID_PATTERN.fullmatch(path.name)):
                raise OwnershipError("invalid Auto directory name")
            _assert_no_symlink_components(path, store.auto_runs_root, allow_missing_leaf=False)
            for name in ("config.json", "config.json.bak"):
                candidate = path / name
                if candidate.is_symlink() or (candidate.exists() and not candidate.is_file()):
                    raise OwnershipError("invalid Auto config file")
            data = load_json_recover(path / "config.json")
            if not isinstance(data, dict) or data.get("format") != AUTO_FORMAT or data.get("project_id") != store.project.id:
                raise OwnershipError("invalid Auto identity")
            run_id = validate_id(data.get("id"), "Auto run id")
            number = data.get("number")
            if number is not None and (type(number) is not int or number < 1):
                raise OwnershipError("invalid Auto run number")
            if path.name not in (run_id, str(number)):
                raise OwnershipError("Auto identity does not match directory")
            runs.append(_Run(path, run_id, number, data))
        except (OSError, TypeError, ValueError, StorageError):
            unresolved.add(path.name)
    ids = Counter(run.id for run in runs)
    numbers = Counter(run.number for run in runs if run.number is not None)
    unresolved.update(run.path.name for run in runs if ids[run.id] > 1 or numbers[run.number] > 1)
    return runs, unresolved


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
            for suffix in ("md", "prompt.md", "partial.md"):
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


def _remove_run(store: ProjectStore, run: _Run, next_number: int, view_limit: int) -> None:
    if run.number is None:
        raise OwnershipError("Build run has no number")
    sessions = {session.id: session for session in store.list_sessions()}
    by_session = _owned_rounds(run, sessions)
    pairs = {(sid, n) for sid, numbers in by_session.items() for n in numbers}
    # A project can contain an agent-created symlink at the downloads metadata
    # location. Never follow it to read or replace another project's records.
    downloads = store.root / "downloads"
    _assert_no_symlink_components(downloads, store.root, allow_missing_leaf=True)
    if downloads.exists():
        for name in ("requests.json", "conversions.json"):
            _assert_no_symlink_components(downloads / name, store.root, allow_missing_leaf=True)
    numbers = {run.number}
    DownloadStore(store.root).drop_runs(numbers, pairs)
    ConversionStore(store.root).drop_runs(numbers, pairs)
    QuestionStore(store.root, view_limit).drop_runs(numbers)
    NoteStore(store.root).drop_runs(numbers, next_number)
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


def remove_build_runs(store: ProjectStore, question_view_limit: int, *, reconcile_interrupted: bool) -> BuildRemoval:
    manifest = store._load_manifest()
    if manifest.get("build_runs_removed") is True:
        return BuildRemoval(0, [])
    runs, unresolved = _scan(store)
    active = store.active_auto_run_id()
    if active and reconcile_interrupted:
        # Only startup or Retry under all session locks, after checking that
        # no in-memory owner exists. The retired engine cannot resume the turn.
        if any(r.id == active and r.data.get("kind") == "build" and r.path.name not in unresolved for r in runs):
            store.clear_auto_reservation(active)
            manifest = store._load_manifest()
    store.require_auto_inactive()
    builds = [r for r in runs if r.data.get("kind") == "build" and r.path.name not in unresolved]
    if builds:
        # Reserve numbers before erasing evidence, even if the index is damaged.
        next_number = max(
            store._recovered_auto_high_water() or 1,
            max((int(p.name) for p in store.auto_runs_root.iterdir() if CANONICAL_AUTO_NUMBER.fullmatch(p.name)), default=0) + 1,
        )
        entries = {r.id: r.number for r in runs if r.path.name == str(r.number) and r.path.name not in unresolved}
        index = {"format": AUTO_INDEX_FORMAT, "next_number": next_number, "runs": entries}
        atomic_write_json_recovery_pair(store.auto_index_path, index)
    removed = 0
    for run in builds:
        try:
            _remove_run(store, run, next_number, question_view_limit)
        except (OSError, TypeError, ValueError, StorageError):
            LOGGER.warning("Build removal needs input for project %s directory %s", store.project.id, run.path.name,
                           exc_info=True)
            unresolved.add(run.path.name)
            continue
        entries.pop(run.id, None)
        atomic_write_json_recovery_pair(store.auto_index_path, index)
        removed += 1
    store._invalidate_auto_directory_cache()
    remaining, problems = _scan(store)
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
