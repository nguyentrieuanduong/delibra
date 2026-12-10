"""Write app/converter/selftest-ocr.pdf: one image-only page (no text layer) that the Linux
converter-models self-test must read with OCR. Run once from the repo root:

    envs/bin/python -I scripts/make_selftest_ocr_pdf.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).resolve().parents[1] / "app" / "converter" / "selftest-ocr.pdf"
LINES = ("Delibra OCR self-test page", "The quick brown fox jumps over the lazy dog")


def main() -> int:
    page = Image.new("L", (1700, 2200), 255)  # US Letter at 200 dpi
    draw = ImageDraw.Draw(page)
    font = ImageFont.load_default(size=64)
    for index, line in enumerate(LINES):
        draw.text((150, 300 + index * 140), line, fill=0, font=font)
    page.save(OUT, "PDF", resolution=200)
    print(f"{OUT} {OUT.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
