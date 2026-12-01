"""One shared, read-only skills folder per mode (user decision 2026-11-02).

`.delibra/skills/code/` serves code-execution agents; `.delibra/skills/chat/` serves
chat turns and discussion runs. Beside each folder sit `<mode>-index.md` and
`<mode>.sha256`. A rewrite builds the new folder beside the old one and swaps
it in when complete; the digest is removed just before the swap and written
last, so a crash during the swap makes the next refresh rewrite everything.
Callers that rewrite hold the project lock (no other writer) at a moment no
turn reads the folder: Auto between turns, chat on an idle send. Others pass
`rewrite=False`. Every failure, OSError included, surfaces as StorageError.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import shutil
from typing import Literal, Sequence

from app.coding import CodingPolicyError, read_skill_library, render_skill_index
from app.prompts import BUILT_IN, Prompts
from app.storage import (
    StorageError,
    _assert_no_symlink_components,
    _check_skill_destination,
    atomic_write_bytes,
    ensure_owned_directory,
)

SkillMode = Literal["code", "chat"]


@dataclass(frozen=True)
class SkillSnapshot:
    index: bytes
    # Content digest of every listed file (destination + sha256 of its bytes);
    # "" when a stale folder was kept and its digest is unknown.
    digest: str


def skills_root(delibra_root: Path) -> Path:
    return delibra_root / "skills"


def skill_folder(delibra_root: Path, mode: SkillMode) -> Path:
    return skills_root(delibra_root) / mode


def skill_index_path(delibra_root: Path, mode: SkillMode) -> Path:
    return skills_root(delibra_root) / f"{mode}-index.md"


def _digest_path(delibra_root: Path, mode: SkillMode) -> Path:
    return skills_root(delibra_root) / f"{mode}.sha256"


def _library_digest(library: list[tuple[str, str, bytes]]) -> str:
    hasher = sha256()
    for _source, destination, contents in library:
        hasher.update(f"{destination}\0{sha256(contents).hexdigest()}\n".encode())
    return hasher.hexdigest()


def _read_digest(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii")
    except (FileNotFoundError, UnicodeDecodeError):
        return None


def read_skill_index(delibra_root: Path, mode: SkillMode) -> bytes | None:
    path = skill_index_path(delibra_root, mode)
    if not os.path.lexists(skills_root(delibra_root)):
        return None  # no skills folder has ever been written
    _assert_no_symlink_components(path, delibra_root, allow_missing_leaf=True)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def sync_folder(folder: Path, files: list[tuple[str, bytes]]) -> None:
    """Make `folder` hold exactly `files` (relative path, contents)."""

    wanted: set[Path] = set()
    for relative, contents in files:
        _check_skill_destination(relative)
        target = folder / relative
        for parent in reversed(target.parents):
            if parent.is_relative_to(folder) and parent != folder:
                ensure_owned_directory(parent, folder)
        _assert_no_symlink_components(target, folder, allow_missing_leaf=True)
        atomic_write_bytes(target, contents)
        wanted.add(target)
    for current, directories, names in os.walk(folder, topdown=False, followlinks=False):
        here = Path(current)
        for name in names:
            if here / name not in wanted:
                (here / name).unlink()
        for name in directories:
            child = here / name
            if child.is_symlink():
                child.unlink()
            elif not any(child.iterdir()):
                child.rmdir()


def refresh_skill_folder(
    delibra_root: Path,
    mode: SkillMode,
    paths: list[str],
    *,
    rewrite: bool = True,
    max_index_bytes: int | None = None,
    extra: Sequence[tuple[str, bytes]] = (),
) -> SkillSnapshot | None:
    """Check `paths` now, always, and bring the mode's folder in line with them.

    With `rewrite=False` another turn may be reading the folder, so nothing is
    written: a stale folder is offered as it is, and with no index there is
    nothing consistent to offer (None; the next idle send rewrites). The list
    is still read and checked, so a removed or symlinked file is refused.

    A rewrite is all or nothing: the new folder is built beside the old one and
    swapped in only when complete; an index over `max_index_bytes` or a failed
    copy raises StorageError with the old folder, index and digest untouched.
    `extra` (destination, contents) files, such as code-execution guidance,
    are copied too and count in the digest; the index lists only skills and
    top-level files, so files in a subfolder stay out of it.
    """

    root = ensure_owned_directory(skills_root(delibra_root), delibra_root)
    if mode == "code" and rewrite:
        _migrate_code_folder(root)
    folder = skill_folder(delibra_root, mode)
    index_path = skill_index_path(delibra_root, mode)
    digest_path = _digest_path(delibra_root, mode)
    if not paths and not extra:
        if rewrite:
            try:
                retired = _retire(root, folder, mode)
                digest_path.unlink(missing_ok=True)
                index_path.unlink(missing_ok=True)
            except OSError as exc:
                raise StorageError(f"skills could not be removed: {exc}") from exc
            if retired is not None:
                shutil.rmtree(retired, ignore_errors=True)
        return None
    try:
        library = read_skill_library(paths) if paths else []
    except CodingPolicyError as exc:
        raise StorageError(f"Skill file changed or is unavailable: {exc}") from exc
    taken = {destination for _source, destination, _contents in library}
    for destination, _contents in extra:
        if destination in taken or destination.split("/")[0] in {d.split("/")[0] for d in taken}:
            raise StorageError(f"a skill folder clashes with {destination!r}; rename the skill folder")
    index = render_skill_index(library, folder)
    library = [*library, *(("", destination, contents) for destination, contents in extra)]
    digest = _library_digest(library)
    current = _read_digest(digest_path)
    if current == digest and folder.is_dir() and read_skill_index(delibra_root, mode) == index:
        return SkillSnapshot(index, digest)
    if not rewrite:
        shown = read_skill_index(delibra_root, mode)
        return SkillSnapshot(shown, current or "") if shown is not None else None
    if max_index_bytes is not None and len(index) > max_index_bytes:
        raise StorageError(f"the skills index would exceed {max_index_bytes} bytes")
    staging = root / f".{mode}-staging"
    try:
        _clear(root, staging)
        ensure_owned_directory(staging, root)
        sync_folder(staging, [(destination, contents) for _source, destination, contents in library])
    except (OSError, StorageError) as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise StorageError(f"skills could not be copied: {exc}") from exc
    # Commit. The digest goes first, so a crash from here on makes the next
    # refresh rewrite everything (as before this change).
    try:
        digest_path.unlink(missing_ok=True)
        retired = _retire(root, folder, mode)
        try:
            os.rename(staging, folder)
        except OSError:
            if retired is not None:
                os.rename(retired, folder)  # put the old folder back
            raise
        atomic_write_bytes(index_path, index)
        atomic_write_bytes(digest_path, digest.encode("ascii"))
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise StorageError(f"skills could not be swapped in: {exc}") from exc
    if retired is not None:
        shutil.rmtree(retired, ignore_errors=True)
    return SkillSnapshot(index, digest)


def _migrate_code_folder(root: Path) -> None:
    legacy = root / "build"
    if not legacy.exists() or os.path.lexists(root / "code"):
        return
    _assert_no_symlink_components(legacy, root, allow_missing_leaf=False)
    if not legacy.is_dir():
        raise StorageError("legacy skills folder is not a directory")
    # Publish the folder last. A retry can finish a partially migrated pair.
    try:
        for suffix in ("-index.md", ".sha256", ""):
            source, target = root / f"build{suffix}", root / f"code{suffix}"
            if not os.path.lexists(source):
                continue
            _assert_no_symlink_components(source, root, allow_missing_leaf=False)
            if not os.path.lexists(target):
                os.replace(source, target)
    except OSError as exc:
        raise StorageError(f"legacy skills could not be migrated: {exc}") from exc


def _clear(root: Path, path: Path) -> Path:
    """Remove a leftover staging/retired directory from an interrupted refresh."""

    _assert_no_symlink_components(path, root, allow_missing_leaf=True)
    if path.exists():
        shutil.rmtree(path)
    return path


def _retire(root: Path, folder: Path, mode: SkillMode) -> Path | None:
    """Move the live folder aside (one rename); returns where it went, or None."""

    _assert_no_symlink_components(folder, root, allow_missing_leaf=True)
    if not folder.exists():
        return None
    retired = _clear(root, root / f".{mode}-retired")
    os.rename(folder, retired)
    return retired


def chat_skills_note(index_path: Path, *, prompts: Prompts = BUILT_IN) -> str:
    return prompts.render("chat_skills", index_path=index_path.as_posix())
