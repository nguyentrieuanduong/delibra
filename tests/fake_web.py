"""Exa's MCP server and some websites on this machine, so that no test leaves it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

from app.download_fetch import Fetcher
from app.web_pages import Exa, Web

LIMITED = {"_meta": {"ai.exa/rateLimited": True}, "isError": True, "content": [{"type": "text", "text": "You've hit Exa's free MCP rate limit."}]}


def said(text: str, **more: object) -> dict:
    return {"content": [{"type": "text", "text": text}], **more}


class FakeWeb:
    """`sites`: (status, headers, body) by host and path. `exa`: gives the MCP result of one call."""

    def __init__(self) -> None:
        self.sites: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.exa: Callable[[str, dict], dict] = lambda tool, arguments: said(f"{tool} says: " + "word " * 60)
        self.exa_body: bytes | None = None  # instead of a well-formed answer
        self.exa_status, self.exa_headers = 200, {}
        self.asked: list[tuple[str, dict]] = []
        self.visited: list[str] = []
        self.addresses: dict[str, str] = {}  # where a name leads; else to this stand-in
        self.lookup_seconds = 0.0
        self.hold = threading.Event()
        self.hold.set()
        self.port = 0

    def web(self, home: Path) -> Web:
        async def resolve(host: str, _port: int) -> list[tuple[str, int]]:
            await asyncio.sleep(self.lookup_seconds)
            if host == "unknown.test":
                raise OSError("unknown")
            return [(self.addresses.get(host, "127.0.0.1"), self.port)]

        return Web(home, fetcher=Fetcher(resolve=resolve, address_allowed=lambda address: not address.startswith("192.168.")),
                   exa=Exa(f"http://127.0.0.1:{self.port}/mcp"))

    def page(self, address: str, text: str, kind: str = "text/html; charset=utf-8", status: int = 200, **headers: str) -> None:
        self.sites[address] = (status, {"Content-Type": kind, **headers}, text.encode())


@contextmanager
def fake_web() -> Iterator[FakeWeb]:
    fake = FakeWeb()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def _answer(self, status: int, headers: dict[str, str], body: bytes) -> None:
            fake.hold.wait(20)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            address = (self.headers["Host"] or "") + self.path
            fake.visited.append(address)
            self._answer(*fake.sites.get(address, (404, {"Content-Type": "text/html"}, b"no")))

        def do_POST(self) -> None:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["params"]
            fake.asked.append((request["name"], request["arguments"]))
            # As JavaScript writes it: every character as it is, but for half an emoji.
            body = fake.exa_body or b"event: message\ndata: " + json.dumps(
                {"jsonrpc": "2.0", "id": 1, "result": fake.exa(request["name"], request["arguments"])},
                ensure_ascii=False).encode("utf-8", "backslashreplace") + b"\n\n"
            self._answer(fake.exa_status, {"Content-Type": "text/event-stream", **fake.exa_headers}, body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    fake.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield fake
    finally:
        fake.hold.set()
        server.shutdown()
        server.server_close()
        thread.join()
