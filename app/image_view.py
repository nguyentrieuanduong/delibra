"""Images for the file reader, Focus and Markdown (design 2026-11-24, image viewer).

Browser-native formats are served as they are; everything else is converted by macOS
sips inside the document converter's sandbox (app.doc_convert.run_sips). The server
reads only signatures and sips's text output; it never decodes image data itself.
"""

from __future__ import annotations

from pathlib import PurePosixPath
import re
from typing import Literal

ImageKind = Literal["native", "svg", "converted"]
NATIVE_SUFFIXES = {
    ".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".gif": "gif", ".webp": "webp",
    ".avif": "avif", ".bmp": "bmp", ".ico": "ico",
}
SVG_SUFFIX = ".svg"
CONVERTED_SUFFIXES = frozenset({
    ".heic", ".heif", ".hif", ".heics", ".avci", ".jxl", ".tif", ".tiff", ".psd", ".dng",
    ".arw", ".axr", ".srf", ".sr2", ".cr2", ".cr3", ".crw", ".nef", ".nrw", ".raf", ".orf",
    ".rw2", ".raw", ".rwl", ".pef", ".srw", ".erf", ".3fr", ".fff", ".iiq", ".mos", ".mrw",
    ".dcr", ".dxo", ".exr", ".tga", ".dds", ".icns", ".jp2", ".j2k", ".jpf", ".jpx", ".pbm",
    ".sgi", ".mpo",
})
IMAGE_SUFFIXES = frozenset(NATIVE_SUFFIXES) | CONVERTED_SUFFIXES | {SVG_SUFFIX}
LABELS = {
    "png": "PNG", "jpeg": "JPEG", "gif": "GIF", "webp": "WebP", "avif": "AVIF",
    "bmp": "BMP", "ico": "ICO", "svg": "SVG",
}
MEDIA_TYPES = {
    "png": "image/png", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
    "avif": "image/avif", "bmp": "image/bmp", "ico": "image/x-icon", "svg": "image/svg+xml",
}
_AVIF_BRANDS = (b"avif", b"avis")
# Before the root: whitespace, an XML declaration, comments, processing instructions and
# one DOCTYPE, in any order; then the root element must be <svg (Codex review round 2, S1).
_SVG_PROLOG = re.compile(
    r"\A(?:\s+|<\?.*?\?>|<!--.*?-->|<!DOCTYPE[^>\[]*(?:\[.*?\])?\s*>)*", re.DOTALL | re.IGNORECASE
)
_SVG_ROOT = re.compile(r"<svg[\s>/]", re.IGNORECASE)
_SIPS_LINE = re.compile(r"^\s+(pixelWidth|pixelHeight|hasAlpha|format):\s*(\S+)\s*$", re.MULTILINE)


def image_kind(path: str) -> ImageKind | None:
    suffix = PurePosixPath(path).suffix.casefold()
    if suffix in NATIVE_SUFFIXES:
        return "native"
    if suffix == SVG_SUFFIX:
        return "svg"
    if suffix in CONVERTED_SUFFIXES:
        return "converted"
    return None


def _is_avif(head: bytes) -> bool:
    if head[4:8] != b"ftyp" or len(head) < 16:
        return False
    end = min(int.from_bytes(head[:4], "big"), len(head))
    brands = [head[8:12]] + [head[i:i + 4] for i in range(16, end - 3, 4)]
    return any(brand in _AVIF_BRANDS for brand in brands)


def sniff(head: bytes) -> str | None:
    """The native format the first bytes show, or None."""

    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if _is_avif(head):
        return "avif"
    if head[:2] == b"BM":
        return "bmp"
    if head[:4] == b"\x00\x00\x01\x00":
        return "ico"
    return None


def looks_like_svg(head: bytes) -> bool:
    """True when the document's root element is <svg>, after an optional BOM and prolog."""

    text = head.removeprefix(b"\xef\xbb\xbf").decode("utf-8", errors="ignore")
    prolog = _SVG_PROLOG.match(text)
    return _SVG_ROOT.match(text, prolog.end() if prolog else 0) is not None


def parse_sips_info(text: str) -> tuple[int, int, bool, str] | None:
    """(width, height, has_alpha, format) from `sips -g` output; None if unreadable.
    Only indented lines count: the first line is the (Delibra-named) file path."""

    found = dict(_SIPS_LINE.findall(text))
    try:
        width, height = int(found["pixelWidth"]), int(found["pixelHeight"])
    except (KeyError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height, found.get("hasAlpha") == "yes", found.get("format", "")


def human_size(size: int) -> str:
    for unit, scale in (("GB", 10**9), ("MB", 10**6), ("KB", 10**3)):
        if size >= scale:
            return f"{size / scale:.3g} {unit}"
    return f"{size} B"
