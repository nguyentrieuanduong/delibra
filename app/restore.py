"""Restore a Clear-and-reset archive (design 2026-12-22, AR).

prepare() reads the zip into .delibra/.restore/new/.delibra/, shaped like a project, so the
normal stores validate it; saves the live data as an archive; and writes the journal. swap()
only renames; finish() deletes the old data. recover() at start-up undoes a swap that did not
commit. Callers close the project's gate (app/restore_gate.py) and hold the reset locks, and run
all of this off the event loop.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import errno
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
from types import MappingProxyType
from typing import Any, BinaryIO
import unicodedata
from uuid import uuid4
import zipfile

from app.agent_counters import issued, remember
from app.archive import ARCHIVE_DIRNAME, COMMENT_FORMAT, write_archive
from app.bounded_zip import ZipListTooLong, open_zip, read_entry
from app.code_execution import folder_conflict
from app.coding import CodingPolicy
from app.model_servers import ModelServer
from app.models import Project, SessionConfig
from app.notes import NoteBook, NoteStore, chat_note_store
from app.pi_turns import REMOVED
from app.project_reset import CLEAR_SCOPES, reset_sources
from app.questions import QuestionStore
from app.remove_build_runs import remove_build_runs
from app.storage import (
    ConflictError, NotFoundError, ProjectStore, StorageError, _fsync_directory,
    atomic_write_json, atomic_write_json_recovery_pair, normalize_writable_roots,
)
from app.workflow_runs import FOLDER, RUN_FOLDER, WorkflowRunStore, settle_restored

LOGGER = logging.getLogger(__name__)
RESTORE_DIR = ".restore"
NO_SERVERS: Mapping[str, ModelServer] = MappingProxyType({})
JOURNAL = "journal.json"
JOURNAL_VERSION = 1
DONE = "done"  # the replaced data, once the restore is checked and may be cleaned up
TRIAL = "trial"  # the new backup, unpacked once to prove that it can be restored
JOURNAL_MAX_BYTES = 64 * 1024
ARCHIVE_NAME = re.compile(r"(\d{8}T\d{6}Z)-(before-restore-)?(history|agents|full)-[0-9a-f]{8}\.zip")
DIRECTORY_MAX_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 200_000
RECORD_MAX_BYTES = 32 * 1024 * 1024
# Counted as parsed, because text takes about its own size and small objects 35 times theirs
# (_parsed_size). A restore holds several copies: up to 8 times this was measured for one over data
# as large as itself, and Delibra stays under 1 GB. The user's largest archive counts 3 MB.
RECORDS_MAX_MEMORY = 100 * 1024 * 1024
DISK_HEADROOM = 1024 ** 3
MAX_LINK_BYTES = 4096
LINKS_MAX_BYTES = 4 * 1024 * 1024
LINK_STEPS = 3_000_000  # path parts followed for all links of an archive, about 2 s
# An option added later still shows, by its own name.
DOWNLOAD_OPTIONS = {"model_check": "model check", "browser_retry": "retry in the hidden browser", "page_capture": "complete web pages"}
_COPY = 1024 * 1024
_FILES = ("questions-history.json", "questions.json", "notes-history.json", "notes.json")
_TOP = frozenset({"auto-runs", "sessions", FOLDER, *_FILES, "questions-history.json.bak", "notes-history.json.bak"})
_MANIFEST = frozenset({"manifest.json", "manifest.json.bak"})
# What the stores look for by name in an agent's, an Auto run's or a workflow run's folder.
_KNOWN = frozenset({"config.json", "config.json.bak", "notes-history.json", "notes-history.json.bak", "rounds", "workspace",
                    "run.json", "run.json.bak", "contexts"})
# HFS+ leaves these out when it compares names.
_IGNORED = re.compile("[\u200c-\u200f\u202a-\u202e\u206a-\u206f\ufeff]")
_WIDE = re.compile(rb"[\xf0-\xf4]|\\u")  # UTF-8 of such a character, or any JSON escape
_TOP_FOLDERS = frozenset({"auto-runs", "sessions", FOLDER})  # everything else at the top is a file


class ArchiveRefused(StorageError):
    """The archive cannot be restored; nothing was changed."""


class RecoveryRequired(StorageError):
    """An interrupted restore could not be settled; both copies are kept."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"{reason}; the copies are kept in .delibra/{RESTORE_DIR}")


@dataclass(frozen=True)
class ArchiveInfo:
    name: str
    created_at: str
    level: str
    before_restore: bool
    size: int

    @property
    def levels(self) -> tuple[str, ...]:
        """Levels this zip can restore: a history zip holds the agents' settings too."""

        return CLEAR_SCOPES if self.level == "full" else CLEAR_SCOPES[:2]


@dataclass
class Prepared:
    root: Path
    level: str
    moves: list[dict[str, Any]]
    backup: Path
    skipped_links: list[str]
    state: "State"  # of the live data the user confirmed


def _archive_info(path: Path) -> ArchiveInfo | None:
    match = ARCHIVE_NAME.fullmatch(path.name)
    info = path.lstat()
    if match is None or not stat.S_ISREG(info.st_mode):
        return None
    moment = datetime.strptime(match[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    return ArchiveInfo(path.name, moment.isoformat().replace("+00:00", "Z"), match[3], bool(match[2]), info.st_size)


def list_archives(root: Path) -> list[ArchiveInfo]:
    folder = root / ARCHIVE_DIRNAME
    if folder.is_symlink() or not folder.is_dir():
        return []
    found = [info for path in folder.iterdir() if (info := _archive_info(path)) is not None]
    return sorted(found, key=lambda info: info.name, reverse=True)


def _open(root: Path, name: str) -> tuple[ArchiveInfo, BinaryIO]:
    path = root / ARCHIVE_DIRNAME / name
    if ARCHIVE_NAME.fullmatch(name) is None or path.parent.is_symlink():
        raise NotFoundError("archive not found")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise NotFoundError("archive not found") from exc
    handle = os.fdopen(descriptor, "rb")
    info = _archive_info(path)
    if info is None:
        handle.close()
        raise NotFoundError("archive not found")
    return info, handle


def _digest(handle: BinaryIO) -> str:
    handle.seek(0)
    digest = sha256()
    while chunk := handle.read(_COPY):
        digest.update(chunk)
    handle.seek(0)
    return digest.hexdigest()


def _identity(handle: BinaryIO) -> tuple[int, int, int]:
    """Changes with any write to the open file: nobody can set the change time back."""

    info = os.fstat(handle.fileno())
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _folded(parts: Iterable[str]) -> tuple[str, ...]:
    """The name as a volume that ignores case and Unicode form compares it."""

    # Case folding can leave a decomposed name composed, or the reverse, so normalize again after it.
    return tuple(unicodedata.normalize("NFD", unicodedata.normalize("NFD", part).casefold()) for part in parts)


def _plain(part: str) -> str:
    """A folded name without the characters some drives ignore."""

    return _IGNORED.sub("", part)


def _checked_entries(archive: zipfile.ZipFile, level: str) -> list[zipfile.ZipInfo]:
    entries = archive.infolist()
    allowed = _TOP | (_MANIFEST if level == "full" else frozenset())
    seen: dict[tuple[str, ...], bool] = {}  # path: is it a folder?
    spelled: dict[tuple[str, ...], str] = {}  # an agent's or a run's folder: its one spelling
    links = 0  # bytes
    for entry in entries:
        name = entry.filename
        parts = name.removesuffix("/").split("/")
        if (
            name.startswith("/") or "\x00" in name or any(part in ("", ".", "..") for part in parts)
            or parts[0] not in allowed
            or ("\\" in name and _workspace(tuple(parts)) is None)  # an agent may use it in a file name
        ):
            raise ArchiveRefused("The archive holds a path that does not belong in it")
        folder = len(parts) > 1 or name.endswith("/")
        if folder != (parts[0] in _TOP_FOLDERS) and not (len(parts) == 1 and _is_link(entry)):
            raise ArchiveRefused("The archive holds a path that does not belong in it")
        key = _folded(parts)
        if (len(parts) > 1 and spelled.setdefault((key[0], _plain(key[1])), parts[1]) != parts[1]) or (
                len(parts) > 2 and _plain(key[2]) in _KNOWN and parts[2] not in _KNOWN) or (
                len(parts) > 1 and key[0] == FOLDER and parts[1] != _plain(key[1]) and _is_run_name(_plain(key[1]))):
            # A drive that ignores case, or some characters, would give the stores what the preview did not find.
            raise ArchiveRefused("The archive holds another spelling of a name Delibra uses")
        if key in seen:
            raise ArchiveRefused("The archive holds the same path twice")
        seen[key] = name.endswith("/")
        kind = stat.S_IFMT(entry.external_attr >> 16)
        if entry.flag_bits & 1 or kind not in ((0, stat.S_IFDIR) if name.endswith("/") else (0, stat.S_IFREG, stat.S_IFLNK)):
            raise ArchiveRefused("The archive holds an entry Delibra did not write")
        # Unpacking the other methods has no memory limit, and Delibra writes none of them.
        if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise ArchiveRefused("The archive holds an entry Delibra did not write")
        if _is_link(entry):
            if entry.file_size > MAX_LINK_BYTES:
                raise ArchiveRefused("The archive holds an oversized link")
            links += entry.file_size
        elif _is_record(entry):
            if entry.file_size > RECORD_MAX_BYTES:
                raise ArchiveRefused(f"A record in the archive is over {RECORD_MAX_BYTES // 1024 ** 2} MB")
    if links > LINKS_MAX_BYTES:
        raise ArchiveRefused(TOO_MANY_LINKS)
    ordered = sorted(seen)  # what lies below a path comes right after it
    for above, below in zip(ordered, ordered[1:]):
        if not seen[above] and below[: len(above)] == above:
            raise ArchiveRefused("The archive holds an entry below a file or link")
    return entries


def _is_run_name(name: str) -> bool:
    return RUN_FOLDER.fullmatch(name) is not None or name in ("index.json", "index.json.bak")


def _is_record(entry: zipfile.ZipInfo) -> bool:
    """Whether a store may parse it; in a workspace nothing is."""

    parts = _plain(entry.filename.casefold()).split("/")
    return "workspace" not in parts[2:3] and parts[-1].endswith((".json", ".bak"))


def _parsed_size(data: bytes) -> int:
    """About the memory `json.loads(data)` holds afterwards, or more; for records of small objects two
    to four times that. Text with one character beyond U+FFFF takes 4 bytes for each."""

    text = 4 if _WIDE.search(data) else 2
    return text * len(data) + 190 * data.count(b"{") + 110 * (data.count(b",") + data.count(b"["))


def _check_memory(archive: zipfile.ZipFile, entries: list[zipfile.ZipInfo]) -> None:
    """Refuse records that would fill the memory, before any of them is parsed."""

    sizes: dict[str, int] = {}
    total = 0
    for entry in entries:
        if _is_link(entry) or not _is_record(entry):
            continue
        size = _parsed_size(_whole(archive, entry.filename))
        record = entry.filename.casefold().removesuffix(".bak")  # one of the two copies is held
        held = sizes.get(record, 0)
        sizes[record] = max(size, held)
        total += sizes[record] - held
        if total > RECORDS_MAX_MEMORY:
            raise ArchiveRefused(f"The archive's records would take over {RECORDS_MAX_MEMORY // 1024 ** 2} MB of memory")


def _is_link(entry: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK(entry.external_attr >> 16)


def _workspace(parts: tuple[str, ...]) -> tuple[str, ...] | None:
    return parts[:3] if len(parts) > 3 and parts[0] == "sessions" and parts[2] == "workspace" else None


TOO_MANY_LINKS = "The archive holds too many links to check"
# A folder of a workspace as the links see it: {folded name: folder}, and under None the target of
# a link at this place: (starts again at the workspace?, its folded parts), or None when it leaves.
type _Tree = dict[str | None, Any]
_NOTHING: _Tree = {}


def _split_links(links: dict[str, str], live_root: Path) -> tuple[dict[str, str], list[str]]:
    """Links whose target, through every chain, stays in their own workspace, and the rest."""

    workspaces: dict[tuple[str, ...], _Tree] = {}
    for name, target in links.items():
        base = _workspace(tuple(name.split("/")))
        if base is None:
            continue
        absolute = target.startswith("/")
        if absolute:
            try:
                target = PurePosixPath(target).relative_to(live_root.joinpath(*base)).as_posix()
            except ValueError:
                target = None
        place = workspaces.setdefault(_folded(base), {})
        for part in _folded(name.split("/")[3:]):
            place = place.setdefault(part, {})
        if _IGNORED.search(name) or (target is not None and _IGNORED.search(target)):
            target = None  # which name it means depends on the drive
        place[None] = None if target is None else (absolute, _folded(target.split("/")))
    steps = 0

    def stays(name: str) -> bool:
        nonlocal steps
        parts = tuple(name.split("/"))
        base = _workspace(parts)
        if base is None:
            return False
        # One tree node per folder on the way, so a step costs the same at any depth.
        here, hops = [workspaces[_folded(base)]], 0
        *folders, last = _folded(parts[3:])
        for part in folders:
            here.append(here[-1][part])
        todo = [last]
        while todo:
            steps += 1
            if steps > LINK_STEPS:
                raise ArchiveRefused(TOO_MANY_LINKS)
            part = todo.pop()
            if part in ("", "."):
                continue
            if part == "..":
                if len(here) == 1:
                    return False
                here.pop()
                continue
            place = here[-1].get(part, _NOTHING)
            if None not in place:
                here.append(place)
                continue
            hops += 1
            if hops > 40 or place[None] is None:
                return False
            absolute, target = place[None]
            if absolute:
                del here[1:]
            steps += len(target)
            todo.extend(reversed(target))
        return True

    kept = {name: target for name, target in links.items() if stays(name)}
    return kept, sorted(set(links) - set(kept))


def _whole(archive: zipfile.ZipFile, name: str) -> bytes:
    """At most the size the archive declares, which `_checked_entries` has limited."""

    return read_entry(archive, name, max_bytes=archive.getinfo(name).file_size)


def _json(archive: zipfile.ZipFile, name: str) -> Any:
    try:
        return json.loads(_whole(archive, name))
    except (KeyError, ValueError, RecursionError, zipfile.BadZipFile, EOFError) as exc:
        raise ArchiveRefused("The archive holds an unreadable record") from exc


def _record(archive: zipfile.ZipFile, names: set[str], name: str) -> Any:
    """The record the stores would load: the file, or its recovery copy when that is unusable."""

    for copy in (name, f"{name}.bak"):
        if copy in names:  # never one a restore leaves out, such as a link (AR-14)
            try:
                return _json(archive, copy)
            except ArchiveRefused:
                continue
    raise ArchiveRefused("The archive holds an unreadable record")


@dataclass(frozen=True)
class Contents:
    sessions: tuple[SessionConfig, ...]
    runs: int
    workflows: int
    build_runs: int
    questions: int
    notes: int
    chat_notes: int
    project_known: bool
    skipped_links: tuple[str, ...]
    links: dict[str, str]
    unpacked: int
    manifest: dict[str, Any] | None


def _check_settings(manifest: dict[str, Any]) -> None:
    """The project settings the preview shows, by the rules their readers in ProjectStore have."""

    skills, prompts = manifest.get("chat_skills", []), manifest.get("prompt_overrides", {})
    try:
        CodingPolicy.from_manifest(manifest)
        normalize_writable_roots(manifest.get("writable_roots", []))
        readable = (
            type(manifest.get("create_missing_writable_roots", False)) is bool
            and isinstance(skills, list) and all(type(item) is str and Path(item).is_absolute() for item in skills)
            and isinstance(prompts, dict) and all(isinstance(text, str) for text in prompts.values())
            and isinstance(manifest.get("pass_prompt_template", ""), str)
        )
    except (TypeError, ValueError, StorageError):
        readable = False
    if not readable:
        raise ArchiveRefused("The archive holds unreadable project settings")


def _contents(archive: zipfile.ZipFile, entries: list[zipfile.ZipInfo], store: ProjectStore, info: ArchiveInfo,
              level: str) -> Contents:
    # Only what a restore unpacks: a record that is a link is left out there, so it does not count here.
    names = {entry.filename for entry in entries if not _is_link(entry)}
    known: set[str] = set()
    if archive.comment:
        try:
            comment = json.loads(archive.comment)
        except (ValueError, RecursionError):
            comment = {}
        if isinstance(comment, dict) and comment.get("format") == COMMENT_FORMAT:
            known.add(str(comment.get("project")))
            if comment.get("level") != info.level:
                raise ArchiveRefused("The archive's file name and its content disagree about its level")

    def folders(top: str) -> list[str]:
        """The folders of `top` that hold something; the stores skip hidden ones."""

        found = {tuple(name.split("/")[:2]) for name in names if name.startswith(f"{top}/") and name.count("/") > 1}
        return sorted(folder for _top, folder in found if not folder.startswith("."))

    runs = builds = 0
    for folder in folders("auto-runs"):
        path = f"auto-runs/{folder}/config.json"
        if not names & {path, f"{path}.bak"}:
            continue
        run = _record(archive, names, path)
        if not isinstance(run, dict):
            raise ArchiveRefused("The archive holds an unreadable record")
        known.add(str(run.get("project_id")))
        builds, runs = builds + (run.get("kind") == "build"), runs + 1
    workflows = [folder for folder in folders(FOLDER) if RUN_FOLDER.fullmatch(folder)]
    for folder in workflows:
        run = _record(archive, names, f"{FOLDER}/{folder}/run.json")
        if not isinstance(run, dict):
            raise ArchiveRefused("The archive holds an unreadable record")
        known.add(str(run.get("project_id")))
    manifest = None
    if info.level == "full":
        if not names & _MANIFEST:
            raise ArchiveRefused("The archive has no project settings")
        manifest = _record(archive, names, "manifest.json")
        if not isinstance(manifest, dict):
            raise ArchiveRefused("The archive holds an unreadable record")
        known.add(str(manifest.get("id")))
        if level == "full":  # the other levels keep the settings from now
            _check_settings(manifest)
    if known - {store.project.id}:
        raise ArchiveRefused("The archive belongs to another project")
    try:
        read = {folder: SessionConfig.from_dict(_record(archive, names, f"sessions/{folder}/config.json"))
                for folder in folders("sessions")}
        # A workflow's copies of agents belong to its runs, which come back as ended.
        agents = {folder: session for folder, session in read.items() if session.workflow is None}
        sessions = tuple(agents.values())
        "".join([session.name + "".join(_agent_permissions(session)) for session in sessions]).encode()  # can be shown
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ArchiveRefused("The archive holds an unreadable agent") from exc

    def count(name: str, key: str) -> int:
        book = _record(archive, names, name) if names & {name, f"{name}.bak"} else {}
        rows = book.get(key, []) if isinstance(book, dict) else None
        if not isinstance(rows, list):
            raise ArchiveRefused("The archive holds an unreadable record")
        return len(rows)

    links = {entry.filename: os.fsdecode(_whole(archive, entry.filename)) for entry in entries if _is_link(entry)}
    kept, skipped = _split_links(links, store.root)
    return Contents(
        sessions, runs - builds, len(workflows), builds, count("questions-history.json", "questions"),
        count("notes-history.json", "notes"),
        sum(count(f"sessions/{folder}/notes-history.json", "notes") for folder in agents), bool(known), tuple(skipped), kept,
        sum(entry.file_size for entry in entries), manifest,
    )


def _uses(session: SessionConfig, servers: Mapping[str, ModelServer]) -> str:
    """Its program, and for Pi also the model server with the address its work goes to."""

    if not session.server:
        return session.agent
    server = servers.get(session.server)
    url = session.server_url or (server.url if server is not None else "")
    return f"{session.agent} on {server.name if server is not None else REMOVED}{f' ({url})' if url else ''}"


def conflicts(store: ProjectStore, contents: Contents, level: str, servers: Mapping[str, ModelServer]) -> list[str]:
    """Why this level cannot be restored over the current project."""

    if level == "full" and contents.manifest is not None:
        overlap = folder_conflict(_merged_policy(store._load_manifest(), contents.manifest))
        return [overlap[0].upper() + overlap[1:]] if overlap else []
    if level != "history":
        return []
    current = store.list_sessions()
    by_id = {session.id: session for session in current}
    by_name = {session.name.casefold(): session for session in current}
    found = []
    for old in contents.sessions:
        same = by_id.get(old.id)
        named = by_name.get(old.name.casefold())
        if same is not None and (same.agent, same.server) != (old.agent, old.server):
            found.append(f"{old.name} used {_uses(old, servers)} in the archive and uses {_uses(same, servers)} now")
        elif same is None and named is not None:
            found.append(f"Another agent is now named {named.name} ({named.agent})")
    return found


def _live_files(sources: list[Path]) -> Iterator[tuple[Path, os.stat_result]]:
    for source in sources:
        if not os.path.lexists(source):
            continue
        info = source.lstat()
        yield source, info
        if stat.S_ISDIR(info.st_mode):
            for folder, directories, files in os.walk(source):
                for name in sorted([*directories, *files]):
                    path = Path(folder) / name
                    yield path, path.lstat()


CHANGED = "The project changed during the restore; preview it again"


@dataclass(frozen=True)
class State:
    """The data a restore replaces. `here` holds while nothing is moved: every change time counts.
    `moved` is the same before and after the swap renames the data: a rename changes the renamed
    item's own change time, so for the top-level records their content stands in for it (AR-11)."""

    here: str
    moved: str


def _state(folder: Path, level: str) -> State:
    here, moved = sha256(), sha256()
    for path, info in _live_files([folder / name for name in _paths(level)]):
        row: tuple[Any, ...] = (path.relative_to(folder).as_posix(), info.st_mode)
        if stat.S_ISDIR(info.st_mode):
            here.update(repr(row).encode())
            moved.update(repr(row).encode())
            continue
        row += (info.st_size, info.st_mtime_ns)
        here.update(repr((*row, info.st_ctime_ns)).encode())
        # Read after its times: a write in between leaves a `here` that no longer holds.
        kept = info.st_ctime_ns if path.parent != folder else (info.st_ino, _content(path, info))
        moved.update(repr((*row, kept)).encode())
    return State(here.hexdigest(), moved.hexdigest())


def _content(path: Path, info: os.stat_result) -> str:
    if not stat.S_ISREG(info.st_mode):
        return ""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def live_state(store: ProjectStore, level: str) -> tuple[str, int, int]:
    """(fingerprint, bytes, entries) of the data a restore at this level replaces."""

    digest, total, count = sha256(), 0, 0
    for path, info in _live_files(reset_sources(store, level)):
        size = info.st_size if stat.S_ISREG(info.st_mode) else 0
        # A write that sets the old time again still moves the change time.
        moment = (0, 0) if stat.S_ISDIR(info.st_mode) else (info.st_mtime_ns, info.st_ctime_ns)
        digest.update(repr((path.relative_to(store.root).as_posix(), info.st_mode, size, *moment)).encode())
        total, count = total + size, count + 1
    return digest.hexdigest(), total, count


def _agent_permissions(session: SessionConfig) -> list[str]:
    found = []
    if session.server_url:
        found.append(f"{session.name}: sends its work to {session.server_url}")
    if session.web_access:
        found.append(f"{session.name}: web access on")
    if session.code_execution:
        found.append(f"{session.name}: code execution on")
    for label, values in (("may write to", session.writable_roots), ("approved paths", session.code_grants),
                          ("approved hosts", session.code_hosts)):
        if values:
            found.append(f"{session.name}: {label} {', '.join(values)}")
    if session.create_missing_writable_roots:
        found.append(f"{session.name}: missing write folders are created")
    return found


def permissions(contents: Contents, level: str, current: tuple[SessionConfig, ...]) -> list[str]:
    """Every access setting this restore brings back, for the user to confirm (AR-D4)."""

    kept = {session.id for session in current} if level == "history" else set()
    found = [line for old in contents.sessions if old.id not in kept for line in _agent_permissions(old)]
    if level == "full" and contents.manifest is not None:
        policy = CodingPolicy.from_manifest(contents.manifest)
        found.append(f"Project: coding {'on' if policy.enabled else 'off'}")
        rules = policy.downloads
        # The options come back with downloads off too, and conversion works without them (AR-17).
        options = [f"saved in {rules.folder}", f"approval {rules.approval}"]
        options += [DOWNLOAD_OPTIONS.get(key, key) for key, on in rules.to_dict().items()
                    if on is True and key not in ("enabled", "convert")]
        found.append(f"Project: downloads {'on' if rules.enabled else 'off'}, {', '.join(options)}")
        found.append(f"Project: document conversion {'on' if rules.convert else 'off'}")
        prompts = {**dict(contents.manifest.get("prompt_overrides") or {}),
                   **({"pass": ""} if contents.manifest.get("pass_prompt_template") else {})}
        for label, values in (
            ("every agent may write to", contents.manifest.get("writable_roots")),
            ("allowed hosts", policy.network_allowlist), ("approved paths", policy.code_grants),
            ("write folders for code execution", policy.code_roots), ("guidance files", policy.guidance_files),
            ("skills for code execution", policy.guidance_skills), ("chat skills", contents.manifest.get("chat_skills")),
            ("own prompts", sorted(prompts)),
        ):
            if values:
                found.append(f"Project: {label} {', '.join(values)}")
        if policy.code_roots is None:
            found.append("Project: write folders for code execution follow the global list")
        if contents.manifest.get("create_missing_writable_roots"):
            found.append("Project: missing write folders are created")
    return found


@dataclass(frozen=True)
class Counts:
    runs: int
    workflows: int
    questions: int
    notes: int
    chat_notes: int
    agents: int
    rounds: int


@dataclass(frozen=True)
class Preview:
    info: ArchiveInfo
    level: str
    contents: Contents
    conflicts: tuple[str, ...]
    current: tuple[SessionConfig, ...]
    backup_level: str
    token: str
    now: Counts
    permissions: tuple[str, ...]
    servers: Mapping[str, ModelServer]

    @property
    def archived(self) -> Counts:
        held = self.contents
        return Counts(held.runs, held.workflows, held.questions, held.notes, held.chat_notes, len(held.sessions),
                      sum(len(session.rounds) for session in held.sessions))

    def _only(self, these: tuple[SessionConfig, ...], those: tuple[SessionConfig, ...]) -> list[str]:
        """The agents of `these` that `those` does not hold, by id: a new agent may have an old name (AR-18)."""

        ids = {session.id for session in those}
        named = {session.name.casefold(): session for session in those}
        found = []
        for session in these:
            if session.id in ids:
                continue
            other = named.get(session.name.casefold())
            found.append(session.name if other is None else
                         f"{session.name} ({session.agent}, id {_distinct(session.id, other.id)})")
        return sorted(found)

    @property
    def added(self) -> list[str]:
        return self._only(self.contents.sessions, self.current)

    @property
    def removed(self) -> list[str]:
        """Agents this level deletes; at the History level they only lose their history."""

        return self._only(self.current, self.contents.sessions)

    @property
    def changed(self) -> list[str]:
        """The same agents with another provider, model server or name in the archive."""

        now = {session.id: session for session in self.current}
        return sorted(f"{now[old.id].name} ({_uses(now[old.id], self.servers)}) becomes {old.name} ({_uses(old, self.servers)})"
                      for old in self.contents.sessions
                      if old.id in now and any(getattr(now[old.id], key) != getattr(old, key) for key in ("agent", "server", "name")))


def _distinct(one: str, other: str) -> str:
    """The start of an id, long enough to tell it from the other one."""

    return next((one[:size] for size in range(8, len(one)) if one[:size] != other[:size]), one)


def _token(digest: str, project_id: str, level: str, fingerprint: str) -> str:
    return sha256("\n".join((digest, project_id, level, fingerprint)).encode()).hexdigest()


def _backup_level(store: ProjectStore, archived: tuple[SessionConfig, ...], level: str) -> str:
    """Undoing a History restore must also remove the agents it added (AR-D2)."""

    current = {session.id for session in store.list_sessions()}
    return "agents" if level == "history" and any(old.id not in current for old in archived) else level


def _read(store: ProjectStore, handle: BinaryIO, info: ArchiveInfo, level: str):
    if level not in info.levels:
        raise ArchiveRefused("This archive cannot be restored at that level")
    try:
        archive = open_zip(handle, max_bytes=DIRECTORY_MAX_BYTES, max_entries=MAX_ENTRIES)
        entries = _checked_entries(archive, info.level)
        _check_memory(archive, entries)
        return archive, entries, _contents(archive, entries, store, info, level)
    except ZipListTooLong as exc:
        raise ArchiveRefused(
            f"The archive's file list is over {DIRECTORY_MAX_BYTES // 1024 ** 2} MB or {MAX_ENTRIES:,} entries") from exc
    except (zipfile.BadZipFile, NotImplementedError, EOFError, OSError) as exc:
        raise ArchiveRefused("The archive is damaged") from exc


def _settle_index(store: ProjectStore) -> None:
    """A missing list of Auto runs is written now, not while the state is watched."""

    try:
        store._load_or_rebuild_auto_index()
    except StorageError as exc:
        raise ArchiveRefused(
            f"The current Auto runs cannot be read: {exc}. Clear and reset them first, which also keeps them "
            "in a zip") from exc


def _chat_notes(store: ProjectStore, session: SessionConfig) -> int:
    try:
        return len(chat_note_store(store, session.id).load().notes)
    except StorageError as exc:
        raise ArchiveRefused(
            f"The current chat notes of {session.name} cannot be read: {exc}. Clear and reset the agents first, which "
            "also keeps them in a zip") from exc


def preview(store: ProjectStore, name: str, level: str | None = None, *, servers: Mapping[str, ModelServer] = NO_SERVERS) -> Preview:
    info, handle = _open(store.root, name)
    with handle:
        level = level or info.level
        identity, digest = _identity(handle), _digest(handle)
        _archive, _entries, contents = _read(store, handle, info, level)
        if _identity(handle) != identity:
            raise ConflictError("The archive changed while it was read; preview it again")
        _settle_index(store)
        fingerprint = live_state(store, level)[0]
        current = tuple(store.list_sessions())
        try:
            access = tuple(permissions(contents, level, current))
            "".join(access).encode()  # half a character pair in the JSON cannot be shown
            refused = tuple(conflicts(store, contents, level, servers))
        except ValueError as exc:
            raise ArchiveRefused("The archive holds unreadable project settings") from exc
        now = Counts(
            len(store.auto_migration_status().readable_records), len(WorkflowRunStore(store).list()[0]),
            len(QuestionStore(store.root, 1).load().questions),
            len(NoteStore(store.root).load().notes),
            sum(_chat_notes(store, session) for session in current),
            len(current), sum(len(session.rounds) for session in current),
        )
        backup_level = _backup_level(store, contents.sessions, level)
        if live_state(store, level)[0] != fingerprint:  # the user would confirm numbers that are already old
            raise ConflictError("The project changed while it was read; preview it again")
        return Preview(
            info, level, contents, refused, current, backup_level,
            _token(digest, store.project.id, level, fingerprint), now, access, servers,
        )


def _extract(archive: zipfile.ZipFile, entries: list[zipfile.ZipInfo], links: dict[str, str], target: Path) -> None:
    target.mkdir(mode=0o700, parents=True)
    for entry in entries:
        if _is_link(entry):
            continue
        path = target.joinpath(*entry.filename.removesuffix("/").split("/"))
        if entry.filename.endswith("/"):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            continue
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        mode = (entry.external_attr >> 16) & 0o777 | 0o600
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
        with os.fdopen(descriptor, "wb") as output, archive.open(entry) as source:
            left = entry.file_size
            while chunk := source.read(_COPY):  # zipfile checks the CRC at the end
                left -= len(chunk)
                if left < 0:
                    raise ArchiveRefused("An entry is larger than the archive says")
                output.write(chunk)
        if left:
            raise ArchiveRefused("An entry is smaller than the archive says")
    made = {target.joinpath(*name.split("/")): link for name, link in links.items()}
    for path in made:  # every folder before any link, so none can be reached through one
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for path, link in made.items():
        os.symlink(link, path)


def _merge(store: ProjectStore, staged: ProjectStore, level: str) -> None:
    """Counters continue, native sessions go, and each level keeps what it does not replace."""

    current = {session.id: session for session in store.list_sessions()}
    archived = {session.id: session for session in staged.list_sessions()}
    for session in archived.values():
        now = current.get(session.id)
        rounds, next_note = issued(store, session.id)
        session.round_floor = max(session.round_floor, rounds, store.allocate_round(now.id) - 1 if now is not None else 0)
        if now is not None:
            if level == "history":
                for name in ("model", "effort", "role_instructions", "web_access", "writable_roots",
                             "create_missing_writable_roots", "code_execution", "code_grants", "code_hosts"):
                    setattr(session, name, getattr(now, name))
        session.cli_session_id = session.cli_session_channel = None
        session.status = "idle"
        staged.save_session(session, replace_recovery=True, grants=True)
        _merge_notes(chat_note_store(staged, session.id).store,
                     chat_note_store(store, now.id).load() if now is not None else NoteBook(next_id=next_note))
    if level == "history":
        for now in current.values():
            if now.id in archived:
                continue
            floor = store.allocate_round(now.id) - 1
            now.rounds, now.context_summary, now.context_observation = [], None, None
            now.cli_session_id = now.cli_session_channel = None
            now.context_baseline_round, now.round_floor, now.status = 0, floor, "idle"
            staged.create_session(now)
            _merge_notes(chat_note_store(staged, now.id).store, chat_note_store(store, now.id).load())
    _merge_notes(NoteStore(staged.root), NoteStore(store.root).load())
    questions, live_questions = QuestionStore(staged.root, 1 << 20), QuestionStore(store.root, 1 << 20).load()
    book = questions.load()
    book.next_id = max(book.next_id, live_questions.next_id)
    questions._save(book, replace_recovery=True)
    settle_restored(staged, store)
    index = staged._load_or_rebuild_auto_index()
    index["next_number"] = max(index["next_number"], store._load_or_rebuild_auto_index()["next_number"])
    atomic_write_json_recovery_pair(staged.auto_index_path, index)


def _merge_notes(target: NoteStore, live: NoteBook) -> None:
    book = target.load()
    book.next_id = max(book.next_id, live.next_id)
    book.stay_newer_than(live.revision)
    atomic_write_json_recovery_pair(target.history_path, book.to_dict())


def _merged_policy(live: dict[str, Any], archived: dict[str, Any]) -> CodingPolicy:
    policy, now = CodingPolicy.from_manifest(archived), CodingPolicy.from_manifest(live)
    policy.env, policy.docker = now.env, now.docker
    return policy


def _merged_manifest(store: ProjectStore, archived: dict[str, Any]) -> dict[str, Any]:
    """The archived settings under today's identity, environment and Docker records."""

    live = store._load_manifest()
    result = {key: value for key, value in archived.items() if key not in ("active_auto_run_id", "active_workflow_run_id")}
    result.update({key: live[key] for key in ("format", "id", "created_at", "name") if key in live})
    result["coding"] = _merged_policy(live, archived).to_dict()
    return result


def _staged(store: ProjectStore, folder: Path, archive: zipfile.ZipFile, entries: list[zipfile.ZipInfo],
            links: dict[str, str], contents: Contents, level: str) -> Path:
    """Unpack into `folder`, shaped like a project, with every check a start-up and a restore make."""

    root = folder / ".delibra"
    _extract(archive, entries, links, root)
    manifest = _merged_manifest(store, contents.manifest) if level == "full" else store._load_manifest()
    for leftover in _MANIFEST:
        (root / leftover).unlink(missing_ok=True)
    # The copy only: with this mark gone the staged runs get the start-up checks.
    atomic_write_json_recovery_pair(root / "manifest.json", {
        key: value for key, value in manifest.items()
        if key not in ("active_auto_run_id", "active_workflow_run_id", "build_runs_removed", "build_removal_issues")})
    staged = ProjectStore(Project(id=store.project.id, name=store.project.name, path=str(folder),
                                  created_at=store.project.created_at))
    staged.coding_policy()
    if staged.migrate_session_directories().issues or staged.migrate_auto_run_directories().issues:
        raise ArchiveRefused("The archive holds an agent or Auto run Delibra cannot read")
    found, shown = ([sorted((s.id, s.agent, s.name, _agent_permissions(s)) for s in sessions)]
                    for sessions in (staged.list_sessions(), contents.sessions))
    if found != shown:
        raise ArchiveRefused("The archive holds an agent or access the preview did not show")
    # The downloads list is not archived, so there is no transfer to drop.
    if remove_build_runs(staged, 1 << 20, reconcile_interrupted=True, drop_transfers=lambda *_: None).unresolved:
        raise ArchiveRefused("The archive holds a retired Build run Delibra cannot remove")
    _merge(store, staged, level)
    return root


def _save_current(store: ProjectStore, level: str, trial: Path) -> Path:
    """The before-restore archive, proven by staging it as its own restore would (AR-6). Only the
    agents' workspace files are left out of that: they are not records, and the zip is checked."""

    backup = write_archive(store.root, f"before-restore-{level}", reset_sources(store, level),
                           project_id=store.project.id, level=level)
    try:
        info, handle = _open(store.root, backup.name)
        with handle:
            archive, entries, contents = _read(store, handle, info, level)
            records = [entry for entry in entries if _workspace(tuple(entry.filename.rstrip("/").split("/"))) is None]
            _staged(store, trial, archive, records, {}, contents, level)
        shutil.rmtree(trial)
    except BaseException as exc:
        backup.unlink(missing_ok=True)
        if isinstance(exc, (StorageError, *_UNREADABLE)):
            raise ArchiveRefused(
                f"The current data could not be restored from its own archive: {exc}. Clear and reset it "
                "first, which also keeps it in a zip") from exc
        raise
    return backup


_UNREADABLE = (KeyError, TypeError, ValueError, RecursionError, zipfile.BadZipFile, EOFError, OSError)


def prepare(store: ProjectStore, name: str, level: str, token: str, *, accept_unknown: bool = False,
            servers: Mapping[str, ModelServer] = NO_SERVERS) -> Prepared:
    """Everything slow, off the event loop. Any failure leaves the live data untouched."""

    store.require_auto_inactive()
    if level == "full":
        store.require_settings_resettable()
    base = store.root / RESTORE_DIR
    recover(store.root)
    if os.path.lexists(base):
        raise StorageError(f"What an earlier restore left in .delibra/{RESTORE_DIR} could not be deleted; delete it first")
    info, handle = _open(store.root, name)
    try:
        with handle:
            _require_links(base)
            identity, digest = _identity(handle), _digest(handle)
            _settle_index(store)
            # Taken first, so that what is confirmed here is what the swap may replace, and nothing later.
            state = _state(store.root, level)
            fingerprint, live_bytes, live_entries = live_state(store, level)
            if token != _token(digest, store.project.id, level, fingerprint):
                raise ConflictError("The archive or the project changed since the preview; preview it again")
            archive, entries, contents = _read(store, handle, info, level)
            if not contents.project_known and not accept_unknown:
                raise ConflictError("This archive does not say which project it came from; confirm it first")
            found = conflicts(store, contents, level, servers)
            if found:
                raise ConflictError("; ".join(found))
            listed = {path.name for path in (store.session_dir(s.id) for s in store.list_all_sessions())}
            strays = sorted(child.name for child in store.sessions_root.iterdir() if child.name not in listed)
            if strays:
                raise ConflictError(f".delibra/sessions/{strays[0]} is not an agent; move it away first")
            # The cleanup accepts only these kinds, so anything else must not go in.
            odd = [name for name in _paths(level) if os.path.lexists(store.root / name) and not _expected(store.root / name)]
            if odd:
                raise ConflictError(f".delibra/{odd[0]} is not a file or folder Delibra made; move it away first")
            if live_entries > MAX_ENTRIES:
                raise ArchiveRefused("The current data is too large to save as a restorable archive")
            needed = contents.unpacked + 2 * live_bytes + DISK_HEADROOM  # the backup, and its records once more
            if shutil.disk_usage(store.root).free < needed:
                raise ArchiveRefused(f"Restoring needs {needed // 1024 ** 2} MB of free disk")
            staged_root = _staged(store, base / "new", archive, entries, contents.links, contents, level)
            if _identity(handle) != identity:
                raise ConflictError("The archive changed while it was read; preview it again")
        if _state(store.root, level) != state:
            raise ConflictError(CHANGED)  # again before and after the swap moves anything
        backup = _save_current(store, _backup_level(store, contents.sessions, level), base / TRIAL)
    except _UNREADABLE as exc:
        shutil.rmtree(base, ignore_errors=True)
        raise ArchiveRefused(f"The archive could not be read: {exc}") from exc
    except BaseException:
        shutil.rmtree(base, ignore_errors=True)
        raise
    try:
        remember(store, (session.id for session in store.list_sessions()))
        moves = [{"path": path, "had": os.path.lexists(store.root / path), "new": os.path.lexists(staged_root / path)}
                 for path in _paths(level)]
        (base / "old").mkdir(mode=0o700)
        _save_journal(base, level, moves, committed=False)
        _fsync_directory(store.root)
    except BaseException as exc:
        _discard(base, backup)
        if isinstance(exc, OSError):
            raise StorageError(f"The restore could not be prepared: {exc}") from exc
        raise
    return Prepared(store.root, level, moves, backup, list(contents.skipped_links), state)


def _require_links(base: Path) -> None:
    """The swap and its undo place each file with a hard link, which never replaces another file. A
    drive that has none, such as exFAT, must be found out before anything moves."""

    # Names that a cleanup knows, should this be stopped half way.
    one, other = (base / f".{JOURNAL}.{uuid4().hex}.tmp" for _ in range(2))
    base.mkdir(mode=0o700)
    one.touch(mode=0o600)
    try:
        os.link(one, other, follow_symlinks=False)
    except OSError as exc:
        raise ArchiveRefused(
            f"This project's drive cannot make hard links, which a restore needs ({exc.strerror}). Move the project "
            "to another drive, or stop Delibra and unzip the archive into .delibra/ yourself") from exc
    one.unlink()
    other.unlink()


def _remove(folder: Path) -> None:
    """Delete a folder with everything in it, also what is in read-only folders. Follows no link."""

    for parent, names, _files in os.walk(folder):
        for name in names:
            try:
                descriptor = os.open(Path(parent) / name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except OSError:  # a link, or a folder nobody can read: rmtree says so
                continue
            try:
                info = os.fstat(descriptor)
                if info.st_mode & 0o700 != 0o700 and info.st_uid == os.getuid():
                    os.fchmod(descriptor, stat.S_IMODE(info.st_mode) | 0o700)
            finally:
                os.close(descriptor)
    shutil.rmtree(folder)


def _discard(base: Path, backup: Path) -> None:
    """Nothing has moved: the preparation and its backup go, the journal first."""

    (base / JOURNAL).unlink(missing_ok=True)
    _fsync_directory(base)
    shutil.rmtree(base)
    backup.unlink(missing_ok=True)


def _paths(level: str) -> list[str]:
    """Everything a restore at this level moves, always listed, in this order."""

    return sorted(_TOP | (_MANIFEST if level == "full" else frozenset()))


def _save_journal(base: Path, level: str, moves: list[dict[str, Any]], *, committed: bool) -> None:
    atomic_write_json(base / JOURNAL, {
        "version": JOURNAL_VERSION, "level": level, "committed": committed, "moves": moves})


def swap(prepared: Prepared) -> None:
    """Renames only. Raises RecoveryRequired when a failure could not be undone."""

    root, base = prepared.root, prepared.root / RESTORE_DIR
    try:
        same = _state(root, prepared.level) == prepared.state
    except OSError:  # something went away while it was read
        same = False
    if not same:  # nothing has moved: only the preparation goes
        _discard(base, prepared.backup)
        raise ConflictError(CHANGED)
    try:
        for move in prepared.moves:
            path = move["path"]
            if move["had"]:
                os.rename(root / path, base / "old" / path)
            if move["new"]:
                _place(base / "new" / ".delibra" / path, root / path)
        _fsync_directory(root)
        # Checked on the moved data, so nothing can be written by its path in between (AR-11).
        if _state(base / "old", prepared.level).moved != prepared.state.moved or any(
                os.path.lexists(root / move["path"]) for move in prepared.moves if not move["new"]):
            raise ConflictError(CHANGED)
        _save_journal(base, prepared.level, prepared.moves, committed=True)
    except (OSError, StorageError) as exc:
        try:
            recover(root)
        except RecoveryRequired:
            raise
        except (OSError, StorageError) as failed:
            raise RecoveryRequired(f"An interrupted restore could not be undone ({failed})") from exc
        if isinstance(exc, ConflictError):
            prepared.backup.unlink(missing_ok=True)  # everything is live again, and newer than this
            raise
        raise StorageError(f"Nothing was restored: {exc}") from exc


def _place(source: Path, target: Path) -> None:
    """Move an item where nothing may be yet. A rename would silently replace a file there; it does
    not replace a folder that holds something (AR-11)."""

    try:
        if stat.S_ISDIR(source.lstat().st_mode):
            os.rename(source, target)
            return
        os.link(source, target, follow_symlinks=False)
    except OSError as exc:
        if exc.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR):
            raise ConflictError(CHANGED) from exc
        raise
    os.unlink(source)


def finish(prepared: Prepared) -> None:
    """Raises RecoveryRequired when the result is not what the journal says; any other error
    means only that leftovers remain for the next start."""

    recover(prepared.root)


def _is_folder(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()


def _is_file(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()


def _expected(path: Path) -> bool:
    """Whether an item of the project's data is of the kind Delibra makes under that name."""

    return _is_folder(path) if path.name in _TOP_FOLDERS else _is_file(path)


def _same(one: Path, other: Path) -> bool:
    """Two names of one file: _place was stopped between the new name and removing the old."""

    first, second = one.lstat(), other.lstat()
    return stat.S_ISREG(first.st_mode) and (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def _load_journal(path: Path) -> dict[str, Any] | None:
    """The whole journal checked, or None when there is none. Nothing in it is trusted before."""

    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > JOURNAL_MAX_BYTES:
            raise ValueError("not a journal")
        data = json.loads(handle.read(JOURNAL_MAX_BYTES + 1))
    if (not isinstance(data, dict) or set(data) != {"version", "level", "committed", "moves"} or type(data["version"]) is not int
            or data["version"] != JOURNAL_VERSION or data["level"] not in CLEAR_SCOPES
            or type(data["committed"]) is not bool or not isinstance(data["moves"], list)):
        raise ValueError("not a journal")
    for move in data["moves"]:
        if (not isinstance(move, dict) or set(move) != {"path", "had", "new"}
                or type(move["had"]) is not bool or type(move["new"]) is not bool):
            raise ValueError("not a journal")
    # All of them: a missing move would let the cleanup delete what it does not mention.
    if [move["path"] for move in data["moves"]] != _paths(data["level"]):
        raise ValueError("not a journal")
    return data


def _holds_files(path: Path) -> bool:
    if not _is_folder(path):
        return True
    return any(files or any((Path(folder) / name).is_symlink() for name in directories)
               for folder, directories, files in os.walk(path))


def _names(path: Path) -> set[str]:
    return set(os.listdir(path)) if _is_folder(path) else set()


# The journal, its recovery copy and the temporary names atomic_write_json gives them.
_JOURNAL_FILES = re.compile(rf"{re.escape(JOURNAL)}(\.bak)?|\.{re.escape(JOURNAL)}\.([0-9a-f]{{32}}|bak)\.tmp")
_FOLDERS = frozenset({"new", "old", DONE, TRIAL})
# A record the staging was writing when it was stopped.
_HALF_WRITTEN = re.compile(rf"\.({'|'.join(re.escape(name) for name in sorted((_TOP | _MANIFEST) - _TOP_FOLDERS))})\.([0-9a-f]{{32}}|bak)\.tmp")


def _check_only_ours(base: Path) -> None:
    """The folder is deleted whole in the end, so it may hold only what a restore puts there."""

    strays = [base / name for name in _names(base) if not (
        _is_folder(base / name) if name in _FOLDERS else _JOURNAL_FILES.fullmatch(name) and _is_file(base / name))]
    for staged in (base / "new", base / TRIAL):
        strays += [staged / name for name in _names(staged) if name != ".delibra" or not _is_folder(staged / name)]
    for held in (base / "new" / ".delibra", base / TRIAL / ".delibra", base / "old", base / DONE):
        strays += [held / name for name in _names(held) if not (
            _expected(held / name) if name in _TOP | _MANIFEST
            else held.name == ".delibra" and _HALF_WRITTEN.fullmatch(name) and _is_file(held / name))]
    if strays:
        raise RecoveryRequired("An interrupted restore holds something Delibra did not put there "
                               f"(.delibra/{min(strays).relative_to(base.parent).as_posix()})")


def _check_restored(root: Path, base: Path, moves: list[dict[str, Any]]) -> None:
    """Before anything of a committed restore is deleted: old/ holds all of the replaced data and
    nothing else, every restored item is in place, and new/ has only the staged manifest left."""

    staged = _names(base / "new" / ".delibra")
    if (staged - _MANIFEST or not _is_folder(base / "old")
            or _names(base / "old") != {move["path"] for move in moves if move["had"]}
            or any(move["new"] and (move["path"] in staged or not os.path.lexists(root / move["path"])) for move in moves)):
        raise RecoveryRequired("A finished restore is not as Delibra left it")


def _undo_steps(root: Path, base: Path, moves: list[dict[str, Any]]) -> list[tuple[str, Path, Path]]:
    """What puts the live data back, worked out completely before anything moves."""

    if not _is_folder(base / "old") or not _is_folder(base / "new") or not _is_folder(base / "new" / ".delibra"):
        raise RecoveryRequired("The folders of an interrupted restore are not as Delibra left them")
    if _names(base / "old") - {move["path"] for move in moves}:
        raise RecoveryRequired("An interrupted restore holds a copy its journal does not list")
    steps: list[tuple[str, Path, Path]] = []
    for move in reversed(moves):
        name = move["path"]
        live, old, new = root / name, base / "old" / name, base / "new" / ".delibra" / name
        has_live, has_old, has_new = (os.path.lexists(path) for path in (live, old, new))
        if has_live and has_old and _same(live, old):  # stopped while this was moved back
            steps.append(("drop", old, old))
            continue
        if has_live and has_new and _same(live, new):
            steps.append(("drop", live, live))
            has_live = False
        swapped_in = has_live and move["new"] and not has_new
        if move["had"] and not has_old:
            if not has_live or swapped_in:
                raise RecoveryRequired(f"The earlier copy of .delibra/{name} is missing after an interrupted restore")
            continue  # never moved out, or already moved back
        if has_old and not move["had"]:
            raise RecoveryRequired(f"An interrupted restore left an unexpected copy of .delibra/{name}")
        if swapped_in:
            steps.append(("move", live, new))
        elif move["had"] and has_live:
            if _holds_files(live):
                raise RecoveryRequired(f".delibra/{name} changed during a restore")
            steps.append(("empty", live, live))  # a reader recreated it; the real one is in old/
        if move["had"]:
            steps.append(("move", old, live))
    return steps


def recover(root: Path) -> None:
    """Repeatable: undo an uncommitted swap, or clean up a committed one. Raises
    RecoveryRequired, with nothing moved or deleted, when what it finds does not fit."""

    base = root / RESTORE_DIR
    if not os.path.lexists(base):
        return
    if not _is_folder(root) or not _is_folder(base):
        raise RecoveryRequired(f".delibra/{RESTORE_DIR} is not a folder of yours")
    journal = base / JOURNAL
    try:
        data = _load_journal(journal)
    except (OSError, ValueError, RecursionError) as exc:
        raise RecoveryRequired("The journal of an interrupted restore cannot be read") from exc
    _check_only_ours(base)
    if data is None:
        if _is_folder(base / "old") and any((base / "old").iterdir()):
            raise RecoveryRequired("An interrupted restore left earlier data without its journal")
    elif data["committed"]:
        # Checked once, while old/ is whole. After the rename a partial cleanup goes on without
        # the check, also when the project has changed since.
        if os.path.lexists(base / DONE):
            if os.path.lexists(base / "old"):
                raise RecoveryRequired("A finished restore is not as Delibra left it")
        else:
            _check_restored(root, base, data["moves"])
            try:
                os.rename(base / "old", base / DONE)
                _fsync_directory(base)
            except (OSError, StorageError) as exc:
                raise RecoveryRequired(f"A finished restore could not be cleaned up ({exc})") from exc
        if os.path.lexists(base / "new"):
            _remove(base / "new")
        journal.unlink()  # before DONE goes, or the check would run again without it
        _fsync_directory(base)
    else:
        for action, source, target in _undo_steps(root, base, data["moves"]):
            if action == "drop":
                os.unlink(source)
                continue
            if action == "move":
                _place(source, target)
                continue
            for folder, _directories, _files in os.walk(source, topdown=False):
                os.rmdir(folder)
        _fsync_directory(root)
        journal.unlink()  # old/ is empty again: what is left is only scratch
        _fsync_directory(base)
    try:
        _remove(base)
    except OSError:
        # Everything is in place and the journal is gone, so this is only disk space.
        LOGGER.warning("What a restore left in %s could not be deleted", base, exc_info=True)
