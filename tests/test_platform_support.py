"""app/platform_support.py: capabilities per OS and the Linux research admission (no real bwrap)."""

from __future__ import annotations

import asyncio

import pytest

import app.platform_support as ps

QUALIFIED = {("claude", "24.04", "aarch64"): "2.1.322 (Claude Code)",
             ("codex", "24.04", "aarch64"): "codex-cli 0.174.0"}
UBUNTU = ps.Host("ubuntu", "24.04", "aarch64")
SHIPPED = dict(ps.LINUX_RESEARCH_QUALIFIED)  # before the fixture below replaces it


@pytest.fixture(autouse=True)
def fresh_probe(monkeypatch):
    monkeypatch.setattr(ps, "_sandbox_ok", None)
    monkeypatch.setattr(ps, "LINUX_RESEARCH_QUALIFIED", dict(QUALIFIED))
    monkeypatch.setattr(ps.shutil, "which", lambda name: f"/usr/bin/{name}")


def admit(provider="claude", version="2.1.322 (Claude Code)", host=UBUNTU, sandbox=True, monkeypatch=None):
    async def probe():
        return sandbox
    monkeypatch.setattr(ps, "sandbox_works", probe)
    return asyncio.run(ps.linux_research_admission(provider, version, host=host))


def test_macos_keeps_every_capability() -> None:
    caps = ps.capabilities("darwin")
    assert caps.code_execution and caps.document_converter and caps.image_conversion and caps.docker_lima
    assert caps.research_providers == {"claude", "codex"}


def test_linux_starts_with_no_platform_bound_feature_and_only_qualified_providers() -> None:
    caps = ps.capabilities("linux")
    assert caps.os_name == "Linux"
    assert not (caps.code_execution or caps.document_converter or caps.image_conversion
                or caps.docker_lima or caps.docker_local)
    assert caps.research_providers == {"claude", "codex"}


def test_a_qualified_configuration_is_admitted(monkeypatch) -> None:
    assert admit(monkeypatch=monkeypatch) is None
    assert admit(version="2.4.0 (Claude Code)", monkeypatch=monkeypatch) is None  # same major, newer


@pytest.mark.parametrize("kwargs, reason", [
    ({"provider": "codex", "version": "codex-cli 0.174.0", "host": ps.Host("ubuntu", "24.04", "x86_64")},
     "no evidence for Ubuntu 24.04 on x86_64"),
    ({"host": ps.Host("ubuntu", "22.04", "aarch64")}, "no evidence for Ubuntu 22.04 on aarch64"),
    ({"host": ps.Host("ubuntu", "24.04", "x86_64")}, "no evidence for Ubuntu 24.04 on x86_64"),
    ({"host": ps.Host("debian", "12", "aarch64")}, "Delibra supports Ubuntu on Linux (found debian)"),
    ({"version": "3.0.0 (Claude Code)"}, "is not 2.1.322 (Claude Code) or a newer release of that major"),
    ({"version": "2.1.300 (Claude Code)"}, "is not 2.1.322 (Claude Code) or a newer release of that major"),
    ({"version": None}, "CLI (version probe failed)"),
    ({"provider": "codex", "version": "codex-cli 0.174.0", "sandbox": False},
     "bubblewrap cannot create a sandbox"),
])
def test_an_unqualified_release_machine_version_or_sandbox_is_refused(monkeypatch, kwargs, reason) -> None:
    refusal = admit(monkeypatch=monkeypatch, **kwargs)
    assert refusal is not None and reason in refusal
    assert refusal.startswith(("Claude is not qualified", "Codex is not qualified"))


def test_claude_research_turns_need_neither_bwrap_nor_socat(monkeypatch) -> None:
    # User decision 2026-12-09: Claude uses bwrap only for code execution, which Linux lacks.
    monkeypatch.setattr(ps.shutil, "which", lambda name: None)
    assert admit(sandbox=False, monkeypatch=monkeypatch) is None


def test_a_blocked_codex_sandbox_names_the_one_time_fix(monkeypatch) -> None:
    refusal = admit(provider="codex", version="codex-cli 0.174.0", sandbox=False, monkeypatch=monkeypatch)
    assert refusal is not None and "sudo scripts/allow_bwrap_userns.sh" in refusal


def test_the_sandbox_probe_fails_closed_without_bwrap(monkeypatch) -> None:
    monkeypatch.setattr(ps.shutil, "which", lambda name: None)
    assert asyncio.run(ps.sandbox_works()) is False


def test_os_release_is_parsed_with_quotes(tmp_path) -> None:
    release = tmp_path / "os-release"
    release.write_text('NAME="Ubuntu"\nID=ubuntu\nVERSION_ID="24.04"\n')
    host = ps.read_host(release)
    assert (host.os_id, host.version_id) == ("ubuntu", "24.04")


def test_the_u1_evidence_qualifies_claude_only() -> None:
    # spike/FINDINGS.md "Ubuntu U1 qualification" 2026-12-09: Codex failed its chat sandbox replay.
    assert SHIPPED == {("claude", "24.04", "aarch64"): "2.1.337 (Claude Code)"}
