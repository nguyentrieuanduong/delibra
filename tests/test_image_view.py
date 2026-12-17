from __future__ import annotations

import io
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from app import image_view
from app.storage import ProjectFileSecurityError, open_project_file
from tests.platform_marks import MAC, VIPS, converter_not_qualified, real_vips

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 24
AVIF_MIF1 = (24).to_bytes(4, "big") + b"ftypmif1" + b"\0\0\0\0" + b"mif1avif"


@pytest.mark.parametrize(("name", "kind"), [
    ("a.PNG", "native"), ("b.jpeg", "native"), ("c.svg", "svg"), ("d.HEIC", "converted"),
    ("e.arw", "converted"), ("f.dng", "converted"), ("g.txt", None), ("noext", None),
])
def test_image_kind_follows_the_suffix(name, kind) -> None:
    assert image_view.image_kind(name) == kind


@pytest.mark.parametrize(("head", "found"), [
    (PNG, "png"), (b"\xff\xd8\xff\xe0", "jpeg"), (b"GIF89a", "gif"),
    (b"RIFF\0\0\0\0WEBP", "webp"), (AVIF_MIF1, "avif"), (b"BM\0\0", "bmp"),
    (b"\0\0\1\0\1\0", "ico"), (b"<html>", None), (b"", None),
])
def test_sniff_reads_the_signature(head, found) -> None:
    assert image_view.sniff(head) == found


@pytest.mark.parametrize("head", [
    b'\xef\xbb\xbf<?xml version="1.0"?>\n<svg xmlns="x">',
    b'<!-- made by matplotlib -->\n<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "x">\n<svg>',
    b"  \n<svg width='1'/>",
])
def test_svg_detection_accepts_an_svg_root(head) -> None:
    assert image_view.looks_like_svg(head)


@pytest.mark.parametrize("head", [
    b"<html><body>no</body></html>",
    b"<html><svg></svg></html>",              # nested <svg> is not a root (Codex review round 2, S1)
    b"text before <svg>",
    b"<svgfoo>",
    # A DOCTYPE internal subset can hide "<svg>" inside an entity (review round 1, S2).
    b'<!DOCTYPE x [ <!ENTITY a "]><svg>"> ]><html xmlns="http://www.w3.org/1999/xhtml"></html>',
    b"<!DOCTYPE svg [ ]><svg>",
    b"  \n<SVG width='1'/>",  # XML names are case-sensitive: not an SVG root (review round 2)
])
def test_svg_detection_refuses_other_roots(head) -> None:
    assert not image_view.looks_like_svg(head)


def test_parse_sips_info_reads_indented_lines_only() -> None:
    text = "/x/pixelWidth: 1\n  pixelWidth: 9504\n  pixelHeight: 6336\n  hasAlpha: no\n  format: heic\n"
    assert image_view.parse_sips_info(text) == (9504, 6336, False, "heic")
    assert image_view.parse_sips_info("Warning: not a valid file - skipping\n") is None


def test_human_size() -> None:
    assert image_view.human_size(150_000_000) == "150 MB"
    assert image_view.human_size(2_998_996) == "3 MB"
    assert image_view.human_size(1_234_567) == "1.23 MB"
    assert image_view.human_size(512) == "512 B"


def test_open_project_file_refuses_symlinks_and_traversal(tmp_path: Path) -> None:
    (tmp_path / "a.png").write_bytes(PNG)
    (tmp_path / "link.png").symlink_to(tmp_path / "a.png")
    descriptor = open_project_file(tmp_path, "a.png")
    try:
        assert os.pread(descriptor, 8, 0) == PNG[:8]
    finally:
        os.close(descriptor)
    for bad in ("link.png", "../a.png", "/etc/passwd"):
        with pytest.raises(ProjectFileSecurityError):
            open_project_file(tmp_path, bad)


def test_parsers_survive_generated_input() -> None:
    """Seeded fuzz (TDD rule 3): valid sips output parses; any bytes give a typed answer."""

    import random

    rng = random.Random(20261124)
    alphabet = b"<>?!-[]svgSVG \n\t:\x89PNGRIFFWEBPftypavifBM\xff\xd8\x00\x01xml"
    for _ in range(2000):
        head = bytes(rng.choice(alphabet) for _ in range(rng.randint(0, 64)))
        assert image_view.sniff(head) in (None, *image_view.NATIVE_SUFFIXES.values())
        assert isinstance(image_view.looks_like_svg(head), bool)
        text = head.decode("latin-1")
        parsed = image_view.parse_sips_info(text)
        assert parsed is None or (parsed[0] > 0 and parsed[1] > 0)
        width, height = rng.randint(1, 50_000), rng.randint(1, 50_000)
        alpha = rng.choice(("yes", "no"))
        lines = [f"  pixelWidth: {width}", f"  pixelHeight: {height}", f"  hasAlpha: {alpha}", "  format: tiff"]
        rng.shuffle(lines)
        # The alphabet cannot spell a sips key, so the noise never adds or changes a value.
        sample = f"/{text}/x\n{text}\n" + "\n".join(lines) + "\n"
        assert image_view.parse_sips_info(sample) == (width, height, alpha == "yes", "tiff")
        vips = image_view.parse_vips_info(text)
        assert vips is None or (vips.width > 0 and vips.height > 0)
        assert isinstance(image_view.linux_signature_ok(".heic", head), bool)
        assert isinstance(image_view.linux_signature_ok(".pbm", head), bool)


def _ftyp(major: bytes, *compatible: bytes) -> bytes:
    size = 16 + 4 * len(compatible)
    return size.to_bytes(4, "big") + b"ftyp" + major + b"\0\0\0\0" + b"".join(compatible)


HEIC_HEAD = _ftyp(b"heic", b"mif1", b"heic")
IPHONE_HEAD = _ftyp(b"heic", b"mif1", b"MiHE", b"MiPr", b"miaf", b"MiHB", b"heic")  # 40-byte box


@pytest.mark.parametrize(("suffix", "head", "ok"), [
    (".heic", HEIC_HEAD, True), (".heic", IPHONE_HEAD, True), (".heif", HEIC_HEAD, True),
    (".hif", _ftyp(b"mif1", b"mif1", b"hevc"), True),
    (".heic", AVIF_MIF1, False),
    (".heic", _ftyp(b"mif1", b"mif1", b"avif"), False),
    (".heic", _ftyp(b"avif", b"heic"), False),
    (".heic", (13).to_bytes(4, "big") + b"ftypheic\0\0\0\0", False),
    (".heic", (400).to_bytes(4, "big") + b"ftypheic\0\0\0\0", False),
    (".heics", HEIC_HEAD, False), (".avci", HEIC_HEAD, False),
    (".jxl", b"\xff\x0a" + b"\0" * 8, True), (".jxl", b"\0\0\0\x0cJXL \r\n\x87\n", True),
    (".tiff", b"II*\0", True), (".tif", b"MM\0*", True), (".tiff", b"II+\0", True),
    (".tiff", b"<svg>", False),
    (".jp2", b"\0\0\0\x0cjP  \r\n\x87\n", True), (".jpx", b"\0\0\0\x0cjP  \r\n\x87\n", True),
    (".j2k", b"\xff\x4f\xff\x51", True), (".jp2", b"\xff\x4f\xff\x51", False),
    (".exr", b"\x76\x2f\x31\x01", True), (".exr", b"%PDF-1.7", False),
    (".pbm", b"P4\n16 16\n", True), (".pbm", b"P1 2 2", True), (".pbm", b"P6\n1 1\n255\n", False),
    (".psd", b"8BPS", False),
])
def test_linux_signatures(suffix, head, ok) -> None:
    assert image_view.linux_signature_ok(suffix, head) is ok


VIPS_TEXT = ("/s/source.heic: 4000x3000 uchar, 3 bands, srgb, heifload\n"
             "width: 4000\nheight: 3000\nbands: 3\nformat: uchar\ninterpretation: srgb\n"
             "vips-loader: heifload\nheif-compression: hevc\n"
             "exif-ifd0-Make: Apple (Apple, ASCII, 6 components, 6 bytes)\n")


@pytest.mark.parametrize(("interpretation", "bands", "alpha"), [
    ("srgb", 3, False), ("srgb", 4, True), ("scrgb", 4, True), ("rgb16", 3, False),
    ("b-w", 1, False), ("b-w", 2, True), ("grey16", 2, True), ("cmyk", 4, False), ("cmyk", 5, True),
])
def test_parse_vips_info_alpha_by_interpretation(interpretation, bands, alpha) -> None:
    text = VIPS_TEXT.replace("bands: 3", f"bands: {bands}").replace(
        "interpretation: srgb", f"interpretation: {interpretation}")
    assert image_view.parse_vips_info(text) == image_view.VipsHeader(4000, 3000, alpha, "heifload", "hevc")


@pytest.mark.parametrize("bad", [
    VIPS_TEXT.replace("vips-loader: heifload\n", ""),
    VIPS_TEXT.replace("width: 4000\n", "width: 4000\nwidth: 2\n"),
    VIPS_TEXT.replace("heif-compression: hevc\n", "heif-compression: hevc\nheif-compression: av1\n"),
    VIPS_TEXT.replace("width: 4000", "width: 0"),
    VIPS_TEXT.replace("width: 4000", "width: x"),
    VIPS_TEXT.replace("width: 4000", "width: 4_000"),          # int() would accept these
    VIPS_TEXT.replace("width: 4000", "width: +4000"),
    VIPS_TEXT.replace("bands: 3", "bands: \u0663"),
    VIPS_TEXT.replace("interpretation: srgb", "interpretation: "),
    VIPS_TEXT.replace("interpretation: srgb", "interpretation: lab"),
    VIPS_TEXT.replace("bands: 3", "bands: 5"),
    VIPS_TEXT.replace("vips-loader: heifload", "vips-loader: ../x"),
])
def test_parse_vips_info_refuses_malformed_or_ambiguous_headers(bad) -> None:
    assert image_view.parse_vips_info(bad) is None


def _name(n: int, ext: str = "jpg") -> str:
    return f"{n:064x}.{ext}"


def test_cache_evicts_least_recently_used_down_to_the_cap(tmp_path: Path) -> None:
    cache = image_view.ImageCache(tmp_path / "c", cap=350)
    for n in range(3):  # 300 bytes: all three fit
        assert cache.put(_name(n), b"x" * 100)
        os.utime(tmp_path / "c" / _name(n), ns=(n * 10**9, n * 10**9))
    # Reading 0 refreshes it, so 1 becomes the least recently used.
    descriptor = cache.open(_name(0))
    assert descriptor is not None
    os.close(descriptor)
    cache.put(_name(3), b"y" * 100)  # 400 > 350: exactly one entry (1) goes
    left = sorted(p.name for p in (tmp_path / "c").iterdir())
    assert left == sorted([_name(0), _name(2), _name(3)])


def test_cache_refuses_entries_bigger_than_the_cap_and_bad_names(tmp_path: Path) -> None:
    cache = image_view.ImageCache(tmp_path / "c", cap=10)
    assert cache.put(_name(1), b"z" * 11) is False
    assert cache.open(_name(1)) is None
    with pytest.raises(ValueError):
        cache.put("../escape.jpg", b"1")


def test_cache_files_are_private(tmp_path: Path) -> None:
    cache = image_view.ImageCache(tmp_path / "c", cap=100)
    cache.put(_name(5, "json"), b"{}")
    assert (tmp_path / "c").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "c" / _name(5, "json")).stat().st_mode & 0o777 == 0o600
    assert cache.read(_name(5, "json"), 10) == b"{}"


def _service(tmp_path: Path, **kw) -> image_view.ImageService:
    return image_view.ImageService(
        cache_root=tmp_path / "cache", scratch_root=tmp_path / "scratch",
        max_bytes=kw.pop("max_bytes", 150_000_000), cache_bytes=kw.pop("cache_bytes", 10**9), **kw,
    )


def _project(tmp_path: Path, name: str = "a.tiff", head: bytes = b"II*\0") -> Path:
    """A project folder with one image file: its signature, then filler."""

    root = tmp_path / "p"
    root.mkdir(exist_ok=True)
    (root / name).write_bytes(head + b"0" * 64)
    return root


def _image(path: Path, size=(64, 32), mode="RGB", fmt=None) -> Path:
    from PIL import Image
    Image.new(mode, size, (10, 20, 30, 128) if mode == "RGBA" else (10, 20, 30)).save(path, format=fmt)
    return path


def _body(served: image_view.ServedImage) -> bytes:
    try:
        if served.body is not None:
            return served.body
        return os.pread(served.descriptor, served.size, 0)
    finally:
        served.close()


@pytest.mark.asyncio
async def test_refusals(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    (root / "fake.png").write_bytes(b"\xff\xd8\xff" + b"0" * 10)
    (root / "big.png").write_bytes(PNG + b"0" * 200)
    (root / "notes.txt").write_text("x")
    service = _service(tmp_path, max_bytes=100)
    for path, sentence in (
        ("fake.png", "This file is not a valid PNG image."),
        ("big.png", "This image is larger than 100 B."),
        ("notes.txt", "This file type cannot be displayed."),
    ):
        with pytest.raises(image_view.ImageRefused, match=re.escape(sentence)):
            await service.info("p" * 32, root, path)


@pytest.mark.asyncio
async def test_without_sandbox_native_is_served_as_is_and_converted_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    _image(root / "a.png")
    _image(root / "b.tiff", fmt="TIFF")
    service = _service(tmp_path, sandbox=str(tmp_path / "none"))
    info = await service.info("p" * 32, root, "a.png")
    assert (info.label, info.width, info.converted) == ("PNG", None, False)
    assert _body(await service.serve("p" * 32, root, "a.png", "preview")).startswith(b"\x89PNG")
    with pytest.raises(image_view.ImageRefused, match="Converting TIFF needs macOS."):
        await service.info("p" * 32, root, "b.tiff")


@MAC
@pytest.mark.asyncio
async def test_a_small_native_image_is_served_as_is_with_its_size(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    original = _image(root / "a.png", (64, 32)).read_bytes()
    service = _service(tmp_path)
    info = await service.info("p" * 32, root, "a.png")
    assert info.caption() == "PNG · 64 × 32 · " + image_view.human_size(len(original))
    assert _body(await service.serve("p" * 32, root, "a.png", "preview")) == original


@MAC
@pytest.mark.xdist_group("sips-temp")  # sips writes in the shared Darwin temp folder
@pytest.mark.asyncio
async def test_a_wide_native_image_gets_a_4096_preview_and_full_is_the_original(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    original = _image(root / "wide.png", (5000, 20)).read_bytes()
    service = _service(tmp_path)
    preview = _body(await service.serve("p" * 32, root, "wide.png", "preview"))
    assert preview.startswith(b"\xff\xd8\xff")
    (tmp_path / "check.jpg").write_bytes(preview)
    assert "pixelWidth: 4096" in subprocess.run(
        ["/usr/bin/sips", "-g", "pixelWidth", str(tmp_path / "check.jpg")], capture_output=True, text=True
    ).stdout
    assert _body(await service.serve("p" * 32, root, "wide.png", "full")) == original


@MAC
@pytest.mark.xdist_group("sips-temp")  # sips writes in the shared Darwin temp folder
@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "fmt", "label"), [
    ("a.heic", "heic", "HEIC"), ("a.tiff", "tiff", "TIFF"), ("a.psd", "psd", "PSD"), ("a.jp2", "jp2", "JP2"),
])
async def test_converted_formats_show_a_preview(tmp_path: Path, name, fmt, label) -> None:
    root = tmp_path / "p"
    root.mkdir()
    source = _image(tmp_path / "src.png", (300, 200))
    subprocess.run(["/usr/bin/sips", "-s", "format", fmt, str(source), "--out", str(root / name)],
                   check=True, capture_output=True)
    service = _service(tmp_path)
    info = await service.info("p" * 32, root, name)
    assert info.converted and info.caption().endswith(f"Converted from {label}")
    assert (info.width, info.height) == (300, 200)
    preview = _body(await service.serve("p" * 32, root, name, "preview"))
    assert preview[:3] == b"\xff\xd8\xff"
    # sips -Z also upscales: a small image's preview keeps its size (review round 1, A2).
    (tmp_path / "preview.jpg").write_bytes(preview)
    shown = subprocess.run(["/usr/bin/sips", "-g", "pixelWidth", "-g", "pixelHeight", str(tmp_path / "preview.jpg")],
                           capture_output=True, text=True).stdout
    assert "pixelWidth: 300" in shown and "pixelHeight: 200" in shown
    assert _body(await service.serve("p" * 32, root, name, "full"))[:3] == b"\xff\xd8\xff"


@MAC
@pytest.mark.xdist_group("sips-temp")  # sips writes in the shared Darwin temp folder
@pytest.mark.asyncio
async def test_alpha_converts_to_png_and_cache_is_reused(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    source = _image(tmp_path / "src.png", (40, 40), mode="RGBA")
    subprocess.run(["/usr/bin/sips", "-s", "format", "tiff", str(source), "--out", str(root / "a.tiff")],
                   check=True, capture_output=True)
    service = _service(tmp_path)
    assert _body(await service.serve("p" * 32, root, "a.tiff", "preview")).startswith(b"\x89PNG")
    cached = sorted(p.name.rsplit(".", 1)[1] for p in (tmp_path / "cache").iterdir())
    assert cached == ["json", "png"]
    service.sandbox = str(tmp_path / "none")  # a cache hit must not need sips again
    service._can_convert = lambda: True
    assert _body(await service.serve("p" * 32, root, "a.tiff", "preview")).startswith(b"\x89PNG")


@MAC
@pytest.mark.asyncio
async def test_more_than_the_pixel_limit_is_refused(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "p"
    root.mkdir()
    _image(root / "a.png", (100, 100))
    monkeypatch.setattr(image_view, "MAX_PIXELS", 9_999)
    with pytest.raises(image_view.ImageRefused, match="more than 0 megapixels"):
        await _service(tmp_path).info("p" * 32, root, "a.png")


@pytest.mark.asyncio
async def test_an_svg_must_have_an_svg_root_and_is_served_as_is(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    (root / "ok.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"><script>x</script></svg>')
    (root / "bad.svg").write_text("<html></html>")
    service = _service(tmp_path)
    served = await service.serve("p" * 32, root, "ok.svg", "preview")
    assert served.media_type == "image/svg+xml" and b"<script>" in _body(served)
    with pytest.raises(image_view.ImageRefused, match="not a valid SVG image"):
        await service.info("p" * 32, root, "bad.svg")


JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 60


def _fake_sips(peak: list[int] | None = None, delay: float = 0.0):
    """Stands in for doc_convert.run_sips: sips -g text for info, JPEG bytes otherwise."""

    import asyncio
    running = [0]

    async def run_sips(staged, kind, **_kw):
        running[0] += 1
        if peak is not None:
            peak[0] = max(peak[0], running[0])
        try:
            await asyncio.sleep(delay)
            if kind == "sips-info":
                return b"x\n  pixelWidth: 30\n  pixelHeight: 20\n  hasAlpha: no\n", None
            return JPEG, None
        finally:
            running[0] -= 1
    return run_sips


def _converting_service(tmp_path: Path, monkeypatch, run_sips, **kw) -> image_view.ImageService:
    import sys
    monkeypatch.setattr(image_view.doc_convert, "run_sips", run_sips)
    return _service(tmp_path, sandbox=sys.executable, **kw)  # any existing file: conversions allowed


@pytest.mark.asyncio
async def test_at_most_two_conversions_run_at_once(tmp_path: Path, monkeypatch) -> None:
    """Review round 1 (A4): five images opened together still run sips two at a time."""

    import asyncio
    root = tmp_path / "p"
    root.mkdir()
    for n in range(5):
        (root / f"{n}.tiff").write_bytes(b"II*\0" + bytes([n]) * 64)
    peak = [0]
    service = _converting_service(tmp_path, monkeypatch, _fake_sips(peak, delay=0.05))
    served = await asyncio.gather(*(service.serve("p" * 32, root, f"{n}.tiff", "preview") for n in range(5)))
    assert [_body(item) for item in served] == [JPEG] * 5
    assert peak[0] == 2


@pytest.mark.asyncio
async def test_a_failed_copy_is_refused_without_paths(tmp_path: Path, monkeypatch) -> None:
    """Review round 1 (A5): an OSError while staging becomes the user's sentence, no path in it."""

    root = _project(tmp_path)

    def broken(_descriptor, destination, _size):
        raise OSError(28, "No space left on device", str(destination))

    monkeypatch.setattr(image_view, "_copy_descriptor", broken)
    service = _converting_service(tmp_path, monkeypatch, _fake_sips())
    with pytest.raises(image_view.ImageRefused) as refused:
        await service.serve("p" * 32, root, "a.tiff", "preview")
    assert str(refused.value) == "This image cannot be displayed (the file could not be staged for conversion)."
    assert not list((tmp_path / "scratch").iterdir())


def full_disk_for_storage(monkeypatch) -> None:
    """os.write fails with ENOSPC, but only when app.storage calls it: app.storage.os is the
    process-wide os module, and pytest and logging write too."""

    import errno
    import sys
    from app import storage
    real = storage.os.write

    def write(descriptor, data):
        if sys._getframe(1).f_globals.get("__name__") == "app.storage":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(descriptor, data)

    monkeypatch.setattr(storage.os, "write", write)


@pytest.mark.asyncio
async def test_a_cache_that_cannot_write_still_serves_the_conversion(tmp_path: Path, monkeypatch) -> None:
    """Review rounds 1–2 (A5, R2S-2): a full disk means "not cached", never a failed view.
    atomic_write_bytes turns the OSError into a StorageError; both must be caught."""

    root = _project(tmp_path)
    service = _converting_service(tmp_path, monkeypatch, _fake_sips())
    full_disk_for_storage(monkeypatch)
    assert service.cache.put(_name(9), b"x") is False
    info = await service.info("p" * 32, root, "a.tiff")
    assert (info.width, info.height) == (30, 20)
    served = await service.serve("p" * 32, root, "a.tiff", "preview")
    assert served.descriptor is None and _body(served) == JPEG
    assert not [p.name for p in (tmp_path / "cache").iterdir() if not p.name.startswith(".")]



@pytest.mark.asyncio
async def test_spellings_of_one_path_share_one_cache_entry(tmp_path: Path, monkeypatch) -> None:
    """Review round 1 (S1): "./a.tiff", "././a.tiff" and "a.tiff/" are the same file, so
    they share one key (one conversion, one cache entry, one ETag). A cold serve reads the
    header twice: the caption's snapshot, then the conversion's own (Codex B2)."""

    root = _project(tmp_path)
    calls: list[str] = []
    fake = _fake_sips()

    async def counting(staged, kind, **kw):
        calls.append(kind)
        return await fake(staged, kind, **kw)

    service = _converting_service(tmp_path, monkeypatch, counting)
    etags = set()
    for spelling in ("a.tiff", "./a.tiff", "././a.tiff", "a.tiff/"):
        served = await service.serve("p" * 32, root, spelling, "preview")
        etags.add(served.etag)
        assert _body(served) == JPEG
    assert calls == ["sips-info", "sips-info", "sips"] and len(etags) == 1
    assert len(list((tmp_path / "cache").iterdir())) == 2


@pytest.mark.asyncio
async def test_linux_without_image_capability_keeps_todays_behaviour(tmp_path, monkeypatch) -> None:
    root = tmp_path / "p"
    root.mkdir()
    _image(root / "a.png")
    (root / "b.heic").write_bytes(HEIC_HEAD + b"\x00" * 64)
    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    converter_not_qualified(monkeypatch)
    service = _service(tmp_path)
    assert _body(await service.serve("p" * 32, root, "a.png", "preview")).startswith(b"\x89PNG")
    with pytest.raises(image_view.ImageRefused, match="Converting HEIC needs macOS."):
        await service.info("p" * 32, root, "b.heic")


@pytest.mark.asyncio
async def test_a_conversion_rechecks_its_own_snapshot(tmp_path: Path, monkeypatch) -> None:
    """Codex B2: the reader cached the info; a variant miss reads the header again from the
    copy it converts; a change in between refuses and forgets the old info."""

    root = _project(tmp_path)
    widths = iter([b"30", b"30", b"99"])
    calls: list[str] = []

    async def run_sips(staged, kind, **_kw):
        calls.append(kind)
        if kind == "sips-info":
            return b"x\n  pixelWidth: " + next(widths) + b"\n  pixelHeight: 20\n  hasAlpha: no\n", None
        return JPEG, None

    service = _converting_service(tmp_path, monkeypatch, run_sips)
    await service.info("p" * 32, root, "a.tiff")
    calls.clear()
    assert _body(await service.serve("p" * 32, root, "a.tiff", "full")) == JPEG
    assert calls == ["sips-info", "sips"]
    with pytest.raises(image_view.ImageRefused, match="changed while it was being shown"):
        await service.serve("p" * 32, root, "a.tiff", "preview")
    assert not list((tmp_path / "cache").glob("*.json"))


@pytest.mark.asyncio
async def test_the_encoder_reads_the_inspected_bytes(tmp_path: Path, monkeypatch) -> None:
    """Codex B1/B2: the original changes (same length) after the conversion's inspection;
    the encoder still gets the inspected, read-only snapshot."""

    root = tmp_path / "p"
    root.mkdir()
    original = root / "a.tiff"
    original.write_bytes(b"II*\0" + b"A" * 64)
    seen: list[bytes] = []
    info_calls = [0]

    async def run_sips(staged, kind, **_kw):
        seen.append(staged.read_bytes())
        assert not os.access(staged, os.W_OK)
        if kind == "sips-info":
            info_calls[0] += 1
            if info_calls[0] == 2:                       # the conversion's own inspection
                original.write_bytes(b"II*\0" + b"B" * 64)
            return b"x\n  pixelWidth: 30\n  pixelHeight: 20\n  hasAlpha: no\n", None
        return JPEG, None

    service = _converting_service(tmp_path, monkeypatch, run_sips)
    await service.serve("p" * 32, root, "a.tiff", "full")    # cold: caption snapshot + conversion snapshot
    assert seen == [b"II*\0" + b"A" * 64] * 3


@pytest.mark.asyncio
async def test_a_short_copy_is_refused_without_a_process(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path)
    real = image_view._copy_descriptor
    monkeypatch.setattr(image_view, "_copy_descriptor",
                        lambda descriptor, destination, size: real(descriptor, destination, size + 10))
    calls: list = []

    async def run_sips(staged, kind, **_kw):
        calls.append(kind)
        return JPEG, None

    service = _converting_service(tmp_path, monkeypatch, run_sips)
    with pytest.raises(image_view.ImageRefused, match="could not be staged"):
        await service.serve("p" * 32, root, "a.tiff", "preview")
    assert calls == [] and not list((tmp_path / "scratch").iterdir())


def _assert_released(service, tmp_path: Path) -> None:
    """After a cancelled request: the slot is free, the work folder gone, nothing cached."""
    assert not service._slots.locked()
    assert not list((tmp_path / "scratch").iterdir())
    assert not list((tmp_path / "cache").glob("*.jpg"))


@pytest.mark.asyncio
async def test_cancelling_during_the_copy_waits_for_it(tmp_path: Path, monkeypatch) -> None:
    """Codex H2: the slot, the work folder and the descriptor outlive the copy thread."""

    import asyncio
    import threading
    root = _project(tmp_path)
    started, release = threading.Event(), threading.Event()
    real = image_view._copy_descriptor

    def slow_copy(descriptor, destination, size):
        started.set()
        release.wait(5)
        real(descriptor, destination, size)

    monkeypatch.setattr(image_view, "_copy_descriptor", slow_copy)
    service = _converting_service(tmp_path, monkeypatch, _fake_sips(), slots=1)
    task = asyncio.create_task(service.serve("p" * 32, root, "a.tiff", "preview"))
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done() and service._slots.locked()
    assert list((tmp_path / "scratch").iterdir())
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    _assert_released(service, tmp_path)


@pytest.mark.asyncio
async def test_cancelling_during_the_encode_caches_nothing(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    root = _project(tmp_path)
    entered = asyncio.Event()
    fake = _fake_sips()

    async def run_sips(staged, kind, **kw):
        if kind == "sips":
            entered.set()
            await asyncio.sleep(5)
        return await fake(staged, kind, **kw)

    service = _converting_service(tmp_path, monkeypatch, run_sips, slots=1)
    task = asyncio.create_task(service.serve("p" * 32, root, "a.tiff", "preview"))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    _assert_released(service, tmp_path)


@pytest.mark.asyncio
async def test_a_read_only_cache_keeps_the_changed_refusal(tmp_path: Path, monkeypatch) -> None:
    """Codex M3: a failed eviction never hides the changed-image sentence."""

    root = _project(tmp_path)
    widths = iter([b"30", b"99"])

    async def run_sips(staged, kind, **_kw):
        if kind == "sips-info":
            return b"x\n  pixelWidth: " + next(widths) + b"\n  pixelHeight: 20\n  hasAlpha: no\n", None
        return JPEG, None

    service = _converting_service(tmp_path, monkeypatch, run_sips)
    await service.info("p" * 32, root, "a.tiff")
    cache = tmp_path / "cache"
    cache.chmod(0o500)
    try:
        with pytest.raises(image_view.ImageRefused, match="changed while it was being shown"):
            await service.serve("p" * 32, root, "a.tiff", "full")
    finally:
        cache.chmod(0o700)


def _vips_head(width: int, height: int, bands: int, loader: str, compression: str | None = None) -> bytes:
    extra = f"heif-compression: {compression}\n" if compression else ""
    return (f"x: \nwidth: {width}\nheight: {height}\nbands: {bands}\n"
            f"interpretation: srgb\nvips-loader: {loader}\n{extra}").encode()


Out = image_view.doc_convert.StepOutput


def _fake_vips(header: bytes, calls: list):
    async def run_vips(staged, kind, **kw):
        calls.append((kind, kw.get("args", ()), kw.get("block_untrusted", False)))
        if kind == "vips-info":
            return Out(header)
        if kind == "vips-probe":
            return Out(b"84.851562\n")
        return Out(PNG if kw["output_name"].endswith(".png") else JPEG)
    return run_vips


def _linux_service(tmp_path, monkeypatch, run_vips, **kw):
    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    monkeypatch.setattr("app.platform_support.image_conversion_ready", lambda system=None: True)
    monkeypatch.setattr("app.platform_support.image_host_ready", lambda system=None: True)
    monkeypatch.setattr("app.platform_support.vips_present", lambda: True)
    monkeypatch.setattr(image_view.doc_convert, "run_vips", run_vips)
    return _service(tmp_path, **kw)


@pytest.mark.asyncio
@pytest.mark.parametrize(("size", "variant", "kind", "args"), [
    ((8000, 6000), "preview", "vips-thumb", ("[Q=88]",)),
    ((8000, 6000), "full", "vips", ("[Q=92]",)),
    ((3000, 2000), "preview", "vips", ("[Q=88]",)),   # edge <= 4096: re-encode, never enlarge
])
async def test_linux_tiff_variants(tmp_path, monkeypatch, size, variant, kind, args) -> None:
    root = _project(tmp_path)
    calls: list = []
    service = _linux_service(tmp_path, monkeypatch, _fake_vips(_vips_head(*size, 3, "tiffload"), calls))
    assert service.backend == "vips"
    assert _body(await service.serve("p" * 32, root, "a.tiff", variant)) == JPEG
    assert calls[-1] == (kind, args, True)


@pytest.mark.asyncio
async def test_linux_alpha_is_png_in_both_variants(tmp_path, monkeypatch) -> None:
    root = _project(tmp_path)
    calls: list = []
    service = _linux_service(tmp_path, monkeypatch, _fake_vips(_vips_head(5000, 300, 4, "tiffload"), calls))
    for variant in ("preview", "full"):
        served = await service.serve("p" * 32, root, "a.tiff", variant)
        assert served.media_type == "image/png" and _body(served) == PNG
    assert [(kind, args) for kind, args, _b in calls if kind != "vips-info"] == [
        ("vips-thumb", ("",)), ("vips", ("",))]


@pytest.mark.asyncio
async def test_linux_untrusted_loaders_stay_on_for_jxl(tmp_path, monkeypatch) -> None:
    root = _project(tmp_path, "a.jxl", b"\xff\x0a")
    calls: list = []
    service = _linux_service(tmp_path, monkeypatch, _fake_vips(_vips_head(30, 20, 3, "jxlload"), calls))
    await service.serve("p" * 32, root, "a.jxl", "full")
    assert {block for _k, _a, block in calls} == {False}


@pytest.mark.asyncio
async def test_bytes_changed_before_the_copy_start_no_process(tmp_path, monkeypatch) -> None:
    """Codex B1: the original turns invalid (same length) between open and copy."""

    root = tmp_path / "p"
    root.mkdir()
    original = root / "a.tiff"
    original.write_bytes(b"II*\0" + b"0" * 64)
    real = image_view._copy_descriptor

    def swap_then_copy(descriptor, destination, size):
        original.write_bytes(b"<svg" + b"0" * 64)
        real(descriptor, destination, size)

    monkeypatch.setattr(image_view, "_copy_descriptor", swap_then_copy)
    calls: list = []
    service = _linux_service(tmp_path, monkeypatch, _fake_vips(_vips_head(1, 1, 3, "tiffload"), calls))
    with pytest.raises(image_view.ImageRefused, match=re.escape("This file is not a valid TIFF image.")):
        await service.serve("p" * 32, root, "a.tiff", "full")
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "header"), [
    ("a.tiff", _vips_head(10, 10, 3, "openslideload")),
    ("a.tiff", _vips_head(10, 10, 3, "magickload")),
    ("a.heic", _vips_head(10, 10, 3, "heifload", "av1")),
    ("a.heic", _vips_head(10, 10, 3, "heifload")),
])
async def test_linux_refuses_an_unexpected_loader_or_compression(tmp_path, monkeypatch, name, header) -> None:
    root = _project(tmp_path, name, b"II*\0" if name.endswith(".tiff") else HEIC_HEAD)
    service = _linux_service(tmp_path, monkeypatch, _fake_vips(header, []))
    label = "TIFF" if name.endswith(".tiff") else "HEIC"
    with pytest.raises(image_view.ImageRefused, match=re.escape(f"This file is not a valid {label} image.")):
        await service.info("p" * 32, root, name)


@pytest.mark.asyncio
@pytest.mark.parametrize("present", [False, True])
async def test_linux_natives_never_start_a_process(tmp_path, monkeypatch, present) -> None:
    root = tmp_path / "p"
    root.mkdir()
    big = _image(root / "big.png", (6000, 10))
    calls: list = []
    service = _linux_service(tmp_path, monkeypatch, _fake_vips(b"", calls))
    monkeypatch.setattr("app.platform_support.vips_present", lambda: present)
    monkeypatch.setattr("app.platform_support.image_conversion_ready", lambda system=None: present)
    info = await service.info("p" * 32, root, "big.png")
    assert (info.width, info.converted) == (None, False)
    for variant in ("preview", "full"):
        assert _body(await service.serve("p" * 32, root, "big.png", variant)) == big.read_bytes()
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "ready", "message"), [
    ("a.psd", True, "Converting PSD needs macOS."),
    ("a.dng", True, "Converting DNG needs macOS."),
    ("a.heics", True, "Converting HEICS needs macOS."),
    ("a.tiff", False, "Converting TIFF needs macOS."),
])
async def test_linux_unsupported_or_not_ready(tmp_path, monkeypatch, name, ready, message) -> None:
    root = tmp_path / "p"
    root.mkdir()
    (root / name).write_bytes(b"II*\0" + b"0" * 64)
    service = _linux_service(tmp_path, monkeypatch, _fake_vips(b"", []))
    monkeypatch.setattr("app.platform_support.image_conversion_ready", lambda system=None: ready)
    monkeypatch.setattr("app.platform_support.image_host_ready", lambda system=None: ready)
    with pytest.raises(image_view.ImageRefused, match=re.escape(message)):
        await service.info("p" * 32, root, name)


@pytest.mark.asyncio
async def test_linux_missing_libvips_names_the_install_line(tmp_path, monkeypatch) -> None:
    root = _project(tmp_path)
    calls: list = []
    service = _linux_service(tmp_path, monkeypatch, _fake_vips(b"", calls))
    monkeypatch.setattr("app.platform_support.image_conversion_ready", lambda system=None: False)
    monkeypatch.setattr("app.platform_support.vips_present", lambda: False)
    with pytest.raises(image_view.ImageRefused, match=re.escape(
            "Converting TIFF on Linux needs libvips: sudo apt-get install --no-install-recommends "
            "libvips-tools libheif-plugin-libde265")):
        await service.info("p" * 32, root, "a.tiff")
    assert calls == []


@pytest.mark.asyncio
async def test_linux_encodes_are_answered_waiting_while_a_document_converts(tmp_path, monkeypatch) -> None:
    """U4 decision 2026-12-17 (the user chose "wait on the page"): sustained image work made a
    concurrent Docling conversion time out (FINDINGS), so a Linux encode is answered at once
    with ImageWaiting while a document converts, and the page loads it again afterwards.
    Header reads, cached variants and browser formats are not affected; no request is held."""
    root = _project(tmp_path)
    (root / "b.png").write_bytes(PNG)
    calls: list = []
    service = _linux_service(tmp_path, monkeypatch, _fake_vips(_vips_head(30, 20, 3, "tiffload"), calls))
    busy = [False]
    service.documents_busy = lambda: busy[0]
    _body(await service.serve("p" * 32, root, "a.tiff", "preview"))       # cached while idle
    busy[0] = True
    assert (await service.info("p" * 32, root, "a.tiff")).width == 30
    _body(await service.serve("p" * 32, root, "b.png", "full"))
    _body(await service.serve("p" * 32, root, "a.tiff", "preview"))
    encodes = len(calls)
    with pytest.raises(image_view.ImageWaiting) as waiting:
        await service.serve("p" * 32, root, "a.tiff", "full")
    assert str(waiting.value) == image_view.DOCUMENTS_BUSY and isinstance(waiting.value, image_view.ImageRefused)
    assert len(calls) == encodes and not list((tmp_path / "scratch").iterdir())
    busy[0] = False
    assert _body(await service.serve("p" * 32, root, "a.tiff", "full")) == JPEG


@pytest.mark.asyncio
async def test_a_document_that_starts_while_an_image_queues_stops_its_encode(tmp_path, monkeypatch) -> None:
    """Review F2: the check is made again once the image job slot is ours, so images that
    queued while the slot was free do not all encode after a document has started."""
    import asyncio
    root = _project(tmp_path)
    (root / "b.tiff").write_bytes(b"II*\0" + b"1" * 64)
    calls: list = []
    entered, release = asyncio.Event(), asyncio.Event()
    fake = _fake_vips(_vips_head(30, 20, 3, "tiffload"), calls)

    async def run_vips(staged, kind, **kw):
        if kind == "vips" and not entered.is_set():
            entered.set()
            await release.wait()
        return await fake(staged, kind, **kw)

    service = _linux_service(tmp_path, monkeypatch, run_vips)
    busy = [False]
    service.documents_busy = lambda: busy[0]
    first = asyncio.create_task(service.serve("p" * 32, root, "a.tiff", "full"))
    await asyncio.wait_for(entered.wait(), 5)
    second = asyncio.create_task(service.serve("p" * 32, root, "b.tiff", "full"))  # queues on the job slot
    await asyncio.sleep(0.05)
    busy[0] = True                                  # a document starts
    release.set()
    assert _body(await first) == JPEG               # already encoding: finishes
    with pytest.raises(image_view.ImageWaiting):
        await second
    assert [c[0] for c in calls].count("vips") == 1


@pytest.mark.asyncio
async def test_macos_encodes_never_wait_for_documents(tmp_path, monkeypatch) -> None:
    root = _project(tmp_path)
    service = _converting_service(tmp_path, monkeypatch, _fake_sips())
    service.documents_busy = lambda: True
    assert _body(await service.serve("p" * 32, root, "a.tiff", "preview"))


@pytest.mark.asyncio
async def test_linux_runs_one_image_job_at_a_time(tmp_path, monkeypatch) -> None:
    import asyncio
    root = tmp_path / "p"
    root.mkdir()
    for n in range(3):
        (root / f"{n}.tiff").write_bytes(b"II*\0" + bytes([n]) * 64)
    running, peak = [0], [0]

    async def run_vips(staged, kind, **kw):
        running[0] += 1
        peak[0] = max(peak[0], running[0])
        await asyncio.sleep(0.05)
        running[0] -= 1
        return Out(_vips_head(30, 20, 3, "tiffload") if kind == "vips-info" else JPEG)

    service = _linux_service(tmp_path, monkeypatch, run_vips)
    await asyncio.gather(*(service.serve("p" * 32, root, f"{n}.tiff", "full") for n in range(3)))
    assert peak[0] == image_view.LINUX_IMAGE_JOBS == 1



def _heic_service(tmp_path, monkeypatch, probe_results: list, calls: list, **kw):
    import asyncio
    results = iter(probe_results)

    async def run_vips(staged, kind, **_kw):
        calls.append(kind)
        if kind == "vips-probe":
            await asyncio.sleep(0.02)
            return next(results)
        loader, compression = ("heifload", "hevc") if staged.suffix == ".heic" else ("tiffload", None)
        return Out(_vips_head(30, 20, 3, loader, compression) if kind == "vips-info" else JPEG)

    return _linux_service(tmp_path, monkeypatch, run_vips, **kw)


def _heic_project(tmp_path):
    root = tmp_path / "p"
    root.mkdir(exist_ok=True)
    (root / "a.heic").write_bytes(HEIC_HEAD + b"\0" * 64)
    (root / "b.tiff").write_bytes(b"II*\0" + b"0" * 64)
    return root


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [Out(b"0.000000\n", exit_code=0),
                                     Out(None, "converter exited with 1", exit_code=1)])
async def test_a_confirmed_missing_decoder_is_kept_until_restart(tmp_path, monkeypatch, missing) -> None:
    root, calls = _heic_project(tmp_path), []
    service = _heic_service(tmp_path, monkeypatch, [missing], calls)
    for _ in range(2):
        with pytest.raises(image_view.ImageRefused, match=re.escape(image_view.HEVC_MISSING)):
            await service.info("p" * 32, root, "a.heic")
    assert calls.count("vips-probe") == 1
    assert (await service.info("p" * 32, root, "b.tiff")).width == 30
    restarted = _heic_service(tmp_path, monkeypatch, [Out(b"84.851562\n")], calls)
    assert (await restarted.info("p" * 32, root, "a.heic")).width == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("unexpected", [b"x", b"12.5", b"nan", b"inf", b"85\n0"])
@pytest.mark.parametrize("failed", [
    Out(None, "timed out after 60 s"),
    # Review B2: bubblewrap never started vips (a missing bind, no user namespace left).
    Out(None, "the converter could not be started"),
    Out(None, "converter error: stopped by signal 9"),   # e.g. the kernel's OOM killer
])
async def test_other_probe_failures_keep_their_reason_and_are_retried(tmp_path, monkeypatch, unexpected,
                                                                      failed) -> None:
    root, calls = _heic_project(tmp_path), []
    service = _heic_service(tmp_path, monkeypatch, [failed, Out(unexpected, exit_code=0),
                                                    Out(b"84.851562\n", exit_code=0)], calls)
    with pytest.raises(image_view.ImageRefused, match=re.escape(f"({failed.reason})")):
        await service.info("p" * 32, root, "a.heic")
    with pytest.raises(image_view.ImageRefused, match="the HEVC check gave no result"):
        await service.info("p" * 32, root, "a.heic")
    assert (await service.info("p" * 32, root, "a.heic")).width == 30
    await service.serve("p" * 32, root, "a.heic", "full")
    assert calls.count("vips-probe") == 3


@pytest.mark.asyncio
async def test_a_probe_that_cannot_be_copied_is_refused_without_a_path_and_retried(tmp_path, monkeypatch) -> None:
    """Review Q1 (Codex, 2026-12-17): a missing probe file was a raw FileNotFoundError (a 500)."""
    root, calls = _heic_project(tmp_path), []
    service = _heic_service(tmp_path, monkeypatch, [Out(b"84.851562\n")], calls)
    probe = image_view.PROBE_HEIC
    monkeypatch.setattr(image_view, "PROBE_HEIC", tmp_path / "gone.heic")
    with pytest.raises(image_view.ImageRefused) as refused:
        await service.info("p" * 32, root, "a.heic")
    assert str(refused.value) == "This image cannot be displayed (the HEVC check could not be prepared)."
    assert service._hevc is None and "vips-probe" not in calls
    monkeypatch.setattr(image_view, "PROBE_HEIC", probe)
    assert (await service.info("p" * 32, root, "a.heic")).width == 30


@pytest.mark.asyncio
async def test_concurrent_first_heic_requests_probe_once(tmp_path, monkeypatch) -> None:
    import asyncio
    root, calls = _heic_project(tmp_path), []
    (root / "c.heic").write_bytes(HEIC_HEAD + b"1" * 64)
    service = _heic_service(tmp_path, monkeypatch, [Out(b"84.851562\n")], calls, slots=2)
    await asyncio.gather(service.info("p" * 32, root, "a.heic"), service.info("p" * 32, root, "c.heic"))
    assert calls.count("vips-probe") == 1


FIXTURES = Path(__file__).parent / "fixtures" / "images"


def _pattern(size=(64, 48), mode="RGB"):
    from PIL import Image
    image = Image.new(mode, size, (0, 0, 255, 128) if mode == "RGBA" else (0, 0, 255))
    image.paste((255, 0, 0, 128) if mode == "RGBA" else (255, 0, 0), (0, 0, size[0] // 2, size[1] // 2))
    return image


def _write_case(root: Path, case: str):
    """(file name, expected image as displayed) for one real case."""
    from PIL import Image, ImageOps, TiffImagePlugin
    if case.startswith("fixture:"):
        _tag, name, source = case.split(":")
        shutil.copyfile(FIXTURES / source, root / name)
        return name, _pattern()
    if case == "tiff-orientation":
        tags = TiffImagePlugin.ImageFileDirectory_v2()
        tags[274] = 6
        _pattern().save(root / "o.tiff", format="TIFF", tiffinfo=tags)
        stored = Image.open(root / "o.tiff")
        assert stored.getexif().get(0x0112) == 6
        return "o.tiff", ImageOps.exif_transpose(stored)
    if case == "tiff-alpha-wide":
        _pattern((5000, 300), "RGBA").save(root / "w.tiff", format="TIFF")
        return "w.tiff", _pattern((5000, 300), "RGBA")
    if case == "tiff-multipage":
        _pattern().save(root / "m.tif", format="TIFF", save_all=True,
                        append_images=[Image.new("RGB", (64, 48), (0, 255, 0))])
        return "m.tif", _pattern()
    if case in ("jp2", "jpf", "jpx"):
        _pattern().save(root / f"a.{case}", format="JPEG2000")
        return f"a.{case}", _pattern()
    if case == "j2k":
        _pattern().save(root / "a.j2k", format="JPEG2000", no_jp2=True)
        assert (root / "a.j2k").read_bytes()[:4] == b"\xff\x4f\xff\x51"
        return "a.j2k", _pattern()
    if case == "pbm-p4":
        black_quadrant = Image.new("1", (64, 48), 1)
        black_quadrant.paste(0, (0, 0, 32, 24))
        black_quadrant.save(root / "b.pbm", format="PPM")
        assert (root / "b.pbm").read_bytes()[:2] == b"P4"
        return "b.pbm", black_quadrant.convert("RGB")
    if case == "pbm-p1":
        rows = [" ".join("1" if x < 8 and y < 8 else "0" for x in range(16)) for y in range(16)]
        (root / "c.pbm").write_bytes(("P1\n16 16\n" + "\n".join(rows) + "\n").encode())
        expected = Image.new("RGB", (16, 16), (255, 255, 255))
        expected.paste((0, 0, 0), (0, 0, 8, 8))
        return "c.pbm", expected
    raise ValueError(case)


REAL_CASES = [
    "fixture:a.heic:pattern.heic", "fixture:a.heif:pattern.heic", "fixture:a.hif:pattern.heic",
    "fixture:a.jxl:pattern.jxl", "fixture:b.jxl:pattern-box.jxl", "fixture:a.exr:pattern.exr",
    "tiff-orientation", "tiff-alpha-wide", "tiff-multipage", "jp2", "jpf", "jpx", "j2k",
    "pbm-p4", "pbm-p1",
]


def _corners(image) -> list:
    width, height = image.size
    return [image.getpixel((x, y)) for x, y in ((0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1))]


@VIPS
@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["pattern.jxl", "pattern-box.jxl", "pattern.exr"])
async def test_real_vips_rejects_over_limit_before_encode(tmp_path, monkeypatch, filename) -> None:
    from app import doc_convert as dc
    await real_vips(monkeypatch)
    root = tmp_path / "p"
    root.mkdir()
    shutil.copyfile(FIXTURES / filename, root / filename)
    calls = []
    run = dc.run_vips

    async def record(staged, kind, **kwargs):
        calls.append(kind)
        return await run(staged, kind, **kwargs)

    monkeypatch.setattr(dc, "run_vips", record)
    monkeypatch.setattr(image_view, "MAX_PIXELS", 64 * 48 - 1)
    service = _service(tmp_path)
    with pytest.raises(image_view.ImageRefused, match="megapixels"):
        await service.serve("p" * 32, root, filename, "full")
    assert calls == ["vips-info"]
    assert not list((tmp_path / "scratch").iterdir())
    monkeypatch.setattr(image_view, "MAX_PIXELS", 64 * 48)
    assert _body(await service.serve("p" * 32, root, filename, "full"))
    assert calls[-1] == "vips"


@VIPS
@pytest.mark.asyncio
@pytest.mark.parametrize("case", REAL_CASES)
@pytest.mark.parametrize("variant", ["preview", "full"])
async def test_real_libvips_format_gate(tmp_path, monkeypatch, case, variant) -> None:
    from PIL import Image
    await real_vips(monkeypatch, hevc=case.endswith("pattern.heic"))
    root = tmp_path / "p"
    root.mkdir()
    name, expected = _write_case(root, case)
    service = _service(tmp_path)
    assert service.backend == "vips"
    served = await service.serve("p" * 32, root, name, variant)
    output = Image.open(io.BytesIO(_body(served)))
    alpha_source = expected.mode == "RGBA" or name.endswith(".exr")   # sips writes EXR with alpha
    assert served.media_type == ("image/png" if alpha_source else "image/jpeg")
    width, height = expected.size
    if variant == "preview" and max(width, height) > 4096:
        scale = 4096 / max(width, height)
        width, height = round(width * scale), round(height * scale)
    assert abs(output.size[0] - width) <= 1 and abs(output.size[1] - height) <= 1
    want = expected.convert("RGBA").resize(output.size)
    for got, wanted in zip(_corners(output.convert("RGBA")), _corners(want)):
        assert all(abs(a - b) <= 60 for a, b in zip(got[:3], wanted[:3])), (case, got, wanted)
        if expected.mode == "RGBA":
            assert abs(got[3] - wanted[3]) <= 10
    assert not list((tmp_path / "scratch").iterdir())


@VIPS
@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox_off", [False, True])
async def test_real_heic_in_both_modes(tmp_path, monkeypatch, sandbox_off) -> None:
    await real_vips(monkeypatch, sandbox_off=sandbox_off, hevc=True)
    root = _real_heic_project(tmp_path)
    served = await _service(tmp_path).serve("p" * 32, root, "a.heic", "full")
    assert served.media_type == "image/jpeg" and _body(served)[:3] == b"\xff\xd8\xff"


@VIPS
@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox_off", [False, True])
async def test_real_heic_with_no_decoder_shows_the_install_sentence(tmp_path, monkeypatch, sandbox_off) -> None:
    """Independent of the host's decoder (review Q2): libheif finds no plugin at all."""
    import functools
    from app import doc_convert as dc
    await real_vips(monkeypatch, sandbox_off=sandbox_off)
    root = _real_heic_project(tmp_path)
    monkeypatch.setattr(image_view.doc_convert, "run_vips",
                        functools.partial(dc.run_vips, extra_env={"LIBHEIF_PLUGIN_PATH": "/nonexistent"}))
    with pytest.raises(image_view.ImageRefused, match=re.escape(image_view.HEVC_MISSING)):
        await _service(tmp_path).serve("p" * 32, root, "a.heic", "preview")


@VIPS
@pytest.mark.asyncio
async def test_real_failed_sandbox_launch_is_retried_on_the_same_service(tmp_path, monkeypatch) -> None:
    """Review B2 (Codex, 2026-12-17): bubblewrap fails before libvips runs on the first HEIC
    request; that is no missing decoder, and the next request on the same service converts."""
    from app import converter_bwrap
    await real_vips(monkeypatch, hevc=True)
    root = _real_heic_project(tmp_path)
    real, broken = converter_bwrap.argv, [True]

    def argv(*args, **kwargs):
        command = real(*args, **kwargs)
        if broken[0]:  # one bind whose source is gone: bwrap exits 1 during setup
            command[1:1] = ["--ro-bind", str(tmp_path / "gone"), "/gone"]
        return command

    monkeypatch.setattr(converter_bwrap, "argv", argv)
    service = _service(tmp_path)
    with pytest.raises(image_view.ImageRefused) as refused:
        await service.serve("p" * 32, root, "a.heic", "full")
    assert str(refused.value) == "This image cannot be displayed (the converter could not be started)."
    assert service._hevc is None   # the probe was what failed; nothing was kept
    broken[0] = False
    served = await service.serve("p" * 32, root, "a.heic", "full")
    assert served.media_type == "image/jpeg" and _body(served)[:3] == b"\xff\xd8\xff"


def _real_heic_project(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    shutil.copyfile(FIXTURES / "pattern.heic", root / "a.heic")
    return root


@pytest.mark.asyncio
async def test_an_over_limit_image_is_inspected_once(tmp_path, monkeypatch) -> None:
    """Review B1: the refusal comes from cached info, as before U4; no new copy and step per view."""

    root = _project(tmp_path)
    calls: list[str] = []

    async def run_sips(staged, kind, **_kw):
        calls.append(kind)
        return b"x\n  pixelWidth: 20000\n  pixelHeight: 20000\n  hasAlpha: no\n", None

    service = _converting_service(tmp_path, monkeypatch, run_sips)
    for _ in range(2):
        with pytest.raises(image_view.ImageRefused, match="more than 200 megapixels"):
            await service.info("p" * 32, root, "a.tiff")
    with pytest.raises(image_view.ImageRefused, match="more than 200 megapixels"):
        await service.serve("p" * 32, root, "a.tiff", "full")
    assert calls == ["sips-info"]


@pytest.mark.asyncio
async def test_cancelling_during_the_probe_copy_waits_for_it(tmp_path, monkeypatch) -> None:
    """Review B3: the HEVC probe's copy follows the snapshot rule (design, Codex rev-2 H2)."""

    import asyncio
    import threading
    root, calls = _heic_project(tmp_path), []
    started, release = threading.Event(), threading.Event()
    real = image_view.shutil.copyfile

    def slow_copy(source, destination, *args, **kwargs):
        if Path(source) == image_view.PROBE_HEIC:
            started.set()
            release.wait(5)
        return real(source, destination, *args, **kwargs)

    monkeypatch.setattr(image_view.shutil, "copyfile", slow_copy)
    service = _heic_service(tmp_path, monkeypatch, [Out(b"84.851562\n")], calls, slots=1)
    task = asyncio.create_task(service.info("p" * 32, root, "a.heic"))
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done() and service._slots.locked()
    assert list((tmp_path / "scratch").iterdir())
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    _assert_released(service, tmp_path)
    assert "vips-probe" not in calls
