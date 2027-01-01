"""One Pi launch: a private folder, and the sandbox-runtime (`srt`) policy around the whole process.

Pi has no sandbox or approvals of its own, so nothing here falls back to running it without `srt`.
srt's order of rules is easy to get wrong, so `pi_check.sandbox_check` tries them on this machine.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Sequence
import contextlib
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import shutil
from typing import ParamSpec, TypeVar
import unicodedata
from urllib.parse import urlsplit
from uuid import uuid4

import psutil

from app.agents.pi import TOOL_SERVER, WEB_TOOLS
from app.health import kill_leftovers
from app.model_servers import Destination, Limits, ModelServer
from app.storage import StorageError, atomic_write_bytes, ensure_owned_directory

LOGGER = logging.getLogger(__name__)
P, T = ParamSpec("P"), TypeVar("T")

SRT_PACKAGE = "@anthropic-ai/sandbox-runtime"
PI_PACKAGE = "@earendil-works/pi-coding-agent"
SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")
# Every srt process may write its default folder; no launch may use it to reach another one.
SRT_SHARED_TEMP = ("/tmp/claude", "/private/tmp/claude")
OTHER_DISKS = Path("/Volumes")
# srt's own list skips its proxy for this machine and private networks. Empty: every connection goes through the
# proxy, which compares the exact address. A port opened in the sandbox itself would be open on 127.0.0.1 and ::1.
NO_PROXY = ""
GLOB = frozenset("*?[]{}\\")
# Pi keeps locks and an empty login file beside these, so its folder stays writable for the launch.
AGENT_FILES = ("models.json", "settings.json")
TOOLS_FILE = "mcp.json"
POLICY_FILE = "policy.json"
LAUNCH_NAME = re.compile(r"(test-)?[0-9a-f]{32}\Z")
PRIVATE_NAMES = (".delibra", ".git", ".env", ".env.*")


class PiUnavailable(RuntimeError):
    """Pi cannot run here; the text says what to do."""


@dataclass(frozen=True)
class PiTools:
    """The installed programs, by real path, and what the sandbox needs of them."""

    node: Path
    srt: Path
    srt_version: str
    pi: Path
    pi_version: str
    path: str  # PATH inside the sandbox
    read_roots: tuple[Path, ...]
    missing: tuple[str, ...]  # search programs Pi's grep and find tools need
    packages: tuple[Path, ...]  # the folders of srt's and Pi's code, wherever they are

    @property
    def versions(self) -> str:
        return f"Pi {self.pi_version}, srt {self.srt_version}"


def find_tools(search: str | None = None, home: Path | None = None) -> PiTools:
    """Blocking: small files only. Neither program runs here: Pi never starts outside the sandbox."""

    search = os.environ.get("PATH", "") if search is None else search
    home = (Path.home() if home is None else home).resolve()
    node = _program("node", search, "Install Node.js 22.19 or newer")
    srt = _program("srt", search, f"Install it with: npm install -g --ignore-scripts {SRT_PACKAGE}")
    srt_package = _package(srt.parents, SRT_PACKAGE)
    if srt_package is None:
        raise PiUnavailable(f"The program srt is not Anthropic's sandbox runtime. Install that with: "
                            f"npm install -g --ignore-scripts {SRT_PACKAGE}")
    pi = _program("pi", search, "Install it with: brew install pi-coding-agent")
    # Homebrew's `pi` is a small script; the package is beside it under libexec.
    pi_package = _package([*pi.parents, pi.parent.parent / "libexec/lib/node_modules" / PI_PACKAGE], PI_PACKAGE)
    if pi_package is None:
        raise PiUnavailable("The version of pi was not found beside it. Install it with: brew install pi-coding-agent")
    # A folder the sandbox denies would stop every lookup behind it: macOS answers EPERM, not
    # "not found", and Pi then reports rg and fd as missing.
    kept = [str(folder) for folder in dict.fromkeys(
        Path(part).resolve() for part in search.split(":") if part.startswith("/"))
        if folder.is_dir() and not _inside(folder, home) and not _inside(folder, OTHER_DISKS)]
    # The system's come first: srt starts `which` by name before there is a sandbox.
    path = ":".join(dict.fromkeys([str(node.parent), *SYSTEM_PATH, *kept]))
    # Only the folder of programs and the packages: with ~/bin/node, one level up would be the whole home folder.
    pi_code = _places(pi_package[0])
    roots = [place for place in (node.parent, pi, *pi_code) if _inside(place, home)]
    missing = tuple(name for name in ("rg", "fd") if shutil.which(name, path=path) is None)
    return PiTools(node, srt, srt_package[1], pi, pi_package[1], path, tuple(dict.fromkeys(roots)), missing,
                   (*_places(srt_package[0]), *pi_code))


def _program(name: str, search: str, advice: str) -> Path:
    found = shutil.which(name, path=search)
    if found is None:
        raise PiUnavailable(f"{name} was not found on the PATH Delibra was started with. {advice}")
    return Path(found).resolve()


def _package(folders: Iterable[Path], name: str) -> tuple[Path, str] | None:
    """Its folder and version, by the package's own name: another program is called srt too (Homebrew's Secure Reliable Transport)."""

    for folder in folders:
        try:
            package = json.loads((folder / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        version = package.get("version") if isinstance(package, dict) and package.get("name") == name else None
        if isinstance(version, str) and version.strip() and version.isprintable():
            return folder, version.strip()
    return None


def _places(package: Path) -> tuple[Path, ...]:
    """Real folders: the outermost node_modules, where the packages it uses may be too, and its own, which a link
    may have put elsewhere."""

    neighbours = next((folder for folder in reversed(package.parents) if folder.name == "node_modules"), package)
    return tuple(dict.fromkeys(folder.resolve(strict=True) for folder in (neighbours, package)))


def _used(package: Path) -> set[Path]:
    """The real folder of every package this one loads. Any of them may be a link, as `npm link` makes."""

    found: set[Path] = set()
    left = [package]
    while left:
        folder = left.pop().resolve()
        if folder in found:
            continue
        found.add(folder)
        try:
            data = json.loads((folder / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            continue  # Node could not load it either
        for kind in ("dependencies", "optionalDependencies", "peerDependencies"):
            names = data.get(kind) if isinstance(data, dict) else None
            for name in names if isinstance(names, dict) else ():
                left += [place for root in (folder, *folder.parents) if (place := root / "node_modules" / name).is_dir()][:1]
    return found


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _overlap(one: Path, other: Path) -> bool:
    """As macOS usually compares names: capitals and the way accents are stored make no difference."""

    one, other = (Path(unicodedata.normalize("NFC", str(path)).casefold()) for path in (one, other))
    return _inside(one, other) or _inside(other, one)


def check_programs(tools: PiTools, private: Iterable[Path]) -> tuple[Path, ...]:
    """Every folder with code of a launch. Refuses one that lies in, or around, a project or Delibra's folder: whoever
    can write there could change it, and node and srt run without a sandbox. Needs no process. `private` holds real paths."""

    private = tuple(private)
    used = {folder for package in tools.packages for folder in _used(package)}
    code = tuple(dict.fromkeys((*tools.packages, *(folder for folder in sorted(used)
                                                   if not any(_inside(folder, package) for package in tools.packages)))))
    for place in (tools.node, tools.srt, tools.pi, *code, *tools.read_roots):
        if any(_overlap(place, folder) for folder in private):
            raise PiUnavailable(f"Node, srt or Pi is installed in {place}, which overlaps a project or Delibra's own folder. "
                                "Install them outside your projects")
    return code


@dataclass(frozen=True)
class Reach:
    """What one launch may touch. Every path is absolute and real."""

    workspace: Path
    project: Path | None = None
    other_projects: tuple[Path, ...] = ()
    read: tuple[Path, ...] = ()
    write: tuple[Path, ...] = ()
    read_only: tuple[Path, ...] = ()  # parts of a writable place, such as the turn's inputs


def policy(reach: Reach, *, delibra_home: Path, agent_dir: Path, session_dir: Path | None, temp: Path,
           tools: PiTools, target: Destination, home: Path | None = None, tools_url: str = "") -> dict[str, object]:
    """srt's settings for one launch. `tools_url`: Delibra's own tools for this turn, on 127.0.0.1."""

    home = (Path.home() if home is None else home).resolve()
    known = [delibra_home, *([reach.project] if reach.project is not None else []), *reach.other_projects]
    code = check_programs(tools, known)
    if any(_inside(home, root) for root in tools.read_roots):  # allowed again below, which would open all of it
        raise PiUnavailable("Node or Pi is installed in the home folder itself. Install them in a folder of their own, "
                            "outside your projects")
    own = [reach.workspace, temp, agent_dir, *([session_dir] if session_dir is not None else []), *reach.write]
    shown = [*own, *([reach.project] if reach.project is not None else []), *reach.read, *tools.read_roots]
    # Inside a place this launch may see, private names stay hidden at any depth, also beside programs outside the
    # home folder, which are readable without a rule of their own. Always as patterns: srt takes what `allowRead` names out of a pattern, so the workspace inside the
    # project's own .delibra stays usable, while a plain path would hide the workspace too.
    if any(_inside(reach.workspace, root) for root in reach.write):
        raise PiUnavailable("A writable folder for Pi cannot contain the agent's own workspace; choose folders "
                            "inside the project instead of the whole project")
    # srt lets a launch write in a place it may not read, so another project must not lie in one of these at all.
    for place in (reach.workspace, *reach.write):
        for other in reach.other_projects:
            # This project lies in that one: its own files may be written, and nothing else there.
            own_files = reach.project is not None and _inside(reach.project, other) and _inside(place, reach.project)
            if _overlap(place, other) and not own_files:
                raise PiUnavailable(f"The writable folder {place} overlaps another project, {other}. Choose a folder for Pi "
                                    "that holds no other project")
    hidden, unwritable = (
        [f"{root}/**/{name}{end}" for root in _plain(roots) for name in PRIVATE_NAMES for end in ("", "/**")]
        for roots in ([*shown, tools.node.parent, tools.pi.parent, *code], own))
    denied = _plain([home, OTHER_DISKS, delibra_home, *reach.other_projects, *map(Path, SRT_SHARED_TEMP)])
    host = f"[{target.host}]" if ":" in target.host else target.host
    return {
        "network": {"allowedDomains": [f"{host}:{target.port}", *([urlsplit(tools_url).netloc] if tools_url else [])],
                    "deniedDomains": []},
        "filesystem": {
            "denyRead": [*denied, *hidden], "allowRead": _plain(shown), "allowWrite": _plain(own),
            "denyWrite": [*_plain([*(agent_dir / name for name in (*AGENT_FILES, *([TOOLS_FILE] if tools_url else []))), *reach.read_only, *map(Path, SRT_SHARED_TEMP)]), *unwritable],
        },
    }


def _plain(paths: Iterable[Path]) -> list[str]:
    """As srt reads them: it would take these characters for a pattern."""

    result = []
    for path in dict.fromkeys(paths):
        text = str(path)
        if not path.is_absolute() or path == Path("/") or GLOB & set(text) or not text.isprintable():
            raise PiUnavailable(f"Pi's sandbox cannot use the path {text!r}: rename folders with any of * ? [ ] {{ }} \\")
        result.append(text)
    return result


def models_file(server: ModelServer, model: str, target: Destination, limits: Limits) -> dict[str, object]:
    compat: dict[str, object] = {"maxTokensField": "max_tokens"}
    if server.thinking != "none":
        compat["thinkingFormat"] = server.thinking
    return {"providers": {"server": {
        "baseUrl": target.url, "api": "openai-completions", "apiKey": "none", "compat": compat,
        "models": [{"id": model, "reasoning": server.thinking != "none", "contextWindow": limits.context,
                    "maxTokens": limits.output}],
    }}}


def tools_file(url: str) -> dict[str, object]:
    """Pi's MCP client: this one server, and of it only the web tools. `timeout` is for one call, which may wait its turn."""

    return {"autoEnableCodemode": False, "mcpServers": {TOOL_SERVER: {
        "url": url, "timeout": 180, "exposure": "hidden", "toolExposure": dict.fromkeys(WEB_TOOLS, "direct")}}}


def settings_file(server: ModelServer, limits: Limits) -> dict[str, object]:
    return {
        "compaction": {"enabled": True, "reserveTokens": limits.reserve, "keepRecentTokens": limits.keep_recent},
        "retry": {"enabled": server.retries > 0, "maxRetries": server.retries, "provider": {"maxRetries": 0}},
    }


@dataclass(frozen=True)
class Launch:
    """Written once, used by one process, then removed (review finding 2)."""

    root: Path
    argv: tuple[str, ...]
    env: dict[str, str]

    def remove(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def launches_dir(home: Path) -> Path:
    folder = home
    for name in ("providers", "pi", "launches"):
        folder = ensure_owned_directory(folder / name, home)
    return folder


def _end_launch(root: Path) -> None:
    """Its first process names the random folder in its command and leads the group of all the others."""

    rules = str(root / POLICY_FILE)
    for process in psutil.process_iter(["cmdline"]):
        if rules in (process.info["cmdline"] or ()):
            kill_leftovers(process.pid)


def sweep(home: Path) -> None:
    """At startup: what a killed Delibra left. A launch may still run, without anyone to limit it, so it is ended first.
    Only launch folders go, and only when no folder on the way to them is a link."""

    if not (home / "providers" / "pi" / "launches").is_dir():
        return
    try:
        for left in launches_dir(home.resolve()).iterdir():
            if LAUNCH_NAME.match(left.name) and left.is_dir() and not left.is_symlink():
                _end_launch(left)
                shutil.rmtree(left, ignore_errors=True)
    except (StorageError, OSError) as exc:
        LOGGER.warning("Old Pi launch folders were not removed: %s", exc)


async def settled(work: asyncio.Task[T]) -> None:
    """After `work` has ended, also when the caller is cancelled meanwhile, any number of times."""

    while not work.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait({work})


async def in_thread(undo: Callable[[T], object] | None, func: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """`func` in a thread, never abandoned: when the caller is cancelled, it still ends first and `undo` gets its result."""

    work = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await settled(work)
        if not work.cancelled() and work.exception() is None and undo is not None:
            undo(work.result())
        raise


def prepare(home: Path, tools: PiTools, server: ModelServer, model: str, limits: Limits, target: Destination,
            reach: Reach, arguments: Sequence[str], *, session_dir: Path | None = None, tools_url: str = "") -> Launch:
    """The folder, the policy and the command for Pi with these arguments."""

    root = new_root(home)
    try:
        agent, temp = root / "agent", root / "tmp"
        agent.mkdir(mode=0o700)
        _write(agent / "models.json", models_file(server, model, target, limits))
        _write(agent / "settings.json", settings_file(server, limits))
        if tools_url:
            _write(agent / TOOLS_FILE, tools_file(tools_url))
        extra = ["--session-dir", str(session_dir)] if session_dir is not None else ["--no-session"]
        command = [str(tools.pi), "--agent-dir", str(agent), *extra, "--provider", "server", "--model", model, *arguments]
        rules = policy(reach, delibra_home=home, agent_dir=agent, session_dir=session_dir, temp=temp, tools=tools,
                       target=target, tools_url=tools_url)
        return wrapped(root, tools, rules, command)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise


def new_root(home: Path, prefix: str = "", folders: Sequence[str] = ("tmp",)) -> Path:
    """All of it or nothing. A folder that is already there belongs to another launch and stays."""

    root = launches_dir(home.resolve()) / f"{prefix}{uuid4().hex}"
    root.mkdir(mode=0o700)
    try:
        for name in folders:
            (root / name).mkdir(mode=0o700)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return root


def wrapped(root: Path, tools: PiTools, rules: dict[str, object], command: Sequence[str]) -> Launch:
    """`command` inside srt. The environment is built here, so nothing private is inherited."""

    _write(root / POLICY_FILE, rules)
    argv = (str(tools.node), str(tools.srt), "--settings", str(root / POLICY_FILE), "--", "/usr/bin/env",
            f"NO_PROXY={NO_PROXY}", f"no_proxy={NO_PROXY}", *command)
    env = {
        "PATH": tools.path, "HOME": str(Path.home()), "LANG": "en_US.UTF-8", "CLAUDE_CODE_TMPDIR": str(root / "tmp"),
        "NODE_DISABLE_COMPILE_CACHE": "1", "PI_OFFLINE": "1", "PI_SKIP_VERSION_CHECK": "1", "PI_TELEMETRY": "0",
    }
    return Launch(root, argv, env)


def _write(path: Path, data: object) -> None:
    atomic_write_bytes(path, (json.dumps(data, indent=1) + "\n").encode("utf-8"))
