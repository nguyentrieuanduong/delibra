"""The hidden browser's only way out: a loopback proxy that lives for one job.

It resolves each name itself, refuses non-public addresses and connects to the address it
checked, so a page cannot reach this machine or the local network, also not by changing its
DNS answer. Only a browser that knows the job's secret can use it.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
import contextlib
import hmac
import secrets
from urllib.parse import urlsplit

HEAD_MAX_BYTES = 64 * 1024
CONNECT_SECONDS = 15
CHUNK = 64 * 1024
PORTS = frozenset({80, 443})
_HOP = frozenset({b"connection", b"proxy-connection", b"keep-alive", b"proxy-authorization", b"upgrade"})

Vetted = Callable[[str, int], Awaitable[tuple[str, int]]]


class _Refused(Exception):
    pass


class _Spent(Exception):
    """The next bytes do not fit into the job's allowance; none of them were forwarded."""


class JobProxy:
    """`vetted` returns the checked address or raises; `limit` is the job's byte allowance, shared
    by all its connections: what does not fit is not forwarded, headers and tunnels included."""

    def __init__(self, vetted: Vetted, limit: int) -> None:
        self._vetted, self._limit = vetted, limit
        self.used = 0
        self.refused = 0
        self.username, self.password = "job", secrets.token_urlsafe(32)
        self._wanted = b"Basic " + base64.b64encode(f"{self.username}:{self.password}".encode())
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task] = set()

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.sockets[0].getsockname()[1]

    @property
    def exhausted(self) -> bool:
        return self.used >= self._limit

    def _spend(self, amount: int) -> None:
        """Before forwarding, and without an await in between, so connections cannot share a byte."""

        if self.used + amount > self._limit:
            self.used = self._limit  # the job is over: nothing more is forwarded for it
            raise _Spent
        self.used += amount

    async def __aenter__(self) -> "JobProxy":
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, limit=HEAD_MAX_BYTES)
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            await self._handle(reader, writer)
        except _Refused:
            self.refused += 1
            with contextlib.suppress(OSError):
                await self._answer(writer, b"403 Forbidden")
        except _Spent:
            writer.transport.abort()  # a cut answer must not look like a complete one
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            pass
        finally:
            self._tasks.discard(task)
            writer.close()

    @staticmethod
    async def _answer(writer: asyncio.StreamWriter, status: bytes, extra: bytes = b"") -> None:
        writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\nConnection: close\r\n" + extra + b"\r\n")
        await writer.drain()

    async def _open(self, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if port not in PORTS or self.exhausted:
            raise _Refused
        try:
            address, real_port = await self._vetted(host, port)
        except Exception as exc:
            raise _Refused from exc
        return await asyncio.wait_for(asyncio.open_connection(address, real_port, limit=HEAD_MAX_BYTES), CONNECT_SECONDS)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), CONNECT_SECONDS)
        line, *rows = head[:-4].split(b"\r\n")
        method, target, version = line.split(b" ")
        fields = [(name.strip().lower(), value.strip()) for name, _, value in (row.partition(b":") for row in rows)]
        given = next((value for name, value in fields if name == b"proxy-authorization"), b"")
        if not hmac.compare_digest(given, self._wanted):
            await self._answer(writer, b"407 Proxy Authentication Required", b'Proxy-Authenticate: Basic realm="job"\r\n')
            return
        if method == b"CONNECT":
            parts = urlsplit("//" + target.decode("ascii"))
            upstream, out = await self._open(parts.hostname or "", parts.port or 443)
            try:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                await self._both(self._copy(reader, out), self._copy(upstream, writer))
            finally:
                out.close()
            return
        parts = urlsplit(target.decode("ascii"))
        if parts.scheme != "http" or parts.username is not None:
            raise _Refused
        length = next((value for name, value in fields if name == b"content-length"), b"0")
        if any(name == b"transfer-encoding" for name, _ in fields) or not length.isdigit():
            raise _Refused
        upstream, out = await self._open(parts.hostname or "", parts.port or 80)
        try:
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            kept = b"".join(name + b": " + value + b"\r\n" for name, value in fields if name not in _HOP)
            asked = b" ".join((method, path.encode("ascii"), version)) + b"\r\n" + kept + b"Connection: close\r\n\r\n"
            self._spend(len(asked))
            out.write(asked)
            # Exactly this request's body: later bytes on the connection are never forwarded.
            await self._copy(reader, out, int(length))
            answer = await upstream.readuntil(b"\r\n\r\n")
            status, *rows = answer[:-4].split(b"\r\n")
            rows = [row for row in rows if row.partition(b":")[0].strip().lower() not in _HOP]
            passed = b"\r\n".join((status, *rows, b"Connection: close")) + b"\r\n\r\n"
            # Headers too: empty answers are traffic as well, and so are the headers left out here.
            self._spend(max(len(answer), len(passed)))
            writer.write(passed)
            await self._copy(upstream, writer)
        finally:
            out.close()

    @staticmethod
    async def _both(*copies: Awaitable[None]) -> None:
        tasks = [asyncio.ensure_future(copy) for copy in copies]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            ended = await asyncio.gather(*tasks, return_exceptions=True)
        if any(isinstance(result, _Spent) for result in ended):
            raise _Spent

    async def _copy(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, left: int | None = None) -> None:
        while left is None or left > 0:
            data = await reader.read(CHUNK if left is None else min(CHUNK, left))
            if not data:
                return
            self._spend(len(data))
            if left is not None:
                left -= len(data)
            writer.write(data)
            await writer.drain()
