"""Material a continuation turn inherits from the turn it continues (P2)."""

from __future__ import annotations

import os
from pathlib import Path


# Delibra owns only the root `.delibra` and the environment folder; same-named
# directories deeper down are project code. `.git` is skipped at every depth
# (nested repositories and submodules).
SKIPPED_EVERYWHERE = frozenset({".git"})
SKIPPED_AT_ROOT = frozenset({".delibra"})
MAX_SCANNED_ENTRIES = 50_000
# Only the tail of the continued turn's output: the end is where it stopped.
CONTINUATION_OUTPUT_LIMIT = 65_536


def modified_files_since(
    root: Path,
    since_epoch: float,
    limit: int = 200,
    max_entries: int = MAX_SCANNED_ENTRIES,
    *,
    env_dir: str = "envs",
) -> list[str]:
    """Paths changed since a turn started, for the turn that continues it.

    Bounded twice, by `limit` reported paths and `max_entries` walked
    entries: a large tree must not stall a continuation. `os.scandir` streams
    entries, where `os.walk` would list a whole directory before any budget
    check. Symlinks are never followed or listed.
    """

    found: list[str] = []
    scanned = 0
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if scanned >= max_entries:
                        return sorted(found) + [
                            f"... (scan stopped after {max_entries} entries)"
                        ]
                    scanned += 1
                    if entry.name in SKIPPED_EVERYWHERE or (
                        directory == root and entry.name in SKIPPED_AT_ROOT
                    ) or Path(entry.path).relative_to(root).as_posix() == env_dir:
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                        elif (
                            entry.is_file(follow_symlinks=False)
                            and entry.stat(follow_symlinks=False).st_mtime > since_epoch
                        ):
                            found.append(Path(entry.path).relative_to(root).as_posix())
                            if len(found) > limit:
                                return sorted(found[:limit]) + ["... (truncated)"]
                    except OSError:
                        continue
        except OSError:
            continue
    return sorted(found)


def render_continuation(output: bytes, files: list[str], *, whole: bool = False) -> str:
    """The continued turn's output (its tail unless `whole`) and the project files it changed."""

    listing = "\n".join(f"- {item}" for item in files) or "- none"
    tail = output if whole else output[-CONTINUATION_OUTPUT_LIMIT:]
    note = "" if whole else f" (its last {CONTINUATION_OUTPUT_LIMIT // 1024} KiB at most)"
    return (
        f"\n\nOutput of that turn{note}:\n\n{tail.decode('utf-8', errors='replace')}"
        f"\n\nProject files modified during that turn:\n{listing}\n"
    )
