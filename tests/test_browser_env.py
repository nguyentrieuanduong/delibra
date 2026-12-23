"""The optional browser pack: install, replace, remove and its Settings tab (B1)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess

from fastapi.testclient import TestClient
import pytest

from app import browser_env as be
from app.coding import CodingPolicyError, DownloadPolicy
from app.storage import ProjectStore
from tests.platform_marks import BROWSER_PACK
from tests.test_browser_guard import pack
from tests.test_routes_downloads import LOCAL, base, downloads_app


@pytest.fixture(autouse=True)
def on_macos(monkeypatch) -> None:
    monkeypatch.setattr(be, "supported", lambda: True)


def fake_run(build: str, fail_at: str | None = None, version: str = be.CHROMIUM):
    """`build` tells two installs apart; both report the tested Chromium unless told otherwise."""

    def run(argv: list[str], **env: str) -> str:
        if fail_at is not None and fail_at in argv:
            raise be.InstallError("no network")
        if "venv" in argv:
            (Path(argv[-1]) / "bin").mkdir(parents=True)
            (Path(argv[-1]) / "bin" / "python").write_text(build)
        return f"{version}\n"

    return run


def build(home: Path) -> str:
    return be.installed(home).python.read_text()


def test_install_replaces_the_pack_only_when_the_new_one_works(tmp_path: Path) -> None:
    assert be.installed(tmp_path) is None
    be.install(tmp_path, run=fake_run("first"))
    assert build(tmp_path) == "first" and be.pack_info(tmp_path)["current"]
    with pytest.raises(be.InstallError, match="no network"):
        be.install(tmp_path, run=fake_run("second", fail_at="playwright"))
    with pytest.raises(be.InstallError, match="Chromium 99.0 is not the tested one"):
        be.install(tmp_path, run=fake_run("second", version="99.0"))
    assert build(tmp_path) == "first"
    be.install(tmp_path, run=fake_run("second"))
    assert build(tmp_path) == "second"
    assert sorted(path.name for path in (tmp_path / "envs").iterdir()) == [".browser.lock", "browser"]


@pytest.mark.parametrize("change", ["lock", "chromium"])
def test_a_pack_other_than_the_tested_one_is_not_used(tmp_path: Path, monkeypatch, change: str) -> None:
    be.install(tmp_path, run=fake_run("first"))
    if change == "lock":
        newer = tmp_path / "newer.lock"
        newer.write_text("playwright==9.9.9\n")
        monkeypatch.setattr(be, "LOCK", newer)
    else:
        monkeypatch.setattr(be, "CHROMIUM", "152.0")
    assert be.pack_info(tmp_path)["current"] is False and be.installed(tmp_path) is None


@BROWSER_PACK
@pytest.mark.browser
def test_the_browser_the_gate_tests_is_the_one_delibra_installs() -> None:
    tested = pack()
    done = subprocess.run([str(tested.python), "-I", "-c", be.CHECK], text=True, capture_output=True, timeout=60,
                          env={**os.environ, "PLAYWRIGHT_BROWSERS_PATH": str(tested.browsers)})
    assert done.stdout.strip() == be.CHROMIUM, done.stderr


def test_a_stop_between_the_two_renames_is_repaired(tmp_path: Path) -> None:
    be.install(tmp_path, run=fake_run("first"))
    be.location(tmp_path).rename(tmp_path / "envs" / "browser.old")
    with pytest.raises(be.InstallError):
        be.install(tmp_path, run=fake_run("second", fail_at="pip"))
    assert build(tmp_path) == "first"


def test_a_linked_pack_and_another_system_are_refused(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "envs").mkdir()
    (tmp_path / "elsewhere").mkdir()
    be.location(tmp_path).symlink_to(tmp_path / "elsewhere")
    assert be.installed(tmp_path) is None
    for action in (lambda: be.install(tmp_path, run=fake_run("1")), lambda: be.remove(tmp_path)):
        with pytest.raises(be.InstallError, match="is a link"):
            action()
    monkeypatch.setattr(be, "supported", lambda: False)
    with pytest.raises(be.InstallError, match="macOS only"):
        be.install(tmp_path, run=fake_run("1"))


def test_the_access_tab_removes_the_pack_from_this_machine_only(tmp_path: Path) -> None:
    app, _project, _records = downloads_app(tmp_path)
    home = app.state.settings.home
    be.install(home, run=fake_run("151"))
    with TestClient(app, base_url="http://localhost", client=("192.168.1.9", 5000)) as client:
        assert client.post("/settings/browser-pack/remove").status_code == 403
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        assert f"Chromium {be.CHROMIUM}" in client.get("/settings/access").text
        assert "Not installed" in client.post("/settings/browser-pack/remove").text
    assert be.installed(home) is None


def test_a_second_install_and_a_failed_one_are_reported(tmp_path: Path, monkeypatch) -> None:
    from app.routes import settings as routes

    app, _project, _records = downloads_app(tmp_path)

    async def waits(app) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(routes, "_install_browser", waits)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        assert "Installing…" in client.post("/settings/browser-pack/install").text
        assert client.post("/settings/browser-pack/install").status_code == 409
    assert app.state.browser_pack_task is None
    app.state.browser_pack_error = "no network"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        assert "The last install did not finish: no network" in client.get("/settings/access").text


def test_the_project_switch_is_off_until_saved(tmp_path: Path) -> None:
    app, project, _records = downloads_app(tmp_path)
    store = ProjectStore(project)
    assert store.coding_policy().downloads.browser_retry is False
    form = {"downloads_folder": "raw", "downloads_enabled": "true", "downloads_browser_retry": "true"}
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{base(project)}/download-settings", data=form)
    saved = ProjectStore(project).coding_policy().downloads
    assert (saved.browser_retry, saved.page_capture) == (True, False)
    with pytest.raises(CodingPolicyError):
        DownloadPolicy.from_dict({"browser_retry": "yes"})


def test_a_pack_being_installed_is_not_removed(tmp_path: Path) -> None:
    import fcntl

    be.install(tmp_path, run=fake_run("151"))
    with open(tmp_path / "envs/.browser.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(be.InstallError, match="already running"):
            be.remove(tmp_path)
    assert be.pack_info(tmp_path) is not None
