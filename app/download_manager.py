"""Orchestrates Delibra downloads: spool harvest, checks, approval, queue, events."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterable, Awaitable, Callable, Coroutine, Iterable, Iterator
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
import logging
import os
import hashlib
import itertools
import json
import re
from pathlib import Path
import shutil
import tempfile
from typing import Any, Literal, TypeVar
import unicodedata

from watchfiles import awatch

from app import converter_env
from app.coding import CodingPolicy, DownloadPolicy
from app.config import (
    Settings,
    longest_conversion_seconds,
    read_converter_device,
    read_converter_memory_limit_bytes,
)
from app.conversion_queue import ConversionCancelled, ConversionQueue, JobKey, JobView, QueueJob
from app.converter_models import ready_models_dir
from app.doc_convert import ConvertResult, convert_file, stage_source
from app import browser_env
from app.browser_fetch import BrowserResult, browse
from app.download_fetch import CHUNK, FILE_MAX_BYTES, FetchError, Fetcher, FetchResult, remove_saved, save_chunks
from app.download_model_check import (
    BATCH_MAX, BATCH_WINDOW_SECONDS, CheckError, run_model_check,
)
from app.convert_store import PASSWORD_REASONS, ConversionRecord, ConversionStore, render_convert_status
from app.download_rules import (
    CONVERT_DIR, CONVERT_REQUEST_MAX_BYTES, CONVERT_SPOOL, DOWNLOAD_SPOOL, DOWNLOADS_DIR, REQUEST_FILE_MAX_BYTES,
    STATUS_NAME, TURN_MAX_CONVERSIONS, TURN_MAX_REQUESTS, RequestError, convert_prompt, converted_output,
    ProposedDownload, TypeCheck, downloads_prompt, parse_convert_request, parse_request, refused_extension,
    safe_host, sanitize_filename, url_flags, url_host,
)
from app.events import EventHub
from app.notices import Notices, never_raises
from app import page_capture, page_text
from app.health import probe_build_version
from app.platform_support import admission_needed, research_admission
from app.download_store import (
    DownloadRecord, DownloadStore, render_index, render_status,
    write_project_file, write_turn_status,
)
from app.prompts import BUILT_IN, PromptError, Prompts
from app.providers import traits
from app.questions import (
    OutboxError, clear_spool, open_spool, prepare_spool, read_spool_file, remove_spool_entry, scan_spool,
)
from app.storage import ProjectStore, RegistryStore, StorageError, open_project_file
from app.models import Project
from app.platform_support import converter_host_ready

LOGGER = logging.getLogger(__name__)
PROJECT_CONCURRENCY = 4
HOST_CONCURRENCY = 2
# Turn end waits this long for the turn's model checks (one batch window
# plus one CLI timeout, with slack), then refuses what is left (B4).
SETTLE_SECONDS = 75
# A broken store must not fail the build turn: it becomes the turn's warning
# (and Auto turns commits off on its own, plan review B5).
UNREADABLE_WARNING = "download records are unreadable; download requests were not read"
NOT_CONVERTIBLE = "not a convertible project file"
CANCELLED = "cancelled by the user"
UNEXPECTED = "unexpected error"
SWITCHED_OFF = "it is switched off, or the project's settings cannot be read"
CAPTURE_STOPPED = "The full page was not captured: Delibra stopped before it was finished"
REUSED = "reused"
# A Cancel waits this long for the record to say so; the panel's stream shows a later end.
CANCEL_WAIT_SECONDS = 10
BROWSER_STATUSES = frozenset({403, 503})  # not 401 (a login), 404 or 429 (asked for fewer requests)
# MCP step 2 (S2-2): request files an agent writes on a tools turn are named, never read.
STRAY_NAMES = 3
STRAY_NAME_CHARS = 64
STRAY = "{kind} request files were ignored: this turn used Delibra's tools ({names})"
T = TypeVar("T")


def clear_request_spools(temp_root: Path) -> None:
    """A tools turn starts with neither request spool nor an earlier status file (R14:
    both kinds whatever is enabled, so a stale file is never reported). Never raises."""

    for directory, spool in ((DOWNLOADS_DIR, DOWNLOAD_SPOOL), (CONVERT_DIR, CONVERT_SPOOL)):
        try:
            clear_spool(temp_root, directory, spool, extra_names=(STATUS_NAME,))
        except Exception:
            LOGGER.warning("could not clear the %s spool", directory, exc_info=True)


def remove_earlier_requests(temp_root: Path) -> None:
    """Before a preparation: no request or status file of an earlier turn, whatever is enabled now.
    Raises when one could not be removed, because it may list what the other agents looked for.
    Makes no folder that was not there."""

    for directory, spool in ((DOWNLOADS_DIR, DOWNLOAD_SPOOL), (CONVERT_DIR, CONVERT_SPOOL)):
        try:
            try:
                os.lstat(temp_root / directory)
            except FileNotFoundError:
                continue  # any other error does not say that there is none
            clear_spool(temp_root, directory, spool, extra_names=(STATUS_NAME,))
        except (OSError, OutboxError) as exc:
            raise StorageError(f"The {directory} folder of an earlier turn could not be cleared: {exc}") from exc


def stray_request_warnings(temp_root: Path) -> list[str]:
    """S2-2: one warning per kind naming request files written on a tools turn."""

    return stray_file_warnings((("download", temp_root / DOWNLOADS_DIR / DOWNLOAD_SPOOL),
                                ("convert", temp_root / CONVERT_DIR / CONVERT_SPOOL)))


def stray_file_warnings(spools: Iterable[tuple[str, Path]]) -> list[str]:
    warnings: list[str] = []
    for kind, spool in spools:
        names = _first_names(spool, STRAY_NAMES + 1)
        if names:
            shown = ", ".join(names[:STRAY_NAMES]) + (", …" if len(names) > STRAY_NAMES else "")
            warnings.append(STRAY.format(kind=kind, names=shown))
    return warnings


def _first_names(spool: Path, limit: int) -> list[str]:
    """At most `limit` entry names, read without following links (at the spool or its parent,
    review round 1) or sorting the whole directory (round 3, F18); each safe to store and render."""

    try:
        descriptor = open_spool(spool)
    except (OSError, OutboxError):
        return []  # absent, or not a real directory: no request file was written there
    names: list[str] = []
    try:
        with os.scandir(descriptor) as items:
            for item in itertools.islice(items, limit):
                names.append(display_name(item.name))
    except OSError:
        pass  # keep the names read so far
    finally:
        os.close(descriptor)
    return names


def display_name(name: str) -> str:
    """A file name as text any page can show: undecodable bytes as \\xNN, control and
    other non-printing characters as ?, at most STRAY_NAME_CHARS characters."""

    text = os.fsencode(name).decode("utf-8", "backslashreplace")
    return "".join("?" if unicodedata.category(char)[0] == "C" else char for char in text)[:STRAY_NAME_CHARS]


def turn_spool_notes(
    temp_root: Path, policy: DownloadPolicy, *, agent: str, code_execution: bool = False,
    prompts: Prompts = BUILT_IN, channel: str = "files",
) -> tuple[str, ...]:
    """Prepare this turn's workspace spools and describe how the agent can read their status.

    A tools turn (`channel="mcp"`, MCP step 2) gets no spool: both are cleared whatever is
    enabled (R14), and the notes name Delibra's tools instead of the request files.
    """

    shell = code_execution or traits(agent).research_shell
    tool = channel == "mcp"
    if tool:
        clear_request_spools(temp_root)
    notes: list[str] = []
    if policy.enabled:
        directory = temp_root / DOWNLOADS_DIR
        if not tool:
            prepare_spool(temp_root, DOWNLOADS_DIR, DOWNLOAD_SPOOL, extra_names=(STATUS_NAME,))
        notes.append(downloads_prompt(directory / STATUS_NAME, directory / DOWNLOAD_SPOOL,
                                      manual=policy.approval == "manual", shell=shell, prompts=prompts,
                                      tool=tool))
    if policy.convert:
        selected = converter_env.current_state().selected
        directory = temp_root / CONVERT_DIR
        if not tool:
            prepare_spool(temp_root, CONVERT_DIR, CONVERT_SPOOL, extra_names=(STATUS_NAME,))
        notes.append(convert_prompt(directory / STATUS_NAME, directory / CONVERT_SPOOL,
                                    f"{policy.folder}/converted", shell=shell, prompts=prompts,
                                    formats=selected.formats if selected else None, tool=tool))
    return tuple(notes)


def _reused_reason(earlier: str | None) -> str:
    """"reused", keeping the earlier conversion's warning ("structure lost …", "no text
    found …"): it lives only in the record's reason (U3 A2.2, Codex review #5)."""

    if earlier is None or earlier.startswith(REUSED):
        return earlier or REUSED  # a reuse of a reuse already says it
    return f"{REUSED}; {earlier}"


@dataclass(frozen=True)
class _Conversion:
    """What staging and converting one file gave: a refusal, a reuse, or a result."""

    refusal: str | None = None
    sha256: str | None = None
    reused: ConversionRecord | None = None  # the earlier conversion whose Markdown is reused
    result: ConvertResult = field(default_factory=lambda: ConvertResult("failed", "not converted"))


@dataclass(frozen=True)
class Unlock:
    project: Project
    root: Path
    record: ConversionRecord | DownloadRecord
    folder: str
    destination: str
    digest: str
    selected: converter_env.Selected
    revision: str
    file_version: tuple[int, ...] | None = None


def _file_version(root: Path, path: str) -> tuple[int, ...]:
    # Check continuity of the no-follow source across the async copy and both worker steps.
    fd = open_project_file(root, path)
    try:
        info = os.fstat(fd)
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    finally:
        os.close(fd)


def pdf_capable(selected: converter_env.Selected | None) -> bool:
    return selected is not None and (selected.formats is None or "pdf" in selected.formats)


def unlock_target(project: Project, record: ConversionRecord | DownloadRecord | None, folder: str,
                  selected: converter_env.Selected | None) -> Unlock | None:
    if not pdf_capable(selected) or not record or not record.path:
        return None
    if isinstance(record, ConversionRecord):
        if record.state != "failed" or record.reason not in PASSWORD_REASONS:
            return None
        digest = record.source_sha256
        destination = converted_output(folder, record.path)
    else:
        if (record.state != "downloaded" or record.convert_state != "failed"
                or record.convert_reason not in PASSWORD_REASONS):
            return None
        digest = record.convert_source_sha256
        destination = record.path + ".md"
    if not digest or not re.fullmatch("[0-9a-f]{64}", digest):
        return None
    root = Path(project.path).resolve()
    fields = (project.id, str(root), record.id, record.updated_at, record.path, destination,
              selected.python, selected.formats, digest)
    revision = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
    return Unlock(project, root, record, folder, destination, digest, selected, revision)


@dataclass(eq=False)
class DownloadTurn:
    project_id: str
    project_root: Path
    store_root: Path
    temp_dir: Path
    auto_run: int
    cycle: int | None
    round_n: int
    agent: str
    agent_name: str
    session_id: str
    policy: DownloadPolicy
    ids: list[str] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)  # id -> this turn's request file
    warnings: list[str] = field(default_factory=list)
    unparsable: dict[str, tuple[int, int]] = field(default_factory=dict)
    checks: list[asyncio.Task[None]] = field(default_factory=list)
    watch: tuple[asyncio.Event, asyncio.Task[None]] | None = None
    convert: bool = False  # the turn has a convert spool (design Part B)
    convert_files: dict[str, str] = field(default_factory=dict)  # id -> this turn's request file
    convert_unparsable: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Read on each model check, so a prompt edit applies from the next check (design).
    prompts_loader: Callable[[], Prompts] = field(default=lambda: BUILT_IN)
    # MCP step 2: "mcp" turns take requests through Delibra's tools; no spool is read.
    channel: Literal["files", "mcp"] = "files"
    # A preparation turn is independent: its status files list only its own requests (WP3).
    own_only: bool = False

    @property
    def spool(self) -> Path:
        return self.temp_dir / DOWNLOADS_DIR / DOWNLOAD_SPOOL

    @property
    def convert_spool(self) -> Path:
        return self.temp_dir / CONVERT_DIR / CONVERT_SPOOL


class _RunBudget:
    def __init__(self, store: DownloadStore, budget_key: str, rid: str, lock: asyncio.Lock) -> None:
        self.store, self.budget_key, self.rid, self.lock = store, budget_key, rid, lock
        # Held for bytes that came from the network, which stay charged whatever is kept of them.
        # None until Delibra begins to save files of its own (a captured page, a text).
        self.received: int | None = None

    def measure_received(self) -> int:
        """Once: after a failure, what could not be given back yet must not count as received."""

        if self.received is None:
            self.received = self.store.held(self.rid)
        return self.received

    async def reserve(self, amount: int) -> int:
        async with self.lock:
            return self.store.reserve(self.budget_key, amount, self.rid)

    async def release(self, amount: int) -> None:
        async with self.lock:
            self.store.release(self.budget_key, amount, self.rid)

    async def give_back(self, received: int) -> None:
        """Make room again for what comes next: hold only `received` bytes. The last write settles
        the charge whether this could be saved or not."""

        try:
            async with self.lock:
                self.store.release(self.budget_key, self.store.held(self.rid) - received, self.rid)
        except (OSError, StorageError):
            LOGGER.warning("the bytes of %s could not be given back yet", self.rid, exc_info=True)


class _UploadBudget(_RunBudget):
    """An upload that saved nothing costs nothing: its bytes came from the user's machine."""

    kept = 0

    async def reserve(self, amount: int) -> int:
        granted = await super().reserve(amount)
        self.kept += granted
        return granted

    async def release(self, amount: int) -> None:
        self.kept -= amount
        await super().release(amount)


class DownloadManager:
    def __init__(self, settings: Settings, provider_commands: dict[str, str], *,
                 fetcher: Fetcher | None = None,
                 model_check: Callable[..., Awaitable[dict[str, tuple[str, str]]]] | None = None,
                 converter: Callable[..., Awaitable[ConvertResult]] | None = None,
                 events: EventHub | None = None, browse: Callable[..., Awaitable[object]] = browse) -> None:
        self.settings = settings
        self.browse = browse
        self._browser_slot = asyncio.Semaphore(1)  # one page at a time across Delibra (B2)
        self._text_slot = asyncio.Semaphore(1)  # one page's text at a time: a 20 MB page can use 0.5 GB
        self._adding: set[JobKey] = set()  # records a user's file is being added to
        # The page channel (`GET /events`) this manager wakes on every change.
        self.events = events or EventHub()
        self.notices: Notices | None = None  # what the user is told about, set by the app
        # Whether the user stopped the run, task or reply that asked for a download, set by the app.
        self.stopped_by_user: Callable[[str], Callable[[DownloadRecord], bool]] = lambda _project_id: (
            lambda _record: False)
        self.commands = dict(provider_commands)
        self.fetcher = fetcher or Fetcher()
        self.model_check = model_check or run_model_check
        self.converter = converter or convert_file
        # Taken around saving converted Markdown, which replaces a file: main.py sets the workflow
        # pool's gate, so a save waits for another workflow agent's writing turn (R7).
        self.saving: Callable[[str, str, str], AbstractAsyncContextManager[None]] = lambda *_target: nullcontext()
        # One conversion at a time per server: Docling can use several GB (design).
        self._convert_slot = asyncio.Semaphore(1)
        # Positions change in every project when one conversion ends: tell them all.
        self._queue = ConversionQueue(self._convert_slot, on_change=self._publish_all)
        self._turns: dict[tuple[str, str], DownloadTurn] = {}
        self._budget_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._project_slots: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(PROJECT_CONCURRENCY))
        self._host_slots: dict[tuple[str, str], asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(HOST_CONCURRENCY))
        self._tasks: set[asyncio.Task[None]] = set()
        self._closing = False
        self._revisions: dict[str, int] = defaultdict(int)
        self._pending: dict[DownloadTurn, list[str]] = {}

    # ----- events
    def _publish(self, project_id: str) -> None:
        self._revisions[project_id] += 1
        try:
            self.events.publish("transfers", project_id)
        except Exception:  # a page event never fails a saved request (MCP step 2, R13)
            LOGGER.warning("could not publish a downloads change", exc_info=True)

    def publish(self, project_id: str) -> None:
        """Wake the project's pages for a change the channel also carries (access requests)."""

        self._publish(project_id)

    @never_raises
    def _failed(self, project_id: str, noun: str, rid: str) -> None:
        """Call it once a failure is saved. What a shutdown cut is no failure."""

        if self.notices is not None and not self._closing:
            self.notices.batch("failed", project_id, noun, rid, one="failed", many="failed")

    @never_raises
    def _awaiting(self, project_id: str, store: DownloadStore, rid: str) -> None:
        if self.notices is not None:
            self.notices.batch(
                "input", project_id, "download", rid, one="waits for your approval",
                many="Several downloads wait for your approval",
                waiting=partial(self._still_awaiting, project_id, store))

    def _still_awaiting(self, project_id: str, store: DownloadStore, ids: set[str]) -> set[str]:
        """Without those of work the user stopped. Asked when the notice goes out, so that no way of
        stopping has to say it, and once per turn, however many downloads it asked for."""

        turns: dict[tuple[int | None, str, int | None], list[DownloadRecord]] = {}
        for item in store.load().requests:
            if item.id in ids and item.state == "awaiting":
                turns.setdefault((item.auto_run, item.agent, item.round_n), []).append(item)
        try:
            stopped = self.stopped_by_user(project_id) if turns else None
            return {item.id for items in turns.values() if not stopped(items[0]) for item in items}
        except Exception:
            LOGGER.warning("whether downloads are still wanted could not be read", exc_info=True)
            return {item.id for items in turns.values() for item in items}

    def _publish_all(self) -> None:
        # Every project's pages: a finished conversion moves every queue position. Also the
        # conversion queue's change callback: it must never raise half-way (R13, round 2 F9).
        try:
            self.events.publish("transfers")
        except Exception:
            LOGGER.warning("could not publish a conversion queue change", exc_info=True)

    def revision(self, project_id: str) -> int:
        return self._revisions[project_id]

    # ----- rendering
    def _refresh(self, project_id: str, project_root: Path, store: DownloadStore,
                 record: DownloadRecord | None = None) -> None:
        turns = [turn for (turn_project, _session), turn in self._turns.items() if turn_project == project_id]
        try:
            records = store.load().requests
        except StorageError:
            LOGGER.warning("download records under %s are unreadable", store.root, exc_info=True)
            for turn in turns:
                turn.warnings.append(UNREADABLE_WARNING)
            self._publish(project_id)
            return
        for turn in turns:
            if not turn.policy.enabled:
                continue  # a convert-only turn has no download status file
            if record is not None and not self._turn_owns(turn, record):
                continue
            try:
                write_turn_status(turn.temp_dir, render_status(
                    [r for r in records if self._turn_owns(turn, r)], turn.files))
            except Exception:  # a display failure only warns (R13 round 2)
                LOGGER.warning("download status could not be written", exc_info=True)
                turn.warnings.append("download status could not be written")
        if record is not None and record.state == "downloaded":
            try:
                write_project_file(project_root, record.folder, "index.md", render_index(
                    [r for r in records if r.folder == record.folder]))
            except (OSError, StorageError):
                LOGGER.warning("could not write the download index", exc_info=True)
        self._publish(project_id)

    @staticmethod
    def _turn_owns(turn: DownloadTurn, record: DownloadRecord | ConversionRecord) -> bool:
        """Auto turns list their run's records, a preparation turn only its own; a chat turn lists
        its agent's chat records."""

        if isinstance(record, ConversionRecord) and record.manual:
            return False
        if turn.own_only and (record.agent, record.round_n) != (turn.session_id, turn.round_n):
            return False
        if turn.auto_run:
            return record.auto_run == turn.auto_run
        return not record.auto_run and record.agent == turn.session_id

    # ----- turn lifecycle
    def begin_turn(self, turn: DownloadTurn) -> None:
        self._turns[(turn.project_id, turn.session_id)] = turn
        self._refresh(turn.project_id, turn.project_root, DownloadStore(turn.store_root))
        if turn.convert:
            self._write_convert_status(turn)  # R14: before launch, whatever the channel
        if turn.channel == "files":
            stop = asyncio.Event()
            turn.watch = (stop, asyncio.create_task(self._watch(turn, stop)))

    async def _watch(self, turn: DownloadTurn, stop: asyncio.Event) -> None:
        try:
            self.harvest(turn, final=False)
            paths = [
                *([turn.spool] if turn.policy.enabled else []),
                *([turn.convert_spool] if turn.convert else []),
            ]
            async for _changes in awatch(*paths, stop_event=stop, step=50, recursive=False, watch_filter=None):
                self.harvest(turn, final=False)
        except Exception:
            LOGGER.warning("download spool watch failed for %s", turn.spool, exc_info=True)
            turn.warnings.append("live downloads unavailable; requests are read at turn end")

    async def stop_watch(self, turn: DownloadTurn) -> None:
        if turn.watch is not None:
            stop, task = turn.watch
            stop.set(); task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            turn.watch = None

    def end_turn(self, turn: DownloadTurn) -> None:
        key = (turn.project_id, turn.session_id)
        if self._turns.get(key) is turn:
            del self._turns[key]

    def harvest(self, turn: DownloadTurn, *, final: bool) -> None:
        if turn.channel == "mcp":
            if final:
                turn.warnings.extend(stray_request_warnings(turn.temp_dir))
            return
        if turn.policy.enabled:
            self._harvest_downloads(turn, final=final)
        if turn.convert:
            self._harvest_conversions(turn, final=final)

    def _spool_requests(
        self, turn: DownloadTurn, spool: Path, *, kind: str, limit: int,
        parse: Callable[[bytes], T], unparsable: dict[str, tuple[int, int]], final: bool,
    ) -> Iterator[tuple[str, T]]:
        """Each complete request file in `spool`, parsed and removed. Half-written files
        wait for a later pass; refused ones become turn warnings."""

        try:
            entries = scan_spool(spool)
        except (OutboxError, OSError):
            turn.warnings.append(f"{kind} requests unreadable: the spool is not a real directory")
            return
        for entry in entries:
            if not entry.valid:
                if final:
                    self._remove(spool, entry.name)
                continue
            if unparsable.get(entry.name) == entry.signature and not final:
                continue
            try:
                data = read_spool_file(spool, entry.name, limit=limit)
            except (OutboxError, OSError):
                continue
            if data is None:
                continue
            try:
                value = parse(data)
            except RequestError as exc:
                if len(data) <= limit and not final:
                    unparsable[entry.name] = entry.signature  # maybe half-written
                    continue
                turn.warnings.append(f"{kind} request {entry.name} refused: {exc}")
                self._remove(spool, entry.name)
                continue
            self._remove(spool, entry.name)
            yield entry.name, value

    def _harvest_downloads(self, turn: DownloadTurn, *, final: bool) -> None:
        store = DownloadStore(turn.store_root)
        try:
            store.load()
        except StorageError:
            turn.warnings.append(UNREADABLE_WARNING)  # requests stay in the spool
            return
        for name, proposal in self._spool_requests(
            turn, turn.spool, kind="download", limit=REQUEST_FILE_MAX_BYTES, parse=parse_request,
            unparsable=turn.unparsable, final=final,
        ):
            if len(turn.ids) >= TURN_MAX_REQUESTS:
                turn.warnings.append(f"download request {name} refused: over {TURN_MAX_REQUESTS} this turn")
                continue
            try:
                self.accept_download(turn, proposal, request=name)
            except StorageError:
                LOGGER.warning("download request %s could not be recorded", name, exc_info=True)
                turn.warnings.append(f"download request {name} was not recorded: {UNREADABLE_WARNING}")
                return

    def accept_download(self, turn: DownloadTurn, proposal: ProposedDownload, *, request: str) -> DownloadRecord:
        """Record one download request for the turn and take its first step (file or tool).

        The saved record is the acceptance (MCP step 2, R13): a later failure marks it failed
        and never adds a second one. Raises StorageError only when nothing was saved.
        """

        store = DownloadStore(turn.store_root)
        record = store.add(
            proposal.url, purpose=proposal.purpose, filename=proposal.filename,
            flags=url_flags(proposal.url), auto_run=turn.auto_run, cycle=turn.cycle,
            round_n=turn.round_n, agent=turn.agent, agent_name=turn.agent_name,
            folder=turn.policy.folder, convert=turn.policy.convert,
        )
        turn.ids.append(record.id)
        turn.files[record.id] = request
        try:
            if record.state == "checking":
                if turn.policy.model_check:
                    self._queue_check(turn, record.id)
                else:
                    record = self._after_checks(turn.project_id, turn.project_root, store, record.id, turn.policy)
                    if record.state == "failed":
                        turn.warnings.append(f"download request {record.id} could not be queued")
        except Exception:
            LOGGER.exception("download request %s could not be queued", record.id)
            record = self._mark_failed(turn, record, "download", store.update,
                                       lambda: store.get(record.id))
        try:
            self._refresh(turn.project_id, turn.project_root, store, record)
        except Exception:  # never raises after the save (R13)
            LOGGER.warning("download request %s saved; its status did not update", record.id, exc_info=True)
        return record

    def _mark_failed(self, turn: DownloadTurn, record: T, kind: str,
                     update: Callable[..., T], stored: Callable[[], T]) -> T:
        """R13: fail a saved record whose next step failed. If that write fails too, report
        the state actually stored (round 3, F4: a step may have saved "queued" first)."""

        rid = record.id  # type: ignore[attr-defined]
        try:
            failed = update(rid, state="failed", reason=UNEXPECTED)
        except Exception:
            LOGGER.exception("request %s could not be marked failed", rid)
            turn.warnings.append(f"{kind} request {rid} could not be queued, and could not be marked failed")
            try:
                return stored()
            except Exception:
                return record  # unreadable: the last state this call saw saved
        turn.warnings.append(f"{kind} request {rid} could not be queued")
        self._failed(turn.project_id, kind, rid)
        return failed

    def _remove(self, spool: Path, name: str) -> None:
        try:
            remove_spool_entry(spool, name)
        except (OutboxError, OSError):
            LOGGER.warning("could not remove request file %s", name, exc_info=True)

    def _start(self, coroutine: Coroutine[Any, Any, None]) -> bool:
        return self._track(coroutine) is not None

    def _track(self, coroutine: Coroutine[Any, Any, None]) -> asyncio.Task | None:
        """Track a background task; none starts once shutdown began (review round 1:
        a chat reply finalised after the last shutdown step). What was recorded is
        failed by the next start's recovery."""

        if self._closing:
            coroutine.close()
            return None
        try:
            task = asyncio.create_task(coroutine)
        except BaseException:
            coroutine.close()
            raise
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ----- conversion requests (design Part B)
    def _harvest_conversions(self, turn: DownloadTurn, *, final: bool) -> None:
        conversions = ConversionStore(turn.store_root)
        added = False
        for name, path in self._spool_requests(
            turn, turn.convert_spool, kind="convert", limit=CONVERT_REQUEST_MAX_BYTES,
            parse=parse_convert_request, unparsable=turn.convert_unparsable, final=final,
        ):
            if len(turn.convert_files) >= TURN_MAX_CONVERSIONS:
                turn.warnings.append(f"convert request {name} refused: over {TURN_MAX_CONVERSIONS} this turn")
                continue
            try:
                self.accept_conversion(turn, path, request=name, status=False)
            except StorageError:
                LOGGER.warning("convert request %s could not be recorded", name, exc_info=True)
                turn.warnings.append(f"convert request {name} was not recorded: records unreadable")
                return
            added = True
        self._write_convert_status(turn)
        if added:
            self._publish(turn.project_id)

    def accept_conversion(self, turn: DownloadTurn, path: str, *, request: str,
                          status: bool = True) -> ConversionRecord:
        """Record one conversion request and queue it (file or tool). The saved record is the
        acceptance (R13); raises StorageError only when nothing was saved."""

        conversions = ConversionStore(turn.store_root)
        record = conversions.add(path, request=request, auto_run=turn.auto_run,
                                 round_n=turn.round_n, agent=turn.session_id)
        turn.convert_files[record.id] = request
        job: QueueJob | None = None
        try:
            job = self._queue.enqueue(_job_key(turn.store_root, record.id), turn.project_id)
            changed = partial(self._conversion_changed, turn, record)
            if not self._start(self._convert_request(turn.project_root, turn.store_root, turn.policy.folder,
                                                     record, job, changed)):
                self._queue.discard(job)
        except Exception:
            LOGGER.exception("conversion request %s could not be queued", record.id)
            if job is not None:
                self._queue.discard(job)
            record = self._mark_failed(turn, record, "conversion", conversions.update,
                                       lambda: next(r for r in conversions.load() if r.id == record.id))
        if status:
            self._write_convert_status(turn)  # never raises after the save (R13)
        return record

    def _write_convert_status(self, turn: DownloadTurn) -> None:
        try:
            records = [r for r in ConversionStore(turn.store_root).load() if self._turn_owns(turn, r)]
            write_turn_status(turn.temp_dir, render_convert_status(records, turn.convert_files),
                              directory=CONVERT_DIR)
        except Exception:  # a display failure only warns; never raises after a save (R13)
            LOGGER.warning("convert status could not be written", exc_info=True)
            turn.warnings.append("convert status could not be written")

    async def _run_conversion(
        self, job: QueueJob, project_root: Path, store_root: Path, path: str,
        started: Callable[[], None],
        reusable: Callable[[str], ConversionRecord | None] = lambda _sha256: None,
    ) -> _Conversion:
        """Stage `path` and convert it, all inside the server's one conversion slot
        (review round 1: staging 100 MiB per request outside it multiplied the cost).
        `started` runs once the slot is held; raises ConversionCancelled on a Cancel."""

        async with self._queue.turn(job):
            started()
            return await self._in_slot(job, project_root, store_root, path, reusable)

    async def _in_slot(
        self, job: QueueJob, project_root: Path, store_root: Path, path: str,
        reusable: Callable[[str], ConversionRecord | None] = lambda _digest: None,
        *, unlock: Unlock | None = None, pdf_secret: bytearray | None = None,
    ) -> _Conversion:
        scratch = store_root / DOWNLOADS_DIR / ".converting"
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        staged = Path(tempfile.mkdtemp(dir=scratch)) / "source"
        try:
            try:
                source = await _stage(project_root, path, staged)
            except ValueError as exc:
                return _Conversion(refusal=str(exc))
            except (StorageError, OSError):  # StorageError covers every app.storage refusal
                return _Conversion(refusal=NOT_CONVERTIBLE)
            if unlock is None and (earlier := reusable(source.sha256)) is not None:
                return _Conversion(sha256=source.sha256, reused=earlier)
            try:
                async with converter_env.use(self.settings.home) as selected:
                    if unlock is not None:
                        if source.sha256 != unlock.digest:
                            return _Conversion(refusal="File changed. Convert it again.")
                        if selected != unlock.selected or not self._still_bound(unlock):
                            return _Conversion(refusal="Converter or project changed. Convert it again.")
                    if selected is None and self.converter is convert_file:
                        return _Conversion(sha256=source.sha256, result=ConvertResult(
                            "unsupported", converter_env.current_state().reason))
                    formats = selected.formats if selected is not None else None
                    models = ready_models_dir(self.settings.home) if formats is None and unlock is None else None
                    extra = {} if formats is None else {"formats": formats}
                    if unlock is not None:
                        extra["pdf_secret"] = pdf_secret
                        extra["unlock_valid"] = partial(self._still_bound, unlock)
                    result = await self.converter(
                        staged, display_path=path, source_sha256=source.sha256, scratch_root=scratch,
                        models_dir=models, **extra,
                        python=selected.python if selected is not None else None,
                        on_limit=partial(self._queue.set_limit, job),
                        max_seconds=longest_conversion_seconds(self.settings.home),  # Settings, U3 A1.5
                        memory_limit=read_converter_memory_limit_bytes(self.settings.home),  # config.json, U3 A2.2
                        device=read_converter_device(self.settings.home),  # Settings, U3 A2.3
                    )
            except converter_env.PackGone as exc:
                result = ConvertResult("failed", str(exc))
            except asyncio.CancelledError:
                raise
            except Exception:
                if unlock is None:
                    LOGGER.exception("conversion of %s failed unexpectedly", path)
                result = ConvertResult("failed", UNEXPECTED)
            return _Conversion(sha256=source.sha256, result=result)
        finally:
            shutil.rmtree(staged.parent, ignore_errors=True)

    def unlock_candidate(self, project: Project, cid: str, revision: str) -> tuple[str | None, Unlock | None]:
        if self._closing or not converter_host_ready():
            return "disabled", None
        if RegistryStore(self.settings.home).get(project.id) != project:
            return "stale", None
        store = ProjectStore(project)
        policy = store.coding_policy().downloads
        if not policy.convert:
            return "disabled", None
        selected = converter_env.refresh(self.settings.home).selected
        if not pdf_capable(selected):
            return "pack", None
        if cid.startswith("C"):
            record = next((r for r in ConversionStore(store.root).load() if r.id == cid), None)
        else:
            record = DownloadStore(store.root).get(cid)
        target = unlock_target(project, record, policy.folder, selected)
        if target is None or target.revision != revision:
            return "stale", None
        return None, target

    async def start_unlock(self, project: Project, cid: str, revision: str, secret: bytearray) -> str | None:
        refusal, target = self.unlock_candidate(project, cid, revision)
        if refusal:
            return refusal
        key = _job_key(ProjectStore(project).root, cid)
        project_id = project.id
        if self._closing:
            return "disabled"
        job = await self._queue.reserve_now(key, project_id)
        if job is None:
            return "busy"

        def finish():
            if not job.settled.is_set():
                secret[:] = bytes(len(secret))
                self._queue.finish_reserved(job)

        if key in self._adding:  # a file is being added; from here on that waits for this job
            finish()
            return "busy"

        def on_done(task):
            # A task cancelled before first execution leaves the original failed row intact.
            finish()

        async def attempt():
            try:
                await self._unlock_reserved(project, cid, revision, job, secret)
            except Exception:
                LOGGER.error("Could not record PDF conversion result")
            finally:
                finish()

        try:
            task = self._track(attempt())
            if task is None:
                finish()
                return "disabled"
            job.task = task
            task.add_done_callback(on_done)
        except BaseException:
            finish()
            raise
        return None

    async def _unlock_reserved(self, project: Project, cid: str, revision: str,
                               job: QueueJob, secret: bytearray) -> None:
        refusal, target = self.unlock_candidate(project, cid, revision)
        if refusal or target is None:
            return
        store = ProjectStore(project)
        requests = ConversionStore(store.root)
        downloads = DownloadStore(store.root)
        record = target.record

        def update(state: str, reason: str | None, **changes: Any) -> ConversionRecord | DownloadRecord:
            if isinstance(record, ConversionRecord):
                saved = requests.update(cid, state=state, reason=reason, **changes)
                self._notify_request(project.id, store.root, record)
            else:
                saved = downloads.update(cid, convert_state=state, convert_reason=reason, **changes)
                self._refresh(project.id, store.project_path, downloads, saved)
            if state == "failed":
                self._failed(project.id, "conversion", cid)
            return saved

        try:
            active = update("converting", None)
            target = replace(target, record=active, file_version=_file_version(target.root, record.path))
            result = await self._in_slot(job, store.project_path, store.root, record.path,
                                         unlock=target, pdf_secret=secret)
            if not self._same_record(target):
                return
            if not self._still_bound(target):
                update("failed", "File, project or converter changed. Convert it again.")
            elif result.refusal:
                update("failed", result.refusal)
            elif isinstance(record, ConversionRecord):
                async with self.saving(project.id, record.agent, target.destination):
                    changes = self._request_result(store.project_path, target.folder, target.destination, result)
                update(**changes)
            else:
                async with self.saving(project.id, record.agent, f"{record.path}.md"):
                    saved = self._download_result(store.project_path, downloads, record, result)
                self._refresh(project.id, store.project_path, downloads, saved)
                if saved.convert_state == "failed":
                    self._failed(project.id, "conversion", cid)
        except asyncio.CancelledError:
            if job.cancelled:
                update("cancelled", CANCELLED)
            else:
                update("failed", "Server stopping")
            raise
        except Exception:
            update("failed", UNEXPECTED)

    @staticmethod
    def _same_record(target: Unlock) -> bool:
        root = ProjectStore(target.project).root
        if isinstance(target.record, ConversionRecord):
            return target.record in ConversionStore(root).load()
        return DownloadStore(root).get(target.record.id) == target.record

    def _still_bound(self, target: Unlock) -> bool:
        try:
            project = RegistryStore(self.settings.home).get(target.project.id)
            if project != target.project or Path(project.path).resolve() != target.root:
                return False
            policy = ProjectStore(project).coding_policy().downloads
            return (policy.convert and policy.folder == target.folder and self._same_record(target)
                    and converter_env.refresh(self.settings.home).selected == target.selected
                    and _file_version(target.root, target.record.path) == target.file_version)
        except (StorageError, OSError):
            return False

    def convert_manual(self, project_root: Path, store_root: Path, project_id: str,
                       folder: str, path: str) -> ConversionRecord:
        records = ConversionStore(store_root)
        if self._closing or any(r.path == path and r.state in ("queued", "converting")
                                for r in records.load()):
            raise StorageError("Conversion unavailable or already in progress")
        record = records.add(path, request="", auto_run=0, round_n=None, agent="", manual=True)
        changed = partial(self._publish, project_id)
        job, reason = None, "Server stopping"
        try:
            job = self._queue.enqueue(_job_key(store_root, record.id), project_id)
            started = self._start(self._convert_request(project_root, store_root, folder, record, job, changed))
        except Exception:
            LOGGER.exception("conversion %s could not be started", record.id)
            started, reason = False, UNEXPECTED
        if not started:
            if job is not None:
                self._queue.discard(job)
            records.update(record.id, state="failed", reason=reason)
            raise StorageError(reason)
        changed()
        return record

    async def _convert_request(self, project_root: Path, store_root: Path, folder: str,
                               record: ConversionRecord, job: QueueJob, changed: Callable[[], None]) -> None:
        conversions = ConversionStore(store_root)
        try:
            try:
                changes = await self._request_outcome(project_root, store_root, folder, record, job, changed, conversions)
            except ConversionCancelled:
                changes = {"state": "cancelled", "reason": CANCELLED}
            except Exception:
                # Whatever goes wrong, the record ends instead of staying active
                # until a restart (review B1); the reason never carries the error text.
                LOGGER.exception("conversion %s failed unexpectedly", record.id)
                changes = {"state": "failed", "reason": UNEXPECTED}
            conversions.update(record.id, **changes)
            if changes["state"] == "failed":
                self._failed(job.project_id, "conversion", record.id)
        except StorageError:
            LOGGER.exception("conversion %s could not be recorded", record.id)
        finally:
            self._queue.discard(job)  # an error before its turn began leaves it queued
            changed()
            job.settled.set()

    async def _request_outcome(
        self, project_root: Path, store_root: Path, folder: str,
                               record: ConversionRecord, job: QueueJob, changed: Callable[[], None], conversions: ConversionStore
    ) -> dict[str, Any]:
        """Convert one requested file; returns the record's final fields."""

        output = converted_output(folder, record.path)

        def reusable(sha256: str) -> ConversionRecord | None:
            reused = conversions.latest_converted(record.path, sha256)
            usable = reused is not None and reused.output == output and (project_root / output).is_file()
            return reused if usable else None

        def started() -> None:
            conversions.update(record.id, state="converting")
            changed()

        done = await self._run_conversion(job, project_root, store_root, record.path, started, reusable)
        async with self.saving(job.project_id, record.agent, output):
            return self._request_result(project_root, folder, output, done)

    @staticmethod
    def _request_result(project_root: Path, folder: str, output: str, done: _Conversion) -> dict[str, Any]:
        if done.refusal is not None:
            return {"state": "refused", "reason": done.refusal}
        root = f"{folder}/converted"
        if done.reused is not None:
            return {"state": "converted", "reason": _reused_reason(done.reused.reason), "source_sha256": done.sha256,
                    "output": output, "converted_root": root}
        if done.result.state == "unsupported":
            return {"state": "refused", "reason": done.result.reason}
        if done.result.state != "converted" or done.result.markdown is None:
            return {"state": "failed", "reason": done.result.reason,
                    "source_sha256": done.sha256 if done.result.reason in PASSWORD_REASONS else None}
        folder, _, leaf = output.rpartition("/")
        try:
            write_project_file(project_root, folder, leaf, done.result.markdown)
        except (OSError, StorageError) as exc:
            return {"state": "failed", "reason": f"could not save the Markdown: {exc}"}
        return {"state": "converted", "reason": done.result.reason, "source_sha256": done.sha256, "output": output,
                "converted_root": root}

    def _conversion_changed(self, turn: DownloadTurn, record: ConversionRecord) -> None:
        self._notify_request(turn.project_id, turn.store_root, record)

    def _notify_request(self, project_id: str, store_root: Path, record: ConversionRecord) -> None:
        # The live turn that owns it, which may be a later one: an ended turn's
        # request names must not overwrite the next turn's status file.
        for live in list(self._turns.values()):
            if live.convert and live.store_root == store_root and self._turn_owns(live, record):
                self._write_convert_status(live)
        self._publish(project_id)

    # ----- model check batching
    def _queue_check(self, turn: DownloadTurn, rid: str) -> None:
        batch = self._pending.setdefault(turn, [])
        batch.append(rid)
        if len(batch) == 1 and not self._closing:
            coroutine = self._run_batch(turn)
            try:
                task = asyncio.create_task(coroutine)
            except BaseException:
                # Round 3, F16: no batch without its task, or no later request starts a check.
                coroutine.close()
                self._pending.pop(turn, None)  # the batch held only this id
                raise
            turn.checks.append(task)
            self._tasks.add(task)  # shutdown cancels checks too
            task.add_done_callback(self._tasks.discard)

    async def _run_batch(self, turn: DownloadTurn) -> None:
        await asyncio.sleep(BATCH_WINDOW_SECONDS)
        ids = self._pending.pop(turn, [])
        store = DownloadStore(turn.store_root)
        # Chunks run concurrently: 64 requests are 4 calls, not 4 x 60 s (B4).
        await asyncio.gather(*(
            self._check_chunk(turn, store, ids[start:start + BATCH_MAX])
            for start in range(0, len(ids), BATCH_MAX)
        ))

    async def _check_chunk(self, turn: DownloadTurn, store: DownloadStore, chunk: list[str]) -> None:
        policy = turn.policy
        try:
            command = self.commands.get(policy.check_provider)
            if not command:
                raise CheckError("model check unavailable: the CLI is not configured")
            if admission_needed():
                # Ubuntu U1: this CLI runs outside the runner, so it passes the same admission.
                refusal = await research_admission(
                    policy.check_provider, await probe_build_version(policy.check_provider, command),
                    purpose="model_check",
                )
                if refusal is not None:
                    raise CheckError(f"model check unavailable: {refusal}")
            items = [(rid, store.get(rid).url) for rid in chunk]
            try:
                prompts = await asyncio.to_thread(turn.prompts_loader)
            except PromptError as exc:
                raise CheckError(f"model check unavailable: {exc}") from exc
            verdicts = await self.model_check(
                policy.check_provider, command, policy.check_model, items,
                self.settings.code_tmp_root, prompts=prompts,
            )
        except CheckError as exc:
            verdicts = {rid: ("unavailable", exc.reason) for rid in chunk}
        except Exception:  # B1: anything else also fails closed
            LOGGER.exception("download model check failed for %s", chunk)
            verdicts = {rid: ("unavailable", "model check unavailable: unexpected error") for rid in chunk}
        for rid in chunk:
            verdict, text = verdicts[rid]
            try:
                if store.get(rid).state != "checking":
                    continue  # settled already
                if verdict == "allow":
                    record = self._after_checks(turn.project_id, turn.project_root, store, rid, policy)
                elif verdict == "flag":
                    # The model's words stay out of every rendered surface (B3).
                    record = store.update(rid, state="refused", reason="flagged by model check",
                                          masked=True, check_note=text)
                else:
                    record = store.update(rid, state="refused", reason=text, masked=True)
            except StorageError:
                LOGGER.exception("could not record the model check of %s", rid)
                continue
            self._refresh(turn.project_id, turn.project_root, store, record)

    async def settle(self, turn: DownloadTurn) -> None:
        """Wait (bounded) for this turn's model checks; refuse what is still checking (B4)."""

        if turn.checks:
            # Closing: Auto's shutdown waits on this turn, so wait for nothing.
            timeout = 0 if self._closing else SETTLE_SECONDS
            _done, pending = await asyncio.wait(turn.checks, timeout=timeout)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        self._pending.pop(turn, None)
        store = DownloadStore(turn.store_root)
        try:
            for record in store.load().requests:
                if record.id in turn.ids and record.state == "checking":
                    record = store.update(record.id, state="refused", masked=True,
                                          reason="model check unavailable: timed out")
                    self._refresh(turn.project_id, turn.project_root, store, record)
        except StorageError:
            turn.warnings.append(UNREADABLE_WARNING)

    def turn_awaiting(self, turn: DownloadTurn) -> list[str]:
        try:
            records = DownloadStore(turn.store_root).load().requests
        except StorageError:
            turn.warnings.append(UNREADABLE_WARNING)
            return []
        return [r.id for r in records if r.id in turn.ids and r.state == "awaiting"]

    def turn_warnings(self, turn: DownloadTurn) -> list[str]:
        return list(dict.fromkeys(turn.warnings))

    # ----- approval and queue
    def _after_checks(self, project_id: str, project_root: Path, store: DownloadStore,
                      rid: str, policy: DownloadPolicy) -> DownloadRecord:
        if policy.approval == "manual":
            record = store.update(rid, state="awaiting", reason="waiting for your approval")
            self._awaiting(project_id, store, rid)
            return record
        return self._enqueue(project_id, project_root, store, rid)

    def _enqueue(self, project_id: str, project_root: Path, store: DownloadStore, rid: str) -> DownloadRecord:
        record = store.update(rid, state="queued", reason=None)
        try:
            self._start(self._download(project_id, project_root, store, rid))
        except Exception:  # nothing else would ever settle it
            LOGGER.exception("download %s could not be started", rid)
            record = store.update(rid, state="failed", reason=UNEXPECTED)
            self._failed(project_id, "download", rid)
        return record

    async def _download(self, project_id: str, project_root: Path, store: DownloadStore, rid: str) -> None:
        record = store.get(rid)
        budget = _RunBudget(store, record.budget_key, rid, self._budget_locks[project_id])
        try:
            async with self._project_slots[project_id], self._host_slots[(project_id, record.host)]:
                record = store.update(rid, state="downloading")
                self._refresh(project_id, project_root, store, record)
                record, retry = await self._try(store, rid, "direct", self.fetcher.fetch(
                    record.url, check_first=not record.overridden, project_root=project_root,
                    folder=record.folder, filename=record.filename, request_id=rid, budget=budget,
                    on_type=lambda kind: store.update(rid, expected=kind), expected=record.expected,
                ))
                if retry and not record.browser_retry_used and self._browser_on(store, "browser_retry"):
                    store.update(rid, browser_retry_used=True)  # first: a restart never repeats it
                    record, _ = await self._try(
                        store, rid, "browser", self._browser_fetch(project_root, store, record, budget))
                    capture = False  # one job in the hidden browser at most
                else:
                    capture = self._capture_wanted(store, record)
            if capture:
                # Outside the download slots: pages wait for the one browser, other downloads do not.
                record = await self._capture(project_root, store, record, budget)
            text = {}
            if record.path is not None and record.detected_type == "html" and record.capture is None:
                budget.measure_received()
                text = await self._text_copy(  # a captured page has its own already
                    project_root, record, partial(_saved_page, project_root, record), budget)
            record = await self._settle_download(project_root, store, record, text, budget.received)
        finally:
            # S2: nothing stays held once the fetch ended. If this cannot be saved, the restart gives it all back.
            store.finish_reservation(rid, budget_key=record.budget_key, charge=budget.received)
        self._refresh(project_id, project_root, store, record)
        if record.state == "failed":
            self._failed(project_id, "download", rid)
        if record.state == "downloaded" and record.convert:
            # Outside the download slots: a long conversion never holds up other downloads.
            record, job = self._queue_download_conversion(project_id, store, rid)
            if job is None:
                self._refresh(project_id, project_root, store, record)
            else:
                await self._converted_download(project_id, project_root, store, record, job)

    async def _try(self, store: DownloadStore, rid: str, by: str,
                   fetching: Awaitable[FetchResult]) -> tuple[DownloadRecord, bool]:
        """One attempt, recorded. The record stays "downloading"; its file fields change only
        when this attempt gave a file. Returns whether the hidden browser may help."""

        try:
            result = await fetching
        except FetchError as exc:
            record = store.get(rid)
            return (store.update(rid, reason=exc.reason, attempts=record.tried(by, exc.reason)),
                    exc.status in BROWSER_STATUSES)
        except Exception:
            LOGGER.exception("download %s failed unexpectedly", rid)
            record = store.get(rid)
            return store.update(rid, reason=UNEXPECTED, attempts=record.tried(by, UNEXPECTED)), False
        record = store.get(rid)
        return (store.update(rid, attempts=record.tried(by, result.type_warning or "saved"), **_selected(result)),
                result.type_warning is not None and result.detected_type == "html")

    async def _settle_download(self, project_root: Path, store: DownloadStore, record: DownloadRecord,
                               text: dict[str, Any], received: int | None) -> DownloadRecord:
        """The end of a download. When it cannot be saved, one more try without the text, so that a
        short fault does not leave the page "downloading" until a restart."""

        try:
            return self._settled(store, record, text, received)
        except Exception:
            LOGGER.warning("the end of download %s could not be saved", record.id, exc_info=True)
        now = store.get(record.id)  # unreadable: the text stays, or a record could name a missing file
        if now.state != "downloading":  # it did reach the disk
            return now
        if text.get("text") is not None:
            await self._drop_text(project_root, text)
            text = {"text": None, "text_warning": "No text copy: it could not be saved"}
        try:
            return self._settled(store, record, text, received)
        except Exception:
            if (now := store.get(record.id)).state == "downloading":
                raise
            return now

    @staticmethod
    def _settled(store: DownloadStore, record: DownloadRecord, text: dict[str, Any], received: int | None) -> DownloadRecord:
        if record.state == "downloaded":  # a captured page is saved together with its end
            return record
        if record.path is None:
            return store.update(record.id, state="failed")
        # One write: naming the file settles its charge, so a restart never refunds a text that was kept.
        return store.update(record.id, state="downloaded", reason=None, path=record.path, **text,
                            charge=None if received is None else received + _text_size(text))

    def _browser_for(self, store: DownloadStore, setting: str) -> Browser:
        """The pack to open a page with now. Raises when there is none or the settings do not allow it."""

        browser = browser_env.installed(self.settings.home)
        if browser is None:
            raise FetchError("the browser pack is not installed")
        if not self._browser_on(store, setting):
            raise FetchError(SWITCHED_OFF)
        return browser

    def _browser_on(self, store: DownloadStore, setting: str) -> bool:
        """Whether the project's settings, as saved now, let the hidden browser open a page."""

        policy = _downloads_policy(store.root)
        return (policy is not None and policy.enabled and getattr(policy, setting)
                and browser_env.installed(self.settings.home) is not None)

    async def _text_copy(self, project_root: Path, record: DownloadRecord, read: Callable[[], tuple[bytes, str, str | None, bool]],
                         budget: "_RunBudget") -> dict[str, Any]:
        """The record's text fields. `read` gives the page's bytes, address, encoding and whether it is XHTML. A text
        that cannot be made only warns; the page stays the result. What it reserved is charged, or
        given back, by the write that ends the download."""

        loop = asyncio.get_running_loop()

        async def charge(amount: int) -> None:
            if await budget.reserve(amount) < amount:
                raise FetchError("run download budget exhausted")

        def make() -> page_text.PageText:
            data, url, charset, xhtml = read()
            source = record.path
            assert source is not None
            return page_text.publish_text(
                project_root, source, data, url, record.id, charset=charset, xhtml=xhtml,
                affordable=lambda amount: asyncio.run_coroutine_threadsafe(charge(amount), loop).result())

        async with self._text_slot:
            making = asyncio.create_task(asyncio.to_thread(make))
            try:
                return {"text": (await asyncio.shield(making)).to_dict(), "text_warning": None}
            except (FetchError, OSError, StorageError) as exc:
                reason = exc.reason if isinstance(exc, FetchError) else "it could not be saved"
            except Exception:
                LOGGER.exception("the text copy of %s could not be made", record.id)
                reason = UNEXPECTED
            except BaseException:
                [made] = await asyncio.gather(making, return_exceptions=True)
                if isinstance(made, page_text.PageText):
                    await asyncio.to_thread(page_capture.discard, project_root, made.file)
                raise
        return {"text": None, "text_warning": f"No text copy: {reason}"}

    async def _drop_text(self, project_root: Path, text: dict[str, Any]) -> None:
        if (made := text.get("text")) is not None:
            await asyncio.to_thread(page_capture.discard, project_root,
                                    page_capture.Saved(made["path"], made["sha256"], made["size"]))

    def _capture_wanted(self, store: DownloadStore, record: DownloadRecord) -> bool:
        return (record.path is not None and record.detected_type == "html" and record.warning is None
                and record.capture is None and self._browser_on(store, "page_capture"))

    async def _capture(self, project_root: Path, store: DownloadStore, record: DownloadRecord,
                       budget: "_RunBudget") -> DownloadRecord:
        """Select the finished page (DL2). Until its record is saved, the server's file is the result."""

        source = page_capture.Saved(record.path, record.sha256, record.size)
        store.update(record.id, capture_warning=CAPTURE_STOPPED)  # until the end is known: a stop leaves it
        loop = asyncio.get_running_loop()

        async def save(found: BrowserResult) -> DownloadRecord:
            text: dict[str, Any] = {}
            received = budget.measure_received()

            async def charge(amount: int) -> None:
                if await budget.reserve(amount) < amount:
                    raise FetchError("run download budget exhausted")

            def affordable(amount: int) -> None:
                asyncio.run_coroutine_threadsafe(charge(amount), loop).result()

            publishing = asyncio.create_task(asyncio.to_thread(
                page_capture.publish, project_root, source.path, found.path, found.copy, record.id,
                limit=FILE_MAX_BYTES, affordable=affordable,
            ))
            try:
                page = await asyncio.shield(publishing)
                kept = received + page.html.size + (page.copy.size if page.copy else 0)
                await budget.give_back(kept)  # a copy that was paid for and then could not be saved
                problem = page.copy_problem or found.copy_problem
                notes = [f"The .mhtml copy could not be saved: {problem}"] if problem else []
                if found.boxed:
                    notes.append("Part of this page scrolls inside a box; what it loads while scrolling may be missing")
                same = await asyncio.to_thread(page_capture.unchanged, project_root, source)
                if not same:
                    notes.append("The server's file was changed or moved during the capture, so it is not linked here")
                # From the browser's own file: the saved page no longer says what its links are relative to.
                text = await self._text_copy(project_root, record, lambda: (_page_bytes(found.path), found.url, "utf-8", False), budget)
                # One write: the page, its text, their charge and the end. A stop before its conversion offers it again.
                return store.update(
                    record.id, state="downloaded", reason=None, convert_state="queued" if record.convert else None,
                    path=page.html.path, sha256=page.html.sha256, size=page.html.size, detected_type="html",
                    final_url=found.url, capture={
                        "source": source.to_dict() if same else None, "copy": page.copy.to_dict() if page.copy else None,
                        "incomplete": found.incomplete,
                    },
                    capture_warning="; ".join(notes) or None, **text, charge=kept + _text_size(text),
                )
            except BaseException:
                [made] = await asyncio.gather(publishing, return_exceptions=True)
                if isinstance(made, page_capture.CapturedPage):
                    # The write may have reached the disk. If that cannot be told, this raises and the files stay.
                    if (saved := self._recorded(store, record.id, made.html)) is not None:
                        return saved
                    await asyncio.to_thread(page_capture.discard, project_root, made.html, made.copy)
                await self._drop_text(project_root, text)
                await budget.give_back(received)
                raise

        try:
            async with self._browser_slot:
                allowed = partial(self._browser_for, store, "page_capture")
                browser = allowed()  # in here: the pack and the settings may have changed meanwhile
                return await self.browse(
                    browser, record.url, vetted=self.fetcher.vetted, check_first=not record.overridden,
                    filename=record.filename, expect_file=False, budget=budget,
                    scratch=self.settings.home / "browser-tmp", use=save, capture=True, recheck=allowed,
                )
        except (FetchError, OSError, StorageError) as exc:
            reason = exc.reason if isinstance(exc, FetchError) else "it could not be saved"
        except Exception:
            LOGGER.exception("the page of %s could not be captured", record.id)
            reason = UNEXPECTED
        return store.update(record.id, capture_warning=f"The full page could not be captured: {reason}")

    async def _browser_fetch(self, project_root: Path, store: DownloadStore, record: DownloadRecord,
                             budget: "_RunBudget") -> FetchResult:
        expected = record.promised

        async def save(found: BrowserResult) -> FetchResult:
            extension = refused_extension(record.filename, found.url)
            if extension is not None:  # as before every hop of a direct download (DL1-16)
                raise FetchError(f"executable file type refused (.{extension})")
            host = safe_host(url_host(found.url))
            name = sanitize_filename(record.filename, found.url)

            def accept(check: TypeCheck) -> None:
                if check.warning is not None:
                    raise FetchError(f"{check.warning} in the browser")  # the earlier file stays selected
                if check.unsure is not None and record.path is not None:
                    raise FetchError(f"{check.unsure}; the earlier file is kept")

            return await save_chunks(
                _file_chunks(found.path), found.url, project_root, f"{record.folder}/{host}", name, record.id,
                _Uncharged(), expected=expected, media=found.media, accept=accept,
            )

        async with self._browser_slot:

            def allowed() -> Browser:
                try:
                    return self._browser_for(store, "browser_retry")
                except FetchError as exc:  # the site's answer stays the reason
                    raise FetchError(f"{record.reason or record.type_warning}; no retry in the hidden browser: {exc.reason}") from None

            browser = allowed()  # in here: the pack and the settings may have changed meanwhile
            return await self.browse(
                browser, record.url, vetted=self.fetcher.vetted, check_first=not record.overridden,
                filename=record.filename, expect_file=expected is not None, budget=budget,
                scratch=self.settings.home / "browser-tmp", use=save, recheck=allowed,
            )

    def browsing(self) -> bool:
        return self._browser_slot.locked()

    def changing_browser(self) -> AbstractAsyncContextManager[None]:
        """Held while the pack is installed or removed: no page opens then."""

        return self._browser_slot

    # ----- a file the user adds (DL1.3)
    def claim_file(self, project_root: Path, store_root: Path, rid: str, name: str) -> DownloadRecord:
        """Checked before the body is read. The caller must run add_file or drop_claim next."""

        record = DownloadStore(store_root).get(rid)
        key = _job_key(store_root, rid)
        if not record.needs_file:
            raise StorageError(f"{rid} does not need a file")
        if key in self._adding:
            raise StorageError(f"A file is already being added to {rid}")
        if self._queue.registered(key):
            raise StorageError(f"{rid} is being converted; wait for it to end")
        extension = refused_extension(name, record.url)
        if extension is not None:
            raise StorageError(f"Executable file type refused (.{extension})")
        self._adding.add(key)
        return record

    def drop_claim(self, store_root: Path, rid: str) -> None:
        self._adding.discard(_job_key(store_root, rid))

    async def add_file(self, project_id: str, project_root: Path, store_root: Path, record: DownloadRecord,
                       name: str, length: str, chunks: AsyncIterable[bytes]) -> DownloadRecord:
        store, rid = DownloadStore(store_root), record.id
        budget = _UploadBudget(store, record.budget_key, rid, self._budget_locks[project_id])

        kept_because: str | None = None

        def accept(check: TypeCheck) -> None:
            nonlocal kept_because
            now = store.get(rid)  # raises when the record is gone
            if not now.needs_file:
                raise FetchError(f"{rid} changed while the file was added")
            # Only a file known to be the right one replaces the selected one (DL1-15, DL1-17).
            if now.path is not None and (kept_because := check.warning or check.unsure) is not None:
                raise FetchError(f"{kept_because}; the earlier file is kept")

        try:
            try:
                result = await save_chunks(
                    chunks, record.url, project_root, f"{record.folder}/{safe_host(record.host)}",
                    sanitize_filename(record.filename or name, record.url), rid, budget, length=length,
                    expected=record.promised, accept=accept,
                )
            except BaseException:  # refused, cut off or cancelled: nothing was saved
                await budget.release(budget.kept)
                if kept_because is not None:
                    self._refresh(project_id, project_root, store,
                                  store.update(rid, attempts=store.get(rid).tried("you", kept_because)))
                raise
            try:
                now = store.get(rid)
                record = store.update(rid, state="downloaded", reason=None, final_url=None,
                                      attempts=now.tried("you", result.type_warning or "added by you"),
                                      **{key: value for key, value in _selected(result).items() if key != "final_url"})
            except StorageError:
                kept = await asyncio.shield(self._settle_unrecorded(store, rid, project_root, result, budget))
                if kept is None:
                    raise
                record = kept
        except FetchError as exc:
            raise StorageError(exc.reason) from exc
        finally:
            try:
                store.finish_reservation(rid)
            except StorageError:  # the next start settles it
                LOGGER.warning("the byte reservation of %s could not be closed", rid, exc_info=True)
        self._refresh(project_id, project_root, store, record)
        if record.convert:
            record = self._start_download_conversion(project_id, project_root, store, rid)
        return record

    @staticmethod
    def _recorded(store: DownloadStore, rid: str, file: Any) -> DownloadRecord | None:
        """The record when it already names `file`, although saving it reported an error."""

        now = store.get(rid)
        return now if (now.path, now.sha256) == (file.path, file.sha256) else None

    @staticmethod
    async def _settle_unrecorded(store: DownloadStore, rid: str, project_root: Path, result: FetchResult,
                                 budget: "_UploadBudget") -> DownloadRecord | None:
        """Saving the added file's record failed. The write may still have reached the disk: returns
        that record, or removes the file, refunds it and returns None."""

        try:
            kept = DownloadManager._recorded(store, rid, result)
        except StorageError:
            return None  # unknown: the file stays, or a record could name a missing one
        if kept is not None:
            return kept
        await asyncio.to_thread(remove_saved, project_root, result.path, result.sha256)
        try:
            await budget.release(budget.kept)
        except StorageError:
            LOGGER.warning("the bytes of %s could not be refunded", rid, exc_info=True)
        return None

    def _queue_download_conversion(
        self, project_id: str, store: DownloadStore, rid: str
    ) -> tuple[DownloadRecord, QueueJob | None]:
        """Mark a download's conversion queued and register its job, at once. No job: it failed."""

        if self._queue.registered(_job_key(store.root, rid)):
            raise StorageError("Conversion already in progress")
        record = store.update(rid, convert_state="queued", convert_reason=None, convert_source_sha256=None)
        try:
            return record, self._queue.enqueue(_job_key(store.root, rid), project_id)
        except Exception:
            return self._conversion_unstarted(project_id, store, rid), None

    def _conversion_unstarted(self, project_id: str, store: DownloadStore, rid: str) -> DownloadRecord:
        """Called while an error is handled: nothing else would ever settle it."""

        LOGGER.exception("conversion of download %s could not be started", rid)
        record = store.update(rid, convert_state="failed", convert_reason=UNEXPECTED)
        self._failed(project_id, "conversion", rid)
        return record

    def _start_download_conversion(
        self, project_id: str, project_root: Path, store: DownloadStore, rid: str
    ) -> DownloadRecord:
        record, job = self._queue_download_conversion(project_id, store, rid)
        if job is None:
            return record
        started = False
        try:
            started = self._start(self._converted_download(project_id, project_root, store, record, job))
        except Exception:
            record = self._conversion_unstarted(project_id, store, rid)
        finally:
            if not started:
                self._queue.discard(job)
        return record

    async def _converted_download(
        self, project_id: str, project_root: Path, store: DownloadStore, record: DownloadRecord, job: QueueJob
    ) -> None:
        rid = record.id
        try:
            self._refresh(project_id, project_root, store, record)

            def started() -> None:
                self._refresh(project_id, project_root, store, store.update(rid, convert_state="converting"))

            try:
                record = await self._convert_download(project_root, store, record, job, started)
            except Exception:
                LOGGER.exception("conversion of download %s failed unexpectedly", rid)  # review B1
                record = store.update(rid, convert_state="failed", convert_reason=UNEXPECTED)
            self._refresh(project_id, project_root, store, record)
            if record.convert_state == "failed":
                self._failed(project_id, "conversion", rid)
        finally:
            self._queue.discard(job)
            job.settled.set()

    def retry_conversion(
        self, project_root: Path, store_root: Path, rid: str, project_id: str | None = None
    ) -> DownloadRecord:
        """Convert a download again after its conversion was cancelled or failed."""

        store = DownloadStore(store_root)
        record = store.get(rid)
        if record.state != "downloaded" or record.convert_state not in ("cancelled", "failed"):
            raise StorageError(f"{rid} has no cancelled or failed conversion to retry")
        if _job_key(store_root, rid) in self._adding:
            raise StorageError(f"A file is being added to {rid}")
        pid = project_id or self._project_id(store_root)
        record = self._start_download_conversion(pid, project_root, store, rid)
        self._refresh(pid, project_root, store, record)
        return record

    async def _convert_download(
        self, project_root: Path, store: DownloadStore, record: DownloadRecord, job: QueueJob,
        started: Callable[[], None],
    ) -> DownloadRecord:
        """Every finished download goes through the converter: Magika, not the saved
        name, decides whether it is a document (a PDF saved as raw/view still converts)."""

        assert record.path is not None
        try:
            done = await self._run_conversion(job, project_root, store.root, record.path, started)
        except ConversionCancelled:
            return store.update(record.id, convert_state="cancelled", convert_reason=CANCELLED)
        async with self.saving(job.project_id, record.agent, f"{record.path}.md"):
            return self._download_result(project_root, store, record, done)

    @staticmethod
    def _download_result(project_root: Path, store: DownloadStore, record: DownloadRecord,
                         done: _Conversion) -> DownloadRecord:
        now = store.get(record.id)
        if (now.path, now.sha256) != (record.path, record.sha256):
            return now  # another file was selected meanwhile: this text is not its text
        if done.refusal is not None:
            return store.update(record.id, convert_state="failed", convert_reason=done.refusal)
        result = done.result
        if result.state == "unsupported":
            return store.update(record.id, convert_state="skipped", convert_reason=result.reason)
        if result.state != "converted" or result.markdown is None:
            return store.update(record.id, convert_state="failed", convert_reason=result.reason,
                                convert_source_sha256=done.sha256 if result.reason in PASSWORD_REASONS else None)
        folder, _, leaf = record.path.rpartition("/")
        try:
            write_project_file(project_root, folder, f"{leaf}.md", result.markdown)
        except (OSError, StorageError) as exc:
            return store.update(record.id, convert_state="failed",
                                convert_reason=f"could not save the Markdown: {exc}")
        return store.update(
            record.id, convert_state="converted", convert_reason=result.reason,
            converted_path=f"{record.path}.md",
        )

    def conversion_slot(self) -> AbstractAsyncContextManager[None]:
        """The one conversion slot, for a models self-test, swap or removal to hold."""

        return self._queue.outside_use()

    def conversion_slot_busy_elsewhere(self) -> bool:
        """A converter models action holds the slot: queued conversions wait for it."""

        return self._queue.slot_busy_elsewhere()

    def converting(self) -> bool:
        """A conversion (or a converter models action) holds the server's one slot right now.
        Linux image encodes wait while it does (U4 decision 2026-12-17)."""

        return self._convert_slot.locked()

    def conversion_jobs(self, store_root: Path) -> dict[str, JobView]:
        """This project's queued and running conversions, by record id."""

        root = str(store_root)
        return {rid: view for (job_root, rid), view in self._queue.snapshot().items() if job_root == root}

    def conversion_queue_revision(self) -> tuple[int, str]:
        """(revision, epoch) of the queue, for the Conversions panel's live refresh."""

        return self._queue.revision, self._queue.epoch

    async def cancel_conversion(self, store_root: Path, cid: str) -> None:
        """Cancel a queued or running conversion (C…: a request, D…: a download's)."""

        job = self._queue.cancel(_job_key(store_root, cid))
        if job is None:
            raise StorageError(f"{cid} has nothing to cancel{_ended_state(store_root, cid)}")
        try:
            await asyncio.wait_for(job.settled.wait(), CANCEL_WAIT_SECONDS)
        except TimeoutError:
            LOGGER.warning("conversion %s did not end within %s s of its cancel", cid, CANCEL_WAIT_SECONDS)

    async def idle(self) -> None:
        """Tests and shutdown: wait until no download task runs."""

        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
            # Python 3.12's gather returns without yielding when every task is
            # already done, so a finished task whose discard callback was only
            # queued would keep this loop spinning forever. One loop pass runs it.
            await asyncio.sleep(0)

    def _action(self, project_root: Path, store_root: Path, rid: str, allowed: tuple[str, ...]):
        store = DownloadStore(store_root)
        record = store.get(rid)
        if record.state not in allowed:
            raise StorageError(f"{rid} is {record.state}, not {' or '.join(allowed)}")
        return store, record

    def _project_id(self, store_root: Path) -> str:
        for turn in self._turns.values():
            if turn.store_root == store_root:
                return turn.project_id
        return str(store_root)

    def approve(self, project_root: Path, store_root: Path, rid: str, project_id: str | None = None) -> DownloadRecord:
        store, _ = self._action(project_root, store_root, rid, ("awaiting",))
        pid = project_id or self._project_id(store_root)
        record = self._enqueue(pid, project_root, store, rid)
        self._refresh(pid, project_root, store, record)
        return record

    def approve_all(self, project_root: Path, store_root: Path, project_id: str | None = None) -> list[str]:
        ids = [r.id for r in DownloadStore(store_root).load().requests if r.state == "awaiting"]
        for rid in ids:
            self.approve(project_root, store_root, rid, project_id)
        return ids

    def refuse(self, project_root: Path, store_root: Path, rid: str, project_id: str | None = None) -> DownloadRecord:
        # A flagged request can be settled too, so it leaves the top of the list.
        store, _ = self._action(project_root, store_root, rid, ("awaiting", "refused"))
        record = store.update(rid, state="refused", reason="refused by you")
        self._refresh(project_id or self._project_id(store_root), project_root, store, record)
        return record

    def allow(self, project_root: Path, store_root: Path, rid: str, project_id: str | None = None) -> DownloadRecord:
        store, record = self._action(project_root, store_root, rid, ("refused",))
        if record.reason == "refused by you":
            raise StorageError(f"{rid} was refused by you; it cannot be allowed")
        store.update(rid, overridden=True)
        pid = project_id or self._project_id(store_root)
        record = self._enqueue(pid, project_root, store, rid)
        self._refresh(pid, project_root, store, record)
        return record

    def retry(self, project_root: Path, store_root: Path, rid: str, project_id: str | None = None) -> DownloadRecord:
        store, _ = self._action(project_root, store_root, rid, ("failed",))
        if _job_key(store_root, rid) in self._adding:
            raise StorageError(f"A file is being added to {rid}")
        pid = project_id or self._project_id(store_root)
        record = self._enqueue(pid, project_root, store, rid)
        self._refresh(pid, project_root, store, record)
        return record

    def recover(self, store_root: Path) -> None:
        try:
            DownloadStore(store_root).recover()
        except StorageError:
            LOGGER.exception("download records could not be recovered under %s", store_root)
        try:
            ConversionStore(store_root).recover()
        except StorageError:
            LOGGER.exception("conversion records could not be recovered under %s", store_root)

    def close(self) -> None:
        """First half of shutdown: cancel checks and downloads, end settle waits.

        Runs before Auto's shutdown, which waits on turns that may be settling;
        shutdown() afterwards cancels what Auto's last harvest started.
        """

        self._closing = True
        for task in list(self._tasks):
            if not task.cancelling():
                task.cancel()

    async def shutdown(self) -> None:
        self.close()
        await asyncio.gather(*list(self._tasks), return_exceptions=True)


def _selected(result: FetchResult) -> dict[str, Any]:
    """The file fields for a newly selected file; the old file's conversion no longer applies."""

    return {
        "path": result.path, "sha256": result.sha256, "size": result.size, "detected_type": result.detected_type,
        "final_url": result.final_url, "expected": result.expected, "type_warning": result.type_warning, "converted_path": None,
        "convert_state": None, "convert_reason": None, "convert_source_sha256": None,
        "capture": None, "capture_warning": None, "charset": result.charset, "xhtml": result.xhtml,
        "text": None, "text_warning": None,
    }


def _text_size(text: dict[str, Any]) -> int:
    return text["text"]["size"] if text.get("text") is not None else 0


def _page_bytes(path: Path | int) -> bytes:
    """A page to make text from, at most HTML_MAX_BYTES and one more. Closes a descriptor it was given."""

    with open(path, "rb") as handle:
        return handle.read(page_text.HTML_MAX_BYTES + 1)


def _saved_page(project_root: Path, record: DownloadRecord) -> tuple[bytes, str, str | None, bool]:
    """The server's own file, if it is still what was downloaded."""

    assert record.path is not None
    data = _page_bytes(open_project_file(project_root, record.path))
    if len(data) <= page_text.HTML_MAX_BYTES and hashlib.sha256(data).hexdigest() != record.sha256:
        raise FetchError("the page was changed meanwhile")
    return data, record.final_url or record.url, record.charset, record.xhtml


def _downloads_policy(store_root: Path) -> DownloadPolicy | None:
    """The project's saved download settings now, which may differ from the turn's; None when they
    cannot be read, which allows nothing: the defaults would allow page capture (WP-D3)."""

    try:
        manifest = json.loads((store_root / "manifest.json").read_text("utf-8"))
        return CodingPolicy.from_manifest(manifest).downloads if isinstance(manifest, dict) else None
    except (OSError, ValueError):
        return None


class _Uncharged:
    """The proxy already charged these bytes to the run."""

    async def reserve(self, amount: int) -> int:
        return amount

    async def release(self, amount: int) -> None:
        pass


async def _file_chunks(path: Path) -> AsyncIterable[bytes]:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        while chunk := await asyncio.to_thread(handle.read, CHUNK):
            yield chunk


def _job_key(store_root: Path, rid: str) -> JobKey:
    return (str(store_root), rid)


def conversion_state(store_root: Path, cid: str) -> str | None:
    """The state of conversion `cid` (C…: a requested file, D…: a download's conversion);
    None when there is no such conversion. Raises StorageError for unreadable records."""

    if cid.startswith("D"):
        return next((r.convert_state for r in DownloadStore(store_root).load().requests if r.id == cid), None)
    return next((r.state for r in ConversionStore(store_root).load() if r.id == cid), None)


def _ended_state(store_root: Path, cid: str) -> str:
    """": it is <state>" for a known conversion, else nothing."""

    try:
        state = conversion_state(store_root, cid)
    except StorageError:
        return ""
    return f": it is {state}" if state else ""


async def _stage(project_root: Path, path: str, staged: Path):
    """stage_source in a thread. A Cancel cannot stop the copy, so it waits for the
    thread to end before the caller removes the folder it writes into."""

    copying = asyncio.ensure_future(asyncio.to_thread(stage_source, project_root, path, staged))
    try:
        return await asyncio.shield(copying)
    except asyncio.CancelledError:
        await asyncio.gather(copying, return_exceptions=True)
        raise
