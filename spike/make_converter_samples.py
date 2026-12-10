"""Ubuntu U3 evidence: write the converter smoke samples into tmp/u3/samples/ (Linux VM).

Equivalents of the 2026-11-16 smoke set, generated so they need no personal files. Run from
the repository root in a throwaway venv that has the writers (never Delibra's envs):

    uv venv tmp/u3/samples-venv && uv pip install --python tmp/u3/samples-venv/bin/python \
        openpyxl python-docx python-pptx xlwt pillow
    tmp/u3/samples-venv/bin/python -I spike/make_converter_samples.py

scan.pdf is one image-only page (no text layer) with English and Vietnamese lines;
scan-lines.tsv lists them ("en"/"vi", a tab, the line; UTF-8, NFC) for
scripts/measure_converter_sandbox_linux.py --scan. stdout is this script's interface.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import unicodedata

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "tmp" / "u3" / "samples"
FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
SCAN_LINES = (
    ("en", "Quarterly report for the research team"),
    ("en", "Revenue grew by twelve percent"),
    ("vi", "Nghiên cứu khoa học là nền tảng"),
    ("vi", "Tiếng Việt có nhiều dấu thanh"),
    ("vi", "Hà Nội, ngày mười tháng mười hai"),
    ("vi", "Kỹ thuật lập trình C"),
)
TABLE = (("Region", "Q1", "Q2", "Q3"), ("North", "120", "135", "150"),
         ("South", "98", "110", "121"), ("West", "143", "139", "160"))


def docx() -> None:
    from docx import Document

    document = Document()
    document.add_heading("Delibra smoke sample", level=1)
    for text in ("The first paragraph describes the research question in plain words.",
                 "The second paragraph lists the sources the team read this week.",
                 "The third paragraph states what the team will check next."):
        document.add_paragraph(text)
    document.save(OUT / "sample.docx")


def xlsx() -> None:
    from openpyxl import Workbook

    book = Workbook()
    sales = book.active
    sales.title = "Sales"
    for row in TABLE:
        sales.append([int(cell) if cell.isdigit() else cell for cell in row])
    notes = book.create_sheet("Notes")
    notes.append(["Source", "Delibra smoke sample"])
    book.save(OUT / "sample.xlsx")


def pptx() -> None:
    from pptx import Presentation
    from pptx.util import Inches

    deck = Presentation()
    title = deck.slides.add_slide(deck.slide_layouts[0])
    title.shapes.title.text = "Delibra smoke sample"
    title.placeholders[1].text = "Generated for the Ubuntu converter evidence"
    bullets = deck.slides.add_slide(deck.slide_layouts[1])
    bullets.shapes.title.text = "Findings"
    body = bullets.placeholders[1].text_frame
    body.text = "Revenue grew in every region"
    for line in ("The West led in Q3", "The South grew the most"):
        body.add_paragraph().text = line
    table_slide = deck.slides.add_slide(deck.slide_layouts[5])
    table_slide.shapes.title.text = "Sales by region"
    table = table_slide.shapes.add_table(4, 4, Inches(1), Inches(2), Inches(8), Inches(2)).table
    for r, row in enumerate(TABLE):
        for c, cell in enumerate(row):
            table.cell(r, c).text = cell
    deck.save(OUT / "sample.pptx")


def xls() -> None:
    import xlwt

    book = xlwt.Workbook()
    sales = book.add_sheet("Sales")
    for r, row in enumerate(TABLE):
        for c, cell in enumerate(row):
            sales.write(r, c, int(cell) if cell.isdigit() else cell)
    book.add_sheet("Empty")
    book.save(str(OUT / "sample.xls"))


def scan() -> None:
    from PIL import Image, ImageDraw, ImageFont

    page = Image.new("L", (1700, 2200), 255)  # US Letter at 200 dpi
    draw = ImageDraw.Draw(page)
    font = ImageFont.truetype(str(FONT), 56)
    for index, (_lang, line) in enumerate(SCAN_LINES):
        draw.text((150, 300 + index * 120), unicodedata.normalize("NFC", line), fill=0, font=font)
    page.save(OUT / "scan.pdf", "PDF", resolution=200)
    (OUT / "scan-lines.tsv").write_text(
        "".join(f"{lang}\t{unicodedata.normalize('NFC', line)}\n" for lang, line in SCAN_LINES), encoding="utf-8")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for make in (docx, xlsx, pptx, xls, scan):
        make()
    for source in (REPO / "app/converter/selftest.pdf", REPO / "app/converter/selftest-ocr.pdf",
                   REPO / "tests/fixtures/convert/small.doc"):
        shutil.copyfile(source, OUT / source.name)
    for path in sorted(OUT.iterdir()):
        print(f"{path.name} {path.stat().st_size} B")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
