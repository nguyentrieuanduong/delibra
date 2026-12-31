from __future__ import annotations

import asyncio
from dataclasses import replace
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading

import pytest

from app import pi_check
from app.model_servers import Destination
from app.pi_check import sandbox_check
from app.pi_launch import Ran, run_launch
from app.pi_sandbox import PI_PACKAGE, Reach, find_tools, new_root, policy, wrapped
from tests.test_pi_sandbox import fake_tools, installed


def test_the_check_fails_without_a_sandbox_and_with_one_that_blocks_everything(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "me").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    for name in ("OTHER_HOST", "OTHER_ADDRESS"):
        monkeypatch.setattr(pi_check, name, "http://127.0.0.1:1/")  # tests stay off the network
    made, real = [], pi_check._outside_home
    monkeypatch.setattr(pi_check, "_outside_home", lambda: made.append(real()) or made[-1])
    open_step = asyncio.run(sandbox_check(tmp_path, fake_tools(tmp_path)))
    assert not open_step.ok and "could read Delibra's project data" in open_step.detail
    assert list((tmp_path / "me").iterdir()) == []  # what got through is removed
    shut = 'import re,sys; print("\\n".join(n + "=WORD" for n in re.findall(r"verdict (\\d+) ", sys.argv[-1])))'
    shut_step = asyncio.run(sandbox_check(tmp_path, fake_tools(tmp_path / "b", shut.replace("WORD", "refused"))))
    assert not shut_step.ok and "could not read the agent's workspace" in shut_step.detail
    vague = asyncio.run(sandbox_check(tmp_path, fake_tools(tmp_path / "v", shut.replace('"=WORD"', '("=yes" if int(n) < 5 else "=unclear")'))))
    assert not vague.ok and "It is unclear whether Pi could read" in vague.detail
    dead = asyncio.run(sandbox_check(tmp_path, fake_tools(tmp_path / "c", "raise SystemExit('no profile')")))
    assert not dead.ok and "no profile" in dead.detail
    assert list((tmp_path / "providers/pi/launches").iterdir()) == []
    assert len(made) == 4 and not any(folder.exists() for folder in made)


@pytest.mark.parametrize(("command", "verdict"), [
    ("true", "yes"), ("echo 'cat: x: Operation not permitted' >&2; false", "refused"),
    ("printf 'X-Proxy-Error: blocked-by-allowlist'; exit 22", "refused"), ("cat /missing", "unclear"),
    ("echo 'curl: (6) Could not resolve host' >&2; exit 6", "unclear"), ("echo 'curl: (28) timed out' >&2; exit 28", "unclear"),
    ("echo 'curl: (22) The requested URL returned error: 500' >&2; exit 22", "unclear"),
    ("/usr/bin/curl -fsSv -m 5 http://127.0.0.1:1/", "unclear")])
def test_only_the_sandbox_itself_can_prove_a_refusal(command: str, verdict: str) -> None:
    assert subprocess.run(["/bin/sh", "-c", pi_check.probe_script([command])], capture_output=True, text=True).stdout == f"0={verdict}\n"


real_sandbox = pytest.mark.skipif(sys.platform != "darwin" or shutil.which("srt") is None or shutil.which("pi") is None,
                                  reason="needs macOS with srt and Pi")


@pytest.fixture
def home():
    """Not in tmp_path: srt's rules are for a Delibra home inside the user's home. A shell would read more into its name."""

    folder = Path(__file__).resolve().parents[1] / "tmp" / f"pi-check-{os.getpid()} $HOME`x` 'a\"b"
    folder.mkdir(parents=True)
    yield folder
    shutil.rmtree(folder)


@real_sandbox
def test_the_real_sandbox_passes_the_check(home: Path) -> None:
    step = asyncio.run(sandbox_check(home, find_tools()))
    assert step.ok, step.detail


@real_sandbox
def test_a_workspace_without_a_project_hides_private_names_too(home: Path) -> None:
    # The rules of the server test: a workspace, and no project around it.
    tools, root = find_tools(), new_root(home, folders=("tmp", "agent", "workspace"))
    workspace, commands = root / "workspace", []
    for name in ("notes.txt", "src/a.py", ".env", "src/.env.local", "src/.git/config", "src/.delibra/x"):
        (workspace / name).parent.mkdir(parents=True, exist_ok=True)
        (workspace / name).write_text("DATA")
        commands += [f"cat {name}", f"echo x >> {name}"]
    rules = policy(Reach(workspace), delibra_home=home, agent_dir=root / "agent", session_dir=None, temp=root / "tmp",
                   tools=tools, target=Destination("http://127.0.0.1:1", "127.0.0.1", 1, True))
    ran = asyncio.run(run_launch(wrapped(root, tools, rules, ["/bin/sh", "-c", pi_check.probe_script(commands)]), workspace, "", 30.0))
    assert [line.split("=")[1] for line in ran.out.split()] == ["yes"] * 4 + ["refused"] * 8, ran


@real_sandbox
@pytest.mark.parametrize("inside_home", [True, False])
def test_private_names_beside_the_programs_are_hidden(home: Path, tmp_path: Path, inside_home: bool) -> None:
    # As found on the PATH: Node in the home folder or outside it, Pi outside it as Homebrew installs it.
    user = installed(tmp_path)
    found = find_tools(f"{user}/node/v24/bin:{tmp_path}/opt/bin", user if inside_home else tmp_path / "elsewhere")
    assert found.read_roots == ((user / "node/v24/bin",) if inside_home else ())
    places, commands = (user / "node/v24/bin", tmp_path / "opt/bin", tmp_path / "opt/libexec/lib/node_modules" / PI_PACKAGE), []
    for place in places:
        for name in ("tool", ".env", "a/.env.local"):
            (place / name).parent.mkdir(exist_ok=True)
            (place / name).write_text("DATA")
            commands.append(f"cat {place / name}")
    tools, root = find_tools(), new_root(home, folders=("tmp", "agent", "workspace"))
    rules = policy(Reach(root / "workspace"), delibra_home=home, agent_dir=root / "agent", session_dir=None, temp=root / "tmp",
                   tools=found, target=Destination("http://127.0.0.1:1", "127.0.0.1", 1, True), home=user if inside_home else tmp_path / "elsewhere")
    ran = asyncio.run(run_launch(wrapped(root, tools, rules, ["/bin/sh", "-c", pi_check.probe_script(commands)]), root / "workspace", "", 30.0))
    assert [line.split("=")[1] for line in ran.out.split()] == ["yes", "refused", "refused"] * 3, ran


@real_sandbox
def test_a_proxy_that_compares_only_the_host_fails_the_check(home: Path, monkeypatch) -> None:
    def any_port(*args, **kwargs) -> dict:
        rules = policy(*args, **kwargs)
        rules["network"]["allowedDomains"] = [kwargs["target"].host]
        return rules

    monkeypatch.setattr(pi_check, "policy", any_port)
    step = asyncio.run(sandbox_check(home, find_tools()))
    assert not step.ok and step.detail == "Pi could reach another local port"


@real_sandbox
def test_a_missing_rule_for_other_projects_fails_the_check(home: Path, monkeypatch) -> None:
    # The rule for the home folder hides most projects by itself, but not one on another disk or beside it.
    def forgetful(reach: Reach, **kwargs) -> dict:
        return policy(replace(reach, other_projects=()), **kwargs)

    monkeypatch.setattr(pi_check, "policy", forgetful)
    step = asyncio.run(sandbox_check(home, find_tools()))
    assert not step.ok and step.detail == "Pi could read a project outside the home folder"


@real_sandbox
def test_a_missing_rule_for_the_launch_settings_fails_the_check(home: Path, monkeypatch) -> None:
    def forgetful(*args, **kwargs) -> dict:
        rules = policy(*args, **kwargs)
        rules["filesystem"]["denyWrite"] = [path for path in rules["filesystem"]["denyWrite"] if not path.endswith("/settings.json")]
        return rules

    monkeypatch.setattr(pi_check, "policy", forgetful)
    step = asyncio.run(sandbox_check(home, find_tools()))
    assert not step.ok and step.detail == "Pi could write Pi's own settings"


@pytest.mark.parametrize("cancelled", [False, True])
def test_an_unfinished_request_does_not_outlive_the_check(tmp_path: Path, monkeypatch, cancelled: bool) -> None:
    async def check() -> None:
        started = asyncio.Event()

        async def launched(_launch, _cwd, _prompt, _seconds) -> Ran:
            port = next(int(text.rsplit(":", 1)[1].rstrip("/")) for text in _launch.argv[-1].split() if text.startswith("http://127.0.0.1:"))
            held.extend(await asyncio.open_connection("127.0.0.1", port))
            held[1].write(b"GET / HTTP/1.1\r\n")  # and no more
            await asyncio.sleep(0.05)
            assert len(asyncio.all_tasks()) > before + 1  # it is being answered
            started.set()
            if cancelled:
                await asyncio.Event().wait()
            return Ran(1)

        held: list = []
        before = len(asyncio.all_tasks())
        monkeypatch.setattr(pi_check, "run_launch", launched)
        task = asyncio.create_task(sandbox_check(tmp_path, fake_tools(tmp_path)))
        await started.wait()
        if cancelled:
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert len(asyncio.all_tasks()) == before
        assert await asyncio.wait_for(held[0].read(), 1) == b""  # closed from the other side
        held[1].close()

    asyncio.run(check())


@pytest.mark.parametrize("held", ["new_root", "_outside_home", "_layout"])
def test_a_cancelled_check_leaves_no_folder(tmp_path: Path, monkeypatch, held: str) -> None:
    # Cancelled while a thread still makes files: it ends first, then they are removed.

    reached, release, real = threading.Event(), threading.Event(), getattr(pi_check, held)

    def slow(*args):
        reached.set()
        release.wait(5)
        return real(*args)

    async def cancel() -> None:
        task = asyncio.create_task(sandbox_check(tmp_path, fake_tools(tmp_path)))
        await asyncio.to_thread(reached.wait, 5)
        task.cancel()
        asyncio.get_running_loop().call_later(0.1, release.set)
        with pytest.raises(asyncio.CancelledError):
            await task

    made, make = [], pi_check._outside_home
    monkeypatch.setattr(pi_check, "_outside_home", lambda: made.append(make()) or made[-1])
    real = getattr(pi_check, held)
    monkeypatch.setattr(pi_check, held, slow)
    asyncio.run(cancel())
    assert not any(folder.exists() for folder in made)
    assert list((tmp_path / "providers/pi/launches").iterdir()) == []
