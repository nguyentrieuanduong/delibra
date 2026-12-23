"""A captured page as files: inert HTML for agents and the MHTML copy (DL2)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import file_digest, sha256
from html import escape
from html.parser import HTMLParser
import os
from pathlib import Path, PurePosixPath
import re

from app.download_fetch import FetchError, _PartFile, remove_saved
from app.download_rules import DOWNLOAD_NAME_MAX_CHARS, safe_name
from app.storage import StorageError, open_project_directory, writable_root_parts

_DROPPED = frozenset({"script", "noscript", "template", "object", "applet"})  # with everything inside
_FRAMES = frozenset({"iframe", "frame", "embed", "portal"})
_VOID = frozenset("area base br col embed frame hr img input link meta param source track wbr".split())
_ADDRESSES = frozenset({"href", "src", "action", "formaction", "poster", "data", "xlink:href", "background", "cite"})
_KEPT_DATA = re.compile(r"data:image/(?:png|jpeg|gif|webp);", re.IGNORECASE)
_SCHEME = re.compile(r"([a-z][a-z0-9+.-]*):", re.IGNORECASE)
_IMAGE_LISTS = frozenset({"srcset", "imagesrcset"})
_SPACE = " \t\n\f\r"
_ADDRESS = re.compile(r"[^ \t\n\f\r]+")
_SIZES = re.compile(r"((?:[ \t\n\f\r]+\d+(?:\.\d+)?[wxh])*)[ \t\n\f\r]*(?=,|$)")
_BETWEEN = re.compile(r"[ \t\n\f\r,]*")
POLICY = ("default-src 'none'; img-src http: https: data:; style-src 'unsafe-inline' http: https:; "
          "form-action 'none'; base-uri 'none'")
CHUNK_CHARS = 1024 * 1024


def _safe_address(value: str) -> bool:
    plain = re.sub(r"[\x00-\x20]", "", value)  # browsers ignore these inside "java\nscript:"
    scheme = _SCHEME.match(plain)
    return scheme is None or scheme[1].lower() in ("http", "https", "mailto") or bool(_KEPT_DATA.match(plain))


def _safe_images(value: str) -> str | None:
    """An image list (`srcset`) with only the addresses that may stay; None when none may, or when it
    is not a plain list. Split as browsers do: an address ends at a space, not at a comma. Read by
    position: a copy of the rest for each image would be slow in a long list (DL2-10)."""

    kept, value, at = [], value.strip(_SPACE + ","), 0
    while found := _ADDRESS.match(value, at):
        address, sizes, at = found[0], "", found.end()
        if not address.endswith(","):  # a comma at its end means it has no size
            listed = _SIZES.match(value, at)
            if listed is None:
                return None
            sizes, at = listed[1], listed.end()
        if _safe_address(address := address.rstrip(",")):
            kept.append(" ".join((address, *sizes.split())))
        at = _BETWEEN.match(value, at).end()
    return ", ".join(kept) or None


class _Inert(HTMLParser):
    """Rewrites a page without anything that runs, moves or loads another page. Text, links,
    tables and image addresses stay: they are the research data."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.out: list[str] = []
        self.skipping: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.skipping:
            if tag == self.skipping[-1]:
                self.skipping.append(tag)
            return
        if tag in _DROPPED:
            self.skipping.append(tag)
            return
        given = dict(attrs)
        if tag in _FRAMES:
            source = given.get("src") or ""
            if source and _safe_address(source):
                self.out.append(f'<a href="{escape(source)}">[frame: {escape(source)}]</a>')
            return
        if tag == "base" or (tag == "meta" and "http-equiv" in given):
            return
        kept = []
        for name, value in attrs:
            if name.startswith("on") or name in ("srcdoc", "ping", "autofocus") or not re.fullmatch(r"[a-z_:][-a-z0-9_:.]*", name):
                continue
            if name in _ADDRESSES and value is not None and not _safe_address(value):
                continue
            if name in _IMAGE_LISTS and (value := _safe_images(value or "")) is None:
                continue
            kept.append(f" {name}" if value is None else f' {name}="{escape(value)}"')
        self.out.append(f"<{tag}{''.join(kept)}>")
        if tag == "head":
            self.out.append(f'<meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="{POLICY}">')

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if self.skipping and self.skipping[-1] == tag:
            self.skipping.pop()

    def handle_endtag(self, tag: str) -> None:
        if self.skipping:
            if tag == self.skipping[-1]:
                self.skipping.pop()
        elif tag not in _FRAMES and tag not in _VOID:
            self.out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self.skipping:
            self.out.append(data)

    def handle_entityref(self, name: str) -> None:
        self.handle_data(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.handle_data(f"&#{name};")

    def handle_decl(self, decl: str) -> None:
        if decl.lower().startswith("doctype"):
            self.out.append("<!DOCTYPE html>")


def inert_html(path: Path) -> Iterator[bytes]:
    """The page at `path` made inert, in pieces, so a large page is not held twice."""

    parser = _Inert()
    with open(path, encoding="utf-8", errors="replace") as handle:
        while piece := handle.read(CHUNK_CHARS):
            parser.feed(piece)
            yield "".join(parser.out).encode()
            parser.out.clear()
    parser.close()
    yield "".join(parser.out).encode()


@dataclass(frozen=True)
class Saved:
    path: str
    sha256: str
    size: int

    def to_dict(self) -> dict[str, object]:
        return {"path": self.path, "sha256": self.sha256, "size": self.size}


def _fill(part: _PartFile, pieces: Iterator[bytes], limit: int) -> tuple[str, int]:
    digest, size = sha256(), 0
    for piece in pieces:
        size += len(piece)
        if size > limit:
            raise FetchError("it is over the 100 MB limit")
        part.write(piece)
        digest.update(piece)
    return digest.hexdigest(), size


def _read(path: Path) -> Iterator[bytes]:
    with open(path, "rb") as handle:
        while piece := handle.read(CHUNK_CHARS):
            yield piece


@dataclass(frozen=True)
class CapturedPage:
    html: Saved
    copy: Saved | None
    copy_problem: str | None = None


def publish(project_root: Path, source: str, html: Path, copy: Path | None, request_id: str, *, limit: int,
            affordable: Callable[[int], None]) -> CapturedPage:
    """Save `<name>.page.html` and `<name>.mhtml` beside the server's file, which is never touched.

    Both are complete before either gets its name, and no existing file is replaced. A copy that
    cannot be saved is only reported. `affordable(bytes)` raises when the run budget has no room
    for both; then neither is saved.
    """

    folder, _, leaf = source.rpartition("/")
    stem = leaf[: -len(PurePosixPath(leaf).suffix)] if PurePosixPath(leaf).suffix.lower() in (".html", ".htm") else leaf
    # One stem for both, short enough for the longer suffix, "-1000" and a conversion's ".md".
    stem = safe_name(stem, max_chars=DOWNLOAD_NAME_MAX_CHARS - len(".page.html"))
    with ExitStack() as parts:
        page = parts.enter_context(_PartFile(project_root, folder, f"{stem}.page.html", f"{request_id}-page"))
        html_digest, html_size = _fill(page, inert_html(html), limit)
        second, digest, size, saved, problem = None, "", 0, None, None
        if copy is not None:
            try:
                second = parts.enter_context(_PartFile(project_root, folder, f"{stem}.mhtml", f"{request_id}-copy"))
                digest, size = _fill(second, _read(copy), limit)
            except (FetchError, OSError) as exc:
                second, size, problem = None, 0, _reason(exc)
        affordable(html_size + size)
        if second is not None:
            try:
                saved = Saved(f"{folder}/{second.commit()}", digest, size)
            except (FetchError, OSError) as exc:
                problem = _reason(exc)
        try:
            return CapturedPage(Saved(f"{folder}/{page.commit()}", html_digest, html_size), saved, problem)
        except BaseException:
            discard(project_root, saved)
            raise


def _reason(exc: Exception) -> str:
    return exc.reason if isinstance(exc, FetchError) else "it could not be written"


def discard(project_root: Path, *files: Saved | None) -> None:
    """Remove files just published for a record that was not updated, if they are still the same."""

    for file in files:
        if file is not None:
            remove_saved(project_root, file.path, file.sha256)


def unchanged(project_root: Path, file: Saved) -> bool:
    """Whether `file` is still what was downloaded; the user may have edited or moved it."""

    folder, _, leaf = file.path.rpartition("/")
    try:
        with open_project_directory(project_root, writable_root_parts(folder)) as at:
            descriptor = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=at)
            with os.fdopen(descriptor, "rb") as handle:
                # The size first: what the user put there may be very large.
                return os.fstat(handle.fileno()).st_size == file.size and (
                    file_digest(handle, "sha256").hexdigest() == file.sha256)
    except (OSError, StorageError):
        return False
