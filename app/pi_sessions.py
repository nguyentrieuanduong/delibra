"""Pi's own session files: one folder per server, project and agent, outside every project."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import shutil

from app.storage import StorageError, ensure_owned_directory

LOGGER = logging.getLogger(__name__)
HEADER_MAX = 64 * 1024
PATH_MAX = 1024  # macOS, for F_GETPATH
_SESSION = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
_SERVER, _ID = re.compile(r"server-[0-9a-f]{32}\Z"), re.compile(r"[0-9a-f]{32}\Z")


def folder(home: Path, server: str, project: str, agent: str) -> Path:
    if not (_SERVER.match(server) and _ID.match(project) and _ID.match(agent)):
        raise ValueError("invalid id for a Pi session")
    place = home = home.resolve()
    for name in ("providers", "pi", "sessions", server, project, agent):
        place = ensure_owned_directory(place / name, home)
    return place


def _name_on_disk(folder: Path) -> str:
    """As the system reports a working folder, which is what Pi writes down and compares. macOS opens a folder by other
    capitals and accent forms too, and `resolve` keeps those the path was given with."""

    if not hasattr(fcntl, "F_GETPATH"):
        return str(folder.resolve())
    opened = os.open(folder, os.O_RDONLY)
    try:
        return os.fsdecode(fcntl.fcntl(opened, fcntl.F_GETPATH, bytes(PATH_MAX)).split(b"\0", 1)[0])
    finally:
        os.close(opened)


def found(place: Path, session: str, workspace: Path) -> bool:
    """Whether Pi would continue this session. It looks only among those made in its working folder; for any other id
    it starts an empty chat with that id and reports no error, so a moved project would lose its chat unnoticed."""

    if not _SESSION.match(session):
        return False
    for file in place.glob(f"*_{session}.jsonl"):
        try:
            if file.is_symlink():
                continue
            with file.open("rb") as text:
                header = json.loads(text.readline(HEADER_MAX))
            if header["id"] == session and header["cwd"] == _name_on_disk(workspace):
                return True
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            continue
    return False


def keep_only(place: Path, session: str | None) -> None:
    """Clear, Compact, a reset or changed access leave files behind that no agent refers to."""

    for file in place.iterdir():
        if session is None or not file.name.endswith(f"_{session}.jsonl"):
            shutil.rmtree(file, ignore_errors=True) if file.is_dir() and not file.is_symlink() else file.unlink(missing_ok=True)


def forget(home: Path, *, server: str | None = None, project: str | None = None, agent: str | None = None) -> None:
    """Remove every session of these. Failing to is no reason to refuse what the user did: the next start tries again."""

    for place, ids in list(_agents(home)):
        if all(wanted in (None, item) for wanted, item in zip((server, project, agent), ids, strict=True)):
            shutil.rmtree(place, ignore_errors=True)


def sweep(home: Path, session_of: Callable[[str, str, str], str | None]) -> None:
    """At startup: only what an agent still refers to stays. `session_of` gets the server, project and agent."""

    for place, ids in list(_agents(home)):
        try:
            session = session_of(*ids)
            if session is None:
                shutil.rmtree(place, ignore_errors=True)
            else:
                keep_only(place, session)
        except (StorageError, OSError) as exc:  # the agent can't be read now; its chat may still be needed
            LOGGER.warning("Old Pi sessions in %s were not removed: %s", place, exc)


def _agents(home: Path) -> Iterator[tuple[Path, tuple[str, str, str]]]:
    root = home / "providers" / "pi" / "sessions"
    if any(part.is_symlink() for part in (root, root.parent, root.parent.parent)):
        return
    for server in _folders(root, _SERVER):
        for project in _folders(server, _ID):
            for agent in _folders(project, _ID):
                yield agent, (server.name, project.name, agent.name)


def _folders(root: Path, name: re.Pattern[str]) -> list[Path]:
    try:
        return [item for item in root.iterdir() if name.match(item.name) and item.is_dir() and not item.is_symlink()]
    except OSError:
        return []
