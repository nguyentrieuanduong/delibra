"""Access requests from agents with code execution (design 2026-11-24, P2)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from app.code_execution import (
    FILE_ROOTS_SUPPORTED,
    GIT_UNREADABLE,
    code_scope,
    effective_hosts,
    files_supported,
    sensitive_name,
)
from app.coding import CodingPolicyError, normalize_network_allowlist, private_resolution_warnings, system_resolve
from app.models import SessionConfig
from app.project_git import GitReserved, git_reserved
from app.prompts import Prompts
from app.questions import (
    SPOOL_FILE_MAX_BYTES,
    SURROGATE,
    OutboxError,
    SpoolEntry,
    clear_spool,
    prepare_spool,
    read_spool_file,
    remove_spool_entry,
    scan_spool,
)
from app.storage import (
    RESERVED_SHARED_ROOTS,
    ConflictError,
    NotFoundError,
    ProjectFileDisplayError,
    ProjectStore,
    StorageError,
    atomic_write_bytes,
    atomic_write_json_recovery_pair,
    ensure_project_subdirectory,
    first_unsafe_writable_root_character,
    load_owned_json_recover,
    normalize_code_grants,
    open_project_directory,
    resolve_project_entry,
    utc_now,
    writable_root_parts,
)

ITEMS_PER_FILE = 32
ITEMS_PER_TURN = 64
FILES_PER_TURN = 8
REASON_MAX = 500
# A target no grant could need; an auto-denied one is stored shortened (it is only shown).
TARGET_MAX = 1024
SHOWN_TARGET_MAX = 200
HOST_CHECK_SECONDS = 5  # for all of one harvest's lookups together
HOSTS_CHECKED_PER_HARVEST = 16
HOST_LOOKUP_WORKERS = 4
# Host lookups get threads of their own: a getaddrinfo that hangs past the bound
# keeps its thread, which must never be one of the loop's shared pool.
_HOST_LOOKUPS = ThreadPoolExecutor(max_workers=HOST_LOOKUP_WORKERS, thread_name_prefix="delibra-host-check")
RESET_NOTE = "Code execution was reset when this project was adopted."
CLEARED_CONTEXT = "This request belongs to a cleared context. Start a new message to continue the work."
Status = Literal["pending", "approved_agent", "approved_project", "denied", "auto_approved", "auto_denied"]
STATUSES = frozenset({"pending", "approved_agent", "approved_project", "denied", "auto_approved", "auto_denied"})
DECISIONS = frozenset({"approved_agent", "approved_project", "denied"})
APPROVED = frozenset({"approved_agent", "approved_project"})
NEVER_WRITABLE = "This path can never be writable."
REQUEST_ID = re.compile(r"R[1-9][0-9]{0,8}")
HISTORY_FORMAT = "delibra-requests/1"
VIEW_FORMAT = "delibra-requests-view/1"
VIEW_PER_AGENT = 50
LOGGER = logging.getLogger(__name__)
REQUESTS_DIR, COMMITS_DIR = "requests", "commits"
OUTBOX, RESULTS = "outbox", "results"


STORE_UNAVAILABLE = "access requests store unavailable; some requests were not saved"


OVER_CAP = (f"access requests past the limits were not saved (in one turn {FILES_PER_TURN} requests, "
            f"{ITEMS_PER_TURN} items and {ITEMS_PER_TURN} host lookups; {ITEMS_PER_FILE} items in one request)")
VIEW_STALE = "an access request was saved, but the agents' view of the decisions could not be updated"


class RequestViewWriteError(StorageError):
    """The request is in the history; only the derived view agents read is behind."""

    def __init__(self, saved: "AccessRequest") -> None:
        super().__init__("the access request was saved but the agent view write failed")
        self.saved = saved


class RequestFileError(ValueError):
    """A request file broke its contract; the turn records a warning."""


class TooManyItemsError(RequestFileError):
    """A well-formed request over the limit of one request; the turn warns as for its other limits."""


@dataclass(frozen=True)
class Item:
    kind: Literal["write", "host"]
    target: str
    reason: str
    create: Literal["folder", "file"] | None = None  # for a path that does not exist yet


@dataclass(frozen=True)
class Batch:
    items: tuple[Item, ...]
    blocking: bool


@dataclass(frozen=True)
class Classified:
    item: Item
    status: Status
    note: str | None = None
    sensitive: bool = False
    create: bool = False  # a missing default root, created at approval


def parse_request(raw: bytes) -> Batch:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise RequestFileError("not JSON") from exc
    return checked(data)


def checked(data: object) -> Batch:
    """The same rules for a file and for a tool call."""

    if not isinstance(data, dict) or set(data) - {"access", "blocking"} or "access" not in data:
        raise RequestFileError('expected {"access": [...], "blocking": bool}')
    entries, blocking = data["access"], data.get("blocking", True)
    if type(blocking) is not bool:
        raise RequestFileError("blocking must be true or false")
    if not isinstance(entries, list) or not 1 <= len(entries) <= ITEMS_PER_FILE:
        too_many = isinstance(entries, list) and entries
        raise (TooManyItemsError if too_many else RequestFileError)(f"access must list 1 to {ITEMS_PER_FILE} items")
    return Batch(tuple(_parse_item(entry) for entry in entries), blocking)


def _parse_item(entry: object) -> Item:
    if not isinstance(entry, dict) or set(entry) - {"write", "host", "reason", "create"}:
        raise RequestFileError("each item has write or host, a reason, and optionally create")
    kinds = [key for key in ("write", "host") if key in entry]
    reason = entry.get("reason")
    if len(kinds) != 1 or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= REASON_MAX:
        raise RequestFileError(f"each item has exactly one of write or host, and a reason of 1 to {REASON_MAX} characters")
    kind = kinds[0]
    create = entry.get("create", "folder")
    if not isinstance(create, str) or create not in ("folder", "file") or ("create" in entry and kind != "write"):
        raise RequestFileError("create is folder or file, on write items only")
    target = entry[kind]
    if not isinstance(target, str):
        raise RequestFileError(f"{kind} must be a string")
    if SURROGATE.search(target) or SURROGATE.search(reason):
        raise RequestFileError("text must be valid Unicode")
    if len(target) > TARGET_MAX:
        raise RequestFileError(f"{kind} must be at most {TARGET_MAX} characters")
    if kind == "host":
        try:
            target = normalize_network_allowlist([target])[0]
        except CodingPolicyError as exc:
            raise RequestFileError(f"host {target!r}: {exc}") from exc
    return Item(kind, target, reason.strip(), create if kind == "write" else None)


HELD_NOTE = "Git's configuration could not be read; check this is no hooks folder or git config file."


def classify(
    store: ProjectStore, config: SessionConfig, item: Item, *, global_roots: list[str], auto_run: int | None = None,
    book: "RequestBook | None" = None, reserved: GitReserved | None = None,
) -> Classified:
    """`book`: the history, read once per harvest by the caller (read here when None).
    `reserved`: what git runs as the user, likewise (read here when None, blocking).
    When git's configuration could not be read, no write is approved automatically."""

    if item.kind == "host":
        # The project list and the hosts already approved for this agent (as the turn sees them).
        if item.target in effective_hosts(store.coding_policy(), config):
            return Classified(item, "auto_approved", "Already allowed.")
        return Classified(item, "pending", _denied_note(store, config, item, auto_run, book))
    try:
        parts = writable_root_parts(item.target)
    except StorageError:
        return _auto_denied(item, NEVER_WRITABLE)
    # Nested metadata folders stay read-only too (P1a: nested .git/.delibra).
    if any(part.casefold() in RESERVED_SHARED_ROOTS for part in parts):
        return _auto_denied(item, NEVER_WRITABLE)
    relative = "/".join(parts)
    item = replace(item, target=relative)
    if reserved is None:
        reserved = git_reserved(store.project_path)
    if (held := reserved.overlapping(relative)) is not None:
        what = held.reason[0].upper() + held.reason[1:]
        return Classified(item, "auto_denied", f"{what} ({held.path}) can never be writable, "
                          "nor a folder holding it.", sensitive=True)
    try:
        found = resolve_project_entry(store.project_path, relative)
    except StorageError as exc:
        return _auto_denied(item, str(exc))
    if reserved.unreadable is not None:
        return Classified(item, "pending", HELD_NOTE, sensitive=sensitive_name(relative) is not None)
    scope = code_scope(store, config, global_roots, reserved=reserved)
    path = store.project_path.joinpath(*parts)
    if any(path == root or root in path.parents for root in (*scope.dirs, *scope.files)):
        return Classified(item, "auto_approved", "Already writable.")
    is_file = found[1] == "file" if found is not None else item.create == "file"
    if is_file and not FILE_ROOTS_SUPPORTED.get(config.agent, False):
        return Classified(item, "auto_denied",
                          f"Single files cannot be granted to {config.agent} agents; ask for a folder instead.")
    override = store.code_roots_override()
    defaults = global_roots if override is None else override
    if found is None and relative in defaults:
        return Classified(item, "auto_approved", "A default root for code execution; created.", create=True)
    return Classified(item, "pending", _denied_note(store, config, item, auto_run, book),
                      sensitive=sensitive_name(relative) is not None)


def _shorten(text: str) -> str:
    return text if len(text) <= SHOWN_TARGET_MAX else text[:SHOWN_TARGET_MAX] + "…"


def _auto_denied(item: Item, note: str) -> Classified:
    return Classified(replace(item, target=_shorten(item.target)), "auto_denied", _shorten(note))


def _denied_note(
    store: ProjectStore, config: SessionConfig, item: Item, auto_run: int | None, book: "RequestBook | None",
) -> str | None:
    """Asked again after a denial: the item waits for the user again, marked (user
    decision 2026-12-02); the continuation limit still bounds a loop."""

    if not denied_before(store, config, item, auto_run=auto_run, book=book):
        return None
    return "Denied earlier in this run." if auto_run is not None else "Denied earlier in this chat."


def denied_before(
    store: ProjectStore, config: SessionConfig, item: Item, *, auto_run: int | None = None,
    book: "RequestBook | None" = None,
) -> bool:
    """The user denied this kind and target to this agent in the same Auto run, or in
    chat since the agent's last chat approval: the agent is not asked twice."""

    book = RequestStore(store).load() if book is None else book
    mine = [request for request in book.requests
            if request.agent == config.id and request.auto_run == auto_run]
    decided = [entry for request in mine for entry in request.items if entry.decided_at is not None]
    since = "" if auto_run is not None else max(
        (entry.decided_at for entry in decided if entry.status in APPROVED), default="")
    return any(
        entry.status == "denied" and entry.kind == item.kind and entry.target == item.target
        and entry.decided_at >= since
        for entry in decided
    )


@dataclass
class AccessItem:
    kind: Literal["write", "host"]
    target: str
    reason: str
    create: Literal["folder", "file"] | None
    status: Status
    note: str | None = None
    sensitive: bool = False
    default_root: bool = False
    decided_at: str | None = None
    # A host that resolves to a private address (warn, never reject, as the project list).
    warning: str | None = None

    @classmethod
    def from_classified(cls, classified: Classified) -> "AccessItem":
        item = classified.item
        return cls(item.kind, item.target, item.reason, item.create, classified.status, classified.note,
                   classified.sensitive, classified.create)

    @classmethod
    def from_dict(cls, data: Any) -> "AccessItem":
        if not isinstance(data, dict) or data.get("kind") not in ("write", "host"):
            raise ValueError("access item is invalid")
        entry = cls(
            kind=data["kind"], target=_text(data, "target"), reason=_text(data, "reason"),
            create=data.get("create"), status=_text(data, "status"), note=_optional_text(data, "note"),
            sensitive=data.get("sensitive", False), default_root=data.get("default_root", False),
            decided_at=_optional_text(data, "decided_at"), warning=_optional_text(data, "warning"),
        )
        if entry.status not in STATUSES or entry.create not in (None, "folder", "file") \
                or type(entry.sensitive) is not bool or type(entry.default_root) is not bool:
            raise ValueError("access item is invalid")
        return entry

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "target": self.target, "reason": self.reason, "create": self.create,
                "status": self.status, "note": self.note, "sensitive": self.sensitive,
                "default_root": self.default_root, "decided_at": self.decided_at, "warning": self.warning}


@dataclass
class AccessRequest:
    id: str
    agent: str
    agent_name: str
    auto_run: int | None
    cycle: int | None
    round: int
    made_at: str
    blocking: bool
    items: list[AccessItem]

    @property
    def number(self) -> int:
        return int(self.id[1:])

    @property
    def pending(self) -> bool:
        return any(item.status == "pending" for item in self.items)

    @classmethod
    def from_dict(cls, data: Any) -> "AccessRequest":
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError("access request is invalid")
        request = cls(
            id=_text(data, "id"), agent=_text(data, "agent"), agent_name=_text(data, "agent_name"),
            auto_run=_optional_int(data, "auto_run"), cycle=_optional_int(data, "cycle"),
            round=_int(data, "round"), made_at=_text(data, "made_at"), blocking=data.get("blocking"),
            items=[AccessItem.from_dict(item) for item in data["items"]],
        )
        if not REQUEST_ID.fullmatch(request.id) or type(request.blocking) is not bool or not request.items:
            raise ValueError("access request is invalid")
        return request

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "agent": self.agent, "agent_name": self.agent_name, "auto_run": self.auto_run,
                "cycle": self.cycle, "round": self.round, "made_at": self.made_at, "blocking": self.blocking,
                "items": [item.to_dict() for item in self.items]}


@dataclass
class RequestBook:
    next_id: int = 1
    requests: list[AccessRequest] = field(default_factory=list)

    def find(self, request_id: str) -> AccessRequest:
        for request in self.requests:
            if request.id == request_id:
                return request
        raise NotFoundError(f"access request {request_id} not found")

    @classmethod
    def from_dict(cls, data: Any) -> "RequestBook":
        if not isinstance(data, dict) or data.get("format") != HISTORY_FORMAT or not isinstance(
            data.get("requests"), list
        ):
            raise ValueError(f"format is not {HISTORY_FORMAT}")
        book = cls(_int(data, "next_id"), [AccessRequest.from_dict(item) for item in data["requests"]])
        ids = [request.id for request in book.requests]
        if len(ids) != len(set(ids)) or any(request.number >= book.next_id for request in book.requests):
            raise ValueError("access request ids are inconsistent")
        return book

    def to_dict(self) -> dict[str, Any]:
        return {"format": HISTORY_FORMAT, "next_id": self.next_id,
                "requests": [request.to_dict() for request in self.requests]}


def render_view(book: RequestBook) -> bytes:
    """What agents read: each agent's newest requests with every item's latest status."""

    agents: dict[str, list[dict[str, Any]]] = {}
    for request in sorted(book.requests, key=lambda entry: entry.number, reverse=True):
        shown = agents.setdefault(request.agent_name, [])
        if len(shown) < VIEW_PER_AGENT:
            shown.append({
                "id": request.id, "blocking": request.blocking,
                "items": [{item.kind: item.target, "status": item.status, "note": item.note}
                          for item in request.items],
            })
    return (json.dumps({"format": VIEW_FORMAT, "agents": agents}, ensure_ascii=False, indent=1) + "\n").encode()


class RequestStore:
    """The project's access requests. Every caller that writes holds the project lock."""

    def __init__(self, store: ProjectStore) -> None:
        self.store = store
        self.history_path = store.root / "requests-history.json"
        self.view_path = store.root / "requests.json"

    def load(self) -> RequestBook:
        try:
            raw = load_owned_json_recover(self.history_path, self.store.root, missing=RequestBook().to_dict())
            return RequestBook.from_dict(raw)
        except ValueError as exc:
            raise StorageError(f"access requests history is invalid: {exc}") from exc

    def revision(self) -> str:
        """Changes whenever the history is rewritten; the page refreshes on a new one."""

        try:
            info = os.stat(self.history_path, follow_symlinks=False)
        except FileNotFoundError:
            return "0"
        return f"{info.st_size}-{info.st_mtime_ns}"

    def _save(self, book: RequestBook) -> None:
        # History first; a stale view is rewritten by the next save.
        atomic_write_json_recovery_pair(self.history_path, book.to_dict())
        self._write_view(book)

    def _write_view(self, book: RequestBook) -> None:
        atomic_write_bytes(self.view_path, render_view(book))

    def add(
        self, config: SessionConfig, *, auto_run: int | None, cycle: int | None, round_n: int,
        blocking: bool, classified: Sequence[Classified], warnings: Mapping[str, str] | None = None,
    ) -> AccessRequest:
        """`warnings`: where hosts resolve, when known already. RequestViewWriteError: saved, view behind."""

        items = [AccessItem.from_classified(entry) for entry in classified]
        for item in items:
            if item.default_root and item.status == "auto_approved":
                try:
                    _materialize(self.store.project_path, item)
                except StorageError as exc:
                    item.status, item.note, item.default_root = "auto_denied", f"Could not create it: {exc}", False
            if item.status != "pending":
                item.decided_at = utc_now()
            elif item.kind == "host":
                item.warning = (warnings or {}).get(item.target)
        book = self.load()
        request = AccessRequest(f"R{book.next_id}", config.id, config.name, auto_run, cycle, round_n, utc_now(),
                                blocking, items)
        book.next_id += 1
        book.requests.append(request)
        try:
            atomic_write_json_recovery_pair(self.history_path, book.to_dict())
        except StorageError:
            # The write has two steps. What readers find now decides: a request they see is saved.
            if request not in self.load().requests:
                raise
            LOGGER.warning("access request saved, but not in both copies of the history", exc_info=True)
        try:
            self._write_view(book)
        except (StorageError, OSError) as exc:
            raise RequestViewWriteError(request) from exc
        return request

    def decide(self, request_id: str, index: int, decision: str) -> AccessRequest:
        """One item's decision. Approval creates a missing path and writes the grant
        before the decision is recorded, so a recorded approval is always in effect."""

        if decision not in DECISIONS:
            raise ValueError(f"unknown decision {decision!r}")
        book = self.load()
        request = book.find(request_id)
        if not 0 <= index < len(request.items):
            raise NotFoundError(f"access request {request_id} has no item {index + 1}")
        item = request.items[index]
        if item.status != "pending":
            raise ConflictError(f"{request_id} item {index + 1} is already decided")
        if decision in APPROVED:
            _grant(self.store, request.agent, item, for_project=decision == "approved_project")
        item.status, item.decided_at = decision, utc_now()
        self._save(book)
        return request

    def note_host_warnings(self, warnings: Mapping[str, str]) -> None:
        """Record each waiting host item's resolution warning (shown in its row)."""

        book = self.load()
        changed = False
        for request in book.requests:
            for item in request.items:
                if item.kind == "host" and item.status == "pending" and item.target in warnings \
                        and item.warning != warnings[item.target]:
                    item.warning, changed = warnings[item.target], True
        if changed:
            self._save(book)

    def close_pending(self, note: str) -> None:
        """Every waiting item auto-denied with `note` (an adopted project's history may
        have been planted). An unreadable history is left alone: nothing in it is shown."""

        try:
            book = self.load()
        except StorageError:
            return
        changed = False
        for request in book.requests:
            for item in request.items:
                if item.status == "pending":
                    item.status, item.note, item.decided_at, changed = "auto_denied", note, utc_now(), True
        if changed:
            self._save(book)


def _waiting_hosts(requests: Sequence["AccessRequest"]) -> list[str]:
    return list(dict.fromkeys(
        item.target for request in requests for item in request.items
        if item.kind == "host" and item.status == "pending"
    ))


async def private_host_warnings(
    requests: Sequence["AccessRequest"], *, resolve: Callable[[str], list[str]] | None = None,
    timeout: float = HOST_CHECK_SECONDS,
) -> dict[str, str]:
    """Where each waiting host resolves, as the project network form checks it: off the
    event loop in a pool of its own (a hung lookup keeps its thread, never one the rest
    of the app needs), at most `HOSTS_CHECKED_PER_HARVEST` hosts, all within one
    `timeout`; a host not looked up says so. Call outside locks."""

    hosts = _waiting_hosts(requests)
    warnings = await look_up_hosts(hosts[:HOSTS_CHECKED_PER_HARVEST], resolve=resolve, timeout=timeout)
    return warnings | {host: f"Not checked where {host} resolves (too many hosts at once)"
                       for host in hosts[HOSTS_CHECKED_PER_HARVEST:]}


async def look_up_hosts(
    hosts: Sequence[str], *, resolve: Callable[[str], list[str]] | None = None, timeout: float = HOST_CHECK_SECONDS,
    wanted: Callable[[], bool] = lambda: True, begun: set[str] | None = None,
) -> dict[str, str]:
    """Warnings as `private_host_warnings`, for different host names. No lookup starts after the time is up or
    the caller is cancelled, or once `wanted` (asked from the pool's threads) says no. `begun` gets the hosts
    whose lookup started; it is final when this ends, also when it ends by cancellation."""

    gate, begun, ended = threading.Lock(), set() if begun is None else begun, False

    def check(host: str) -> list[str]:
        with gate:  # what starts is counted, and nothing starts after the count
            if ended or not wanted():
                return []
            begun.add(host)
        return private_resolution_warnings([host], resolve=resolve or system_resolve)

    if not hosts:
        return {}
    warnings: dict[str, str] = {}
    loop = asyncio.get_running_loop()
    lookups = {host: loop.run_in_executor(_HOST_LOOKUPS, check, host) for host in hosts}
    try:
        done, _ = await asyncio.wait(lookups.values(), timeout=timeout)
    finally:
        with gate:
            ended = True
        for lookup in lookups.values():
            lookup.cancel()  # a queued lookup leaves the pool; a running one ends on its own
    for host, lookup in lookups.items():
        if lookup not in done:
            warnings[host] = (f"Could not check where {host} resolves (DNS timed out)" if host in begun
                              else f"Not checked where {host} resolves (earlier lookups are still running)")
        elif lookup.exception() is None and (found := lookup.result()):
            warnings[host] = found[0]
    return warnings


def grant_owners(store: ProjectStore, agent_id: str) -> list[str]:
    """Whose config an agent's grant goes to. A workflow runs copies of the agent: the grant is the
    agent's own too, and first, so its settings always show it and removing it reaches the copies."""

    try:
        copied = store.load_session(agent_id).workflow
    except NotFoundError:
        copied = None
    return [agent_id] if copied is None else [copied.source_id, agent_id]


def _grant(store: ProjectStore, agent_id: str, item: AccessItem, *, for_project: bool) -> None:
    if item.kind == "host":
        if for_project:
            policy = store.coding_policy()
            if item.target not in policy.network_allowlist:
                warnings = [*policy.network_warnings, *([item.warning] if item.warning else [])]
                store.set_network_allowlist([*policy.network_allowlist, item.target],
                                            warnings=list(dict.fromkeys(warnings)))
        else:
            for owner in grant_owners(store, agent_id):
                store.update_session_grants(owner, lambda config: config.code_hosts.extend(
                    [item.target] if item.target not in config.code_hosts else []))
        return
    normalize_code_grants([item.target], reserved=git_reserved(store.project_path).folders)
    agent = store.load_session(agent_id).agent
    _materialize(store.project_path, item)
    found = resolve_project_entry(store.project_path, item.target)
    if found is None:
        raise StorageError(f"{item.target!r} does not exist")
    if found[1] == "file" and not files_supported(agent):
        raise StorageError(f"Single files cannot be granted to {agent} agents; ask for a folder instead.")
    if for_project:
        policy = store.coding_policy()
        policy.code_grants = normalize_code_grants([*policy.code_grants, item.target])
        store.replace_coding_policy(policy)
    else:
        def add(config: SessionConfig) -> None:
            config.code_grants = normalize_code_grants([*config.code_grants, item.target])

        for owner in grant_owners(store, agent_id):
            store.update_session_grants(owner, add)


def _materialize(project: Path, item: AccessItem) -> None:
    """Create a missing approved path (Codex review S2): a folder one symlink-free level
    at a time, a file empty and exclusively beside an existing parent."""

    if resolve_project_entry(project, item.target) is not None:
        return
    if item.create != "file":
        ensure_project_subdirectory(project, item.target)
        return
    parts = writable_root_parts(item.target)
    if first_unsafe_writable_root_character(str(project.joinpath(*parts))) is not None:
        raise StorageError(f"{item.target!r} has characters no permission rule can express")
    try:
        with open_project_directory(project, parts[:-1]) as parent:
            descriptor = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644,
                                 dir_fd=parent)
            os.close(descriptor)
    except ProjectFileDisplayError as exc:
        raise StorageError(f"{item.target!r}: create the folder first") from exc
    except FileExistsError:
        pass  # created meanwhile; the caller resolves what is there
    except OSError as exc:
        raise StorageError(f"{item.target!r} cannot be created: {exc.strerror}") from exc


def _text(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if type(value) is not str:
        raise ValueError(f"{key} must be text")
    return value


def _optional_text(data: dict[str, Any], key: str) -> str | None:
    return None if data.get(key) is None else _text(data, key)


def _int(data: dict[str, Any], key: str) -> int:
    value = data.get(key)
    if type(value) is not int or value < 0:
        raise ValueError(f"{key} must be a non-negative integer")
    return value


def _optional_int(data: dict[str, Any], key: str) -> int | None:
    return None if data.get(key) is None else _int(data, key)


# Why each request-only name is marked sensitive (design decision 6).
_SECRETS = frozenset({".env", ".envrc", ".npmrc", ".pypirc", "pip.conf"})
_OUTSIDE_SANDBOX = frozenset({".github", ".vscode", ".idea", ".devcontainer", ".pre-commit-config.yaml",
                              ".husky", ".githooks"})
# Hook managers' config and script names (lefthook, simple-git-hooks), by prefix.
_OUTSIDE_SANDBOX_PREFIXES = ("lefthook.", "lefthook-local.", ".lefthook", "simple-git-hooks.", ".simple-git-hooks.")
OUTSIDE_SANDBOX_REASON = "runs outside the sandbox (CI, editors, hooks)"


def sensitive_reason(target: str) -> str | None:
    """Why a write target deserves a look: a request-only name anywhere in its path."""

    name = sensitive_name(target)
    if name is None:
        return None
    if name in _SECRETS or name.startswith(".env."):
        return "may hold secrets"
    if name in _OUTSIDE_SANDBOX or name.startswith(_OUTSIDE_SANDBOX_PREFIXES):
        return OUTSIDE_SANDBOX_REASON
    return "instructs future agent sessions"


DECISION_LABELS = {
    "pending": "not decided yet", "approved_agent": "approved for this agent",
    "approved_project": "approved for the project", "denied": "denied",
    "auto_approved": "approved", "auto_denied": "denied",
}


def _one_line(text: str) -> str:
    """Line breaks and other unprintable characters written as escapes."""

    return "".join(char if char.isprintable() else json.dumps(char)[1:-1] for char in text)


def _decisions(requests: Sequence[AccessRequest]) -> tuple[str, str]:
    """A target is the agent's own text in a message the agent trusts: quoted and on one
    line, it cannot pass for a heading or a request of the user."""

    decisions = "; ".join(
        f"{_one_line(json.dumps(item.target, ensure_ascii=False))} ({item.kind}): "
        + (_one_line(item.note) if item.status.startswith("auto_") and item.note else DECISION_LABELS[item.status])
        for request in requests for item in request.items
    )
    return ", ".join(request.id for request in requests), decisions


def decisions_prompt(prompts: Prompts, requests: Sequence[AccessRequest]) -> str:
    """The editable `access_continue` text: every item and its decision (an Auto
    continuation appends the output tail and changed files)."""

    ids, decisions = _decisions(requests)
    return prompts.render("access_continue", request_id=ids, decisions=decisions)


def chat_continuation_prompt(prompts: Prompts, request: AccessRequest) -> str:
    """The editable `access_continue_chat` text: the decisions, then the round whose
    work continues. Nothing else follows: a native resume has the conversation, and
    a stateless reply is staged the newest rounds (user decision 2026-12-03)."""

    ids, decisions = _decisions([request])
    return prompts.render("access_continue_chat", request_id=ids, decisions=decisions, round=str(request.round))


def continuation_prompt(prompts: Prompts, requests: Sequence[AccessRequest]) -> str:
    """An Auto continuation turn: the decisions. The continued turn's output and changed
    files are agents' text, so they stay in the material file (AP1)."""

    return decisions_prompt(prompts, requests)


@dataclass(frozen=True)
class TurnSpools:
    requests: Path
    commits: Path
    commit_results: Path


def turn_spool_paths(workspace: Path) -> TurnSpools:
    return TurnSpools(workspace / REQUESTS_DIR / OUTBOX, workspace / COMMITS_DIR / OUTBOX,
                      workspace / COMMITS_DIR / RESULTS)


def clear_turn_spools(workspace: Path) -> None:
    """A turn on Delibra's tools: nowhere to write request files, and none from an earlier turn."""

    clear_spool(workspace, REQUESTS_DIR, OUTBOX)
    clear_spool(workspace, COMMITS_DIR, OUTBOX, extra_names=(RESULTS,))


def turn_spool_dirs(workspace: Path) -> tuple[tuple[str, Path], ...]:
    spools = turn_spool_paths(workspace)
    return (("access", spools.requests), ("commit", spools.commits))


def prepare_turn_spools(workspace: Path) -> TurnSpools:
    """Empty request and commit spools for a code-execution turn; a previous turn's
    files are dropped and a planted symlink is replaced, never followed."""

    prepare_spool(workspace, REQUESTS_DIR, OUTBOX)
    prepare_spool(workspace, COMMITS_DIR, OUTBOX)
    prepare_spool(workspace, COMMITS_DIR, RESULTS)
    return turn_spool_paths(workspace)


@dataclass
class AccessTurn:
    """One code-execution turn's request spool, harvested mid-turn and at its end.
    Callers hold the project lock around each harvest."""

    store: ProjectStore
    spool_dir: Path
    session_id: str
    auto_run: int | None
    cycle: int | None
    round_n: int
    global_roots: list[str]
    requests: list[AccessRequest] = field(default_factory=list)
    on_saved: Callable[[AccessRequest], object] | None = None  # the user's notice; never raises
    _warnings: dict[str, None] = field(default_factory=dict)
    _consumed: set[tuple[str, str]] = field(default_factory=set)
    _unparsed: dict[str, tuple[int, int]] = field(default_factory=dict)
    _held: dict[int, int] = field(default_factory=dict)  # id(batch) -> its items, for `room_for`
    # Tool calls' host lookups: how many were started, also for calls that were not saved, and what they found.
    _lookups: int = 0
    _looked_up: dict[str, str | None] = field(default_factory=dict)
    _book: RequestBook | None = None
    _reserved: GitReserved | None = None

    @property
    def warnings(self) -> list[str]:
        return list(self._warnings)

    def warn(self, text: str) -> None:
        self._warnings.setdefault(text, None)

    def harvest(self, *, final: bool, reserved: GitReserved | None = None) -> list[AccessRequest]:
        """Store every complete request file; never raises. Mid-turn, an unparsable
        file may still be being written, so it waits until it changes. `reserved`:
        what git runs as the user, read by the caller off the event loop (read here,
        blocking, at most once per harvest, when None)."""

        try:
            entries = scan_spool(self.spool_dir)
        except (OutboxError, OSError) as exc:
            self.warn(f"access requests outbox unreadable: {exc}")
            return []
        present = {entry.name for entry in entries}  # what is kept about a file goes with it
        self._unparsed = {name: seen for name, seen in self._unparsed.items() if name in present}
        added: list[AccessRequest] = []
        self._book = None  # the history, read once per harvest for the "denied earlier" checks
        self._reserved = reserved
        for entry in entries:
            if not entry.valid:
                if final:
                    self._remove(entry.name)
                continue
            if not final and self._unparsed.get(entry.name) == entry.signature:
                continue
            saved = self._take(entry, final=final)
            if saved is False:
                break
            if saved is not None:
                added.append(saved)
        return added

    def _take(self, entry: SpoolEntry, *, final: bool) -> AccessRequest | None | Literal[False]:
        """Store one file; None when it held nothing to store, False when the store failed."""

        try:
            data = read_spool_file(self.spool_dir, entry.name)
        except (OutboxError, OSError) as exc:
            self._reject(entry.name, str(exc))
            return None
        if data is None:
            return None
        consumed = (entry.name, sha256(data).hexdigest())
        if consumed in self._consumed:
            self._remove(entry.name)
            return None
        if len(data) > SPOOL_FILE_MAX_BYTES:
            self._reject(entry.name, f"larger than {SPOOL_FILE_MAX_BYTES} bytes")
            return None
        try:
            batch = parse_request(data)
        except TooManyItemsError:
            self.warn(OVER_CAP)
            self._remove(entry.name)
            return None
        except RequestFileError as exc:
            if final:
                self._reject(entry.name, str(exc))
            else:
                self._unparsed[entry.name] = entry.signature
            return None
        if self.over_cap(batch) is not None:
            self._remove(entry.name)
            return None
        try:
            request = self._save(batch)
        except StorageError:
            LOGGER.exception("could not save access request %s", entry.name)
            self.warn(STORE_UNAVAILABLE)
            return False
        self._consumed.add(consumed)
        self._remove(entry.name)
        return request

    def over_cap(self, batch: Batch) -> str | None:
        """Why this request is not taken, counting the calls still being looked up. The turn warns once."""

        if len(self.requests) + len(self._held) >= FILES_PER_TURN:
            over = f"more than {FILES_PER_TURN} access requests in one turn"
        elif (sum(len(request.items) for request in self.requests) + sum(self._held.values())
                + len(batch.items) > ITEMS_PER_TURN):
            over = f"more than {ITEMS_PER_TURN} items in one turn"
        else:
            return None
        self.warn(OVER_CAP)
        return over

    @contextmanager
    def room_for(self, batch: Batch) -> Iterator[None]:
        """A tool call's place under the limits, from before its host lookups until it is saved or given up."""

        if (over := self.over_cap(batch)) is not None:
            raise RequestFileError(over)
        self._held[id(batch)] = len(batch.items)
        try:
            yield
        finally:
            self._held.pop(id(batch), None)

    async def host_warnings(self, batch: Batch, wanted: Callable[[], bool]) -> dict[str, str]:
        """Where a tool call's hosts resolve. A turn starts at most ITEMS_PER_TURN lookups, however many
        saves fail; a host it knows is not looked up again. One whose lookup never started costs nothing and
        is looked up by the next call. Nothing is kept once `wanted` says no."""

        names = list(dict.fromkeys(item.target for item in batch.items if item.kind == "host"))
        new = [name for name in names if name not in self._looked_up]
        if self._lookups + len(new) > ITEMS_PER_TURN:
            self.warn(OVER_CAP)
            raise RequestFileError(f"more than {ITEMS_PER_TURN} host lookups in one turn")
        started: set[str] = set()
        self._lookups += len(new)  # held for calls at the same time, then only what was started
        try:
            found = await look_up_hosts(new, wanted=wanted, begun=started)
        finally:  # also when the call is cancelled
            self._lookups -= len(new) - len(started)
        if not wanted():
            return {}
        self._looked_up.update((name, found.get(name)) for name in started)
        known = {name: warning for name in names if (warning := self._looked_up.get(name)) is not None}
        return found | known

    def accept(self, batch: Batch, reserved: GitReserved | None, warnings: Mapping[str, str]) -> AccessRequest:
        """One tool call, under the project lock and with `room_for` it: judged and saved exactly as a file."""

        self._book, self._reserved = None, reserved
        try:
            request = self._save(batch, warnings)
        except StorageError:
            self.warn(STORE_UNAVAILABLE)
            raise
        self._held.pop(id(batch), None)  # counted as saved from here
        return request

    def _save(self, batch: Batch, warnings: Mapping[str, str] | None = None) -> AccessRequest:
        config = self.store.load_session(self.session_id)
        if self._book is None:
            self._book = RequestStore(self.store).load()
        if self._reserved is None:
            self._reserved = git_reserved(self.store.project_path)
        if self._reserved.unreadable is not None and any(item.kind == "write" for item in batch.items):
            self.warn(f"{GIT_UNREADABLE} ({self._reserved.unreadable})")
        classified = [classify(self.store, config, item, global_roots=self.global_roots, auto_run=self.auto_run,
                               book=self._book, reserved=self._reserved) for item in batch.items]
        try:
            request = RequestStore(self.store).add(config, auto_run=self.auto_run, cycle=self.cycle,
                                                   round_n=self.round_n, blocking=batch.blocking,
                                                   classified=classified, warnings=warnings)
        except RequestViewWriteError as exc:  # saved: counted once, and a retry must not save it again
            LOGGER.warning("access request saved but its view was not", exc_info=True)
            self.warn(VIEW_STALE)
            request = exc.saved
        self.requests.append(request)
        if self.on_saved is not None:
            self.on_saved(request)
        return request

    def _reject(self, name: str, reason: str) -> None:
        self.warn(f"access request {name}: {reason}")
        self._remove(name)

    def _remove(self, name: str) -> None:
        self._unparsed.pop(name, None)
        try:
            remove_spool_entry(self.spool_dir, name)
        except (OutboxError, OSError):
            LOGGER.warning("could not remove access request file %s", name, exc_info=True)

