import itertools
import pytest
from app import converter_formats as cf

def test_all_selections():
    sets = [s for n in range(1, 5) for s in itertools.combinations(cf.ORDER, n)]
    assert len(sets) == 15
    for s in sets:
        assert cf.parse(",".join(reversed(s))) == s
    assert cf.estimate(("pdf", "word", "excel")) == 8972161
    assert cf.estimate(cf.ORDER) == 16144841
    assert cf.estimate(("excel",)) == 391128

@pytest.mark.parametrize("value", ["", "pdf,", "word,word", "exel", "PDF", " pdf", "../pdf"])
def test_invalid_selection(value):
    with pytest.raises(ValueError):
        cf.parse(value)


def test_selection_grammar():
    for items in itertools.product((*cf.ORDER, "", "other", " pdf"), repeat=3):
        raw = ",".join(items)
        if len(set(items)) == len(items) and set(items) <= set(cf.ORDER):
            assert set(cf.parse(raw)) == set(items)
        else:
            with pytest.raises(ValueError):
                cf.parse(raw)

def test_snapshot_rejects_conflicts_and_deduplicates(tmp_path):
    first = tmp_path / "requirements-converter-word.lock"
    second = tmp_path / "requirements-converter-pptx.lock"
    first.write_text("python-docx==1.2.0\nlxml==6.1.3\n")
    second.write_text("python-pptx==1.0.2\nlxml==6.1.3\n")
    keys = ("word", "pptx")
    assert cf.snapshot(tmp_path, keys).count(b"lxml==") == 1
    second.write_text("lxml==6.1.2\n")
    with pytest.raises(ValueError):
        cf.snapshot(tmp_path, keys)


@pytest.mark.parametrize("line", ["", "-r other", "pkg @ https://example.com", "pin>=1", "ab==1 ; marker"])
def test_snapshot_grammar(tmp_path, line):
    from pathlib import Path
    for key in cf.ORDER:
        assert cf.snapshot(Path(__file__).resolve().parents[1], (key,)).startswith(b"# lightweight ")
    (tmp_path / "requirements-converter-pdf.lock").write_text(line)
    for keys in (("pdf",), ("../pdf",), ("pdf", "pdf"), (), ("excel", "pdf")):
        with pytest.raises(ValueError):
            cf.snapshot(tmp_path, keys)
