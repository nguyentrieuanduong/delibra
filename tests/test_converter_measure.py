"""U3 A2.2 (Codex review #3, #4): the converter measurement scripts' shared verdict and
memory sampler. The evidence must come from Docling-finished PDFs, and the memory figure
from the same process tree the converter's cap sums."""

from __future__ import annotations

import asyncio
import sys

import pytest

from app.doc_convert import ConvertResult
import scripts.converter_measure as measure

GIB = 1024**3
MEMORY_STOP = ("structure lost; converted with pypdf "
               "(Docling: memory use over 2 GiB (converter memory cap))")
TIMEOUT_FALLBACK = "structure lost; converted with pypdf (Docling: timed out after 1800 s)"


def pdf(reason: str | None) -> ConvertResult:
    return ConvertResult("converted", reason, b"# x", "pdf")


@pytest.mark.parametrize("result, ok", [
    (pdf(None), True),
    (pdf("no text found; the file may be scanned images"), True),
    (pdf(TIMEOUT_FALLBACK), False),  # a fallback hides a broken or too slow Docling
    (pdf(MEMORY_STOP), False),
    (ConvertResult("failed", "converter exited with 3", kind="pdf"), False),
    (ConvertResult("converted", None, b"# x", "docx"), True),
])
def test_with_models_a_pdf_counts_only_when_docling_finished_it(result, ok) -> None:
    assert measure.converted_as_expected(result, models=True, memory_stop=None) is ok


def test_without_models_the_pypdf_result_is_the_expected_one() -> None:
    assert measure.converted_as_expected(
        pdf("structure lost; converted with pypdf (Docling models are not downloaded)"),
        models=False, memory_stop=None) is True


@pytest.mark.parametrize("result, ok", [
    (pdf(MEMORY_STOP), True),
    (pdf(MEMORY_STOP.replace("2 GiB", "4 GiB")), False),  # not the configured cap
    (pdf(TIMEOUT_FALLBACK), False),
    (pdf(None), False),  # Docling finished: the cap never stopped it
    (ConvertResult("failed", "converter exited with 3", kind="pdf"), False),
])
def test_a_forced_memory_stop_needs_the_cap_then_the_fallback(result, ok) -> None:
    assert measure.converted_as_expected(result, models=True, memory_stop=2 * GIB) is ok


@pytest.mark.asyncio
async def test_the_sampler_measures_the_processes_this_script_started() -> None:
    async def step() -> None:
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; hog = b'x' * (64 * 1024**2); time.sleep(1.5)")
        await child.wait()

    task = asyncio.create_task(step())
    peak = await measure.sample_while(task, interval=0.1)
    assert peak.tree_bytes > 64 * 1024**2
    assert peak.polls >= 3 and peak.poll_seconds > 0

def test_lightweight_measurements_require_exact_packages():
    from scripts.check_light_converter import exact
    assert exact({"pypdf", "pycryptodome"}, {"pypdf", "pycryptodome"})
    assert not exact({"pypdf", "pycryptodome"}, {"pypdf"})
    assert not exact({"pypdf"}, {"pypdf", "torch"})
    assert not exact({"pypdf"}, set())
