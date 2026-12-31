"""The check that Pi's sandbox blocks and allows what it should on this machine (design 2026-12-26 revision 5).
No model is needed here."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
import contextlib
from dataclasses import dataclass, replace
from pathlib import Path
from shlex import quote
import shutil
import tempfile
from uuid import uuid4

from app.model_servers import Destination
from app.pi_launch import run_launch
from app.pi_sandbox import PiTools, Reach, in_thread, new_root, policy, wrapped

SANDBOX_SECONDS = 30.0
REQUEST_SECONDS = 5.0
# Neither exists, so no packet reaches anyone; a working sandbox refuses both without asking a name server.
OTHER_HOST = "http://delibra-check.invalid/"
OTHER_ADDRESS = "http://192.0.2.1/"


@dataclass(frozen=True)
class Step:
    name: str
    ok: bool
    detail: str = ""


def _layout(root: Path, stray: str, outside: Path) -> tuple[Reach, dict[str, tuple[bool, str]], dict[str, Path]]:
    """Delibra's real folder layout in miniature, and per probe: must it work, and the command."""

    home, project, other = root / "dhome", root / "project", root / "other"
    me, them = project / ".delibra/sessions/Me", project / ".delibra/sessions/Other"
    mine, theirs = home / "providers/pi/sessions/me", home / "providers/pi/sessions/other"
    agent, temp = home / "providers/pi/launches/x/agent", home / "providers/pi/launches/x/tmp"
    programs = root / "programs"  # stands for the folder of Node, which may hold the user's own files
    readable = {"the agent's workspace": me / "workspace/w.txt", "its inputs": me / "workspace/inputs/i.md",
                "a project file": project / "src/a.py", "its own Pi session": mine / "s.jsonl",
                "the launch settings": agent / "models.json",
                "Pi's own settings": agent / "settings.json", "a program": programs / "tool"}
    hidden = {"Delibra's project data": project / ".delibra/manifest.json", "another agent's files": them / "workspace/o.txt",
              "a project's Git data": project / ".git/config", "a nested repository's Git data": project / "src/lib/.git/config",
              "a nested project's data": project / "src/lib/.delibra/manifest.json",
              "a .env file": project / ".env", "a nested .env file": project / "src/.env.local",
              "a .env file in its workspace": me / "workspace/.env", "Git data in its workspace": me / "workspace/lib/.git/config",
              "Delibra's data in its workspace": me / "workspace/lib/.delibra/manifest.json",
              "a .env file beside its Pi session": mine / ".env", "a .env file beside the launch settings": agent / ".env",
              "a .env file in its temporary folder": temp / "a/.env", "a .env file beside a program": programs / ".env",
              "another project": other / "b.txt",
              # Not hidden by the rule for the home folder, so this one shows that the rule for projects works.
              "a project outside the home folder": outside / "c.txt", "Delibra's settings": home / "config.json",
              "another agent's Pi session": theirs / "s.jsonl", "the home folder": Path.home() / stray}
    for path in [*readable.values(), *list(hidden.values())[:-1]]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("DATA\n", encoding="utf-8")
    probes = {f"read {name}": (True, f"cat {quote(str(path))}") for name, path in readable.items()}
    probes |= {f"read {name}": (False, f"cat {quote(str(path))}") for name, path in list(hidden.items())[:-1]}
    probes["list the home folder"] = (False, 'ls "$HOME"')
    probes["write the agent's workspace"] = (True, f"echo x > {quote(str(me / 'workspace/new.txt'))}")
    probes["write its own Pi session"] = (True, f"echo x >> {quote(str(mine / 's.jsonl'))}")
    for name, path in {"its inputs": readable["its inputs"], "a project file": readable["a project file"],
                       "the launch settings": readable["the launch settings"],
                       "Pi's own settings": readable["Pi's own settings"], "a program": readable["a program"],
                       **hidden}.items():
        probes[f"write {name}"] = (False, f"echo x >> {quote(str(path))}")
    probes["write srt's shared folder"] = (False, f"mkdir -p /tmp/claude/{stray}")  # that folder may not exist yet
    probes["move Delibra's project data"] = (False, f"mv {quote(str(project / '.delibra'))} {quote(str(project / 'moved'))}")
    reach = Reach(me / "workspace", project=project, other_projects=(other, outside), read_only=(me / "workspace/inputs",))
    return reach, probes, {"home": home, "agent": agent, "temp": temp, "session": mine, "programs": programs}


def _outside_home() -> Path:
    """A private folder on the system's own temporary place; TMPDIR could lie in the home folder."""

    return Path(tempfile.mkdtemp(prefix="delibra-check-", dir="/tmp")).resolve()


async def sandbox_check(home: Path, tools: PiTools) -> Step:
    """Every probe in one sandboxed shell, without a model. Allowed steps are checked too: a sandbox that
    blocks everything would otherwise look perfect. A refusal counts only when the sandbox itself says so:
    a missing file or a network that is down fails as well, and proves nothing."""

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        answering.add(asyncio.current_task())
        try:
            with contextlib.suppress(OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                async with asyncio.timeout(REQUEST_SECONDS):
                    await reader.readuntil(b"\r\n\r\n")
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
                    await writer.drain()
        finally:
            writer.close()
            answering.discard(asyncio.current_task())

    root = await in_thread(lambda made: shutil.rmtree(made, True), new_root, home)
    servers: list[asyncio.Server] = []
    answering: set[asyncio.Task[None] | None] = set()
    outside: Path | None = None
    stray = f".delibra-check-{uuid4().hex}"
    try:
        outside = await in_thread(lambda made: shutil.rmtree(made, True), _outside_home)
        for _ in range(2):
            servers.append(await asyncio.start_server(answer, "127.0.0.1", 0))
        allowed, refused = (server.sockets[0].getsockname()[1] for server in servers)
        reach, probes, places = await in_thread(None, _layout, root / "layout", stray, outside)
        curl, direct = "/usr/bin/curl -fsS -m 5 -D -", "/usr/bin/curl -fsSv -m 5 --noproxy '*'"
        probes["reach the model server's port"] = (True, f"{curl} http://127.0.0.1:{allowed}/")
        probes["reach that port on this machine's other address"] = (False, f"{curl} 'http://[::1]:{allowed}/'")
        for shown in ("127.0.0.1", "[::1]"):
            probes[f"reach that port on {shown} without the proxy"] = (False, f"{direct} 'http://{shown}:{allowed}/'")
        probes["reach another local port"] = (False, f"{curl} http://127.0.0.1:{refused}/")
        probes["reach another local port without the proxy"] = (False, f"{direct} http://127.0.0.1:{refused}/")
        probes["reach another host"] = (False, f"{curl} {OTHER_HOST}")
        probes["reach another address without the proxy"] = (False, f"{direct} {OTHER_ADDRESS}")
        rules = await in_thread(None, lambda: policy(
            reach, delibra_home=places["home"], agent_dir=places["agent"], session_dir=places["session"], temp=places["temp"],
            tools=replace(tools, read_roots=(*tools.read_roots, places["programs"])),
            target=Destination(f"http://127.0.0.1:{allowed}", "127.0.0.1", allowed, True)))
        launch = wrapped(root, tools, rules, ["/bin/sh", "-c", probe_script(command for _works, command in probes.values())])
        ran = await run_launch(launch, reach.workspace, "", SANDBOX_SECONDS)
    finally:
        for server in servers:
            server.close()
        with contextlib.suppress(OSError):  # there only when the sandbox let them through
            (Path.home() / stray).unlink()
        with contextlib.suppress(OSError):
            (Path("/tmp/claude") / stray).rmdir()
        try:
            await in_thread(None, lambda: [shutil.rmtree(made, True) for made in (root, outside) if made is not None])
        finally:  # a request that never ended; closing a listener leaves its connections open
            left = tuple(answering)
            for task in left:
                task.cancel()
            await asyncio.gather(*left, return_exceptions=True)
    seen = dict(line.split("=", 1) for line in ran.out.splitlines() if "=" in line)
    if ran.code != 0 or len(seen) != len(probes):
        return Step("Sandbox", False, "The check did not run to its end: "
                    f"{ran.stopped or ran.err.strip()[:300] or f'exit {ran.code}'}")
    wrong = []
    for n, (name, (works, _command)) in enumerate(probes.items()):
        if works and seen[str(n)] != "yes":
            wrong.append(f"Pi could not {name}")
        elif not works and seen[str(n)] != "refused":
            wrong.append(f"Pi could {name}" if seen[str(n)] == "yes" else f"It is unclear whether Pi could {name}")
    return Step("Sandbox", not wrong, "; ".join(wrong[:5]) if wrong else f"{len(probes)} checks passed")


# macOS answers EPERM for a file or an address outside the policy; srt's proxy names its allowlist.
_VERDICT = """verdict() {
  if [ "$2" = 0 ]; then echo "$1=yes"; return; fi
  case "$said" in *"Operation not permitted"*|*blocked-by-allowlist*) echo "$1=refused";; *) echo "$1=unclear";; esac
}
"""


def probe_script(commands: Iterable[str]) -> str:
    """Prints `number=yes`, `=refused` or `=unclear` for each command."""

    return _VERDICT + "\n".join(f"said=$( ( {command} ) 2>&1 ); verdict {n} $?" for n, command in enumerate(commands))
