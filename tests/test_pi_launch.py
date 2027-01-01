from __future__ import annotations

import asyncio
import os
from pathlib import Path
import signal
import subprocess
import time

import pytest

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


async def ignoring_the_stop(tmp_path: Path) -> tuple[asyncio.Task, Path]:
    """A launch under way, whose process won't end when it is asked to."""

    pid = tmp_path / "pid"
    code = ("import os,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"open({str(tmp_path / 'new')!r},'w').write(str(os.getpid())); os.rename({str(tmp_path / 'new')!r}, {str(pid)!r}); time.sleep(60)")
    task = asyncio.create_task(run_launch(launch_of(tmp_path, code), tmp_path, "", 30.0))
    async with asyncio.timeout(20):
        while not pid.exists():
            await asyncio.sleep(0.02)
    return task, pid


def test_cancelling_during_the_clean_up_does_not_cut_it_short(tmp_path: Path) -> None:
    async def cancelled() -> None:
        task, pid = await ignoring_the_stop(tmp_path)
        for _ in range(4):
            task.cancel()
            await asyncio.sleep(0.05)
        assert not task.done()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert gone(pid)

    asyncio.run(cancelled())


@pytest.mark.parametrize("steps", range(6))
def test_a_loop_that_closes_during_the_clean_up_leaves_no_process(tmp_path: Path, steps: int) -> None:
    async def abandoned() -> Path:
        task, pid = await ignoring_the_stop(tmp_path)
        task.cancel()
        for _ in range(steps):
            await asyncio.sleep(0)
        return pid  # and asyncio.run cancels everything that is left

    assert gone(asyncio.run(abandoned()))


def test_a_launch_that_takes_too_much_memory_is_stopped(tmp_path: Path, monkeypatch) -> None:
    # A server can send one line without an end: Pi keeps it all and prints nothing.
    monkeypatch.setattr(pi_launch, "MEMORY_MAX", 100 * 1024 ** 2)
    pid = tmp_path / "pid"
    hungry = (f"import os,subprocess,sys,time; open({str(pid)!r},'w').write(str(os.getpid())); "
              "subprocess.run([sys.executable, '-c', 'import time; kept = bytes(range(256)) * 700_000; time.sleep(60)'])")
    started = time.monotonic()
    ran = asyncio.run(run_launch(launch_of(tmp_path, hungry), tmp_path, "", 30.0))
    assert ran.code is None and ran.stopped == "Pi used more than 100 MB of memory, so it was stopped"
    assert time.monotonic() - started < 15 and gone(pid)


def test_a_start_ends_the_launch_a_killed_delibra_left(tmp_path: Path) -> None:
    launches = [launch_of(tmp_path, "import time; time.sleep(60)") for _ in range(2)]
    left, unrelated = (subprocess.Popen(launch.argv, env=launch.env, start_new_session=True) for launch in launches)
    try:
        launches[1].root.rename(tmp_path / "elsewhere")  # not among the launch folders: not Delibra's to end
        pi_sandbox.sweep(tmp_path)
        assert left.wait(5) == -signal.SIGKILL and not launches[0].root.exists() and unrelated.poll() is None
    finally:
        for process in (left, unrelated):
            process.kill()
            process.wait()


async def guarded(tmp_path: Path, code: str, reasons: list[str]) -> tuple[int | None, bytes]:
    """As a turn does: it reads the output itself, and `guard` runs beside it."""

    launch = launch_of(tmp_path, code)
    process = await asyncio.create_subprocess_exec(*launch.argv, env=launch.env, stdout=asyncio.subprocess.PIPE, start_new_session=True)

    async def stop(reason: str) -> None:
        reasons.append(reason)
        os.killpg(process.pid, signal.SIGKILL)

    guard = asyncio.create_task(pi_launch.guard(process, stop))
    async with asyncio.timeout(10):
        out = await process.stdout.read()
        await asyncio.gather(guard, process.wait())
    return process.returncode, out


def test_a_turn_ends_although_a_child_still_holds_its_output(tmp_path: Path) -> None:
    pid, reasons = tmp_path / "pid", []
    code, out = asyncio.run(guarded(tmp_path, "import subprocess,sys; print('done', flush=True); "
        f'open({str(pid)!r},"w").write(str(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]).pid))', reasons))
    assert (code, out, reasons) == (0, b"done\n", []) and gone(pid)


def test_a_turn_is_stopped_above_the_memory_limit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pi_launch, "MEMORY_MAX", 1024 ** 2)
    reasons: list[str] = []
    code, _ = asyncio.run(guarded(tmp_path, "import time; time.sleep(60)", reasons))
    assert code == -signal.SIGKILL and reasons == ["Pi used more than 1 MB of memory, so it was stopped"]
