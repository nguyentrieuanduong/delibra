"""Settings → Converter install: a job runs `python -m app.converter_env install` as a child."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from app import converter_install as ci


def script(tmp_path: Path, name: str, body: str) -> list[str]:
    path = tmp_path / name
    path.write_text(body)
    return [sys.executable, str(path)]


def test_a_finished_install_clears_the_status(tmp_path) -> None:
    job = ci.InstallJob(tmp_path, argv=script(tmp_path, "ok.py", "print('ready')\n"))
    asyncio.run(job.run())
    assert ci.read_status(tmp_path) is None


def test_a_failed_install_keeps_the_last_line(tmp_path) -> None:
    argv = script(tmp_path, "bad.py", "import sys\nprint('converter_env: install failed: no network', file=sys.stderr)\nsys.exit(1)\n")
    asyncio.run(ci.InstallJob(tmp_path, argv=argv).run())
    status = ci.read_status(tmp_path)
    assert status["status"] == "failed" and "no network" in status["error"]


GRANDCHILD = (
    "import os, signal, subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)\n"
    "def stop(*_):\n"
    "    os.killpg(child.pid, 9); child.wait(); sys.exit(130)\n"
    "signal.signal(signal.SIGINT, stop)\n"
    # A visible PID must mean SIGINT can already reap the worker.
    "open(sys.argv[1], 'w').write(str(child.pid))\n"
    "time.sleep(120)\n"
)


def wait_for(path: Path) -> int:
    for _ in range(200):
        if path.exists() and path.read_text():
            return int(path.read_text())
        import time; time.sleep(0.05)
    raise AssertionError("the installer did not start its worker")


def test_cancel_lets_the_installer_stop_its_own_worker(tmp_path) -> None:
    """Review PK-3: the worker is in another session; SIGINT lets the installer kill it."""
    pid_file = tmp_path / "worker.pid"
    job = ci.InstallJob(tmp_path, argv=[*script(tmp_path, "slow.py", GRANDCHILD), str(pid_file)])

    async def go() -> int:
        task = asyncio.create_task(job.run())
        worker = await asyncio.to_thread(wait_for, pid_file)
        await job.cancel()
        await asyncio.wait_for(task, 20)
        return worker

    worker = asyncio.run(go())
    assert ci.read_status(tmp_path)["error"] == "cancelled"
    with pytest.raises(ProcessLookupError):
        os.kill(worker, 0)


def test_cancel_before_the_child_starts_still_cancels(tmp_path) -> None:
    job = ci.InstallJob(tmp_path, argv=script(tmp_path, "s.py", "import time; time.sleep(60)\n"))

    async def go() -> None:
        await job.cancel()  # immediately, before run() spawned anything
        await asyncio.wait_for(job.run(), 20)

    asyncio.run(go())
    assert ci.read_status(tmp_path)["error"] == "cancelled"


def test_shutdown_cancels_the_task_and_the_worker(tmp_path) -> None:
    pid_file = tmp_path / "worker.pid"
    job = ci.InstallJob(tmp_path, argv=[*script(tmp_path, "slow.py", GRANDCHILD), str(pid_file)])

    async def go() -> int:
        task = asyncio.create_task(job.run())
        worker = await asyncio.to_thread(wait_for, pid_file)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return worker

    worker = asyncio.run(go())
    with pytest.raises(ProcessLookupError):
        os.kill(worker, 0)


def test_startup_marks_a_cut_install_interrupted(tmp_path) -> None:
    ci.write_status(tmp_path, "installing")
    ci.mark_interrupted(tmp_path)
    assert ci.read_status(tmp_path)["status"] == "interrupted"


IGNORES_SIGINT = (
    "import json, os, signal, subprocess, sys, time\n"
    "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)\n"
    "import psutil\n"
    "step = sys.argv[sys.argv.index('--step-file') + 1]\n"
    "open(step, 'w').write(json.dumps({'pid': child.pid, 'create_time': psutil.Process(child.pid).create_time()}))\n"
    "time.sleep(120)\n"
)


def test_grace_expiry_still_stops_the_recorded_readiness_step(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(ci, "CANCEL_GRACE_SECONDS", 0.5)
    job = ci.InstallJob(tmp_path, argv=script(tmp_path, "hung.py", IGNORES_SIGINT) + ["--step-file", str(ci.step_path(tmp_path))])

    async def go() -> int:
        task = asyncio.create_task(job.run())
        step = await asyncio.to_thread(wait_for_step, ci.step_path(tmp_path))
        await job.cancel()
        await asyncio.wait_for(task, 20)
        return step

    step = asyncio.run(go())
    assert ci.read_status(tmp_path)["error"] == "cancelled"
    with pytest.raises(ProcessLookupError):
        os.kill(step, 0)


def test_a_stale_step_record_never_kills_a_stranger(tmp_path) -> None:
    ci.step_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    ci.step_path(tmp_path).write_text(json.dumps({"pid": os.getpid(), "create_time": 1.0}))
    asyncio.run(ci.kill_recorded_step(tmp_path))  # create time differs: nothing happens
    os.kill(os.getpid(), 0)


def test_duplicate_cancel_and_cancel_during_spawn(tmp_path) -> None:
    job = ci.InstallJob(tmp_path, argv=script(tmp_path, "s.py", "import time; time.sleep(60)\n"))

    async def go() -> None:
        task = asyncio.create_task(job.run())
        await asyncio.sleep(0)  # run() is inside create_subprocess_exec
        await asyncio.gather(job.cancel(), job.cancel())
        await asyncio.wait_for(task, 20)

    asyncio.run(go())
    assert ci.read_status(tmp_path)["error"] == "cancelled" and not job.running()


def test_a_failed_first_status_write_frees_the_job(tmp_path, monkeypatch) -> None:
    def broken(*args, **kwargs):
        raise OSError("read-only")
    monkeypatch.setattr(ci, "write_status", broken)
    job = ci.InstallJob(tmp_path, argv=script(tmp_path, "ok.py", "print('ready')\n"))
    with pytest.raises(OSError):
        asyncio.run(job.run())
    assert not job.running()  # a retry may start


def wait_for_step(path: Path) -> int:
    import time

    for _ in range(200):
        try:
            return json.loads(path.read_text())["pid"]
        except (FileNotFoundError, json.JSONDecodeError):
            time.sleep(0.05)
    raise AssertionError("the installer did not report a step")


@pytest.mark.parametrize("link", ["directory", "log"])
def test_job_never_writes_through_links(tmp_path, link):
    target = tmp_path / "target"
    target.mkdir()
    directory = tmp_path / "envs"
    if link == "directory":
        directory.symlink_to(target)
    else:
        directory.mkdir()
        (directory / ci.LOG_NAME).symlink_to(target / "stranger")
    job = ci.InstallJob(tmp_path, argv=script(tmp_path, "ok.py", "print('ready')\n"))
    with pytest.raises(OSError):
        asyncio.run(job.run())
    assert not list(target.iterdir())
    assert not job.running()


def test_shutdown_records_interruption(tmp_path):
    job = ci.InstallJob(tmp_path, argv=script(tmp_path, "slow.py", "import time; time.sleep(120)"))

    async def go():
        task = asyncio.create_task(job.run())
        while job.process is None:
            await asyncio.sleep(0.01)
        await job.cancel(shutdown=True)
        await task

    asyncio.run(go())
    assert ci.read_status(tmp_path)["status"] == "interrupted"


def test_forced_cleanup_keeps_reservation_and_kills_entire_group(tmp_path, monkeypatch):
    import psutil
    pid_file = tmp_path / "child"
    body = """import sys, signal, time, subprocess
signal.signal(signal.SIGINT, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, '-c',
    "import signal,time,os,sys;signal.signal(signal.SIGTERM,signal.SIG_IGN);open(sys.argv[1],'w').write(str(os.getpid()));time.sleep(30)",sys.argv[1]])
time.sleep(30)
"""
    job = ci.InstallJob(tmp_path, argv=[*script(tmp_path, "group.py", body), str(pid_file)])
    monkeypatch.setattr(ci, "CANCEL_GRACE_SECONDS", 0.1)
    checked = []

    async def cleanup(*args):
        await asyncio.sleep(0.1)
        checked.append(job.running())

    monkeypatch.setattr(ci, "kill_recorded_step", cleanup)

    async def go():
        task = asyncio.create_task(job.run())
        child = psutil.Process(await asyncio.to_thread(wait_for, pid_file))
        try:
            await job.cancel()
            await task
            assert checked == [True]
            child.wait(3)
        finally:
            if child.is_running():
                child.kill()

    asyncio.run(go())


def test_status_cleanup_never_touches_a_replacement(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    for name in (ci.STATUS_NAME, ci.STEP_NAME):
        (target / name).write_text("keep")
    body = """from pathlib import Path
import sys
directory = Path(sys.argv[1])
directory.rename(directory.with_name('old'))
directory.symlink_to(sys.argv[2])
"""
    argv = [*script(tmp_path, "switch.py", body), str(tmp_path / "envs"), str(target)]
    asyncio.run(ci.InstallJob(tmp_path, argv=argv).run())
    assert (target / ci.STATUS_NAME).read_text() == (target / ci.STEP_NAME).read_text() == "keep"


def test_disconnected_cancel_request_does_not_abandon_worker_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(ci, "CANCEL_GRACE_SECONDS", 0.1)
    entered, resume = asyncio.Event(), asyncio.Event()
    cleanup = ci.kill_recorded_step

    async def delayed(*args):
        entered.set()
        await resume.wait()
        await cleanup(*args)

    monkeypatch.setattr(ci, "kill_recorded_step", delayed)
    argv = [*script(tmp_path, "hung.py", IGNORES_SIGINT), "--step-file", str(ci.step_path(tmp_path))]
    job = ci.InstallJob(tmp_path, argv=argv)

    async def go():
        task = asyncio.create_task(job.run())
        pid = await asyncio.to_thread(wait_for_step, ci.step_path(tmp_path))
        request = asyncio.create_task(job.cancel())
        await asyncio.wait_for(entered.wait(), 10)
        request.cancel()
        try:
            with pytest.raises(asyncio.CancelledError):
                await request
            assert job.running()
        finally:
            resume.set()
        await asyncio.wait_for(task, 10)
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)

    asyncio.run(go())


@pytest.mark.parametrize("pid", [0, 1, -1, 200, 301])
def test_force_stop_rejects_system_own_and_nonleader_pids(tmp_path, monkeypatch, pid):
    from types import SimpleNamespace
    import psutil

    path = ci.step_path(tmp_path)
    path.parent.mkdir()
    path.write_text(json.dumps({"pid": pid, "create_time": 1.0}))
    monkeypatch.setattr(psutil, "Process", lambda n: SimpleNamespace(pid=n, create_time=lambda: 1.0))
    monkeypatch.setattr(os, "getpgrp", lambda: 200)
    monkeypatch.setattr(os, "getpgid", lambda n: 300 if n == 301 else n)
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("unsafe group"))
    asyncio.run(ci.kill_recorded_step(tmp_path))
    assert not path.exists()

def test_job_includes_formats_only_for_lightweight(tmp_path):
    from app.converter_install import InstallJob
    assert "--formats" not in InstallJob.argv_default(tmp_path)
    assert InstallJob.argv_default(tmp_path, ("word", "excel"))[-2:] == [
        "--formats", "word,excel"]
