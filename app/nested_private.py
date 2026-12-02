"""Nested `.git` and `.delibra` entries that appear during a shell turn (R3-S2-4).

The sandboxes deny writing such entries below every place a turn writes, but
that depends on listing every writable place (`/var/tmp` was missed once). This
is the defence that does not: before a turn, Delibra notes every entry named
`.git` or `.delibra` (any letter case; folders, files and symlinks) below the
turn's writable roots and the agent's workspace. After the turn, it renames each
entry it can identify as new to `<name>.quarantined-<UTC time>` and names it in
a warning. Nothing is deleted.

Entries are compared across all watched roots by directory name and identity
(device and inode). If a moved entry and additional hard links are
indistinguishable, Delibra leaves those names in place and lists them in a
warning for manual review.

The walk uses `os.scandir`, never follows symlinks and never descends into a
`.git` or `.delibra` it finds. It stops after `SCAN_MAX_ENTRIES` entries or
`SCAN_MAX_DEPTH` levels per root; a root whose walk stopped is never renamed in
(what lies beyond the stop could not be compared) and gets a warning instead.
"""

from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
import unicodedata
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, AbstractSet, Iterable, Iterator, Sequence

if TYPE_CHECKING:
    from app.agents.base import CodingContext

PRIVATE_NAMES = frozenset({".git", ".delibra"})
SCAN_MAX_ENTRIES = 200_000
SCAN_MAX_DEPTH = 64
if sys.platform == "darwin":
    # Python may omit O_SEARCH, defined as O_EXEC | O_DIRECTORY in sys/fcntl.h.
    _SEARCH_MODE = getattr(os, "O_SEARCH", 0x40000000 | os.O_DIRECTORY)
else:
    _SEARCH_MODE = getattr(os, "O_PATH", os.O_RDONLY)

Identity = tuple[int, int]
PhysicalName = tuple[Identity, str, Identity]


@dataclass(frozen=True)
class ScannedEntry:
    identity: Identity
    # From the watched root through the parent, inclusive.
    parents: tuple[Identity, ...]


@dataclass
class RootScan:
    identity: Identity | None = None
    found: dict[Path, ScannedEntry] = field(default_factory=dict)
    # Why the walk did not cover the whole root; None when it did.
    incomplete: str | None = None


@dataclass(frozen=True)
class PrivateScan:
    roots: dict[Path, RootScan]


def _private(name: str) -> bool:
    return unicodedata.normalize("NFC", name).casefold() in PRIVATE_NAMES


def _distinct_roots(roots: Iterable[Path]) -> list[Path]:
    """Each root once, and none inside another (the outer walk covers it)."""

    ordered = sorted({Path(os.path.abspath(root)) for root in roots}, key=lambda path: (len(path.parts), path))
    kept: list[Path] = []
    for root in ordered:
        if not any(root.is_relative_to(outer) for outer in kept):
            kept.append(root)
    return kept


def _identity(info: os.stat_result) -> Identity:
    return info.st_dev, info.st_ino


@contextmanager
def _directory(name: str, parent: int | None = None, *, mode: int = os.O_RDONLY) -> Iterator[int]:
    fd = os.open(name, mode | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _open_chain(stack: ExitStack, path: Path) -> tuple[int, list[tuple[int, str, Identity]]]:
    """Pin every component from the filesystem root, refusing symbolic links."""

    fd = stack.enter_context(_directory(path.anchor, mode=_SEARCH_MODE))
    chain = [(fd, ".", _identity(os.fstat(fd)))]
    for name in path.parts[1:]:
        child = stack.enter_context(_directory(name, fd, mode=_SEARCH_MODE))
        chain.append((fd, name, _identity(os.fstat(child))))
        fd = child
    return fd, chain


def _scan_root(root: Path, excluded: frozenset[Path], max_entries: int, max_depth: int) -> RootScan:
    scan = RootScan()
    seen = 0

    def walk(fd: int, directory: Path, parents: tuple[Identity, ...]) -> None:
        nonlocal seen
        with os.scandir(fd) as entries:
            for entry in entries:
                seen += 1
                if seen > max_entries:
                    raise OSError(f"stopped after {max_entries} entries")
                private = _private(entry.name)
                if not private and not entry.is_dir(follow_symlinks=False):
                    continue
                path = directory / entry.name
                if path in excluded:
                    continue
                identity = _identity(entry.stat(follow_symlinks=False))
                if private:
                    scan.found[path] = ScannedEntry(identity, parents)
                    continue
                if len(parents) >= max_depth:
                    raise OSError(f"stopped at {max_depth} folder levels")
                with _directory(entry.name, fd) as child:
                    if _identity(os.fstat(child)) != identity:
                        raise OSError("directory changed during scan")
                    walk(child, path, (*parents, identity))

    try:
        with ExitStack() as stack:
            root_handle, _ = _open_chain(stack, root)
            root_fd = stack.enter_context(_directory(".", root_handle))
            scan.identity = _identity(os.fstat(root_fd))
            walk(root_fd, root, (scan.identity,))
    except OSError as exc:
        scan.incomplete = exc.strerror or str(exc)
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

    skip = frozenset(Path(os.path.abspath(path)) for path in excluded)
    return PrivateScan({
        root: _scan_root(root, skip, max_entries, max_depth) for root in _distinct_roots(roots)
    })


def _label(path: Path, project_root: Path) -> str:
    return path.relative_to(project_root).as_posix() if path.is_relative_to(project_root) else path.as_posix()


def _paths_by_name(snapshot: PrivateScan) -> dict[PhysicalName, set[Path]]:
    # Different root spellings can enumerate the same name in the same parent.
    names: dict[PhysicalName, set[Path]] = defaultdict(set)
    for scan in snapshot.roots.values():
        for path, entry in scan.found.items():
            names[entry.parents[-1], path.name, entry.identity].add(path)
    return names


def _new_paths(
    before: PrivateScan, after: PrivateScan, eligible: AbstractSet[Path],
) -> tuple[list[Path], list[list[Path]]]:
    # A directory can move with its original entry intact. Match directory names
    # first so an additional link to the same file never consumes that exemption.
    earlier = _paths_by_name(before)
    later = _paths_by_name(after)
    remaining = Counter(identity for _, _, identity in earlier.keys() - later.keys())
    unmatched: dict[Identity, list[set[Path]]] = defaultdict(list)
    for name, spellings in later.items():
        if name not in earlier:
            unmatched[name[2]].append(spellings)

    new: list[Path] = []
    ambiguous: list[list[Path]] = []
    for identity, names in unmatched.items():
        # A move across directories is unambiguous if every remaining name can
        # be accounted for. With additional aliases no particular name is proven.
        if remaining[identity] == 0:
            for spellings in names:
                candidate = min((path for path in spellings if path in eligible), default=None)
                if candidate is not None:
                    new.append(candidate)
        elif len(names) > remaining[identity]:
            ambiguous.append(sorted({path for spellings in names for path in spellings}))
    return sorted(new), sorted(ambiguous)


def _rename_exclusive(parent: int, source: str, target: str) -> None:
    # Public libc entry points. Python's os.rename replaces an existing target.
    if sys.platform == "darwin":
        symbol, flags = "renameatx_np", 0x4  # RENAME_EXCL in sys/stdio.h
    elif sys.platform.startswith("linux"):
        symbol, flags = "renameat2", 1  # RENAME_NOREPLACE in linux/fs.h
    else:
        raise OSError(errno.ENOTSUP, "exclusive rename unavailable")
    rename = getattr(ctypes.CDLL(None, use_errno=True), symbol, None)
    if rename is None:
        raise OSError(errno.ENOTSUP, "exclusive rename unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(parent, os.fsencode(source), parent, os.fsencode(target), flags) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _verify_entry(chain: list[tuple[int, str, Identity]], parent: int, name: str, identity: Identity) -> None:
    for directory, component, expected in chain:
        if _identity(os.stat(component, dir_fd=directory, follow_symlinks=False)) != expected:
            raise OSError("parent changed since scan")
    if _identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != identity:
        raise OSError("entry changed since scan")


def _quarantine(path: Path, entry: ScannedEntry, stamp: str) -> str:
    if "/" in stamp or "\x00" in stamp:
        raise OSError("invalid quarantine suffix")
    with ExitStack() as stack:
        parent, chain = _open_chain(stack, path.parent)
        # The tail of the pinned chain covers the scan root and each descendant.
        if tuple(identity for _, _, identity in chain[-len(entry.parents):]) != entry.parents:
            raise OSError("parent changed since scan")
        base = f"{path.name}.quarantined-{stamp}"
        counter = 1
        while True:
            target = base if counter == 1 else f"{base}-{counter}"
            _verify_entry(chain, parent, path.name, entry.identity)
            try:
                _rename_exclusive(parent, path.name, target)
            except FileExistsError:
                counter += 1
                continue
            try:
                _verify_entry(chain, parent, target, entry.identity)
            except OSError as exc:
                raise OSError(f"could not confirm rename to {target} ({exc.strerror or exc})") from exc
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
    eligible: dict[Path, ScannedEntry] = {}
    for root, scan in after.roots.items():
        earlier = before.roots.get(root)
        incomplete = scan.incomplete or (earlier.incomplete if earlier is not None else "was not scanned before")
        if earlier is not None and earlier.identity != scan.identity:
            incomplete = incomplete or "root changed since scan"
        if incomplete:
            warnings.append(
                f"Nested .git/.delibra check: {_label(root, project_root)} not checked ({incomplete})"
            )
        else:
            eligible.update(scan.found)

    # Even a partial scan can identify an original that moved to another root.
    # Its observed names inform the comparison, but cannot authorize a rename.
    new, ambiguous = _new_paths(before, after, eligible.keys())
    for paths in ambiguous:
        labels = ", ".join(_label(path, project_root) for path in paths)
        warnings.append(
            "Nested .git/.delibra check could not distinguish a moved entry from new hard links. "
            f"Preserved these paths for manual review: {labels}"
        )
    for path in new:
        label = _label(path, project_root)
        try:
            moved = _quarantine(path, eligible[path], stamp)
        except OSError as exc:
            warnings.append(f"Nested {path.name} quarantine warning: {label} ({exc.strerror or exc})")
            continue
        warnings.append(f"Nested {path.name} appeared during this turn and was quarantined: "
                        f"{label} renamed to {moved}")
    return warnings


def quarantine_replaced_files(files: Sequence[Path], project_root: Path, *, stamp: str) -> list[str]:
    """A file write grant that is no longer a regular file (a folder, which could
    hold a nested repository, or a symlink) is renamed aside like a nested `.git`.
    The sandboxes refuse every path beneath a file grant; this covers what a
    replacement left anyway. Symlinks are never followed; a removed file is fine."""

    warnings: list[str] = []
    for path in files:
        label = _label(path, project_root)
        try:
            with ExitStack() as stack:
                parent, chain = _open_chain(stack, path.parent)
                try:
                    info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    continue
                entry = ScannedEntry(_identity(info), (chain[-1][2],))
            moved = _quarantine(path, entry, stamp)
        except OSError as exc:
            warnings.append(f"Write grant {label} is no longer a regular file and could not be "
                            f"quarantined ({exc.strerror or exc}); remove it by hand")
            continue
        warnings.append(f"Write grant {label} is no longer a regular file and was quarantined: "
                        f"renamed to {moved}")
    return warnings


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


@dataclass(frozen=True)
class PrivateWatch:
    """One turn's check: the places it writes (the roots and the workspace; the
    project for a build turn), what was there before, and that every file grant
    is still a regular file. The temp dir is left
    out: it is emptied before the agent's next turn and nothing moves out of it
    into a root (the sandboxes deny `.git`/`.delibra` there too)."""

    roots: tuple[Path, ...]
    excluded: tuple[Path, ...]
    project_root: Path
    before: PrivateScan
    # File write grants: each must still be a regular file (or gone) at the end.
    files: tuple[Path, ...] = ()
    # A file grant found replaced before the turn, quarantined then.
    start_warnings: tuple[str, ...] = ()

    @classmethod
    def start(cls, coding: "CodingContext", workspace: Path) -> "PrivateWatch":
        project = coding.project_root
        roots = (*coding.write_dirs, workspace)
        excluded = (project / ".git", project / ".delibra")
        files = tuple(coding.write_files)
        start_warnings = tuple(quarantine_replaced_files(files, project, stamp=_stamp()))
        return cls(roots, excluded, project, scan_private_entries(roots, excluded), files, start_warnings)

    def finish(self) -> list[str]:
        stamp = _stamp()
        return [
            *quarantine_replaced_files(self.files, self.project_root, stamp=stamp),
            *quarantine_new_entries(self.before, self.roots, self.excluded, self.project_root, stamp=stamp),
        ]
