"""Markers for tests of platform-bound code only (Ubuntu design D5); never to hide a failure."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

MAC = pytest.mark.skipif(not Path("/usr/bin/sandbox-exec").exists(), reason="macOS sandbox-exec")
LINUX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
CONVERTER = pytest.mark.skipif(
    not (Path("/usr/bin/sandbox-exec").exists()
         or (sys.platform.startswith("linux") and Path("/usr/bin/bwrap").exists())),
    reason="a converter sandbox: sandbox-exec (macOS) or bubblewrap (Linux)",
)
