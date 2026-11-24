"""Images fit the reader and Focus, and Markdown shows project images (design 2026-11-24)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import expect

from tests.browser.conftest import LiveServer


@pytest.mark.browser
def test_a_large_image_fits_the_reader_and_a_markdown_image_loads(
    live_server: LiveServer, page: Any, tmp_path: Path
) -> None:
    from PIL import Image
    app = live_server(["success"], tmp_path)
    figures = tmp_path / "project" / "figures"
    figures.mkdir(parents=True)
    Image.new("RGB", (3000, 1500), (40, 90, 160)).save(figures / "wide.png")
    (tmp_path / "project" / "report.md").write_text("# Report\n\n![Wide](figures/wide.png)\n")
    page.goto(f"{app['base_url']}/projects/Verify/chat")
    page.evaluate("(url) => htmx.ajax('GET', url, '#file-reader')",
                  f"{app['base_url']}/projects/Verify/files/view?path=figures/wide.png")
    image = page.locator("#file-reader figure.image-view img")
    expect(image).to_be_visible(timeout=10_000)
    page.wait_for_function("() => document.querySelector('#file-reader figure img').naturalWidth > 0")
    box = image.bounding_box()
    reader = page.locator("#file-reader").bounding_box()
    assert box["width"] <= reader["width"] + 1
    page.evaluate("(url) => htmx.ajax('GET', url, '#file-reader')",
                  f"{app['base_url']}/projects/Verify/files/view?path=report.md")
    inline = page.locator("#file-reader a.md-image img")
    expect(inline).to_be_visible(timeout=10_000)
    page.wait_for_function("() => document.querySelector('#file-reader a.md-image img').naturalWidth > 0")


@pytest.mark.browser
def test_a_hostile_svg_neither_runs_nor_fetches(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    import http.server
    import threading
    hits: list[str] = []

    class Trap(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_args):
            pass

    trap = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Trap)
    threading.Thread(target=trap.serve_forever, daemon=True).start()
    port = trap.server_address[1]
    app = live_server(["success"], tmp_path)
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="40" height="40">'
        f'<script>document.title="RAN";fetch("http://127.0.0.1:{port}/script")</script>'
        f'<image href="http://127.0.0.1:{port}/image" width="10" height="10"/>'
        f'<a xlink:href="http://127.0.0.1:{port}/link"><rect width="40" height="40"/></a></svg>'
    )
    (tmp_path / "project" / "hostile.svg").write_text(svg)
    (tmp_path / "project" / "page.md").write_text("![x](hostile.svg)\n")
    try:
        # 1. Inline: reader and Markdown.
        page.goto(f"{app['base_url']}/projects/Verify/chat")
        for path in ("hostile.svg", "page.md"):
            page.evaluate("(url) => htmx.ajax('GET', url, '#file-reader')",
                          f"{app['base_url']}/projects/Verify/files/view?path={path}")
            page.wait_for_function("() => [...document.querySelectorAll('#file-reader img')].every(i => i.complete)")
        # 2. Direct navigation to the image URL.
        page.goto(f"{app['base_url']}/projects/Verify/files/image?path=hostile.svg&variant=full")
        page.wait_for_timeout(1500)
        assert page.title() != "RAN"
        page.mouse.click(20, 20)  # the <a> must not navigate either
        page.wait_for_timeout(500)
        assert hits == [], hits
    finally:
        trap.shutdown()


@pytest.mark.browser
def test_an_svg_opened_on_its_own_shows_the_image(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    """Review round 2 (R2-1): the SVG page's own <img> must load. A bare `sandbox` gives the
    page an opaque origin, so that request looked cross-site and was refused."""

    app = live_server(["success"], tmp_path)
    (tmp_path / "project" / "ok.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="30"><rect width="40" height="30" fill="teal"/></svg>'
    )
    page.goto(f"{app['base_url']}/projects/Verify/files/image?path=ok.svg&variant=full")
    page.wait_for_function("() => document.images.length === 1 && document.images[0].complete", timeout=10_000)
    assert page.evaluate("document.images[0].naturalWidth") > 0
