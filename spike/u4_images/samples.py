#!/usr/bin/env python3
"""U4 Task 0.2 (Mac): benchmark samples in tmp/u4/samples and small genuine fixtures in
tests/fixtures/images. Run: envs/bin/python -I spike/u4_images/samples.py
(the 196 MP sample needs about 2 GB of RAM for a minute)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
SAMPLES, FIXTURES = ROOT / "tmp/u4/samples", ROOT / "tests/fixtures/images"


def sips(source: Path, fmt: str, target: Path, *extra: str) -> None:
    subprocess.run(["/usr/bin/sips", *extra, "-s", "format", fmt, str(source), "--out", str(target)],
                   check=True, stdout=subprocess.DEVNULL)


def pattern(size: tuple[int, int]) -> Image.Image:
    """Blue with a red top-left quadrant: rotation and mirroring move the red corner."""
    image = Image.new("RGB", size, (0, 0, 255))
    image.paste((255, 0, 0), (0, 0, size[0] // 2, size[1] // 2))
    return image


def main() -> None:
    SAMPLES.mkdir(parents=True, exist_ok=True)
    FIXTURES.mkdir(parents=True, exist_ok=True)
    logo = Image.open(ROOT / "tmp/delibra-logo.png").convert("RGB")
    for name, size in (("photo16", (4000, 4000)), ("photo48", (8000, 6000)), ("huge", (14000, 14000))):
        noise = Image.effect_noise(size, 40).convert("RGB")
        Image.blend(logo.resize(size), noise, 0.25).save(SAMPLES / f"{name}.png")
    for name in ("photo16", "photo48", "huge"):
        sips(SAMPLES / f"{name}.png", "heic", SAMPLES / f"{name}.heic")
    sips(SAMPLES / "photo48.png", "tiff", SAMPLES / "photo48.tiff")
    sips(SAMPLES / "photo16.png", "jp2", SAMPLES / "photo16.jp2")
    sips(SAMPLES / "photo16.png", "exr", SAMPLES / "photo16.exr")
    pattern((64, 48)).save(FIXTURES / "pattern.png")
    sips(FIXTURES / "pattern.png", "heic", FIXTURES / "pattern.heic")
    sips(FIXTURES / "pattern.png", "exr", FIXTURES / "pattern.exr")
    sips(FIXTURES / "pattern.png", "heic", ROOT / "app/converter/probe.heic", "-z", "16", "16")
    (FIXTURES / "pattern.png").unlink()


if __name__ == "__main__":
    main()
