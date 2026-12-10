"""Shared by the converter measurement scripts (U3 A2.2): their verdict and memory sampler.

The verdict counts a PDF only when Docling finished it (a pypdf fallback would hide a broken
or too slow Docling), or, for a forced memory-cap run, only when the configured cap stopped
Docling and pypdf then converted it. The sampler sums the RSS of every process tree the
calling script started, with the converter's own `process_tree_rss`: the figure the memory
cap compares, not one worker's high-water mark.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import time

import psutil

from app.doc_convert import MEMORY_POLL_SECONDS, ConvertResult, memory_cap_reason, process_tree_rss

FALLBACK = "converted with pypdf"


def converted_as_expected(result: ConvertResult, *, models: bool, memory_stop: int | None) -> bool:
    """`memory_stop`: the cap in bytes when the run must be stopped by it, else None."""

    if result.state != "converted":
        return False
    if memory_stop is not None:
        return f"{FALLBACK} (Docling: {memory_cap_reason(memory_stop)})" in (result.reason or "")
    return not (models and result.kind == "pdf" and FALLBACK in (result.reason or ""))


@dataclass
class TreePeak:
    tree_bytes: int = 0
    polls: int = 0
    poll_seconds: float = 0.0


async def sample_while(task: asyncio.Task, interval: float = MEMORY_POLL_SECONDS) -> TreePeak:
    """Until `task` is done: the largest summed RSS of this process's child trees."""

    me = psutil.Process()
    peak = TreePeak()
    while not task.done():
        started = time.perf_counter()
        total = 0
        for child in me.children():
            try:
                total += process_tree_rss(child.pid)
            except psutil.NoSuchProcess:  # a step that just ended
                continue
        peak.poll_seconds += time.perf_counter() - started
        peak.polls += 1
        peak.tree_bytes = max(peak.tree_bytes, total)
        await asyncio.wait({task}, timeout=interval)
    return peak
