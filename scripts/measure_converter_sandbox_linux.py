"""Measure the document converter's bubblewrap sandbox on Linux (the macOS script's twin).

Run from the repository root with sample documents (none ship with Delibra):

    envs/bin/python -I scripts/measure_converter_sandbox_linux.py [--models DIR] [--without PATH ...]
        [--scan FILE --scan-lines TSV] [--minutes N] [--memory-gib N [--expect-memory-stop]] FILE [FILE ...]

Each file goes through the real converter (app.doc_convert.convert_file). Per file: state,
seconds, the peak summed RSS of the step's process tree (what the memory cap compares), the
worker's own VmHWM, the average time of one memory check, output bytes, and whether it met its
expected state: `.doc` is unsupported with DOC_ON_LINUX; everything else converted, and with
--models a PDF only through Docling (a pypdf fallback fails: it would hide a broken Docling).
`--memory-gib` is config.json's converter memory cap (default 4); with `--expect-memory-stop`
a file passes only when that cap stopped Docling and pypdf converted it. --scan scores that file's NFC Markdown against TSV lines ("en<TAB>text" or
"vi<TAB>text"): every en line and all but one vi line must appear exactly; only counts are
printed. `--minutes` is Settings' "Longest conversion" for the PDF step (default 30, 5–480).
`--without` drops one entry of SYSTEM_FILES/SYSTEM_DIRS; run it over the whole set.
The exit status is the verdict. stdout is this CLI's interface; nothing is written.
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unicodedata

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import app.converter_bwrap as bwrap  # noqa: E402
import psutil  # noqa: E402

import app.doc_convert as converter  # noqa: E402
from app.config import (  # noqa: E402
    CONVERSION_MINUTES_DEFAULT,
    CONVERSION_MINUTES_MAX,
    CONVERSION_MINUTES_MIN,
    CONVERTER_MEMORY_DEFAULT_GIB,
    CONVERTER_MEMORY_MAX_GIB,
    CONVERTER_MEMORY_MIN_GIB,
)
from scripts.converter_measure import converted_as_expected, sample_while  # noqa: E402

MIB = 1024**2


def worker_peak_kib() -> int:
    """The largest VmHWM among the converter workers this script started (not another
    conversion running on the machine)."""

    peak = 0
    for proc in psutil.Process().children(recursive=True):
        try:
            if str(converter.WORKER) not in proc.cmdline():
                continue
            for line in Path(f"/proc/{proc.pid}/status").read_text().splitlines():
                if line.startswith("VmHWM:"):
                    peak = max(peak, int(line.split()[1]))
        except (OSError, psutil.NoSuchProcess):
            continue
    return peak


async def worker_hwm_while(task: asyncio.Task) -> int:
    peak = 0
    while not task.done():
        peak = max(peak, worker_peak_kib())
        await asyncio.wait({task}, timeout=0.2)
    return peak


def expected(source: Path, result, models: Path | None, memory_stop: int | None) -> bool:
    if source.suffix.lower() == ".doc":
        return (result.state, result.reason) == ("unsupported", converter.DOC_ON_LINUX)
    return converted_as_expected(result, models=models is not None, memory_stop=memory_stop)


def scan_score(markdown: bytes, tsv: Path) -> tuple[int, int, int, int]:
    """(en found, en total, vi found, vi total) after NFC; the text itself is never printed."""

    text = unicodedata.normalize("NFC", markdown.decode("utf-8", "replace"))
    rows = [line.split("\t", 1) for line in tsv.read_text(encoding="utf-8").splitlines() if line]
    found = {lang: sum(unicodedata.normalize("NFC", line) in text for code, line in rows if code == lang)
             for lang in ("en", "vi")}
    totals = {lang: sum(code == lang for code, _line in rows) for lang in ("en", "vi")}
    return found["en"], totals["en"], found["vi"], totals["vi"]


async def measure(source: Path, models: Path | None, work: Path, index: int, scan_lines: Path | None,
                  minutes: int, memory_limit: int, memory_stop: bool) -> bool:
    staged = work / f"in-{index}{source.suffix.lower()}"
    shutil.copyfile(source, staged)
    task = asyncio.create_task(converter.convert_file(
        staged, display_path=f"sample{index}{source.suffix.lower()}", source_sha256="0" * 64,
        scratch_root=work / "scratch", models_dir=models, max_seconds=minutes * 60, memory_limit=memory_limit))
    started = time.monotonic()
    tree, worker_kib = await asyncio.gather(sample_while(task), worker_hwm_while(task))
    result = task.result()
    ok = expected(source, result, models, memory_limit if memory_stop else None)
    poll_ms = 1000 * tree.poll_seconds / max(tree.polls, 1)
    print(f"sample{index}{source.suffix.lower()}: {result.state} {time.monotonic() - started:.1f}s "
          f"tree peak {tree.tree_bytes / MIB:.0f} MiB worker HWM {worker_kib / 1024:.0f} MiB "
          f"check {poll_ms:.1f} ms out {len(result.markdown or b'')} B {result.reason or ''} "
          f"{'as expected' if ok else 'NOT AS EXPECTED'}", flush=True)
    if scan_lines is not None:
        en, en_total, vi, vi_total = scan_score(result.markdown or b"", scan_lines)
        scan_ok = en == en_total and vi >= vi_total - 1
        print(f"  scan: en {en}/{en_total}, vi {vi}/{vi_total} {'PASS' if scan_ok else 'FAIL'}", flush=True)
        ok = ok and scan_ok
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--models", type=Path)
    parser.add_argument("--without", action="append", default=[])
    parser.add_argument("--scan", type=Path)
    parser.add_argument("--scan-lines", type=Path)
    parser.add_argument("--minutes", type=int, default=CONVERSION_MINUTES_DEFAULT)
    parser.add_argument("--memory-gib", type=int, default=CONVERTER_MEMORY_DEFAULT_GIB)
    parser.add_argument("--expect-memory-stop", action="store_true")
    args = parser.parse_args()
    if (args.scan is None) != (args.scan_lines is None):
        parser.error("--scan and --scan-lines go together")
    if not CONVERSION_MINUTES_MIN <= args.minutes <= CONVERSION_MINUTES_MAX:
        parser.error(f"--minutes must be from {CONVERSION_MINUTES_MIN} to {CONVERSION_MINUTES_MAX}")
    if not CONVERTER_MEMORY_MIN_GIB <= args.memory_gib <= CONVERTER_MEMORY_MAX_GIB:
        parser.error(f"--memory-gib must be from {CONVERTER_MEMORY_MIN_GIB} to {CONVERTER_MEMORY_MAX_GIB}")
    if not sys.platform.startswith("linux"):
        print("Linux only; on macOS use scripts/measure_converter_sandbox.py")
        return 2
    bwrap.SYSTEM_FILES = tuple(p for p in bwrap.SYSTEM_FILES if p not in args.without)
    bwrap.SYSTEM_DIRS = tuple(p for p in bwrap.SYSTEM_DIRS if p not in args.without)
    print("binds:", ", ".join((*bwrap.SYSTEM_FILES, *bwrap.SYSTEM_DIRS)) or "(none)", f"| longest conversion {args.minutes} min | memory cap {args.memory_gib} GiB"
          + (" (expect a memory stop)" if args.expect_memory_stop else ""))
    passed = True
    with tempfile.TemporaryDirectory(prefix="delibra-measure-", dir=REPO / "tmp") as work:
        for index, source in enumerate(args.files):
            lines = args.scan_lines if args.scan and source.resolve() == args.scan.resolve() else None
            ok = asyncio.run(measure(source.resolve(), args.models.resolve() if args.models else None,
                                     Path(work), index, lines, args.minutes, args.memory_gib * 1024**3,
                                     args.expect_memory_stop))
            passed = passed and ok
    print("all as expected" if passed else "SOME SAMPLES NOT AS EXPECTED")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
