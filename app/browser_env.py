"""The optional browser pack: Playwright and its headless shell in their own environment (B1).

Lives in $DELIBRA_HOME/envs/browser. An install builds beside it, proves that the browser
starts with its own sandbox, and only then takes its place.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from app.browser_fetch import Browser

REPO = Path(__file__).resolve().parents[1]
LOCK = REPO / "requirements-browser.lock"
# The build tests/test_browser_guard.py passed with, installed from LOCK. A new lock needs a new run
# on a real installation (DELIBRA_TEST_BROWSER_HOME) before this changes.
CHROMIUM = "151.0.7922.34"
PACK_JSON = "pack.json"
FORMAT = "delibra-browser-pack/1"
NOT_HERE = "The browser pack is available on macOS only"
BUSY = "a browser pack install is already running"
CHECK = """
import asyncio
from playwright.async_api import async_playwright
async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(chromium_sandbox=True)
        page = await browser.new_page()
        assert await page.evaluate("1 + 1") == 2
        print(browser.version)
        await browser.close()
asyncio.run(main())
"""


class InstallError(Exception):
    pass


def supported() -> bool:
    return sys.platform == "darwin"  # Ubuntu waits for its own evidence


def location(home: Path) -> Path:
    return home / "envs" / "browser"


def _lock_sha() -> str:
    return sha256(LOCK.read_bytes()).hexdigest()


def pack_info(home: Path) -> dict | None:
    """The installed pack's facts, or None. Cheap: read before each use."""

    root = location(home)
    if not supported() or root.is_symlink() or root.parent.is_symlink():
        return None
    try:
        data = json.loads((root / PACK_JSON).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("format") != FORMAT or not (root / "bin" / "python").exists():
        return None
    return {**data, "current": data.get("lock") == _lock_sha() and data.get("chromium") == CHROMIUM}


def installed(home: Path) -> Browser | None:
    """The pack, if it is the tested one; an older one waits for its update."""

    info = pack_info(home)
    if info is None or not info["current"]:
        return None
    root = location(home)
    return Browser(root / "bin" / "python", root / "browsers")


def _run(argv: list[str], **env: str) -> str:
    done = subprocess.run(argv, env={**os.environ, **env}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    sys.stdout.write(done.stdout)
    if done.returncode:
        raise InstallError((done.stdout.strip().splitlines() or [f"exit {done.returncode}"])[-1][:300])
    return done.stdout


@contextmanager
def _locked(root: Path) -> Iterator[None]:
    """One change at a time, also between Settings and the script."""

    if root.is_symlink() or root.parent.is_symlink():
        raise InstallError("the browser pack folder is a link")
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(root.parent / ".browser.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise InstallError(BUSY) from exc
        yield


def install(home: Path, *, run=_run) -> None:
    if not supported():
        raise InstallError(NOT_HERE)
    root = location(home)
    with _locked(root):
        new, old = root.with_name("browser.new"), root.with_name("browser.old")
        if old.exists() and not root.exists():
            old.rename(root)  # stopped between the two renames below
        for leftover in (new, old):
            shutil.rmtree(leftover, ignore_errors=True)
        try:
            python = str(new / "bin" / "python")
            run([sys.executable, "-m", "venv", str(new)])
            run([python, "-m", "pip", "install", "--disable-pip-version-check", "-r", str(LOCK)])
            browsers = {"PLAYWRIGHT_BROWSERS_PATH": str(new / "browsers")}
            run([python, "-m", "playwright", "install", "--only-shell", "chromium"], **browsers)
            version = run([python, "-I", "-c", CHECK], **browsers).strip().splitlines()[-1]
            if version != CHROMIUM:
                raise InstallError(f"Chromium {version} is not the tested one ({CHROMIUM})")
            (new / PACK_JSON).write_text(json.dumps({"format": FORMAT, "lock": _lock_sha(), "chromium": version}))
            if root.exists():
                root.rename(old)
            new.rename(root)
        finally:
            shutil.rmtree(new, ignore_errors=True)
            if root.exists():
                shutil.rmtree(old, ignore_errors=True)


def remove(home: Path) -> None:
    root = location(home)
    with _locked(root):
        if root.exists():
            old = root.with_name("browser.old")
            shutil.rmtree(old, ignore_errors=True)
            root.rename(old)
            shutil.rmtree(old)


def main(argv: list[str] | None = None) -> int:
    from app.converter_env import default_home

    parser = argparse.ArgumentParser(prog="python -m app.browser_env")
    parser.add_argument("action", choices=("install", "remove"))
    parser.add_argument("--home", type=Path, default=None)
    args = parser.parse_args(argv)
    home = args.home or default_home()
    try:
        (install if args.action == "install" else remove)(home)
    except (InstallError, OSError) as exc:
        print(f"browser pack: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
