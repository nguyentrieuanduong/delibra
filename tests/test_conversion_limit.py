"""U3 Amendment A1.5: the global "Longest conversion (minutes)" setting and the PDF step limit."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import app.doc_convert as dc
from app.config import (
    CONVERSION_MINUTES_DEFAULT,
    CONVERSION_MINUTES_MAX,
    CONVERSION_MINUTES_MIN,
    longest_conversion_seconds,
    read_longest_conversion_minutes,
    save_longest_conversion_minutes,
)


def write_config(home: Path, data: dict) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text(json.dumps(data), encoding="utf-8")


def test_the_default_is_the_old_fixed_cap(tmp_path) -> None:
    assert (CONVERSION_MINUTES_DEFAULT, CONVERSION_MINUTES_MIN, CONVERSION_MINUTES_MAX) == (30, 5, 480)
    assert CONVERSION_MINUTES_DEFAULT * 60 == dc.MAX_SECONDS
    assert read_longest_conversion_minutes(tmp_path / "home") == 30  # no config.json


def test_a_saved_value_is_read_back_and_other_keys_stay(tmp_path) -> None:
    home = tmp_path / "home"
    write_config(home, {"allowed_clients": ["10.0.0.5"]})
    save_longest_conversion_minutes(home, 120)
    assert read_longest_conversion_minutes(home) == 120
    assert longest_conversion_seconds(home) == 7200
    data = json.loads((home / "config.json").read_text(encoding="utf-8"))
    assert data == {"allowed_clients": ["10.0.0.5"], "longest_conversion_minutes": 120}


@pytest.mark.parametrize("value", [4, 481, 0, -5, True, 30.5, "30", None])
def test_saving_refuses_anything_but_a_whole_number_in_range(tmp_path, value) -> None:
    home = tmp_path / "home"
    with pytest.raises(ValueError, match="Longest conversion must be a whole number of minutes from 5 to 480"):
        save_longest_conversion_minutes(home, value)
    assert not (home / "config.json").exists()


@pytest.mark.parametrize("stored", [4, 481, True, 30.5, "60", None, [60]])
def test_a_bad_stored_value_falls_back_to_the_default(tmp_path, stored) -> None:
    home = tmp_path / "home"
    write_config(home, {"longest_conversion_minutes": stored})
    assert read_longest_conversion_minutes(home) == 30


def test_an_unreadable_config_falls_back_to_the_default(tmp_path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text("{not json", encoding="utf-8")
    assert read_longest_conversion_minutes(home) == 30  # a conversion never fails on this


def test_the_pdf_step_is_capped_by_the_chosen_limit(monkeypatch) -> None:
    monkeypatch.setattr(dc, "sandbox_backend", lambda: "seatbelt")
    assert dc._step_limit("pdf", 1000, None) == dc.MAX_SECONDS
    assert dc._step_limit("pdf", 1000, None, cap=7200) == dc.PDF_BASE_SECONDS + 2 * 1000
    assert dc._step_limit("pdf", 10_000, None, cap=7200) == 7200
    assert dc._step_limit("pdf", 1000, None, cap=300) == 300
    assert dc._step_limit("docx", 1000, None, cap=300) == dc.OFFICE_SECONDS  # Office keeps its own


def test_linux_pdf_pages_get_twelve_seconds(monkeypatch) -> None:
    """ceil(7.9 s/page measured with Tesseract in bwrap × 1.5), U3 A1.5."""
    assert dc.PDF_SECONDS_PER_PAGE == 2
    assert dc.PDF_SECONDS_PER_PAGE_LINUX == 12
    monkeypatch.setattr(dc, "sandbox_backend", lambda: "bwrap")
    assert dc._step_limit("pdf", 100, None) == dc.PDF_BASE_SECONDS + 1200
    assert dc._step_limit("pdf", 1000, None) == dc.MAX_SECONDS


def test_the_total_limit_uses_the_same_cap(monkeypatch) -> None:
    monkeypatch.setattr(dc, "sandbox_backend", lambda: "seatbelt")
    assert dc.total_limit("pdf", 10_000, None, True, cap=600) == dc.IDENTIFY_SECONDS + 600 + dc.FALLBACK_SECONDS


@pytest.mark.asyncio
async def test_convert_file_applies_the_chosen_limit_to_the_docling_step(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(dc, "sandbox_backend", lambda: "seatbelt")
    sandbox = tmp_path / "sandbox-exec"
    sandbox.write_text("")
    staged = tmp_path / "in.pdf"
    staged.write_bytes(b"%PDF-1.7\n")
    limits: dict[str, float] = {}

    async def fake_step(run, staged_, kind, limit):
        limits[kind] = limit
        if kind == "identify":
            return dc._Text('{"label": "pdf", "pages": 5000, "is_text": false}', None)
        return dc._Text("# converted " + "text " * 10, None)

    monkeypatch.setattr(dc, "_step", fake_step)
    shown: list[float] = []
    result = await dc.convert_file(
        staged, display_path="in.pdf", source_sha256="0" * 64, scratch_root=tmp_path / "scratch",
        models_dir=tmp_path / "models", sandbox=str(sandbox), on_limit=shown.append, max_seconds=600,
    )
    assert result.state == "converted"
    assert limits["pdf"] == 600
    assert shown == [dc.IDENTIFY_SECONDS + 600 + dc.FALLBACK_SECONDS]


# U3 A2.2 (M4): the converter's memory cap, in config.json only (no Settings field).
def test_the_memory_cap_defaults_to_4_gib(tmp_path) -> None:
    from app.config import read_converter_memory_limit_bytes
    assert read_converter_memory_limit_bytes(tmp_path / "home") == 4 * 1024**3  # no config.json
    assert dc.MEMORY_LIMIT_BYTES == 4 * 1024**3


def test_a_saved_memory_cap_is_read_in_whole_gib(tmp_path) -> None:
    from app.config import read_converter_memory_limit_bytes
    home = tmp_path / "home"
    for gib in (2, 8, 256):
        write_config(home, {"converter_memory_limit_gib": gib})
        assert read_converter_memory_limit_bytes(home) == gib * 1024**3


@pytest.mark.parametrize("stored", [0, 1, 257, -4, "4", 4.5, True, None, [4]])
def test_a_bad_memory_cap_falls_back_to_4_gib(tmp_path, stored) -> None:
    from app.config import read_converter_memory_limit_bytes
    home = tmp_path / "home"
    write_config(home, {"converter_memory_limit_gib": stored})
    assert read_converter_memory_limit_bytes(home) == 4 * 1024**3


def test_an_unreadable_config_keeps_the_4_gib_cap(tmp_path) -> None:
    from app.config import read_converter_memory_limit_bytes
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text("{not json", encoding="utf-8")
    assert read_converter_memory_limit_bytes(home) == 4 * 1024**3


@pytest.mark.parametrize("limit, text", [
    (4 * 1024**3, "memory use over 4 GiB (converter memory cap)"),
    (2 * 1024**3, "memory use over 2 GiB (converter memory cap)"),
    (128 * 1024**2, "memory use over 128 MiB (converter memory cap)"),
])
def test_the_memory_reason_names_the_effective_cap(limit, text) -> None:
    assert dc.memory_cap_reason(limit) == text


# U3 A2.3 (M2): which device Docling's PDF models run on; config.json + Settings, default CPU.
def test_the_converter_device_defaults_to_cpu(tmp_path) -> None:
    from app.config import read_converter_device
    assert read_converter_device(tmp_path / "home") == "cpu"


def test_a_saved_converter_device_is_read_back_and_other_keys_stay(tmp_path) -> None:
    from app.config import read_converter_device, save_converter_device
    home = tmp_path / "home"
    write_config(home, {"longest_conversion_minutes": 60})
    save_converter_device(home, "gpu")
    assert read_converter_device(home) == "gpu"
    assert json.loads((home / "config.json").read_text(encoding="utf-8")) == {
        "longest_conversion_minutes": 60, "converter_device": "gpu"}


@pytest.mark.parametrize("value", ["GPU", "auto", "mps", "", None, 1, True])
def test_saving_refuses_anything_but_cpu_or_gpu(tmp_path, value) -> None:
    from app.config import save_converter_device
    home = tmp_path / "home"
    with pytest.raises(ValueError, match="^Converter device must be CPU or GPU$"):
        save_converter_device(home, value)
    assert not (home / "config.json").exists()


@pytest.mark.parametrize("stored", ["auto", "mps", "GPU", 1, None, ["gpu"]])
def test_a_bad_stored_device_falls_back_to_cpu(tmp_path, stored) -> None:
    from app.config import read_converter_device
    home = tmp_path / "home"
    write_config(home, {"converter_device": stored})
    assert read_converter_device(home) == "cpu"


def test_an_unreadable_config_means_cpu(tmp_path) -> None:
    from app.config import read_converter_device
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text("{not json", encoding="utf-8")
    assert read_converter_device(home) == "cpu"
