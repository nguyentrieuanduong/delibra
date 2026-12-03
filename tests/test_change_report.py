"""The per-turn change report (P2 Task 7): snapshot and diff of a code-execution turn's write scope."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app import change_report as cr


def test_diff_reports_created_modified_deleted_and_new_dirs(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir(); (tmp_path / "d/a").write_text("1"); (tmp_path / "d/b").write_text("1")
    before = cr.snapshot([tmp_path / "d"], [])
    (tmp_path / "d/a").write_text("22"); (tmp_path / "d/b").unlink()
    (tmp_path / "d/new").mkdir(); (tmp_path / "d/new/c").write_text("x")
    (tmp_path / "d/new/deeper").mkdir()
    report = cr.diff(before, cr.snapshot([tmp_path / "d"], []), root=tmp_path)
    assert report.created == ("d/new/c",) and report.modified == ("d/a",) and report.deleted == ("d/b",)
    assert report.new_dirs == ("d/new",)  # the topmost new folder only
    assert (report.total_created, report.total_modified, report.total_deleted) == (1, 1, 1)
    assert not report.truncated and not report.empty


def test_a_same_size_rewrite_is_a_modification(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_text("aa")
    before = cr.snapshot([], [tmp_path / "f.txt"])
    os.utime(tmp_path / "f.txt", ns=(1, 1))
    report = cr.diff(before, cr.snapshot([], [tmp_path / "f.txt"]), root=tmp_path)
    assert report.modified == ("f.txt",)
    assert cr.diff(before, before, root=tmp_path).empty


def test_snapshot_is_bounded_and_skips_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "d"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir(); (outside / "secret").write_text("s")
    (root / "link").symlink_to(outside)
    (root / "file-link").symlink_to(outside / "secret")
    for index in range(30):
        (root / f"f{index:02d}").write_text("x")
    full = cr.snapshot([root], [])
    assert len(full.files) == 30 and not full.truncated
    assert not any("secret" in path or "link" in path for path in full.files)
    bounded = cr.snapshot([root], [], max_entries=10)
    assert bounded.truncated and len(bounded.files) <= 10
    report = cr.diff(bounded, bounded, root=tmp_path)
    assert report.truncated


def test_metadata_folders_and_the_environment_are_not_walked(tmp_path: Path) -> None:
    (tmp_path / "d/sub/.git").mkdir(parents=True); (tmp_path / "d/sub/.git/config").write_text("x")
    (tmp_path / "d/x/.delibra").mkdir(parents=True); (tmp_path / "d/x/.delibra/y").write_text("x")
    (tmp_path / ".venv/lib").mkdir(parents=True); (tmp_path / ".venv/lib/pkg.py").write_text("x")
    (tmp_path / "d/kept.py").write_text("x")
    shot = cr.snapshot([tmp_path / "d", tmp_path / ".venv"], [], skip=[tmp_path / ".venv"])
    assert sorted(shot.files) == [str(tmp_path / "d/kept.py")]


def test_each_kind_is_capped_and_counted(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    before = cr.snapshot([tmp_path / "d"], [])
    for index in range(cr.MAX_PATHS + 5):
        (tmp_path / "d" / f"f{index:03d}").write_text("x")
    report = cr.diff(before, cr.snapshot([tmp_path / "d"], []), root=tmp_path)
    assert len(report.created) == cr.MAX_PATHS and report.total_created == cr.MAX_PATHS + 5


def test_root_files_and_new_top_level_folders_are_highlighted(tmp_path: Path) -> None:
    for name in ("pyproject.toml", "notes.md"):
        (tmp_path / name).write_text("1")
    files = [tmp_path / "pyproject.toml", tmp_path / "notes.md"]
    before = cr.snapshot([tmp_path], files)
    for name in ("pyproject.toml", "notes.md"):
        (tmp_path / name).write_text("22")
    (tmp_path / "data").mkdir(); (tmp_path / "data/x.csv").write_text("x")
    (tmp_path / ".env").write_text("K=1")
    report = cr.diff(before, cr.snapshot([tmp_path], files), root=tmp_path)
    assert cr.highlight("pyproject.toml")[0] == "config" and cr.highlight("requirements-dev.txt")[0] == "config"
    assert cr.highlight(".env")[0] == "secrets" and cr.highlight(".github")[0] == "outside sandbox"
    assert cr.highlight("CLAUDE.md")[0] == "agent instructions"
    assert all(cr.highlight(name)[1] for name in ("pyproject.toml", ".env", ".github", "CLAUDE.md"))
    assert cr.highlight("notes.md") is None and cr.highlight("data/x.csv") is None
    assert report.new_dirs == ("data",) and cr.dir_highlight("data")[0] == "new folder"
    assert cr.dir_highlight("a/b") is None


def test_the_report_round_trips_through_the_round_record() -> None:
    report = cr.ChangeReport(created=("a",), modified=(), deleted=("b",), new_dirs=("n",),
                             total_created=3, total_modified=0, total_deleted=1, truncated=True)
    assert cr.ChangeReport.from_dict(report.to_dict()) == report


@pytest.mark.parametrize(("path", "word"), [
    (".github/workflows/ci.yml", "outside sandbox"), (".vscode/settings.json", "outside sandbox"),
    (".claude/settings.json", "agent instructions"), ("sub/CLAUDE.md", "agent instructions"),
    ("pkg/.env", "secrets"), ("app/.env.local", "secrets"),
])
def test_a_sensitive_name_anywhere_in_a_changed_path_is_highlighted(path: str, word: str) -> None:
    assert cr.highlight(path)[0] == word


def test_plain_config_files_are_highlighted_only_at_the_project_root() -> None:
    assert cr.highlight("docs/pyproject.toml") is None and cr.highlight("sub/requirements.txt") is None
