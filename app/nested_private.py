"""Nested `.git` and `.delibra` entries that appear during a shell turn (R3-S2-4).

The sandboxes deny writing such entries below every place a turn writes, but
that depends on listing every writable place (`/var/tmp` was missed once). This
is the defence that does not: before a turn, Delibra notes every entry named
`.git` or `.delibra` (any letter case; folders, files and symlinks) below the
turn's writable roots and the agent's workspace; after it, each one that was not
there before is renamed to `<name>.quarantined-<UTC time>`, so git never treats
it as a repository, and the turn gets a warning naming it. Nothing is deleted.

Entries are compared by identity (device and inode), so a nested repository
that was already inside a root and is only moved within it stays as it is.

The walk uses `os.scandir`, never follows symlinks and never descends into a
`.git` or `.delibra` it finds. It stops after `SCAN_MAX_ENTRIES` entries or
`SCAN_MAX_DEPTH` levels per root; a root whose walk stopped is never renamed in
(what lies beyond the stop could not be compared) and gets a warning instead.
"""

from __future__ import annotations

import os
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Sequence

if TYPE_CHECKING:
    from app.agents.base import CodingContext

PRIVATE_NAMES = frozenset({".git", ".delibra"})
# 200,000 entries take about 0.4 s warm on an SSD (a 63,000-entry conda env: 0.13 s).
SCAN_MAX_ENTRIES = 200_000
SCAN_MAX_DEPTH = 64

Identity = tuple[int, int]


@dataclass
class RootScan:
    found: dict[Identity, Path] = field(default_factory=dict)
    # Why the walk did not cover the whole root; None when it did.
    incomplete: str | None = None


@dataclass(frozen=True)
class PrivateScan:
    roots: dict[Path, RootScan]


def _private(name: str) -> bool:
    return unicodedata.normalize("NFC", name).casefold() in PRIVATE_NAMES


def _distinct_roots(roots: Iterable[Path]) -> list[Path]:
    """Each root once, and none inside another (the outer walk covers it)."""

    ordered = sorted({Path(os.path.abspath(root)) for root in roots}, key=lambda path: len(path.parts))
    kept: list[Path] = []
    for root in ordered:
        if not any(root.is_relative_to(outer) for outer in kept):
            kept.append(root)
    return kept


def _scan_root(root: Path, excluded: frozenset[str], max_entries: int, max_depth: int) -> RootScan:
    scan = RootScan()
    try:
        if not os.path.isdir(root) or os.path.islink(root):
            scan.incomplete = "is no longer a folder"
            return scan
    except OSError:
        scan.incomplete = "could not be read"
        return scan
    seen = 0
    stack: list[tuple[str, int]] = [(str(root), 0)]
    while stack:
        directory, depth = stack.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    seen += 1
                    if seen > max_entries:
                        scan.incomplete = f"stopped after {max_entries} entries"
                        return scan
                    if entry.path in excluded:
                        continue
                    if _private(entry.name):
                        stat = entry.stat(follow_symlinks=False)
                        scan.found[(stat.st_dev, stat.st_ino)] = Path(entry.path)
                        continue  # never descend: it is either known or renamed whole
                    if entry.is_dir(follow_symlinks=False):
                        if depth + 1 >= max_depth:
                            scan.incomplete = f"stopped at {max_depth} folder levels"
                            continue
                        stack.append((entry.path, depth + 1))
        except OSError:
            # A folder the agent made unreadable is not compared (and was not before).
            scan.incomplete = scan.incomplete or f"could not read {directory}"
    return scan


def scan_private_entries(
    roots: Sequence[Path],
    excluded: Sequence[Path],
    *,
    max_entries: int = SCAN_MAX_ENTRIES,
    max_depth: int = SCAN_MAX_DEPTH,
) -> PrivateScan:
    """Every `.git`/`.delibra` entry below `roots`, except the `excluded` paths
    (the project's own top-level ones). Blocking: run it off the event loop."""

    skip = frozenset(os.path.abspath(path) for path in excluded)
    return PrivateScan({
        root: _scan_root(root, skip, max_entries, max_depth) for root in _distinct_roots(roots)
    })


def _label(path: Path, project_root: Path) -> str:
    return path.relative_to(project_root).as_posix() if path.is_relative_to(project_root) else path.as_posix()


def _quarantine(path: Path, stamp: str) -> Path:
    base = f"{path.name}.quarantined-{stamp}"
    target = path.with_name(base)
    counter = 2
    while os.path.lexists(target):
        target = path.with_name(f"{base}-{counter}")
        counter += 1
    os.rename(path, target)  # renames a symlink itself, never its target
    return target


def quarantine_new_entries(
    before: PrivateScan,
    roots: Sequence[Path],
    excluded: Sequence[Path],
    project_root: Path,
    *,
    stamp: str,
    max_entries: int = SCAN_MAX_ENTRIES,
    max_depth: int = SCAN_MAX_DEPTH,
) -> list[str]:
    """Rename each entry that was not there before the turn; the turn's warnings."""

    after = scan_private_entries(roots, excluded, max_entries=max_entries, max_depth=max_depth)
    warnings: list[str] = []
    for root, scan in after.roots.items():
        earlier = before.roots.get(root)
        incomplete = scan.incomplete or (earlier.incomplete if earlier is not None else "was not scanned before")
        if incomplete:
            warnings.append(
                f"Nested .git/.delibra check: {_label(root, project_root)} not checked ({incomplete})"
            )
            continue
        assert earlier is not None
        for identity, path in sorted(scan.found.items(), key=lambda item: str(item[1])):
            if identity in earlier.found:
                continue
            label = _label(path, project_root)
            try:
                moved = _quarantine(path, stamp)
            except OSError as exc:
                warnings.append(f"Nested {path.name} appeared during this turn and could not be renamed: "
                                f"{label} ({exc.strerror or exc})")
                continue
            warnings.append(f"Nested {path.name} appeared during this turn and was quarantined: "
                            f"{label} renamed to {moved.name}")
    return warnings


@dataclass(frozen=True)
class PrivateWatch:
    """One turn's check: the places it writes (the roots and the workspace; the
    project for a build turn) and what was there before. The temp dir is left
    out: it is emptied before the agent's next turn and nothing moves out of it
    into a root (the sandboxes deny `.git`/`.delibra` there too)."""

    roots: tuple[Path, ...]
    excluded: tuple[Path, ...]
    project_root: Path
    before: PrivateScan

    @classmethod
    def start(cls, coding: "CodingContext", workspace: Path) -> "PrivateWatch":
        project = coding.project_root
        roots = (project,) if coding.scope == "project" else (*coding.write_dirs, workspace)
        excluded = (project / ".git", project / ".delibra")
        return cls(roots, excluded, project, scan_private_entries(roots, excluded))

    def finish(self) -> list[str]:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return quarantine_new_entries(self.before, self.roots, self.excluded, self.project_root, stamp=stamp)
