"""Open an untrusted zip without letting its file list use unbounded memory."""

from __future__ import annotations

from typing import Any, BinaryIO
import zipfile


class ZipListTooLong(ValueError):
    """The zip's file list is over the caller's limit; nothing of it was kept."""


class _Bounded:
    """What `zipfile` reads while it opens the file. It takes the list's size from fields the
    file itself supplies (three places, ZIP64 included), so the limit is on the read."""

    def __init__(self, handle: BinaryIO, max_bytes: int, max_entries: int) -> None:
        self._handle, self._bytes, self._entries, self.opening = handle, max_bytes, max_entries, True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._handle, name)

    def read(self, size: int = -1) -> bytes:
        if not self.opening:
            return self._handle.read(size)
        if size > self._bytes:
            raise ZipListTooLong
        data = self._handle.read(self._bytes + 1 if size < 0 else size)
        # Each entry starts with this mark, so there are at most this many.
        if len(data) > self._bytes or data.count(b"PK\x01\x02") > self._entries:
            raise ZipListTooLong
        return data


def open_zip(handle: BinaryIO, *, max_bytes: int, max_entries: int) -> zipfile.ZipFile:
    """Raises ZipListTooLong, or what ZipFile raises for a damaged file."""

    bounded = _Bounded(handle, max_bytes, max_entries)
    archive = zipfile.ZipFile(bounded)
    bounded.opening = False
    return archive
