"""Convert one document to Markdown. Run only by app.doc_convert, inside sandbox-exec (macOS)
or bubblewrap (Linux).

Lives in its own directory so app/ modules (markdown.py, models.py, ...) are not on
sys.path when Python puts this script's folder first. Usage: worker.py <in> <out> <step>.
Step `identify` writes JSON {"label", "score", "pages", "is_text"} (Magika; pages only
for PDFs). A conversion step also writes stats.json {"text_chars"}: the document's own
text, without the Markdown this script adds (page markers, table rules, headings), so
the parent can tell an empty scan from a real document. The parent sets a hard
RLIMIT_FSIZE before this process starts.
The models directory comes from DELIBRA_DOCLING_MODELS, the OCR engine from DELIBRA_OCR_ENGINE
(ocrmac, tesseract, or none: Docling without OCR), the PDF models' device from
DELIBRA_CONVERTER_DEVICE (cpu, or auto: Docling picks the GPU when it can). Exit codes: 0 done, 2 bad
arguments, 3 conversion error (reason in error.txt beside the output).
"""

from __future__ import annotations

from io import BytesIO
import json
import os
from pathlib import Path
import sys

OUTPUT_MAX_BYTES = 20 * 1024**2  # same as app.doc_convert; the parent marks the cut
from zipfile import BadZipFile, ZipFile

KINDS = frozenset({"lite-docx", "lite-xlsx", "lite-xls", "lite-pptx",
                   "identify-lite-excel", "identify-lite", "identify", "pdf", "docx", "xlsx", "pptx", "xls", "pdf-text"})  # .doc: textutil step first
OCR_ENGINES = frozenset({"ocrmac", "tesseract", "none"})  # set by app.doc_convert per OS
DEVICES = frozenset({"cpu", "auto"})  # Settings → Converter (U3 A2.3); app.doc_convert maps it


def ocr_engine() -> str:
    return os.environ.get("DELIBRA_OCR_ENGINE", "ocrmac")


def converter_device() -> str:
    return os.environ.get("DELIBRA_CONVERTER_DEVICE", "cpu")


def ocr_options():
    """macOS Vision (unchanged), or on Linux the system Tesseract with Vietnamese and English
    (U3 Amendment A1: RapidOCR's models cannot write Vietnamese letters such as ứ or ộ)."""

    if ocr_engine() == "tesseract":
        from docling.datamodel.pipeline_options import TesseractCliOcrOptions

        return TesseractCliOcrOptions(lang=["vie", "eng"], tesseract_cmd="/usr/bin/tesseract")
    from docling.datamodel.pipeline_options import OcrMacOptions

    return OcrMacOptions()


def light_label(source: Path) -> str:
    with source.open("rb") as stream:
        head = stream.read(1024)
    if head.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
        return "ole"
    if not head.startswith(b"PK\x03\x04"):
        return "pdf" if b"%PDF-" in head else "other"
    roots = {"word/document.xml": "docx", "xl/workbook.xml": "xlsx",
             "ppt/presentation.xml": "pptx"}
    try:
        with ZipFile(source) as package:
            files = package.infolist()
            names = {f.filename for f in files}
            if sum(f.file_size for f in files) > 1024**3:
                raise ValueError("Office archive expansion exceeds 1 GiB")
            if len(names) != len(files) or any(f.flag_bits & 1 for f in files):
                return "other"
            if not {"[Content_Types].xml", "_rels/.rels"} <= names:
                return "other"
            kinds = [kind for root, kind in roots.items() if root in names]
            return kinds[0] if len(kinds) == 1 else "other"
    except BadZipFile:
        return "other"

def text_hint(source: Path) -> bool:
    import codecs
    with source.open("rb") as stream:
        prefix = stream.read(4096)
    try:
        sample = codecs.getincrementaldecoder("utf-8")().decode(prefix)
    except UnicodeDecodeError:
        return False
    return bool(sample.strip()) and all(c.isprintable() or c.isspace() for c in sample)


def identify(source: Path) -> str:
    from magika import Magika

    # Content decides, never the name; default (high-confidence) mode returns a generic
    # label when unsure, which the parent treats as unsupported.
    result = Magika().identify_path(source)
    label = str(result.output.label)  # ContentTypeLabel is a str enum: str() is the bare label
    pages = None
    password_required = False
    if label == "pdf":
        from pypdf import PdfReader
        from pypdf.errors import FileNotDecryptedError

        try:
            pages = len(PdfReader(str(source)).pages)
        except FileNotDecryptedError:
            password_required = True
            pages = None
        except Exception:
            pages = None
    return json.dumps({
        "label": label, "score": float(result.score), "pages": pages,
        "is_text": bool(result.output.is_text), "password_required": password_required,
    })


def _chars(text: str) -> int:
    return sum(not ch.isspace() for ch in text)


def docling_text_chars(document) -> int:
    """Text of the document's items and table cells; image placeholders do not count."""

    count = 0
    for item, _level in document.iterate_items():
        text = getattr(item, "text", None)
        if isinstance(text, str):
            count += _chars(text)
        for cell in getattr(getattr(item, "data", None), "table_cells", None) or ():
            count += _chars(cell.text)
    return count


# Docling's PDF stages take pages one at a time and queue at most two between stages, on both
# OSes (U3 A2.1, user decision M1). Its default (batches of 4, 100 pages queued) filled with
# page images when OCR is slow: a 546-page scan passed 7 GiB in 8 s and was killed. Measured
# with these values: 20 text pages 1.80 -> 1.36 GiB on Linux, 3.35 -> 2.18 GB on macOS (MPS),
# at the same speed; a long scan levels off near 3 GiB (ubuntu-dev, 2026-12-10).
PIPELINE_BATCH_PAGES = 1
PIPELINE_QUEUE_PAGES = 2


def pdf_pipeline_options():
    from docling.datamodel.accelerator_options import AcceleratorOptions
    from docling.datamodel.pipeline_options import PdfPipelineOptions

    # OCR always on, Docling's default thresholds (user decision 2026-11-16); off only on
    # Linux without Tesseract, where the parent notes that scanned pages were not read.
    return PdfPipelineOptions(
        artifacts_path=os.environ.get("DELIBRA_DOCLING_MODELS") or None,
        do_ocr=ocr_engine() != "none",
        ocr_options=ocr_options(),
        layout_batch_size=PIPELINE_BATCH_PAGES,
        table_batch_size=PIPELINE_BATCH_PAGES,
        ocr_batch_size=PIPELINE_BATCH_PAGES,
        queue_max_size=PIPELINE_QUEUE_PAGES,
        accelerator_options=AcceleratorOptions(device=converter_device()),
    )


def docling_markdown(source: Path, extension: str) -> tuple[str, int]:
    from docling.datamodel.base_models import DocumentStream, InputFormat
    from docling.document_converter import DocumentConverter, PdfFormatOption

    options = pdf_pipeline_options()
    converter = DocumentConverter(
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)}
    )
    stream = DocumentStream(name=f"input.{extension}", stream=BytesIO(source.read_bytes()))
    document = converter.convert(stream).document
    return document.export_to_markdown(), docling_text_chars(document)


def xls_markdown(source: Path) -> tuple[str, int]:
    import xlrd

    book = xlrd.open_workbook(str(source), on_demand=True)
    parts: list[str] = []
    chars = 0
    for sheet in book.sheets():
        parts.append(f"## {sheet.name}\n")
        rows = [
            [str(sheet.cell_value(r, c)).replace("|", "\\|").replace("\n", " ") for c in range(sheet.ncols)]
            for r in range(sheet.nrows)
        ]
        chars += sum(_chars(cell) for row in rows for cell in row)
        if not rows or not sheet.ncols:
            parts.append("(empty sheet)\n")
            continue
        header, *body = rows
        parts.append("| " + " | ".join(header) + " |")
        parts.append("|" + " --- |" * sheet.ncols)
        parts.extend("| " + " | ".join(row) + " |" for row in body)
        parts.append("")
    return "\n".join(parts), chars


class PdfPasswordError(Exception):
    pass


def pdf_text(source: Path) -> tuple[str, int]:
    from pypdf import PdfReader
    from pypdf.errors import FileNotDecryptedError, WrongPasswordError

    secret = sys.stdin.buffer.read(513)
    supplied = bool(secret)
    try:
        try:
            if len(secret) > 512:
                raise ValueError("Input too long")
            reader = PdfReader(str(source), password=secret.decode("utf-8") if supplied else None)
        finally:
            del secret
        pages = [page.extract_text() or "" for page in reader.pages]
    except (WrongPasswordError, FileNotDecryptedError):
        raise PdfPasswordError("PasswordIncorrect" if supplied else "PasswordRequired") from None
    text = "\n\n".join(f"<!-- page {number} -->\n{page}" for number, page in enumerate(pages, start=1))
    return text, sum(_chars(page) for page in pages)


def table_blocks(rows, *, numbered=False):
    width = 0
    for n, row in enumerate(rows, 1):
        cells = [str(v if v is not None else "").replace("|", r"\|").replace("\r", " ")
                 .replace("\n", " ") for v in row]
        while cells and not cells[-1].strip():
            cells.pop()
        if not cells:
            continue
        count = sum(_chars(c) for c in cells)
        if numbered:
            cells.insert(0, str(n))
        if len(cells) > width:
            if width:
                yield "\n", 0
            width = len(cells)
            labels = (["Row"] if numbered else []) + [
                str(i + 1) for i in range(width - int(numbered))]
            yield "| " + " | ".join(labels) + " |\n", 0
            yield "| " + " | ".join("---" for _ in labels) + " |\n", 0
        yield "| " + " | ".join(cells) + " |\n", count
    yield "\n", 0

def xlsx_rows(cached, formulas):
    cached.reset_dimensions()
    formulas.reset_dimensions()
    for values, originals in zip(cached.iter_rows(), formulas.iter_rows(), strict=True):
        row = []
        for value, cell in zip(values, originals, strict=True):
            if value.value is None and cell.data_type == "f":
                expression = cell.value if isinstance(cell.value, str) else getattr(cell.value, "text", None)
                row.append((expression or "Formula") + " (no stored value)")
            else:
                row.append(value.value)
        yield row

def slide_blocks(shapes):
    for shape in shapes:
        if hasattr(shape, "shapes"):
            yield from slide_blocks(shape.shapes)
        elif shape.has_table:
            yield from table_blocks(([c.text for c in r.cells] for r in shape.table.rows))
        elif shape.has_text_frame:
            yield shape.text + "\n\n", _chars(shape.text)

def office_blocks(source, kind):
    if kind == "docx":
        import re
        from docx import Document
        from docx.table import Table
        for item in Document(str(source)).iter_inner_content():
            if isinstance(item, Table):
                yield from table_blocks(([c.text for c in r.cells] for r in item.rows))
            else:
                heading = re.fullmatch(r"Heading ([1-9])", getattr(item.style, "name", ""))
                prefix = "#" * min(int(heading[1]), 6) + " " if heading else ""
                yield prefix + item.text + "\n\n", _chars(item.text)
    elif kind == "pptx":
        from pptx import Presentation
        for n, slide in enumerate(Presentation(str(source)).slides, 1):
            yield f"## Slide {n}\n\n", 0
            yield from slide_blocks(slide.shapes)
            if slide.has_notes_slide:
                frame = slide.notes_slide.notes_text_frame
                if frame and frame.text.strip():
                    yield "### Speaker notes\n\n" + frame.text + "\n\n", _chars(frame.text)
    elif kind == "xlsx":
        from openpyxl import load_workbook
        from contextlib import ExitStack
        with ExitStack() as stack:
            def view(data_only):
                stream = stack.enter_context(source.open("rb"))
                book = load_workbook(stream, read_only=True, data_only=data_only, keep_links=False)
                stack.callback(book.close)
                return book
            cached, formulas = view(True), view(False)
            for sheet in cached.worksheets:
                yield f"## {sheet.title}\n\n", 0
                yield from table_blocks(xlsx_rows(sheet, formulas[sheet.title]), numbered=True)
    elif kind == "xls":
        import xlrd
        book = xlrd.open_workbook(str(source), on_demand=True)
        try:
            for index in range(book.nsheets):
                sheet = book.sheet_by_index(index)
                yield f"## {sheet.name}\n\n", 0
                yield from table_blocks((sheet.row_values(r) for r in range(sheet.nrows)), numbered=True)
                book.unload_sheet(index)
        finally:
            book.release_resources()

def collect_blocks(blocks):
    from contextlib import closing
    out, chars = bytearray(), 0
    with closing(blocks):
        for text, count in blocks:
            chars += count
            out.extend(text.encode("utf-8")[:OUTPUT_MAX_BYTES + 4 - len(out)])
            if len(out) >= OUTPUT_MAX_BYTES + 4:
                break
    return out.decode("utf-8", errors="ignore"), chars


def convert(source: Path, kind: str, work: Path) -> tuple[str, int | None]:
    """(output, the document's own text characters; None for identify)."""

    if kind in {"identify-lite", "identify-lite-excel"}:
        label = light_label(source)
        if label == "ole" and kind == "identify-lite-excel":
            from xlrd.compdoc import CompDoc
            with source.open("rb") as stream:
                import mmap
                with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    doc = CompDoc(data)
                    if any(entry.etype == 2 and entry.name.casefold() in {"book", "workbook"}
                           for entry in (doc.dirlist[i] for i in doc.dirlist[0].children)):
                        label = "xls"
        return json.dumps({"label": label, "pages": None,
                           "is_text": label == "other" and text_hint(source)}), None
    if kind.startswith("lite-"):
        return collect_blocks(office_blocks(source, kind[5:]))
    if kind == "identify":
        return identify(source), None
    if kind == "pdf-text":
        return pdf_text(source)
    if kind == "xls":
        return xls_markdown(source)
    return docling_markdown(source, kind)


def main(argv: list[str]) -> int:
    if (len(argv) != 4 or argv[3] not in KINDS or ocr_engine() not in OCR_ENGINES
            or converter_device() not in DEVICES):
        return 2
    source, output, kind = Path(argv[1]), Path(argv[2]), argv[3]
    try:
        text, chars = convert(source, kind, output.parent)
    except PdfPasswordError as exc:
        (output.parent / "error.txt").write_text(str(exc), encoding="ascii")
        return 3
    except Exception as exc:
        detail = type(exc).__name__ if kind == "pdf-text" else f"{type(exc).__name__}: {exc}"[:300]
        (output.parent / "error.txt").write_text(detail, encoding="utf-8")
        return 3
    output.write_bytes(text.encode("utf-8")[: OUTPUT_MAX_BYTES + 1])  # never more than the parent reads
    if chars is not None:
        (output.parent / "stats.json").write_text(json.dumps({"text_chars": chars}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
