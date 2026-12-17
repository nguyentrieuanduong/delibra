"""Images for the file reader, Focus and Markdown (design 2026-11-24, image viewer).

Browser-native formats are served as they are; everything else is converted by macOS
sips or, on Linux, the libvips CLI inside the document converter's sandbox
(app.doc_convert.run_sips / run_vips). The server reads only signatures and the tools'
text output; it never decodes image data itself.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import functools
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tempfile
from typing import Literal, NamedTuple

from app import doc_convert, platform_support
from app.storage import StorageError, atomic_write_bytes, open_project_file, project_path_parts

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
# DOCTYPEs, in any order; then the root element must be <svg (Codex review round 2, S1).
# A DOCTYPE with an internal subset is refused: an entity there can hide "<svg>" (round 1, S2).
_SVG_PROLOG = re.compile(r"\A(?:\s+|<\?.*?\?>|<!--.*?-->|<!DOCTYPE[^>\[]*>)*", re.DOTALL | re.IGNORECASE)
_SVG_ROOT = re.compile(r"<svg[\s>/]")  # XML names are case-sensitive (review round 2)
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


def _ftyp_brands(head: bytes) -> list[bytes]:
    if head[4:8] != b"ftyp" or len(head) < 16:
        return []
    end = min(int.from_bytes(head[:4], "big"), len(head))
    return [head[8:12]] + [head[i:i + 4] for i in range(16, end - 3, 4)]


def _is_avif(head: bytes) -> bool:
    return any(brand in _AVIF_BRANDS for brand in _ftyp_brands(head))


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


# Ubuntu U4 (design D3/D4): the formats libvips converts on Linux, the loader each must get,
# and the signature checked on the staged snapshot before any process starts. The signature
# is an initial filter; the loader check after opening is a rejection.
LINUX_FORMATS: dict[str, tuple[str, str]] = {
    ".heic": ("heif", "heifload"), ".heif": ("heif", "heifload"), ".hif": ("heif", "heifload"),
    ".jxl": ("jxl", "jxlload"), ".tif": ("tiff", "tiffload"), ".tiff": ("tiff", "tiffload"),
    ".jp2": ("jp2", "jp2kload"), ".jpf": ("jp2", "jp2kload"), ".jpx": ("jp2", "jp2kload"),
    ".j2k": ("j2k", "jp2kload"), ".exr": ("exr", "openexrload"), ".pbm": ("pbm", "ppmload"),
}
# tiffload and heifload are trusted: VIPS_BLOCK_UNTRUSTED=1 keeps OpenSlide (priority 100)
# and ImageMagick away from these before opening. The other loaders are untrusted themselves.
BLOCK_UNTRUSTED_FAMILIES = frozenset({"tiff", "heif"})
_HEVC_BRANDS = frozenset({b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"hevm", b"hevs"})
_HEIF_GENERIC = frozenset({b"mif1", b"msf1"})
_SIGNATURES = {
    "jxl": (b"\xff\x0a", b"\0\0\0\x0cJXL \r\n\x87\n"),
    "tiff": (b"II*\0", b"MM\0*", b"II+\0", b"MM\0+"),
    "jp2": (b"\0\0\0\x0cjP  \r\n\x87\n",),
    "j2k": (b"\xff\x4f\xff\x51",),
    "exr": (b"\x76\x2f\x31\x01",),
}
_BANDS = {"b-w": (1, 2), "grey16": (1, 2), "srgb": (3, 4), "rgb16": (3, 4), "scrgb": (3, 4), "cmyk": (4, 5)}
_VIPS_REQUIRED = frozenset({"width", "height", "bands", "interpretation", "vips-loader"})
_VIPS_LINE = re.compile(
    r"^(width|height|bands|interpretation|vips-loader|heif-compression): (.*)$", re.MULTILINE)
_VIPS_NAME = re.compile(r"[a-z0-9_]{1,40}")
_VIPS_COUNT = re.compile(r"[0-9]{1,9}")  # int() alone would take "4_000", "+4000" and other digits


def _heif_hevc(head: bytes) -> bool:
    if head[4:8] != b"ftyp" or len(head) < 16:
        return False
    size = int.from_bytes(head[:4], "big")
    if size < 16 or size % 4 or size > len(head):
        return False
    major = head[8:12]
    compatible = {head[i:i + 4] for i in range(16, size, 4)}
    return major in _HEVC_BRANDS or (major in _HEIF_GENERIC and bool(compatible & _HEVC_BRANDS))


def linux_signature_ok(suffix: str, head: bytes) -> bool:
    entry = LINUX_FORMATS.get(suffix)
    if entry is None:
        return False
    family = entry[0]
    if family == "heif":
        return _heif_hevc(head)
    if family == "pbm":
        return head[:2] in (b"P1", b"P4") and head[2:3] in (b" ", b"\t", b"\n", b"\r")
    return head.startswith(_SIGNATURES[family])


class VipsHeader(NamedTuple):
    width: int
    height: int
    has_alpha: bool
    loader: str
    compression: str | None


def parse_vips_info(text: str) -> VipsHeader | None:
    """From `vipsheader -a`; None unless each field appears at most once, the required ones
    exist and are well formed, and bands fit the interpretation (metadata is untrusted)."""

    found: dict[str, str] = {}
    for key, value in _VIPS_LINE.findall(text):
        if key in found:
            return None
        found[key] = value.strip()
    if not _VIPS_REQUIRED <= set(found):
        return None
    if not all(_VIPS_COUNT.fullmatch(found[key]) for key in ("width", "height", "bands")):
        return None
    width, height, bands = int(found["width"]), int(found["height"]), int(found["bands"])
    allowed = _BANDS.get(found["interpretation"])
    compression = found.get("heif-compression")
    if (width <= 0 or height <= 0 or allowed is None or bands not in allowed
            or not _VIPS_NAME.fullmatch(found["vips-loader"])
            or (compression is not None and not _VIPS_NAME.fullmatch(compression))):
        return None
    return VipsHeader(width, height, bands == allowed[1], found["vips-loader"], compression)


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


_CACHE_NAME = re.compile(r"[0-9a-f]{64}\.(?:jpg|png|json)")
_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


class ImageCache:
    """Previews, full-size conversions and sips info, capped by total size; the least
    recently used entries go first. The file mtime is the use stamp."""

    def __init__(self, root: Path, cap: int) -> None:
        self.root = root
        self.cap = cap

    def _path(self, name: str) -> Path:
        if not _CACHE_NAME.fullmatch(name):
            raise ValueError(f"not an image cache name: {name!r}")
        return self.root / name

    def open(self, name: str) -> int | None:
        path = self._path(name)
        try:
            descriptor = os.open(path, _OPEN_FLAGS)
        except OSError:
            return None
        try:
            os.utime(path)
        except OSError:
            pass  # evicted meanwhile; the open descriptor still reads it
        return descriptor

    def read(self, name: str, limit: int) -> bytes | None:
        descriptor = self.open(name)
        if descriptor is None:
            return None
        try:
            return os.read(descriptor, limit)
        finally:
            os.close(descriptor)

    def put(self, name: str, data: bytes) -> bool:
        path = self._path(name)
        if len(data) > self.cap:
            return False
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self.root, 0o700)
            atomic_write_bytes(path, data)
        except (OSError, StorageError):  # atomic_write_bytes wraps OSError (review round 2, R2S-2)
            return False  # a full or read-only disk: the caller serves it uncached
        self.evict()
        return path.exists()

    def evict(self) -> None:
        entries: list[tuple[int, str, int]] = []
        try:
            scan = list(os.scandir(self.root))
        except FileNotFoundError:
            return
        for entry in scan:
            if not _CACHE_NAME.fullmatch(entry.name):
                continue  # an atomic write in progress
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            entries.append((info.st_mtime_ns, entry.name, info.st_size))
        total = sum(size for _stamp, _name, size in entries)
        for _stamp, name, size in sorted(entries):
            if total <= self.cap:
                break
            (self.root / name).unlink(missing_ok=True)
            total -= size

    def remove(self, name: str) -> None:
        try:
            self._path(name).unlink(missing_ok=True)
        except OSError:
            pass  # a read-only cache: the entry stays; the caller's refusal still stands


Variant = Literal["preview", "full"]
PREVIEW_EDGE = 4096
PREVIEW_TRIGGER_BYTES = 10_000_000
SVG_MAX_BYTES = 10_000_000
MAX_PIXELS = 200_000_000
CONVERT_SECONDS = 60
PREVIEW_QUALITY = 88
FULL_QUALITY = 92
LINUX_IMAGE_JOBS = 1  # U4-D7: raising it needs an integrated measurement first
DOCUMENTS_BUSY = "Waiting for a document conversion to finish."
CONVERTER_VERSIONS = {"sips": "sips-1", "vips": "vips-1"}
CONVERTED_MAX_BYTES = 256 * 1024**2
INFO_MAX_BYTES = 64 * 1024
SNIFF_BYTES = 4096
_LOCKS = 64
CHANGED = "This image changed while it was being shown. Reload to see it."
# A 541-byte HEVC HEIC (U4 Task 0): decoding it shows whether libheif's HEVC plugin is present.
PROBE_HEIC = Path(__file__).with_name("converter") / "probe.heic"
HEVC_MISSING = ("HEIC needs the HEVC decoder: sudo apt-get install --no-install-recommends "
                "libheif-plugin-libde265, then restart Delibra.")


def _probe_result(body: bytes) -> bool | None:
    """True: decoded; False: no decoder; None: an unexpected answer (tried again later).
    libvips 8.15.1 returns exit 0 and a zero mean without the HEVC plugin (Task 0)."""

    value = body.strip()
    if not re.fullmatch(rb"[0-9]+(?:\.[0-9]+)?", value):
        return None
    mean = float(value)
    if mean == 0:
        return False
    return True if 80 <= mean <= 90 else None


async def _in_thread(function, *args):
    """Run `function` in a worker thread; never return or raise before it has stopped, so
    nothing it uses (descriptor, folder, job slot) is released under it (Codex H2). A
    cancellation is re-raised once the thread is done."""

    # A plain executor future, not a Task: cancelling every task (asyncio.run's teardown)
    # cannot cancel it while the thread still runs (review B, nit).
    future = asyncio.get_running_loop().run_in_executor(None, functools.partial(function, *args))
    cancelled: asyncio.CancelledError | None = None
    while not future.done():
        try:
            await asyncio.wait({future})
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        if not future.cancelled():
            future.exception()  # retrieved: the request is cancelled anyway
        raise cancelled
    return future.result()


class ImageRefused(Exception):
    """The image cannot be shown; str(exc) is the sentence the user sees."""


class ImageWaiting(ImageRefused):
    """Linux: a document converts, so this image converts after it (U4 decision 2026-12-17).
    The route answers 503; the page loads the image again when the conversion ends."""


def _check_pixels(info: "ImageInfo") -> None:
    if (info.width or 0) * (info.height or 0) > MAX_PIXELS:
        raise ImageRefused(f"This image has more than {MAX_PIXELS // 1_000_000} megapixels.")


@dataclass(frozen=True)
class ImageInfo:
    label: str
    width: int | None
    height: int | None
    has_alpha: bool
    size: int
    converted: bool

    def caption(self) -> str:
        parts = [] if self.converted else [self.label]
        if self.width and self.height:
            parts.append(f"{self.width} × {self.height}")
        parts.append(human_size(self.size))
        if self.converted:
            parts.append(f"Converted from {self.label}")
        return " · ".join(parts)


@dataclass
class ServedImage:
    size: int
    media_type: str
    etag: str
    descriptor: int | None = None
    body: bytes | None = None

    def close(self) -> None:
        if self.descriptor is not None:
            os.close(self.descriptor)
            self.descriptor = None


@dataclass(frozen=True)
class _Source:
    descriptor: int
    kind: ImageKind
    fmt: str
    suffix: str
    size: int
    key: str


def _copy_descriptor(descriptor: int, destination: Path, size: int) -> None:
    with destination.open("xb") as target:
        offset = 0
        while offset < size:
            chunk = os.pread(descriptor, min(1024 * 1024, size - offset), offset)
            if not chunk:
                break
            target.write(chunk)
            offset += len(chunk)
    if offset != size:
        raise OSError("short copy: the file changed while it was staged")
    os.chmod(destination, 0o400)  # the checked snapshot is the one encoded (Codex B1/B2)


class ImageService:
    def __init__(
        self, *, cache_root: Path, scratch_root: Path, max_bytes: int, cache_bytes: int,
        sandbox: str = doc_convert.SANDBOX_EXEC, python: str = sys.executable,
        private_root: Path | None = None, backend: Literal["sips", "vips"] | None = None,
        slots: int | None = None, home: Path | None = None,
    ) -> None:
        self.cache = ImageCache(cache_root, cache_bytes)
        self.scratch_root = scratch_root
        self.max_bytes = max_bytes
        self.sandbox = sandbox
        self.python = python
        self.private_root = private_root or Path.home()
        linux = platform_support.current_system().startswith("linux")
        self.backend = backend or ("vips" if linux else "sips")
        self.home = home
        default_slots = LINUX_IMAGE_JOBS if self.backend == "vips" else 2
        self._slots = asyncio.Semaphore(default_slots if slots is None else slots)
        self._locks = [asyncio.Lock() for _ in range(_LOCKS)]
        self._hevc: bool | None = None  # the HEVC probe's answer, kept until restart
        self._hevc_lock = asyncio.Lock()
        # Set at startup to the download manager's `converting`: while it is true a Linux
        # encode is answered ImageWaiting and the page loads the image again afterwards.
        # Ten back-to-back passes of large images made a concurrent Docling conversion time
        # out (U4 decision 2026-12-17, spike/FINDINGS.md); macOS is unchanged.
        self.documents_busy: Callable[[], bool] | None = None

    def _can_convert(self) -> bool:
        return Path(self.sandbox).is_file()

    def _converts(self, source: _Source) -> bool:
        if source.kind == "svg":
            return False
        if self.backend == "sips":
            return self._can_convert()
        # Linux: only the verified formats; browser formats never start a process (U4).
        return (source.kind == "converted" and source.suffix in LINUX_FORMATS
                and platform_support.image_conversion_ready())

    def _cannot_convert(self, source: _Source, label: str) -> str:
        if (self.backend == "vips" and source.suffix in LINUX_FORMATS
                and platform_support.image_host_ready() and not platform_support.vips_present()):
            return platform_support.LIBVIPS_MISSING.format(label=label)
        return f"Converting {label} needs macOS."

    def _memory_limit(self) -> int:
        from app.config import read_converter_memory_limit_bytes
        return read_converter_memory_limit_bytes(self.home) if self.home else doc_convert.MEMORY_LIMIT_BYTES

    async def _require_hevc(self, work: Path) -> None:
        """Decode a tiny HEIC in the same sandbox: a header reads without a decoder (Codex H2).
        Success and a confirmed absence are kept until restart; other failures are reported
        with their own reason and tried again next time (rev-2 M1)."""

        async with self._hevc_lock:
            if self._hevc is None:
                staged = work / "probe.heic"
                try:
                    await _in_thread(shutil.copyfile, PROBE_HEIC, staged)
                except OSError as exc:  # no path in the sentence; tried again next time (review Q1)
                    raise ImageRefused(
                        "This image cannot be displayed (the HEVC check could not be prepared).") from exc
                out = await doc_convert.run_vips(
                    staged, "vips-probe", python=self.python, scratch_root=work / "probe-scratch",
                    private_root=self.private_root, output_name="avg.txt", max_bytes=64,
                    limit=CONVERT_SECONDS, memory_limit=self._memory_limit(), block_untrusted=True)
                if out.body is not None:
                    self._hevc = _probe_result(out.body)
                elif out.exit_code is not None and out.exit_code > 0:
                    # vips itself ran and refused the file; a failed launch never counts (review B2)
                    self._hevc = False
                if self._hevc is None:
                    raise ImageRefused(
                        f"This image cannot be displayed ({out.reason or 'the HEVC check gave no result'}).")
            if not self._hevc:
                raise ImageRefused(HEVC_MISSING)

    def _refuse_while_documents_convert(self) -> None:
        """Linux: no encode starts while a document converts. Answered at once, never held
        (an open request blocks one of the browser's few connections; review F1, F3)."""

        if self.backend == "vips" and self.documents_busy is not None and self.documents_busy():
            raise ImageWaiting(DOCUMENTS_BUSY)

    def _lock(self, name: str) -> asyncio.Lock:
        return self._locks[int(sha256(name.encode()).hexdigest()[:4], 16) % _LOCKS]

    def _open(self, project_id: str, root: Path, path: str) -> _Source:
        kind = image_kind(path)
        if kind is None:
            raise ImageRefused("This file type cannot be displayed.")
        descriptor = open_project_file(root, path)
        try:
            info = os.fstat(descriptor)
            limit = SVG_MAX_BYTES if kind == "svg" else self.max_bytes
            if info.st_size > limit:
                raise ImageRefused(f"This image is larger than {human_size(limit)}.")
            head = os.pread(descriptor, SNIFF_BYTES, 0)
            suffix = PurePosixPath(path).suffix.casefold()
            if kind == "native":
                fmt = NATIVE_SUFFIXES[suffix]
                if sniff(head) != fmt:
                    raise ImageRefused(f"This file is not a valid {LABELS[fmt]} image.")
            elif kind == "svg":
                fmt = "svg"
                if not looks_like_svg(head):
                    raise ImageRefused("This file is not a valid SVG image.")
            else:
                fmt = suffix.lstrip(".")
            # One key per file, however the path is spelled ("./a.png", "a.png/"; round 1, S1).
            canonical = "/".join(project_path_parts(path))
            key = sha256("\0".join((
                project_id, canonical, str(info.st_dev), str(info.st_ino), str(info.st_size),
                str(info.st_mtime_ns), CONVERTER_VERSIONS[self.backend],
            )).encode()).hexdigest()
            return _Source(descriptor, kind, fmt, suffix, info.st_size, key)
        except BaseException:
            os.close(descriptor)
            raise

    @contextmanager
    def _work(self):
        self.scratch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="image-", dir=self.scratch_root)).resolve()
        try:
            yield work
        finally:
            shutil.rmtree(work, ignore_errors=True)

    async def _stage(self, source: _Source, work: Path) -> Path:
        staged = work / f"source{source.suffix}"  # sips may use the suffix as a hint
        try:
            await _in_thread(_copy_descriptor, source.descriptor, staged, source.size)
        except OSError as exc:  # the sentence the user sees carries no path
            raise ImageRefused(
                "This image cannot be displayed (the file could not be staged for conversion)."
            ) from exc
        return staged

    async def _run(self, staged: Path, kind: str, args: tuple[str, ...], output_name: str,
                   max_bytes: int, work: Path, *, block_untrusted: bool = False) -> bytes:
        common = dict(args=args, python=self.python, scratch_root=work / "scratch",
                      private_root=self.private_root, output_name=output_name,
                      max_bytes=max_bytes + 1, limit=CONVERT_SECONDS)
        if self.backend == "sips":
            body, reason = await doc_convert.run_sips(staged, kind, sandbox=self.sandbox, **common)
        else:
            out = await doc_convert.run_vips(
                staged, kind, memory_limit=self._memory_limit(), block_untrusted=block_untrusted, **common)
            body, reason = out.body, out.reason
        if body is None:
            raise ImageRefused(f"This image cannot be displayed ({reason}).")
        if len(body) > max_bytes:
            raise ImageRefused("This image cannot be displayed (the converted image is too large).")
        return body

    async def _inspect(self, source: _Source, work: Path) -> tuple[Path, ImageInfo]:
        """Stage once, then check and read the header from that copy only (Codex B1/B2)."""

        label = LABELS.get(source.fmt, source.fmt.upper())
        staged = await self._stage(source, work)
        if self.backend == "vips":
            family, loader = LINUX_FORMATS[source.suffix]
            with staged.open("rb") as handle:
                head = handle.read(SNIFF_BYTES)
            if not linux_signature_ok(source.suffix, head):  # before any process (U4-D4)
                raise ImageRefused(f"This file is not a valid {label} image.")
            if family == "heif":
                await self._require_hevc(work)
            text = await self._run(staged, "vips-info", (), "info.txt", INFO_MAX_BYTES, work,
                                   block_untrusted=family in BLOCK_UNTRUSTED_FAMILIES)
            header = parse_vips_info(text.decode("utf-8", errors="replace"))
            if (header is None or header.loader != loader
                    or (family == "heif" and header.compression != "hevc")):
                raise ImageRefused(f"This file is not a valid {label} image.")
            width, height, alpha = header.width, header.height, header.has_alpha
        else:
            text = await self._run(staged, "sips-info", (), "info.txt", INFO_MAX_BYTES, work)
            parsed = parse_sips_info(text.decode("utf-8", errors="replace"))
            if parsed is None:
                raise ImageRefused("This image cannot be displayed (macOS cannot read it).")
            width, height, alpha, _fmt = parsed
        # The pixel limit is checked by the callers: _info after caching (so an over-limit image
        # is refused from cache, as before U4), _converted before encoding (review B1).
        return staged, ImageInfo(label, width, height, alpha, source.size, source.kind == "converted")

    async def _encode(self, staged: Path, info: ImageInfo, variant: Variant, ext: str, fmt: str,
                      work: Path, suffix: str) -> bytes:
        if self.backend == "vips":
            options = "" if ext == "png" else (
                f"[Q={PREVIEW_QUALITY}]" if variant == "preview" else f"[Q={FULL_QUALITY}]")
            kind = ("vips-thumb" if variant == "preview"
                    and max(info.width or 0, info.height or 0) > PREVIEW_EDGE else "vips")
            return await self._run(staged, kind, (options,), f"out.{ext}", CONVERTED_MAX_BYTES, work,
                                   block_untrusted=LINUX_FORMATS[suffix][0] in BLOCK_UNTRUSTED_FAMILIES)
        args: tuple[str, ...] = ("-s", "format", fmt)
        if fmt == "jpeg":
            quality = PREVIEW_QUALITY if variant == "preview" else FULL_QUALITY
            args += ("-s", "formatOptions", str(quality))
        if variant == "preview" and max(info.width or 0, info.height or 0) > PREVIEW_EDGE:
            args = ("-Z", str(PREVIEW_EDGE), *args)  # sips -Z also upscales: only shrink
        return await self._run(staged, "sips", args, f"out.{ext}", CONVERTED_MAX_BYTES, work)

    async def _info(self, source: _Source) -> ImageInfo:
        label = LABELS.get(source.fmt, source.fmt.upper())
        converted = source.kind == "converted"
        if not self._converts(source):
            if converted:
                raise ImageRefused(self._cannot_convert(source, label))
            return ImageInfo(label, None, None, False, source.size, False)
        name = f"{source.key}.json"
        async with self._lock(name):
            cached = self.cache.read(name, INFO_MAX_BYTES)
            if cached is not None:
                try:
                    info = ImageInfo(**json.loads(cached))
                except (ValueError, TypeError):
                    info = None
            else:
                info = None
            if info is None:
                async with self._slots:
                    with self._work() as work:
                        _staged, info = await self._inspect(source, work)
                self.cache.put(name, json.dumps(asdict(info)).encode())
        _check_pixels(info)
        return info

    def _needs_preview(self, source: _Source, info: ImageInfo) -> bool:
        edge = max(info.width or 0, info.height or 0)
        return self._converts(source) and (info.size > PREVIEW_TRIGGER_BYTES or edge > PREVIEW_EDGE)

    async def info(self, project_id: str, root: Path, path: str) -> ImageInfo:
        source = self._open(project_id, root, path)
        try:
            return await self._info(source)
        finally:
            os.close(source.descriptor)

    async def serve(self, project_id: str, root: Path, path: str, variant: Variant) -> ServedImage:
        source = self._open(project_id, root, path)
        handed_over = False
        try:
            info = await self._info(source)
            original = source.kind == "svg" or (
                source.kind == "native" and (variant == "full" or not self._needs_preview(source, info))
            )
            if original:
                handed_over = True
                return ServedImage(source.size, MEDIA_TYPES[source.fmt], f'"{source.key}-original"',
                                   descriptor=source.descriptor)
            return await self._converted(source, info, variant)
        finally:
            if not handed_over:
                os.close(source.descriptor)

    async def _converted(self, source: _Source, info: ImageInfo, variant: Variant) -> ServedImage:
        ext, fmt = ("png", "png") if info.has_alpha else ("jpg", "jpeg")
        name = f"{sha256(f'{source.key}:{variant}'.encode()).hexdigest()}.{ext}"
        media = MEDIA_TYPES[fmt]
        async with self._lock(name):
            descriptor = self.cache.open(name)
            if descriptor is None:
                self._refuse_while_documents_convert()
                # One snapshot per conversion: dimensions, pixel limit and alpha are checked
                # again on the copy that is encoded, even when cached info exists (Codex B2).
                async with self._slots:
                    self._refuse_while_documents_convert()  # it may have started meanwhile (review F2)
                    with self._work() as work:
                        staged, fresh = await self._inspect(source, work)
                        if (fresh.width, fresh.height, fresh.has_alpha) != (info.width, info.height, info.has_alpha):
                            self.cache.remove(f"{source.key}.json")
                            raise ImageRefused(CHANGED)
                        _check_pixels(fresh)  # on the snapshot that is encoded (Codex B2)
                        body = await self._encode(staged, info, variant, ext, fmt, work, source.suffix)
                if self.cache.put(name, body):
                    descriptor = self.cache.open(name)
                if descriptor is None:  # bigger than the whole cache, or evicted at once
                    return ServedImage(len(body), media, f'"{name}"', body=body)
        return ServedImage(os.fstat(descriptor).st_size, media, f'"{name}"', descriptor=descriptor)
