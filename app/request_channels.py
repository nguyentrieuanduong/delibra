"""Per turn: Delibra's MCP tools or files for an agent's requests (MCP design, "Transport
per provider"; amendment 2026-12-17). MCP only where the provider and CLI version passed
the spike on this system; otherwise files, with the reason on the turn."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from app import platform_support
from app.coding import cli_version_compatible
from app.config import read_request_channels
from app.platform_support import Host
from app.providers import traits

# Spike-verified CLI versions (spike/FINDINGS.md "MCP spike results"); a newer release of
# the same major qualifies too. Filled only from PASS groups (plan Task 0.8).
MCP_QUALIFIED: dict[tuple[str, str], str] = {
    # FINDINGS "codex `codex-cli 0.174.0 model=gpt-6-luna` on macOS arm64": default PASS (b262ca0).
    ("codex", "macos"): "0.174.0",
    # FINDINGS "claude `2.1.348 (Claude Code)` on macOS arm64": no-safe-mode PASS (S1b on Ubuntu).
    ("claude", "macos"): "2.1.348",
    # Ubuntu entries qualify research turns only (no code execution before U2): the research
    # verdict of FINDINGS "claude `2.1.348 (Claude Code)` on Ubuntu 24.04.5 LTS aarch64"
    # (no-safe-mode) and "codex `codex-cli 0.177.4 model=gpt-6-luna` on Ubuntu 24.04.5 LTS aarch64".
    ("claude", "ubuntu-24.04-aarch64"): "2.1.348",
    ("codex", "ubuntu-24.04-aarch64"): "0.177.4",
}
LISTENER_DOWN = "Delibra's tool listener is not running, so {label} used files this turn"
NOT_QUALIFIED = ("{label} {version} is not qualified for Delibra's request tools on this system, "
                 "so it used files this turn")


@dataclass(frozen=True)
class ChannelChoice:
    channel: Literal["files", "mcp"]
    warning: str | None = None


def label(provider: str) -> str:
    return {"claude": "Claude", "codex": "Codex", "pi": "Pi"}.get(provider, provider)


def host_key(host: Host | None = None) -> str | None:
    system = platform_support.current_system()
    if system == "darwin":
        return "macos"
    if system.startswith("linux"):
        host = platform_support.read_host() if host is None else host
        if host.os_id == "ubuntu":
            return f"ubuntu-{host.version_id}-{host.machine}"
    return None


def verified_version(provider: str, host: Host | None = None) -> str | None:
    key = host_key(host)
    return None if key is None else MCP_QUALIFIED.get((provider, key))


def mcp_refusal(provider: str, cli_version: str | None, *, host: Host | None = None) -> str | None:
    verified = verified_version(provider, host)
    if verified is not None and cli_version_compatible(verified, cli_version):
        return None
    return NOT_QUALIFIED.format(label=label(provider), version=cli_version or "(version probe failed)")


def wanted_channel(home: Path, provider: str, *, sticky: str | None) -> str:
    """The channel a turn asks for (MCP step 2, R16). A resumed native chat keeps the one its
    session started with (`sticky`: its system instructions are a snapshot); otherwise the
    setting. A stored "mcp" never overrides Claude's files setting (round 2, F8): that is the
    switch that drops --safe-mode, and only this machine's setting may turn it on."""

    setting = read_request_channels(home).get(provider, "files")
    if sticky == "mcp" and traits(provider).checks_tools_start and setting != "mcp":
        return "files"  # the caller runs this turn stateless
    return sticky if sticky in ("files", "mcp") else setting


def turn_channel(home: Path, provider: str, cli_version: str | None, *, listener_up: bool,
                 host: Host | None = None, wanted: str | None = None) -> ChannelChoice:
    """`wanted` (from wanted_channel) defaults to the setting."""

    wanted = wanted if wanted is not None else read_request_channels(home).get(provider)
    if wanted != "mcp":
        return ChannelChoice("files")
    if not listener_up:
        return ChannelChoice("files", LISTENER_DOWN.format(label=label(provider)))
    refusal = mcp_refusal(provider, cli_version, host=host)
    return ChannelChoice("files", refusal) if refusal is not None else ChannelChoice("mcp")


def settings_rows(home: Path) -> list[dict[str, object]]:
    chosen = read_request_channels(home)
    rows = []
    for provider in ("claude", "codex"):
        verified = verified_version(provider)
        rows.append({
            # Without evidence here the effective channel is files, so a saved "mcp" never
            # leaves a disabled option selected (which would make every save fail).
            "provider": provider, "label": label(provider),
            "channel": chosen[provider] if verified else "files",
            "verified": verified,
            "reason": None if verified else f"No MCP evidence for {label(provider)} on this system",
        })
    return rows


def validate_choice(channels: dict[str, str]) -> None:
    """Refuse MCP for a provider without evidence on this system (the version is checked per turn)."""

    for provider, channel in channels.items():
        if channel == "mcp" and verified_version(provider) is None:
            raise ValueError(f"No MCP evidence for {label(provider)} on this system; choose Files")
