"""Commit requests from agents with code execution (design 2026-11-24, P2).

Agents never write `.git`; they list files and a message, and Delibra commits
exactly those files with hooks and filters off, one commit at a time per project.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import stat
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal

from app.project_git import _git, repository_refusal, trusted_git
from app.questions import (
    SPOOL_FILE,
    SPOOL_FILE_MAX_BYTES,
    OutboxError,
    read_spool_file,
    remove_spool_entry,
    scan_spool,
)
from app.storage import RESERVED_SHARED_ROOTS, StorageError, project_path_parts

LOGGER = logging.getLogger(__name__)
MESSAGE_MAX = 5_000
SUBJECT_MAX = 200
PATHS_MAX = 1_000
REQUESTS_PER_TURN = 20
COMMIT_BUDGET_SECONDS = 60
REASON_MAX = 500
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


class CommitFileError(ValueError):
    """A commit request file broke its contract; the agent reads why in its result."""


@dataclass(frozen=True)
class CommitRequest:
    message: str
    paths: tuple[str, ...]

    @property
    def subject(self) -> str:
        return self.message.strip().splitlines()[0].strip()


@dataclass(frozen=True)
class Scope:
    """What the agent could write this turn, and what is never committed."""

    dirs: tuple[Path, ...]
    files: tuple[Path, ...]
    env_dir: str | None = None
    # Download folders (Delibra's, from its records); compared case-insensitively.
    excluded: tuple[str, ...] = ()


@dataclass(frozen=True)
class CommitResult:
    status: Literal["committed", "refused"]
    commit: str | None = None
    subject: str | None = None
    files: int = 0
    reason: str | None = None

    def for_agent(self) -> dict[str, Any]:
        if self.status == "committed":
            return {"status": "committed", "commit": self.commit, "files": self.files}
        return {"status": "refused", "reason": self.reason}


def _refused(reason: str) -> CommitResult:
    return CommitResult("refused", reason=reason[:REASON_MAX])


def parse(raw: bytes) -> CommitRequest:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise CommitFileError("not JSON") from exc
    if not isinstance(data, dict) or set(data) != {"message", "paths"}:
        raise CommitFileError('expected {"message": "...", "paths": ["..."]}')
    message, paths = data["message"], data["paths"]
    if not isinstance(message, str) or not message.strip() or len(message) > MESSAGE_MAX or "\x00" in message:
        raise CommitFileError(f"message must be 1 to {MESSAGE_MAX} characters")
    if len(message.strip().splitlines()[0].strip()) not in range(1, SUBJECT_MAX + 1):
        raise CommitFileError(f"the message's first line must be 1 to {SUBJECT_MAX} characters")
    if not isinstance(paths, list) or not 1 <= len(paths) <= PATHS_MAX:
        raise CommitFileError(f"paths must list 1 to {PATHS_MAX} files")
    return CommitRequest(message, tuple(dict.fromkeys(_path(item) for item in paths)))


def _path(value: object) -> str:
    if not isinstance(value, str) or any(ord(character) < 32 for character in value):
        raise CommitFileError("each path is text without control characters")
    try:
        parts = project_path_parts(value)
    except StorageError as exc:
        raise CommitFileError(f"path {value!r} must be relative to the project, without ..") from exc
    if not parts:
        raise CommitFileError("a path names the project itself")
    return "/".join(parts)


def _inside(path: str, folder: str) -> bool:
    path, folder = path.casefold(), folder.casefold().strip("/")
    return path == folder or path.startswith(folder + "/")


def scope_refusal(root: Path, relative: str, scope: Scope) -> str | None:
    parts = relative.split("/")
    if any(part.casefold() in RESERVED_SHARED_ROOTS for part in parts):
        return f"{relative}: can never be committed"
    if scope.env_dir is not None and _inside(relative, scope.env_dir):
        return f"{relative}: the environment folder is never committed"
    if any(_inside(relative, folder) for folder in scope.excluded):
        return f"{relative}: the download folder is never committed"
    path = root.joinpath(*parts)
    if not (path in scope.files or any(path == folder or folder in path.parents for folder in scope.dirs)):
        return f"{relative}: outside your write scope"
    try:
        if stat.S_ISDIR(os.lstat(path).st_mode):
            return f"{relative}: list files, not directories"
    except FileNotFoundError:
        pass  # a deletion
    except OSError as exc:
        return f"{relative}: {exc.strerror}"
    return None


async def execute(
    root: Path, request: CommitRequest, *, scope: Scope, agent: str, auto_id: str | None
) -> CommitResult:
    try:
        return await asyncio.wait_for(_commit(root, request, scope, agent, auto_id), COMMIT_BUDGET_SECONDS)
    except TimeoutError:
        return _refused(f"Git took longer than {COMMIT_BUDGET_SECONDS} seconds; check git status")


async def _commit(root: Path, request: CommitRequest, scope: Scope, agent: str, auto_id: str | None) -> CommitResult:
    for relative in request.paths:
        if reason := scope_refusal(root, relative, scope):
            return _refused(reason)
    git = trusted_git(root)
    if git is None:
        return _refused("git was not found on this machine's PATH, or it is inside the project")
    if reason := await repository_refusal(root, git):
        return _refused(reason)
    pathspec = b"".join(path.encode() + b"\0" for path in request.paths)
    # Exact files only: literal pathspecs (no magic, no globs), NUL-separated.
    code, out = await _git(root, "--literal-pathspecs", "add", "-A", "--pathspec-from-file=-",
                           "--pathspec-file-nul", executable=git, stdin=pathspec)
    if code != 0:
        return _refused(out or "git add failed")
    # One final paragraph, so `git interpret-trailers` and %(trailers) see both (never --trailer:
    # its separators and placement follow the repository's trailer.* config).
    trailers = ["-m", "\n".join([f"Delibra-Agent: {agent}", *([f"Delibra-Auto-Run: {auto_id}"] if auto_id else [])])]
    # --only leaves whatever the user staged alone; --no-verify plus hooksPath=/dev/null: no hook runs.
    code, out = await _git(root, "--literal-pathspecs", "commit", "--no-verify", "--only", "-m", request.message,
                           *trailers, "--pathspec-from-file=-", "--pathspec-file-nul", executable=git,
                           stdin=pathspec)
    if code != 0:
        return _refused(out or "git commit failed")
    code, sha = await _git(root, "rev-parse", "HEAD", executable=git)
    _, names = await _git(root, "show", "--name-only", "--format=", "HEAD", executable=git)
    return CommitResult("committed", commit=sha if code == 0 else None, subject=request.subject,
                        files=len([line for line in names.splitlines() if line.strip()]))


async def handle(
    root: Path, raw: bytes, *, scope: Scope, agent: str, auto_id: str | None
) -> CommitResult:
    try:
        request = parse(raw)
    except CommitFileError as exc:
        return _refused(str(exc))
    return await execute(root, request, scope=scope, agent=agent, auto_id=auto_id)


def write_result(results_dir: Path, name: str, result: CommitResult) -> bool:
    """Create results_dir/name exclusively, never through a symlink; False when it
    cannot (the agent replaced the folder or left a file there)."""

    if SPOOL_FILE.fullmatch(name) is None:
        return False
    body = (json.dumps(result.for_agent()) + "\n").encode()
    try:
        parent = os.open(results_dir.parent, _DIRECTORY_FLAGS)
        try:
            directory = os.open(results_dir.name, _DIRECTORY_FLAGS, dir_fd=parent)
        finally:
            os.close(parent)
        try:
            descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                                 dir_fd=directory)
        finally:
            os.close(directory)
    except OSError:
        return False
    try:
        os.write(descriptor, body)
    finally:
        os.close(descriptor)
    return True


INVALID_NAME = "ignored; name a commit file with letters, digits, _ or - (at most 64) and .json"


@dataclass
class CommitTurn:
    """One code-execution turn's commit spool, taken mid-turn and at its end."""

    root: Path
    spool_dir: Path
    results_dir: Path
    scope: Scope | None  # None: the download folders are unknown, so nothing is committed
    agent: str
    auto_id: str | None
    lock: asyncio.Lock
    commits: list[dict[str, Any]] = field(default_factory=list)
    _warnings: dict[str, None] = field(default_factory=dict)
    _consumed: set[tuple[str, str]] = field(default_factory=set)
    _unparsed: dict[str, tuple[int, int]] = field(default_factory=dict)

    @property
    def warnings(self) -> list[str]:
        return list(self._warnings)

    def warn(self, text: str) -> None:
        self._warnings.setdefault(text, None)

    async def harvest(self, *, final: bool) -> None:
        """Execute every complete commit file in order; never raises."""

        try:
            entries = scan_spool(self.spool_dir)
        except (OutboxError, OSError) as exc:
            self.warn(f"commit requests outbox unreadable: {exc}")
            return
        for entry in entries:
            if not entry.valid:
                if final:
                    # The agent polls for a result that never comes: say why in the turn.
                    self.warn(f"commit request {entry.name}: {INVALID_NAME}")
                    self._remove(entry.name)
                continue
            if not final and self._unparsed.get(entry.name) == entry.signature:
                continue
            await self._take(entry.name, entry.signature, final=final)

    async def _take(self, name: str, signature: tuple[int, int], *, final: bool) -> None:
        try:
            data = read_spool_file(self.spool_dir, name)
        except (OutboxError, OSError) as exc:
            self.warn(f"commit request {name}: {exc}")
            self._remove(name)
            return
        if data is None:
            return
        consumed = (name, sha256(data).hexdigest())
        if consumed in self._consumed:
            self._remove(name)
            return
        if not final and len(data) <= SPOOL_FILE_MAX_BYTES and not _is_json(data):
            self._unparsed[name] = signature  # may still be being written
            return
        if len(data) > SPOOL_FILE_MAX_BYTES:
            result = _refused(f"larger than {SPOOL_FILE_MAX_BYTES} bytes")
        elif len(self.commits) >= REQUESTS_PER_TURN:
            result = _refused(f"more than {REQUESTS_PER_TURN} commit requests in one turn")
        elif self.scope is None:
            result = _refused("download records are unreadable, so Delibra cannot tell what to leave out")
        else:
            async with self.lock:
                result = await handle(self.root, data, scope=self.scope, agent=self.agent, auto_id=self.auto_id)
        self._consumed.add(consumed)
        self._unparsed.pop(name, None)
        self._remove(name)
        if not write_result(self.results_dir, name, result):
            self.warn(f"commit request {name}: its result could not be written")
        self.commits.append(
            {"name": name, "sha": result.commit, "subject": result.subject, "files": result.files}
            if result.status == "committed" else {"name": name, "refused": result.reason}
        )

    def _remove(self, name: str) -> None:
        try:
            remove_spool_entry(self.spool_dir, name)
        except (OutboxError, OSError):
            LOGGER.warning("could not remove commit request file %s", name, exc_info=True)


def _is_json(data: bytes) -> bool:
    try:
        json.loads(data)
    except (ValueError, RecursionError):
        return False
    return True

