import json
import subprocess
import pytest
from app.doc_convert import WORKER

def step(python, source, work, kind):
    output = work / "output"
    subprocess.run([python, "-I", "-B", str(WORKER), str(source), str(output), kind],
                   check=True, timeout=60, cwd=work, stdin=subprocess.DEVNULL)
    return output.read_text()

def test_extensionless_pdf(tmp_path, converter_python):
    source = tmp_path / "source"
    source.write_bytes(WORKER.with_name("selftest.pdf").read_bytes())
    assert json.loads(step(converter_python, source, tmp_path, "identify-lite"))["label"] == "pdf"
    text = step(converter_python, source, tmp_path, "pdf-text")
    assert "<!-- page 1 -->" in text and "checks that the PDF models load" in text


@pytest.mark.parametrize("data,label,text", [
    (b"hello", "other", True), (b"abc\0", "other", False),
    (b"x"*4095 + "ế".encode(), "other", True),
    (bytes.fromhex("d0cf11e0a1b11ae1") + b"%PDF-", "ole", False),
    (b"%PDF-1.3", "pdf", False), (b"PK\x03\x04%PDF-", "other", False)])
def test_false_extensions(tmp_path, converter_python, data, label, text):
    source = tmp_path / "fake.xlsx"
    source.write_bytes(data)
    info = json.loads(step(converter_python, source, tmp_path, "identify-lite"))
    assert (info["label"], info["is_text"]) == (label, text)


@pytest.mark.parametrize("roots", [[], ["word/custom.xml"], ["word/document.xml", "xl/workbook.xml"]])
def test_unknown_zip(tmp_path, converter_python, roots):
    from zipfile import ZipFile
    source = tmp_path / "fake.pdf"
    with ZipFile(source, "w") as archive:
        for name in ["[Content_Types].xml", "_rels/.rels", *roots]:
            archive.writestr(name, b"%PDF-")
    assert json.loads(step(converter_python, source, tmp_path, "identify-lite"))["label"] == "other"

@pytest.mark.parametrize("kind,mark", [
    ("docx", "Delibra readiness check"), ("xlsx", "Delibra smoke sample"),
    ("xls", "Delibra converter fixture"), ("pptx", "Revenue grew in every region")])
def test_office(tmp_path, converter_python, kind, mark):
    source = tmp_path / "source"
    source.write_bytes(WORKER.with_name("selftest." + kind).read_bytes())
    info = json.loads(step(converter_python, source, tmp_path, "identify-lite-excel"))
    assert info["label"] == kind
    assert mark in step(converter_python, source, tmp_path, "lite-" + kind)
    assert json.loads((tmp_path / "stats.json").read_text())["text_chars"] >= 20


def test_office_content(tmp_path, converter_python):
    subprocess.run([converter_python, "-I", "-c", r"""
from docx import Document
from pptx import Presentation
from xlsxwriter import Workbook
d = Document()
d.add_heading("Résumé", level=2)
d.save("word")
p = Presentation()
s = p.slides.add_slide(p.slide_layouts[6])
s.shapes.add_group_shape().shapes.add_textbox(0,0,100,100).text = "group"
s.notes_slide.notes_text_frame.text = "private notes"
p.save("slides")
with Workbook("sheet") as book:
    sheet = book.add_worksheet()
    sheet.write(0, 0, "Nghiên cứu|\nitem")
    sheet.write_blank("XFD2", None, book.add_format({"bold": True}))
    sheet.write_formula("A430", "=SUM(B2:B4)", None, "")
    sheet.write_formula("C430", "=0", None, 0)
    sheet.write_formula("D430", "=FALSE()", None, False)
    book.add_worksheet("Empty")
    book.add_worksheet("Next").write("A1", "last")
"""], check=True, cwd=tmp_path)
    assert "## Résumé" in step(converter_python, tmp_path / "word", tmp_path, "lite-docx")
    slides = step(converter_python, tmp_path / "slides", tmp_path, "lite-pptx")
    assert slides.index("group") < slides.index("### Speaker notes") < slides.index("private notes")
    sheet = step(converter_python, tmp_path / "sheet", tmp_path, "lite-xlsx")
    assert "| 1 | Nghiên cứu\\| item |" in sheet
    assert "| 430 | =SUM(B2:B4) (no stored value) |  | 0 | False |" in sheet
    assert "## Empty" in sheet and "## Next" in sheet and "last" in sheet and len(sheet) < 400


def test_generic_ole(tmp_path, converter_python):
    from pathlib import Path
    source = Path(__file__).parent / "fixtures/convert/small.doc"
    assert json.loads(step(converter_python, source, tmp_path, "identify-lite-excel"))["label"] == "ole"


def test_root_metadata_only(tmp_path, converter_python):
    subprocess.run([converter_python, "-I", "-c", """
import json, runpy, sys
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
worker = runpy.run_path(sys.argv[1])
with patch("xlrd.compdoc.CompDoc") as ctor:
    doc = ctor.return_value
    doc.dirlist = [SimpleNamespace(children=[1]), SimpleNamespace(etype=1, children=[2]),
                   SimpleNamespace(etype=2, name="Workbook")]
    source = Path(sys.argv[1]).with_name("selftest.xls")
    assert json.loads(worker["convert"](source, "identify-lite-excel", Path.cwd())[0])["label"] == "ole"
    doc.get_named_stream.assert_not_called()
    doc.locate_named_stream.assert_not_called()
""", str(WORKER)], cwd=tmp_path, check=True)


def test_bounded_output(monkeypatch):
    from app.converter import worker
    monkeypatch.setattr(worker, "OUTPUT_MAX_BYTES", 9)
    text, _ = worker.collect_blocks((("ế" * 100, 100) for _ in range(1)))
    assert 9 < len(text.encode()) <= 13


def test_encrypted_inputs(tmp_path, converter_python):
    from scripts.check_light_converter import check_encrypted
    check_encrypted(converter_python, tmp_path)
