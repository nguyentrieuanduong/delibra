"""Search and pages for Pi agents: what goes out, in which order, and what comes back."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import json
from pathlib import Path
import sys
import threading
import time

import pytest

from app import web_pages, web_tools
from app.config import read_web_pages_first, save_web_pages_first
from app.mcp_endpoint import McpTurn, call_tool
from app.download_fetch import FetchError
from app.page_text import Deadline, read_text
from app.web_pages import BUSY, SEAM_CHARS, STORED_COPY, STORED_PIECES, THIS_MAC, WebError
from app.web_tools import ANSWER_BYTES, PAGE_MAX_CHARS, PART_CHARS, READS_MAX, SEARCHES_MAX, WebTurn
from tests.fake_web import LIMITED, FakeWeb, fake_web, said

pytestmark = pytest.mark.asyncio
LONG = "An ordinary sentence of this page. " * 20
TITLE = "# Title\nURL: http://site.test/gone\nPublished: 2026-12-20\n\n"


@pytest.fixture
def fake() -> Iterator[FakeWeb]:
    with fake_web() as web:
        yield web


def html(body: str) -> str:
    return f"<html><head><title>T</title></head><body>{body}</body></html>"


def turn(web: WebTurn) -> McpTurn:
    from contextlib import nullcontext
    made = McpTurn(path="/mcp/t", url="", project_id="p", session_id="s", round_n=1, tools=web.tools(), lock=nullcontext)
    made.verified.set()
    return made


async def ask(made: McpTurn, number: int, name: str, **arguments: object) -> tuple[dict, bool]:
    return await call_tool(made, name, {"request_id": f"r{number}", **arguments})


async def read(made: McpTurn, url: str, start: int = 0) -> tuple[str, dict]:
    """The page from `start` to its end, going on as an agent does: with the address and the offset it was given."""

    text, offset, number, more = "", start, 0, {}
    while True:
        answer, failed = await ask(made, number := number + 1, "web_fetch", url=url, offset=offset, **more)
        assert not failed, answer
        assert len(json.dumps(answer, ensure_ascii=False).encode()) <= ANSWER_BYTES  # Pi cuts the middle out of more
        text += answer["text"]
        if "next_offset" not in answer:
            return text, answer
        assert answer["next_offset"] == offset + len(answer["text"]) > offset
        url, offset, more = answer["url"], answer["next_offset"], {"page": answer["page"]}


def in_parts(whole: str, size: int, title: str = TITLE):
    """Exa's answers for a page, as seen 2027-01-01: a head on every part, and places counted as JavaScript does."""

    units = whole.encode("utf-16-le")

    def gives(_tool: str, arguments: dict) -> dict:
        at = arguments["offset"]
        end = min(at + size, len(units) // 2)
        rest = f"Call web_fetch_exa with this URL and offset={end} to read more." if end < len(units) // 2 else "This is the end of the page."
        return said(f"{title}{units[2 * at:2 * end].decode('utf-16-le')}\n\n[Showing characters {at} to {end}. {rest}]")

    return gives, title


def short_copy(text: str, head: str = "# Title\nURL: http://site.test/a\nPublished: 2026-12-20\nAuthor: A. Writer\n\n") -> dict:
    """Exa's answer for a page that fits in one part, as seen 2027-01-01: the same head, and nothing after the text."""

    return said(head + text)


async def test_a_search_sends_the_query_and_nothing_else(fake: FakeWeb, tmp_path: Path) -> None:
    fake.exa = lambda tool, _: said("\n\n---\n\n".join(f"Title: Page {n}\nURL: https://site.test/{n}\n" + "x" * 3_000 for n in range(7)))
    found = await fake.web(tmp_path).search("  speech   models ")
    assert fake.asked == [("web_search_exa", {"query": "speech models", "numResults": 5})]
    assert [f"Title: Page {n}\n" in found for n in range(7)] == [True] * 5 + [False] * 2
    assert found.count("shortened") == 5 and len(found) < PART_CHARS


@pytest.mark.parametrize("letter", ["x", "日", "😀", "\\"])
@pytest.mark.parametrize("over", [0, 1, 5_000])
async def test_a_shortened_result_keeps_its_limits_with_its_notice(fake: FakeWeb, tmp_path: Path, letter: str, over: int) -> None:
    most = next(n for n in range(1, 1_502) if n > 1_500 or len(json.dumps(letter * n, ensure_ascii=False).encode()) > 3_600) - 1
    fake.exa = lambda *_: said(letter * (most + over))
    found = await fake.web(tmp_path).search("x")
    assert len(found) <= 1_500 and len(json.dumps(found, ensure_ascii=False).encode()) <= 3_600
    assert ("shortened" in found) is (over > 0) and found.count(letter) > most * 0.9


@pytest.mark.parametrize("letter", ["x", "日", "😀", "\\", "\x01"])
async def test_five_results_fit_in_one_answer_in_every_script(fake: FakeWeb, tmp_path: Path, letter: str) -> None:
    fake.exa = lambda *_: said("\n\n---\n\n".join(f"Title: Page {n}\n" + letter * 3_000 for n in range(5)))
    answer, failed = await ask(turn(WebTurn(fake.web(tmp_path))), 1, "web_search", query="x")
    assert not failed and answer["results"].count("Title: Page") == 5
    assert len(json.dumps(answer, ensure_ascii=False).encode()) <= ANSWER_BYTES


@pytest.fixture
def impatient(monkeypatch) -> None:
    monkeypatch.setattr(web_pages, "RETRY_SECONDS", 0.1)
    monkeypatch.setattr(web_pages, "EXA_SECONDS", 0.5)


async def test_a_refusal_for_asking_too_often_is_waited_out(fake: FakeWeb, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(web_pages, "RETRY_SECONDS", 0.1)
    answers, times = [LIMITED, LIMITED, said("Title: Found\nURL: https://site.test")], []

    def gives(*_: object) -> dict:
        times.append(time.monotonic())
        return answers.pop(0)

    fake.exa = gives
    assert "Found" in await fake.web(tmp_path).search("one")
    assert len(times) == 3 and times[1] - times[0] >= 0.1 <= times[2] - times[1]


@pytest.mark.parametrize("slow", [1, 2, None])
async def test_one_time_limit_holds_for_all_tries_together(fake: FakeWeb, tmp_path: Path, impatient, slow: int | None) -> None:
    def refuses(*_: object) -> dict:
        if len(fake.asked) == slow:  # this refusal comes long after the limit
            fake.hold.clear()
        return LIMITED

    fake.exa = refuses
    start = time.monotonic()
    with pytest.raises(WebError, match="did not answer in time" if slow == 1 else BUSY):
        await fake.web(tmp_path).search("one")
    assert time.monotonic() - start < 2 and len(fake.asked) >= (slow or 3)


async def test_a_429_is_a_refusal_too(fake: FakeWeb, tmp_path: Path, impatient) -> None:
    fake.exa_status = 429
    with pytest.raises(WebError, match=BUSY):
        await fake.web(tmp_path).search("one")


@pytest.mark.parametrize(("wait", "said_as"), [("29817", "8 h"), ("5400", "2 h"), ("600", "10 min"), ("13", "1 min")])
async def test_a_used_up_limit_is_said_at_once_and_not_waited_for(fake: FakeWeb, tmp_path: Path, wait: str, said_as: str) -> None:
    fake.exa_status, fake.exa_headers = 429, {"Retry-After": wait}  # as Exa answered on 2027-01-01, until midnight UTC
    made = turn(WebTurn(fake.web(tmp_path)))
    for number, (tool, arguments) in enumerate((("web_search", {"query": "one"}), ("web_fetch", {"url": "http://site.test/none"}))):
        answer, failed = await ask(made, number, tool, **arguments)
        assert failed and f"used up for about {said_as}" in answer["error"] and len(fake.asked) == number + 1
    fake.page("site.test/a", LONG, "text/plain")
    answer, failed = await ask(made, 9, "web_fetch", url="http://site.test/a")
    assert not failed and answer["read_by"] == THIS_MAC


@pytest.mark.parametrize("wait", ["1", "12", "", "soon", "-5", "9" * 5_000, "Sat, 02 Jan 2027 00:00:00 GMT"])
async def test_a_short_or_unclear_wait_is_tried_again(fake: FakeWeb, tmp_path: Path, impatient, wait: str) -> None:
    fake.exa_status, fake.exa_headers = 429, {"Retry-After": wait}
    with pytest.raises(WebError, match="busy"):
        await fake.web(tmp_path).search("one")
    assert len(fake.asked) > 1


@pytest.mark.parametrize(("status", "body", "reason"), [
    (503, b"down", "HTTP 503"), (200, b"<html>", "could not be read"), (200, b"data: [1]", "could not be read"),
    (200, b'data: {"result": {"content": 3}}', "could not be read"), (200, b'data: {"error": {"message": "no"}}', "refused the request"),
    (200, b'data: {"result": {"isError": true, "content": [{"type": "text", "text": "Invalid"}]}}', "reported: Invalid"),
    (200, b"x" * (1024 * 1024 + 1), "too large")])
async def test_a_bad_answer_of_the_search_service_has_a_reason(fake: FakeWeb, tmp_path: Path, status: int, body: bytes, reason: str) -> None:
    fake.exa_status, fake.exa_body = status, body
    with pytest.raises(WebError, match=reason):
        await fake.web(tmp_path).search("one")


async def test_an_answer_packed_twice_is_refused_unread(fake: FakeWeb, tmp_path: Path, monkeypatch) -> None:
    import gzip
    monkeypatch.setattr(web_pages, "_result", lambda _body: pytest.fail("it was unpacked"))
    fake.exa_body, fake.exa_headers = gzip.compress(gzip.compress(b"data: {}\n\n")), {"Content-Encoding": "gzip, gzip"}
    with pytest.raises(WebError, match="could not be read: the answer is compressed more than once"):
        await fake.web(tmp_path).search("x")


@pytest.mark.parametrize(("tool", "text"), [
    ("search", "\n" * 100_000), ("search", "\n\n---\n\n" * 20_000), ("page", "\n\n[Showing characters 1 to 2. " * 7_000)], ids=["line ends", "separators", "footers"])
async def test_a_strange_answer_does_not_hold_up_delibra(fake: FakeWeb, tmp_path: Path, tool: str, text: str) -> None:
    fake.exa = lambda *_: said("a" + text + "b")
    exa = fake.web(tmp_path)._exa
    started = time.process_time()
    await (exa.search("x") if tool == "search" else exa.page("http://site.test/a"))
    assert time.process_time() - started < 1.5  # it was 4 s and more, in which nothing else ran


async def test_a_page_that_ends_like_exas_footer_with_an_absurd_number_is_just_text(fake: FakeWeb, tmp_path: Path) -> None:
    text = f"{LONG}\n\n[Showing characters 0 to {'9' * 5_000}. x]"
    fake.exa = lambda *_: short_copy(text)
    assert (await fake.web(tmp_path)._exa.page("http://site.test/a")).text == text


async def test_half_an_emoji_in_an_answer_can_still_be_sent_on(fake: FakeWeb, tmp_path: Path) -> None:
    fake.exa = lambda *_: said("Title: A\ud83d B")  # JSON may hold it, a page or a reply can't
    assert (await fake.web(tmp_path).search("one")).encode("utf-8") == b"Title: A? B"
    fake.exa = lambda *_: said("no \ud83d", isError=True)
    with pytest.raises(WebError) as refused:
        await fake.web(tmp_path).search("one")
    str(refused.value).encode("utf-8")


@pytest.mark.parametrize("query", ["", "  ", "x" * 401, "\x01 \x02"])
async def test_a_query_is_short_and_not_empty(fake: FakeWeb, tmp_path: Path, query: str) -> None:
    with pytest.raises(WebError):
        await fake.web(tmp_path).search(query)
    assert fake.asked == []


async def test_this_mac_reads_first_and_exa_only_when_that_fails(fake: FakeWeb, tmp_path: Path) -> None:
    fake.page("site.test/a", html(f"<nav>Menu</nav><h1>Head</h1><p>{LONG}</p><aside>Warning</aside><footer>Foot</footer>"))
    web = fake.web(tmp_path)
    page = await web.page("http://site.test/a")
    assert (page.url, page.read_by, page.more_at) == ("http://site.test/a", THIS_MAC, None) and fake.asked == []
    assert "# Head" in page.text and "Warning" in page.text and "Menu" not in page.text and "Foot" not in page.text
    for address, status, text in (("site.test/refused", 403, "no"), ("site.test/script", 200, html("<p>Loading</p>"))):
        fake.page(address, text, status=status)
        page = await web.page(f"http://{address}")
        assert page.read_by == STORED_COPY and "web_fetch_exa says" in page.text
    assert [arguments["urls"] for _, arguments in fake.asked] == [["http://site.test/refused"], ["http://site.test/script"]]


async def test_the_order_is_a_setting_read_for_every_page(fake: FakeWeb, tmp_path: Path) -> None:
    fake.page("site.test/a", html(f"<p>{LONG}</p>"))
    web = fake.web(tmp_path)
    assert read_web_pages_first(tmp_path) == "direct" and (await web.page("http://site.test/a")).read_by == THIS_MAC
    save_web_pages_first(tmp_path, "exa")
    fake.visited.clear()
    assert (await web.page("http://site.test/a")).read_by == STORED_COPY and fake.visited == []
    fake.exa = lambda *_: said("Error fetching URL(s): CRAWL_NOT_FOUND", isError=True)
    assert (await web.page("http://site.test/a")).read_by == THIS_MAC
    with pytest.raises(ValueError):
        save_web_pages_first(tmp_path, "other")


async def test_when_both_fail_both_reasons_are_given(fake: FakeWeb, tmp_path: Path) -> None:
    fake.exa = lambda *_: said("CRAWL_NOT_FOUND", isError=True)
    with pytest.raises(WebError, match="HTTP 404.*CRAWL_NOT_FOUND"):
        await fake.web(tmp_path).page("http://site.test/none")
    fake.page("site.test/p.pdf", "%PDF", "application/pdf")
    with pytest.raises(WebError, match="not a text page .application/pdf.; ask Delibra to download it"):
        await fake.web(tmp_path).page("http://site.test/p.pdf")
    fake.page("site.test/short", html("<p>Only this.</p>"))  # a short page is better than none
    assert "Only this." in (await fake.web(tmp_path).page("http://site.test/short")).text


@pytest.mark.parametrize("first", ["direct", "exa"])
@pytest.mark.parametrize("url", ["http://router.test/", "http://unknown.test/", "http://user:pw@site.test/", "file:///etc/passwd",
                                 "http://site.test:8000/", "http://site.test/?key=" + "a" * 3_000])
async def test_a_private_or_strange_address_goes_to_nobody(fake: FakeWeb, tmp_path: Path, first: str, url: str) -> None:
    save_web_pages_first(tmp_path, first)
    fake.addresses["router.test"] = "192.168.1.1"
    with pytest.raises(WebError):
        await fake.web(tmp_path).page(url)
    assert fake.asked == [] and fake.visited == []


async def test_a_redirect_into_the_home_network_is_not_followed(fake: FakeWeb, tmp_path: Path) -> None:
    fake.addresses["router.test"] = "192.168.1.1"
    fake.page("site.test/a", "", status=302, Location="http://router.test/admin")
    with pytest.raises(WebError, match="non-public"):
        await fake.web(tmp_path).page("http://site.test/a")
    for target in ("http://192.168.1.1/admin", "file:///etc/passwd"):
        fake.page("site.test/a", "", status=302, Location=target)
        with pytest.raises(WebError, match="redirect refused"):
            await fake.web(tmp_path).page("http://site.test/a")
    assert fake.asked == [] and set(fake.visited) == {"site.test/a"}  # Exa is not asked for it either


@pytest.mark.parametrize("target", ["http://router.test:8080/", "http://user@router.test/", "http://router.test/?q=" + "a b " * 300,
                                    "http://router.test/" + "a/" * 1_000])
async def test_a_redirect_into_the_home_network_is_one_whatever_else_is_wrong_with_it(fake: FakeWeb, tmp_path: Path, target: str) -> None:
    fake.addresses["router.test"] = "192.168.1.1"
    fake.page("site.test/a", "", status=302, Location=target)
    with pytest.raises(WebError, match="non-public"):
        await fake.web(tmp_path).page("http://site.test/a")
    assert fake.asked == [] and fake.visited == ["site.test/a"]


async def test_a_far_too_long_address_is_refused_before_anything_looks_at_it(fake: FakeWeb, tmp_path: Path, monkeypatch) -> None:
    def looked_at(_url: str) -> list[str]:
        raise AssertionError("its patterns take seconds for 64,000 characters, and all of Delibra waits")

    monkeypatch.setattr(web_pages, "url_flags", looked_at)
    answer, failed = await ask(turn(WebTurn(fake.web(tmp_path))), 1, "web_fetch", url="https://example.com/" + "a" * 64_000)
    assert failed and "over 2,000 characters" in answer["error"] and fake.asked == fake.visited == []
    assert web_tools.FETCH_SCHEMA["properties"]["url"]["maxLength"] == web_pages.URL_MAX_CHARS


@pytest.mark.parametrize(("target", "reason"), [
    ("http://site.test/" + "a/" * 1_000, "over 2,000 characters"), ("http://site.test/login?back=" + "a" * 3_000, "over 2,000 characters"),
    ("http://[", "malformed"), ("http://[::1", "malformed"), ("http://site.test:abc/", "malformed"), ("http://site.test:99999/", "malformed")])
async def test_a_redirect_is_checked_before_it_is_followed(fake: FakeWeb, tmp_path: Path, target: str, reason: str) -> None:
    fake.page("site.test/a", "", status=302, Location=target)
    web = fake.web(tmp_path)
    assert (await web.page("http://site.test/a")).read_by == STORED_COPY  # this is no secret of the home network
    assert fake.visited == ["site.test/a"]
    fake.exa = lambda *_: said("CRAWL_NOT_FOUND", isError=True)
    answer, failed = await ask(turn(WebTurn(web)), 1, "web_fetch", url="http://site.test/a")
    assert failed and f"redirect refused: its address is {reason}" in answer["error"] and "CRAWL_NOT_FOUND" in answer["error"]


@pytest.mark.parametrize("first", ["direct", "exa"])
async def test_an_address_that_cannot_be_looked_up_frees_its_place(fake: FakeWeb, tmp_path: Path, monkeypatch, first: str) -> None:
    save_web_pages_first(tmp_path, first)
    monkeypatch.setattr(web_pages, "PAGE_SECONDS", 0.1)
    fake.lookup_seconds = 60
    web = fake.web(tmp_path)
    async with asyncio.timeout(10):
        ends = await asyncio.gather(*(web.page("http://site.test/a") for _ in range(web_pages.PAGES_AT_ONCE)), return_exceptions=True)
    assert ["took too long" in str(end) for end in ends] == [True] * web_pages.PAGES_AT_ONCE
    assert web._reading._value == web_pages.PAGES_AT_ONCE and fake.asked == fake.visited == []


@pytest.mark.parametrize("delay", ["settings", "exa"])
async def test_this_mac_gets_only_the_time_that_is_left(fake: FakeWeb, tmp_path: Path, monkeypatch, delay: str) -> None:
    monkeypatch.setattr(web_pages, "PAGE_SECONDS", 0.4)
    fake.page("site.test/a", LONG, "text/plain")
    web = fake.web(tmp_path)

    def order(_home: Path) -> str:
        time.sleep(0.5 if delay == "settings" else 0)
        return "direct" if delay == "settings" else "exa"

    def refuses(*_: object) -> dict:
        time.sleep(0.5 if delay == "exa" else 0)
        return said("CRAWL_NOT_FOUND", isError=True)

    monkeypatch.setattr(web_pages, "read_web_pages_first", order)
    fake.exa = refuses
    with pytest.raises(WebError) as both:  # Exa has a limit of its own, and is still asked
        await web.page("http://site.test/a")
    assert "no time was left" in str(both.value) and "CRAWL_NOT_FOUND" in str(both.value) and fake.visited == []


async def test_looking_up_the_address_counts_as_reading(fake: FakeWeb, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(web_pages, "PAGE_SECONDS", 1.0)
    fake.lookup_seconds = 0.6  # once to check it, once to read it
    fake.page("site.test/a", LONG, "text/plain")
    assert (await fake.web(tmp_path).page("http://site.test/a")).read_by == STORED_COPY


@pytest.mark.parametrize("first", ["direct", "exa"])
@pytest.mark.parametrize(("here", "there", "given"), [
    (" " * 210, "word " * 60, "word"), ("word " * 60, "\u3000\n" * 150, "word"), ("Only this.", " " * 1_000, "Only this."),
    (" " * 300, "Only this.", "Only this."), ("Only this.", "Only this, and more.", "and more"), ("a" + " " * 300 + "b", "word " * 60, "word")],
    ids=["blank here", "blank there", "short here", "short there", "longer there", "blanks between"])
async def test_blanks_are_no_text(fake: FakeWeb, tmp_path: Path, first: str, here: str, there: str, given: str) -> None:
    save_web_pages_first(tmp_path, first)
    fake.page("site.test/a", here, "text/plain")
    fake.exa = lambda *_: said(there)
    assert given in (await fake.web(tmp_path).page("http://site.test/a")).text


@pytest.mark.parametrize("first", ["direct", "exa"])
@pytest.mark.parametrize("parted", [True, False])
@pytest.mark.parametrize(("here", "there", "reader"), [
    ("Useful short text.", "   ", THIS_MAC), ("word " * 60, "   ", THIS_MAC), ("word " * 60, "Short.", THIS_MAC), ("Short.", "Longer, but short too.", STORED_COPY)])
async def test_what_exa_puts_before_a_page_is_not_its_text(
        fake: FakeWeb, tmp_path: Path, first: str, parted: bool, here: str, there: str, reader: str) -> None:
    save_web_pages_first(tmp_path, first)
    head = f"# A title\nURL: http://site.test/{'long/' * 60}\nPublished: 2026-12-20\nAuthor: A. Writer\n\n"  # over 200 characters
    fake.page("site.test/a", here, "text/plain")
    fake.exa = in_parts(there, 39_000, head)[0] if parted else lambda *_: short_copy(there, head)
    page = await fake.web(tmp_path).page("http://site.test/a")
    assert page.read_by == reader and page.text == (head + there if reader == STORED_COPY else here)


@pytest.mark.parametrize("first", ["direct", "exa"])
@pytest.mark.parametrize("letter", ["x", "😀"])
@pytest.mark.parametrize(("start", "end"), [(100, 600), (0, 5_000), (600, 100), (0, 490), (0, 499), (0, 501), (0, 510), (0, 0)])
async def test_a_first_part_with_other_places_is_refused(
        fake: FakeWeb, tmp_path: Path, first: str, letter: str, start: int, end: int) -> None:
    save_web_pages_first(tmp_path, first)
    text = letter * (500 // (len(letter.encode("utf-16-le")) // 2))
    fake.exa = lambda *_: short_copy(f"{text}\n\n[Showing characters 0 to 500. This is the end of the page.]")
    assert text in (await fake.web(tmp_path).page("http://site.test/a")).text
    fake.exa = lambda *_: short_copy(text + f"\n\n[Showing characters {start} to {end}. This is the end of the page.]")
    made = turn(WebTurn(fake.web(tmp_path)))
    answer, failed = await ask(made, 1, "web_fetch", url="http://site.test/a")
    assert failed and "another part" in answer["error"] and "HTTP 404" in answer["error"]
    fake.page("site.test/a", "Useful.", "text/plain")
    answer, failed = await ask(made, 2, "web_fetch", url="http://site.test/a")
    assert not failed and (answer["text"], answer["read_by"]) == ("Useful.", THIS_MAC)


@pytest.mark.parametrize("first", ["direct", "exa"])
async def test_every_reader_that_gave_nothing_is_named(fake: FakeWeb, tmp_path: Path, first: str) -> None:
    save_web_pages_first(tmp_path, first)
    fake.page("site.test/a", "  ", "text/plain")
    fake.exa = lambda *_: short_copy("\n ")
    with pytest.raises(WebError) as both:
        await fake.web(tmp_path).page("http://site.test/a")
    assert "this Mac found no text" in str(both.value) and "Exa found no text" in str(both.value)
    fake.exa = lambda *_: said("CRAWL_NOT_FOUND", isError=True)
    with pytest.raises(WebError) as both:
        await fake.web(tmp_path).page("http://site.test/a")
    assert "this Mac found no text" in str(both.value) and "CRAWL_NOT_FOUND" in str(both.value)


@pytest.mark.parametrize("kind", ["text/plain", "text/html", "application/json"])
@pytest.mark.parametrize(("start", "name"), [("%PDF-1.7\n", "a PDF"), ("PK\x03\x04", "a zip file"), ("GIF89a", "a GIF image")])
async def test_a_file_sent_as_text_is_not_read_as_text(fake: FakeWeb, tmp_path: Path, kind: str, start: str, name: str) -> None:
    fake.page("site.test/file", start + "1 0 obj " * 100, kind)
    assert (await fake.web(tmp_path).page("http://site.test/file")).read_by == STORED_COPY
    fake.exa = lambda *_: said("CRAWL_NOT_FOUND", isError=True)
    with pytest.raises(WebError, match=f"not a text page .{name}.; ask Delibra to download it.*CRAWL_NOT_FOUND"):
        await fake.web(tmp_path).page("http://site.test/file")


async def test_text_in_an_old_encoding_is_still_text(fake: FakeWeb, tmp_path: Path) -> None:
    fake.sites["site.test/a"] = (200, {"Content-Type": "text/plain; charset=shift_jis"}, ("日本語の文。" * 50).encode("shift_jis"))
    page = await fake.web(tmp_path).page("http://site.test/a")
    assert page.read_by == THIS_MAC and page.text.startswith("日本語")


OLD = "Các câu: café déjà vu. " * 20
RUSSIAN = '<?xml version="1.0" encoding="windows-1251"?>\n<rss><title>' + "Новости дня. " * 30 + "</title></rss>"


@pytest.mark.parametrize(("kind", "sent", "given"), [
    ("application/rss+xml", RUSSIAN.encode("cp1251"), RUSSIAN), ("text/xml", RUSSIAN.encode("cp1251"), RUSSIAN),
    ("text/plain", ("café déjà vu. " * 30).encode("latin-1"), "café déjà vu. " * 30),
    ("text/plain", OLD.encode("utf-16"), OLD), ("text/plain", OLD.encode("utf-8-sig"), OLD), ("text/plain; charset=utf-8", OLD.encode("utf-8-sig"), OLD),
    # What a text only quotes says nothing about the text itself.
    ("text/plain", ('<meta charset="windows-1251"> ' + OLD).encode(), '<meta charset="windows-1251"> ' + OLD),
    ("text/markdown", (RUSSIAN + OLD).encode(), RUSSIAN + OLD),
    ("text/plain; charset=euc-jp", ("日本語の文。" * 50).encode("euc-jp") + b"\xad\xa1", "日本語の文。" * 50 + "①")])
async def test_text_is_read_in_its_own_encoding(fake: FakeWeb, tmp_path: Path, kind: str, sent: bytes, given: str) -> None:
    fake.sites["site.test/a"] = (200, {"Content-Type": kind}, sent)
    assert (await fake.web(tmp_path).page("http://site.test/a")).text == given and fake.asked == []


VIETNAMESE = "Một câu tiếng Việt bình thường. " * 30


@pytest.mark.parametrize(("kind", "sent", "given"), [
    *((kind, VIETNAMESE.encode() + b"\xff", VIETNAMESE + "\ufffd") for kind in ("application/json", "application/ld+json", "text/plain", "text/markdown", "application/xml")),
    ("application/json", ("x" * 300 + "é").encode("latin-1"), "x" * 300 + "\ufffd")])  # JSON is always UTF-8
async def test_one_bad_byte_does_not_garble_the_rest(fake: FakeWeb, tmp_path: Path, kind: str, sent: bytes, given: str) -> None:
    fake.sites["site.test/a"] = (200, {"Content-Type": kind}, sent)
    assert (await fake.web(tmp_path).page("http://site.test/a")).text == given


@pytest.mark.parametrize("charset", ["iso-2022-jp", "euc-jp", "big5"])
async def test_reading_bad_text_does_not_hold_up_delibra_and_has_a_time_limit(fake: FakeWeb, tmp_path: Path, monkeypatch, charset: str) -> None:
    fake.sites["site.test/a"] = (200, {"Content-Type": f"text/plain; charset={charset}"}, b"\xff" * web_pages.PAGE_MAX_BYTES)
    monkeypatch.setattr(web_pages, "TEXT_SECONDS", 0.5)
    loop, longest = asyncio.get_running_loop(), 0.0

    async def beat() -> None:
        nonlocal longest
        while True:
            before = loop.time()
            await asyncio.sleep(0.01)
            longest = max(longest, loop.time() - before)

    beating = asyncio.create_task(beat())
    page = await fake.web(tmp_path).page("http://site.test/a")
    beating.cancel()
    assert page.read_by == STORED_COPY and longest < 1.5  # it was 3 to 5 s, and no limit ended it


async def test_yaml_is_text(fake: FakeWeb, tmp_path: Path) -> None:
    fake.page("site.test/a", "key: value\n" * 50, "application/yaml")
    assert (await fake.web(tmp_path).page("http://site.test/a")).read_by == THIS_MAC


@pytest.mark.parametrize(("body", "start"), [
    ("Prices rose 5<footer>x</footer>7 percent", "Prices rose 5\n\n7 percent\n"), ("<div>Hello<nav>m</nav>World</div>", "Hello\n\nWorld\n"),
    ("<ul><li>alpha<nav>m</nav>beta</li></ul>", "- alpha\n  beta\n"), ("<pre>one<nav>m</nav>two</pre>", "```\none\ntwo\n```\n"),
    ("<table><tr><td>a<nav>m</nav>c</td><td>d</td></tr></table>", "| a c | d |\n")])
async def test_text_around_a_menu_is_not_glued_together(body: str, start: str) -> None:
    text = read_text(f"{body}<p>{LONG}</p>".encode(), "https://site.test/", charset=None, xhtml=False, end=Deadline(10))
    assert text.startswith(start), text[:80]


async def test_a_page_over_the_limit_is_refused(fake: FakeWeb, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(web_pages, "PAGE_MAX_BYTES", 1024 ** 2)
    fake.exa = lambda *_: said("no", isError=True)
    fake.page("site.test/big", "x" * (1024 ** 2 + 1), "text/plain")
    with pytest.raises(WebError, match="over the 1 MB limit"):
        await fake.web(tmp_path).page("http://site.test/big")


async def test_menus_stay_when_the_page_has_nothing_else_or_never_closes_them() -> None:
    def text(body: str) -> str:
        return read_text(html(body).encode(), "https://site.test/", charset=None, xhtml=False, end=Deadline(10))

    assert "Index" in text("<nav><a href='/x'>Index</a></nav><p>Hi</p>")
    assert "An ordinary sentence" in text(f"<p>{LONG}</p><nav>Menu<p>{LONG}</p>")


async def test_a_conversion_can_be_stopped_from_outside() -> None:
    end = Deadline(60)
    threading.Timer(0.2, end.stop).start()
    with pytest.raises(FetchError):
        while True:  # a page alone may be done sooner
            read_text(html(f"<p>{LONG}</p>" * 2_000).encode(), "https://site.test/", charset=None, xhtml=False, end=end)


@pytest.mark.parametrize("unit", ["word ", "日本語の文。", "😀 ", "\\\"", "\x01a", "a\n\n  b", "a\u2028b\u2029\x85c"])
async def test_a_long_page_is_read_in_parts_to_its_end(fake: FakeWeb, tmp_path: Path, unit: str) -> None:
    whole = ("start" + unit * 9_000)[:30_000] + "end"
    fake.page("site.test/long", whole, "text/plain; charset=utf-8")
    made = turn(WebTurn(fake.web(tmp_path)))
    same = (await read(made, "http://site.test/long"))[0] == whole  # not in the assert: pytest takes minutes to compare long texts
    assert same and fake.visited == ["site.test/long"]  # asked once
    assert await ask(made, 99, "web_fetch", url="http://site.test/long", offset=10 ** 6) == ({"error": f"the page ends at character {len(whole)}"}, True)


@pytest.mark.parametrize("unit", ["ab  \n\n   ", "日本 \n", "😀\n\n", "a\u2028b\u2029\x85c\r\n"])
async def test_a_stored_copy_goes_on_where_exa_stopped(fake: FakeWeb, tmp_path: Path, unit: str) -> None:
    whole = (unit * 30_000)[:90_000] + "end"
    fake.exa, title = in_parts(whole, 39_000)
    text, last = await read(turn(WebTurn(fake.web(tmp_path))), "http://site.test/gone")
    same = text == title + whole  # its head once, and no space lost at a seam
    assert same and last["read_by"] == STORED_PIECES
    asked = [arguments["offset"] for _, arguments in fake.asked]
    assert asked[0] == 0 and len(asked) == -(-(len(whole.encode("utf-16-le")) // 2 - 39_000) // (39_000 - SEAM_CHARS)) + 1


@pytest.mark.parametrize("change", ["title and text", "title", "text", "one letter before", "shorter", "gone"])
async def test_a_copy_that_exa_changed_meanwhile_is_not_joined(fake: FakeWeb, tmp_path: Path, change: str) -> None:
    old = "".join(f"{n:06d} " for n in range(8_000))  # 56,000 characters, no two parts alike
    new = {"title": old, "one letter before": "+" + old, "shorter": old[:39_000], "gone": old[:20_000]}.get(change, "NEWER! " * 8_000)
    gives, title = in_parts(old, 39_000)
    other = title.replace("Title", "New title") if "title" in change else title
    fake.exa, web = gives, WebTurn(fake.web(tmp_path))
    made = turn(web)
    start, _ = await ask(made, 1, "web_fetch", url="http://site.test/gone")
    fake.exa = in_parts(new, 39_000, other)[0]
    size = len(title) + 39_000
    last, failed = await ask(made, 2, "web_fetch", url="http://site.test/gone", page=start["page"], offset=size - 10)
    assert not failed and last["text"] == old[38_990:39_000] and last["read_by"] == STORED_COPY  # what was read before stays
    answer, failed = await ask(made, 3, "web_fetch", url="http://site.test/gone", page=last["page"], offset=last["next_offset"])
    assert failed and "does not fit" in answer["error"] and "without page and offset" in answer["error"]
    text, _ = await read(turn(web), "http://site.test/gone")  # as it says
    same = text == other + new
    assert same


async def test_a_change_far_from_the_seam_cannot_be_seen_and_the_answer_says_so(fake: FakeWeb, tmp_path: Path) -> None:
    old = "".join(f"{n:06d} " for n in range(8_000))
    fake.exa, title = in_parts(old, 39_000)
    made = turn(WebTurn(fake.web(tmp_path)))
    start, _ = await ask(made, 1, "web_fetch", url="http://site.test/gone")
    fake.exa = in_parts("X" + old[1:], 39_000)[0]
    answer, failed = await ask(made, 2, "web_fetch", url="http://site.test/gone", page=start["page"], offset=len(title) + 39_000)
    assert not failed and start["read_by"] == STORED_COPY and answer["read_by"] == STORED_PIECES and "not be noticed" in STORED_PIECES


@pytest.mark.parametrize("more", [
    said("Something else"), said(TITLE + "abc\n\n[Showing characters 0 to 3. This is the end of the page.]"),
    *(said(TITLE + "x" * 12_000 + f"\n\n[Showing characters 38000 to {end}. This is the end of the page.]") for end in (49_990, 50_010))])
async def test_a_part_that_was_not_asked_for_is_not_added(fake: FakeWeb, tmp_path: Path, more: dict) -> None:
    gives, title = in_parts("x" * 50_000, 39_000)
    fake.exa = lambda tool, arguments: gives(tool, arguments) if not arguments["offset"] else more
    made, size = turn(WebTurn(fake.web(tmp_path))), len(title) + 39_000
    answer, failed = await ask(made, 1, "web_fetch", url="http://site.test/gone", offset=size - 10)
    assert not failed and (answer["text"], answer["next_offset"]) == ("x" * 10, size)  # what is known is given
    answer, failed = await ask(made, 2, "web_fetch", url="http://site.test/gone", offset=size)
    assert failed and "does not fit" in answer["error"]


async def test_two_calls_at_once_read_on_once(fake: FakeWeb, tmp_path: Path) -> None:
    whole = "".join(f"{n:05d}" for n in range(10_000))
    fake.exa, title = in_parts(whole, 39_000)
    made = turn(WebTurn(fake.web(tmp_path)))
    await ask(made, 0, "web_fetch", url="http://site.test/gone")
    answers = await asyncio.gather(*(ask(made, n, "web_fetch", url="http://site.test/gone", offset=36_000) for n in (1, 2)))
    same = answers[0][0] == answers[1][0] and answers[0][0]["text"] == (title + whole)[36_000:44_000]
    assert same
    assert [arguments["offset"] for _, arguments in fake.asked] == [0, 39_000 - SEAM_CHARS]


async def test_a_page_stays_the_same_under_both_its_addresses(fake: FakeWeb, tmp_path: Path) -> None:
    fake.page("site.test/old", "", status=302, Location="http://site.test/new")
    fake.page("site.test/new", "first " * 3_000, "text/plain")
    made = turn(WebTurn(fake.web(tmp_path)))
    start, _ = await ask(made, 1, "web_fetch", url="http://site.test/old")
    fake.page("site.test/new", "SECOND" * 3_000, "text/plain")
    for number, url in enumerate((start["url"], "http://site.test/old"), 2):
        answer, _ = await ask(made, number, "web_fetch", url=url, offset=start["next_offset"])
        assert "SECOND" not in answer["text"] and "note" not in answer
    assert fake.visited == ["site.test/old", "site.test/new"]
    answer, _ = await ask(made, 9, "web_fetch", url="http://site.test/new")  # from the start: the present page
    assert answer["text"].startswith("SECOND")


async def test_parts_of_two_readings_are_never_mixed(fake: FakeWeb, tmp_path: Path) -> None:
    fake.page("site.test/old", "", status=302, Location="http://site.test/new")
    fake.page("site.test/new", "first " * 5_000, "text/plain")
    made = turn(WebTurn(fake.web(tmp_path)))
    one, _ = await ask(made, 1, "web_fetch", url="http://site.test/old")
    fake.page("site.test/new", "SECOND" * 5_000, "text/plain")
    two, _ = await ask(made, 2, "web_fetch", url="http://site.test/new")
    assert one["page"] != two["page"] and one["url"] == two["url"] == "http://site.test/new"
    for number, (start, word, other) in enumerate(((one, "first", "SECOND"), (two, "SECOND", "first")), 1):
        for step in range(3):  # with the address, the page and the offset of the answer before
            start, failed = await ask(made, 10 * number + step, "web_fetch", url=start["url"], page=start["page"], offset=start["next_offset"])
            assert not failed and word in start["text"] and other not in start["text"] and "note" not in start
    answer, failed = await ask(made, 50, "web_fetch", url="http://site.test/new", offset=8_000)  # which of the two?
    assert failed and "read 2 times" in answer["error"] and f"{one['page']}, {two['page']}" in answer["error"]
    for number in range(8):
        fake.page(f"site.test/{number}", LONG, "text/plain")
        await ask(made, 60 + number, "web_fetch", url=f"http://site.test/{number}")
    fake.visited.clear()
    answer, _ = await ask(made, 70, "web_fetch", url=one["url"], page=one["page"], offset=one["next_offset"])
    assert "may have changed" in answer["note"] and fake.visited == ["site.test/new"] and answer["page"] not in (one["page"], two["page"])


async def test_a_reading_of_an_earlier_turn_is_never_taken_for_one_of_this_turn(fake: FakeWeb, tmp_path: Path) -> None:
    fake.page("site.test/a", "first " * 5_000, "text/plain")
    web = fake.web(tmp_path)
    before, _ = await ask(turn(WebTurn(web)), 1, "web_fetch", url="http://site.test/a")
    fake.page("site.test/a", "SECOND" * 5_000, "text/plain")
    made = turn(WebTurn(web))  # the chat goes on, and the agent knows the name from there
    await ask(made, 1, "web_fetch", url="http://site.test/a")
    answer, failed = await ask(made, 2, "web_fetch", url="http://site.test/a", page=before["page"], offset=before["next_offset"])
    assert not failed and "may have changed" in answer["note"]


async def test_a_name_never_leads_to_another_page(fake: FakeWeb, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(web_tools.secrets, "token_hex", lambda size: "ab" * size)  # the worst luck
    made, starts = turn(WebTurn(fake.web(tmp_path))), []
    for number in range(12):  # the first four are not kept any more then
        fake.page(f"site.test/{number}", f"page{number:02d} " * 2_500, "text/plain")
        starts.append((await ask(made, number, "web_fetch", url=f"http://site.test/{number}"))[0])
    assert len({start["page"] for start in starts}) == 12
    for number in (11, 4, 0):
        answer, failed = await ask(made, 20 + number, "web_fetch", url=starts[number]["url"], page=starts[number]["page"], offset=8_000)
        assert not failed and answer["text"] == (f"page{number:02d} " * 2_500)[8_000:16_000] and ("note" in answer) is (number == 0)
    answer, failed = await ask(made, 50, "web_fetch", url=starts[11]["url"], page=starts[10]["page"], offset=8_000)  # of another address
    assert not failed and "page11" in answer["text"] and "may have changed" in answer["note"]


async def test_going_on_with_a_page_that_is_not_kept_says_so(fake: FakeWeb, tmp_path: Path) -> None:
    fake.page("site.test/long", "word " * 4_000, "text/plain")
    answer, _ = await ask(turn(WebTurn(fake.web(tmp_path))), 1, "web_fetch", url="http://site.test/long", offset=8_000)
    assert "may have changed" in answer["note"]


async def test_an_offset_far_into_a_page_costs_few_requests(fake: FakeWeb, tmp_path: Path) -> None:
    fake.exa, title = in_parts("x" * 1_000_000, 39_000)
    made, known = turn(WebTurn(fake.web(tmp_path))), 0
    for number in (1, 2):
        answer, failed = await ask(made, number, "web_fetch", url="http://site.test/gone", offset=900_000)
        known = len(title) + 39_000 + (39_000 - SEAM_CHARS) * READS_MAX * number
        assert failed and f"read up to character {known} so far" in answer["error"]
    assert len(fake.asked) == 1 + 2 * READS_MAX
    answer, failed = await ask(made, 3, "web_fetch", url="http://site.test/gone", offset=known)  # as it was told
    assert not failed and answer["text"] == "x" * PART_CHARS
    fake.asked.clear()
    for number, url in enumerate(("http://site.test/other", "http://site.test/gone"), 4):  # not read yet, and kept
        answer, failed = await ask(made, number, "web_fetch", url=url, offset=PAGE_MAX_CHARS)
        assert failed and "no further than" in answer["error"] and fake.asked == fake.visited[1:] == []


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("over", [-1, 0, 1, 200_000])
async def test_a_huge_page_ends_at_the_limit_and_says_so(fake: FakeWeb, tmp_path: Path, monkeypatch, stored: bool, over: int) -> None:
    for module in (web_pages, web_tools):
        monkeypatch.setattr(module, "PAGE_MAX_CHARS", 60_000)
    fake.exa, title = in_parts("x" * (60_000 + over - len(TITLE)), 39_000)
    if not stored:
        fake.page("site.test/gone", "x" * (60_000 + over), "text/plain")
    made = turn(WebTurn(fake.web(tmp_path)))
    text, last = await read(made, "http://site.test/gone")
    assert len(text) == 60_000 + min(over, 0)
    assert ("goes on" in last.get("note", "")) is ("more than" in last["characters"]) is (over > 0)
    fake.asked.clear()
    answer, failed = await ask(made, 99, "web_fetch", url="http://site.test/gone", offset=59_999)  # kept
    assert failed if over < 0 else answer["text"] == "x" and "next_offset" not in answer and ("note" in answer) is (over > 0)
    answer, failed = await ask(made, 98, "web_fetch", url="http://site.test/gone", offset=60_000)
    assert failed and "no further than" in answer["error"] and fake.asked == []


async def test_a_turn_keeps_a_limited_amount_of_text(fake: FakeWeb, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(web_tools, "KEPT_BYTES", 100_000)
    web = WebTurn(fake.web(tmp_path))
    for number in range(4):
        fake.page(f"site.test/{number}", "x" * 40_000, "text/plain")
        await ask(turn(web), number, "web_fetch", url=f"http://site.test/{number}")
    assert [page.url for page in web._kept.values()] == ["http://site.test/2", "http://site.test/3"]


@pytest.mark.parametrize("limit", ["pages", "bytes"])
async def test_pages_whose_next_part_fails_count_too(fake: FakeWeb, tmp_path: Path, monkeypatch, limit: str) -> None:
    gives, title = in_parts("x" * 100_000, 39_000)
    fake.exa = lambda tool, arguments: said("busy", isError=True) if arguments["offset"] else gives(tool, arguments)
    if limit == "bytes":
        monkeypatch.setattr(web_tools, "KEPT_BYTES", 100_000)
    web = WebTurn(fake.web(tmp_path))
    for number in range(10):
        answer, failed = await ask(turn(web), number, "web_fetch", url=f"http://site.test/{number}", offset=39_500)
        assert failed and "busy" in answer["error"]
        assert [*web._kept.values()][-1].url == f"http://site.test/{number}"  # the last one stays
        assert len(web._kept) == min(number + 1, 8 if limit == "pages" else 2)


async def test_what_is_kept_is_within_its_limit_between_two_parts_too(fake: FakeWeb, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(web_tools, "KEPT_BYTES", 200_000)
    gives, _ = in_parts("x" * 400_000, 39_000)
    web, held = WebTurn(fake.web(tmp_path)), []

    def part(tool: str, arguments: dict) -> dict:
        if arguments["offset"]:
            held.append(sum(sys.getsizeof(page.text) for page in web._kept.values()))
        return gives(tool, arguments)

    for number in range(3):
        fake.page(f"site.test/{number}", "x" * 45_000, "text/plain")
        await ask(turn(web), number, "web_fetch", url=f"http://site.test/{number}")
    fake.exa = part
    answer, failed = await ask(turn(web), 9, "web_fetch", url="http://site.test/gone", offset=150_000)
    assert not failed and len(held) == 4 and max(held) <= 200_000
    await ask(turn(web), 10, "web_fetch", url="http://site.test/gone", offset=230_000)  # alone it may be larger
    assert [page.url for page in web._kept.values()] == ["http://site.test/gone"] and max(held) > 200_000


async def test_pages_are_converted_one_after_another(fake: FakeWeb, tmp_path: Path, monkeypatch) -> None:
    now, most = [], []

    def slow(*_arguments: object, **_more: object) -> str:  # at once, each would take the time of all
        now.append(1)
        time.sleep(0.02)
        most.append(len(now))
        now.pop()
        return LONG

    monkeypatch.setattr(web_pages, "read_text", slow)
    web = fake.web(tmp_path)
    for number in range(4):
        fake.page(f"site.test/{number}", html(LONG))
    pages = await asyncio.gather(*(web.page(f"http://site.test/{number}") for number in range(4)))
    assert [page.read_by for page in pages] == [THIS_MAC] * 4 and most == [1] * 4


async def test_a_page_keeps_its_place_until_its_conversion_has_stopped(fake: FakeWeb, tmp_path: Path, monkeypatch) -> None:
    fake.page("site.test/a", html(f"<p>{LONG}</p>"))
    started, go, ended = threading.Event(), threading.Event(), threading.Event()
    real = web_pages.read_text

    def slow(*arguments: object, **more: object) -> str:
        started.set()
        go.wait(20)
        try:
            return real(*arguments, **more)
        finally:
            ended.set()

    monkeypatch.setattr(web_pages, "read_text", slow)
    service = fake.web(tmp_path)
    web = WebTurn(service)
    call = asyncio.create_task(ask(turn(web), 1, "web_fetch", url="http://site.test/a"))
    await asyncio.to_thread(started.wait, 20)
    ending = asyncio.create_task(web.end())
    for _ in range(50):
        await asyncio.sleep(0)
    assert service._reading._value == web_pages.PAGES_AT_ONCE - 1 and not call.done() and not ending.done()
    ending.cancel()  # Delibra stops: even then the work has ended first
    await asyncio.sleep(0.05)
    assert not ending.done()
    go.set()
    with pytest.raises(asyncio.CancelledError):
        await ending
    assert await call == ({"error": "the turn has ended"}, True)
    assert ended.is_set() and service._reading._value == web_pages.PAGES_AT_ONCE


@pytest.mark.parametrize(("name", "arguments", "reason"), [
    ("web_search", {}, "missing: query"), ("web_search", {"query": 3}, "must be text"), ("web_fetch", {"url": None}, "must be text"),
    ("web_fetch", {"url": "http://site.test/", "offset": -1}, "whole number"), ("web_fetch", {"url": "http://site.test/", "offset": True}, "whole number"),
    ("web_fetch", {"url": "http://site.test/", "offset": 5, "page": 3}, "must be text"),
    ("web_search", {"query": "x", "objective": "y"}, "unknown: objective")])
async def test_a_wrong_call_says_what_is_wrong(fake: FakeWeb, tmp_path: Path, name: str, arguments: dict, reason: str) -> None:
    answer, failed = await ask(turn(WebTurn(fake.web(tmp_path))), 1, name, **arguments)
    assert failed and reason in answer["error"] and fake.asked == []


async def test_a_turn_has_a_limited_number_of_calls(fake: FakeWeb, tmp_path: Path) -> None:
    made = turn(WebTurn(fake.web(tmp_path)))
    results = [await ask(made, number, "web_search", query="x") for number in range(SEARCHES_MAX + 1)]
    assert [failed for _, failed in results] == [False] * SEARCHES_MAX + [True] and "used all" in results[-1][0]["error"]


async def test_one_turn_cannot_take_all_places_of_the_listener(fake: FakeWeb, tmp_path: Path) -> None:
    fake.hold.clear()
    web = WebTurn(fake.web(tmp_path))
    made = turn(web)
    open_calls = [asyncio.create_task(ask(made, number, "web_search", query="x")) for number in range(web_tools.CALLS_AT_ONCE)]
    async with asyncio.timeout(10):
        while len(web._work) < web_tools.CALLS_AT_ONCE:
            await asyncio.sleep(0.01)
        answer, failed = await ask(made, 99, "web_fetch", url="http://site.test/a")
        assert failed and "wait for them" in answer["error"] and web._left["web_fetch"] == web_tools.PAGES_MAX  # it counts as none
        fake.hold.set()
        assert [failed for _, failed in await asyncio.gather(*open_calls)] == [False] * web_tools.CALLS_AT_ONCE


async def test_searches_go_one_at_a_time_and_end_with_the_turn(fake: FakeWeb, tmp_path: Path) -> None:
    fake.hold.clear()
    web = fake.web(tmp_path)
    first, second = WebTurn(web), WebTurn(web)
    calls = [asyncio.create_task(ask(turn(item), 1, "web_search", query=f"q{n}")) for n, item in enumerate((first, second))]
    async with asyncio.timeout(10):
        while not fake.asked:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        assert len(fake.asked) == 1
        await first.end()
        assert await calls[0] == ({"error": "the turn has ended"}, True)
        while len(fake.asked) < 2:  # its place is free again
            await asyncio.sleep(0.01)
        fake.hold.set()
        assert not (await calls[1])[1]
