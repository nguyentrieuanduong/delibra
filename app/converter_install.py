"""Settings → Converter → Install/Update: the same `python -m app.converter_env install` the
script runs, as a child (install packs design PK-D2). One job per app, reserved before the
redirect; Cancel sends SIGINT so the installer cancels its readiness conversion (whose worker
runs in its own session), rolls back and exits; after CANCEL_GRACE_SECONDS its group is killed."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
import json
import os
import shutil
import signal
import sys
from pathlib import Path

from app import platform_support
from app.converter_env import REPO, _directory, _small_file, write_at
from app.storage import utc_now

STATUS_NAME = "converter-install.json"
LOG_NAME = "converter-install.log"
STEP_NAME = "converter-install.step"
CANCEL_GRACE_SECONDS = 60
STEP_KILL_SECONDS = 5


def _dir(home: Path) -> Path:
    path = home / "envs"
    if path.is_symlink():
        raise OSError("the converter install directory is a symbolic link")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def write_status(home: Path, status: str, error: str | None = None, *, parent: int | None = None) -> None:
    payload = {"status": status, "error": error, "updated_at": utc_now()}
    if parent is None:
        with _directory(_dir(home)) as fd:
            write_status(home, status, error, parent=fd)
        return
    write_at(parent, STATUS_NAME, json.dumps(payload).encode())


def read_status(home: Path) -> dict | None:
    if (home / "envs").is_symlink():
        return None
    try:
        data = json.loads(_small_file(home / "envs" / STATUS_NAME))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def step_path(home: Path) -> Path:
    return home / "envs" / STEP_NAME


async def kill_recorded_step(home: Path, record_path: Path | None = None, parent: int | None = None) -> None:
    """After the grace: the readiness step the installer recorded, only if that exact process
    (pid and create time) still exists; its pid is its group id (start_new_session)."""

    import psutil

    path = (record_path or step_path(home)).name if parent is not None else step_path(home)
    try:
        record = json.loads(_small_file(path, parent=parent))
        pid = record["pid"]
        if type(pid) is not int or pid <= 1 or pid == os.getpgrp() or os.getpgid(pid) != pid:
            return
        process = psutil.Process(pid)
        if process.create_time() != record["create_time"]:
            return
        os.killpg(process.pid, signal.SIGKILL)
        await asyncio.to_thread(process.wait, STEP_KILL_SECONDS)
    except (OSError, ValueError, KeyError, TypeError, OverflowError, psutil.Error):
        return
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path, dir_fd=parent)


def mark_interrupted(home: Path) -> None:
    status = read_status(home)
    if status is not None and status.get("status") == "installing":
        write_status(home, "interrupted", "the install was stopped when Delibra stopped")


class InstallJob:
    @staticmethod
    def argv_default(home: Path, formats: tuple[str, ...] | None = None) -> list[str]:
        tool = "uv" if shutil.which("uv") else "pip"
        return [sys.executable, "-m", "app.converter_env", "install", "--tool", tool,
                "--home", str(home.resolve()), "--step-file", str(step_path(home).absolute()),
                "--sandbox-policy", platform_support.sandbox_policy_json()] + (
                    [] if formats is None else ["--formats", ",".join(formats)])

    def __init__(self, home: Path, *, argv: list[str] | None = None, formats: tuple[str, ...] | None = None) -> None:
        self.home = home
        self.argv = argv or self.argv_default(home, formats)
        self.step = step_path(home)
        if argv is None and "--step-file" in self.argv:
            self.step = self.step.with_suffix(f".{uuid.uuid4().hex}.step")
            self.argv[self.argv.index("--step-file") + 1] = str(self.step.absolute())
        self.shutdown_requested = False
        self.parent: int | None = None
        self._stop_task: asyncio.Task | None = None
        self.process: asyncio.subprocess.Process | None = None
        self.cancel_requested = False
        self.finished = False

    def running(self) -> bool:
        return not self.finished

    def _cancelled(self) -> None:
        if self.shutdown_requested:
            write_status(self.home, "interrupted", "the install was stopped when Delibra stopped", parent=self.parent)
        else:
            write_status(self.home, "failed", "cancelled", parent=self.parent)

    async def run(self) -> None:
        try:
            with _directory(_dir(self.home)) as parent:
                self.parent = parent
                try:
                    await self._run(parent)
                finally:
                    if self._stop_task is not None:
                        await asyncio.shield(self._stop_task)
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(self.step.name, dir_fd=parent)
        finally:
            self.finished = True

    async def _run(self, parent: int) -> None:
        if (self.home / "envs" / LOG_NAME).is_symlink():
            raise OSError("the converter install log is a symbolic link")
        write_at(parent, LOG_NAME, b"")
        write_status(self.home, "installing", parent=parent)
        if self.cancel_requested:
            self._cancelled()
            return
        args = self.argv
        pass_fds = ()
        if self.step != step_path(self.home):
            args = [*args, "--step-dir-fd", str(parent)]
            pass_fds = (parent,)
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(LOG_NAME, flags, dir_fd=parent), "r+b") as handle:
            self.process = await asyncio.create_subprocess_exec(
                *args, cwd=REPO, stdin=asyncio.subprocess.DEVNULL, pass_fds=pass_fds,
                stdout=handle, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
            if self.cancel_requested:
                await self._stop()
            try:
                code = await self.process.wait()
            except asyncio.CancelledError:
                await self._stop()
                raise
            if code == 0:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(STATUS_NAME, dir_fd=parent)
            elif self.cancel_requested:
                self._cancelled()
            else:
                handle.seek(max(0, os.fstat(handle.fileno()).st_size - 4096))
                lines = handle.read(4096).decode("utf-8", "replace").strip().splitlines()
                write_status(self.home, "failed", (lines[-1] if lines else f"exit {code}")[:300], parent=parent)

    async def _stop(self) -> None:
        if self.process is None:
            return
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._terminate(self.process))
        await asyncio.shield(self._stop_task)

    async def _terminate(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        try:
            os.kill(process.pid, signal.SIGINT)
            await asyncio.wait_for(process.wait(), CANCEL_GRACE_SECONDS)
        except (ProcessLookupError, TimeoutError):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
            await kill_recorded_step(self.home, self.step, self.parent)

    async def cancel(self, *, shutdown: bool = False) -> None:
        self.shutdown_requested |= shutdown
        self.cancel_requested = True
        await self._stop()
