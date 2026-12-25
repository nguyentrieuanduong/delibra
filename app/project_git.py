"""Git preflight and project-local excludes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
import contextlib
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import tempfile

from dataclasses import dataclass
from app.storage import atomic_write_bytes

PATHSPEC = ["--", ".", ":(exclude)envs", ":(exclude).delibra"]
# Download folders are known only from Delibra's download records; without
# them, commits fail closed rather than risk committing an old folder.
DOWNLOADS_UNREADABLE = "download records are unreadable"
# Replacement refs show other objects than the stored ones: what Delibra checks must be what is there.
SAFE = ["--no-replace-objects", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false"]
COMMAND_TIMEOUT_SECONDS = 30
# The commit runs under the participant's session lock, which Stop also
# needs, so the whole sequence is bounded, not only each command.
COMMIT_TIMEOUT_SECONDS = 60


def pathspec(extra: Sequence[str] = ()) -> list[str]:
    """Delibra's commit scope; `extra` folders (downloads) are never committed.

    By pathspec, not ignore rules: tracked files there stay out too, and no
    ignore negation can bring them back.
    """

    # icase: on a case-insensitive disk the setting's case can differ from
    # the tracked paths', and :(exclude) alone would let them through.
    return [*PATHSPEC, *(f":(exclude,icase){folder}" for folder in extra)]


def git_environment() -> dict[str, str]:
    """The server's environment without any GIT_* variable: an inherited GIT_DIR,
    GIT_INDEX_FILE, GIT_CONFIG_* or similar would point git at another repository,
    index or configuration than the project's."""

    return {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}


def trusted_git(root: Path) -> str | None:
    """Git by absolute path from the server's own PATH, never from inside the project
    (every agent-writable place is there); None when there is no such git."""

    found = shutil.which("git", path=os.environ.get("PATH", ""))
    if found is None:
        return None
    resolved = Path(found).resolve()
    return None if resolved.is_relative_to(root.resolve()) else str(resolved)


HOOKS_TIMEOUT_SECONDS = 5
HOOKS_REASON = "the repository's hooks folder"
HUSKY_REASON = "the folder of hook scripts that Husky's hooks folder runs"
CONFIG_REASON = "a git configuration file the repository includes"
# Metadata folders: never writable at any depth already (storage.RESERVED_SHARED_ROOTS).
_METADATA = frozenset({".delibra", ".git", ".hg", ".svn"})


@dataclass(frozen=True)
class ReservedPath:
    path: str  # project-relative; "." is the project
    reason: str


@dataclass(frozen=True)
class GitReserved:
    """What git runs as the user from inside the project: no agent may write these,
    nor a folder holding them. `unreadable` says why the repository's configuration
    could not be read (fail closed: nothing is approved automatically)."""

    paths: tuple[ReservedPath, ...] = ()
    unreadable: str | None = None

    @property
    def hooks(self) -> str | None:
        return next((item.path for item in self.paths if item.reason == HOOKS_REASON), None)

    @property
    def folders(self) -> list[str]:
        return [item.path for item in self.paths]

    def overlapping(self, relative: str) -> ReservedPath | None:
        from app.storage import path_overlaps

        return next((item for item in self.paths if path_overlaps(relative, item.path)), None)


def _git_run(git: str, root: Path, *args: str) -> tuple[int, str] | None:
    """(exit code, stdout); None when git could not run or timed out. Bytes that
    are not UTF-8 (git config may hold any) decode as surrogate escapes."""

    try:
        completed = subprocess.run(
            [git, "-C", str(root), *args], env=git_environment(), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=HOOKS_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return completed.returncode, completed.stdout.decode("utf-8", "surrogateescape")


def _inside_repository(root: Path) -> bool:
    """Whether the project or a folder above it has a `.git` (git's own answer failed)."""

    return any(os.path.lexists(folder / ".git") for folder in (root, *root.parents))


def _config_entries(listing: str) -> list[tuple[str, str, str | None]]:
    """(origin, key, value) from `git config -z --show-origin --list`."""

    fields = listing.split("\0")
    entries = []
    for origin, entry in zip(fields[0::2], fields[1::2]):
        key, newline, value = entry.partition("\n")
        entries.append((origin, key, value if newline else None))
    return entries


def _inside(path: Path, project: Path, lexical_project: Path) -> list[str]:
    """The path inside the project as written (normalised) and as resolved: a link
    on the way is reserved itself, as well as where it leads. Empty when neither
    lies inside the project."""

    lexical = Path(os.path.normpath(os.path.abspath(path)))
    found: list[str] = []
    for candidate, base in ((lexical, lexical_project), (lexical, project),
                            (Path(os.path.realpath(lexical)), project)):
        if candidate == base or candidate.is_relative_to(base):
            relative = candidate.relative_to(base).as_posix() or "."
            if relative not in found:
                found.append(relative)
    return found


def _not_utf8(paths: Iterable[str]) -> str | None:
    for path in paths:
        try:
            path.encode("utf-8")
        except UnicodeEncodeError:
            return f"the git configuration names a path that is not UTF-8 ({path.encode('utf-8', 'surrogateescape')!r})"
    return None


def git_reserved(root: Path) -> GitReserved:
    """Every path inside the project that git runs as the user: the `core.hooksPath`
    folder (includes followed; with Husky's `_`, its parent too) and every config
    file the repository's configuration includes, applied now or not, existing or
    not. Blocking (two git calls): run it off the event loop, once per use.

    No trusted git, or a project outside any repository: nothing (no git runs
    hooks). A git call that fails inside a repository: `unreadable` is set."""

    git = trusted_git(root)
    if git is None:
        return GitReserved()
    top = _git_run(git, root, "rev-parse", "--show-toplevel")
    if top is None or top[0] != 0 or not top[1].strip():
        if top is not None and not _inside_repository(Path(os.path.abspath(root))):
            return GitReserved()
        return GitReserved(unreadable="git rev-parse failed" if top is not None else "git did not answer")
    listing = _git_run(git, root, "config", "-z", "--includes", "--show-origin", "--list")
    if listing is None or listing[0] != 0:
        return GitReserved(unreadable="git config failed" if listing is not None else "git did not answer")
    project = Path(os.path.realpath(root))
    lexical_project = Path(os.path.normpath(os.path.abspath(root)))
    found: dict[str, str] = {}
    hooks_value: str | None = None
    for origin, key, value in _config_entries(listing[1]):
        source = Path(root) / os.path.expanduser(origin[5:]) if origin.startswith("file:") else None
        if source is not None:
            for relative in _inside(source, project, lexical_project):
                found.setdefault(relative, CONFIG_REASON)
        lowered = key.casefold()
        if value is None:
            continue
        if lowered == "core.hookspath":
            hooks_value = value
        elif lowered == "include.path" or (lowered.startswith("includeif.") and lowered.endswith(".path")):
            target = Path(os.path.expanduser(value))
            if not target.is_absolute():
                # Relative to the including file's folder (git-config(1), Includes).
                target = (source.parent if source is not None else Path(root)) / target
            for relative in _inside(target, project, lexical_project):
                found.setdefault(relative, CONFIG_REASON)
    paths = [ReservedPath(path, reason) for path, reason in found.items()
             if not any(part.casefold() in _METADATA for part in path.split("/"))]
    if hooks_value:
        hooks = Path(os.path.expanduser(hooks_value))
        # Relative to where hooks run: the top of the working tree.
        hooks_paths: list[ReservedPath] = []
        for relative in _inside(hooks if hooks.is_absolute() else Path(top[1].strip()) / hooks,
                                project, lexical_project):
            hooks_paths.append(ReservedPath(relative, HOOKS_REASON))
            parent = str(Path(relative).parent.as_posix()) if relative != "." else None
            if Path(relative).name == "_" and parent is not None:
                hooks_paths.append(ReservedPath(parent, HUSKY_REASON))
        paths[:0] = hooks_paths
    if (problem := _not_utf8(item.path for item in paths)) is not None:
        return GitReserved(unreadable=problem)
    return GitReserved(tuple(paths))


def hooks_folder(root: Path) -> str | None:
    """The repository's `core.hooksPath` as a project-relative path when it lies
    inside the project, else None. Blocking."""

    return git_reserved(root).hooks


async def _start_git(
    root: Path, *args: str, executable: str, stdin: int, stderr: int, index: Path | None = None,
) -> asyncio.subprocess.Process:
    # A temporary index is written whole: a split or sparse one leans on files beside the real one.
    whole = () if index is None else ("-c", "core.splitIndex=false", "-c", "index.sparse=false")
    return await asyncio.create_subprocess_exec(
        executable, "-C", str(root), *SAFE, *whole, *args,
        env=git_environment() | ({} if index is None else {"GIT_INDEX_FILE": str(index)}),
        stdin=stdin, stdout=asyncio.subprocess.PIPE, stderr=stderr, start_new_session=True,
    )


async def _kill_git(process: asyncio.subprocess.Process) -> None:
    # Git helpers can inherit stdout. Kill the entire process group,
    # including a child that outlives its parent.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # already ended; macOS answers "not permitted" until the process is reaped
    try:
        await asyncio.wait_for(process.communicate(), timeout=2)
    except TimeoutError:
        try:
            await asyncio.wait_for(process.wait(), timeout=1)
        except TimeoutError:
            pass  # unreaped; the cancellation or timeout still wins


async def _git(
    root: Path, *args: str, executable: str = "git", stdin: bytes | None = None, index: Path | None = None,
) -> tuple[int, str]:
    """`index`: the index file Git uses instead of the repository's own."""

    try:
        process = await _start_git(
            root, *args, executable=executable, index=index, stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL if stdin is None else asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return 127, f"Git executable is unavailable: {exc}"
    try:
        exchange = process.communicate() if stdin is None else process.communicate(stdin)
        out, _ = await asyncio.wait_for(exchange, timeout=COMMAND_TIMEOUT_SECONDS)
    except (TimeoutError, asyncio.CancelledError) as exc:
        await _kill_git(process)
        if isinstance(exc, asyncio.CancelledError):
            raise
        return 124, "git command timed out"
    return process.returncode or 0, out.decode("utf-8", "replace").strip()


class HeadNotLocked(Exception):
    """Git's own words. Nothing has moved."""


@contextlib.asynccontextmanager
async def locked_head(
    root: Path, new: str, old: str, reason: str, *, executable: str = "git",
) -> AsyncIterator[Callable[[], Awaitable[tuple[int, str]]]]:
    """HEAD and the branch it names, locked by Git and ready to go from `old` ("": no commits yet) to `new`:
    meanwhile nobody can switch or move that branch. Gives the call that moves it, which answers as `_git`
    does; without that call nothing moves. The move is always written to the reflog, with `reason`."""

    try:
        process = await _start_git(root, "-c", "core.logAllRefUpdates=true", "update-ref", "-m", reason, "--stdin",
                                   executable=executable, stdin=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except OSError as exc:
        raise HeadNotLocked(f"Git executable is unavailable: {exc}") from exc
    assert process.stdin is not None and process.stdout is not None

    async def move() -> tuple[int, str]:
        try:
            out, _ = await asyncio.wait_for(process.communicate(b"commit\n"), timeout=COMMAND_TIMEOUT_SECONDS)
        except TimeoutError:
            return 124, "git command timed out"
        return process.returncode or 0, out.decode("utf-8", "replace").strip()

    try:
        process.stdin.write(f"start\nupdate HEAD {new} {old or '0' * len(new)}\nprepare\n".encode())
        said = []
        try:
            async with asyncio.timeout(COMMAND_TIMEOUT_SECONDS):
                while (line := (await process.stdout.readline()).decode("utf-8", "replace")) != "prepare: ok\n":
                    if not line:
                        raise HeadNotLocked("".join(said).strip() or "git update-ref failed")
                    if line != "start: ok\n":
                        said.append(line)
        except TimeoutError:
            raise HeadNotLocked("git command timed out") from None
        yield move
    finally:
        await _let_go(process)


async def _let_go(process: asyncio.subprocess.Process) -> None:
    """End a Git that holds locks. It removes them when its input ends or on SIGTERM, not when it is killed."""

    if process.stdin is not None:
        process.stdin.close()
    for signal_first in (None, signal.SIGTERM):
        if process.returncode is not None:
            return
        if signal_first is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal_first)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=1)
            return
    await _kill_git(process)


async def git_fields(root: Path, *args: str, executable: str = "git") -> AsyncIterator[bytes]:
    """What a `-z` command prints, field by field while Git runs, so a long answer is never held whole.
    OSError when Git cannot run or fails. Close it (`aclosing`) to stop Git early; the caller limits the time."""

    process = await _start_git(root, *args, executable=executable, stdin=asyncio.subprocess.DEVNULL,
                               stderr=asyncio.subprocess.DEVNULL)
    ended = False
    try:
        assert process.stdout is not None
        rest = b""
        while chunk := await process.stdout.read(64 * 1024):
            *fields, rest = (rest + chunk).split(b"\0")
            for item in fields:
                yield item
        code = await process.wait()
        ended = True
        if code != 0:
            raise OSError(f"git {args[0]} failed")
    finally:
        if not ended:
            await _kill_git(process)


@dataclass(frozen=True)
class GitPreflight:
    enabled: bool
    reason: str | None
    branch: str | None
    head: str | None


def _off(reason: str) -> GitPreflight:
    return GitPreflight(enabled=False, reason=reason, branch=None, head=None)


async def _unsafe_filter_reason(root: Path, executable: str = "git") -> str | None:
    code, configured = await _git(
        root, "config", "--includes", "--get-regexp",
        r"^filter\..*\.(clean|process)$", executable=executable,
    )
    if code == 0 and configured:
        return "executable Git clean/process filter is configured"
    if code == 1:
        return None  # no matching configuration
    return "could not inspect Git filters"


def operation_refusal(git_dir: Path) -> str | None:
    busy = (
        "MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
        "BISECT_LOG", "rebase-merge", "rebase-apply", "sequencer",
    )
    if any((git_dir / name).exists() for name in busy):
        return "a merge, rebase, cherry-pick, revert or bisect is in progress"
    return None


async def repository_refusal(root: Path, executable: str = "git") -> str | None:
    """Why Delibra must not commit in this project now: not the worktree root, an
    executable filter, a detached HEAD, a merge/rebase/… in progress, no identity."""

    code, top = await _git(root, "rev-parse", "--show-toplevel", executable=executable)
    if code != 0:
        return top if code == 127 else "project is not a git repository"
    if Path(top).resolve() != root.resolve():
        return "project is not the Git worktree root"
    if reason := await _unsafe_filter_reason(root, executable):
        return reason
    code, _branch = await _git(root, "symbolic-ref", "--quiet", "--short", "HEAD", executable=executable)
    if code != 0:
        return "HEAD is detached"
    code, git_dir = await _git(root, "rev-parse", "--absolute-git-dir", executable=executable)
    if code != 0:
        return "could not locate the Git directory"
    if reason := operation_refusal(Path(git_dir)):
        return reason
    for key in ("user.name", "user.email"):
        code, value = await _git(root, "config", key, executable=executable)
        if code != 0 or not value:
            return f"git {key} is not configured"
    return None


async def git_preflight(root: Path, extra_excludes: Sequence[str] = ()) -> GitPreflight:
    if reason := await repository_refusal(root):
        return _off(reason)
    code, branch = await _git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
    code, status = await _git(root, "status", "--porcelain", *pathspec(extra_excludes))
    if code != 0 or status:
        return _off("working tree has uncommitted changes")
    code, _ = await _git(root, "diff", "--cached", "--quiet")
    if code != 0:
        return _off("Git index has staged changes or could not be inspected")
    code, head = await _git(root, "rev-parse", "HEAD")
    if code != 0:
        return _off("repository has no commits yet")
    return GitPreflight(enabled=True, reason=None, branch=branch, head=head)


async def guarded_preflight(root: Path, extra_excludes: Sequence[str] | None) -> GitPreflight:
    """Preflight, or commits off when the download folders cannot be known."""

    if extra_excludes is None:
        return _off(DOWNLOADS_UNREADABLE)
    return await git_preflight(root, extra_excludes)


LOCAL_EXCLUDES = (".delibra/",)
# Delibra's own copy of the user's default ignore template (taken from the
# repository's .gitignore at cdf1587). Never read a project's .gitignore.
DEFAULT_EXCLUDE_TEMPLATE = Path(__file__).with_name("build_git_exclude.txt")
_BLOCK_START = "# >>> Delibra coding mode: default ignores, local to this clone (managed)"
_BLOCK_END = "# <<< Delibra coding mode"


def default_git_exclude() -> list[str]:
    """Delibra's default ignore list, one pattern (or comment) per line."""

    return DEFAULT_EXCLUDE_TEMPLATE.read_text(encoding="utf-8").splitlines()


def _scoped(pattern: str, prefix: str) -> str:
    """Confine one template pattern to the project at `prefix` ("" at the repo root)."""

    if not prefix or not pattern.strip() or pattern.startswith("#"):
        return pattern
    negated = pattern.startswith("!")
    body = pattern[1:] if negated else pattern
    if body.startswith("/"):
        scoped = f"/{prefix}{body[1:]}"
    elif body.startswith("**/") or "/" in body.rstrip("/"):
        scoped = f"/{prefix}{body}"
    else:
        scoped = f"/{prefix}**/{body}"
    return ("!" if negated else "") + scoped


async def ensure_local_excludes(
    root: Path,
    patterns: Sequence[str] | None = None,
    trailing: Sequence[str] = (),
    *,
    env_dir: str = "envs",
) -> list[str]:
    """Write Delibra's managed ignore block into this clone's `.git/info/exclude`.

    Never `.gitignore`: editing a tracked file would dirty the tree and turn
    build commits off. The block holds Delibra's own directories, anchored
    to the project root, then the default ignore template, confined to the
    project. It replaces the previous block, so template changes reach
    existing projects; lines outside it are the user's. Returns the block's
    patterns; none when the project is not in a Git repository. `patterns`
    is the project's own list; None means Delibra's default. `trailing`
    folders (downloads) come last, so no earlier negation re-includes them.
    """

    code, top = await _git(root, "rev-parse", "--show-toplevel")
    if code != 0:
        return []
    code, exclude = await _git(
        root, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"
    )
    if code != 0:
        return []
    try:
        relative = root.resolve().relative_to(Path(top).resolve()).as_posix()
    except ValueError:
        return []
    prefix = "" if relative == "." else f"{relative}/"
    if any(character in prefix for character in "*?[]\\!#"):
        return []  # would be read as a pattern, not a path
    template = list(patterns) if patterns is not None else default_git_exclude()
    body = (
        [f"/{prefix}{name}" for name in (*LOCAL_EXCLUDES, f"{env_dir}/")]
        + [_scoped(line.rstrip(), prefix) for line in template]
        + [f"/{prefix}{folder}/" for folder in trailing]
    )
    block = [_BLOCK_START, *body, _BLOCK_END]
    path = Path(exclude)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    starts = [i for i, line in enumerate(lines) if line.startswith("# >>> Delibra coding mode")]
    ends = [i for i, line in enumerate(lines) if line == _BLOCK_END]
    if starts and ends and ends[0] > starts[0]:
        lines[starts[0] : ends[0] + 1] = block
    else:
        lines.extend(block)
    # Whole-file replace: a concurrent `git ls-files --exclude-standard` sees the
    # old file or the new one, never a half-written one.
    old_mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    atomic_write_bytes(
        path, ("\n".join(lines) + "\n").encode("utf-8"),
        mode=0o644 if old_mode is None else old_mode,
    )
    if old_mode is not None:
        os.chmod(path, old_mode)  # the umask trimmed the new file's mode; keep the old one
    return [line for line in body if line.strip() and not line.startswith("#")]
