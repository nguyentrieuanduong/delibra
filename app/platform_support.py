"""What this operating system can do (Ubuntu support design 2026-12-05).

macOS is the main platform and has every capability. Linux starts with none of the
platform-bound features; each Ubuntu phase (U2-U5) turns one on after its own evidence.
Research turns on Linux pass `linux_research_admission` before a round is allocated: the
evidence qualifies one Ubuntu release, machine and CLI version range; Codex also needs a
working bubblewrap sandbox (Claude uses one only for code execution, not on Linux yet).
"""

from __future__ import annotations

import asyncio
import platform
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from app.coding import cli_version_compatible

# (provider, Ubuntu VERSION_ID, machine) -> the CLI version the U1 evidence ran on. Accepted:
# that version or a newer release of the same major (cli_version_compatible). Filled only from
# spike/FINDINGS.md "U1 evidence" rows that all passed; empty until then (fail closed).
LINUX_RESEARCH_QUALIFIED: dict[tuple[str, str, str], str] = {
    # spike/FINDINGS.md "Ubuntu U1 qualification", 2026-12-09: Tier 1 and Tier 2 research,
    # the 25-row evidence matrix, chat and Auto end to end all PASS on Ubuntu 24.04 aarch64.
    # Codex is not listed: its chat sandbox let nested .git/.delibra be written there.
    ("claude", "24.04", "aarch64"): "2.1.337 (Claude Code)",
}
BWRAP_PROBE = ("bwrap", "--ro-bind", "/", "/", "--unshare-user", "--unshare-net", "--", "/bin/true")
PROBE_SECONDS = 10.0
BWRAP_BLOCKED = (
    "bubblewrap cannot create a sandbox. Install it (sudo apt-get install bubblewrap); on Ubuntu 24.04 "
    "also allow it once per machine with sudo scripts/allow_bwrap_userns.sh (README, Platforms)"
)


@dataclass(frozen=True)
class Capabilities:
    os_name: str
    code_execution: bool
    document_converter: bool
    image_conversion: bool
    docker_lima: bool
    docker_local: bool
    research_providers: frozenset[str]


MACOS = Capabilities("macOS", True, True, True, True, True, frozenset({"claude", "codex"}))


def current_system() -> str:
    """A seam for tests: sys.platform, which the rest of Delibra already branches on."""

    return sys.platform


def capabilities(system: str | None = None) -> Capabilities:
    system = current_system() if system is None else system
    if system == "darwin":
        return MACOS
    if system.startswith("linux"):
        providers = frozenset(provider for provider, _release, _machine in LINUX_RESEARCH_QUALIFIED)
        return Capabilities("Linux", False, False, False, False, False, providers)
    return Capabilities(platform.system() or system, False, False, False, False, False, frozenset())


def platform_refusal(flag: bool, feature: str) -> str | None:
    """Ubuntu U1: the refusal text for a platform-bound action this OS cannot do, else None."""

    return None if flag else f"{feature} is not available on {capabilities().os_name} yet"


@dataclass(frozen=True)
class Host:
    os_id: str
    version_id: str
    machine: str


def read_host(os_release: Path = Path("/etc/os-release")) -> Host:
    values: dict[str, str] = {}
    try:
        for line in os_release.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep:
                values[key.strip()] = value.strip().strip('"')
    except OSError:
        pass
    return Host(values.get("ID", ""), values.get("VERSION_ID", ""), platform.machine())


_sandbox_ok: bool | None = None


async def sandbox_works() -> bool:
    """bwrap can create user and network namespaces (also catches Ubuntu's AppArmor block).
    Cached for the life of the process; tests reset `_sandbox_ok`."""

    global _sandbox_ok
    if _sandbox_ok is None:
        if shutil.which("bwrap") is None:
            _sandbox_ok = False
        else:
            try:
                process = await asyncio.create_subprocess_exec(
                    *BWRAP_PROBE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                _sandbox_ok = await asyncio.wait_for(process.wait(), PROBE_SECONDS) == 0
            except (OSError, TimeoutError):
                _sandbox_ok = False
    return _sandbox_ok


async def linux_research_admission(provider: str, cli_version: str | None, *, host: Host | None = None) -> str | None:
    """None when this provider may run a research turn on this Linux host, else the reason."""

    host = read_host() if host is None else host
    label = "Claude" if provider == "claude" else "Codex" if provider == "codex" else provider
    prefix = f"{label} is not qualified on this system: "
    if host.os_id != "ubuntu":
        return prefix + f"Delibra supports Ubuntu on Linux (found {host.os_id or 'an unknown system'})"
    verified = LINUX_RESEARCH_QUALIFIED.get((provider, host.version_id, host.machine))
    if verified is None:
        return prefix + f"no evidence for Ubuntu {host.version_id} on {host.machine}"
    if not cli_version_compatible(verified, cli_version):
        return prefix + f"CLI {cli_version or '(version probe failed)'} is not {verified} or a newer release of that major"
    # Codex sandboxes even research turns with bubblewrap. Claude uses bwrap (and socat)
    # only for code execution, which Linux does not have yet (user decision 2026-12-09).
    if provider != "claude" and not await sandbox_works():
        return prefix + BWRAP_BLOCKED
    return None
