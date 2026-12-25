"""Commit requests from agents with code execution (design 2026-11-24, P2).

Agents never write `.git`; they list files and a message, and Delibra commits
exactly those files with hooks and filters off, one commit at a time per project.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import stat
import struct
import tempfile
import unicodedata
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal

from app.project_git import (
    HeadNotLocked, _git, git_fields, locked_head, operation_refusal, repository_refusal, trusted_git,
)
from app.questions import (
    SPOOL_FILE,
    SPOOL_FILE_MAX_BYTES,
    SURROGATE,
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
# After a timeout: how long Git gets to say whether the commit happened.
RECONCILE_SECONDS = 10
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
    # "unknown": Git was too slow to say, and its log does not show it; never claimed either way.
    status: Literal["committed", "refused", "unknown"]
    commit: str | None = None
    subject: str | None = None
    files: int = 0
    reason: str | None = None
    warning: str | None = None  # committed, but something the user should look at

    def for_agent(self) -> dict[str, Any]:
        if self.status == "committed":
            return {"status": "committed", "commit": self.commit, "files": self.files,
                    **({"warning": self.warning} if self.warning else {})}
        return {"status": self.status, "reason": self.reason}

    def noting(self, problem: str) -> "CommitResult":
        """The same outcome, with something more that the user should look at."""

        name = "warning" if self.status == "committed" else "reason"
        return replace(self, **{name: "; ".join(filter(None, (getattr(self, name), problem)))})


def _refused(reason: str) -> CommitResult:
    return CommitResult("refused", reason=reason[:REASON_MAX])


def parse(raw: bytes) -> CommitRequest:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise CommitFileError("not JSON") from exc
    return checked(data)


def checked(data: object) -> CommitRequest:
    """The same rules for a file and for a tool call."""

    if not isinstance(data, dict) or set(data) != {"message", "paths"}:
        raise CommitFileError('expected {"message": "...", "paths": ["..."]}')
    message, paths = data["message"], data["paths"]
    if not isinstance(message, str) or not message.strip() or len(message) > MESSAGE_MAX or "\x00" in message:
        raise CommitFileError(f"message must be 1 to {MESSAGE_MAX} characters")
    if len(message.strip().splitlines()[0].strip()) not in range(1, SUBJECT_MAX + 1):
        raise CommitFileError(f"the message's first line must be 1 to {SUBJECT_MAX} characters")
    if SURROGATE.search(message):
        raise CommitFileError("message must be valid Unicode")
    if not isinstance(paths, list) or not 1 <= len(paths) <= PATHS_MAX:
        raise CommitFileError(f"paths must list 1 to {PATHS_MAX} files")
    return CommitRequest(message, tuple(dict.fromkeys(_path(item) for item in paths)))


def _path(value: object) -> str:
    if not isinstance(value, str) or any(ord(character) < 32 for character in value):
        raise CommitFileError("each path is text without control characters")
    if SURROGATE.search(value):
        raise CommitFileError("each path must be valid Unicode")
    try:
        parts = project_path_parts(value)
    except StorageError as exc:
        raise CommitFileError(f"path {value!r} must be relative to the project, without ..") from exc
    if not parts:
        raise CommitFileError("a path names the project itself")
    return "/".join(parts)


def _inside(path: str, folder: str) -> bool:
    """Names that differ only in case or Unicode form count as one, as on a Mac's disk."""

    path, folder = (unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())
                    for name in (path, folder.strip("/")))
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
    except (FileNotFoundError, NotADirectoryError):
        pass  # a deletion
    except OSError as exc:
        return f"{relative}: {exc.strerror}"
    return None


async def execute(
    root: Path, request: CommitRequest, *, scope: Scope, agent: str, auto_id: str | None
) -> CommitResult:
    """Under the project's commit lock: one Delibra commit at a time."""

    work = _Work()
    try:
        result = await _outcome(root, request, scope, agent, auto_id, work)
    finally:
        left = work.clean()
    return result if left is None else result.noting(left)


async def _outcome(
    root: Path, request: CommitRequest, scope: Scope, agent: str, auto_id: str | None, work: "_Work",
) -> CommitResult:
    try:
        return await asyncio.wait_for(_commit(root, request, scope, agent, auto_id, work), COMMIT_BUDGET_SECONDS)
    except TimeoutError:
        problem = f"Git took longer than {COMMIT_BUDGET_SECONDS} seconds"
        if work.attempt is None:
            return _refused(f"{problem}, before the commit was made; check git status")
        return await _reconcile(root, work.attempt, f"{problem} and the branch has no new commit; check git status")


class _Refusal(Exception):
    """Nothing was committed; the text is for the agent."""


class _IndexLock:
    """Git's own lock on the repository's index: while it is held, no other Git command can stage,
    commit, merge or switch branches."""

    def __init__(self, index: Path) -> None:
        self._index, self._lock = index, index.with_name(index.name + ".lock")
        try:
            os.close(os.open(self._lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            raise _Refusal(f"another Git command is using this repository ({self._lock.name} exists); try again") from None
        self._held = True

    def replace(self, new: Path) -> None:
        os.replace(new, self._lock)
        self._held = False  # from the next line on the name may be another command's lock
        try:
            os.replace(self._lock, self._index)
        except OSError:
            self._held = True
            raise

    def release(self) -> str | None:
        """What the user has to do when the lock cannot be removed; never an error."""

        if not self._held:
            return None
        self._held = False
        try:
            self._lock.unlink(missing_ok=True)
        except OSError as exc:
            LOGGER.exception("the index lock %s could not be removed", self._lock)
            return (f"{self._lock.name} in the repository's Git folder could not be removed ({exc.strerror}), and Git "
                    "refuses to stage or commit while it exists; remove it when no Git command is running")
        return None


INDEX_STALE = ("Git's index could not be updated, so it still has the files as they were before this commit; "
               "look at git diff --cached before you commit again")


@dataclass
class _Attempt:
    """A finished commit object that the branch does not have yet, for a failure or a timeout to judge."""

    git: str
    branch: str  # refs/heads/…
    before: str  # its revision; "" when it had no commits
    logs: tuple[Path, Path]  # the reflogs of HEAD and of the branch
    log: bytes  # the end of HEAD's before; b"": it had none
    commit: str
    subject: str
    files: int
    index: _IndexLock
    next_index: Path  # what replaces the repository's index once the branch has moved
    # What the reflog says about this attempt only.
    marker: str = field(default_factory=lambda: f"commit (delibra {secrets.token_hex(8)})")

    def committed(self) -> CommitResult:
        """The branch has the commit: the listed files stop showing as changed, and what else the user
        staged stays staged."""

        warning = None
        try:
            self.index.replace(self.next_index)
        except OSError:
            LOGGER.exception("commit %s was made, but the index could not be updated", self.commit)
            warning = INDEX_STALE
        return CommitResult("committed", commit=self.commit, subject=self.subject, files=self.files, warning=warning)


@dataclass
class _Work:
    """What one request leaves to clean up. Cleaning up never changes or hides the outcome."""

    folder: Path | None = None
    lock: _IndexLock | None = None
    attempt: _Attempt | None = None  # set once Git is told to move the branch

    def clean(self) -> str | None:
        if self.folder is not None:
            shutil.rmtree(self.folder, ignore_errors=True)
            if os.path.lexists(self.folder):  # unlike Path.exists, never raises
                LOGGER.warning("the temporary folder %s could not be removed", self.folder)
        return None if self.lock is None else self.lock.release()


_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# How much of the end of a reflog is read for the agent's commit: hundreds of moves.
LOG_TAIL_BYTES = 64 * 1024


def _last_line(out: str) -> str:
    return out.rpartition("\n")[2]  # warnings come first


async def _branch(root: Path, git: str) -> str | None:
    """The branch HEAD names; None when Git cannot say or HEAD is detached."""

    code, out = await _git(root, "symbolic-ref", "--quiet", "HEAD", executable=git)
    branch = _last_line(out)
    return branch if code == 0 and branch.startswith("refs/heads/") else None


async def _revision(root: Path, git: str, branch: str) -> str | None:
    """The branch's revision, "" when it has no commits yet; None when Git cannot say."""

    code, out = await _git(root, "rev-parse", "--verify", "--quiet", branch, executable=git)
    if code == 1 and not out:  # with a message, the branch exists and is damaged
        return ""
    revision = _last_line(out)
    return revision if code == 0 and _SHA.fullmatch(revision) else None


async def _position(root: Path, git: str) -> tuple[str, str] | None:
    """(the current branch, its revision or "" when it has no commits yet); None when Git cannot say."""

    branch = await _branch(root, git)
    revision = None if branch is None else await _revision(root, git, branch)
    return None if branch is None or revision is None else (branch, revision)


def _log_tail(log: Path) -> bytes | None:
    """The newest moves in a reflog file, b"" when there is none; None when it cannot be read."""

    try:
        with log.open("rb") as file:
            file.seek(max(0, os.fstat(file.fileno()).st_size - LOG_TAIL_BYTES))
            return file.read()
    except (FileNotFoundError, NotADirectoryError):
        return b""
    except OSError:
        return None


def _marked(tail: bytes, attempt: _Attempt) -> tuple[bool, bool]:
    """(whether the log has this attempt's line, whether the next move started from its commit). Git writes
    the line just before it moves the branch, so the line alone does not show that the branch moved."""

    lines = tail.split(b"\n")
    for line, following in zip(lines, [*lines[1:], b""]):  # "<old> <new> <who and when>\t<reason>"
        if line.partition(b"\t")[2].startswith(attempt.marker.encode() + b":"):
            return True, following.startswith(attempt.commit.encode() + b" ")
    return False, False


async def _published(root: Path, attempt: _Attempt) -> bool:
    """Whether the branch got the commit: it has it now, or the log of HEAD or of the branch shows a later
    move away from it (a reset, a switch, another commit)."""

    if await _revision(root, attempt.git, attempt.branch) == attempt.commit:
        return True
    return any(_marked(_log_tail(log) or b"", attempt)[1] for log in attempt.logs)


async def _reconcile(root: Path, attempt: _Attempt, problem: str, *, answered: bool = False) -> CommitResult:
    """What a timeout, or a failure of the command that moves the branch, left. `answered`: Git itself said
    that it failed. Refused needs a reflog that survived without this attempt's mark; after a lost answer it
    also needs that nothing moved. What Git cannot show is reported as open."""

    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(RECONCILE_SECONDS):
            if await _published(root, attempt):
                return attempt.committed()
            log = _log_tail(attempt.logs[0])
            if answered and log is not None and not _marked(log, attempt)[0] and (log or not attempt.log):
                return _refused(problem)
            if log and log == attempt.log and await _position(root, attempt.git) == (attempt.branch, attempt.before):
                return _refused(problem)
    return CommitResult("unknown", reason=(
        "Git did not say whether the commit happened, and its log does not show it; "
        "check git log before you ask again with a new request"))


_GITLINK = b"160000"


async def _raw(root: Path, git: str, *args: str) -> AsyncIterator[tuple[bytes, bytes, bytes, bytes]]:
    """(status, mode, object, path) of every file a diff command lists; mode 0 for a deletion."""

    async with contextlib.aclosing(git_fields(
        root, *args, "-z", "--raw", "--no-abbrev", "--no-renames", "--ignore-submodules=none", executable=git)) as fields:
        async for entry in fields:
            if (path := await anext(fields, None)) is None:
                raise OSError("Git stopped in the middle of its answer")
            _, mode, _, blob, status = entry.split(b" ")
            yield status, b"0" if status == b"D" else mode, blob, path


async def _changes(root: Path, git: str, base: str, tree: str, listed: frozenset[bytes]) -> list[tuple[bytes, bytes, bytes]]:
    """(mode, object, path) of every file the commit changes; mode 0 for a deletion. Stops at the first
    file that is not listed, however many there are."""

    found = []
    try:
        async with contextlib.aclosing(_raw(root, git, "diff-tree", "-r", base, tree)) as entries:
            async for status, mode, blob, path in entries:
                name = path.decode("utf-8", "replace")
                if path not in listed:
                    raise _Refusal(f"this would also {'delete' if status == b'D' else 'change'} {name}, which is not listed")
                if mode == _GITLINK:
                    raise _Refusal(f"{name}: list files, not directories")
                found.append((mode, blob, path))
    except OSError:
        raise _Refusal("Git could not compare the commit with the branch; check git status") from None
    return found


async def _all_there(root: Path, git: str, tree: str, request: CommitRequest, changes: list[tuple[bytes, bytes, bytes]]) -> None:
    """Every listed file that is on disk is in the commit under exactly the listed name, changed or not. Git
    may know it under another one (letter case, another form of an accented letter) and then says nothing."""

    missing = {path.encode() for path in request.paths if os.path.lexists(root / path)}
    missing -= {path for mode, _, path in changes if mode != b"0"}
    if not missing:
        return
    try:
        async with contextlib.aclosing(git_fields(root, "ls-tree", "-r", "-z", "--name-only", tree, executable=git)) as names:
            async for name in names:
                missing.discard(name)
    except OSError:
        raise _Refusal("Git could not list the commit's files; check git status") from None
    if missing:
        raise _Refusal(f"{min(missing).decode()}: Git did not add it under exactly this name (letter case or the form of "
                       "accented letters may differ); list it as git status shows it, "
                       "or leave a rename of only the letter case to the user")


async def _keep_marked(root: Path, git: str, listed: frozenset[bytes]) -> None:
    """A file that the user marked `skip-worktree` stays as committed: `git add` refuses it too, but the
    commit's own index does not have the user's marks."""

    try:
        async with contextlib.aclosing(git_fields(root, "ls-files", "-v", "-z", executable=git)) as entries:
            async for entry in entries:
                if entry[2:] in listed and entry[:1] in b"Ss":
                    raise _Refusal(f"{entry[2:].decode('utf-8', 'replace')}: the user keeps local changes to it out of commits "
                                   "(git update-index --skip-worktree)")
    except OSError:
        raise _Refusal("Git could not read its index; check git status") from None


async def _keep_staged(
    root: Path, git: str, base: str, listed: frozenset[bytes], changes: list[tuple[bytes, bytes, bytes]],
) -> None:
    """The new index has the committed version of each file. Where the user staged something else, that would
    be lost, so the request is refused; a file only announced with `git add -N` has nothing staged. A listed
    file that the commit does not change counts too: its staged version is not what the agent asked to commit."""

    committed = {path: (mode, blob) for mode, blob, path in changes}
    try:
        async with contextlib.aclosing(_raw(
            root, git, "diff-index", "--cached", "--ita-invisible-in-index", base)) as entries:
            async for status, mode, blob, path in entries:
                if path in listed and (status == b"U" or committed.get(path) != (mode, blob)):
                    raise _Refusal(f"{path.decode('utf-8', 'replace')}: something else is staged for it "
                                   "(git diff --cached); the user has to commit or unstage that first")
    except OSError:
        raise _Refusal("Git could not compare its index with the branch; check git status") from None


def _index_entries(index: Path) -> int:
    """How many entries an index file has, from its header; 0 when there is no file."""

    try:
        with index.open("rb") as file:
            signature, _, count = struct.unpack(">4sLL", file.read(12))
    except FileNotFoundError:
        return 0
    except (OSError, struct.error) as exc:
        raise _Refusal("Git's index could not be read; check git status") from exc
    if signature != b"DIRC":
        raise _Refusal("Git's index could not be read; check git status")
    return count


async def _ask(root: Path, git: str, *args: str, stdin: bytes | None = None, index: Path | None = None) -> str:
    code, out = await _git(root, *args, executable=git, stdin=stdin, index=index)
    if code != 0:
        raise _Refusal(out or f"git {args[0]} failed")
    return out


async def _object(root: Path, git: str, *args: str, stdin: bytes | None = None, index: Path | None = None) -> str:
    sha = _last_line(await _ask(root, git, *args, stdin=stdin, index=index))
    if _SHA.fullmatch(sha) is None:
        raise _Refusal(f"git {args[0]} gave no object name; check git status")
    return sha


async def _next_index(root: Path, git: str, index: Path, target: Path, changes: list[tuple[bytes, bytes, bytes]]) -> None:
    """`target`: the user's index with the committed files as committed. Git would silently drop a staged
    file that cannot stand beside a new one (`a/b` beside `a`); the entry counts show that."""

    with contextlib.suppress(FileNotFoundError):  # nothing was ever staged
        shutil.copyfile(index, target)

    async def write(entries: list[tuple[bytes, bytes, bytes]]) -> int:
        lines = b"".join(mode + b" " + blob + b"\t" + path + b"\0" for mode, blob, path in entries)
        await _ask(root, git, "update-index", "--force-write-index", "-z", "--index-info", stdin=lines, index=target)
        return _index_entries(target)

    others = await write([(b"0", b"0" * len(blob), path) for _, blob, path in changes])
    kept = [change for change in changes if change[0] != b"0"]
    if kept and await write(kept) != others + len(kept):
        raise _Refusal("another file that is staged but not listed is in the way of a listed one; check git status")


def _message(request: CommitRequest, agent: str, auto_id: str | None) -> bytes:
    """Tidied as `git commit --cleanup=whitespace` does, whatever the user's settings. One final paragraph
    of trailers, which %(trailers) reads; `git interpret-trailers` stops at a `---` line in the message."""

    trailers = [f"Delibra-Agent: {agent}", *([f"Delibra-Auto-Run: {auto_id}"] if auto_id else [])]
    lines = "\n".join(line.rstrip() for line in request.message.split("\n"))
    body = re.sub(r"\n{3,}", "\n\n", lines).strip("\n")
    return "\n".join([body, "", *trailers, ""]).encode()


async def _commit(
    root: Path, request: CommitRequest, scope: Scope, agent: str, auto_id: str | None, work: _Work,
) -> CommitResult:
    for relative in request.paths:
        if reason := scope_refusal(root, relative, scope):
            return _refused(reason)
    git = trusted_git(root)
    if git is None:
        return _refused("git was not found on this machine's PATH, or it is inside the project")
    if reason := await repository_refusal(root, git):
        return _refused(reason)
    try:
        attempt = await _prepare(root, git, request, agent, auto_id, work)
    except _Refusal as exc:
        return _refused(str(exc))
    except OSError as exc:
        return _refused(f"the commit could not be prepared: {exc.strerror or exc}")
    # Only if the branch still has the revision the commit was built on. The revision does not tell which
    # branch HEAD names, so that is read once Git holds the locks and nobody can switch any more.
    try:
        async with locked_head(root, attempt.commit, attempt.before, f"{attempt.marker}: {request.subject}",
                               executable=git) as move:
            if await _branch(root, git) != attempt.branch:
                return _refused(BRANCH_CHANGED)
            work.attempt = attempt
            code, out = await move()
    except HeadNotLocked as exc:
        return _refused(str(exc))
    if code == 0:
        return attempt.committed()
    answered = code > 0 and code != 124  # not a timeout or a signal
    return await _reconcile(root, attempt, out if answered and out else "git update-ref failed", answered=answered)


BRANCH_CHANGED = "the branch changed meanwhile; look at git log and try again"


async def _prepare(
    root: Path, git: str, request: CommitRequest, agent: str, auto_id: str | None, work: _Work,
) -> _Attempt:
    """The whole commit except its last step. It is built in an index of its own from the branch's revision,
    so neither what the user staged nor a file that changes meanwhile can add to it, and nothing the user
    sees has changed when it is refused."""

    if (position := await _position(root, git)) is None:
        raise _Refusal("Git could not read the branch's current revision; check git status")
    branch, before = position
    paths = await _ask(root, git, "rev-parse", "--git-path", "index", "--git-path", "logs/HEAD",
                       "--git-path", f"logs/{branch}")
    index, *logs = (root / line for line in paths.split("\n")[-3:])
    # Beside the index: no agent can write there, and the last step is a rename.
    work.folder = folder = Path(tempfile.mkdtemp(prefix="delibra-", dir=index.parent))
    candidate = folder / "candidate"
    await _ask(root, git, "read-tree", before or "--empty", index=candidate)
    # Exact files only: literal pathspecs (no magic, no globs), NUL-separated.
    await _ask(root, git, "--literal-pathspecs", "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul",
               stdin=b"".join(path.encode() + b"\0" for path in request.paths), index=candidate)
    tree = await _object(root, git, "write-tree", index=candidate)
    base = before or await _object(root, git, "hash-object", "-t", "tree", "--stdin", stdin=b"")
    # A path also selects what lies below it, so the finished tree is judged, not the request.
    listed = frozenset(path.encode() for path in request.paths)
    changes = await _changes(root, git, base, tree, listed)
    await _all_there(root, git, tree, request, changes)
    if not changes:
        raise _Refusal("nothing to commit: the listed files have no changes")
    commit = await _object(root, git, "-c", "i18n.commitEncoding=UTF-8", "commit-tree", tree,
                           *(("-p", before) if before else ()), "-F", "-", stdin=_message(request, agent, auto_id))
    work.lock = lock = _IndexLock(index)
    if reason := operation_refusal(index.parent):
        raise _Refusal(reason)
    if await _position(root, git) != position:
        raise _Refusal(BRANCH_CHANGED)
    await _keep_marked(root, git, listed)
    await _keep_staged(root, git, base, listed, changes)
    await _next_index(root, git, index, folder / "index", changes)
    log = _log_tail(logs[0])
    if log is None:
        raise _Refusal("the branch's history of moves (reflog) could not be read; check git status")
    return _Attempt(git, branch, before, (logs[0], logs[1]), log, commit, request.subject, len(changes), lock,
                    folder / "index")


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
    cannot (the agent replaced the folder or left a file there, or the disk is full)."""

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
        try:
            os.write(descriptor, body)
        finally:
            os.close(descriptor)
    except OSError:
        return False
    return True


OVER_CAP = f"more than {REQUESTS_PER_TURN} commit requests in one turn; the rest were not carried out"
SCOPE_UNKNOWN = "download records are unreadable, so Delibra cannot tell what to leave out"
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
    _held: set[str] = field(default_factory=set)  # tool calls that wait or run, for `place`
    # One scan at a time: a second one would read a file whose commit is still running, and run it again.
    _scanning: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def warnings(self) -> list[str]:
        return list(self._warnings)

    def warn(self, text: str) -> None:
        self._warnings.setdefault(text, None)

    async def harvest(self, *, final: bool) -> None:
        """Execute every complete commit file in order; never raises."""

        async with self._scanning:
            await self._harvest(final=final)

    async def _harvest(self, *, final: bool) -> None:
        try:
            entries = scan_spool(self.spool_dir)
        except (OutboxError, OSError) as exc:
            self.warn(f"commit requests outbox unreadable: {exc}")
            return
        present = {entry.name for entry in entries}  # what is kept about a file goes with it
        self._unparsed = {name: seen for name, seen in self._unparsed.items() if name in present}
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
        full = self.full
        if len(data) > SPOOL_FILE_MAX_BYTES:
            result = _refused(f"larger than {SPOOL_FILE_MAX_BYTES} bytes")
        elif full:
            result = _refused(self.over_cap())
        elif self.scope is None:
            result = _refused(SCOPE_UNKNOWN)
        else:
            async with self.lock:
                result = await handle(self.root, data, scope=self.scope, agent=self.agent, auto_id=self.auto_id)
        if not full:  # what a turn keeps stays bounded
            self._consumed.add(consumed)
            self.record(name, result)
        self._remove(name)
        if not write_result(self.results_dir, name, result) and not full:
            self.warn(f"commit request {name}: its result could not be written")

    @property
    def full(self) -> bool:
        return len(self.commits) + len(self._held) >= REQUESTS_PER_TURN

    @contextlib.contextmanager
    def place(self, name: str) -> Iterator[None]:
        """A tool call's place under the cap, from before its wait for the lock until it is recorded or given up."""

        if self.full:  # not a result: nothing is listed or kept
            raise CommitFileError(self.over_cap())
        self._held.add(name)
        try:
            yield
        finally:
            self._held.discard(name)

    def over_cap(self) -> str:
        """Why a request past the cap is not taken. The turn warns once; it lists no more rows."""

        self.warn(OVER_CAP)
        return OVER_CAP

    def record(self, name: str, result: CommitResult) -> None:
        """For the round's footer: every commit and every refusal."""

        if result.status == "committed":
            self.commits.append({"name": name, "sha": result.commit, "subject": result.subject, "files": result.files,
                                 **({"warning": result.warning} if result.warning else {})})
        elif result.status == "unknown":
            self.commits.append({"name": name, "unknown": result.reason})
        else:
            self.commits.append({"name": name, "refused": result.reason})

    async def accept(self, name: str, request: CommitRequest) -> CommitResult:
        """One tool call, under `lock` and with its `place`: the scope, the commit and its record."""

        if self.scope is None:
            result = _refused(SCOPE_UNKNOWN)
        else:
            result = await execute(self.root, request, scope=self.scope, agent=self.agent, auto_id=self.auto_id)
        self._held.discard(name)  # counted by its row from here
        self.record(name, result)
        return result

    def _remove(self, name: str) -> None:
        self._unparsed.pop(name, None)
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

