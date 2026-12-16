#!/usr/bin/env python3
"""U4 Task 9.4: the real ImageService (one Linux job) next to a real document conversion.
Run in ubuntu-dev from the checkout:
envs/bin/python -I spike/u4_images/integrated.py ~/u4/samples ~/delibra/tmp/u3/samples/user-b-20.pdf"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from app import image_view, platform_support as ps  # noqa: E402

NAMES = ("huge.heic", "photo48.heic", "photo48.tiff", "photo16.exr", "photo16.jp2", "iphone.heic")


async def sample(stop: asyncio.Event, document: psutil.Process, peaks: dict) -> None:
    me = psutil.Process()
    while not stop.is_set():
        parts = {"server": me.memory_info().rss, "image steps": 0, "document": 0, "threads": 0}
        for name, tree in (("image steps", lambda: [p for p in me.children(recursive=True) if p.pid != document.pid
                                                    and document.pid not in [a.pid for a in p.parents()]]),
                           ("document", lambda: [document, *document.children(recursive=True)])):
            try:
                procs = tree()
            except psutil.Error:
                procs = []
            for proc in procs:
                try:
                    parts[name] += proc.memory_info().rss
                    parts["threads"] += proc.num_threads()
                except psutil.Error:
                    pass
        parts["total"] = parts["server"] + parts["image steps"] + parts["document"]
        for key, value in parts.items():
            peaks[key] = max(peaks.get(key, 0), value)
        await asyncio.sleep(0.05)


async def main() -> None:
    samples, pdf = Path(sys.argv[1]), Path(sys.argv[2])
    ps.configure_sandbox_off((), False)
    assert await ps.sandbox_problem() is None
    work = Path(tempfile.mkdtemp(dir=ROOT / "tmp"))
    project = work / "project"
    project.mkdir()
    for name in NAMES:
        shutil.copyfile(samples / name, project / name)
    service = image_view.ImageService(cache_root=work / "cache", scratch_root=work / "scratch",
                                      max_bytes=150_000_000, cache_bytes=10**9)
    document = psutil.Popen([sys.executable, "-I", str(ROOT / "scripts/measure_converter_sandbox_linux.py"),
                             "--models", str(Path.home() / ".delibra/models/docling"), str(pdf)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        await measure(service, project, work, document)
    finally:  # a crash must not leave Docling running into the next measurement
        for proc in [*document.children(recursive=True), document] if document.is_running() else []:
            try:
                proc.kill()
            except psutil.Error:
                pass
        shutil.rmtree(work, ignore_errors=True)


async def measure(service: image_view.ImageService, project: Path, work: Path, document: psutil.Popen) -> None:
    peaks: dict = {}
    stop = asyncio.Event()
    sampler = asyncio.create_task(sample(stop, document, peaks))
    for name in NAMES:
        for variant in ("preview", "full"):
            began = time.monotonic()
            served = await service.serve("p" * 32, project, name, variant)
            print(f"{name} {variant} {served.media_type} {served.size} B {time.monotonic() - began:.2f} s")
            served.close()
    for cached in (work / "cache").glob("*.jpg"):
        cached.unlink()
    cancelled = asyncio.create_task(service.serve("p" * 32, project, "huge.heic", "full"))
    await asyncio.sleep(0.5)
    cancelled.cancel()
    await asyncio.gather(cancelled, return_exceptions=True)
    left = [p.pid for p in psutil.process_iter(["name"]) if p.info["name"] in ("vips", "vipsthumbnail", "vipsheader")]
    print("vips processes after cancel:", left)
    print("scratch after cancel:", list((work / "scratch").iterdir()))
    print(document.communicate()[0][-2000:])
    stop.set()
    await sampler
    print({key: (value if key == "threads" else f"{value >> 20} MiB") for key, value in peaks.items()})
    print("cache bytes:", sum(p.stat().st_size for p in (work / "cache").glob("*")))


asyncio.run(main())
