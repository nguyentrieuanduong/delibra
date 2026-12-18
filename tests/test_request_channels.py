"""Request channel per provider (MCP design amendment 2026-12-17, M4, D4)."""

from __future__ import annotations

from pathlib import Path

import pytest

from app import request_channels
from app.config import read_request_channels, save_request_channels, write_config_file
from app.platform_support import Host
from app.request_channels import ChannelChoice, host_key, mcp_refusal, turn_channel


def test_defaults_are_claude_files_and_codex_mcp(tmp_path: Path) -> None:
    assert read_request_channels(tmp_path) == {"claude": "files", "codex": "mcp"}


def test_an_invalid_stored_value_falls_back_to_the_defaults(tmp_path: Path) -> None:
    write_config_file(tmp_path, {"request_channels": {"codex": "smoke"}})
    assert read_request_channels(tmp_path) == {"claude": "files", "codex": "mcp"}


def test_save_keeps_other_keys_and_refuses_bad_values(tmp_path: Path) -> None:
    write_config_file(tmp_path, {"lan_code_execution": True})
    save_request_channels(tmp_path, {"claude": "mcp", "codex": "files"})
    assert read_request_channels(tmp_path) == {"claude": "mcp", "codex": "files"}
    with pytest.raises(ValueError):
        save_request_channels(tmp_path, {"gemini": "mcp"})


def test_host_keys(monkeypatch) -> None:
    monkeypatch.setattr(request_channels.platform_support, "current_system", lambda: "darwin")
    assert host_key() == "macos"
    monkeypatch.setattr(request_channels.platform_support, "current_system", lambda: "linux")
    assert host_key(Host("ubuntu", "24.04", "aarch64")) == "ubuntu-24.04-aarch64"
    assert host_key(Host("fedora", "41", "x86_64")) is None


def test_qualification_uses_same_major_not_lower(monkeypatch) -> None:
    monkeypatch.setattr(request_channels, "MCP_QUALIFIED", {("codex", "macos"): "0.174.0"})
    monkeypatch.setattr(request_channels, "host_key", lambda host=None: "macos")
    assert mcp_refusal("codex", "codex-cli 0.177.4") is None
    assert "not qualified" in mcp_refusal("codex", "codex-cli 0.173.0")
    assert "not qualified" in mcp_refusal("claude", "2.1.348 (Claude Code)")
    assert "(version probe failed)" in mcp_refusal("codex", None)


def test_turn_channel_falls_back_to_files_with_a_reason(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(request_channels, "MCP_QUALIFIED", {("codex", "macos"): "0.174.0"})
    monkeypatch.setattr(request_channels, "host_key", lambda host=None: "macos")
    assert turn_channel(tmp_path, "claude", "2.1.348", listener_up=True) == ChannelChoice("files")
    assert turn_channel(tmp_path, "codex", "0.177.4", listener_up=True) == ChannelChoice("mcp")
    down = turn_channel(tmp_path, "codex", "0.177.4", listener_up=False)
    assert down.channel == "files" and "listener is not running" in down.warning
    old = turn_channel(tmp_path, "codex", "0.173.0", listener_up=True)
    assert old.channel == "files" and "0.173.0 is not qualified" in old.warning


def test_a_resumed_session_keeps_its_channel(tmp_path, monkeypatch):
    # MCP step 2 (R16): a native session's system part is a snapshot of its first turn.
    from app.request_channels import wanted_channel

    monkeypatch.setattr("app.request_channels.read_request_channels", lambda home: {"codex": "mcp"})
    assert wanted_channel(tmp_path, "codex", sticky="files") == "files"
    assert wanted_channel(tmp_path, "codex", sticky=None) == "mcp"
    monkeypatch.setattr("app.request_channels.read_request_channels", lambda home: {"codex": "files"})
    assert wanted_channel(tmp_path, "codex", sticky="mcp") == "mcp"


def test_a_stored_mcp_channel_never_overrides_claudes_files_setting(tmp_path, monkeypatch):
    # Round 2, F8: Claude's MCP drops --safe-mode; only this machine's setting turns it on.
    from app.request_channels import wanted_channel

    monkeypatch.setattr("app.request_channels.read_request_channels", lambda home: {"claude": "files"})
    assert wanted_channel(tmp_path, "claude", sticky="mcp") == "files"
    assert wanted_channel(tmp_path, "claude", sticky="files") == "files"
    monkeypatch.setattr("app.request_channels.read_request_channels", lambda home: {"claude": "mcp"})
    assert wanted_channel(tmp_path, "claude", sticky="files") == "files"   # sticky files still holds
    assert wanted_channel(tmp_path, "claude", sticky="mcp") == "mcp"


def test_turn_channel_takes_the_wanted_channel(tmp_path, monkeypatch):
    from app.request_channels import ChannelChoice, turn_channel

    monkeypatch.setattr("app.request_channels.MCP_QUALIFIED", {("codex", "macos"): "1.0.0"})
    monkeypatch.setattr("app.request_channels.host_key", lambda host=None: "macos")
    assert turn_channel(tmp_path, "codex", "1.0.0", listener_up=True, wanted="files") == ChannelChoice("files")
    assert turn_channel(tmp_path, "codex", "1.0.0", listener_up=True, wanted="mcp") == ChannelChoice("mcp")
    assert turn_channel(tmp_path, "codex", "1.0.0", listener_up=False, wanted="mcp").warning
