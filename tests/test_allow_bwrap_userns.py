"""scripts/allow_bwrap_userns.sh refuses without root (and off Linux) before touching anything."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "allow_bwrap_userns.sh"


def test_the_script_parses() -> None:
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0


def test_without_root_or_off_linux_it_refuses_and_changes_nothing() -> None:
    result = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True)
    expected = "run it with sudo" if sys.platform.startswith("linux") else "only for Linux"
    assert result.returncode == 1 and expected in result.stderr
    assert result.stdout == ""  # nothing written, nothing loaded
