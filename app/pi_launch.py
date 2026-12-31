"""Running one Pi launch to its end, with a limit on time, output and memory and nothing left behind."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import os
from pathlib import Path
import signal

import psutil

from app.doc_convert import process_tree_rss
from app.health import kill_leftovers
from app.pi_sandbox import Launch, settled

OUTPUT_MAX = 8 * 1024 * 1024  # stdout and stderr together
GRACE_SECONDS = 1.0
# srt and Pi need about 250 MB. A server that never ends its line or its error text makes Pi keep all of it.
MEMORY_MAX = 1024 ** 3
MEMORY_POLL_SECONDS = 0.5


@dataclass(frozen=True)
class Ran:
    code: int | None
    out: str = ""
    err: str = ""
    stopped: str = ""  # why Delibra ended it; what it wrote until then is not used


class _TooMuch(Exception):
    """The text completes "Pi …, so it was stopped"."""


def _size(size: int) -> str:
    return f"{size // 1024 ** 3} GB" if size >= 1024 ** 3 else f"{size // 1024 ** 2} MB"


async def run_launch(launch: Launch, cwd: Path, prompt: str, seconds: float) -> Ran:
    """No process of its group stays behind, also when the first one ends before its children."""

    process = await asyncio.create_subprocess_exec(
        *launch.argv, cwd=cwd, env=launch.env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True)
    left = OUTPUT_MAX

    async def read(stream: asyncio.StreamReader) -> str:
        nonlocal left
        kept = bytearray()
        while chunk := await stream.read(65_536):
            left -= len(chunk)
            if left < 0:
                raise _TooMuch(f"wrote more than {OUTPUT_MAX // 1024 ** 2} MB")
            kept += chunk
        return kept.decode("utf-8", "replace")

    async def write() -> None:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            process.stdin.write(prompt.encode("utf-8"))
            await process.stdin.drain()
            process.stdin.close()

    async def ended() -> int:
        # process.wait() would go on until every child holding a pipe has ended too, and while output is unread.
        while process.returncode is None:
            await asyncio.sleep(0.02)
        kill_leftovers(process.pid)
        return process.returncode

    async def watch() -> None:
        while not (await asyncio.wait({work[0]}, timeout=MEMORY_POLL_SECONDS))[0]:
            try:
                used = await asyncio.to_thread(process_tree_rss, process.pid)
            except psutil.NoSuchProcess:
                return
            except psutil.Error:
                raise _TooMuch("could not be watched for its use of memory") from None
            if used > MEMORY_MAX:
                raise _TooMuch(f"used more than {_size(MEMORY_MAX)} of memory")

    async def discard(stream: asyncio.StreamReader) -> None:
        while await stream.read(65_536):
            pass

    async def end() -> None:
        for task in work:
            task.cancel()
        await asyncio.gather(*work, return_exceptions=True)
        process.stdin.close()
        # Read on while it is stopped: a pipe closes only once it has been read to its end.
        rest = asyncio.gather(discard(process.stdout), discard(process.stderr), return_exceptions=True)
        for number in (signal.SIGTERM, signal.SIGKILL):
            if process.returncode is None:
                # macOS answers EPERM when all that is left is a process that ended and wasn't collected yet.
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, number)
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(GRACE_SECONDS):
                        await ended()
        kill_leftovers(process.pid)
        with contextlib.suppress(TimeoutError):  # only a child that left the group can still hold them
            async with asyncio.timeout(GRACE_SECONDS):
                await rest
                await process.wait()

    work = [asyncio.create_task(item) for item in (ended(), read(process.stdout), read(process.stderr), write(), watch())]
    try:
        async with asyncio.timeout(seconds):
            code, out, err, *_ = await asyncio.gather(*work)
        return Ran(code, out, err)
    except TimeoutError:
        return Ran(None, stopped=f"Pi did not finish within {seconds:g} seconds")
    except _TooMuch as exc:
        return Ran(None, stopped=f"Pi {exc}, so it was stopped")
    finally:
        ending = asyncio.create_task(end())
        try:
            await asyncio.shield(ending)
        except asyncio.CancelledError:  # the caller removes the folder next, so nothing may still run
            await settled(ending)
            raise
        finally:  # a closing event loop cancels `ending` too, perhaps before its first step
            kill_leftovers(process.pid)
