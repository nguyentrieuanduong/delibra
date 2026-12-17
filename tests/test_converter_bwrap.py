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


def test_nothing_outside_usr_and_the_steps_own_paths_is_bound(tmp_path) -> None:
    """Task 9.4 rule: a system entry stays only if a smoke sample fails without it. The
    smoke set (Office, text PDF, Tesseract OCR, .doc) converted without /etc/ld.so.cache
    (U3 A2.4, ubuntu-dev 2026-12-10), so nothing under /etc is visible in the sandbox."""
    argv = cb.argv("/usr/bin/bwrap", binds(tmp_path), ["python"], root=fake_root(tmp_path))
    assert (cb.SYSTEM_FILES, cb.SYSTEM_DIRS) == ((), ())
    assert "--ro-bind-try" not in argv and not any(arg.startswith("/etc") for arg in argv)


def test_an_image_step_sees_only_usr_its_source_and_scratch(tmp_path) -> None:
    """Review B1 (Codex, 2026-12-17): a libvips step needs no Python install, worker or models;
    with `~/bin/python3` the computed prefix would be the whole home."""
    b = cb.Binds(out=tmp_path / "out", source=tmp_path / "in.heic")
    argv = cb.argv("/usr/bin/bwrap", b, ["/usr/bin/vips", "avg", str(b.source)], root=fake_root(tmp_path))
    mounted = [argv[i + 1] for i, a in enumerate(argv) if a in ("--bind", "--ro-bind")]
    assert mounted == ["/usr", str(b.source), str(b.out)]


def test_the_status_fd_reports_whether_the_command_ran(tmp_path) -> None:
    """Review B2: bwrap writes {"exit-code": N} to this fd only once setup is done and the
    command was started (measured with bwrap 0.9.0 on ubuntu-dev, 2026-12-17)."""
    root = fake_root(tmp_path)
    argv = cb.argv("/usr/bin/bwrap", binds(tmp_path), ["python"], root=root, status_fd=7)
    at = argv.index("--json-status-fd")
    assert argv[at + 1] == "7" and at < argv.index("--")
    assert "--json-status-fd" not in cb.argv("/usr/bin/bwrap", binds(tmp_path), ["python"], root=root)
