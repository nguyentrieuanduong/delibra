"""Full-page capture (DL2): complete, bounded, inert, and never worse than the source."""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
import re
import time

from fastapi.testclient import TestClient
import pytest

from app import browser_env, browser_fetch, page_capture
from app.browser_fetch import Browser, BrowserResult, browse
from app.coding import DownloadPolicy
from app.download_fetch import FetchError
from app.download_manager import DownloadManager
from app.download_store import DownloadStore, render_status
from app.page_capture import HEAD, discard, inert_html, publish
from app.storage import StorageError
from tests.platform_marks import BROWSER_PACK
from tests.test_browser_guard import HTML, Site, leftovers, pack
from tests.test_download_fetch import Budget
from tests.test_download_recovery import project_with, request, run, server_fetcher
from tests.test_routes_downloads import LOCAL, add, base, downloads_app

LAZY = b"""<body style="margin:0"><script>
for (let n = 0; n < 20; n++) {
  const box = document.createElement("div"); box.style.height = "800px"; box.id = "s" + n; document.body.append(box);
}
new IntersectionObserver((seen, eye) => { if (seen[0].isIntersecting) { eye.disconnect();
  fetch("/late").then(r => r.text()).then(t => { document.getElementById("s15").textContent = t; }); } })
  .observe(document.getElementById("s15"));
</script></body>"""
GROWS = b"""<div style="height:900px">0</div><script>let n = 0;
addEventListener("scroll", () => { if (n < 5) { n++; const d = document.createElement("div");
  d.style.height = "900px"; d.textContent = "part " + n; document.body.append(d); } });
</script>"""
ENDLESS = b"""<div style="height:900px">0</div><script>
addEventListener("scroll", () => { const d = document.createElement("div");
  d.style.height = "2000px"; d.textContent = "more"; document.body.append(d); });
</script>"""


async def capture(site: Site, tmp_path: Path, path: str = "/start", *, budget: Budget | None = None, **more):
    async def use(result: BrowserResult):
        return result.path.read_text(), result.copy and result.copy.read_bytes(), result.incomplete

    return await browse(pack(), f"http://www.site.test{path}", vetted=site.vetted, check_first=True, filename=None,
                        expect_file=False, budget=budget or Budget(10**9), scratch=tmp_path / "scratch", use=use,
                        capture=True, **more)


@BROWSER_PACK
@pytest.mark.browser
@pytest.mark.asyncio
async def test_late_content_in_a_page_of_fixed_height_is_complete(tmp_path: Path) -> None:
    text, copy, incomplete = await capture(Site({"/start": (200, HTML, LAZY), "/late": (200, HTML, b"LATE TEXT")}), tmp_path)
    assert "LATE TEXT</div>" in text and incomplete is None and b"LATE TEXT" in copy
    assert leftovers(tmp_path) == []


@BROWSER_PACK
@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_page_that_grows_while_scrolling_is_complete(tmp_path: Path) -> None:
    text, _copy, incomplete = await capture(Site({"/start": (200, HTML, GROWS)}), tmp_path)
    assert "part 5" in text and incomplete is None


@BROWSER_PACK
@pytest.mark.browser
@pytest.mark.asyncio
async def test_an_endless_and_a_slow_page_are_saved_as_incomplete(tmp_path: Path, monkeypatch) -> None:
    short = tmp_path / "worker.py"  # fewer screens, so a busy machine does not reach the time limit first
    short.write_text(browser_fetch.WORKER.read_text().replace("MAX_SCREENS = 100", "MAX_SCREENS = 10"))
    with monkeypatch.context() as patch:
        patch.setattr(browser_fetch, "WORKER", short)
        text, _copy, incomplete = await capture(Site({"/start": (200, HTML, ENDLESS)}), tmp_path, seconds=60)
    assert "more" in text and incomplete == "the page is longer than 10 screens"
    site = Site({"/start": (200, HTML, b"<p>first</p><script>fetch('http://slow.site.test/x')</script>")})
    vetted = site.vetted

    async def slow(host: str, port: int) -> tuple[str, int]:
        await asyncio.sleep(30 if host == "slow.site.test" else 0)  # one request stays open past the limit
        return await vetted(host, port)

    site.vetted = slow
    monkeypatch.setattr(browser_fetch, "GRACE_SECONDS", 60)  # a busy machine starts the browser slowly
    text, _copy, incomplete = await capture(site, tmp_path, seconds=8)
    assert "first" in text and incomplete == "the page was still loading at the time limit"


@BROWSER_PACK
@pytest.mark.browser
@pytest.mark.asyncio
async def test_the_limit_counts_bytes_and_a_scrolling_box_is_reported(tmp_path: Path, monkeypatch) -> None:
    small = tmp_path / "worker.py"
    small.write_text(browser_fetch.WORKER.read_text().replace("FILE_MAX_BYTES = 100 * 1024 * 1024", "FILE_MAX_BYTES = 900"))
    monkeypatch.setattr(browser_fetch, "WORKER", small)
    seen: list[BrowserResult] = []

    async def use(result: BrowserResult) -> None:
        seen.append(result)

    async def visit(body: str) -> None:
        site = Site({"/start": (200, {"Content-Type": "text/html; charset=utf-8"}, body.encode())})
        await browse(pack(), "http://www.site.test/start", vetted=site.vetted, check_first=True, filename=None,
                     expect_file=False, budget=Budget(10**9), scratch=tmp_path / "scratch", use=use, capture=True)

    with pytest.raises(FetchError, match="100 MB limit"):
        await visit("<p>" + "\u754c" * 400 + "</p>")  # 400 characters, 1,200 bytes
    await visit('<div style="height:100vh;overflow-y:auto"><p style="height:3000px">' + "\u754c" * 200 + "</p></div>")
    assert seen[0].boxed and seen[0].copy is None and seen[0].copy_problem == "it is over the 100 MB limit"
    broken = small.read_text().replace(
        "                output.write(data)\n",
        "                output.write(data[:9])\n                if name == \"copy\": raise OSError(28, \"No space left on device\")\n")
    assert broken.count("No space left") == 1
    small.write_text(broken)
    await visit("<p>plain</p>")  # the disk fills up in the middle of the copy: the page is kept, the piece is not
    assert seen[1].copy is None and seen[1].copy_problem
    await visit("<p>plain</p>")
    assert not seen[2].boxed


@BROWSER_PACK
@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_page_that_builds_too_much_is_stopped(tmp_path: Path, monkeypatch) -> None:
    huge = b"<body><script>const p = document.createElement('p'); p.textContent = 'x'.repeat(101 * 1024 * 1024); document.body.append(p)</script>"
    with pytest.raises(FetchError, match="100 MB limit|too much memory"):
        await capture(Site({"/start": (200, HTML, huge)}), tmp_path)
    monkeypatch.setattr(browser_fetch, "MEMORY_LIMIT_BYTES", 50 * 1024 ** 2)
    with pytest.raises(FetchError, match="too much memory"):
        await capture(Site({"/start": (200, HTML, b"x")}), tmp_path)
    assert leftovers(tmp_path) == [] and not list((tmp_path / "scratch").iterdir())


def inert(tmp_path: Path, text: str) -> str:
    path = tmp_path / "page"
    path.write_text(text)
    out = b"".join(inert_html(path)).decode()
    assert out.startswith(HEAD)  # the content policy comes before anything of the page
    return out.removeprefix(HEAD)


def test_the_saved_html_runs_nothing_and_keeps_the_data(tmp_path: Path) -> None:
    out = inert(tmp_path, """<!doctype html><html><head><meta charset="x"><meta http-equiv="refresh" content="0;url=/x">
      <base href="//evil"><script>bad()</script></head><body onload="bad()"><noscript><img src=x onerror=bad()></noscript>
      <a href="https://a.org/?a=1&amp;b=2">link &amp; text</a><a href=" java&#10;script:bad()">no</a>
      <iframe src="https://b.org/f" srcdoc="<script>bad()</script>"></iframe><iframe src="javascript:bad()"></iframe>
      <img src="https://a.org/i.png" onerror="bad()"><img src="data:image/svg+xml,<svg onload=bad()>">
      <table><tr><td>1</td></tr></table><svg><script>bad()</script><a xlink:href="javascript:bad()">s</a></svg>
      <form action="javascript:bad()"><button formaction="javascript:bad()">b</button></form></body></html>""")
    assert "bad" not in out and "evil" not in out and "refresh" not in out and "<iframe" not in out
    for kept in ('<a href="https://a.org/?a=1&amp;b=2">link &amp; text</a>', '<img src="https://a.org/i.png">',
                 "<table><tr><td>1</td></tr></table>", '<a href="https://b.org/f">[frame: https://b.org/f]</a>'):
        assert kept in out


@pytest.mark.parametrize(("given", "kept"), [
    ("javascript:bad() 1x, /image.png 2x", "/image.png 2x"), ("/a.png, https://a.org/b.png 640w", "/a.png, https://a.org/b.png 640w"),
    ("data:image/png;base64,AA== 1x, java\tscript:bad() 2x", None), ("data:image/png;base64,AA== 1x,/c.png 1.5x", "data:image/png;base64,AA== 1x, /c.png 1.5x"),
    ("data:image/svg+xml,<svg> 1x", None), ("/a.png 1x, file:///etc/x 2x", "/a.png 1x"), ("/a.png calc(1x, javascript:bad())", None),
    ("/a.png,, /b.png", "/a.png, /b.png"), ("javascript:bad()", None), ("", None),
])
def test_each_address_of_an_image_list_follows_the_saved_page_rule(tmp_path: Path, given: str, kept: str | None) -> None:
    for tag, name in (("img", "srcset"), ("source", "SRCSET"), ("link", "imagesrcset")):
        out = inert(tmp_path, f'<{tag} {name}="{given}" title="t">')
        assert out == (f'<{tag} {name.lower()}="{kept}" title="t">' if kept else f'<{tag} title="t">')


def test_a_long_image_list_takes_time_in_proportion_to_its_length(tmp_path: Path) -> None:
    """The one browser slot is held meanwhile (DL2-10)."""

    def seconds(count: int) -> float:
        value = ", ".join(f"/img/{number}.png {number + 1}w" for number in range(count))
        best = math.inf
        for _ in range(3):
            begun = time.process_time()
            assert page_capture._safe_images(value) == value
            best = min(best, time.process_time() - begun)
        return best

    assert seconds(64_000) < 16 * seconds(8_000)  # 8 times the images; copying the rest took over 60 times


@pytest.mark.parametrize("hidden", [
    "<noscript><noscript><img></noscript>", "<noscript><!-- open</noscript>", "<noscript><script></noscript>",
    "<noscript><textarea></noscript>", '<noscript><a b="</noscript>', "<noscript><![</noscript>",
    "<iframe><!-- open</iframe>", "<noembed><!--</noembed>", "<noframes><a b='</noframes>", "<script>'<!--'</script>",
    "<template><template></template><b>x</b></template>",
])
def test_nothing_after_a_hidden_part_is_lost(tmp_path: Path, hidden: str) -> None:
    assert inert(tmp_path, f"<p>before</p>{hidden}<p>after</p>") == "<p>before</p><p>after</p>"
    out = inert(tmp_path, f"<html><head>{hidden}<title>t</title></head><body>after</body></html>")
    assert out == "<html><head><title>t</title></head><body>after</body></html>"


def test_text_never_becomes_a_tag(tmp_path: Path) -> None:
    for text, kept in (
        ("<style></style><<!-- -->img src=x>", "<style></style>&lt;img src=x>"),
        ("<xmp>a &lt; <b></xmp>", "<pre>a &amp;lt; &lt;b&gt;</pre>"),
        ("<svg><style><img src=x></style></svg>", "<svg><style>\\3c img src=x></style></svg>"),
        ("<style>@media (width < 600px) { a::before { content: '<b' } }</style>",
         "<style>@media (width < 600px) { a::before { content: '\\3c b' } }</style>"),
        ("<svg><title><img src=x onerror=bad()></title></svg>", '<svg><title><img src="x"></title></svg>'),
        ('<svg><a href="#"><animate attributeName="href" values="javascript:bad()"></animate>t</a></svg>',
         '<svg><a href="#">t</a></svg>'),
        ('<x-a><template shadowrootmode="open" id="i"><p onclick="bad()">SHADOW</p></template></x-a>',
         '<x-a><template shadowrootmode="open"><p>SHADOW</p></template></x-a>'),
        ('<link rel="prefetch" rel="x" href="http://a.org/">', ""),  # a browser takes the first
        ('<link rel="dns-prefetch Prefetch" href="http://a.org/"><link rel="stylesheet" href="/a.css">', '<link rel="stylesheet" href="/a.css">'),
    ):
        assert inert(tmp_path, text) == kept


def test_one_huge_tag_and_a_long_conversion_are_refused(tmp_path: Path, monkeypatch) -> None:
    """The browser's memory limit does not cover this step, which holds the one browser slot."""

    with pytest.raises(FetchError, match="too large"):
        inert(tmp_path, '<a b="' + "x" * 2 * page_capture.PART_MAX_CHARS + '">')
    for attribute in ("b ", "b\n", "b/", 'b=""', "b=''"):  # small, but each takes 300 bytes of memory
        with pytest.raises(FetchError, match="too large"):
            inert(tmp_path, "<a " + attribute * 2_000_000 + ">")
    # Newer parsers keep new input aside until it is as long as what they have: the end came unchecked.
    with pytest.raises(FetchError, match="too large"):
        inert(tmp_path, '<a b="' + "x" * (page_capture.PART_MAX_CHARS - 6) + '" ' + "b " * 4_000_000 + ">")
    assert inert(tmp_path, f'<iframe src="/{"x" * 100_000}"></iframe><p>x</p>') == "<p>x</p>"
    assert inert(tmp_path, "<script>" + '"a", ' * 1_000_000 + "</script><p>x</p>") == "<p>x</p>"  # page data: no attributes
    assert "x" * 100 in inert(tmp_path, f'<img src="data:image/png;base64,{"x" * 3_000_000}">')
    monkeypatch.setattr(page_capture, "INERT_SECONDS", -1)
    with pytest.raises(FetchError, match="too long"):
        inert(tmp_path, "<p>x</p>")


BAD = "location.protocol==`file:`&&(document.title=`RAN`)"  # not during the capture itself
SPLICE = "const s = document.createElement('style'); s.textContent = '</style><<!-- -->%s>'; document.body.append(s);"
HOSTILE = [
    "<script>" + SPLICE % f'img src=x onerror="{BAD}"' + "</script>",
    "<script>const s = document.createElement('xmp'); s.textContent = '</xmp><<script></' + 'script>script>" + BAD
    + "<<!-- -->/script>'; document.body.append(s)</script>",
    f'<svg><title><img src=x onerror="{BAD}"></title></svg>',
    "<script>const n = 'http://www.w3.org/2000/svg', v = document.createElementNS(n, 'svg'), s = document.createElementNS(n, 'style');"
    f"const i = document.createElement('img'); i.setAttribute('src', 'x'); i.setAttribute('onerror', '{BAD}');"
    "s.append(i); v.append(s); document.body.append(v)</script>",
    "<script>" + SPLICE % 'meta http-equiv=refresh content="0;url=http://nav.site.test/"' + "</script>",
    "<script>" + SPLICE % 'iframe src="http://nav.site.test/"' + "</script>",
]


@BROWSER_PACK
@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_hostile_page_runs_and_opens_nothing_once_saved(tmp_path: Path) -> None:
    """Captured by the real worker, then opened from the disk as the user would."""

    from playwright.async_api import async_playwright

    ends = ["", "<script>document.head.remove()</script>",
            "<script>document.documentElement.insertBefore(document.body, document.head)</script>"]
    cases = [f"<body>hi{body}{end}" for body in HOSTILE for end in ends]
    site = Site({f"/{n}": (200, HTML, case.encode()) for n, case in enumerate(cases)})
    three = asyncio.Semaphore(3)

    async def captured(number: int) -> str:
        async with three:
            return (await capture(site, tmp_path, f"/{number}"))[0]

    texts = await asyncio.gather(*map(captured, range(len(cases))))
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        for number, text in enumerate(texts):
            assert "hi" in text
            saved = tmp_path / f"{number}.html"
            (tmp_path / "raw.html").write_text(text)
            saved.write_bytes(b"".join(inert_html(tmp_path / "raw.html")))
            page, asked = await browser.new_page(), []

            async def refuse(route) -> None:
                asked.append(route.request.url)
                await route.abort()

            await page.route("http*://**/*", refuse)
            await page.goto(saved.as_uri())
            await page.wait_for_timeout(150)
            assert (await page.title(), asked, page.url) == ("", [], saved.as_uri()), cases[number]
            await page.close()
        await browser.close()


@BROWSER_PACK
@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize(("target", "reason"), [
    ("http://inside.private/x", "HTTP 403"), ("http://u:secretpass@www.site.test/x", "refused"),
    ("/denied", "HTTP 403"), ("BLOB", "moved"), ("LYING BLOB", "moved"),
])
async def test_a_page_that_moves_to_something_else_is_not_the_result(tmp_path: Path, target: str, reason: str) -> None:
    to = "URL.createObjectURL(new Blob(['<p>made here</p>'], {type: 'text/html'}))" if "BLOB" in target else repr(target)
    if target == "LYING BLOB":  # it answers for the browser when it is asked
        lie = "window.eval = (e => c => String(c).includes(`location.protocol`) ? `https:` : e(c))(window.eval)"
        to = to.replace("made here", f"made here</p><scr' + 'ipt>{lie}</scr' + 'ipt><p>")
    body = f"<p>GOOD</p><script>setTimeout(() => {{ location = {to} }}, 300)</script>".encode()
    with pytest.raises(FetchError, match=reason):
        await capture(Site({"/start": (200, HTML, body), "/denied": (403, HTML, b"denied")}), tmp_path)


@BROWSER_PACK
@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_page_may_move_to_another_page_at_any_moment(tmp_path: Path) -> None:
    """Also while the worker asks the page something. An answer without a page (204) moves nothing."""

    delays = (400, 450, 500, 550, 600)
    pages = {f"/{ms}": (200, HTML, f"<p>first</p><script>setTimeout(() => {{ location = '/next' }}, {ms})</script>".encode())
             for ms in delays}
    pages |= {"/stays": (200, HTML, b"<p>STAYS</p><script>setTimeout(() => { location = '/none' }, 300)</script>"),
              "/hops": (200, HTML, b"<p>STAYS</p><script>setTimeout(() => { location = '/hop' }, 300)</script>"),
              "/hop": (302, {"Location": "/none"}, b""), "/none": (204, {}, b""), "/next": (200, HTML, b"<p>NEXT</p>")}
    site, three = Site(pages), asyncio.Semaphore(3)

    async def captured(path: str) -> tuple:
        async with three:
            text, _copy, incomplete = await capture(site, tmp_path, path)
            return "NEXT" in text, "STAYS" in text, incomplete

    moved = await asyncio.gather(*(captured(f"/{ms}") for ms in delays), captured("/stays"), captured("/hops"))
    assert moved == [(True, False, None)] * len(delays) + [(False, True, None)] * 2


@BROWSER_PACK
@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_page_that_is_left_is_not_waited_for(tmp_path: Path) -> None:
    """Its open request never ends for the browser: the next page took the whole time limit (A3-1)."""

    first = b"<script>fetch('http://slow.site.test/x'); setTimeout(() => { location = '/next' }, 300)</script>"
    site = Site({"/start": (200, HTML, first), "/next": (200, HTML, b"<p>NEXT</p>")})
    vetted = site.vetted

    async def slow(host: str, port: int) -> tuple[str, int]:
        await asyncio.sleep(30 if host == "slow.site.test" else 0)
        return await vetted(host, port)

    site.vetted = slow
    text, _copy, incomplete = await capture(site, tmp_path, seconds=20)
    assert "NEXT" in text and incomplete is None


@BROWSER_PACK
@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_page_is_recorded_under_its_own_address(tmp_path: Path, monkeypatch) -> None:
    """Also when it moves just after it was read (S3-3)."""

    late = tmp_path / "worker.py"
    source = browser_fetch.WORKER.read_text()
    assert source.count("        copy_problem = None\n") == 1
    late.write_text(source.replace("        copy_problem = None\n", "        copy_problem = None; await asyncio.sleep(1)\n"))
    monkeypatch.setattr(browser_fetch, "WORKER", late)
    first = (b"<x-a></x-a><script>document.querySelector('x-a').attachShadow({mode: 'open'}); Element.prototype.getHTML = () => {"
             b"setTimeout(() => { location = '/next' }, 200); return 'FIRST' }</script>")

    async def use(result: BrowserResult) -> tuple[str, str]:
        return result.url, result.path.read_text()

    url, text = await browse(
        pack(), "http://www.site.test/start", vetted=Site({"/start": (200, HTML, first), "/next": (200, HTML, b"NEXT")}).vetted,
        check_first=True, filename=None, expect_file=False, budget=Budget(10**9), scratch=tmp_path / "scratch", use=use, capture=True)
    assert (url.rpartition("/")[2], "NEXT" in text, "FIRST" in text) == ("start", False, True)


@BROWSER_PACK
@pytest.mark.asyncio
async def test_only_a_move_is_asked_again(monkeypatch) -> None:
    from playwright.async_api import Error

    from app.browser_worker import Job

    job, calls = Job({}), []
    job.deadline = time.monotonic() + 3

    async def call(text: str) -> str:
        calls.append(text)
        if len(calls) == 1:
            raise Error(text)
        return "answer"

    assert await job.ask(call, "Page.evaluate: Execution context was destroyed, most likely because of a navigation") == "answer"
    calls.clear()
    with pytest.raises(Error, match="closed"):  # the browser is gone
        await job.ask(call, "Page.evaluate: Target page, context or browser has been closed")


@BROWSER_PACK
@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_file_sent_to_the_browser_is_not_a_blank_page(tmp_path: Path) -> None:
    headers = HTML | {"Content-Disposition": "attachment"}
    with pytest.raises(FetchError):
        await capture(Site({"/start": (200, headers, b"<p>file</p>")}), tmp_path)


@BROWSER_PACK
@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_redirect_by_script_and_web_components_are_captured(tmp_path: Path) -> None:
    shadow = (b"<html lang=en><body><script>location.search || location.replace('/start?2')</script><x-a><i>light</i></x-a>"
              b"<script>const one = document.querySelector('x-a').attachShadow({mode: 'open'}); one.innerHTML = '<p>SHADOW</p><x-b></x-b>';"
              b"one.querySelector('x-b').attachShadow({mode: 'open'}).innerHTML = '<p>DEEP</p>'</script>")
    text, _copy, incomplete = await capture(Site({"/start": (200, HTML, shadow), "/start?2": (200, HTML, shadow)}), tmp_path)
    (tmp_path / "raw.html").write_text(text)
    out = b"".join(inert_html(tmp_path / "raw.html")).decode()
    assert '<html lang="en">' in out and "SHADOW" in out and "DEEP" in out and "<i>light</i>" in out and incomplete is None


@BROWSER_PACK
@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize(("style", "inside", "boxed"), [
    ("html{height:100%;overflow:hidden} body{height:100%;overflow-y:auto}", "", True),
    ("html,body{height:100%;overflow:auto}", "", True), ("html,body{height:100%} body{overflow:auto}", "", False),
    ("", "<div style='height:100vh;overflow-y:auto'>", True), ("", "<div>", False),
])
async def test_a_part_that_scrolls_by_itself_is_reported(tmp_path: Path, style: str, inside: str, boxed: bool) -> None:
    tall = "<p style='height:9000px'>x</p>"
    if inside:  # a web component; a form field may have the same name as its root
        tall = ("<form><input name=shadowRoot></form><x-a></x-a><script>document.querySelector('x-a').attachShadow({mode: 'open'})"
                f".innerHTML = `{inside}{tall}</div>`</script>")
    page = f"<!doctype html><style>{style}</style><body>{tall}".encode()

    async def use(result: BrowserResult) -> bool:
        return result.boxed

    assert boxed is await browse(
        pack(), "http://www.site.test/start", vetted=Site({"/start": (200, HTML, page)}).vetted, check_first=True, filename=None,
        expect_file=False, budget=Budget(10**9), scratch=tmp_path / "scratch", use=use, capture=True)


DONE = HEAD.encode() + b"<p>done</p>"
PAGE = len(HEAD) + 15 + len("finished\n\n")  # what a page of Capturing and its text cost
TEXT = len("s\n\n")  # the text of the server's page


def saved_source(tmp_path: Path, leaf: str) -> str:
    folder = tmp_path / "raw" / "a.org"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / leaf).write_bytes(b"<html>source</html>")
    return f"raw/a.org/{leaf}"


def files(tmp_path: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in (tmp_path / "raw" / "a.org").iterdir()}


@pytest.mark.parametrize("leaf", ["page.html", "index"])
def test_the_page_is_saved_beside_the_servers_file(tmp_path: Path, leaf: str) -> None:
    source, html, copy = saved_source(tmp_path, leaf), tmp_path / "h", tmp_path / "c"
    html.write_text("<p>done</p>")
    copy.write_bytes(b"mhtml")
    stem, charged = leaf.removesuffix(".html"), []
    page = publish(tmp_path, source, html, copy, "D1", limit=1000, affordable=charged.append)
    assert files(tmp_path) == {leaf: b"<html>source</html>", f"{stem}.page.html": DONE,
                               f"{stem}.mhtml": b"mhtml"}
    assert (page.html.path, page.html.size, charged) == (f"raw/a.org/{stem}.page.html", len(DONE), [len(DONE) + 5])


@pytest.mark.parametrize("leaf", ["a" * 56, "a" * 51 + ".html", "a" * 55 + "-1000.html", "ab." * 18 + "c"])
def test_long_names_keep_the_limit_with_every_suffix(tmp_path: Path, leaf: str) -> None:
    source, html = saved_source(tmp_path, leaf), tmp_path / "h"
    html.write_text("<p>done</p>")
    for number in (1, 2):
        page = publish(tmp_path, source, html, html, "D1", limit=1000, affordable=lambda n: None)
        for file, suffix in ((page.html, ".page.html"), (page.copy, ".mhtml")):
            name = file.path.rpartition("/")[2]
            first = name if number == 1 else name.replace("-2.", ".")
            assert name.endswith(suffix if number == 1 else {".page.html": ".page-2.html", ".mhtml": "-2.mhtml"}[suffix])
            assert len(first) + len("-1000") + len(".md") <= 64 and first.startswith(("a" * 40, "ab.ab."))
    assert len(files(tmp_path)) == 5 and files(tmp_path)[leaf] == b"<html>source</html>"


def test_no_existing_file_is_replaced_and_only_our_own_is_discarded(tmp_path: Path) -> None:
    source, html = saved_source(tmp_path, "page.html"), tmp_path / "h"
    html.write_text("<p>done</p>")
    (tmp_path / "raw/a.org/page.page.html").write_bytes(b"mine")
    page = publish(tmp_path, source, html, None, "D1", limit=1000, affordable=lambda n: None)
    assert page.html.path == "raw/a.org/page.page-2.html" and page.copy is None
    assert files(tmp_path)["page.page.html"] == b"mine"
    (tmp_path / page.html.path).write_bytes(b"edited")
    discard(tmp_path, page.html, page.copy)
    assert files(tmp_path)["page.page-2.html"] == b"edited"


def test_no_room_or_too_large_leaves_the_source_alone(tmp_path: Path) -> None:
    source, html = saved_source(tmp_path, "page.html"), tmp_path / "h"
    html.write_text("<p>done</p>")

    def broke(amount: int) -> None:
        raise FetchError("run download budget exhausted")

    for options in ({"limit": 5, "affordable": lambda n: None}, {"limit": 1000, "affordable": broke}):
        with pytest.raises(FetchError):
            publish(tmp_path, source, html, html, "D1", **options)
        assert files(tmp_path) == {"page.html": b"<html>source</html>"}


@pytest.mark.parametrize("fault", ["name", "write", "size"])
def test_a_lost_copy_costs_neither_the_page_nor_bytes(tmp_path: Path, monkeypatch, fault: str) -> None:
    source, html, copy = saved_source(tmp_path, "page.html"), tmp_path / "h", tmp_path / "c"
    html.write_text("<p>done</p>")
    copy.write_bytes(b"mhtml" * (1 if fault != "size" else 1000))
    broken = "commit" if fault == "name" else "write"
    really = getattr(page_capture._PartFile, broken)

    def breaks(part, *data):
        if part.name.endswith(".mhtml") and fault != "size":
            raise FetchError("could not save the file: no free name") if fault == "name" else OSError(28, "No space left")
        return really(part, *data)

    monkeypatch.setattr(page_capture._PartFile, broken, breaks)
    page = publish(tmp_path, source, html, copy, "D1", limit=1000, affordable=lambda n: None)
    assert files(tmp_path) == {"page.html": b"<html>source</html>", "page.page.html": DONE}
    assert page.copy is None and page.copy_problem == {
        "name": "could not save the file: no free name", "write": "it could not be written", "size": "it is over the 100 MB limit"}[fault]


@pytest.mark.asyncio
async def test_an_unexpected_fault_ends_the_capture_not_the_download(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path, page_capture=True)

    async def broken(*args, **options):
        raise AssertionError("we should not get here!")  # as html.parser says it

    manager = DownloadManager(settings, {}, browse=broken, fetcher=server_fetcher({"/page.html": (200, {}, b"<html>s</html>")}))
    record = await run(manager, store, records, request(records, "http://files.test/page.html").id)
    assert (record.state, record.path) == ("downloaded", "raw/files.test/page.html")
    assert record.capture_warning == "The full page could not be captured: unexpected error"


class Capturing:
    def __init__(self, tmp_path: Path, problem: str | None = None) -> None:
        self.file, self.problem, self.calls = tmp_path / "captured", problem, 0

    async def __call__(self, browser, url, **options):
        self.calls += 1
        assert options["capture"] is True
        if self.problem:
            raise FetchError(self.problem)
        self.file.write_text("<p>finished</p>")
        return await options["use"](BrowserResult(url, self.file, self.file, "the page is longer than 100 screens"))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["captured", "failed", "off", "file"])
async def test_a_page_is_captured_only_when_wanted(tmp_path: Path, monkeypatch, case: str) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, folder="raw", page_capture=case != "off")
    store.replace_coding_policy(policy)
    browser = Capturing(tmp_path, "the page took too long" if case == "failed" else None)
    path = "/paper.pdf" if case == "file" else "/page.html"
    manager = DownloadManager(settings, {}, browse=browser, fetcher=server_fetcher({path: (200, {}, b"<html>s</html>")}))
    record = await run(manager, store, records, request(records, f"http://files.test{path}").id)
    status = render_status([record]).decode()
    assert record.state == "downloaded" and browser.calls == (case in ("captured", "failed"))
    if case == "captured":
        assert (record.path, record.capture["source"]["path"]) == ("raw/files.test/page.page.html", "raw/files.test/page.html")
        assert '"incomplete": "the page is longer than 100 screens"' in status and "page.mhtml" in status
        assert records.load().run_bytes == {"1": 14 + PAGE + 15}
    else:
        assert record.capture is None and len(list((store.project_path / "raw/files.test").iterdir())) == 2  # and its text
        assert ("The full page could not be captured: the page took too long" in status) is (case == "failed")
    assert records.load().reservations == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["record", "cancelled"])
async def test_a_page_without_its_record_leaves_the_servers_file_and_no_charge(tmp_path: Path, monkeypatch, fault) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, folder="raw", page_capture=True)
    store.replace_coding_policy(policy)
    manager = DownloadManager(settings, {}, browse=Capturing(tmp_path),
                              fetcher=server_fetcher({"/page.html": (200, {}, b"<html>s</html>")}))
    folder = store.project_path / "raw/files.test"
    really_publish, really_update = page_capture.publish, DownloadStore.update

    def published(*args, **options):
        made = really_publish(*args, **options)
        (folder / "page.html").write_bytes(b"edited by the user")
        if fault == "cancelled":
            for task in manager._tasks:
                task.get_loop().call_soon_threadsafe(task.cancel)
            time.sleep(0.2)
        return made

    def update(self, rid, **changes):
        if fault == "record" and changes.get("capture"):
            raise StorageError("disk full")
        return really_update(self, rid, **changes)

    monkeypatch.setattr(page_capture, "publish", published)
    monkeypatch.setattr(DownloadStore, "update", update)
    record = await run(manager, store, records, request(records, "http://files.test/page.html").id)
    assert record.path == "raw/files.test/page.html" and record.capture is None
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == {"page.html": b"edited by the user"}
    assert records.load().run_bytes == {"1": 14}


@pytest.mark.asyncio
async def test_a_lost_copy_is_reported_and_refunded(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path, page_capture=True)
    manager = DownloadManager(settings, {}, browse=Capturing(tmp_path),
                              fetcher=server_fetcher({"/page.html": (200, {}, b"<html>s</html>")}))
    really_commit = page_capture._PartFile.commit

    def commit(part):
        if part.name.endswith(".mhtml"):
            raise FetchError("could not save the file: no free name")
        return really_commit(part)

    monkeypatch.setattr(page_capture._PartFile, "commit", commit)
    record = await run(manager, store, records, request(records, "http://files.test/page.html").id)
    assert record.path == "raw/files.test/page.page.html" and record.capture["copy"] is None
    assert record.capture_warning == "The .mhtml copy could not be saved: could not save the file: no free name"
    assert "no free name" in render_status([record]).decode() and records.load().run_bytes == {"1": 14 + PAGE}


@pytest.mark.asyncio
@pytest.mark.parametrize("known", [True, False])
async def test_a_page_whose_record_did_reach_the_disk_keeps_its_files(tmp_path: Path, monkeypatch, known: bool) -> None:
    """The save reports an error after the write (DL2-6). When the record cannot even be read, the
    files stay too: a record could name a missing one."""

    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path, page_capture=True)
    manager = DownloadManager(settings, {}, browse=Capturing(tmp_path),
                              fetcher=server_fetcher({"/page.html": (200, {}, b"<html>s</html>")}))
    really_update, really_get = DownloadStore.update, DownloadStore.get
    unreadable: list[bool] = []

    def update(self, rid, **changes):
        record = really_update(self, rid, **changes)
        if changes.get("capture"):
            if not known:
                unreadable.append(True)
            raise StorageError("the folder could not be synced")
        return record

    def get(self, rid):
        if unreadable:
            unreadable.clear()
            raise StorageError("unreadable")
        return really_get(self, rid)

    monkeypatch.setattr(DownloadStore, "update", update)
    monkeypatch.setattr(DownloadStore, "get", get)
    await run(manager, store, records, request(records, "http://files.test/page.html").id)
    record = records.get("D1")
    assert record.state == "downloaded" and record.path == "raw/files.test/page.page.html"
    for file in (record.path, record.capture["copy"]["path"], record.capture["source"]["path"]):
        assert (store.project_path / file).is_file()
    assert records.load().run_bytes == {"1": 14 + PAGE + 15}


@pytest.mark.asyncio
async def test_a_waiting_capture_holds_up_no_other_download(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path, page_capture=True)
    opened, finish = asyncio.Event(), asyncio.Event()
    plain = Capturing(tmp_path)

    async def slow(*args, **options):
        opened.set()
        await finish.wait()
        return await plain(*args, **options)

    manager = DownloadManager(settings, {}, browse=slow, fetcher=server_fetcher(
        {"/a.html": (200, {}, b"<html>s</html>"), "/b.html": (200, {}, b"<html>s</html>"), "/c.pdf": (200, {}, b"%PDF-1.7")}))
    pages = [request(records, f"http://files.test/{name}.html").id for name in "ab"]  # two: the limit per site
    for rid in pages:
        manager._enqueue(store.project.id, store.project_path, records, rid)
    await asyncio.wait_for(opened.wait(), 10)
    while None in [records.get(rid).path for rid in pages]:  # both pages have their source
        await asyncio.sleep(0.01)
    pdf = request(records, "http://files.test/c.pdf").id
    manager._enqueue(store.project.id, store.project_path, records, pdf)
    end = time.monotonic() + 10
    while records.get(pdf).state != "downloaded" and time.monotonic() < end:
        await asyncio.sleep(0.01)
    states = [records.get(rid).state for rid in (pdf, *pages)]
    finish.set()
    await manager.idle()
    assert states == ["downloaded", "downloading", "downloading"]
    assert [records.get(rid).capture is not None for rid in pages] == [True, True]
    assert records.load().reservations == {}


@pytest.mark.asyncio
async def test_a_stop_during_or_after_a_capture_charges_what_is_kept(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path, page_capture=True)
    stops: list[bytes] = []
    really_update = DownloadStore.update

    def update(self, rid, **changes):
        if changes.get("capture"):
            stops.append(self.path.read_bytes())  # charged for the page, which has no record yet
        record = really_update(self, rid, **changes)
        if changes.get("capture"):
            stops.append(self.path.read_bytes())
        return record

    monkeypatch.setattr(DownloadStore, "update", update)
    manager = DownloadManager(settings, {}, browse=Capturing(tmp_path),
                              fetcher=server_fetcher({"/page.html": (200, {}, b"<html>s</html>")}))
    await run(manager, store, records, request(records, "http://files.test/page.html").id)
    for stop, (name, charged) in zip(stops, (("page.html", 14), ("page.page.html", 14 + PAGE + 15)), strict=True):
        records.path.write_bytes(stop)
        DownloadManager(settings, {}).recover(store.root)
        assert (records.get("D1").state, records.get("D1").path) == ("downloaded", f"raw/files.test/{name}")
        assert (records.load().run_bytes, records.load().reservations) == ({"1": charged}, {})
        # The setting promised a full page: a stop before it was saved is said (A7).
        assert ("Delibra stopped" in (records.get("D1").capture_warning or "")) is (name == "page.html")


@pytest.mark.parametrize("capture", [{}, [], "x", {"source": "x", "copy": None, "incomplete": None},
                                     {"source": None, "copy": {"path": 1}, "incomplete": None},
                                     {"source": None, "copy": None, "incomplete": 5}])
def test_a_malformed_capture_makes_the_records_unreadable_not_the_panel_fail(tmp_path: Path, capture) -> None:
    _store, records, _settings = project_with(tmp_path)
    request(records, "http://files.test/page.html")
    data = json.loads(records.path.read_text())
    data["requests"][0]["capture"] = capture
    records.path.write_text(json.dumps(data))
    with pytest.raises(StorageError):
        records.load()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["edited", "moved"])
async def test_a_changed_original_is_not_linked_as_the_servers(tmp_path: Path, monkeypatch, change: str) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path, page_capture=True)
    manager = DownloadManager(settings, {}, browse=Capturing(tmp_path),
                              fetcher=server_fetcher({"/page.html": (200, {}, b"<html>s</html>")}))
    original, really_publish = store.project_path / "raw/files.test/page.html", page_capture.publish

    def published(*args, **options):
        made = really_publish(*args, **options)
        if change == "edited":
            original.write_bytes(b"edited by the user")
        else:
            original.unlink()
        return made

    monkeypatch.setattr(page_capture, "publish", published)
    record = await run(manager, store, records, request(records, "http://files.test/page.html").id)
    assert record.path == "raw/files.test/page.page.html" and record.capture["source"] is None
    assert "changed or moved during the capture" in record.capture_warning
    assert '"source": null' in render_status([record]).decode()
    assert not original.exists() or original.read_bytes() == b"edited by the user"


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "body", "retry", "capture", "calls"), [
    (200, b"<html>s</html>", True, True, ["capture"]),  # a page, as expected
    (403, b"", True, True, ["retry"]),  # refused: one retry, whose result is not opened again
    (403, b"", False, True, []), (200, b"<html>s</html>", True, False, []),
])
async def test_the_hidden_browser_runs_at_most_once(tmp_path: Path, monkeypatch, status, body, retry, capture, calls) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path, browser_retry=retry, page_capture=capture)
    seen: list[str] = []

    async def browser(_browser, url, **options):
        seen.append("capture" if options.get("capture") else "retry")
        page = tmp_path / "page"
        page.write_text("<html>finished</html>")
        return await options["use"](BrowserResult(url, page))

    manager = DownloadManager(settings, {}, browse=browser, fetcher=server_fetcher({"/page.html": (status, {}, body)}))
    record = await run(manager, store, records, request(records, "http://files.test/page.html").id)
    assert seen == calls and (record.capture is not None) is (calls == ["capture"])
    assert record.state == ("failed" if status == 403 and not retry else "downloaded")


def test_all_three_files_can_be_fetched_as_attachments_from_this_machine(tmp_path: Path) -> None:
    app, project, records = downloads_app(tmp_path)
    add(records, "https://a.org/p.html", state="downloaded")
    folder = Path(project.path) / "raw/a.org"
    folder.mkdir(parents=True)
    names = {"finished": "p.page.html", "copy": "p.mhtml", "original": "p.html"}
    for part, name in names.items():
        (folder / name).write_text(f"<script>{part}</script>")
    records.update("D1", path="raw/a.org/p.page.html", capture={
        "source": {"path": "raw/a.org/p.html"}, "copy": {"path": "raw/a.org/p.mhtml"}, "incomplete": None})
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        links = re.findall(r'href="([^"]+/page/\w+)"', client.get(f"{base(project)}/downloads").text)
        answers = [client.get(link) for link in links]
        assert client.get(links[0].replace("D1", "D9")).status_code == 404
        elsewhere = [client.get(link, headers={"Sec-Fetch-Site": "cross-site"}) for link in links]
        assert [(answer.status_code, b"script" in answer.content) for answer in elsewhere] == [(403, False)] * 3
        records.update("D1", capture=records.get("D1").capture | {"source": None})
        assert client.get(links[2]).status_code == 404
        assert "server's original" not in client.get(f"{base(project)}/downloads").text
    assert [answer.text for answer in answers] == [f"<script>{part}</script>" for part in names]
    for answer in answers:
        assert answer.headers["content-disposition"].startswith("attachment")
        assert answer.headers["content-type"] == "application/octet-stream"
        assert "sandbox" in answer.headers["content-security-policy"]
    with TestClient(app, base_url="http://localhost", client=("192.168.1.9", 5000)) as client:
        assert {client.get(link).status_code for link in links} == {403}


@pytest.mark.parametrize(("folder", "path"), [(".git", ".git/config"), (".delibra", ".delibra/downloads/requests.json"),
                                              ("src", "src/.env"), (".", "./src/.env"), ("", "/src/.env"), ("raw", 5)])
def test_a_record_cannot_name_its_own_folder_to_reach_a_file(tmp_path: Path, folder: str, path: object) -> None:
    app, project, records = downloads_app(tmp_path)
    add(records, "https://a.org/p.html", state="downloaded")
    for name in (".git/config", "src/.env"):
        (Path(project.path) / name).parent.mkdir(parents=True, exist_ok=True)
        (Path(project.path) / name).write_text("private")
    records.update("D1", folder=folder, capture={"source": {"path": path if folder != "raw" else "raw/x"}, "copy": None, "incomplete": None})
    records.update("D1", path=path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        for part in ("finished", "original"):
            assert client.get(f"{base(project)}/downloads/D1/page/{part}").status_code in (404, 422)


@pytest.mark.parametrize("path", [".env", ".git/config", ".delibra/downloads/requests.json", "", ".", "raw/a.org/p.pdf",
                                  "other/p.html", "raw/../other/p.html", "raw/../other/p.mhtml"])
def test_a_record_cannot_name_another_project_file(tmp_path: Path, path: str) -> None:
    app, project, records = downloads_app(tmp_path)
    add(records, "https://a.org/p.html", state="downloaded")
    for name in (".env", ".git/config", "raw/a.org/p.pdf", "other/p.html", "other/p.mhtml"):
        file = Path(project.path) / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("private")
    records.update("D1", path=path, capture={"source": {"path": path}, "copy": {"path": path}, "incomplete": None})
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        for part in ("finished", "copy", "original")[: 2 if path.endswith(".pdf") else 3]:
            answer = client.get(f"{base(project)}/downloads/D1/page/{part}")
            assert answer.status_code in (404, 422) and "private" not in answer.text
