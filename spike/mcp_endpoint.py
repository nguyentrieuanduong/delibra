"""A minimal Streamable-HTTP MCP endpoint for the MCP spike (design 2026-12-05).

Stateless, JSON responses only: initialize, notifications/initialized, tools/list,
tools/call, ping. One registered path per turn. Requests need a loopback peer, an exact
loopback authority on this server's port, no Origin and no cross-site Sec-Fetch-Site.
Tool arguments are validated against the advertised schema before any mutation.
Spike code, not part of app/.
"""

from __future__ import annotations

import json
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
LATEST = SUPPORTED_VERSIONS[0]
REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PROBE_HEADER = "x-delibra-probe"
WARN_UNAVAILABLE = "Delibra tools were unavailable in this turn"
WARN_CALL_FAILED = "Delibra tool call failed"

TOOLS: dict[str, dict[str, Any]] = {
    "whoami": {
        "name": "whoami",
        "description": "Return which Delibra project, agent and round this turn belongs to.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "ask_user": {
        "name": "ask_user",
        "description": ("Ask the user one question. Give your assumption, so work can continue. "
                        "Set blocking true only if the run should pause for the answer."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$"},
                "question": {"type": "string", "minLength": 1, "maxLength": 2000},
                "assumption": {"type": "string", "minLength": 1, "maxLength": 2000},
                "blocking": {"type": "boolean"},
            },
            "required": ["request_id", "question", "assumption", "blocking"],
            "additionalProperties": False,
        },
    },
}


@dataclass
class TurnRecord:
    project: str
    agent: str
    round_n: int
    tools: tuple[str, ...]
    state: str = "open"  # open | closed
    unavailable: bool = False  # S5 "down": answer 503 to everything, but count the attempts
    fail_list: bool = False  # S5: handshake ok, tools/list fails
    fail_calls: bool = False  # S5: handshake and list ok, tools/call fails
    attempts: int = 0
    initialized: bool = False
    listed: bool = False
    list_failed: bool = False
    failed_calls: int = 0
    calls: list[dict[str, Any]] = field(default_factory=list)
    requests: list[dict[str, Any]] = field(default_factory=list)
    results: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)
    questions: list[dict[str, Any]] = field(default_factory=list)


def turn_warning(turn: TurnRecord, *, cli_reported_failed_call: bool = False) -> str | None:
    """The design's "Failure detection" rule, as Delibra would apply it at turn end."""

    if not turn.initialized or turn.list_failed:
        return WARN_UNAVAILABLE
    if turn.failed_calls or cli_reported_failed_call:
        return WARN_CALL_FAILED
    return None


class Registry:
    def __init__(self) -> None:
        self.turns: dict[str, TurnRecord] = {}
        self.unknown_paths: list[str] = []
        self.lock = threading.Lock()

    def register(self, project: str, agent: str, round_n: int, tools: tuple[str, ...], **flags: bool) -> str:
        suffix = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(8))
        path = f"/mcp/{project}/{agent}/round-{round_n}-{suffix}"
        with self.lock:
            self.turns[path] = TurnRecord(project, agent, round_n, tools, **flags)
        return path

    def close(self, path: str) -> None:
        with self.lock:
            self.turns[path].state = "closed"


def _error(request_id: Any, code: int, message: str, status: int = 200) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}},
                        status_code=status)


def _text_result(request_id: Any, payload: dict[str, Any], *, is_error: bool = False) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": {
        "content": [{"type": "text", "text": json.dumps(payload)}],
        "structuredContent": payload, "isError": is_error,
    }})


def authority_ok(value: str, port: int) -> bool:
    """Exactly 127.0.0.1, localhost or [::1], with this server's port."""

    match = re.fullmatch(r"(127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})", value)
    return match is not None and int(match.group(2)) == port


def ask_user_arguments_error(arguments: Any) -> str | None:
    if not isinstance(arguments, dict):
        return "arguments must be an object"
    allowed = {"request_id", "question", "assumption", "blocking"}
    extra = sorted(set(arguments) - allowed)
    missing = sorted(allowed - set(arguments))
    if extra or missing:
        return f"missing: {', '.join(missing) or '-'}; unexpected: {', '.join(extra) or '-'}"
    if not isinstance(arguments["request_id"], str) or not REQUEST_ID.match(arguments["request_id"]):
        return "request_id must be 1-64 letters, digits, - or _"
    for key in ("question", "assumption"):
        value = arguments[key]
        if not isinstance(value, str) or not value.strip() or len(value) > 2000:
            return f"{key} must be non-empty text of at most 2000 characters"
    if not isinstance(arguments["blocking"], bool):
        return "blocking must be true or false"
    return None


def _call_tool(turn: TurnRecord, name: str, arguments: Any) -> tuple[dict[str, Any], bool]:
    if name == "whoami":
        return {"project": turn.project, "agent": turn.agent, "round": turn.round_n}, False
    if name == "ask_user":
        problem = ask_user_arguments_error(arguments)
        if problem is not None:
            return {"error": problem}, True
        digest = json.dumps(arguments, sort_keys=True)
        previous = turn.results.get(arguments["request_id"])
        if previous is not None:
            if previous[0] != digest:
                return {"error": "request_id was already used with other arguments"}, True
            return previous[1], False
        turn.questions.append(dict(arguments))
        result = {"id": f"Q{len(turn.questions)}", "blocking": arguments["blocking"]}
        turn.results[arguments["request_id"]] = (digest, result)
        return result, False
    return {"error": f"unknown tool {name}"}, True


def build_app(registry: Registry, port_holder: dict[str, int]) -> Starlette:
    async def endpoint(request: Request) -> Response:
        peer = request.client.host if request.client else ""
        refused = (peer not in ("127.0.0.1", "::1")
                   or not authority_ok(request.headers.get("host", ""), port_holder["port"])
                   or "origin" in request.headers
                   or request.headers.get("sec-fetch-site", "none") != "none")
        path = request.url.path
        with registry.lock:
            turn = registry.turns.get(path)
        if turn is not None:
            # Recorded before the refusal, so a sandboxed request that reached the server but
            # failed the Host or peer rule still counts as a reach (S3).
            turn.requests.append({"method": request.method, "user_agent": request.headers.get("user-agent", ""),
                                  "probe": request.headers.get(PROBE_HEADER, ""), "refused": refused,
                                  "time": time.time()})
        if refused:
            return Response("Forbidden", status_code=403)
        if turn is not None:
            turn.attempts += 1
            if turn.unavailable:
                return Response("injected: endpoint unavailable", status_code=503)
        if request.method != "POST":
            return Response(status_code=405, headers={"Allow": "POST"})
        try:
            message = await request.json()
        except ValueError:
            return _error(None, -32700, "parse error", 400)
        if not isinstance(message, dict):
            return _error(None, -32600, "one JSON-RPC message per request", 400)
        method, request_id = message.get("method"), message.get("id")
        if turn is None or turn.state != "open":
            registry.unknown_paths.append(path)
            return _error(request_id, -32001, "turn not active", 404)
        if "id" not in message:
            return Response(status_code=202)
        if method == "initialize":
            turn.initialized = True
            asked = (message.get("params") or {}).get("protocolVersion")
            return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": {
                "protocolVersion": asked if asked in SUPPORTED_VERSIONS else LATEST,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "delibra", "version": "spike"},
            }})
        if method == "ping":
            return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": {}})
        if method == "tools/list":
            if turn.fail_list:
                turn.list_failed = True
                return Response("injected tools/list failure", status_code=500)
            turn.listed = True
            return JSONResponse({"jsonrpc": "2.0", "id": request_id,
                                 "result": {"tools": [TOOLS[name] for name in turn.tools]}})
        if method == "tools/call":
            params = message.get("params") or {}
            name, arguments = params.get("name"), params.get("arguments", {})
            admitted = name in turn.tools
            turn.calls.append({"name": name, "arguments": arguments, "admitted": admitted})
            if not admitted:
                return _error(request_id, -32002, "tool not allowed in this turn")
            if turn.fail_calls:
                turn.failed_calls += 1
                return Response("injected tools/call failure", status_code=500)
            payload, is_error = _call_tool(turn, name, arguments)
            turn.calls[-1]["result"] = payload
            return _text_result(request_id, payload, is_error=is_error)
        return _error(request_id, -32601, f"method not found: {method}")

    return Starlette(routes=[Route("/mcp/{rest:path}", endpoint, methods=["GET", "POST", "DELETE"])])


class Server:
    """uvicorn on 127.0.0.1:<free port> in a daemon thread."""

    def __init__(self, registry: Registry) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        config = uvicorn.Config(build_app(registry, {"port": self.port}), host="127.0.0.1", port=self.port,
                                log_level="warning")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> "Server":
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("the spike MCP endpoint did not start")
            time.sleep(0.05)
        return self

    def __exit__(self, *_exc: object) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)

    def url(self, path: str) -> str:
        """Registry paths are kept decoded (as Starlette matches them); URLs are percent-encoded."""
        return f"http://127.0.0.1:{self.port}{quote(path, safe='/')}"
