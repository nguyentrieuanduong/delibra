"""Access requests from agents with code execution (design 2026-11-24, P2)."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Literal

from app.code_execution import FILE_ROOTS_SUPPORTED, code_scope, request_only
from app.coding import CodingPolicyError, normalize_network_allowlist
from app.models import SessionConfig
from app.storage import (
    RESERVED_SHARED_ROOTS,
    ProjectStore,
    StorageError,
    resolve_project_entry,
    writable_root_parts,
)

ITEMS_PER_FILE = 32
ITEMS_PER_TURN = 64
FILES_PER_TURN = 8
REASON_MAX = 500
Status = Literal["pending", "approved_agent", "approved_project", "denied", "auto_approved", "auto_denied"]
NEVER_WRITABLE = "This path can never be writable."


class RequestFileError(ValueError):
    """A request file broke its contract; the turn records a warning."""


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
    if not isinstance(data, dict) or set(data) - {"access", "blocking"} or "access" not in data:
        raise RequestFileError('expected {"access": [...], "blocking": bool}')
    entries, blocking = data["access"], data.get("blocking", True)
    if type(blocking) is not bool:
        raise RequestFileError("blocking must be true or false")
    if not isinstance(entries, list) or not 1 <= len(entries) <= ITEMS_PER_FILE:
        raise RequestFileError(f"access must list 1 to {ITEMS_PER_FILE} items")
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
    if kind == "host":
        try:
            target = normalize_network_allowlist([target])[0]
        except CodingPolicyError as exc:
            raise RequestFileError(f"host {target!r}: {exc}") from exc
    return Item(kind, target, reason.strip(), create if kind == "write" else None)


def classify(store: ProjectStore, config: SessionConfig, item: Item, *, global_roots: list[str]) -> Classified:
    if item.kind == "host":
        if item.target in store.coding_policy().network_allowlist:
            return Classified(item, "auto_approved", "Already allowed.")
        return Classified(item, "pending")
    try:
        parts = writable_root_parts(item.target)
    except StorageError:
        return Classified(item, "auto_denied", NEVER_WRITABLE)
    # Nested metadata folders stay read-only too (P1a: nested .git/.delibra).
    if any(part.casefold() in RESERVED_SHARED_ROOTS for part in parts):
        return Classified(item, "auto_denied", NEVER_WRITABLE)
    relative = "/".join(parts)
    item = replace(item, target=relative)
    try:
        found = resolve_project_entry(store.project_path, relative)
    except StorageError as exc:
        return Classified(item, "auto_denied", str(exc))
    scope = code_scope(store, config, global_roots)
    path = store.project_path.joinpath(*parts)
    if any(path == root or root in path.parents for root in (*scope.dirs, *scope.files)):
        return Classified(item, "auto_approved", "Already writable.")
    is_file = found[1] == "file" if found is not None else item.create == "file"
    if is_file and not FILE_ROOTS_SUPPORTED.get(config.agent, False):
        return Classified(item, "auto_denied",
                          f"Single files cannot be granted to {config.agent} agents; ask for a folder instead.")
    if denied_before(store, config, item):
        return Classified(item, "auto_denied", "Denied earlier.")
    override = store.code_roots_override()
    defaults = global_roots if override is None else override
    if found is None and relative in defaults:
        return Classified(item, "auto_approved", "A default root for code execution; created.", create=True)
    return Classified(item, "pending", sensitive=request_only(relative))


def denied_before(store: ProjectStore, config: SessionConfig, item: Item) -> bool:
    """Whether the user already denied this target to this agent (the request store comes in Task 2)."""

    return False
