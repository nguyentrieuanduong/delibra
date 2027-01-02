"""`web_search` and `web_fetch` for one turn, offered through Delibra's own MCP listener (design 2027-01-01)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from itertools import count
import secrets
import sys
from typing import Any

from app.mcp_endpoint import Tool, ToolError, request_id_schema, tool_fields
from app.pi_sandbox import settled
from app.web_pages import PAGE_MAX_CHARS, QUERY_MAX_CHARS, URL_MAX_CHARS, Page, Web, WebError, fit, json_bytes

SEARCH, FETCH = "web_search", "web_fetch"
PART_CHARS = 8_000  # small contexts are common
ANSWER_BYTES = 20_000  # as JSON; Pi cuts the middle out of an answer over 20,480
SEARCHES_MAX, PAGES_MAX = 30, 60
CALLS_AT_ONCE = 6  # a call that waits keeps one of the 32 places of the listener, which all agents share
READS_MAX = 5  # parts of a page that Exa is asked for in one call
KEPT_PAGES, KEPT_BYTES = 8, 16 * 1024 * 1024  # in memory; the page read last stays whatever its size
NO_FURTHER = f"Delibra reads no further than about {PAGE_MAX_CHARS:,} characters into a page"
_ID = request_id_schema()
SEARCH_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["request_id", "query"],
    "properties": {"request_id": _ID, "query": {
        "type": "string", "minLength": 1, "maxLength": QUERY_MAX_CHARS,
        "description": "What to find, in plain words. It goes to an outside search service: leave private details out."}},
}
FETCH_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["request_id", "url"],
    "properties": {"request_id": _ID, "url": {"type": "string", "maxLength": URL_MAX_CHARS, "description": "A public http or https address."},
                   "offset": {"type": "integer", "minimum": 0, "description": "Where to read on: next_offset of the part before."},
                   "page": {"type": "string", "description": "To read on: page of the part before."}},
}


class WebTurn:
    """What one turn has asked for, and the pages it is reading."""

    def __init__(self, web: Web) -> None:
        self._web = web
        self._left = {SEARCH: SEARCHES_MAX, FETCH: PAGES_MAX}
        # A page read twice may have changed between, so each reading has a name, and the agent goes on with that. It is
        # counted, so that no two are alike, and begins anew each turn: the agent may still know one from before.
        self._turn, self._readings = f"p{secrets.token_hex(4)}", count(1)
        self._kept: dict[str, Page] = {}  # by that name; one used last is last
        self._names: dict[str, list[str]] = {}  # of all readings of an address, asked for or led to
        self._work: set[asyncio.Task[dict[str, Any]]] = set()

    def tools(self) -> dict[str, Tool]:
        return {
            SEARCH: self._tool(SEARCH, SEARCH_SCHEMA, self._search,
                               "Search the web. Gives up to five pages, each with its address and excerpts."),
            FETCH: self._tool(FETCH, FETCH_SCHEMA, self._fetch,
                              "Read a public web page as text, mostly without its menus and footer. A long page comes in parts: "
                              "call again with its page, and next_offset as offset. For a PDF or another file, ask Delibra to download it."),
        }

    async def end(self) -> None:
        """Once no call is let in any more: ends what the turn asked for, and comes back when it has ended."""

        if not self._work:
            return
        for work in self._work:
            work.cancel()
        ended = asyncio.create_task(asyncio.wait({*self._work}))
        try:
            await asyncio.shield(ended)
        except asyncio.CancelledError:
            await settled(ended)
            raise

    def _tool(self, name: str, schema: dict[str, Any], work: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
              description: str) -> Tool:
        @asynccontextmanager
        async def prepare(arguments: dict[str, Any], admits: Callable[[], bool]) -> AsyncIterator[dict[str, Any]]:
            fields = tool_fields(arguments, schema)
            if unknown := fields.keys() - schema["properties"].keys():
                raise ToolError(f"unknown: {', '.join(sorted(unknown))[:200]}")
            if not admits():
                raise ToolError("the turn has ended")
            if not self._left[name]:
                raise ToolError(f"this turn has used all its {name} calls; go on with what you have")
            if len(self._work) >= CALLS_AT_ONCE:
                raise ToolError(f"{CALLS_AT_ONCE} web calls of this turn are still open; wait for them, then ask again")
            self._left[name] -= 1
            task = asyncio.ensure_future(work(fields))
            self._work.add(task)
            task.add_done_callback(self._work.discard)
            try:
                await asyncio.wait({task})  # a cancelled wait must not pass for a cancelled task
                if task.cancelled():
                    raise ToolError("the turn has ended")
                result = task.result()
            except WebError as exc:
                raise ToolError(str(exc)) from exc
            finally:
                task.cancel()
            yield result

        # Nothing of the project is touched, so no lock of it is taken.
        return Tool(name, description, schema, lambda _arguments, result: result, prepare=prepare, lock=nullcontext)

    async def _search(self, fields: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(fields["query"], str):
            raise ToolError("query must be text")
        return {"results": await self._web.search(fields["query"])}

    async def _fetch(self, fields: dict[str, Any]) -> dict[str, Any]:
        url, offset = fields["url"], fields.get("offset", 0)
        if not isinstance(url, str):
            raise ToolError("url must be text")
        if type(offset) is not int or offset < 0:
            raise ToolError("offset must be a whole number from 0")
        name = fields.get("page")
        if name is not None and not isinstance(name, str):
            raise ToolError("page must be text")
        if offset >= PAGE_MAX_CHARS:
            raise ToolError(NO_FURTHER)
        names = self._names.get(url, [])
        if name is None and offset and names:
            if len(names) > 1:
                raise ToolError(f"this address was read {len(names)} times, and the page may have changed between. Say with page which "
                                f"reading to go on with: {', '.join(names)} (the last one is the newest)")
            name = names[0]
        page = self._kept.get(name) if name in names else None
        fresh = page is None
        if page is None:
            page = await self._web.page(url)
            name = f"{self._turn}-{next(self._readings)}"
            for address in {url, page.url}:
                self._names.setdefault(address, []).append(name)
        assert name is not None
        self._kept.pop(name, None)
        self._kept[name] = page
        self._drop()
        try:
            async with page.reading:
                await self._read_on(page, offset)
                text, goes_on, cut = page.text, page.more_at is not None, page.cut
        finally:
            self._drop()  # it may have grown
        size = len(text)
        if offset and offset >= size:
            raise ToolError(f"the page is read up to character {size} so far; go on from offset {size}" if goes_on else
                            f"the page ends at character {size}")

        def answer(end: int) -> dict[str, Any]:
            note = " ".join(part for part in (
                "This page was read again for this part; it may have changed since." if offset and fresh else "",
                f"The page goes on, but {NO_FURTHER}." if cut and end == size else "") if part)
            return {"url": page.url, "read_by": page.read_by,
                    "characters": f"{offset} to {end} of {'more than ' if goes_on or cut else ''}{size}", "text": text[offset:end],
                    **({"note": note} if note else {}), **({"page": name, "next_offset": end} if end < size or goes_on else {})}

        frame = {**answer(size), "text": "", "page": name, "next_offset": size}
        return answer(fit(text, offset, PART_CHARS, ANSWER_BYTES - json_bytes(frame)))

    async def _read_on(self, page: Page, offset: int) -> None:
        for _ in range(READS_MAX):
            if page.more_at is None or len(page.text) >= offset + PART_CHARS:
                return
            try:
                await self._web.read_on(page)
            except WebError:
                if offset >= len(page.text):
                    raise
                return  # the agent gets what is there, and this error when it goes on
            self._drop()

    def _drop(self) -> None:
        while len(self._kept) > KEPT_PAGES or (
                len(self._kept) > 1 and sum(sys.getsizeof(page.text) for page in self._kept.values()) > KEPT_BYTES):
            del self._kept[next(iter(self._kept))]
