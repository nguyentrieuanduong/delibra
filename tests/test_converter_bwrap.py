"""app/converter_bwrap.py: the converter's bubblewrap command (no bwrap is run here)."""

from __future__ import annotations

from pathlib import Path

import app.converter_bwrap as cb


def binds(tmp_path: Path) -> cb.Binds:
    return cb.Binds(out=tmp_path / "out", source=tmp_path / "in.pdf", prefix=tmp_path / "venv",
                    base_prefix=Path("/usr"), worker_dir=tmp_path / "w", models=tmp_path / "m")


def fake_root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    (root / "usr" / "bin").mkdir(parents=True)
    for name, target in (("bin", "usr/bin"), ("lib", "usr/lib"), ("sbin", "usr/sbin")):
        (root / name).symlink_to(target)
    return root


def test_the_sandbox_has_no_network_its_own_pids_and_no_nested_user_namespaces(tmp_path) -> None:
    argv = cb.argv("/usr/bin/bwrap", binds(tmp_path), ["python", "w.py"], root=fake_root(tmp_path))
    head = argv[:argv.index("--ro-bind")]
    assert head == ["/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
                    "--die-with-parent", "--new-session"]
    assert argv[-3:] == ["--", "python", "w.py"]


def test_only_scratch_is_writable_and_it_is_bound_last(tmp_path) -> None:
    b = binds(tmp_path)
    argv = cb.argv("/usr/bin/bwrap", b, ["python"], root=fake_root(tmp_path))
    assert argv.count("--bind") == 1 and "--tmpfs" not in argv
    at = argv.index("--bind")
    # bwrap's root and /dev are writable tmpfs: made read-only after the last bind (Codex review #1)
    assert argv[at:at + 9] == ["--bind", str(b.out), str(b.out), "--remount-ro", "/dev", "--remount-ro", "/",
                               "--chdir", str(b.out)]
    for path in (b.source, b.prefix, b.worker_dir, b.models):
        assert ["--ro-bind", str(path), str(path)] == argv[argv.index(str(path)) - 1:argv.index(str(path)) + 2]


def test_merged_usr_links_are_recreated_and_a_missing_one_is_left_out(tmp_path) -> None:
    argv = cb.argv("/usr/bin/bwrap", binds(tmp_path), ["python"], root=fake_root(tmp_path))
    text = " ".join(argv)
    assert "--symlink usr/bin /bin" in text and "--symlink usr/lib /lib" in text
    assert "/lib64" not in text


def test_the_home_is_never_bound(tmp_path) -> None:
    argv = cb.argv("/usr/bin/bwrap", binds(tmp_path), ["python"], root=fake_root(tmp_path))
    assert str(Path.home()) not in argv  # tmp_path is never under the home (pytest's base temp)
    assert "/" not in [argv[i + 1] for i, a in enumerate(argv) if a in ("--bind", "--ro-bind")]
