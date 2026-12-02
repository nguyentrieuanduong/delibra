"""Git preflight and project-local excludes."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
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
SAFE = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false"]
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


def _git_output(git: str, root: Path, *args: str) -> str | None:
    try:
        completed = subprocess.run(
            [git, "-C", str(root), *args], env=git_environment(), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=HOOKS_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = completed.stdout.strip()
    return value if completed.returncode == 0 and value else None


def hooks_folder(root: Path) -> str | None:
    """The repository's `core.hooksPath` (includes followed) as a project-relative
    path when it lies inside the project, else None. Hooks there run as the user on
    their own commits, so no agent may write that folder. Blocking (two git calls)."""

    git = trusted_git(root)
    if git is None:
        return None
    value = _git_output(git, root, "config", "--includes", "--get", "core.hooksPath")
    if value is None:
        return None
    path = Path(os.path.expanduser(value))
    if not path.is_absolute():
        # Relative to where hooks run: the top of the working tree.
        top = _git_output(git, root, "rev-parse", "--show-toplevel")
        if top is None:
            return None
        path = Path(top) / path
    project = Path(os.path.realpath(root))
    resolved = Path(os.path.realpath(os.path.normpath(path)))
    if resolved != project and not resolved.is_relative_to(project):
        return None
    relative = resolved.relative_to(project).as_posix()
    return relative or "."


async def _git(root: Path, *args: str, executable: str = "git", stdin: bytes | None = None) -> tuple[int, str]:
    try:
        process = await asyncio.create_subprocess_exec(
            executable, "-C", str(root), *SAFE, *args,
            env=git_environment(),
            stdin=asyncio.subprocess.DEVNULL if stdin is None else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        return 127, f"Git executable is unavailable: {exc}"
    try:
        exchange = process.communicate() if stdin is None else process.communicate(stdin)
        out, _ = await asyncio.wait_for(exchange, timeout=COMMAND_TIMEOUT_SECONDS)
    except (TimeoutError, asyncio.CancelledError) as exc:
        # Git helpers can inherit stdout. Kill the entire process group,
        # including a child that outlives its parent.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.communicate(), timeout=2)
        except TimeoutError:
            try:
                await asyncio.wait_for(process.wait(), timeout=1)
            except TimeoutError:
                pass  # unreaped; the cancellation or timeout still wins
        if isinstance(exc, asyncio.CancelledError):
            raise
        return 124, "git command timed out"
    return process.returncode or 0, out.decode("utf-8", "replace").strip()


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
    busy = (
        "MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
        "BISECT_LOG", "rebase-merge", "rebase-apply", "sequencer",
    )
    if any((Path(git_dir) / name).exists() for name in busy):
        return "a merge, rebase, cherry-pick, revert or bisect is in progress"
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
