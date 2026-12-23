"""DL1's gate: a page in the hidden browser reaches public addresses only, through its own proxy."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import psutil
import pytest

from app import browser_fetch
from app.browser_fetch import Browser, browse
from app.browser_proxy import JobProxy
from app.download_fetch import FetchError
from tests.platform_marks import BROWSER_PACK
from tests.test_download_fetch import Budget

pytestmark = [pytest.mark.browser, pytest.mark.asyncio]


class Site:
    """One local server playing the public site; its other routes stand for private services."""

    def __init__(self, pages: dict[str, tuple[int, dict[str, str], bytes]], *, pause: float = 0) -> None:
        hits = self.hits = []
        self.asked: list[tuple[str, int]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                hits.append((self.headers.get("Host", ""), self.path))
                status, headers, body = pages.get(self.path, (404, {}, b""))
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                half = len(body) // 2 if pause else 0
                self.wfile.write(body[:half])
                time.sleep(pause)
                self.wfile.write(body[half:])

            do_POST = do_GET

            def log_message(self, *args: object) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    async def vetted(self, host: str, port: int) -> tuple[str, int]:
        self.asked.append((host, port))
        if not host.endswith("site.test"):  # stands for any name with a non-public address
            raise FetchError("the host resolves to a non-public address")
        return "127.0.0.1", self.port


def pack() -> Browser:
    """The browser under test: Playwright of the test environment, or a real installation of the
    pack when DELIBRA_TEST_BROWSER_HOME names its Delibra home (the gate, DL1 Task 3)."""

    if home := os.environ.get("DELIBRA_TEST_BROWSER_HOME"):
        from app import browser_env

        found = browser_env.installed(Path(home))
        assert found is not None, "no current browser pack is installed there"
        return found
    import playwright

    root = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or Path.home() / (
        "Library/Caches/ms-playwright" if sys.platform == "darwin" else ".cache/ms-playwright"))
    assert playwright and root.is_dir()
    return Browser(Path(sys.executable), root)


HTML = {"Content-Type": "text/html"}


@pytest.fixture(autouse=True)
def short_settle(monkeypatch) -> None:
    monkeypatch.setattr(browser_fetch, "SETTLE_SECONDS", 2)


async def visit(site: Site, tmp_path: Path, path: str = "/start", *, expect_file: bool = False,
                check_first: bool = True, budget: Budget | None = None, **more) -> bytes:
    async def use(result) -> bytes:
        return result.path.read_bytes()

    return await browse(pack(), f"http://www.site.test{path}", vetted=site.vetted, check_first=check_first,
                        filename=None, expect_file=expect_file, budget=budget or Budget(10**9),
                        scratch=tmp_path / "scratch", use=use, **more)


def leftovers(tmp_path: Path) -> list[str]:
    found = []
    for process in psutil.process_iter():
        try:
            if str(tmp_path) in " ".join(process.cmdline()):
                found.append(process.name())
        except (psutil.Error, SystemError):  # psutil 7.2 raises the second for a process that is ending
            continue
    return found


@BROWSER_PACK
async def test_page_requests_to_other_addresses_never_arrive(tmp_path: Path) -> None:
    private = Site({})
    inside = f"127.0.0.1:{private.port}"
    page = f"""<img src="/logo"><img src="http://{inside}/image"><iframe src="http://{inside}/frame"></iframe>
      <img src="http://inside.private/name"><link rel="preconnect" href="http://{inside}">
      <script>
        fetch("http://{inside}/fetch", {{mode: "no-cors"}}).catch(() => 0);
        fetch("http://localhost:{private.port}/localhost", {{mode: "no-cors"}}).catch(() => 0);
        for (const to of ["ws://{inside}/socket", "ws://socket.private/s", "wss://tls.private/s"])
          try {{ new WebSocket(to) }} catch (e) {{}}
        navigator.sendBeacon("http://{inside}/beacon", "x");
        window.open("http://{inside}/popup"); window.open("http://www.site.test/popup");
      </script><a id="link" target="_blank" href="/popup"></a>
      <form id="form" target="_blank" action="/popup"></form>
      <script>link.click(); form.submit();</script>ok""".encode()
    site = Site({"/start": (200, HTML, page)})
    assert b"ok" in await visit(site, tmp_path)
    assert private.hits == []
    # On the allowed ports a socket is refused by its address, before any TLS begins.
    assert {("socket.private", 80), ("tls.private", 443)} <= set(site.asked)
    assert ("www.site.test", "/logo") in site.hits  # its own public requests work
    assert ("www.site.test", "/popup") not in site.hits
    assert not list((tmp_path / "scratch").iterdir())
    assert leftovers(tmp_path) == []


@BROWSER_PACK
@pytest.mark.parametrize("answer", [
    (302, {"Location": "http://10.0.0.5/x"}, b""),
    (302, {"Location": "http://www.site.test/x?mail=a@b.org"}, b""),
    (200, HTML, b"<script>location = 'http://127.0.0.1/x'</script>"),
    (200, HTML, b"<meta http-equiv=refresh content='0;url=http://www.site.test/run.exe'>"),
])
async def test_every_navigation_gets_the_url_checks(tmp_path: Path, answer) -> None:
    site = Site({"/start": answer})
    if answer[0] == 302:
        with pytest.raises(FetchError, match="redirect refused"):
            await visit(site, tmp_path, check_first=False)
    else:
        # The page is kept when it could be read before it tried to leave.
        try:
            await visit(site, tmp_path, check_first=False)
        except FetchError as exc:
            assert "refused" in exc.reason
    assert {path for _host, path in site.hits} <= {"/start", "/favicon.ico"}


@BROWSER_PACK
async def test_six_hops_are_one_too_many(tmp_path: Path) -> None:
    site = Site({f"/{n}": (302, {"Location": f"/{n + 1}"}, b"") for n in range(8)})
    with pytest.raises(FetchError, match="too many redirects"):
        await visit(site, tmp_path, "/0")
    assert "/6" not in {path for _host, path in site.hits}


@BROWSER_PACK
async def test_an_override_covers_only_the_first_address(tmp_path: Path) -> None:
    site = Site({"/a@b.org": (302, {"Location": "/c@d.org"}, b"")})
    with pytest.raises(FetchError, match="redirect refused: email"):
        await visit(site, tmp_path, "/a@b.org", check_first=False)
    with pytest.raises(FetchError, match="^refused: email"):
        await visit(site, tmp_path, "/a@b.org")
    assert "/c@d.org" not in {path for _host, path in site.hits}


@BROWSER_PACK
async def test_a_file_behind_a_script_check_is_downloaded(tmp_path: Path) -> None:
    site = Site({
        "/start": (403, HTML, b"<script>setTimeout(() => location = '/paper.pdf', 300)</script>"),
        "/paper.pdf": (200, {"Content-Type": "application/pdf"}, b"%PDF-1.7 body"),
    })
    budget = Budget(10**9)
    assert await visit(site, tmp_path, expect_file=True, budget=budget) == b"%PDF-1.7 body"
    assert 10**9 - 10**6 < budget.left < 10**9


@BROWSER_PACK
@pytest.mark.parametrize("start", [
    b"<iframe src='/tool'></iframe>",
    b"<a id=a download='paper.pdf'>x</a><script>a.href = URL.createObjectURL(new Blob(['%PDF-1.7'])); a.click()</script>",
])
async def test_a_file_the_page_itself_did_not_open_is_not_the_result(tmp_path: Path, start: bytes) -> None:
    """Only an address the URL checks allowed may give the file (DL1-16)."""

    site = Site({"/start": (200, HTML, start), "/tool": (
        200, {"Content-Type": "application/octet-stream", "Content-Disposition": "attachment; filename=tool.dmg"}, b"data")})
    with pytest.raises(FetchError, match="the browser received a file from an address Delibra did not check"):
        await visit(site, tmp_path, expect_file=True)
    assert not list((tmp_path / "scratch").iterdir())


@BROWSER_PACK
async def test_a_program_offered_by_a_script_is_never_fetched(tmp_path: Path) -> None:
    site = Site({"/start": (200, HTML, b"<a id=a href='/tool.dmg' download>x</a><script>a.click()</script>"),
                 "/tool.dmg": (200, {"Content-Type": "application/octet-stream"}, b"data")})
    with pytest.raises(FetchError, match=r"executable file type refused \(.dmg\)"):
        await visit(site, tmp_path, expect_file=True)
    assert "/tool.dmg" not in {path for _host, path in site.hits}


@BROWSER_PACK
async def test_a_refusal_counts_also_before_the_browser_reports_its_download() -> None:
    """The order that made the test above fail at times: refused, and no download event yet."""

    from app.browser_worker import Job

    async def goto(*_: object, **__: object) -> None:
        pass

    page = asyncio.get_running_loop().create_future()
    page.set_result(b"the page before it")
    job = Job({"url": "http://www.site.test/start", "expect_file": True, "seconds": 1, "settle": 1, "directory": "/unused"})
    job.page = SimpleNamespace(goto=goto)
    job.responses = [(SimpleNamespace(status=200, headers=HTML, url="http://www.site.test/start"), page)]
    job.refused = True
    with pytest.raises(RuntimeError, match="refused address"):
        await job.fetch()


@BROWSER_PACK
async def test_a_page_cannot_fill_the_disk(tmp_path: Path, monkeypatch) -> None:
    """The allowance counts network bytes; what the page unpacks or makes itself is limited here."""

    monkeypatch.setattr(browser_fetch, "DISK_LIMIT_BYTES", 20_000_000)
    monkeypatch.setattr(browser_fetch, "POLL_SECONDS", 0.02)
    packed = gzip.compress(b"\0" * 90_000_000)
    site = Site({"/start": (200, HTML, b"<a id=a href='/packed' download>x</a><script>a.click()</script>"), "/packed": (
        200, {"Content-Type": "application/octet-stream", "Content-Encoding": "gzip"}, packed)})
    with pytest.raises(FetchError, match="too much disk space"):
        await visit(site, tmp_path, expect_file=True, seconds=20)
    assert leftovers(tmp_path) == [] and not list((tmp_path / "scratch").iterdir())


@BROWSER_PACK
async def test_a_download_is_written_in_the_jobs_folder_only(tmp_path: Path) -> None:
    """Chromium on macOS ignores TMPDIR: files it began elsewhere were not counted, and stayed after a kill."""

    outside = Path(subprocess.check_output(["getconf", "DARWIN_USER_TEMP_DIR"], text=True).strip())
    ours, seen, done = b"%PDF-1.7 written once", set(), threading.Event()

    def look() -> None:  # in a thread: the transfer keeps the event loop busy
        while not done.wait(0.001):
            for path in outside.glob(".org.chromium.*"):  # another test's browser may have files there
                with contextlib.suppress(OSError), open(path, "rb") as file:
                    if file.read(len(ours)) == ours:
                        seen.add(path.name)

    site = Site({"/start": (200, HTML, b"<a id=a href='/get' download>x</a><script>a.click()</script>"),
                 "/get": (200, {"Content-Type": "application/pdf"}, ours + b"x" * 2_000_000)}, pause=0.5)
    looking = threading.Thread(target=look)
    looking.start()
    try:
        assert len(await visit(site, tmp_path, expect_file=True, seconds=20)) == 2_000_000 + len(ours)
    finally:
        done.set()
        looking.join()
    assert seen == set()


@BROWSER_PACK
async def test_a_file_already_given_survives_a_later_refusal(tmp_path: Path) -> None:
    site = Site({"/start": (200, HTML, b"<a id=a href='/get' download>x</a><script>a.click();"
                                       b"setTimeout(() => { location = 'http://www.site.test:8080/thanks' }, 50)</script>"),
                 "/get": (200, {"Content-Type": "application/pdf"}, b"%PDF-1.7 body")})
    assert await visit(site, tmp_path, expect_file=True, seconds=20) == b"%PDF-1.7 body"


@BROWSER_PACK
async def test_an_attachment_the_page_leads_to_is_the_result(tmp_path: Path) -> None:
    site = Site({"/start": (403, HTML, b"<script>location = '/get?x=1#part'</script>"), "/get?x=1": (
        200, {"Content-Type": "application/pdf", "Content-Disposition": "attachment; filename=p.pdf"}, b"%PDF-1.7 body")})
    started = time.monotonic()
    assert await visit(site, tmp_path, expect_file=True, seconds=20) == b"%PDF-1.7 body"
    assert time.monotonic() - started < 15  # the page never loads: the file must not wait for its limit


@BROWSER_PACK
async def test_a_site_that_still_refuses_is_respected(tmp_path: Path) -> None:
    with pytest.raises(FetchError, match="HTTP 403 in the browser"):
        await visit(Site({"/start": (403, HTML, b"no")}), tmp_path, expect_file=True)


@BROWSER_PACK
async def test_limits_stop_the_job_and_leave_nothing(tmp_path: Path, monkeypatch) -> None:
    site = Site({"/start": (200, HTML, b"<script>while(true){}</script>"), "/big": (200, HTML, b"x" * 3_000_000)})
    monkeypatch.setattr(browser_fetch, "GRACE_SECONDS", 1)
    with pytest.raises(FetchError, match="took too long"):
        await visit(site, tmp_path, seconds=3)
    with pytest.raises(FetchError, match="100 MB limit or the run download budget"):
        await visit(site, tmp_path, "/big", budget=Budget(1_000_000), seconds=20)
    monkeypatch.setattr(browser_fetch, "MEMORY_LIMIT_BYTES", 50 * 1024 ** 2)
    with pytest.raises(FetchError, match="too much memory"):
        await visit(site, tmp_path, seconds=20)
    assert leftovers(tmp_path) == [] and not list((tmp_path / "scratch").iterdir())


async def test_a_dead_proxy_means_no_page_and_its_reason_names_no_address(tmp_path: Path, monkeypatch) -> None:
    site = Site({"/start?key=unique-secret": (200, HTML, b"ok")})
    monkeypatch.setattr(JobProxy, "port", property(lambda self: 9))
    with pytest.raises(FetchError) as failed:
        await visit(site, tmp_path, "/start?key=unique-secret", seconds=20)
    assert site.hits == []
    assert "secret" not in failed.value.reason and "site.test" not in failed.value.reason


@pytest.mark.parametrize("broken_call", ["await pw.chromium.launch(", "await self.browser.new_context("])
async def test_a_browser_without_its_sandbox_does_not_start(tmp_path: Path, monkeypatch, broken_call: str) -> None:
    broken = tmp_path / "worker.py"
    source = browser_fetch.WORKER.read_text()
    assert source.count("chromium_sandbox=True") == 1 and "no-sandbox" not in source
    assert source.count(broken_call) == 1  # one way to start, so no second one without the sandbox
    broken.write_text(source.replace(broken_call, "await self.missing("))
    monkeypatch.setattr(browser_fetch, "WORKER", broken)
    site = Site({"/start": (200, HTML, b"ok")})
    with pytest.raises(FetchError):
        await visit(site, tmp_path)
    assert site.hits == [] and leftovers(tmp_path) == []


async def request(port: int, head: str, *, whole: bool = False) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(head.encode() + b"\r\n\r\n")
    await writer.drain()
    try:
        answer = await asyncio.wait_for(reader.read(), 5)
    except ConnectionError:  # an answer cut at the limit
        answer = b""
    writer.close()
    return answer if whole else answer.split(b"\r\n")[0]


async def test_the_proxy_serves_only_its_own_job(tmp_path: Path) -> None:
    site = Site({"/start": (200, HTML, b"ok")})
    async with JobProxy(site.vetted, 10**6) as proxy:
        secret = base64.b64encode(f"job:{proxy.password}".encode()).decode()
        own = f"\r\nHost: www.site.test\r\nProxy-Authorization: Basic {secret}"
        assert b"407" in await request(proxy.port, "GET http://www.site.test/start HTTP/1.1")
        assert b"407" in await request(proxy.port, "CONNECT www.site.test:443 HTTP/1.1\r\nProxy-Authorization: Basic eDp5")
        assert site.hits == []
        assert b"200" in await request(proxy.port, "GET http://www.site.test/start HTTP/1.1" + own)
        for target in ("GET http://www.site.test:8080/start", "CONNECT www.site.test:22", "GET http://inside.private/x",
                       "GET http://u:p@www.site.test/start"):
            assert b"403" in await request(proxy.port, f"{target} HTTP/1.1{own}")
        port = proxy.port
    assert len(site.hits) == 1
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)


async def test_the_address_checked_is_the_address_used(tmp_path: Path) -> None:
    """DNS rebinding: a second lookup would give a private address; there is no second lookup."""

    site, private, asked = Site({"/start": (200, HTML, b"ok")}), Site({"/start": (200, HTML, b"private")}), []

    async def vetted(host: str, port: int) -> tuple[str, int]:
        asked.append(host)
        return "127.0.0.1", site.port

    async with JobProxy(vetted, 10**6) as proxy:
        secret = base64.b64encode(f"job:{proxy.password}".encode()).decode()
        await request(proxy.port, f"GET http://rebind.test/start HTTP/1.1\r\nHost: x\r\nProxy-Authorization: Basic {secret}")
    assert asked == ["rebind.test"] and private.hits == []


async def test_answers_without_a_body_use_up_the_limit(tmp_path: Path) -> None:
    site = Site({"/empty": (204, {"X-Fill": "x" * 400}, b"")})
    async with JobProxy(site.vetted, 4_000) as proxy:
        secret = base64.b64encode(f"job:{proxy.password}".encode()).decode()
        head = f"GET http://www.site.test/empty HTTP/1.1\r\nHost: www.site.test\r\nProxy-Authorization: Basic {secret}"
        answers = [await request(proxy.port, head) for _ in range(20)]
    assert b"204" in answers[0] and b"403" in answers[-1] and len(site.hits) < 10


def allowed(proxy: JobProxy, line: str) -> str:
    secret = base64.b64encode(f"job:{proxy.password}".encode()).decode()
    return f"{line} HTTP/1.1\r\nHost: www.site.test\r\nProxy-Authorization: Basic {secret}"


async def measured(answer: bytes, limit: int, tries: int = 1) -> tuple[int, int, JobProxy]:
    """(bytes the site got, bytes the browser got, the proxy) for plain requests."""

    sent: list[int] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sent.append(len(await reader.readuntil(b"\r\n\r\n")))
        writer.write(answer)
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)

    async def vetted(host: str, port: int) -> tuple[str, int]:
        return "127.0.0.1", server.sockets[0].getsockname()[1]

    async with server, JobProxy(vetted, limit) as proxy:
        line = allowed(proxy, "GET http://www.site.test/")
        got = [await request(proxy.port, line, whole=True) for _ in range(tries)]
        return sum(sent), sum(len(part) for part in got if not part.startswith(b"HTTP/1.1 403")), proxy


async def test_both_directions_together_stay_within_the_allowance() -> None:
    """Delibra writes its own Connection header, so what is sent on is longer than what came in."""

    bare = b"HTTP/1.1 204 No Content\r\n\r\n"
    up, down, proxy = await measured(bare, 10_000)
    assert up + down == proxy.used and down > len(bare)
    for limit in range(up, up + down + 1):
        sent, got, proxy = await measured(bare, limit)
        assert sent + got <= proxy.used <= limit and bool(got) is (limit == up + down)


async def test_headers_that_are_not_passed_on_still_count() -> None:
    long = b"HTTP/1.1 204 No Content\r\nKeep-Alive: " + b"x" * 5_000 + b"\r\n\r\n"
    _up, got, proxy = await measured(long, 12_000, tries=5)
    assert proxy.exhausted and got < 1_000


@pytest.mark.parametrize("at_once", [1, 8])
async def test_nothing_past_the_allowance_is_forwarded(tmp_path: Path, at_once: int) -> None:
    """Headers count before they are sent on, and connections share one allowance."""

    site = Site({"/empty": (204, {"X-Fill": "x" * 400}, b""), "/body": (200, {}, b"y" * 700)})
    for path in ("/empty", "/body"):
        for limit in (100, 1_000):
            async with JobProxy(site.vetted, limit) as proxy:
                line = allowed(proxy, f"GET http://www.site.test{path}")
                answers = await asyncio.gather(*(request(proxy.port, line, whole=True) for _ in range(at_once)))
                # Delibra's own refusals are not the site's bytes.
                got = sum(len(answer) for answer in answers if not answer.startswith(b"HTTP/1.1 403"))
                assert got <= limit and proxy.used <= limit
                if limit == 100 or at_once == 8:
                    assert proxy.exhausted


async def test_a_tunnel_stops_at_the_allowance(tmp_path: Path) -> None:
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while (asked := await reader.read(100)):
            writer.write(asked * 10)
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def vetted(host: str, asked: int) -> tuple[str, int]:
        return "127.0.0.1", port

    async with server, JobProxy(vetted, 1_000) as proxy:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
        writer.write(allowed(proxy, "CONNECT www.site.test:443").encode() + b"\r\n\r\n")
        assert b"200" in await reader.readuntil(b"\r\n\r\n")
        writer.write(b"t" * 50)  # an exchange that fits is passed on whole
        assert await asyncio.wait_for(reader.readexactly(500), 5) == b"t" * 500 and proxy.used == 550
        writer.write(b"t" * 50)
        rest = b""
        try:
            while data := await asyncio.wait_for(reader.read(1_000), 5):
                rest += data
        except ConnectionError:
            pass
        writer.close()
        assert len(rest) <= 400 and proxy.exhausted
