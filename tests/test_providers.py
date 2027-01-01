"""The provider behaviour table (core restructure, RS-D3)."""

from __future__ import annotations

from dataclasses import fields
from pathlib import Path
import subprocess
import sys

import pytest

from app.config import REQUEST_CHANNEL_PROVIDERS
from app.providers import PROVIDERS, ProviderTraits, traits


def test_every_supported_provider_has_an_entry() -> None:
    assert set(PROVIDERS) == {*REQUEST_CHANNEL_PROVIDERS, "pi"}  # Pi uses files only, so it has no such choice


def test_a_name_without_an_entry_has_no_special_behaviour() -> None:
    assert traits("fake") == ProviderTraits()
    assert not any(getattr(traits("fake"), item.name) for item in fields(ProviderTraits))


def test_a_shared_entry_cannot_be_changed() -> None:
    with pytest.raises(TypeError):
        traits("claude").tools_environment["X"] = "1"  # type: ignore[index]


def test_the_table_loads_nothing_else_from_the_app() -> None:
    code = "import sys, app.providers; print(sorted(m for m in sys.modules if m.startswith('app.')))"
    result = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "['app.providers']"
