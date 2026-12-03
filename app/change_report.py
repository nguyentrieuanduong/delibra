"""What a code-execution turn changed in its write scope (design 2026-11-24, P2).

A snapshot of (size, mtime_ns) per file at turn start and end, walked without
following symlinks and bounded; the difference is recorded on the round.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.access_requests import sensitive_reason

MAX_ENTRIES = 50_000
MAX_PATHS = 200
# Delibra's metadata and nested repositories, at any depth: never the turn's work.
SKIPPED_NAMES = frozenset({".git", ".delibra"})
ROOT_FILES = frozenset({"pyproject.toml", ".gitignore", "makefile"})


@dataclass(frozen=True)
class Snapshot:
    files: dict[str, tuple[int, int]]  # absolute path -> (size, mtime_ns)
    dirs: frozenset[str]
    truncated: bool


def snapshot(
    dirs: Iterable[Path], files: Iterable[Path], *, skip: Iterable[Path] = (), max_entries: int = MAX_ENTRIES
) -> Snapshot:
    """Every regular file under `dirs` plus `files`; symlinks are never followed or listed."""

    skipped = {str(path) for path in skip}
    found: dict[str, tuple[int, int]] = {}
    folders: set[str] = set()
    budget = max_entries
    truncated = False
    for path in files:
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            found[str(path)] = (info.st_size, info.st_mtime_ns)
    pending = [str(path) for path in dirs if str(path) not in skipped]
    while pending and not truncated:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if budget == 0:
                        truncated = True
                        break
                    budget -= 1
                    if entry.name in SKIPPED_NAMES or entry.path in skipped:
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        folders.add(entry.path)
                        pending.append(entry.path)
                    elif stat.S_ISREG(info.st_mode):
                        found[entry.path] = (info.st_size, info.st_mtime_ns)
        except OSError:
            continue
    return Snapshot(found, frozenset(folders), truncated)


@dataclass(frozen=True)
class ChangeReport:
    created: tuple[str, ...]
    modified: tuple[str, ...]
    deleted: tuple[str, ...]
    new_dirs: tuple[str, ...]
    total_created: int
    total_modified: int
    total_deleted: int
    truncated: bool

    @property
    def empty(self) -> bool:
        return not (self.total_created or self.total_modified or self.total_deleted or self.new_dirs)

    @classmethod
    def from_dict(cls, data: Any) -> "ChangeReport":
        if not isinstance(data, dict):
            raise ValueError("change report must be an object")
        lists = {key: data.get(key, []) for key in ("created", "modified", "deleted", "new_dirs")}
        counts = {key: data.get(key, 0) for key in ("total_created", "total_modified", "total_deleted")}
        if any(not isinstance(value, list) or any(type(item) is not str for item in value) for value in lists.values()) \
                or any(type(value) is not int or value < 0 for value in counts.values()) \
                or type(data.get("truncated", False)) is not bool:
            raise ValueError("change report is invalid")
        return cls(**{key: tuple(value) for key, value in lists.items()}, **counts,
                   truncated=data.get("truncated", False))

    def to_dict(self) -> dict[str, Any]:
        return {"created": list(self.created), "modified": list(self.modified), "deleted": list(self.deleted),
                "new_dirs": list(self.new_dirs), "total_created": self.total_created,
                "total_modified": self.total_modified, "total_deleted": self.total_deleted,
                "truncated": self.truncated}


def diff(before: Snapshot, after: Snapshot, *, root: Path) -> ChangeReport:
    def relative(paths: Iterable[str]) -> list[str]:
        return sorted(Path(path).relative_to(root).as_posix() for path in paths)

    created = relative(after.files.keys() - before.files.keys())
    deleted = relative(before.files.keys() - after.files.keys())
    modified = relative(path for path in after.files.keys() & before.files.keys()
                        if after.files[path] != before.files[path])
    new = after.dirs - before.dirs
    topmost = [path for path in new if str(Path(path).parent) not in new]
    return ChangeReport(
        tuple(created[:MAX_PATHS]), tuple(modified[:MAX_PATHS]), tuple(deleted[:MAX_PATHS]),
        tuple(relative(topmost)[:MAX_PATHS]), len(created), len(modified), len(deleted),
        before.truncated or after.truncated,
    )


# Why a changed path deserves a look: a short word beside it, the full reason as its tooltip.
CONFIG = ("config", "A project file that changes how tools build, install or ignore files")
SECRETS = ("secrets", "May hold secrets (keys, tokens, passwords)")
OUTSIDE = ("outside sandbox", "Runs outside the sandbox: CI, editor or hook configuration")
INSTRUCTIONS = ("agent instructions", "Instructs future agent sessions")
NEW_FOLDER = ("new folder", "A new folder directly in the project")


def highlight(relative: str) -> tuple[str, str] | None:
    """A changed path that steers tools or agents (design "Change report"), and why: a
    request-only name anywhere in the path (`.github/workflows/ci.yml`), or one of the
    plain config files at the project root."""

    reason = sensitive_reason(relative)
    if reason is not None:
        return SECRETS if reason == "may hold secrets" else OUTSIDE if reason.startswith("runs") else INSTRUCTIONS
    if "/" in relative:
        return None
    name = relative.casefold()
    if name in ROOT_FILES or name.startswith("requirements"):
        return CONFIG
    return None


def dir_highlight(relative: str) -> tuple[str, str] | None:
    return NEW_FOLDER if "/" not in relative else None
