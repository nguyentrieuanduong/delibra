from __future__ import annotations

from pathlib import Path

import pytest

from app.skill_folders import (
    read_skill_index,
    refresh_skill_folder,
    skill_folder,
    skill_index_path,
    sync_folder,
)
from app.storage import OwnershipError, StorageError


def _suite(root: Path) -> list[str]:
    skill = root / "vi-humanize" / "SKILL.md"
    (skill.parent / "references").mkdir(parents=True)
    skill.write_text("---\nname: vi-humanize\ndescription: Viết tự nhiên.\n---\n")
    (skill.parent / "references" / "r.md").write_text("ref\n")
    return [str(skill), str(skill.parent / "references" / "r.md")]


def _delibra(tmp_path: Path) -> Path:
    root = tmp_path / "project" / ".delibra"
    root.mkdir(parents=True)
    return root


def test_a_refresh_copies_the_list_and_writes_index_and_digest_last(tmp_path: Path) -> None:
    root = _delibra(tmp_path)
    paths = _suite(tmp_path / "src")

    snapshot = refresh_skill_folder(root, "chat", paths)

    assert snapshot is not None
    index = snapshot.index
    folder = skill_folder(root, "chat")
    assert folder == root / "skills" / "chat"
    assert (folder / "vi-humanize" / "SKILL.md").read_bytes() == Path(paths[0]).read_bytes()
    assert (folder / "vi-humanize" / "references" / "r.md").read_text() == "ref\n"
    assert index == skill_index_path(root, "chat").read_bytes()
    assert index.decode() == (
        f"- vi-humanize — {folder / 'vi-humanize' / 'SKILL.md'}\n  Viết tự nhiên.\n"
    )
    assert snapshot.digest == (root / "skills" / "chat.sha256").read_text()
    assert len(snapshot.digest) == 64
    assert not (root / "skills" / "code").exists()


def test_an_unchanged_list_rewrites_nothing(tmp_path: Path) -> None:
    root = _delibra(tmp_path)
    paths = _suite(tmp_path / "src")
    first = refresh_skill_folder(root, "code", paths)
    copied = skill_folder(root, "code") / "vi-humanize" / "SKILL.md"
    before = copied.stat().st_mtime_ns

    assert refresh_skill_folder(root, "code", paths) == first

    assert copied.stat().st_mtime_ns == before


def test_an_edit_rewrites_and_a_dropped_file_is_removed(tmp_path: Path) -> None:
    root = _delibra(tmp_path)
    paths = _suite(tmp_path / "src")
    first = refresh_skill_folder(root, "chat", paths)
    Path(paths[0]).write_text("---\nname: vi-humanize\ndescription: Mới.\n---\n")

    second = refresh_skill_folder(root, "chat", paths[:1])

    folder = skill_folder(root, "chat")
    assert "Mới." in (folder / "vi-humanize" / "SKILL.md").read_text()
    assert not (folder / "vi-humanize" / "references").exists()
    assert second is not None and first is not None and second.digest != first.digest


def test_a_content_change_alone_changes_the_digest(tmp_path: Path) -> None:
    root = _delibra(tmp_path)
    paths = _suite(tmp_path / "src")
    first = refresh_skill_folder(root, "chat", paths)
    Path(paths[1]).write_text("edited reference\n")

    second = refresh_skill_folder(root, "chat", paths)

    assert first is not None and second is not None
    assert second.index == first.index
    assert second.digest != first.digest
    assert (skill_folder(root, "chat") / "vi-humanize" / "references" / "r.md").read_text() == (
        "edited reference\n"
    )


def test_an_empty_list_removes_folder_index_and_digest(tmp_path: Path) -> None:
    root = _delibra(tmp_path)
    refresh_skill_folder(root, "chat", _suite(tmp_path / "src"))

    assert refresh_skill_folder(root, "chat", []) is None

    assert not (root / "skills" / "chat").exists()
    assert read_skill_index(root, "chat") is None
    assert not (root / "skills" / "chat.sha256").exists()


def test_a_missing_file_is_refused_with_the_build_message(tmp_path: Path) -> None:
    root = _delibra(tmp_path)
    paths = _suite(tmp_path / "src")
    Path(paths[1]).unlink()

    with pytest.raises(StorageError, match="^Skill file changed or is unavailable: "):
        refresh_skill_folder(root, "chat", paths)


def test_without_rewrite_a_stale_folder_stays_but_the_list_is_still_checked(tmp_path: Path) -> None:
    root = _delibra(tmp_path)
    paths = _suite(tmp_path / "src")
    first = refresh_skill_folder(root, "chat", paths)
    Path(paths[0]).write_text("---\nname: vi-humanize\ndescription: Mới.\n---\n")

    assert refresh_skill_folder(root, "chat", paths, rewrite=False) == first
    assert "Mới." not in (skill_folder(root, "chat") / "vi-humanize" / "SKILL.md").read_text()

    Path(paths[1]).unlink()
    with pytest.raises(StorageError, match="^Skill file changed or is unavailable: "):
        refresh_skill_folder(root, "chat", paths, rewrite=False)
    assert refresh_skill_folder(root, "chat", [], rewrite=False) is None
    assert skill_folder(root, "chat").is_dir()


def test_without_rewrite_a_missing_index_writes_nothing(tmp_path: Path) -> None:
    root = _delibra(tmp_path)
    paths = _suite(tmp_path / "src")
    refresh_skill_folder(root, "chat", paths)
    skill_index_path(root, "chat").unlink()
    copied = skill_folder(root, "chat") / "vi-humanize" / "SKILL.md"
    before = copied.stat().st_mtime_ns
    Path(paths[0]).write_text("---\nname: vi-humanize\ndescription: Mới.\n---\n")

    assert refresh_skill_folder(root, "chat", paths, rewrite=False) is None

    assert copied.stat().st_mtime_ns == before
    assert not skill_index_path(root, "chat").exists()


@pytest.mark.parametrize("destination", ["../escape.md", "/abs.md", "a//b.md", "a/./b.md", ""])
def test_a_copy_outside_its_folder_is_refused(tmp_path: Path, destination: str) -> None:
    folder = _delibra(tmp_path) / "skills" / "chat"
    folder.mkdir(parents=True)

    with pytest.raises(OwnershipError, match="skill copy path"):
        sync_folder(folder, [(destination, b"x")])
    assert not (tmp_path / "project" / ".delibra" / "skills" / "escape.md").exists()


def test_a_project_without_a_skills_folder_has_no_index(tmp_path: Path) -> None:
    root = _delibra(tmp_path)

    assert read_skill_index(root, "chat") is None
    assert read_skill_index(root, "code") is None
    assert not (root / "skills").exists()


def _tree(root: Path) -> dict[str, bytes]:
    skills = root / "skills"
    return {
        str(path.relative_to(skills)): path.read_bytes()
        for path in sorted(skills.rglob("*"))
        if path.is_file()
    }


def test_an_oversized_new_index_leaves_the_old_folder_untouched(tmp_path: Path) -> None:
    root = _delibra(tmp_path)
    paths = _suite(tmp_path / "src")
    refresh_skill_folder(root, "code", paths[:1])
    before = _tree(root)

    with pytest.raises(StorageError, match="would exceed 10 bytes"):
        refresh_skill_folder(root, "code", paths, max_index_bytes=10)

    assert _tree(root) == before


def test_a_copy_failure_after_the_first_file_leaves_the_old_folder_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.skill_folders as module

    root = _delibra(tmp_path)
    paths = _suite(tmp_path / "src")
    refresh_skill_folder(root, "code", paths[:1])
    before = _tree(root)
    real = module.atomic_write_bytes
    writes: list[Path] = []

    def fail_second(path: Path, data: bytes, *args: object, **kwargs: object) -> None:
        writes.append(path)
        if len(writes) == 2:
            raise OSError("disk full")
        real(path, data, *args, **kwargs)

    monkeypatch.setattr(module, "atomic_write_bytes", fail_second)
    with pytest.raises(StorageError, match="disk full"):
        refresh_skill_folder(root, "code", paths)

    assert _tree(root) == before
    assert sorted(path.name for path in (root / "skills").iterdir()) == [
        "code", "code-index.md", "code.sha256"
    ]


def test_an_os_error_while_swapping_raises_storage_error_and_keeps_the_old_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.skill_folders as module

    root = _delibra(tmp_path)
    paths = _suite(tmp_path / "src")
    refresh_skill_folder(root, "code", paths[:1])
    before = _tree(root)
    real = module.os.rename

    def fail_staging(source, destination):
        if str(source).endswith("-staging"):
            raise OSError("rename refused")
        return real(source, destination)

    monkeypatch.setattr(module.os, "rename", fail_staging)
    with pytest.raises(StorageError, match="rename refused"):
        refresh_skill_folder(root, "code", paths)

    after = _tree(root)
    assert {k: v for k, v in after.items() if k != "code.sha256"} == {
        k: v for k, v in before.items() if k != "code.sha256"
    }
    assert sorted(p.name for p in (root / "skills").iterdir() if p.name.startswith(".")) == []


def test_extra_files_are_copied_beside_the_skills_and_kept_out_of_the_index(tmp_path) -> None:
    from app.skill_folders import refresh_skill_folder, skill_folder

    root = tmp_path / ".delibra"
    root.mkdir()
    snapshot = refresh_skill_folder(root, "code", [], extra=[("guidance/01-guide.md", b"# Guide\n")])
    assert snapshot is not None and snapshot.index == b""
    assert (skill_folder(root, "code") / "guidance" / "01-guide.md").read_bytes() == b"# Guide\n"
    changed = refresh_skill_folder(root, "code", [], extra=[("guidance/01-guide.md", b"# New\n")])
    assert changed is not None and changed.digest != snapshot.digest
    assert refresh_skill_folder(root, "code", []) is None
    assert not skill_folder(root, "code").exists()


def test_refresh_migrates_the_legacy_build_folder_and_index(tmp_path: Path) -> None:
    root = _delibra(tmp_path)
    paths = _suite(tmp_path / "src")
    refresh_skill_folder(root, "chat", paths)
    legacy = root / "skills" / "build"
    (root / "skills" / "chat").rename(legacy)
    for suffix in ("-index.md", ".sha256"):
        (root / "skills" / f"chat{suffix}").rename(root / "skills" / f"build{suffix}")

    refresh_skill_folder(root, "code", paths)

    assert not legacy.exists()
    assert skill_index_path(root, "code") == root / "skills" / "code-index.md"
    assert str(root / "skills" / "code") in skill_index_path(root, "code").read_text()
    assert not list((root / "skills").glob("build*"))
