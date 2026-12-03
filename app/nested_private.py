"""Nested `.git` and `.delibra` entries that appear during a turn (R3-S2-4).

The sandboxes deny writing such entries below every place a turn writes, but
that depends on listing every writable place (`/var/tmp` was missed once). This
is the defence that does not: before a turn, Delibra notes every entry named
`.git` or `.delibra` (any letter case; folders, files and symlinks) below the
turn's writable roots, the agent's workspace and (code execution) the turn's
temp folder. After the turn, it renames each entry it can identify as new to
`<name>.quarantined-<UTC time>` and names it in a warning. Nothing is deleted.

The same scans find a folder git would read as a repository without any such
name (git's `is_git_directory`: `HEAD` with `objects` and `refs`, or `HEAD`
with `commondir`), which `git status` in it or a subfolder would open, running
whatever its `config` names (`core.fsmonitor`, for example) as the user. Git
only asks that `objects` and `refs` pass `access(X_OK)`, so folders, links and
executable files all qualify; the check counts them of any kind, and any
`HEAD` that is not a folder, each spelling apart (a case-sensitive volume can
hold `head/` beside `HEAD`). Each watched root counts, itself included, at any
depth. When a folder has that shape after the turn but did not before (or is
not the same folder), every entry among `HEAD`, `objects`, `refs`, `config`
and `commondir` (each spelling) that was not there before (by name and
identity) is renamed aside like a nested `.git`; the folder stays where it is,
with the rest of its files. A folder with that shape before the turn is the
user's and is left alone. A command still running after the turn's end can
make one after this check (the accepted S2-3 class); `safe.bareRepository=explicit`
in the user's own git configuration closes that too.

Entries are compared across all watched roots by directory name and identity
(device and inode). If a moved entry and additional hard links are
indistinguishable, every candidate name is left in place and listed.

The walk uses `os.scandir`, never follows symlinks, never descends into a
`.git` or `.delibra` it finds, and has no depth limit: it holds one folder open
at a time, opening each subfolder without following links and returning
through `..`, both checked against the identity it noted. It stops after
`SCAN_MAX_ENTRIES` entries, or when the paths it holds exceed
`SCAN_MAX_PATH_CHARS` characters (a cost bound only absurdly deep nesting
reaches). The check fails closed (`CheckResult.failures`): a root whose walk
did not complete, a rename that did not happen (after clearing the user
immutable and append-only flags that block it) and candidates that could not
be told apart are failures, and the runner blocks the agent's turns until the
user acknowledges them; the scan taken before such a turn is kept, so what
appeared during it is still compared at the next start.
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
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, AbstractSet, Iterable, Iterator, Sequence

if TYPE_CHECKING:
    from app.agents.base import CodingContext

PRIVATE_NAMES = frozenset({".git", ".delibra"})
# The entries that make a folder a repository for git (casefolded: APFS and most
# macOS disks compare names case-insensitively, so git finds `head` as `HEAD`).
REPOSITORY_ENTRIES = frozenset({"head", "objects", "refs", "commondir", "config"})
# Large Python environments (conda with a data stack) pass 200,000 entries; the
# check now fails closed at the cap, so it sits well above them (about 2 s).
SCAN_MAX_ENTRIES = 1_000_000
# What the walk holds at once: the folders it is inside and every path it noted.
SCAN_MAX_PATH_CHARS = 64 * 1024 * 1024
# Flags an owner may set that make a rename fail with EPERM (chflags(2)).
_RENAME_BLOCKING_FLAGS = stat.UF_IMMUTABLE | stat.UF_APPEND
if sys.platform == "darwin":
    # Python may omit O_SEARCH, defined as O_EXEC | O_DIRECTORY in sys/fcntl.h.
    _SEARCH_MODE = getattr(os, "O_SEARCH", 0x40000000 | os.O_DIRECTORY)
else:
    _SEARCH_MODE = getattr(os, "O_PATH", os.O_RDONLY)

Identity = tuple[int, int]
PhysicalName = tuple[Identity, str, Identity]


@dataclass(frozen=True, eq=False)
class Folder:
    """A folder the walk entered, linked to its parent: no per-entry copy of the
    path from the root, so deep trees cost linear memory."""

    identity: Identity
    parent: "Folder | None" = None

    def chain(self) -> tuple[Identity, ...]:
        """Identities from the watched root through this folder, inclusive."""

        found: list[Identity] = []
        folder: Folder | None = self
        while folder is not None:
            found.append(folder.identity)
            folder = folder.parent
        return tuple(reversed(found))


@dataclass(frozen=True)
class ScannedEntry:
    identity: Identity
    folder: Folder  # the folder holding the entry


@dataclass(frozen=True)
class RepositoryEntry:
    name: str  # the spelling found
    entry: ScannedEntry
    kind: str  # "dir", "link", "exec" (a file anyone may execute) or "other"; never followed


@dataclass
class RootScan:
    identity: Identity | None = None
    found: dict[Path, ScannedEntry] = field(default_factory=dict)
    # Why the walk did not cover the whole root; None when it did.
    incomplete: str | None = None
    # Per folder (the root included): every entry named like a repository's, each spelling.
    repository_entries: dict[Path, list[RepositoryEntry]] = field(default_factory=dict)
    # The root was not there (nothing below it to compare or open).
    missing: bool = False


@dataclass(frozen=True)
class PrivateScan:
    roots: dict[Path, RootScan]


@dataclass(frozen=True)
class CheckFailure:
    """A place the check could not clear: the agent's turns stay blocked."""

    root: str
    reason: str


@dataclass
class CheckResult:
    warnings: list[str] = field(default_factory=list)
    failures: list[CheckFailure] = field(default_factory=list)

    def extend(self, other: "CheckResult") -> "CheckResult":
        self.warnings.extend(other.warnings)
        self.failures.extend(other.failures)
        return self

    def fail(self, root: str, reason: str, warning: str) -> None:
        self.failures.append(CheckFailure(root, reason))
        self.warnings.append(warning)


def _plain(problem: object) -> str:
    """A failure reason for the block line: the OS message (or text) with a
    lower-case start, as it follows a colon."""

    text = (problem.strerror or str(problem)) if isinstance(problem, OSError) else str(problem)
    return text[:1].lower() + text[1:]


def _folded(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _private(name: str) -> bool:
    return _folded(name) in PRIVATE_NAMES


def _repository_shaped(entries: Sequence[RepositoryEntry], *, strict: bool = False) -> bool:
    """Whether git could take the folder holding `entries` for a repository: a
    `HEAD` that is not a folder, with `commondir` or with `objects` and `refs`.
    By default `objects` and `refs` of any kind and any spelling count: only new
    or changed entries are ever renamed, so over-matching is safe. `strict` is
    what git itself accepts (access(X_OK): folders, links, executable files), the
    test for a folder that was already a repository before the turn."""

    kinds: dict[str, set[str]] = defaultdict(set)
    for item in entries:
        kinds[_folded(item.name)].add(item.kind)
    if not kinds.get("head", set()) - {"dir"}:
        return False
    if "commondir" in kinds:
        return True
    usable = {"dir", "link", "exec"} if strict else {"dir", "link", "exec", "other"}
    return all(kinds.get(name, set()) & usable for name in ("objects", "refs"))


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


class _Stopped(Exception):
    pass


def _scan_root(root: Path, excluded: frozenset[Path], max_entries: int, max_path_chars: int) -> RootScan:
    scan = RootScan()
    seen = 0
    held = 0  # characters of the paths the walk holds

    def hold(path: Path) -> None:
        nonlocal held
        held += len(path.as_posix())
        if held > max_path_chars:
            raise _Stopped(f"stopped: paths below it are nested too deep to check ({max_path_chars} characters)")

    def read(fd: int, directory: Path, folder: Folder) -> list[tuple[str, Identity]]:
        """Note this folder's entries; return its subfolders to walk."""

        nonlocal seen
        subfolders: list[tuple[str, Identity]] = []
        with os.scandir(fd) as entries:
            for entry in entries:
                seen += 1
                if seen > max_entries:
                    raise _Stopped(f"stopped after {max_entries} entries")
                folded = _folded(entry.name)
                private = folded in PRIVATE_NAMES
                is_dir = entry.is_dir(follow_symlinks=False)
                if folded in REPOSITORY_ENTRIES:
                    info = entry.stat(follow_symlinks=False)
                    kind = ("dir" if is_dir else "link" if stat.S_ISLNK(info.st_mode)
                            else "exec" if info.st_mode & 0o111 else "other")
                    if directory not in scan.repository_entries:
                        hold(directory)
                    scan.repository_entries.setdefault(directory, []).append(
                        RepositoryEntry(entry.name, ScannedEntry(_identity(info), folder), kind))
                if not private and not is_dir:
                    continue
                identity = _identity(entry.stat(follow_symlinks=False))
                if private:
                    path = directory / entry.name
                    if path not in excluded:
                        hold(path)
                        scan.found[path] = ScannedEntry(identity, folder)
                    continue
                subfolders.append((entry.name, identity))
        return subfolders

    fd: int | None = None
    try:
        with ExitStack() as stack:
            root_handle, _ = _open_chain(stack, root)
            fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=root_handle)
        scan.identity = _identity(os.fstat(fd))
        top = Folder(scan.identity)
        hold(root)
        # Depth-first, one descriptor held: each subfolder is opened without
        # following links and checked, and the walk climbs back through `..`.
        frames: list[tuple[Path, Folder, list[tuple[str, Identity]]]] = [(root, top, read(fd, root, top))]
        while frames:
            directory, folder, pending = frames[-1]
            if pending:
                name, identity = pending.pop()
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
                if _identity(os.fstat(fd)) != identity:
                    raise OSError("directory changed during scan")
                path = directory / name
                hold(path)
                inner = Folder(identity, folder)
                frames.append((path, inner, read(fd, path, inner)))
                continue
            frames.pop()
            held -= len(directory.as_posix())
            if frames:
                parent = os.open("..", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = parent
                if _identity(os.fstat(fd)) != frames[-1][1].identity:
                    raise OSError("directory moved during scan")
    except FileNotFoundError as exc:
        if scan.identity is None and not os.path.lexists(root):
            scan.missing = True
        else:
            scan.incomplete = exc.strerror or str(exc)
    except _Stopped as exc:
        scan.incomplete = str(exc)
    except OSError as exc:
        scan.incomplete = exc.strerror or str(exc)
    finally:
        if fd is not None:
            os.close(fd)
    return scan


def scan_private_entries(
    roots: Sequence[Path],
    excluded: Sequence[Path],
    *,
    max_entries: int = SCAN_MAX_ENTRIES,
    max_path_chars: int = SCAN_MAX_PATH_CHARS,
) -> PrivateScan:
    """Every `.git`/`.delibra` entry and repository-named entry below `roots`,
    except the `excluded` paths (the project's own top-level ones). Blocking:
    run it off the event loop."""

    skip = frozenset(Path(os.path.abspath(path)) for path in excluded)
    return PrivateScan({
        root: _scan_root(root, skip, max_entries, max_path_chars) for root in _distinct_roots(roots)
    })


def _label(path: Path, project_root: Path) -> str:
    return path.relative_to(project_root).as_posix() if path.is_relative_to(project_root) else path.as_posix()


def _paths_by_name(snapshot: PrivateScan) -> dict[PhysicalName, set[Path]]:
    # Different root spellings can enumerate the same name in the same parent.
    names: dict[PhysicalName, set[Path]] = defaultdict(set)
    for scan in snapshot.roots.values():
        for path, entry in scan.found.items():
            names[entry.folder.identity, path.name, entry.identity].add(path)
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


def _clear_rename_flags(path: Path) -> bool:
    """Clear the user immutable and append-only flags on `path` itself (a link is
    never followed); other flags stay. Whether any was set."""

    flags = getattr(os.lstat(path), "st_flags", 0)
    if not flags & _RENAME_BLOCKING_FLAGS:
        return False
    os.chflags(path, flags & ~_RENAME_BLOCKING_FLAGS, follow_symlinks=False)
    return True


def _quarantine(path: Path, entry: ScannedEntry, stamp: str) -> str:
    if "/" in stamp or "\x00" in stamp:
        raise OSError("invalid quarantine suffix")
    expected = entry.folder.chain()
    with ExitStack() as stack:
        parent, chain = _open_chain(stack, path.parent)
        # The tail of the pinned chain covers the scan root and each descendant.
        if tuple(identity for _, _, identity in chain[-len(expected):]) != expected:
            raise OSError("parent changed since scan")
        base = f"{path.name}.quarantined-{stamp}"
        counter = 1
        flags_cleared = False
        while True:
            target = base if counter == 1 else f"{base}-{counter}"
            _verify_entry(chain, parent, path.name, entry.identity)
            try:
                _rename_exclusive(parent, path.name, target)
            except FileExistsError:
                counter += 1
                continue
            except PermissionError:
                # `chflags uchg` (or uappnd) on the entry or its folder refuses the
                # rename. Cleared once, by path without following the last link,
                # between two checks that every component is still the one pinned.
                if flags_cleared:
                    raise
                flags_cleared = True
                cleared = [_clear_rename_flags(item) for item in (path, path.parent)]
                _verify_entry(chain, parent, path.name, entry.identity)
                if not any(cleared):
                    raise
                continue
            try:
                _verify_entry(chain, parent, target, entry.identity)
            except OSError as exc:
                raise OSError(f"could not confirm rename to {target} ({exc.strerror or exc})") from exc
            return target


def _planted_repository_entries(
    before: RootScan, after: RootScan,
) -> list[tuple[Path, list[RepositoryEntry]]]:
    """Each folder that took a repository's shape during the turn, with the entries
    to rename: every spelling it did not hold before, by name, identity and kind
    (all of them in a new or replaced folder). What is left was there before, so it
    is no repository. A folder git already took for a repository before the turn
    is the user's and is left alone."""

    planted: list[tuple[Path, list[RepositoryEntry]]] = []
    for folder, entries in sorted(after.repository_entries.items()):
        if not _repository_shaped(entries):
            continue
        identity = entries[0].entry.folder.identity
        earlier = before.repository_entries.get(folder, [])
        if earlier and earlier[0].entry.folder.identity != identity:
            earlier = []  # another folder now has this name
        if _repository_shaped(earlier, strict=True):
            continue
        # A changed kind counts as new: `chmod +x objects` makes a file usable.
        known = {(item.name, item.entry.identity, item.kind) for item in earlier}
        planted.append((folder, sorted(
            (item for item in entries if (item.name, item.entry.identity, item.kind) not in known),
            key=lambda item: item.name,
        )))
    return planted


def _quarantine_repositories(
    before: PrivateScan, after: PrivateScan, eligible_roots: Sequence[Path], project_root: Path, stamp: str,
    during: str,
) -> CheckResult:
    result = CheckResult()
    for root in eligible_roots:
        for folder, entries in _planted_repository_entries(before.roots[root], after.roots[root]):
            label = _label(folder, project_root)
            moved: list[str] = []
            for item in entries:
                try:
                    moved.append(f"{item.name} renamed to {_quarantine(folder / item.name, item.entry, stamp)}")
                except OSError as exc:
                    reason = f"{item.name} could not be renamed aside: {_plain(exc)}"
                    result.fail(label, reason,
                                f"Repository-shaped folder quarantine warning: {label}/{item.name} "
                                f"({exc.strerror or exc}); git could open {label} as a repository")
            if moved:
                result.warnings.append(f"A folder git would open as a repository appeared {during} and "
                                       f"was quarantined: {label} ({'; '.join(moved)})")
    return result


def quarantine_new_entries(
    before: PrivateScan,
    roots: Sequence[Path],
    excluded: Sequence[Path],
    project_root: Path,
    *,
    stamp: str,
    max_entries: int = SCAN_MAX_ENTRIES,
    max_path_chars: int = SCAN_MAX_PATH_CHARS,
    during: str = "during this turn",
) -> CheckResult:
    """Rename each entry that was not there before the turn. Anything the check
    could not clear is a failure (fail closed), and also a warning."""

    after = scan_private_entries(roots, excluded, max_entries=max_entries, max_path_chars=max_path_chars)
    result = CheckResult()
    eligible: dict[Path, ScannedEntry] = {}
    eligible_roots: list[Path] = []
    for root, scan in after.roots.items():
        earlier = before.roots.get(root)
        label = _label(root, project_root)
        if scan.missing:
            continue  # removed during the turn: nothing below it is left to open
        incomplete = scan.incomplete or (
            earlier.incomplete if earlier is not None and not earlier.missing
            else None if earlier is not None else "was not scanned before"
        )
        if earlier is not None and not earlier.missing and earlier.identity != scan.identity:
            incomplete = incomplete or "root changed since scan"
        if incomplete:
            result.fail(label, _plain(incomplete),
                        f"Folder check: {label} not checked ({incomplete}); new .git or .delibra entries "
                        "and folders git would open as a repository may be left there")
        else:
            eligible.update(scan.found)
            eligible_roots.append(root)

    # Even a partial scan can identify an original that moved to another root.
    # Its observed names inform the comparison, but cannot authorize a rename.
    new, ambiguous = _new_paths(before, after, eligible.keys())
    for paths in ambiguous:
        labels = ", ".join(_label(path, project_root) for path in paths)
        result.fail(labels, "a moved .git/.delibra and new hard links could not be told apart",
                    "Nested .git/.delibra check could not distinguish a moved entry from new hard links. "
                    f"Preserved these paths for manual review: {labels}")
    for path in new:
        label = _label(path, project_root)
        try:
            moved = _quarantine(path, eligible[path], stamp)
        except OSError as exc:
            result.fail(label, f"it could not be renamed aside: {_plain(exc)}",
                        f"Nested {path.name} quarantine warning: {label} ({exc.strerror or exc})")
            continue
        result.warnings.append(f"Nested {path.name} appeared {during} and was quarantined: "
                               f"{label} renamed to {moved}")
    return result.extend(_quarantine_repositories(before, after, eligible_roots, project_root, stamp, during))


def quarantine_replaced_files(files: Sequence[Path], project_root: Path, *, stamp: str) -> CheckResult:
    """A file write grant that is no longer a regular file (a folder, which could
    hold a nested repository, or a symlink) is renamed aside like a nested `.git`.
    The sandboxes refuse every path beneath a file grant; this covers what a
    replacement left anyway. Symlinks are never followed; a removed file is fine."""

    result = CheckResult()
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
                entry = ScannedEntry(_identity(info), Folder(chain[-1][2]))
            moved = _quarantine(path, entry, stamp)
        except OSError as exc:
            result.fail(label, f"it is no longer a regular file and could not be renamed aside: {_plain(exc)}",
                        f"Write grant {label} is no longer a regular file and could not be "
                        f"quarantined ({exc.strerror or exc}); remove it by hand")
            continue
        result.warnings.append(f"Write grant {label} is no longer a regular file and was quarantined: "
                               f"renamed to {moved}")
    return result


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# --- The scan kept across a blocked turn ---------------------------------------------------


def scan_to_json(scan: PrivateScan) -> dict[str, Any]:
    """What a later comparison needs of `scan` (`quarantine_new_entries`'s
    `before`): names, identities and each entry's folder identity. Paths that are
    not UTF-8 survive as surrogate escapes (the caller writes ASCII JSON)."""

    def entry(item: ScannedEntry) -> list[Any]:
        return [list(item.identity), list(item.folder.identity)]

    return {"roots": [{
        "path": os.fsdecode(root),
        "identity": list(root_scan.identity) if root_scan.identity is not None else None,
        "incomplete": root_scan.incomplete,
        "missing": root_scan.missing,
        "found": [[os.fsdecode(path), *entry(item)] for path, item in root_scan.found.items()],
        "repository": [[os.fsdecode(folder), [[item.name, item.kind, *entry(item.entry)] for item in items]]
                       for folder, items in root_scan.repository_entries.items()],
    } for root, root_scan in scan.roots.items()]}


def scan_from_json(data: dict[str, Any]) -> PrivateScan:
    def identity(value: Any) -> Identity:
        first, second = value
        if type(first) is not int or type(second) is not int:
            raise ValueError("bad identity")
        return first, second

    def entry(value: list[Any]) -> ScannedEntry:
        return ScannedEntry(identity(value[0]), Folder(identity(value[1])))

    roots: dict[Path, RootScan] = {}
    for item in data["roots"]:
        roots[Path(item["path"])] = RootScan(
            identity=identity(item["identity"]) if item["identity"] is not None else None,
            found={Path(path): entry(rest) for path, *rest in item["found"]},
            incomplete=item["incomplete"] if isinstance(item["incomplete"], str) else None,
            repository_entries={
                Path(folder): [RepositoryEntry(str(name), entry(rest), str(kind)) for name, kind, *rest in entries]
                for folder, entries in item["repository"]
            },
            missing=item.get("missing") is True,
        )
    return PrivateScan(roots)


@dataclass(frozen=True)
class PrivateWatch:
    """One turn's check: the places it writes (the roots and the workspace; for
    code execution the temp folder too, which a link from a root could reach and
    which stays until the agent's next turn), what was there before, and that
    every file grant is still a regular file."""

    roots: tuple[Path, ...]
    excluded: tuple[Path, ...]
    project_root: Path
    before: PrivateScan
    # File write grants: each must still be a regular file (or gone) at the end.
    files: tuple[Path, ...] = ()
    # What the start found and did: a replaced file grant quarantined, what
    # appeared since a blocked turn's scan, and anything it could not clear.
    start_result: CheckResult = field(default_factory=CheckResult)
    # Roots Delibra empties and recreates before each turn (the temp folder):
    # nothing in them outlasts the turn, so a later start does not compare them.
    fresh: tuple[Path, ...] = ()

    def carried(self) -> PrivateScan:
        """What a later start compares against when this turn's check failed."""

        fresh = {Path(os.path.abspath(path)) for path in self.fresh}
        return PrivateScan({root: scan for root, scan in self.before.roots.items() if root not in fresh})

    @property
    def start_warnings(self) -> tuple[str, ...]:
        return tuple(self.start_result.warnings)

    @classmethod
    def start(
        cls,
        project_root: Path,
        roots: Sequence[Path],
        files: Sequence[Path] = (),
        *,
        carried: PrivateScan | None = None,
        max_entries: int = SCAN_MAX_ENTRIES,
    ) -> "PrivateWatch":
        """Before a turn. `carried` is the scan taken before a turn whose check
        failed: what appeared since it is compared and renamed first. The turn
        must not start when `start_result.failures` is not empty."""

        excluded = (project_root / ".git", project_root / ".delibra")
        files = tuple(files)
        stamp = _stamp()
        result = quarantine_replaced_files(files, project_root, stamp=stamp)
        if carried is not None:
            result.extend(quarantine_new_entries(
                carried, tuple(carried.roots), excluded, project_root, stamp=stamp, max_entries=max_entries,
                during="during an earlier turn whose check did not finish"))
        before = scan_private_entries(roots, excluded, max_entries=max_entries)
        for root, scan in before.roots.items():
            if scan.incomplete:
                label = _label(root, project_root)
                result.fail(label, _plain(scan.incomplete),
                            f"Folder check: {label} not checked before the turn ({scan.incomplete})")
        return cls(tuple(roots), excluded, project_root, before, files, result)

    @classmethod
    def for_code(cls, coding: "CodingContext", workspace: Path, *, carried: PrivateScan | None = None) -> "PrivateWatch":
        """A code-execution turn: its write roots, the workspace and its temp folder."""

        watch = cls.start(coding.project_root, (*coding.write_dirs, workspace, coding.temp_dir),
                          coding.write_files, carried=carried)
        return replace(watch, fresh=(coding.temp_dir,))

    def finish(self, *, max_entries: int = SCAN_MAX_ENTRIES) -> CheckResult:
        stamp = _stamp()
        result = quarantine_replaced_files(self.files, self.project_root, stamp=stamp)
        return result.extend(quarantine_new_entries(
            self.before, self.roots, self.excluded, self.project_root, stamp=stamp, max_entries=max_entries))
