"""Exercise fixture ownership without invoking the sandbox spike."""

from pathlib import Path

import pytest

from spike import spike_code_execution as spike


def test_overlapping_spike_invocations_own_separate_fixtures(tmp_path: Path) -> None:
    bases = [tmp_path / name for name in ("projects", "shared-a", "shared-b")]
    for base in bases:
        base.mkdir()
        (base / "unrelated").write_text("keep")
    with spike.fixture_directories(*bases, keep_project=True) as first:
        with pytest.raises(RuntimeError, match="fixture failure"):
            with spike.fixture_directories(*bases, keep_project=False) as second:
                assert set(first).isdisjoint(second)
                assert all(path.is_dir() for path in (*first, *second))
                raise RuntimeError("fixture failure")
        assert all(path.is_dir() for path in first)
        assert all(not path.exists() for path in second)
    assert first[0].is_dir()
    assert all(not path.exists() for path in first[1:])
    assert all((base / "unrelated").read_text() == "keep" for base in bases)


def test_cleanup_preserves_a_directory_whose_identity_changed(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="changed before cleanup"):
        with spike.fixture_directories(tmp_path, tmp_path, tmp_path, keep_project=False) as roots:
            original = tmp_path / "original"
            roots.var_tmp.rename(original)
            roots.var_tmp.mkdir()
            (roots.var_tmp / "unrelated").write_text("keep")
    assert (roots.var_tmp / "unrelated").read_text() == "keep"
    assert original.is_dir()
    assert not roots.project_root.exists()
    assert not roots.slash_tmp.exists()
