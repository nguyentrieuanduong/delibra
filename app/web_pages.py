"""Web search and web pages for agents whose program has no web tools of its own (design 2027-01-01).

Search goes to Exa's public MCP server, without a key. A page is read by this Mac and, when that fails, by Exa, or the
other way round (Settings → Agents). Delibra saves none of it; Pi keeps what it was given in its own chat file.
"""

from __future__ import annotations

import asyncio
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.agents.pi import writable
from app.config import read_web_pages_first
from app.download_fetch import HEAD_BYTES, Fetcher, FetchError, HomeNetwork, refuse_layers
from app.download_rules import file_kind, header_charset, is_xhtml, one_line, url_flags
from app.page_text import Deadline, decode_text, read_text
from app.pi_sandbox import settled

EXA_URL = "https://mcp.exa.ai/mcp"
EXA_SECONDS = 12.0  # for one search or part of a page, with all its tries
EXA_ANSWER_MAX = 1024 * 1024
EXA_PAGE_CHARS = 40_000  # the most it gives at once
RETRY_SECONDS = 1.5
LONG_WAIT = 12  # seconds: its free limit is for a day, and once used up it names a wait of hours
RESULTS = 5
RESULT_CHARS, RESULT_BYTES = 1_500, 3_600  # all five then fit in one answer, in any script
QUERY_MAX_CHARS = 400
PAGE_MAX_BYTES = PAGE_MAX_CHARS = 5 * 1024 * 1024
URL_MAX_CHARS = 2_000
PAGE_SECONDS, TEXT_SECONDS = 20.0, 10.0
SHORT_PAGE_CHARS = 200  # less than this is often a page that needs JavaScript, or a refusal
PAGES_AT_ONCE = 4
BUSY = "the search service is busy; try again later, or go on without it"
SHORTENED = " […shortened; open the page to read on]"
THIS_MAC = "this Mac, just now"
STORED_COPY = "Exa: a stored copy, which may be out of date"
STORED_PIECES = f"{STORED_COPY}; asked for in pieces, and a change of it between two of them may not be noticed"
SEAM_CHARS = 1_000  # so much of the part before is asked for again, to see that the next one belongs to it
OTHER_PART = "the search service gave another part of the page than it was asked for"
NO_FIT = ("what Exa gives now does not fit the part before, so its copy of this page has probably changed; to read the present one, "
          "open the address again without page and offset")
# These see up to EXA_ANSWER_MAX of text while all of Delibra waits, so none may begin with a repetition.
_SEPARATOR = re.compile(r"\n---\n+(?=Title: )")
_LINE_END = re.compile(r"\r\n|\r|\n")  # of an event: JSON may hold the other characters that str.splitlines() ends a line at
# What Exa puts before the text, in every part: the title, the address, and the date and author when it knows them. And what
# it puts after a part, when the page has more than one.
_HEAD = re.compile(r"\A(?:#[^\n]*\n)?URL: [^\n]*\n(?:(?:Published|Author): [^\n]*\n)*(?:\n|\Z)")
_SHOWING_START = "\n\n[Showing characters "
_SHOWING = re.compile(r"\n\n\[Showing characters ([0-9]{1,9}) to ([0-9]{1,9})\. ([^\]]*)\]\s*\Z")
_WAIT = re.compile(r"[0-9]{1,9}")
_TEXT_TYPES = frozenset({"application/json", "application/xml", "application/javascript", "application/yaml", "application/x-yaml"})
_PAGE_TYPES = frozenset({"text/html", "application/xhtml+xml"})


class WebError(Exception):
    """Nothing was found or read; the text is for the agent."""


class WebRefused(WebError):
    """And no other reader is asked."""


def json_bytes(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def fit(text: str, start: int, chars: int, size: int) -> int:
    """Where a part from `start` ends that has at most `chars` characters, and `size` bytes as JSON."""

    ends = range(start, min(start + chars, len(text)) + 1)
    return ends[max(0, bisect_right(ends, size, key=lambda end: json_bytes(text[start:end])) - 1)]


@dataclass(eq=False)
class Page:
    """No page is kept further than PAGE_MAX_CHARS: what comes after is left out, and `cut` says so."""

    url: str  # after redirects
    text: str
    read_by: str
    more_at: int | None = None  # where Exa goes on with a page it gave only a part of
    head: int = 0  # so many characters of `text` are what Exa puts before it
    cut: bool = False
    reading: asyncio.Lock = field(default_factory=asyncio.Lock)  # one call at a time reads on

    def __post_init__(self) -> None:
        self.add("", self.more_at)

    def add(self, text: str, more_at: int | None) -> None:
        self.text, self.more_at = self.text + text, more_at
        if len(self.text) > PAGE_MAX_CHARS or len(self.text) == PAGE_MAX_CHARS and more_at is not None:
            self.text, self.more_at, self.cut = self.text[:PAGE_MAX_CHARS], None, True

    def letters(self) -> int:
        """How much there is to read, without Exa's head and blanks; at least SHORT_PAGE_CHARS when it is that much."""

        return sum(map(len, self.text[self.head:].split(None, SHORT_PAGE_CHARS)))


@dataclass(frozen=True)
class Part:
    """What Exa gives of a page at once."""

    head: str
    text: str
    more_at: int | None


def _units(text: str) -> int:
    """Its length as JavaScript counts."""

    return len(text.encode("utf-16-le")) // 2


def _shortened(item: str) -> str:
    if fit(item, 0, RESULT_CHARS, RESULT_BYTES) == len(item):
        return item
    return item[:fit(item, 0, RESULT_CHARS - len(SHORTENED), RESULT_BYTES - json_bytes(SHORTENED))] + SHORTENED


class Exa:
    def __init__(self, url: str = EXA_URL) -> None:
        self._url = url

    async def search(self, query: str) -> str:
        found = await self._call("web_search_exa", {"query": query, "numResults": RESULTS})
        return "\n\n---\n\n".join(map(_shortened, map(str.strip, _SEPARATOR.split(found.strip())[:RESULTS])))

    async def page(self, url: str, offset: int = 0) -> Part:
        """The text from `offset` on. Places count as in JavaScript: an emoji is two."""

        given = await self._call("web_fetch_exa", {"urls": [url], "maxCharacters": EXA_PAGE_CHARS, "offset": offset})
        head = found.end() if (found := _HEAD.match(given)) is not None else 0
        shown = _SHOWING.match(given, max(0, given.rfind(_SHOWING_START)))
        if shown is None and not offset:
            return Part(given[:head], given[head:], None)
        text = given[head:shown.start() if shown is not None else None]
        if shown is None or int(shown[1]) != offset or int(shown[2]) - offset != _units(text):
            raise WebError(NO_FIT if offset else OTHER_PART)
        return Part(given[:head], text, int(shown[2]) if "offset=" in shown[3] and text else None)

    async def _call(self, tool: str, arguments: dict[str, Any]) -> str:
        reason = "the search service did not answer in time"
        try:
            async with asyncio.timeout(EXA_SECONDS):
                while (result := await self._ask(tool, arguments)) is None:
                    reason = BUSY
                    await asyncio.sleep(RETRY_SECONDS)
                return result
        except TimeoutError:
            raise WebError(reason) from None
        except httpx.HTTPError as exc:
            raise WebError(f"the search service could not be reached: {type(exc).__name__}") from exc

    async def _ask(self, tool: str, arguments: dict[str, Any]) -> str | None:
        """None: asked too often."""

        # Without a key Exa takes IPv4 only.
        transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0")
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        async with (httpx.AsyncClient(transport=transport, trust_env=False, timeout=None) as client,
                    client.stream("POST", self._url, json=request,
                                  headers={"Accept": "application/json, text/event-stream"}) as response):
            if response.status_code == 429:
                if (wait := _WAIT.fullmatch(response.headers.get("retry-after", ""))) and int(wait[0]) > LONG_WAIT:
                    raise WebError(_used_up(int(wait[0])))
                return None
            if response.status_code != 200:
                raise WebError(f"the search service answered HTTP {response.status_code}")
            try:
                refuse_layers(response)
            except FetchError as exc:
                raise WebError(f"the search service's answer could not be read: {exc.reason}") from exc
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > EXA_ANSWER_MAX:
                    raise WebError("the search service's answer was too large")
        return _result(body.decode("utf-8", "replace"))


def _used_up(seconds: int) -> str:
    left = f"{round(seconds / 3_600)} h" if seconds >= 5_400 else f"{max(1, round(seconds / 60))} min"
    return (f"the search service's free limit is used up for about {left}; go on without it, and say in your answer that it was missing. "
            "Pages this Mac can read by itself still work")


def _result(body: str) -> str | None:
    """The text of one MCP answer, sent as JSON or as one event; None: asked too often."""

    event = next((line[5:] for line in _LINE_END.split(body) if line.startswith("data:")), body)
    try:
        answer = json.loads(event)
        result = answer.get("result")
        if result is None:
            raise WebError("the search service refused the request")
        if (result.get("_meta") or {}).get("ai.exa/rateLimited") is True:
            return None
        text = writable("".join(part["text"] for part in result["content"] if part.get("type") == "text"))
    except (ValueError, RecursionError, KeyError, TypeError, AttributeError):
        raise WebError("the search service's answer could not be read") from None
    if result.get("isError"):
        raise WebError(f"the search service reported: {text[:200]}")
    return text


async def _converted(make: Callable[..., str], *given: object, **named: object) -> str:
    """`make` in a thread, which has ended when this does: also when the turn ends first."""

    end = Deadline(TEXT_SECONDS)
    work = asyncio.ensure_future(asyncio.to_thread(make, *given, **named, end=end))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        end.stop()
        await settled(work)
        if not work.cancelled():
            work.exception()  # so that nothing reports it as lost
        raise


class Web:
    """One for all of Delibra, so that its limits count over all turns."""

    def __init__(self, home: Path, *, fetcher: Fetcher | None = None, exa: Exa | None = None) -> None:
        self._home, self._fetcher, self._exa = home, fetcher or Fetcher(), exa or Exa()
        self._searching, self._reading = asyncio.Lock(), asyncio.Semaphore(PAGES_AT_ONCE)
        self._converting = asyncio.Lock()  # at once they would only slow each other down, past their time limit

    async def search(self, query: str) -> str:
        query = one_line(query)
        if not query:
            raise WebError("the query is empty")
        if len(query) > QUERY_MAX_CHARS:
            raise WebError(f"the query is over {QUERY_MAX_CHARS} characters; ask for one thing in a few words")
        async with self._searching:
            return await self._exa.search(query) or "Nothing was found."

    async def page(self, url: str) -> Page:
        if len(url) > URL_MAX_CHARS:  # first: the patterns below take seconds for a very long one
            raise WebError(f"this address is refused: it is over {URL_MAX_CHARS:,} characters")
        if flags := url_flags(url):
            raise WebError(f"this address is refused: {', '.join(flags)}")
        async with self._reading:
            parts, clock = urlsplit(url), asyncio.get_running_loop().time
            until = clock() + PAGE_SECONDS
            try:
                async with asyncio.timeout_at(until):
                    # Also before Exa is asked: names inside the home network are not its business.
                    await self._fetcher.vetted((parts.hostname or "").lower(), parts.port or (443 if parts.scheme == "https" else 80))
            except TimeoutError:
                raise WebError("looking up the host took too long") from None
            except FetchError as exc:
                raise WebError(exc.reason) from exc
            readers = [partial(self._direct, until=until), self._stored]
            if await asyncio.to_thread(read_web_pages_first, self._home) == "exa":
                readers.reverse()
            best, most, reasons = None, 0, []
            for reader in readers:
                try:
                    page = await reader(url)
                except WebRefused:
                    raise
                except WebError as exc:
                    reasons.append(str(exc))
                    continue
                if (letters := page.letters()) >= SHORT_PAGE_CHARS:
                    return page
                if not letters:
                    reasons.append(f"{'this Mac' if page.read_by == THIS_MAC else 'Exa'} found no text on the page; it may need JavaScript")
                elif letters > most:
                    best, most = page, letters
            if best is None:
                raise WebError("; ".join(reasons))
            return best

    async def read_on(self, page: Page) -> None:
        """Adds the next part of a page that Exa gave only in part. The caller holds `page.reading`."""

        if page.more_at is None:
            return
        seam = page.text[max(page.head, len(page.text) - SEAM_CHARS):]
        async with self._reading:
            part = await self._exa.page(page.url, page.more_at - _units(seam))
        # Exa names no version, so this is all there is to see. More was promised, so a part with nothing new is a change too.
        if part.head != page.text[:page.head] or not part.text.startswith(seam) or part.text == seam:
            raise WebError(NO_FIT)
        page.add(part.text[len(seam):], part.more_at)
        page.read_by = STORED_PIECES

    async def _direct(self, url: str, until: float) -> Page:
        """`until`: by the loop's clock. What came before this reader has used the page's time too."""

        try:
            if (seconds := until - asyncio.get_running_loop().time()) <= 0:
                raise FetchError("no time was left")
            found = await self._fetcher.read(url, limit=PAGE_MAX_BYTES, longest=URL_MAX_CHARS, seconds=seconds)
            kind, charset = found.media.split(";")[0].strip().lower(), header_charset(found.media)
            if (file := file_kind(found.data[:HEAD_BYTES], found.media)) is not None:
                raise FetchError(f"not a text page ({file}); ask Delibra to download it")
            if kind in _PAGE_TYPES:
                async with self._converting:
                    text = await _converted(read_text, found.data, found.final_url, charset=charset, xhtml=is_xhtml(found.media))
            elif kind.startswith("text/") or kind in _TEXT_TYPES or kind.endswith(("+json", "+xml")):
                async with self._converting:
                    text = await _converted(decode_text, found.data, charset, kind=kind)
            else:
                raise FetchError(f"not a text page ({kind or 'no type given'}); ask Delibra to download it")
        except FetchError as exc:
            raise (WebRefused if isinstance(exc, HomeNetwork) else WebError)(f"this Mac could not read it: {exc.reason}") from exc
        return Page(found.final_url, text, THIS_MAC)

    async def _stored(self, url: str) -> Page:
        part = await self._exa.page(url)
        return Page(url, part.head + part.text, STORED_COPY, part.more_at, len(part.head))
