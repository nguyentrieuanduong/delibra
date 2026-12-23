"""Markers for tests of platform-bound code only (Ubuntu design D5); never to hide a failure."""

from __future__ import annotations

import functools
import subprocess
import sys
from pathlib import Path

import pytest

MAC = pytest.mark.skipif(not Path("/usr/bin/sandbox-exec").exists(), reason="macOS sandbox-exec")
LINUX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
BROWSER_PACK = pytest.mark.skipif(sys.platform != "darwin", reason="the browser pack is macOS only (DL1, B3)")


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


@functools.cache
def hevc_decoder() -> bool:
    """Whether libvips here decodes HEIC pixels (libheif-plugin-libde265, optional in U4):
    the probe's mean, as the service checks it, without a sandbox."""

    from app.image_view import PROBE_HEIC, _probe_result

    try:
        done = subprocess.run(["/usr/bin/vips", "avg", str(PROBE_HEIC)], capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0 and _probe_result(done.stdout) is True


async def real_vips(monkeypatch: pytest.MonkeyPatch, *, sandbox_off: bool = False, hevc: bool = False) -> None:
    """Setup for a test of the real libvips tools (under the VIPS mark), review Q2 (Codex,
    2026-12-17): Linux, the image policy, and what this test needs beyond the tools: a
    working bubblewrap unless `sandbox_off`, the optional HEVC decoder if `hevc`. On the
    qualified host (Ubuntu 24.04 arm64) each need is mandatory and its absence fails the
    test; elsewhere the test is skipped with the reason."""

    from app import platform_support as ps

    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    ps.configure_sandbox_off((), False, images=sandbox_off)
    missing = None
    if not sandbox_off and (problem := await ps.sandbox_problem()) is not None:
        missing = f"a working bubblewrap ({problem})"
    elif hevc and not hevc_decoder():
        missing = "the HEVC decoder (libheif-plugin-libde265)"
    if missing is not None:
        if ps.linux_converter_qualified():
            pytest.fail(f"the qualified host needs {missing}")
        pytest.skip(f"needs {missing}")
