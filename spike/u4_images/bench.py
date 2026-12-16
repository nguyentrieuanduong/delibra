#!/usr/bin/env python3
"""U4 Task 0.6: libvips CLI (A) against Pillow + pillow-heif (B) with the final commands,
5 paired runs, medians. Run in ubuntu-dev from the checkout:
envs/bin/python -I spike/u4_images/bench.py ~/u4/samples ~/u4spike/venv-b/bin/python

Copy samples.py outputs into ~/u4/samples. Supply a private photo as iphone.heic.
Run vips copy ~/u4/samples/photo16.png ~/u4/samples/photo16.jxl first.
The last argument is the interpreter with Pillow and pillow-heif installed.
Only the conversion child is timed. Header queries and dimension checks are separate.
"""

from __future__ import annotations

import os
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

INPUTS = ("iphone.heic", "photo16.heic", "photo48.heic", "photo48.tiff", "photo16.jp2",
          "photo16.exr", "photo16.jxl")
PILLOW = r'''
import sys
import pillow_heif
from PIL import Image, ImageOps
pillow_heif.register_heif_opener()
source, target, variant = sys.argv[1:4]
image = ImageOps.exif_transpose(Image.open(source))
if variant == "preview" and max(image.size) > 4096:
    image.thumbnail((4096, 4096))
image.convert("RGB").save(target, quality=88 if variant == "preview" else 92)
'''


def run(argv: list[str]) -> tuple[int, float, float]:
    process = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _pid, status, usage = os.wait4(process.pid, 0)
    process.returncode = os.waitstatus_to_exitcode(status)
    return process.returncode, usage.ru_utime + usage.ru_stime, usage.ru_maxrss / 1024


def dims(path: Path) -> tuple[int, int]:
    values = [subprocess.run(["/usr/bin/vipsheader", "-f", field, str(path)], check=True,
                             capture_output=True, text=True).stdout.strip() for field in ("width", "height")]
    return int(values[0]), int(values[1])


def vips_argv(source: Path, target: Path, variant: str) -> list[str]:
    if variant == "preview" and max(dims(source)) > 4096:
        return ["/usr/bin/vipsthumbnail", str(source), "--size", "4096x4096", "-o", f"{target}[Q=88]"]
    quality = 88 if variant == "preview" else 92
    return ["/usr/bin/vips", "autorot", str(source), f"{target}[Q={quality}]"]


def median(rows: list, index: int) -> str:
    good = [row[index] for row in rows if row]
    return f"{statistics.median(good):.2f}" if len(good) == 5 else "FAILED"


def main() -> None:
    os.environ["VIPS_CONCURRENCY"] = "2"
    samples, pillow = Path(sys.argv[1]), sys.argv[2]
    with tempfile.TemporaryDirectory() as tmp:
        compare(samples, pillow, Path(tmp))


def compare(samples: Path, pillow: str, out: Path) -> None:
    print("input variant | A cpu s | A MiB | B cpu s | B MiB | same dims")
    for name in INPUTS:
        source = samples / name
        if source.suffix in (".heic", ".tiff"):
            os.environ["VIPS_BLOCK_UNTRUSTED"] = "1"
        else:
            os.environ.pop("VIPS_BLOCK_UNTRUSTED", None)
        for variant in ("preview", "full"):
            a: list = []
            b: list = []
            same = True
            for trial in range(5):
                for side in (("A", "B") if trial % 2 == 0 else ("B", "A")):
                    target = out / f"{side}.jpg"
                    target.unlink(missing_ok=True)
                    argv = (vips_argv(source, target, variant) if side == "A"
                            else [pillow, "-I", "-c", PILLOW, str(source), str(target), variant])
                    code, cpu, rss = run(argv)
                    (a if side == "A" else b).append((cpu, rss) if code == 0 and target.exists() else None)
                if a[-1] and b[-1]:
                    same = same and dims(out / "A.jpg") == dims(out / "B.jpg")
            dimensions = str(same) if all(a) and all(b) else "N/A"
            print(f"{name} {variant} | {median(a, 0)} | {median(a, 1)} | "
                  f"{median(b, 0)} | {median(b, 1)} | {dimensions}")


if __name__ == "__main__":
    main()
