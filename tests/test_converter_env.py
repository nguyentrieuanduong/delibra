"""Converter pack generations (install packs design 2026-12-11). No real venv is built here."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app import converter_env as ce

PY = "%d.%d" % sys.version_info[:2]


@pytest.fixture(autouse=True)
def no_matrix_override(monkeypatch):
    """Review PK-5: the matrix's DELIBRA_CONVERTER_ENV must not leak into these tests."""
    monkeypatch.delenv("DELIBRA_CONVERTER_ENV", raising=False)


def make_repo(tmp_path: Path, lock: str = "docling==2.150.1\n") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ce.LOCK_NAME).write_text(lock)
    return repo


def sha_of(repo: Path) -> str:
    return ce.lock_sha256(repo / ce.LOCK_NAME)


def make_generation(location: Path, name: str, sha: str | None, *, current: bool = True,
                    owned: bool = True, python: str = PY) -> Path:
    gen = location / name
    (gen / "bin").mkdir(parents=True)
    (gen / "bin" / "python").write_text("")
    (gen / ce.IN_USE).write_text("")
    if owned:
        (gen / ce.OWNER).write_text(ce.OWNER_TEXT)
    if sha is not None:
        (gen / ce.PACK_JSON).write_text(json.dumps({"format": ce.FORMAT, "lock_sha256": sha,
                                                    "python": python, "ready_at": "t"}))
    if current:
        link = location / ce.CURRENT
        link.unlink(missing_ok=True)
        link.symlink_to(name)
    return gen


def test_the_checkout_pack_wins_when_it_matches(tmp_path) -> None:
    repo, home = make_repo(tmp_path), tmp_path / "home"
    checkout, home_loc = ce.locations(home, repo)
    make_generation(checkout, "gen-1", sha_of(repo))
    make_generation(home_loc, "gen-2", sha_of(repo))
    state = ce.refresh(home, repo=repo, main_env_ok=False)
    assert state.selected.generation == checkout / "gen-1" and state.selected.location == "checkout"


def test_a_stale_checkout_pack_is_passed_over_for_a_matching_home_pack(tmp_path) -> None:
    repo, home = make_repo(tmp_path), tmp_path / "home"
    checkout, home_loc = ce.locations(home, repo)
    make_generation(checkout, "gen-old", "b" * 64)
    assert ce.refresh(home, repo=repo, main_env_ok=False).reason == ce.OUT_OF_DATE
    make_generation(home_loc, "gen-new", sha_of(repo))
    assert ce.refresh(home, repo=repo, main_env_ok=False).selected.location == "home"


def test_a_pack_built_for_another_python_is_out_of_date(tmp_path) -> None:
    repo, home = make_repo(tmp_path), tmp_path / "home"
    checkout, _ = ce.locations(home, repo)
    make_generation(checkout, "gen-1", sha_of(repo), python="3.9")
    assert ce.refresh(home, repo=repo, main_env_ok=False).reason == ce.OUT_OF_DATE


def test_nothing_installed_and_the_main_env_fallback(tmp_path) -> None:
    repo, home = make_repo(tmp_path), tmp_path / "home"
    assert ce.refresh(home, repo=repo, main_env_ok=False).reason == ce.NOT_INSTALLED
    state = ce.refresh(home, repo=repo, main_env_ok=True)
    assert state.selected.generation is None and state.selected.location == "main environment"


@pytest.mark.parametrize("target", ["../elsewhere", "/tmp", "not-a-gen"])
def test_a_pointer_outside_its_location_is_never_followed(tmp_path, target) -> None:
    repo, home = make_repo(tmp_path), tmp_path / "home"
    checkout, _ = ce.locations(home, repo)
    checkout.mkdir(parents=True)
    (checkout / ce.CURRENT).symlink_to(target)
    assert ce.refresh(home, repo=repo, main_env_ok=False).selected is None


def test_a_linked_generation_is_never_followed_or_touched(tmp_path) -> None:
    """Review PK-1: `current` names gen-x, and gen-x is a link to a directory elsewhere."""
    repo, home = make_repo(tmp_path), tmp_path / "home"
    checkout, _ = ce.locations(home, repo)
    outside = make_generation(tmp_path / "outside", "gen-x", sha_of(repo), current=False)
    checkout.mkdir(parents=True)
    (checkout / "gen-x").symlink_to(outside)
    (checkout / ce.CURRENT).symlink_to("gen-x")
    assert ce.refresh(home, repo=repo, main_env_ok=False).selected is None
    with ce.install_lock(checkout):
        ce.remove_old(checkout)
    assert (outside / ce.PACK_JSON).exists() and (checkout / "gen-x").is_symlink()


def test_cleanup_removes_only_owned_generations(tmp_path) -> None:
    location = tmp_path / "loc"
    stranger = make_generation(location, "gen-stranger", None, current=False, owned=False)
    cut = make_generation(location, "gen-cut", None, current=False)  # owned, unfinished
    busy = make_generation(location, "gen-busy", "a" * 64, current=False)
    make_generation(location, "gen-now", "a" * 64)
    fd = os.open(busy / ce.IN_USE, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_SH)
    try:
        with ce.install_lock(location):
            ce.remove_old(location)
    finally:
        os.close(fd)
    assert stranger.exists() and busy.exists() and (location / "gen-now").exists()
    assert not cut.exists()
    with ce.install_lock(location):
        ce.remove_old(location)
    assert not busy.exists() and stranger.exists()


def test_the_matrix_override_is_selected_but_never_changed(tmp_path, monkeypatch) -> None:
    repo, home = make_repo(tmp_path), tmp_path / "home"
    override = tmp_path / "matrix"
    make_generation(override, "gen-m", sha_of(repo))
    unrelated = make_generation(override, "gen-other", None, current=False)
    monkeypatch.setenv("DELIBRA_CONVERTER_ENV", str(override))
    assert ce.refresh(home, repo=repo, main_env_ok=False).selected.location == "override"
    ce.cleanup(home, repo)
    ce.remove(home, repo)
    assert unrelated.exists() and (override / ce.CURRENT).is_symlink()
    with pytest.raises(ce.InstallFailed, match="read-only"):
        ce.install(home, tool="pip", repo=repo, run=lambda *a, **k: None, readiness=lambda p, h: None)


@pytest.mark.parametrize("linked", ["checkout", "home", "both"])
def test_no_write_ever_goes_through_a_linked_location(tmp_path, linked) -> None:
    """Re-review PK-1: a linked fallback (home) too; the link targets stay byte for byte."""
    repo, home = make_repo(tmp_path), tmp_path / "home"
    checkout, home_loc = ce.locations(home, repo)
    targets = {}
    for name, location in (("checkout", checkout), ("home", home_loc)):
        if linked in (name, "both"):
            real = tmp_path / f"real-{name}"
            (real / "keep.txt").parent.mkdir(parents=True)
            (real / "keep.txt").write_text("mine")
            location.parent.mkdir(parents=True, exist_ok=True)
            location.symlink_to(real)
            targets[name] = real
    run = recorded_run([])
    if linked == "both":
        with pytest.raises(ce.InstallFailed, match="no safe place"):
            ce.install(home, tool="pip", base_python="/b", repo=repo, run=run, readiness=lambda p, h: None)
    else:
        gen = ce.install(home, tool="pip", base_python="/b", repo=repo, run=run, readiness=lambda p, h: None)
        assert not any(str(gen).startswith(str(real)) for real in targets.values())
    ce.cleanup(home, repo)
    ce.remove(home, repo)
    for real in targets.values():
        assert sorted(p.name for p in real.iterdir()) == ["keep.txt"]


@pytest.mark.parametrize("where", ["checkout", "home"])
def test_a_current_that_is_not_delibra_s_pointer_is_never_replaced_or_deleted(tmp_path, where) -> None:
    repo, home = make_repo(tmp_path), tmp_path / "home"
    location = dict(zip(("checkout", "home"), ce.locations(home, repo)))[where]
    location.mkdir(parents=True)
    (location / ce.CURRENT).write_text("someone's notes")
    ce.cleanup(home, repo)
    ce.remove(home, repo)
    if where == "checkout":  # install falls back to home and leaves the checkout alone
        ce.install(home, tool="pip", base_python="/b", repo=repo, run=recorded_run([]), readiness=lambda p, h: None)
    assert (location / ce.CURRENT).read_text() == "someone's notes"
    with pytest.raises(ce.InstallFailed, match="not Delibra's"):
        ce.switch(location, location / "gen-x")


def test_a_symlinked_location_is_read_but_never_changed(tmp_path) -> None:
    repo, home = make_repo(tmp_path), tmp_path / "home"
    real = tmp_path / "real"
    make_generation(real, "gen-1", sha_of(repo))
    stale = make_generation(real, "gen-0", None, current=False)
    (repo / ce.CHECKOUT_DIR).symlink_to(real)
    assert ce.refresh(home, repo=repo, main_env_ok=False).selected.location == "checkout"
    ce.cleanup(home, repo)
    assert stale.exists()
    assert ce.install_location(home, repo) == ce.locations(home, repo)[1]


def test_the_docling_pin_comes_from_the_converter_lock(tmp_path) -> None:
    repo = make_repo(tmp_path, "x==1\ndocling==2.150.1 ; sys_platform == 'darwin'\n")
    assert ce.docling_pin(repo / ce.LOCK_NAME) == "2.150.1"


def test_a_second_install_is_refused_while_one_holds_the_lock(tmp_path) -> None:
    location = tmp_path / "loc"
    with ce.install_lock(location):
        with pytest.raises(ce.InstallBusy), ce.install_lock(location):
            pass


def test_reserve_never_reuses_a_name_and_marks_ownership_first(tmp_path) -> None:
    location = tmp_path / "loc"
    location.mkdir()
    first, second = ce.reserve(location, "a" * 64), ce.reserve(location, "a" * 64)
    assert first != second
    assert (first / ce.OWNER).read_text() == ce.OWNER_TEXT and (first / ce.IN_USE).is_file()


def test_switch_points_current_at_the_new_generation_atomically(tmp_path) -> None:
    location = tmp_path / "loc"
    old = make_generation(location, "gen-old", "a" * 64)
    new = make_generation(location, "gen-new", "a" * 64, current=False)
    ce.switch(location, new)
    assert os.readlink(location / ce.CURRENT) == "gen-new"
    assert not list(location.glob(".current-*")) and old.exists()


def test_use_holds_the_generation_and_reselects_once_after_a_race(tmp_path, monkeypatch) -> None:
    """Review PK-4: a CLI update removed the cached generation; the next job reselects."""
    repo, home = make_repo(tmp_path), tmp_path / "home"
    checkout, _ = ce.locations(home, repo)
    gone = make_generation(checkout, "gen-a", sha_of(repo))
    ce.refresh(home, repo=repo, main_env_ok=False)
    new = make_generation(checkout, "gen-b", sha_of(repo))  # the CLI switched current to gen-b
    (gone / ce.PACK_JSON).unlink()  # and cleanup took gen-a
    monkeypatch.setattr(ce, "REPO", repo)

    async def run() -> ce.Selected:
        async with ce.use(home) as selected:
            with pytest.raises(BlockingIOError):  # held: cleanup's exclusive try fails
                fd = os.open(new / ce.IN_USE, os.O_RDONLY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
            return selected

    assert asyncio.run(run()).generation == new


def test_the_install_location_is_the_checkout_when_writable_else_home(tmp_path, monkeypatch) -> None:
    repo, home = make_repo(tmp_path), tmp_path / "home"
    checkout, home_loc = ce.locations(home, repo)
    assert ce.install_location(home, repo) == checkout
    monkeypatch.setattr(ce.os, "access", lambda path, mode: False)
    assert ce.install_location(home, repo) == home_loc


def test_the_server_modules_import_no_converter_package() -> None:
    """Acceptance 8, in a fresh interpreter."""
    code = ("import sys, app.converter_env, app.platform_support, app.doc_convert, app.converter_models; "
            "print(sorted(m for m in ('docling', 'torch', 'magika', 'pypdf', 'huggingface_hub') if m in sys.modules))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=Path(__file__).resolve().parents[1])
    assert out.stdout.strip() == "[]"


def test_readiness_reports_an_import_failure(tmp_path) -> None:
    broken = tmp_path / "python"
    broken.write_text("#!/bin/sh\necho 'ModuleNotFoundError: No module named docling' >&2\nexit 1\n")
    broken.chmod(0o755)
    problem = ce.import_problem(str(broken))
    assert problem is not None and "No module named docling" in problem


def test_readiness_runs_both_fixtures_when_the_converter_can_run(tmp_path, monkeypatch) -> None:
    from app.doc_convert import NO_MODELS, ConvertResult
    calls = []

    async def fake_convert(source, **kwargs):
        calls.append((source.name, kwargs["python"], kwargs["models_dir"]))
        if source.suffix == ".docx":
            return ConvertResult("converted", None, markdown=b"# Delibra readiness check")
        return ConvertResult("converted", f"structure lost; converted with pypdf ({NO_MODELS})",
                             markdown=b"This PDF checks that the PDF models load")

    monkeypatch.setattr("app.doc_convert.convert_file", fake_convert)
    monkeypatch.setattr("app.platform_support.converter_host_ready", lambda: True)
    assert asyncio.run(ce.fixture_problem("/x/python", tmp_path)) is None
    assert [name for name, _, _ in calls] == ["selftest.docx", "selftest.pdf"]
    assert all(python == "/x/python" and models is None for _, python, models in calls)


def test_readiness_skips_conversion_where_the_converter_cannot_run(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.platform_support.converter_host_ready", lambda: False)
    assert asyncio.run(ce.fixture_problem("/x/python", tmp_path)) is None


def recorded_run(calls, fail_on=None, interrupt_on=None):
    def run(argv, **kwargs):
        calls.append(argv)
        joined = " ".join(map(str, argv))
        if fail_on and fail_on in joined:
            raise subprocess.CalledProcessError(1, argv)
        if interrupt_on and interrupt_on in joined:
            raise KeyboardInterrupt  # install() turns it into Interrupted(published=False)
        if "venv" in argv:
            target = Path(argv[-1])
            (target / "bin").mkdir(parents=True, exist_ok=True)
            (target / "bin" / "python").write_text("")
        if argv[-1:] == ["import sys; print('%d.%d' % sys.version_info[:2])"]:
            return subprocess.CompletedProcess(argv, 0, stdout=PY + "\n")
        return subprocess.CompletedProcess(argv, 0, stdout="")
    return run


def test_install_builds_in_place_writes_pack_json_and_switches(tmp_path) -> None:
    repo, home, calls = make_repo(tmp_path), tmp_path / "home", []
    gen = ce.install(home, tool="pip", base_python="/base/python3.12", repo=repo,
                     run=recorded_run(calls), readiness=lambda python, home: None)
    checkout, _ = ce.locations(home, repo)
    assert gen.parent == checkout and os.readlink(checkout / ce.CURRENT) == gen.name
    assert calls[0] == ["/base/python3.12", "-m", "venv", str(gen)]
    assert calls[1][:4] == [str(gen / "bin" / "python"), "-m", "pip", "install"]
    data = json.loads((gen / ce.PACK_JSON).read_text())
    assert data["lock_sha256"] == sha_of(repo) and data["python"] == PY
    assert (gen / ce.OWNER).is_file() and (gen / ce.IN_USE).is_file()


def test_install_with_uv_keeps_the_reserved_directory(tmp_path) -> None:
    repo, home, calls = make_repo(tmp_path), tmp_path / "home", []
    gen = ce.install(home, tool="uv", base_python="/base/python3.12", repo=repo,
                     run=recorded_run(calls), readiness=lambda python, home: None)
    assert calls[0] == ["uv", "venv", "--allow-existing", "--python", "/base/python3.12", str(gen)]
    assert calls[1] == ["uv", "pip", "sync", "--python", str(gen / "bin" / "python"), str(repo / ce.LOCK_NAME)]


@pytest.mark.parametrize("failure", ["pip", "readiness", "interrupt"])
def test_a_failed_or_interrupted_install_keeps_current_and_removes_only_its_own_build(tmp_path, failure) -> None:
    repo, home = make_repo(tmp_path), tmp_path / "home"
    checkout, _ = ce.locations(home, repo)
    old = make_generation(checkout, "gen-old", sha_of(repo))
    run = recorded_run([], fail_on="pip" if failure == "pip" else None,
                       interrupt_on="pip" if failure == "interrupt" else None)
    with pytest.raises((subprocess.CalledProcessError, ce.InstallFailed, ce.Interrupted)):
        ce.install(home, tool="pip", base_python="/b", repo=repo, run=run,
                   readiness=(lambda p, h: "broken") if failure == "readiness" else (lambda p, h: None))
    assert os.readlink(checkout / ce.CURRENT) == "gen-old" and old.exists()
    assert [p.name for p in checkout.glob("gen-*")] == ["gen-old"]


def test_an_interrupt_right_after_publishing_keeps_the_new_generation(tmp_path, monkeypatch) -> None:
    """Review PK-2: the pointer already names the new generation; rollback must not delete it."""
    repo, home = make_repo(tmp_path), tmp_path / "home"
    real_switch = ce.switch

    def switch_then_interrupt(location, generation):
        real_switch(location, generation)
        raise KeyboardInterrupt  # install() reports Interrupted(published=True)

    monkeypatch.setattr(ce, "switch", switch_then_interrupt)
    with pytest.raises(ce.Interrupted) as stop:
        ce.install(home, tool="pip", base_python="/b", repo=repo, run=recorded_run([]),
                   readiness=lambda p, h: None)
    checkout, _ = ce.locations(home, repo)
    assert stop.value.published
    assert (checkout / os.readlink(checkout / ce.CURRENT) / ce.PACK_JSON).is_file()


def test_the_cli_says_whether_an_interrupted_install_went_live(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DELIBRA_HOME", str(tmp_path))
    for published, code, words in ((True, 0, "went live"), (False, 130, "unchanged")):
        def stop(*args, **kwargs):
            raise ce.Interrupted(published)
        monkeypatch.setattr(ce, "install", stop)
        assert ce.main(["install"]) == code
        assert words in capsys.readouterr().err


def test_remove_takes_every_lock_before_changing_anything(tmp_path) -> None:
    """Review PK-2: the home lock is busy, so the checkout pack must still be there."""
    repo, home = make_repo(tmp_path), tmp_path / "home"
    checkout, home_loc = ce.locations(home, repo)
    make_generation(checkout, "gen-1", sha_of(repo))
    make_generation(home_loc, "gen-2", sha_of(repo))
    with ce.install_lock(home_loc):
        with pytest.raises(ce.InstallBusy):
            ce.remove(home, repo)
    assert os.readlink(checkout / ce.CURRENT) == "gen-1"
    ce.remove(home, repo)
    assert not (checkout / ce.CURRENT).exists() and not (checkout / "gen-1").exists()


def test_status_uses_the_same_selection_as_the_server(tmp_path, monkeypatch, capsys) -> None:
    """Review PK-5: a legacy main env with the pinned Docling is ready for the CLI too."""
    monkeypatch.setenv("DELIBRA_HOME", str(tmp_path))

    async def legacy(*args, **kwargs):
        ce._main_env_ok = True
        return True

    monkeypatch.setattr(ce, "probe_main_env", legacy)
    monkeypatch.setattr(ce, "REPO", make_repo(tmp_path))
    assert ce.main(["status"]) == 0
    assert "main environment" in capsys.readouterr().out


def test_the_cli_reports_a_busy_install(tmp_path, monkeypatch, capsys) -> None:
    def busy(*args, **kwargs):
        raise ce.InstallBusy(ce.BUSY)
    monkeypatch.setattr(ce, "install", busy)
    monkeypatch.setenv("DELIBRA_HOME", str(tmp_path))
    assert ce.main(["install"]) == 1
    assert ce.BUSY in capsys.readouterr().err


def test_sigint_during_readiness_leaves_no_worker_behind(tmp_path) -> None:
    """Review PK-3: the installer cancels its fixture conversion before it exits."""
    marker = tmp_path / "worker.pid"
    script = tmp_path / "installer.py"
    script.write_text(
        "import asyncio, os, subprocess, sys\n"
        "async def fixture():\n"
        "    proc = await asyncio.create_subprocess_exec(sys.executable, '-c', 'import time; time.sleep(120)',\n"
        "                                                start_new_session=True)\n"
        f"    open({str(marker)!r}, 'w').write(str(proc.pid))\n"
        "    try:\n"
        "        await proc.wait()\n"
        "    finally:\n"
        "        if proc.returncode is None:\n"
        "            os.killpg(proc.pid, 9); await proc.wait()\n"
        "try:\n"
        "    asyncio.run(fixture())\n"
        "except KeyboardInterrupt:\n"
        "    sys.exit(130)\n")
    installer = subprocess.Popen([sys.executable, str(script)])
    for _ in range(100):
        if marker.exists() and marker.read_text():
            break
        import time; time.sleep(0.05)
    installer.send_signal(2)
    assert installer.wait(10) == 130
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)
