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
