"""Measure the document converter's bubblewrap sandbox on Linux (the macOS script's twin).

Run from the repository root with sample documents (none ship with Delibra):

    envs/bin/python -I scripts/measure_converter_sandbox_linux.py [--models DIR] [--without PATH ...]
        [--scan FILE --scan-lines TSV] FILE [FILE ...]

Each file goes through the real converter (app.doc_convert.convert_file). Per file: state,
seconds, peak RSS of the sandboxed worker (VmHWM, polled from /proc), output bytes, and
whether it met its expected state: `.doc` is unsupported with DOC_ON_LINUX; everything else
converted, and with --models a PDF only through Docling (a pypdf fallback fails: it would hide
a broken Docling). --scan scores that file's NFC Markdown against TSV lines ("en<TAB>text" or
"vi<TAB>text"): every en line and all but one vi line must appear exactly; only counts are
printed. `--without` drops one entry of SYSTEM_FILES/SYSTEM_DIRS; run it over the whole set.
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
import app.doc_convert as converter  # noqa: E402


def worker_peak_kib() -> int:
    """The largest VmHWM among running converter workers."""

    peak = 0
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if str(converter.WORKER).encode() not in (proc / "cmdline").read_bytes():
                continue
            for line in (proc / "status").read_text().splitlines():
                if line.startswith("VmHWM:"):
                    peak = max(peak, int(line.split()[1]))
        except OSError:
            continue
    return peak


def expected(source: Path, result, models: Path | None) -> bool:
    if source.suffix.lower() == ".doc":
        return (result.state, result.reason) == ("unsupported", converter.DOC_ON_LINUX)
    if result.state != "converted":
        return False
    return not (models and result.kind == "pdf" and "converted with pypdf" in (result.reason or ""))


def scan_score(markdown: bytes, tsv: Path) -> tuple[int, int, int, int]:
    """(en found, en total, vi found, vi total) after NFC; the text itself is never printed."""

    text = unicodedata.normalize("NFC", markdown.decode("utf-8", "replace"))
    rows = [line.split("\t", 1) for line in tsv.read_text(encoding="utf-8").splitlines() if line]
    found = {lang: sum(unicodedata.normalize("NFC", line) in text for code, line in rows if code == lang)
             for lang in ("en", "vi")}
    totals = {lang: sum(code == lang for code, _line in rows) for lang in ("en", "vi")}
    return found["en"], totals["en"], found["vi"], totals["vi"]


async def measure(source: Path, models: Path | None, work: Path, index: int, scan_lines: Path | None) -> bool:
    staged = work / f"in-{index}{source.suffix.lower()}"
    shutil.copyfile(source, staged)
    peak = 0
    task = asyncio.create_task(converter.convert_file(
        staged, display_path=f"sample{index}{source.suffix.lower()}", source_sha256="0" * 64,
        scratch_root=work / "scratch", models_dir=models))
    started = time.monotonic()
    while not task.done():
        peak = max(peak, worker_peak_kib())
        await asyncio.sleep(0.2)
    result = task.result()
    ok = expected(source, result, models)
    print(f"sample{index}{source.suffix.lower()}: {result.state} {time.monotonic() - started:.1f}s "
          f"peak {peak / 1024:.0f} MiB out {len(result.markdown or b'')} B {result.reason or ''} "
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
    args = parser.parse_args()
    if (args.scan is None) != (args.scan_lines is None):
        parser.error("--scan and --scan-lines go together")
    if not sys.platform.startswith("linux"):
        print("Linux only; on macOS use scripts/measure_converter_sandbox.py")
        return 2
    bwrap.SYSTEM_FILES = tuple(p for p in bwrap.SYSTEM_FILES if p not in args.without)
    bwrap.SYSTEM_DIRS = tuple(p for p in bwrap.SYSTEM_DIRS if p not in args.without)
    print("binds:", ", ".join((*bwrap.SYSTEM_FILES, *bwrap.SYSTEM_DIRS)) or "(none)")
    passed = True
    with tempfile.TemporaryDirectory(prefix="delibra-measure-", dir=REPO / "tmp") as work:
        for index, source in enumerate(args.files):
            lines = args.scan_lines if args.scan and source.resolve() == args.scan.resolve() else None
            ok = asyncio.run(measure(source.resolve(), args.models.resolve() if args.models else None,
                                     Path(work), index, lines))
            passed = passed and ok
    print("all as expected" if passed else "SOME SAMPLES NOT AS EXPECTED")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
