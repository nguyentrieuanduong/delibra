"""Delibra's MCP endpoint for agent request tools (design 2026-12-05, amendment 2026-12-17).

Stateless Streamable HTTP with JSON responses: initialize, notifications, ping,
tools/list and tools/call. A private listener on 127.0.0.1, with a port the OS picks,
serves it in Delibra's own process and event loop, never on Delibra's own socket, so
it works whatever --host Delibra binds. One registered path per turn; it expires with
the turn.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
import contextlib
from dataclasses import dataclass, field
from hashlib import sha256
import inspect
import json
import logging
import re
import secrets
import socket
from typing import Any, Literal
from urllib.parse import quote

from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send
import uvicorn


LOGGER = logging.getLogger(__name__)
SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
BODY_LIMIT = 64 * 1024
BODY_SECONDS = 10
CONCURRENCY_LIMIT = 32
SUFFIX_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
TURN_NOT_ACTIVE = -32001
TOOL_NOT_ALLOWED = -32002
WARN_UNAVAILABLE = "Delibra tools were unavailable in this turn"
WARN_CALL_FAILED = "Delibra tool call failed: {tool}"
WARN_UI_STALE = "a question was saved but the page did not update live; reload to see it"
VERIFY_SECONDS = 10
LOCK_BUSY = "Delibra was busy with another request; the call was not recorded, so call again with the same request_id"
STILL_RUNNING = "this call is still being carried out; call again with the same request_id and arguments"
LOST_MAX = 32
LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1"})
_AUTHORITY = re.compile(r"(?:127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})")
_SUFFIX_IN_PATH = re.compile(r"(round-[0-9]+-)[a-z0-9]{8}")
LockFactory = Callable[[], contextlib.AbstractAsyncContextManager[Any]]


class ToolError(ValueError):
    """A call broke the tool's contract; the agent gets this message and may retry."""


class TurnClosing(Exception):
    """The turn ended before this call took the lock; nothing was changed."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict[str, Any]
    # Runs under the lock after the closing check; raises ToolError for a bad call. May be async:
    # it is then awaited with the lock held, and the turn waits for it to end.
    # With `prepare`, its result is the second argument.
    handler: Callable[..., dict[str, Any] | Awaitable[dict[str, Any]]]
    # Runs after the lock is released, when the handler changed something (live UI event). May be async.
    after: Callable[[], object] | None = None
    # Waits until the turn can take this call; may raise ToolError. The turn is checked again after it.
    ready: Callable[[], Awaitable[None]] | None = None
    # Slow reads the handler needs, and the call's place under the turn's limits, entered before the
    # lock is taken and left when the call ends;
    # may raise ToolError. It stores nothing: the turn does not wait for it to end. Its second argument
    # says whether the turn still takes calls: once it does not, no further read may start.
    prepare: Callable[[dict[str, Any], Callable[[], bool]], contextlib.AbstractAsyncContextManager[Any]] | None = None
    # A lock of the tool's own instead of the turn's, and how long a call waits for it.
    lock: LockFactory | None = None
    lock_seconds: float | None = None
    # The largest arguments in bytes, for a tool that needs more than the usual request (BODY_LIMIT).
    payload_limit: int | None = None

    @property
    def body_limit(self) -> int:
        return BODY_LIMIT if self.payload_limit is None else self.payload_limit + BODY_LIMIT

    def listing(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "inputSchema": self.input_schema}


def request_id_schema(what: str = "call") -> dict[str, Any]:
    return {"type": "string", "pattern": f"^{REQUEST_ID.pattern}$",
            "description": f"A new id you choose for this {what}; reuse it only to retry the same call."}


def tool_fields(arguments: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """The arguments without request_id; ToolError when a required one is missing."""

    missing = [key for key in schema["required"] if key not in arguments]
    if missing:
        raise ToolError(f"missing: {', '.join(missing)}")
    return {key: value for key, value in arguments.items() if key != "request_id"}


@dataclass(frozen=True)
class _Call:
    name: str
    digest: str
    done: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(eq=False)
class McpTurn:
    path: str  # decoded, as Starlette matches it
    url: str
    project_id: str
    session_id: str
    round_n: int
    tools: dict[str, Tool]
    lock: LockFactory
    state: Literal["open", "closing", "closed"] = "open"
    initialized: bool = False
    listed: bool = False
    list_failed: bool = False
    # The CLI reported its own MCP startup failure (Claude init status; Task 7).
    cli_unavailable: bool = False
    # Calls of offered tools that reached Delibra; every other name only counts here.
    received: Counter[str] = field(default_factory=Counter)
    refused_calls: int = 0
    # Tools whose admitted call failed inside Delibra.
    failed: dict[str, None] = field(default_factory=dict)
    # Offered tools' calls as the CLI's own stream reported them (Task 8); bounded by the tool set.
    cli_reported: Counter[str] = field(default_factory=Counter)
    cli_failed: Counter[str] = field(default_factory=Counter)
    # Successful answers Delibra gave by tool, also a retry's saved one: a caller other than the
    # CLI makes this higher than the CLI's own count.
    answered: Counter[str] = field(default_factory=Counter)
    # Why the last call of each tool was refused, also before its handler; a later saved one clears
    # it. The runner reads it with the turn, so a caller cannot make it grow: offered tools only.
    refused: dict[str, str] = field(default_factory=dict)
    # The same reasons, kept when a later saved call clears one.
    last_refusal: dict[str, str] = field(default_factory=dict)
    # Whether the last call of each tool succeeded, as the CLI's own stream reported it.
    cli_last_ok: dict[str, bool] = field(default_factory=dict)
    # A saved call whose live page update failed (R1 B5).
    ui_stale: bool = False
    # Mutations wait for this: set at registration, or by the runner after a clean Claude
    # init when the turn runs without --safe-mode (R1 B2). Discovery never waits.
    verified: asyncio.Event = field(default_factory=asyncio.Event)
    # request_id -> (tool name, arguments digest, result): retries of the same tool and
    # arguments return the same result; another tool or other arguments are refused (step 2, F3).
    results: dict[str, tuple[str, str, dict[str, Any]]] = field(default_factory=dict)
    # Calls that were not recorded: cleared when a retry that starts later is saved. One that came too
    # early is known by its tool and content without request_id; one that waited too long for a lock also
    # by its request_id, because the files may have changed before the next call with the same content.
    # At most LOST_MAX; one more marks the tool as failed for good.
    lost: dict[str, str] = field(default_factory=dict)
    # request_id -> the call being prepared or carried out: a retry waits for its outcome.
    running: dict[str, "_Call"] = field(default_factory=dict)
    started: int = 0
    idle: asyncio.Event = field(default_factory=asyncio.Event)
    # The CLI process's liveness, bound by the runner right after spawn (R3 B3); None before.
    alive: Callable[[], bool] | None = None

    def __post_init__(self) -> None:
        self.idle.set()

    def admits(self) -> bool:
        """New calls only while the turn is open and its CLI has not exited. Checked at the
        HTTP entry and again under the lock, so no polling interval opens a window (R3 B3)."""

        return self.state == "open" and (self.alive is None or self.alive())

    def note_cli_call(self, name: str, ok: bool) -> None:
        if name in self.tools:  # only offered tools: bounded state (R1 B10)
            self.cli_reported[name] += 1
            self.cli_last_ok[name] = ok
            if not ok:
                self.cli_failed[name] += 1

    def refusal(self, name: str) -> str | None:
        """Why the agent's last attempt with this tool came to nothing; None: it did not."""

        if name in self.refused:
            return self.refused[name]
        if self.cli_last_ok.get(name, True):
            return None
        # The CLI itself ended on a failed call. Another program with the turn's URL may have made a
        # good one since; only the CLI's own report settles it.
        if self.cli_reported[name] > self.received[name]:
            return "the call did not reach Delibra"
        return self.last_refusal.get(name, "the agent got no answer to its last call")

    def body_limit(self) -> int:
        """The largest request this turn may send. A closed turn has no more than the usual."""

        return max((tool.body_limit for tool in self.tools.values()), default=BODY_LIMIT) if self.admits() else BODY_LIMIT

    def lose(self, content: str, name: str) -> None:
        """A call that was not recorded: the turn warns unless a retry saves it (data completeness)."""

        if content in self.lost or len(self.lost) < LOST_MAX:
            self.lost[content] = name
        else:
            self.failed.setdefault(name, None)

    def warnings(self) -> list[str]:
        """Design "Failure detection"; a healthy turn that calls no tool stays quiet."""

        if not self.initialized or not self.listed or self.list_failed or self.cli_unavailable:
            return [WARN_UNAVAILABLE]
        failed = dict(self.failed)
        for name in self.lost.values():
            failed.setdefault(name, None)
        for name, count in self.cli_failed.items():
            # A failed call that never reached Delibra: the CLI saw more calls than arrived.
            # Totals, not failures only, so one received call cannot mask a later cancel.
            if count and self.cli_reported[name] > self.received[name]:
                failed.setdefault(name, None)
        notes = [WARN_CALL_FAILED.format(tool=name) for name in failed]
        if self.ui_stale:
            notes.append(WARN_UI_STALE)
        return notes

    async def close(self) -> None:
        """No new call is admitted; a started call finishes and is recorded first (Codex #2).
        Called by the runner once the CLI exits (R1 B3) and again by Auto's cleanup (no-op)."""

        if self.state == "closed":
            return
        self.state = "closing"
        try:
            await self.idle.wait()
        finally:
            self.state = "closed"


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is not allowed")  # NaN, Infinity, -Infinity


def _valid_id(value: object) -> bool:
    # JSON-RPC ids are strings or integers; bool is an int in Python and is refused.
    return (isinstance(value, str) and len(value) <= 256) or (type(value) is int)


def message_problem(message: object) -> str | None:
    """Why one JSON-RPC message is invalid, or None."""

    if not isinstance(message, dict):
        return "one JSON-RPC message per request"
    if message.get("jsonrpc") != "2.0":
        return 'jsonrpc must be "2.0"'
    if not isinstance(message.get("method"), str):
        return "method must be text"
    if "id" in message and not _valid_id(message["id"]):
        return "id must be text or an integer"
    if "params" in message and not isinstance(message["params"], dict):
        return "params must be an object"
    return None


def authority_ok(value: str, port: int | None) -> bool:
    match = _AUTHORITY.fullmatch(value)
    return port is not None and match is not None and int(match.group(1)) == port


def _error(request_id: Any, code: int, message: str, status: int = 200) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}},
                        status_code=status)


def _result(request_id: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": result})


class McpService:
    def __init__(self) -> None:
        self.port: int | None = None
        self._turns: dict[str, McpTurn] = {}
        self._server: _QuietServer | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def available(self) -> bool:
        return (self._server is not None and self._server.started
                and self._task is not None and not self._task.done())

    def turn(self, path: str) -> McpTurn | None:
        return self._turns.get(path)

    def register(self, *, project_name: str, agent_name: str, project_id: str, session_id: str,
                 round_n: int, tools: dict[str, Tool], lock: LockFactory, force: bool = False,
                 verify_init: bool = False) -> McpTurn:
        """Before the CLI starts. ``force`` is for tests that drive build_app without a socket.
        ``verify_init``: mutations wait until the runner has checked the CLI's init (Claude)."""

        if not (self.available or force) or self.port is None:
            raise RuntimeError("Delibra's tool listener is not running")
        while True:
            suffix = "".join(secrets.choice(SUFFIX_ALPHABET) for _ in range(8))
            segments = (project_name, agent_name, f"round-{round_n}-{suffix}")
            path = "/mcp/" + "/".join(segments)
            if path not in self._turns:
                break
        url = f"http://127.0.0.1:{self.port}/mcp/" + "/".join(quote(part, safe="") for part in segments)
        turn = McpTurn(path=path, url=url, project_id=project_id, session_id=session_id,
                       round_n=round_n, tools=tools, lock=lock)
        if not verify_init:
            turn.verified.set()
        self._turns[path] = turn
        return turn

    def forget(self, turn: McpTurn) -> None:
        """Drop a turn from the registry; it is closed first if it was not."""

        turn.state = "closed"
        self._turns.pop(turn.path, None)

    async def start(self) -> None:
        """Bind 127.0.0.1:0 and serve; on failure log, and every turn uses files."""

        try:
            sock = _bind_listener()
        except OSError:
            LOGGER.warning("Delibra's tool listener could not start; agent requests use files", exc_info=True)
            return
        self.port = sock.getsockname()[1]
        # access_log stays True: False would clear the shared `uvicorn.access` logger's handlers
        # and Delibra's own access lines with them (uvicorn 0.51 Config.configure_logging; R1 Q1).
        # The main app's QuietPollFilter drops /mcp/ lines instead (turn URLs stay out of logs).
        config = uvicorn.Config(
            build_app(self), lifespan="off", log_config=None, proxy_headers=False,
            server_header=False, date_header=False, limit_concurrency=CONCURRENCY_LIMIT,
            timeout_graceful_shutdown=2,
        )
        self._server = _QuietServer(config)
        self._task = asyncio.create_task(self._server.serve(sockets=[sock]), name="delibra-mcp-listener")
        self._task.add_done_callback(_log_failure)
        for _ in range(250):  # at most 5 s
            if self._server.started or self._task.done():
                break
            await asyncio.sleep(0.02)
        if not self.available:
            LOGGER.warning("Delibra's tool listener did not start; agent requests use files")
            await self.stop()
            return
        LOGGER.info("Delibra's tool listener is on 127.0.0.1:%d", self.port)

    async def stop(self) -> None:
        for turn in list(self._turns.values()):
            turn.state = "closed"
        self._turns.clear()
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=5)
            except (TimeoutError, Exception):  # a failure was logged when it happened
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)
        self._server = self._task = None
        self.port = None


def build_app(service: McpService) -> Starlette:
    async def endpoint(request: Request) -> Response:
        peer = request.client.host if request.client else ""
        if (peer not in LOOPBACK_PEERS
                or not authority_ok(request.headers.get("host", ""), service.port)
                or "origin" in request.headers
                or request.headers.get("sec-fetch-site", "none") != "none"):
            return Response("Forbidden", status_code=403)
        if request.method != "POST":
            return Response(status_code=405, headers={"Allow": "POST"})
        # scope["path"]: decoded once by the server. request.url.path re-parses it, so a
        # decoded "?" or "#" in a project or agent name would cut the path (review R1 B4).
        path = request.scope["path"]
        turn = service.turn(path)
        limit = BODY_LIMIT if turn is None else turn.body_limit()
        body = bytearray()
        try:
            async with asyncio.timeout(BODY_SECONDS):  # a stalled sender frees its slot (R1 B10)
                async for chunk in request.stream():
                    body.extend(chunk)
                    if len(body) > limit:
                        return Response("Request body too large", status_code=413)
        except TimeoutError:
            return Response("Request body too slow", status_code=408)
        except ClientDisconnect:  # the CLI was stopped mid-request: nobody reads a reply
            return Response(status_code=400)
        try:
            message = json.loads(body, parse_constant=_no_constant)
        except (ValueError, RecursionError):
            return _error(None, -32700, "parse error", 400)
        try:
            # The whole envelope must encode back (the response echoes the id): a lone surrogate
            # anywhere, or 1e999 (parsed as inf), is refused before any handler (R2 B6).
            json.dumps(message, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (UnicodeEncodeError, ValueError):
            return _error(None, -32600, "the message must be valid Unicode text with finite numbers", 400)
        problem = message_problem(message)  # review R1 B6: nothing malformed reaches a handler
        if problem is not None:
            ident = message.get("id") if isinstance(message, dict) and _valid_id(message.get("id")) else None
            return _error(ident, -32600, problem, 400)
        method, request_id = message["method"], message.get("id")
        turn = service.turn(path)
        if turn is None or not turn.admits():
            LOGGER.info("MCP request for an inactive turn refused: %s", log_label(path))
            return _error(request_id, TURN_NOT_ACTIVE, "turn not active", 404)
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        called = params.get("name") if method == "tools/call" and "id" in message else None
        called = turn.tools.get(called) if isinstance(called, str) else None
        if len(body) > (BODY_LIMIT if called is None else called.body_limit):  # the larger limit is a call's
            return Response("Request body too large", status_code=413)
        if "id" not in message:
            return Response(status_code=202)
        if method == "initialize":
            turn.initialized = True
            asked = params.get("protocolVersion")
            return _result(request_id, {
                "protocolVersion": asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "delibra", "version": "1"},
            })
        if method == "ping":
            return _result(request_id, {})
        if method == "tools/list":
            try:
                listing = [tool.listing() for tool in turn.tools.values()]
            except Exception:
                turn.list_failed = True
                LOGGER.exception("MCP tools/list failed for %s", log_label(turn.path))
                return _error(request_id, -32603, "tools unavailable", 500)
            turn.listed = True
            return _result(request_id, {"tools": listing})
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in turn.tools:
                turn.refused_calls += 1  # one counter, never keyed by a caller's name (R1 B10)
                return _error(request_id, TOOL_NOT_ALLOWED, "tool not allowed in this turn")
            turn.received[name] += 1
            try:
                payload, is_error = await call_tool(turn, name, params.get("arguments", {}))
            except TurnClosing:
                return _error(request_id, TURN_NOT_ACTIVE, "turn not active", 404)
            return _result(request_id, {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                "structuredContent": payload, "isError": is_error,
            })
        return _error(request_id, -32601, f"method not found: {method}")

    class _Endpoint:
        """An ASGI endpoint: Starlette's Route applies no method list to it, so every method
        reaches the peer/Host/Origin checks and the 405 above (R3 Q8). A function endpoint
        gets a router-level 405 first, before the Host check, advertising its method list."""

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            response = await endpoint(Request(scope, receive))
            await response(scope, receive, send)

    return Starlette(routes=[Route("/mcp/{rest:path}", _Endpoint())])


async def call_tool(turn: McpTurn, name: str, arguments: Any) -> tuple[dict[str, Any], bool]:
    """(structured result, is_error); raises TurnClosing when the turn ended first.

    The handler runs under the turn's lock (the project lock the file harvest uses), after
    the closing check, so a queued call never mutates once the turn is closing, and a
    started call always finishes and is recorded before close() returns.
    """

    def refuse(reason: str) -> tuple[dict[str, Any], bool]:
        turn.refused[name] = turn.last_refusal[name] = reason
        return {"error": reason}, True

    def still_open() -> None:
        """After every wait: a closed turn is not changed any more, not even its notes on this call."""

        if not turn.admits():  # closing, closed, or the CLI has exited (R3 B3)
            raise TurnClosing

    tool = turn.tools[name]
    if not isinstance(arguments, dict):
        return refuse("arguments must be an object")
    request_id = arguments.get("request_id")
    if not isinstance(request_id, str) or REQUEST_ID.fullmatch(request_id) is None:
        return refuse("request_id must be 1 to 64 letters, digits, - or _")
    try:
        canonical = json.dumps(arguments, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate (R1 B6)
        return refuse("arguments must be valid Unicode text")
    if tool.payload_limit is not None and len(canonical) > tool.payload_limit:
        return refuse(f"larger than {tool.payload_limit} bytes")
    digest = sha256(canonical).hexdigest()
    content, attempt = _content_digest(name, arguments), f"{request_id} {digest}"
    if not turn.verified.is_set():
        # Claude without --safe-mode: no write before its init passed the check (R1 B2).
        try:
            async with asyncio.timeout(VERIFY_SECONDS):
                await turn.verified.wait()
        except TimeoutError:
            still_open()
            turn.lose(content, name)
            return refuse("Delibra has not verified this turn's CLI; the call was not recorded")

    def used_by(other_name: str, other_digest: str) -> str | None:
        """Why this call cannot have the id of that one; None: it is the same call."""

        if other_name != name:
            return "request_id was already used by another tool"
        return None if other_digest == digest else "request_id was already used with other arguments"

    loop = asyncio.get_running_loop()
    # One limit for both waits: for the first try of this call, then for the lock.
    until = None if tool.lock_seconds is None else loop.time() + tool.lock_seconds
    while True:
        still_open()
        if (previous := turn.results.get(request_id)) is not None:  # a retry: it needs no lock
            if (problem := used_by(*previous[:2])) is not None:
                return refuse(problem)
            turn.answered[name] += 1
            turn.refused.pop(name, None)
            return previous[2], False
        if (first := turn.running.get(request_id)) is None:
            break
        if (problem := used_by(first.name, first.digest)) is not None:
            return refuse(problem)
        try:
            async with asyncio.timeout_at(until):
                await first.done.wait()
        except TimeoutError:
            still_open()
            return refuse(STILL_RUNNING)
    call = turn.running[request_id] = _Call(name, digest)
    try:
        async with contextlib.AsyncExitStack() as entered:
            try:
                if tool.ready is not None:
                    try:
                        await tool.ready()
                    except ToolError:
                        still_open()
                        turn.lose(content, name)
                        raise
                    still_open()  # before any work, and before a place under the limits is taken
                prepared = () if tool.prepare is None else (await entered.enter_async_context(tool.prepare(arguments, turn.admits)),)
                still_open()
            except ToolError as exc:
                still_open()
                return refuse(str(exc))
            except TurnClosing:
                raise
            except Exception:
                LOGGER.exception("Delibra tool %s could not be prepared in %s", name, log_label(turn.path))
                still_open()
                turn.failed.setdefault(name, None)
                return refuse("Delibra could not record this call")
            try:
                await entered.enter_async_context(await _enter(tool.lock or turn.lock, until))
            except TimeoutError:
                still_open()
                turn.lose(attempt, name)
                return refuse(LOCK_BUSY)
            still_open()
            # Only what was missed before now: a call that waits meanwhile may be about newer files.
            missed = [key for key in (content, attempt) if turn.lost.pop(key, None) is not None]
            turn.started += 1
            turn.idle.clear()
            try:
                answer = tool.handler(arguments, *prepared)
                result = await answer if inspect.isawaitable(answer) else answer
                turn.results[request_id] = (name, digest, result)
                missed = []
            except ToolError as exc:
                return refuse(str(exc))
            except Exception:
                LOGGER.exception("Delibra tool %s failed in %s", name, log_label(turn.path))
                turn.failed.setdefault(name, None)
                return refuse("Delibra could not record this call")
            finally:
                for key in missed:
                    turn.lose(key, name)
                turn.started -= 1
                if turn.started == 0:
                    turn.idle.set()
            turn.answered[name] += 1
            turn.refused.pop(name, None)
    finally:
        del turn.running[request_id]
        call.done.set()
    if tool.after is not None:
        try:
            done = tool.after()
            if inspect.isawaitable(done):
                await done
        except Exception:  # the call is saved: never report it as failed (R1 B5)
            LOGGER.warning("live update after %s failed", name, exc_info=True)
            turn.ui_stale = True
    return result, False


async def _enter(lock: LockFactory, until: float | None) -> contextlib.AbstractAsyncContextManager[None]:
    """Take the lock, by the loop time `until` when given (TimeoutError); the result releases it on exit."""

    context = lock()
    async with asyncio.timeout_at(until):
        await context.__aenter__()

    @contextlib.asynccontextmanager
    async def held() -> AsyncIterator[None]:
        try:
            yield
        finally:
            await context.__aexit__(None, None, None)

    return held()


def log_label(path: str) -> str:
    """A turn path for the log: every random suffix (the URL's only secret) is cut, and
    control characters are escaped so a sender cannot forge log lines."""

    label = _SUFFIX_IN_PATH.sub(r"\1…", path)
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in label)


def _content_digest(name: str, arguments: dict[str, Any]) -> str:
    rest = {key: value for key, value in arguments.items() if key != "request_id"}
    return sha256(json.dumps([name, rest], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _log_failure(task: asyncio.Task[None]) -> None:
    """The listener's own error, at start or later; turns then fall back to files."""

    if not task.cancelled() and task.exception() is not None:
        LOGGER.warning("Delibra's tool listener failed; agent requests use files", exc_info=task.exception())


def _bind_listener() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        sock.set_inheritable(False)
    except OSError:
        sock.close()
        raise
    return sock


class _QuietServer(uvicorn.Server):
    """uvicorn without its own signal handlers: Delibra's main server keeps SIGINT/SIGTERM."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:  # type: ignore[override]
        yield
