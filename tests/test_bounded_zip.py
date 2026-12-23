"""The limit holds whatever size the zip itself claims (DL1.2, AR)."""

from __future__ import annotations

import io
import struct
import zipfile

import pytest

from app.bounded_zip import EntryRefused, ZipListTooLong, open_zip, read_entry
from app.download_rules import check_type


def zipped(count: int, comment: bytes = b"") -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.comment = comment
        for number in range(count):
            archive.writestr(f"f{number}", b"x")
    return out.getvalue()


def lying(count: int) -> bytes:
    """A small size in the old end record; the true one only in the ZIP64 records."""

    data = zipped(count)
    at = data.rfind(b"PK\x05\x06")
    size, start = struct.unpack("<II", data[at + 12:at + 20])
    big = struct.pack("<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, count, count, size, start)
    where = struct.pack("<4sLQL", b"PK\x06\x07", 0, at, 1)
    return data[:at] + big + where + data[at:at + 12] + struct.pack("<II", 46, start) + data[at + 20:]


@pytest.mark.parametrize("kind", ["plain", "with a comment", "lying"])  # built in the test: a zip holds the time
def test_the_list_is_bounded_in_bytes_and_entries(kind: str) -> None:
    data = lying(50) if kind == "lying" else zipped(50, b"note" if kind == "with a comment" else b"")
    archive = open_zip(io.BytesIO(data), max_bytes=70_000, max_entries=50)
    assert len(archive.namelist()) == 50 and archive.read("f7") == b"x"
    for limits in ({"max_bytes": 100, "max_entries": 50}, {"max_bytes": 70_000, "max_entries": 49}):
        with pytest.raises(ZipListTooLong):
            open_zip(io.BytesIO(data), **limits)


def test_an_office_check_gives_up_on_a_list_that_is_too_long(monkeypatch) -> None:
    data = io.BytesIO(lying(50))
    assert check_type("docx", "zip", data).warning == "Expected a Word file, received a zip file"
    monkeypatch.setattr("app.download_rules.ZIP_LIST_MAX_ENTRIES", 49)
    assert check_type("docx", "zip", data).warning is None  # unknown: no warning


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_an_entry_whose_unpacking_has_no_limit_is_not_read(method: int) -> None:
    """zipfile unpacks all it read of these at once, whatever size is asked for: 600 bytes became 900 MB."""

    whole = io.BytesIO()
    with zipfile.ZipFile(whole, "w", method) as archive:
        archive.writestr("a", b"small")
    with open_zip(whole, max_bytes=1000, max_entries=10) as archive, pytest.raises(EntryRefused):
        read_entry(archive, "a", max_bytes=1000)


def test_an_entry_is_read_within_its_limit() -> None:
    whole = io.BytesIO()
    with zipfile.ZipFile(whole, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("fits", b"x" * 1000)
        archive.writestr("over", b"x" * 1001)
    with open_zip(whole, max_bytes=1000, max_entries=10) as archive:
        assert read_entry(archive, "fits", max_bytes=1000) == b"x" * 1000
        with pytest.raises(EntryRefused):
            read_entry(archive, "over", max_bytes=1000)
