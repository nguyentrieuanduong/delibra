from __future__ import annotations

import asyncio
import os
from pathlib import Path
import time

from app import pi_launch, pi_sandbox
from app.pi_launch import run_launch
from tests.test_pi_sandbox import fake_tools


def launch_of(tmp_path: Path, code: str) -> pi_sandbox.Launch:
    return pi_sandbox.wrapped(pi_sandbox.new_root(tmp_path), fake_tools(tmp_path, code), {}, ["/bin/true"])


def gone(pid: Path) -> bool:
    for _ in range(100):  # a killed child is reaped by launchd or init a moment later
        try:
            os.kill(int(pid.read_text()), 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


def test_a_launch_that_runs_too_long_leaves_no_process(tmp_path: Path) -> None:
    pid = tmp_path / "pid"
    launch = launch_of(tmp_path, f'import os,time; open({str(pid)!r},"w").write(str(os.getpid())); time.sleep(60)')
    ran = asyncio.run(run_launch(launch, tmp_path, "", 1.0))
    assert ran.code is None and "within 1 seconds" in ran.stopped and gone(pid)


def test_a_child_that_outlives_its_parent_is_stopped_at_once(tmp_path: Path) -> None:
    pid = tmp_path / "pid"
    launch = launch_of(tmp_path, "import subprocess,sys; print('done', flush=True); "
                       f'open({str(pid)!r},"w").write(str(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]).pid))')
    started = time.monotonic()
    ran = asyncio.run(run_launch(launch, tmp_path, "", 30.0))
    assert (ran.code, ran.out) == (0, "done\n") and time.monotonic() - started < 10 and gone(pid)


def test_both_outputs_share_one_limit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pi_launch, "OUTPUT_MAX", 1024 ** 2)
    code = "import sys; [stream.write('x' * %d) for stream in (sys.stdout, sys.stderr)]"
    fits = asyncio.run(run_launch(launch_of(tmp_path, code % 500_000), tmp_path, "", 30.0))
    assert (fits.code, len(fits.out), len(fits.err)) == (0, 500_000, 500_000)

    async def too_much() -> pi_launch.Ran:
        before = len(os.listdir("/dev/fd"))
        ran = await run_launch(launch_of(tmp_path, code % 600_000), tmp_path, "", 30.0)
        await asyncio.sleep(0.05)
        assert len(os.listdir("/dev/fd")) <= before  # no pipe stays open
        return ran

    over = asyncio.run(too_much())
    assert (over.code, over.out) == (None, "") and "more than 1 MB" in over.stopped


def test_a_writer_that_ignores_the_stop_does_not_hold_the_next_launch(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pi_launch, "OUTPUT_MAX", 1024 ** 2)
    stubborn = ("import os,signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"open({str(tmp_path / 'pid')!r},'w').write(str(os.getpid()))\nwhile True: os.write(1, b'x' * 65536)")

    async def both() -> tuple[pi_launch.Ran, pi_launch.Ran]:
        async with asyncio.timeout(10):  # its unread output once kept the clean-up waiting for ever
            return (await run_launch(launch_of(tmp_path, stubborn), tmp_path, "", 30.0),
                    await run_launch(launch_of(tmp_path, "print('next')"), tmp_path, "", 30.0))

    over, after = asyncio.run(both())
    assert "more than 1 MB" in over.stopped and after.out == "next\n" and gone(tmp_path / "pid")


def test_a_process_that_ends_just_as_it_is_stopped_is_no_error(tmp_path: Path, monkeypatch) -> None:
    # macOS refuses a signal to a group with nothing left but a process that ended and wasn't collected yet.
    collect = os.waitpid

    def late(pid: int, options: int) -> tuple[int, int]:
        time.sleep(2.0)
        return collect(pid, options)

    monkeypatch.setattr(os, "waitpid", late)

    async def one() -> pi_launch.Ran:
        before = len(os.listdir("/dev/fd"))
        ran = await run_launch(launch_of(tmp_path, "print('done')"), tmp_path, "", 1.0)
        await asyncio.sleep(0.05)
        assert len(os.listdir("/dev/fd")) <= before  # the clean-up went on to its end
        return ran

    assert "within 1 seconds" in asyncio.run(one()).stopped
