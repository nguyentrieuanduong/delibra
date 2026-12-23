"""Full-page capture (DL2): complete, bounded, inert, and never worse than the source."""

from __future__ import annotations

import asyncio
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
from app.page_capture import discard, inert_html, publish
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
    return b"".join(inert_html(path)).decode()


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
                 "<table><tr><td>1</td></tr></table>", '<a href="https://b.org/f">[frame: https://b.org/f]</a>',
                 "Content-Security-Policy"):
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
    assert files(tmp_path) == {leaf: b"<html>source</html>", f"{stem}.page.html": b"<p>done</p>",
                               f"{stem}.mhtml": b"mhtml"}
    assert (page.html.path, page.html.size, charged) == (f"raw/a.org/{stem}.page.html", 11, [16])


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
    copy.write_bytes(b"mhtml" * (1 if fault != "size" else 100))
    broken = "commit" if fault == "name" else "write"
    really = getattr(page_capture._PartFile, broken)

    def breaks(part, *data):
        if part.name.endswith(".mhtml") and fault != "size":
            raise FetchError("could not save the file: no free name") if fault == "name" else OSError(28, "No space left")
        return really(part, *data)

    monkeypatch.setattr(page_capture._PartFile, broken, breaks)
    page = publish(tmp_path, source, html, copy, "D1", limit=50, affordable=lambda n: None)
    assert files(tmp_path) == {"page.html": b"<html>source</html>", "page.page.html": b"<p>done</p>"}
    assert page.copy is None and page.copy_problem == {
        "name": "could not save the file: no free name", "write": "it could not be written", "size": "it is over the 100 MB limit"}[fault]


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
        assert records.load().run_bytes == {"1": 14 + 2 * 15}
    else:
        assert record.capture is None and len(list((store.project_path / "raw/files.test").iterdir())) == 1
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
    assert "no free name" in render_status([record]).decode() and records.load().run_bytes == {"1": 14 + 15}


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
    assert records.load().run_bytes == {"1": 14 + 2 * 15}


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
    for stop, (name, charged) in zip(stops, (("page.html", 14), ("page.page.html", 14 + 2 * 15)), strict=True):
        records.path.write_bytes(stop)
        DownloadManager(settings, {}).recover(store.root)
        assert (records.get("D1").state, records.get("D1").path) == ("downloaded", f"raw/files.test/{name}")
        assert (records.load().run_bytes, records.load().reservations) == ({"1": charged}, {})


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
