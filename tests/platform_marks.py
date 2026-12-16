"""Markers for tests of platform-bound code only (Ubuntu design D5); never to hide a failure."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

MAC = pytest.mark.skipif(not Path("/usr/bin/sandbox-exec").exists(), reason="macOS sandbox-exec")
LINUX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")


def converter_not_qualified(monkeypatch: pytest.MonkeyPatch) -> None:
    """For a test that simulates Linux where the converter cannot run: a Linux the U3 evidence
    does not cover. Without it the suite's own host decides (on the qualified Ubuntu 24.04
    arm64 the converter is on), so such a test passed on macOS and failed there."""

    monkeypatch.setattr("app.platform_support.LINUX_CONVERTER_QUALIFIED", frozenset())


def qualified_linux(monkeypatch: pytest.MonkeyPatch, state: str | None = "ok",
                    host: tuple[str, str, str] = ("ubuntu", "24.04", "aarch64")) -> None:
    """For a test that simulates the qualified Linux where the converter runs: the host, the
    qualified set, the bwrap probe's cached state and /usr/bin/bwrap, all patched."""

    import app.platform_support as ps

    monkeypatch.setattr("app.converter_env.ready", lambda: True)
    monkeypatch.setattr(ps, "_cached_host", lambda: ps.Host(*host))
    monkeypatch.setattr(ps, "LINUX_CONVERTER_QUALIFIED", frozenset({("24.04", "aarch64")}))
    monkeypatch.setattr(ps, "_sandbox_state", state)
    monkeypatch.setattr(ps, "converter_bwrap_present", lambda: True)


def _vips_tools() -> tuple[str, ...]:
    from app.platform_support import VIPS_TOOLS

    return VIPS_TOOLS


VIPS = pytest.mark.skipif(
    not (sys.platform.startswith("linux") and all(Path(tool).is_file() for tool in _vips_tools())),
    reason="Linux with the libvips CLI (U4)",
)


CONVERTER = pytest.mark.skipif(
    not (Path("/usr/bin/sandbox-exec").exists()
         or (sys.platform.startswith("linux") and Path("/usr/bin/bwrap").exists())),
    reason="a converter sandbox: sandbox-exec (macOS) or bubblewrap (Linux)",
)
