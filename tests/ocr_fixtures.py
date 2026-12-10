"""Known RapidOCR files for tests (Ubuntu U3). On Linux a models set is ready only with
RapidOCR's files and their pinned hashes (`_ocr_needed` follows the real OS), so a test that
installs a set writes these small stand-ins, whose hashes the fixture pins (Codex review #10)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

import app.converter_models as cm

SHIPPED_OCR_FILES = cm.OCR_FILES  # before the fixture replaces it


def ocr_bytes(name: str) -> bytes:
    return b"ocr " + name.encode()


@pytest.fixture(autouse=True)
def known_ocr_files(monkeypatch):
    monkeypatch.setattr(cm, "OCR_FILES", tuple((name, url, hashlib.sha256(ocr_bytes(name)).hexdigest())
                                               for name, url, _digest in SHIPPED_OCR_FILES))
    monkeypatch.setattr(cm, "_OCR_VERIFIED", {})


def write_ocr_files(target: Path) -> None:
    (target / cm.OCR_FOLDER).mkdir(parents=True, exist_ok=True)
    for name, _url, _digest in cm.OCR_FILES:
        (target / cm.OCR_FOLDER / name).write_bytes(ocr_bytes(name))
