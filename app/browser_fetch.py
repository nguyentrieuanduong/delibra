"""Run one hidden-browser job: start, answer its navigation questions, limit it, remove it."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import tempfile
from urllib.parse import urldefrag

import psutil

from app.browser_proxy import JobProxy
from app.download_fetch import FILE_MAX_BYTES, MAX_REDIRECTS, Budget, FetchError
from app.download_rules import refused_extension, url_flags

LOGGER = logging.getLogger(__name__)
PAGE_SECONDS = 60
SETTLE_SECONDS = 10  # for a page that checks the browser by script before it sends the file
GRACE_SECONDS = 15  # start, settle and close, on top of the page's time
MEMORY_LIMIT_BYTES = 3 * 1024 ** 3 // 2
DISK_LIMIT_BYTES = 300 * 1024 ** 2  # of the job's folder: a page can unpack or make more than it receives
POLL_SECONDS = 0.5
LINE_MAX_BYTES = 256 * 1024
WORKER = Path(__file__).with_name("browser_worker.py")


@dataclass(frozen=True)
class Browser:
    """An installed browser pack."""

    python: Path
    browsers: Path


@dataclass(frozen=True)
class BrowserResult:
    url: str
    path: Path  # inside the job's folder, which ends with the `use` callback
    copy: Path | None = None  # a capture's single-file copy (.mhtml)
    incomplete: str | None = None
    copy_problem: str | None = None
    boxed: bool = False  # part of the page scrolls inside a box
    media: str = ""  # the Content-Type of a page answer


class NavigationRules:
    """The same URL checks as the direct download, for the page and every redirect."""

    def __init__(self, *, check_first: bool, filename: str | None) -> None:
        self.check_first, self.filename, self.hops = check_first, filename, 0
        self.problem: str | None = None
        self.allowed: set[str] = set()

    def allows(self, url: str) -> bool:
        first = self.hops == 0
        self.hops += 1
        if self.hops > MAX_REDIRECTS + 1:
            self.problem = "too many redirects"
        else:
            flags = url_flags(url) if self.check_first or not first else []
            extension = refused_extension(self.filename, url)
            if flags:
                self.problem = ("refused: " if first else "redirect refused: ") + ", ".join(flags)
            elif extension is not None:
                self.problem = f"executable file type refused (.{extension})"
            else:
                self.allowed.add(urldefrag(url).url)
                return True
        return False

    def gave(self, url: str) -> bool:
        """Whether the file came from an address checked above, not from a frame or a script (DL1-16)."""

        return urldefrag(url).url in self.allowed


class _Tree:
    """Every process the job started, also those whose parent has gone."""

    def __init__(self, pid: int) -> None:
        self.root = psutil.Process(pid)
        self.seen: set[psutil.Process] = {self.root}

    def rss(self) -> int:
        try:
            self.seen.update(self.root.children(recursive=True))
        except psutil.NoSuchProcess:
            pass
        total = 0
        for process in self.seen:
            try:
                total += process.memory_info().rss
            except psutil.NoSuchProcess:
                continue
        return total

    def kill(self) -> None:
        try:
            self.rss()  # one last look for children
        except psutil.Error:
            pass
        for process in self.seen:
            try:
                process.kill()  # psutil refuses a reused process id
            except psutil.Error:
                continue
        psutil.wait_procs(list(self.seen - {self.root}), timeout=5)


def _disk_use(directory: Path) -> int:
    total = 0
    for folder, _, names in os.walk(directory):
        for name in names:
            with contextlib.suppress(OSError):  # gone meanwhile
                total += os.lstat(os.path.join(folder, name)).st_blocks * 512
    return total


async def _watch(tree: _Tree, proxy: JobProxy, directory: Path, capture: bool) -> str:
    while True:
        used = await asyncio.to_thread(tree.rss)
        if used > MEMORY_LIMIT_BYTES:
            return "the page used too much memory"
        if await asyncio.to_thread(_disk_use, directory) > DISK_LIMIT_BYTES:
            return "the page used too much disk space"
        if proxy.exhausted and not capture:  # a capture keeps what arrived
            return "the page is over the 100 MB limit or the run download budget"
        await asyncio.sleep(POLL_SECONDS)


async def _talk(process: asyncio.subprocess.Process, job: dict, rules: NavigationRules) -> dict:
    process.stdin.write(json.dumps(job).encode() + b"\n")
    await process.stdin.drain()
    while line := await process.stdout.readline():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if "nav" in message:
            process.stdin.write(json.dumps({"allow": rules.allows(str(message["nav"]))}).encode() + b"\n")
            await process.stdin.drain()
        elif "result" in message:
            return message["result"]
        elif "error" in message:
            raise FetchError(rules.problem or str(message["error"]))
    raise FetchError("the browser stopped unexpectedly")


async def browse(
    browser: Browser, url: str, *, vetted: Callable[[str, int], Awaitable[tuple[str, int]]], check_first: bool,
    filename: str | None, expect_file: bool, budget: Budget, scratch: Path,
    use: Callable[[BrowserResult], Awaitable[object]], seconds: int = PAGE_SECONDS, capture: bool = False,
    recheck: Callable[[], object] = lambda: None,
) -> object:
    """Open `url`, hand the file it gave to `use`, and leave no process or file behind. `recheck` runs
    just before the browser starts, after every wait, and raises when it may not start any more."""

    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="browser-", dir=scratch))
    try:
        granted, proxy = await budget.reserve(FILE_MAX_BYTES), None
        try:
            if granted <= 0:
                raise FetchError("run download budget exhausted")
            async with JobProxy(vetted, granted) as proxy:
                rules = NavigationRules(check_first=check_first, filename=filename)
                job = {"url": url, "expect_file": expect_file, "directory": str(directory), "seconds": seconds,
                       "settle": SETTLE_SECONDS, "file_limit": FILE_MAX_BYTES + 1024 ** 2, "capture": capture,
                       "port": proxy.port, "username": proxy.username, "password": proxy.password}
                recheck()  # nothing waits between here and the start of the browser in _run
                result = await _run(browser, job, rules, proxy, directory, seconds + GRACE_SECONDS)
                if not capture and not rules.gave(str(result["url"])):
                    raise FetchError("the browser received a file from an address Delibra did not check")
        finally:
            await budget.release(granted - min(granted, proxy.used if proxy else 0))
        incomplete = result.get("incomplete")
        if capture and proxy.exhausted:
            incomplete = "the page is over the 100 MB limit or the run download budget"
        return await use(BrowserResult(
            str(result["url"]), directory / "result", (directory / "copy") if (directory / "copy").is_file() else None,
            incomplete, result.get("copy_problem"), result.get("boxed") is True,
            media=str(result.get("media") or ""),
        ))
    finally:
        await asyncio.to_thread(shutil.rmtree, directory, ignore_errors=True)


async def _run(browser: Browser, job: dict, rules: NavigationRules, proxy: JobProxy, directory: Path,
               seconds: float) -> dict:
    # Nothing of the user's: no home, no variables, and every temporary file in the job's folder.
    env = {"HOME": str(directory), "TMPDIR": str(directory), "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8",
           "PLAYWRIGHT_BROWSERS_PATH": str(browser.browsers),
           "MAC_CHROMIUM_TMPDIR": str(directory)}  # Chromium on macOS ignores TMPDIR
    process = await asyncio.create_subprocess_exec(
        str(browser.python), "-I", str(WORKER), cwd=directory, env=env, start_new_session=True,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        limit=LINE_MAX_BYTES,
    )
    tree = _Tree(process.pid)
    talking = asyncio.create_task(_talk(process, job, rules))
    watching = asyncio.create_task(_watch(tree, proxy, directory, job["capture"]))
    try:
        done, _ = await asyncio.wait((talking, watching), timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        if talking in done:
            return talking.result()
        raise FetchError(watching.result() if watching in done else "the page took too long")
    except (OSError, ValueError, psutil.Error) as exc:
        raise FetchError("the browser stopped unexpectedly") from exc
    finally:
        for task in (talking, watching):
            task.cancel()
        await asyncio.gather(talking, watching, return_exceptions=True)
        await asyncio.shield(asyncio.to_thread(tree.kill))
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        await process.wait()
