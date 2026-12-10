"""Measure which mach services the document converter's sandboxed steps use.

Run from the repository root with your own sample documents (none ship with Delibra):

    envs/bin/python -I scripts/measure_converter_sandbox.py [--models DIR] [--repeat N]
        [--without SERVICE ...] [--memory-gib N [--expect-memory-stop]] [--device cpu|gpu] FILE [FILE ...]

Each file goes through the real converter (app.doc_convert.convert_file), and a HEIC
sample the script makes itself goes through the image viewer's sips steps
(app.doc_convert.run_sips), with the mach-lookup allows marked `(with report)`; afterwards the script reads the kernel's
sandbox reports with `/usr/bin/log show` (no sudo needed; in zsh a bare `log` is a
shell builtin) and prints, per step program, the services that were looked up and any
mach-lookup the profile denied. `--without` drops a service from both allow-lists, to
check whether conversions still pass without it. Per file it also prints the peak summed RSS
of the step's process tree (what the memory cap compares; with the GPU device, Metal memory is
not in it) and the average time of one memory check. With --models a PDF passes only when
Docling finished it; `--memory-gib` is config.json's converter memory cap (default 4), and with
`--expect-memory-stop` a file passes only when that cap stopped Docling and pypdf converted it.
`--device` is Settings' "PDF layout and table models run on" (default cpu).
stdout is this CLI's interface; nothing is written.
Use it to update app.doc_convert.MACH_SERVICES if a macOS update breaks conversion.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from datetime import datetime
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import app.doc_convert as converter  # noqa: E402
from app.config import (  # noqa: E402
    CONVERTER_DEVICE_DEFAULT,
    CONVERTER_DEVICES,
    CONVERTER_MEMORY_DEFAULT_GIB,
    CONVERTER_MEMORY_MAX_GIB,
    CONVERTER_MEMORY_MIN_GIB,
)
from scripts.converter_measure import converted_as_expected, sample_while  # noqa: E402

REPORT = re.compile(r"Sandbox: (python3[.\d]*|textutil|sips)\(\d+\) (allow|deny)\(?\d?\)? mach-lookup (\S+)")


def patch_profiles(without: set[str]) -> None:
    for kind, services in list(converter.MACH_SERVICES.items()):
        converter.MACH_SERVICES[kind] = tuple(name for name in services if name not in without)
    original = converter.profile_for

    def reported(kind: str) -> str:
        return original(kind).replace("(allow mach-lookup ", "(allow mach-lookup (with report) ", 1)

    converter.profile_for = reported


async def convert_all(files: list[Path], models: Path | None, repeat: int, work: Path,
                      memory_limit: int, memory_stop: bool, device: str) -> bool:
    passed = True
    for round_number in range(1, repeat + 1):
        for index, source in enumerate(files):
            staged = work / f"in-{round_number}-{index}{source.suffix.lower()}"
            shutil.copyfile(source, staged)
            started = time.monotonic()
            task = asyncio.create_task(converter.convert_file(
                staged, display_path=f"sample{index}{source.suffix.lower()}", source_sha256="0" * 64,
                scratch_root=work / "scratch", models_dir=models, memory_limit=memory_limit, device=device,
            ))
            tree = await sample_while(task)
            result = task.result()
            ok = converted_as_expected(result, models=models is not None,
                                       memory_stop=memory_limit if memory_stop else None)
            passed = passed and ok
            print(f"round {round_number} sample{index}{source.suffix.lower()}: {result.state} "
                  f"{time.monotonic() - started:.1f}s tree peak {tree.tree_bytes / 1024**2:.0f} MiB "
                  f"check {1000 * tree.poll_seconds / max(tree.polls, 1):.1f} ms {result.reason or ''} "
                  f"{'as expected' if ok else 'NOT AS EXPECTED'}", flush=True)
    return passed


def reports(since: str) -> dict[tuple[str, str], set[str]]:
    time.sleep(2)  # let the kernel's reports reach the log
    shown = subprocess.run(
        ["/usr/bin/log", "show", "--start", since, "--style", "compact",
         "--predicate", 'eventMessage CONTAINS "mach-lookup"'],
        capture_output=True, text=True, check=True,
    ).stdout
    found: dict[tuple[str, str], set[str]] = defaultdict(set)
    for program, verdict, service in REPORT.findall(shown):
        found[(program if program in ("textutil", "sips") else "python", verdict)].add(service)
    return found


def sample_png(path: Path, size: int = 64) -> None:
    """A small RGB PNG written with the standard library only."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = (b"\x00" + bytes((x * 7 + y) % 256 for x in range(size * 3)) for y in range(size))
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b"")
    )


async def convert_sips_sample(work: Path) -> bool:
    """HEIC needs the most services (HEVC decoding); sips makes the sample from a PNG."""

    png, heic = work / "sips-sample.png", work / "sips-sample.heic"
    sample_png(png)
    subprocess.run([converter.SIPS, "-s", "format", "heic", str(png), "--out", str(heic)],
                   check=True, capture_output=True)
    passed = True
    for kind, args, name in (("sips-info", (), "info.txt"), ("sips", ("-s", "format", "jpeg"), "out.jpg")):
        started = time.monotonic()
        body, reason = await converter.run_sips(
            heic, kind, args=args, scratch_root=work / "scratch", private_root=Path.home(),
            output_name=name, max_bytes=64 * 1024**2, limit=60,
        )
        print(f"sips sample {kind}: {'converted' if body is not None else 'failed'} "
              f"{time.monotonic() - started:.1f}s {reason or ''}", flush=True)
        passed = passed and body is not None
    return passed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--models", type=Path)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--without", action="append", default=[])
    parser.add_argument("--memory-gib", type=int, default=CONVERTER_MEMORY_DEFAULT_GIB)
    parser.add_argument("--expect-memory-stop", action="store_true")
    parser.add_argument("--device", choices=CONVERTER_DEVICES, default=CONVERTER_DEVICE_DEFAULT)
    args = parser.parse_args()
    if not CONVERTER_MEMORY_MIN_GIB <= args.memory_gib <= CONVERTER_MEMORY_MAX_GIB:
        parser.error(f"--memory-gib must be from {CONVERTER_MEMORY_MIN_GIB} to {CONVERTER_MEMORY_MAX_GIB}")
    patch_profiles(set(args.without))
    since = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with tempfile.TemporaryDirectory(prefix="delibra-measure-") as work:
        passed = asyncio.run(convert_all(
            [path.resolve() for path in args.files], args.models.resolve() if args.models else None,
            args.repeat, Path(work), args.memory_gib * 1024**3, args.expect_memory_stop, args.device,
        ))
        passed = asyncio.run(convert_sips_sample(Path(work))) and passed
    for (program, verdict), services in sorted(reports(since).items()):
        print(f"{program} {verdict}: {', '.join(sorted(services))}")
    print("all as expected" if passed else "SOME SAMPLES NOT AS EXPECTED")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
