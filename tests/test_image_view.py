from __future__ import annotations

import os
from pathlib import Path

import pytest

from app import image_view
from app.storage import ProjectFileSecurityError, open_project_file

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
    b"  \n<SVG width='1'/>",
])
def test_svg_detection_accepts_an_svg_root(head) -> None:
    assert image_view.looks_like_svg(head)


@pytest.mark.parametrize("head", [
    b"<html><body>no</body></html>",
    b"<html><svg></svg></html>",              # nested <svg> is not a root (Codex review round 2, S1)
    b"text before <svg>",
    b"<svgfoo>",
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
        assert image_view.sniff(head) in (None, *image_view.MEDIA_TYPES)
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
