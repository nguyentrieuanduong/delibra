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


CONVERTER = pytest.mark.skipif(
    not (Path("/usr/bin/sandbox-exec").exists()
         or (sys.platform.startswith("linux") and Path("/usr/bin/bwrap").exists())),
    reason="a converter sandbox: sandbox-exec (macOS) or bubblewrap (Linux)",
)
