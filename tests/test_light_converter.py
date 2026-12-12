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
