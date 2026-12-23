"""Open an untrusted zip without letting its file list use unbounded memory."""

from __future__ import annotations

import os
from typing import Any, BinaryIO
import zipfile


class ZipListTooLong(ValueError):
    """The zip's file list is over the caller's limit; nothing of it was kept."""


class EntryRefused(ValueError):
    """The entry is over the caller's limit, or packed in a way that has no limit."""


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
        if size < 0:  # some Pythons ask for all the rest: a read reserves the size it is given
            here = self._handle.tell()
            size = self._handle.seek(0, os.SEEK_END) - here
            self._handle.seek(here)
        if size > self._bytes:
            raise ZipListTooLong
        data = self._handle.read(size)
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


def read_entry(archive: zipfile.ZipFile, name: str, *, max_bytes: int) -> bytes:
    """A whole entry of an untrusted zip. For bzip2 and LZMA `zipfile` unpacks everything it read at
    once, whatever size is asked for, so a few hundred bytes could fill the memory."""

    info = archive.getinfo(name)
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise EntryRefused
    with archive.open(info) as entry:
        data = entry.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise EntryRefused
    return data
