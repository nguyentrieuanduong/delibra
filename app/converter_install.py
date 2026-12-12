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

from app.converter_env import REPO, _small_file
from app.storage import atomic_write_bytes, utc_now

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


def write_status(home: Path, status: str, error: str | None = None) -> None:
    payload = {"status": status, "error": error, "updated_at": utc_now()}
    atomic_write_bytes(_dir(home) / STATUS_NAME, json.dumps(payload).encode("utf-8"))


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


async def kill_recorded_step(home: Path, record_path: Path | None = None) -> None:
    """After the grace: the readiness step the installer recorded, only if that exact process
    (pid and create time) still exists; its pid is its group id (start_new_session)."""

    import psutil

    path = record_path or step_path(home)
    try:
        record = json.loads(_small_file(path))
        process = psutil.Process(int(record["pid"]))
        if process.create_time() != record["create_time"]:
            return
        os.killpg(process.pid, signal.SIGKILL)
        await asyncio.to_thread(process.wait, STEP_KILL_SECONDS)
    except (OSError, ValueError, KeyError, TypeError, psutil.Error):
        return
    finally:
        path.unlink(missing_ok=True)


def mark_interrupted(home: Path) -> None:
    status = read_status(home)
    if status is not None and status.get("status") == "installing":
        write_status(home, "interrupted", "the install was stopped when Delibra stopped")


class InstallJob:
    @staticmethod
    def argv_default(home: Path) -> list[str]:
        tool = "uv" if shutil.which("uv") else "pip"
        return [sys.executable, "-m", "app.converter_env", "install", "--tool", tool,
                "--home", str(home.resolve()), "--step-file", str(step_path(home).absolute())]

    def __init__(self, home: Path, *, argv: list[str] | None = None) -> None:
        self.home = home
        self.argv = argv or self.argv_default(home)
        self.step = step_path(home)
        if argv is None and "--step-file" in self.argv:
            self.step = self.step.with_suffix(f".{uuid.uuid4().hex}.step")
            self.argv[self.argv.index("--step-file") + 1] = str(self.step.absolute())
        self.shutdown_requested = False
        self.process: asyncio.subprocess.Process | None = None
        self.cancel_requested = False
        self.finished = False
        self._stopping = asyncio.Lock()  # Cancel, a second Cancel and shutdown share one stop

    def running(self) -> bool:
        return not self.finished

    def _cancelled(self) -> None:
        if self.shutdown_requested:
            write_status(self.home, "interrupted", "the install was stopped when Delibra stopped")
        else:
            write_status(self.home, "failed", "cancelled")

    async def run(self) -> None:
        try:  # everything, the first status write too, inside the cleanup scope (re-review PK-3)
            log = _dir(self.home) / LOG_NAME
            if log.is_symlink():
                raise OSError("the converter install log is a symbolic link")
            atomic_write_bytes(log, b"")
            self.step.unlink(missing_ok=True)
            write_status(self.home, "installing")
            if self.cancel_requested:
                self._cancelled()
                return
            with os.fdopen(os.open(log, os.O_WRONLY | os.O_NOFOLLOW), "wb") as handle:
                self.process = await asyncio.create_subprocess_exec(
                    *self.argv, cwd=REPO, stdin=asyncio.subprocess.DEVNULL,
                    stdout=handle, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
                if self.cancel_requested:
                    await self._stop()
                try:
                    code = await self.process.wait()
                except asyncio.CancelledError:  # shutdown: the installer cleans up, then we go
                    await self._stop()
                    raise
            if code == 0:
                (self.home / "envs" / STATUS_NAME).unlink(missing_ok=True)
            elif self.cancel_requested:
                self._cancelled()
            else:
                with log.open("rb") as stream:
                    stream.seek(max(0, os.fstat(stream.fileno()).st_size - 4096))
                    lines = stream.read(4096).decode("utf-8", "replace").strip().splitlines()
                write_status(self.home, "failed", (lines[-1] if lines else f"exit {code}")[:300])
        finally:
            async with self._stopping:
                self.finished = True
                if self.process is not None:
                    self.step.unlink(missing_ok=True)

    async def _stop(self) -> None:
        async with self._stopping:
            process = self.process
            if process is None or process.returncode is not None:
                return
            try:
                os.kill(process.pid, signal.SIGINT)  # the installer only, not its group
                await asyncio.wait_for(asyncio.shield(process.wait()), CANCEL_GRACE_SECONDS)
            except (ProcessLookupError, TimeoutError):
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
                await kill_recorded_step(self.home, self.step)  # its worker runs in its own session

    async def cancel(self, *, shutdown: bool = False) -> None:
        self.shutdown_requested |= shutdown
        self.cancel_requested = True
        await self._stop()
