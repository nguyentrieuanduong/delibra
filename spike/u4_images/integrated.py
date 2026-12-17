#!/usr/bin/env python3
"""U4 Task 9.4: the real ImageService (one Linux job) next to a real document conversion.
Run in ubuntu-dev from the checkout:
envs/bin/python -I spike/u4_images/integrated.py ~/u4/samples ~/delibra/tmp/u3/samples/user-b-20.pdf \
    [--image-nice N | --wait-for-document] > spike/u4_images/integrated.txt
--image-nice is an experiment only: each image step lowers its own CPU priority before bwrap.
--wait-for-document gives ImageService what Delibra now has (U4 decision 2026-12-17): while
the document converts an encode is answered ImageWaiting, and (as the page does) the image is
asked for again later; here the document is a child process, so "busy" is whether it runs,
not the server's conversion slot.
A measurement script: stdout is its report; the exit status says whether every check passed.

Review B3 (Codex, 2026-12-17): the sampler is a thread, so it keeps sampling while the event
loop is busy or blocked, through the document child's exit. Image passes repeat until the
document is done, so they overlap its whole run. Every peak is of one 50 ms sample: the
server (this process: ImageService and its output assembly), the image steps, the document
tree, and their simultaneous total; threads likewise. Cache and scratch peaks are read before
any cleanup. CPU seconds: each process's own user+system time at its last sample, summed per
component (getrusage/wait4 lose the time spent inside bwrap's PID namespace: 2.5 s for ten
image passes, measured), and the whole machine's busy time. The document's own
script runs in a separate Python (its interpreter counts in the document tree; in Delibra
the conversion runs in the server)."""

from __future__ import annotations

import asyncio
import os
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from app import image_view, platform_support as ps  # noqa: E402

NAMES = ("huge.heic", "photo48.heic", "photo48.tiff", "photo16.exr", "photo16.jp2", "iphone.heic")
VIPS_NAMES = ("vips", "vipsthumbnail", "vipsheader", "bwrap")
SAMPLE_SECONDS = 0.05


def tree_size(path: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass
    return total


class Sampler(threading.Thread):
    def __init__(self, document_pid: int, cache: Path, image_scratch: Path, earlier: set[Path]) -> None:
        super().__init__(daemon=True)
        self.document_pid, self.cache, self.image_scratch = document_pid, cache, image_scratch
        self.earlier = earlier  # other runs' document folders: not this one's scratch
        self.peaks: dict[str, int] = {}
        self.cpu: dict[int, tuple[str, float]] = {}  # pid: (component, own CPU seconds so far)
        self.samples = 0
        self.stop = threading.Event()

    def _add(self, key: str, value: int) -> None:
        self.peaks[key] = max(self.peaks.get(key, 0), value)

    def _cpu(self, proc: psutil.Process, part: str) -> None:
        times = proc.cpu_times()
        self.cpu[proc.pid] = (part, times.user + times.system)

    def cpu_by_part(self) -> dict[str, float]:
        totals: dict[str, float] = {}
        for part, seconds in self.cpu.values():
            totals[part] = totals.get(part, 0.0) + seconds
        return totals

    def run(self) -> None:
        me = psutil.Process()
        while not self.stop.is_set():
            rss = {"server": 0, "image steps": 0, "document": 0}
            threads = dict.fromkeys(rss, 0)
            try:
                rss["server"], threads["server"] = me.memory_info().rss, me.num_threads()
                self._cpu(me, "server")
                children = me.children(recursive=True)
            except psutil.Error:
                children = []
            document_tree = set()
            try:
                document = psutil.Process(self.document_pid)
                document_tree = {document.pid, *(p.pid for p in document.children(recursive=True))}
            except psutil.Error:
                pass
            for proc in children:
                part = "document" if proc.pid in document_tree else "image steps"
                try:
                    rss[part] += proc.memory_info().rss
                    threads[part] += proc.num_threads()
                    self._cpu(proc, part)
                except psutil.Error:
                    pass
            for part in rss:
                self._add(f"{part} RSS", rss[part])
                self._add(f"{part} threads", threads[part])
            self._add("total RSS (same sample)", sum(rss.values()))
            self._add("total threads (same sample)", sum(threads.values()))
            self._add("cache bytes", tree_size(self.cache))
            self._add("image scratch bytes", tree_size(self.image_scratch))
            self._add("document scratch bytes",
                      sum(tree_size(p / "scratch") for p in (ROOT / "tmp").glob("delibra-measure-*")
                          if p not in self.earlier))
            self.samples += 1
            self.stop.wait(SAMPLE_SECONDS)


def running(pid: int) -> bool:
    """Without reaping it, so the sampler can still read the finished tree."""
    return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None


def busy(times) -> float:
    return sum(times) - times.idle - getattr(times, "iowait", 0.0)


async def main() -> int:
    samples, pdf = Path(sys.argv[1]), Path(sys.argv[2])
    if sys.argv[3:4] == ["--image-nice"]:
        from app import doc_convert
        nice = int(sys.argv[4])
        doc_convert.LIMIT_SHIM = f"import os\nos.nice({nice})\n" + doc_convert.LIMIT_SHIM
        print(f"experiment: image steps at nice {nice}")
    ps.configure_sandbox_off((), False)
    assert await ps.sandbox_problem() is None
    earlier = set((ROOT / "tmp").glob("delibra-measure-*"))
    assert not [p for p in psutil.process_iter(["name"]) if p.info["name"] in VIPS_NAMES], "a leftover image step"
    work = Path(tempfile.mkdtemp(dir=ROOT / "tmp"))
    project = work / "project"
    project.mkdir()
    for name in NAMES:
        shutil.copyfile(samples / name, project / name)
    service = image_view.ImageService(cache_root=work / "cache", scratch_root=work / "scratch",
                                      max_bytes=150_000_000, cache_bytes=10**9)
    machine_before = psutil.cpu_times()
    began = time.monotonic()
    document = subprocess.Popen([sys.executable, "-I", str(ROOT / "scripts/measure_converter_sandbox_linux.py"),
                                 "--models", str(Path.home() / ".delibra/models/docling"), str(pdf)],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    sampler = Sampler(document.pid, work / "cache", work / "scratch", earlier)
    if "--wait-for-document" in sys.argv[3:]:
        assert service.backend == "vips"  # Linux: the check applies to libvips encodes only
        service.documents_busy = lambda: running(document.pid)
        print("mode: image encodes are answered waiting while the document converts")
    sampler.start()
    try:
        ok = await measure(service, project, work, document, sampler)
    finally:  # a crash must not leave Docling running into the next measurement
        if document.returncode is None:
            for proc in [*psutil.Process(document.pid).children(recursive=True), psutil.Process(document.pid)]:
                try:
                    proc.kill()
                except psutil.Error:
                    pass
            document.wait()
        sampler.stop.set()
        sampler.join()
        shutil.rmtree(work, ignore_errors=True)
    wall = time.monotonic() - began
    machine = busy(psutil.cpu_times()) - busy(machine_before)
    parts = sampler.cpu_by_part()
    print(f"wall {wall:.1f} s; sampled CPU s: " + ", ".join(f"{k} {v:.1f}" for k, v in parts.items())
          + f"; machine busy {machine:.1f} CPU s = {machine / wall:.2f} of {os.cpu_count()} cores")
    print(f"{sampler.samples} samples every {SAMPLE_SECONDS * 1000:.0f} ms; peaks:")
    for key, value in sampler.peaks.items():
        print(f"  {key}: {value if 'threads' in key else f'{value / 2**20:.0f} MiB'}")
    print("script maxrss", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, "KiB")
    print("RESULT", "PASS" if ok else "FAIL")
    return 0 if ok else 1


async def measure(service: image_view.ImageService, project: Path, work: Path, document: subprocess.Popen,
                  sampler: Sampler) -> bool:
    passed = True
    output = asyncio.create_task(asyncio.to_thread(document.stdout.read))
    passes = 0
    while passes == 0 or running(document.pid):
        passes += 1
        total = 0
        for name in NAMES:
            for variant in ("preview", "full"):
                began = time.monotonic()
                while True:
                    try:
                        served = await service.serve("p" * 32, project, name, variant)
                        break
                    except image_view.ImageWaiting:  # the page asks again when the queue changes
                        await asyncio.sleep(1)
                total += served.size
                if passes == 1:
                    print(f"{name} {variant} {served.media_type} {served.size} B {time.monotonic() - began:.2f} s")
                served.close()
        print(f"pass {passes}: 12 outputs, {total} B, cache {sampler.peaks.get('cache bytes', 0)} B peak so far",
              flush=True)
        for cached in (work / "cache").glob("*"):  # cleared after the sampler saw it
            if cached.suffix in (".jpg", ".png"):
                cached.unlink()
    cancelled = asyncio.create_task(service.serve("p" * 32, project, "huge.heic", "full"))
    await asyncio.sleep(0.5)
    cancelled.cancel()
    await asyncio.gather(cancelled, return_exceptions=True)
    left = [p.pid for p in psutil.process_iter(["name"]) if p.info["name"] in VIPS_NAMES]
    scratch_left = list((work / "scratch").iterdir())
    print(f"cancel: cancelled {cancelled.cancelled()}, image processes left {left}, scratch left {scratch_left}")
    passed &= cancelled.cancelled() and not left and not scratch_left
    document.returncode = await asyncio.to_thread(document.wait)
    text = await output
    print(text[-2000:])
    print(f"document exit {document.returncode}; image passes {passes}")
    passed &= document.returncode == 0 and "all as expected" in text
    return passed


sys.exit(asyncio.run(main()))
