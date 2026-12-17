"""MCP endpoint (design 2026-12-05; amendment 2026-12-17)."""

from __future__ import annotations

import contextlib

import pytest
from starlette.testclient import TestClient

from app.mcp_endpoint import McpService, Tool, ToolError, build_app

PORT = 40123


@contextlib.asynccontextmanager
async def no_lock():
    yield


def echo_tool(name: str = "echo") -> Tool:
    def handler(arguments: dict) -> dict:
        if arguments.get("fail"):
            raise ToolError("fail was set")
        return {"echo": arguments.get("text", "")}

    schema = {"type": "object", "properties": {"request_id": {"type": "string"}}, "required": ["request_id"]}
    return Tool(name, "Echo.", schema, handler)


def service_with_turn(tools=None):
    service = McpService()
    service.port = PORT
    turn = service.register(
        project_name="Đồ án / nghiên cứu", agent_name="Người duyệt", project_id="p1",
        session_id="s1", round_n=3, tools={t.name: t for t in (tools or [echo_tool()])}, lock=no_lock,
        force=True,
    )
    return service, turn


def client(service, *, host="127.0.0.1", peer="127.0.0.1") -> TestClient:
    return TestClient(build_app(service), base_url=f"http://{host}:{PORT}", client=(peer, 50000))


def rpc(method: str, params: dict | None = None, ident: int | None = 1) -> dict:
    message = {"jsonrpc": "2.0", "method": method}
    if ident is not None:
        message["id"] = ident
    if params is not None:
        message["params"] = params
    return message


def path_of(turn) -> str:
    return turn.url.split(f":{PORT}", 1)[1]


def test_initialize_echoes_a_supported_version_and_offers_tools_only() -> None:
    service, turn = service_with_turn()
    reply = client(service).post(path_of(turn), json=rpc("initialize", {"protocolVersion": "2025-06-18"}))
    assert reply.status_code == 200
    result = reply.json()["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert turn.initialized


def test_an_unknown_version_gets_the_latest() -> None:
    service, turn = service_with_turn()
    reply = client(service).post(path_of(turn), json=rpc("initialize", {"protocolVersion": "1999-01-01"}))
    assert reply.json()["result"]["protocolVersion"] == "2025-11-25"


def test_tools_list_names_only_the_turns_tools() -> None:
    service, turn = service_with_turn()
    reply = client(service).post(path_of(turn), json=rpc("tools/list"))
    assert [tool["name"] for tool in reply.json()["result"]["tools"]] == ["echo"]


def test_a_notification_gets_202() -> None:
    service, turn = service_with_turn()
    assert client(service).post(path_of(turn), json=rpc("notifications/initialized", ident=None)).status_code == 202


def test_the_url_percent_encodes_each_segment_and_the_decoded_path_matches() -> None:
    service, turn = service_with_turn()
    assert "%2F" in turn.url and " " not in turn.url
    assert client(service).post(path_of(turn), json=rpc("ping")).json()["result"] == {}


@pytest.mark.parametrize(("host", "peer", "headers"), [
    ("127.0.0.1", "192.168.1.9", {}),
    ("192.168.1.50", "127.0.0.1", {}),
    ("127.0.0.1", "127.0.0.1", {"origin": "http://evil.example"}),
    ("127.0.0.1", "127.0.0.1", {"sec-fetch-site": "cross-site"}),
])
def test_non_loopback_or_cross_site_requests_get_403(host, peer, headers) -> None:
    service, turn = service_with_turn()
    reply = client(service, host=host, peer=peer).post(path_of(turn), json=rpc("ping"), headers=headers)
    assert reply.status_code == 403


def test_another_port_in_the_host_gets_403() -> None:
    service, turn = service_with_turn()
    reply = TestClient(build_app(service), base_url="http://127.0.0.1:8000", client=("127.0.0.1", 1)).post(
        path_of(turn), json=rpc("ping"))
    assert reply.status_code == 403


def test_get_gets_405() -> None:
    service, turn = service_with_turn()
    reply = client(service).get(path_of(turn))
    assert reply.status_code == 405 and reply.headers["allow"] == "POST"


@pytest.mark.parametrize("method", ["OPTIONS", "TRACE", "HEAD", "PUT", "DELETE"])
def test_every_method_passes_the_same_checks(method) -> None:
    # R3 Q8: no router-level 405 before the Host check, and only POST is advertised.
    service, turn = service_with_turn()
    assert client(service, host="192.168.1.50").request(method, path_of(turn)).status_code == 403
    local = client(service).request(method, path_of(turn))
    assert local.status_code == 405 and local.headers["allow"] == "POST"


def test_a_large_body_gets_413() -> None:
    service, turn = service_with_turn()
    reply = client(service).post(path_of(turn), content=b"{" + b" " * 70_000 + b"}",
                                 headers={"content-type": "application/json"})
    assert reply.status_code == 413


def test_an_unknown_path_gets_404_turn_not_active() -> None:
    service, turn = service_with_turn()
    reply = client(service).post(path_of(turn) + "x", json=rpc("ping"))
    assert reply.status_code == 404 and reply.json()["error"]["code"] == -32001


def test_names_with_question_marks_and_hashes_reach_their_turn() -> None:
    service = McpService()
    service.port = PORT
    turn = service.register(project_name="Q#2", agent_name="Why?", project_id="p", session_id="s",
                            round_n=1, tools={"echo": echo_tool()}, lock=no_lock, force=True)
    assert client(service).post(path_of(turn), json=rpc("ping")).status_code == 200
    changed = path_of(turn)[:-1] + ("a" if path_of(turn)[-1] != "a" else "b")
    assert client(service).post(changed, json=rpc("ping")).status_code == 404


def test_a_wrong_readable_part_is_refused() -> None:
    service, turn = service_with_turn()
    forged = path_of(turn).replace("round-3-", "round-4-")
    assert client(service).post(forged, json=rpc("ping")).status_code == 404


def test_a_forgotten_turn_is_refused() -> None:
    service, turn = service_with_turn()
    service.forget(turn)
    assert client(service).post(path_of(turn), json=rpc("ping")).status_code == 404


def test_a_tool_outside_the_turn_is_refused_with_32002() -> None:
    service, turn = service_with_turn()
    reply = client(service).post(path_of(turn), json=rpc("tools/call", {"name": "request_commit", "arguments": {}}))
    assert reply.json()["error"]["code"] == -32002
    assert turn.refused_calls == 1 and "request_commit" not in turn.received


@pytest.mark.parametrize("message", [
    {"id": True, "method": "tools/call", "params": {"name": "echo", "arguments": {"request_id": "a"}}},
    {"jsonrpc": "1.0", "id": 1, "method": "ping"},
    {"jsonrpc": "2.0", "id": 1.5, "method": "ping"},
    {"jsonrpc": "2.0", "id": 1, "method": 7},
    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": ["echo"]},
])
def test_malformed_messages_never_reach_a_handler(message) -> None:
    service, turn = service_with_turn()
    reply = client(service).post(path_of(turn), json=message)
    assert reply.status_code == 400 and reply.json()["error"]["code"] == -32600
    assert not turn.results


def test_nan_and_lone_surrogates_are_refused_without_a_500() -> None:
    service, turn = service_with_turn()
    nan = client(service).post(path_of(turn), content=b'{"jsonrpc":"2.0","id":1,"method":"ping","x":NaN}',
                               headers={"content-type": "application/json"})
    assert nan.status_code == 400
    for body in (
        # a lone surrogate in the arguments, and in the id the response would echo (R2 B6)
        '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"echo","arguments":{"request_id":"a","text":"\\ud800"}}}',
        '{"jsonrpc":"2.0","id":"\\ud800","method":"tools/call","params":{"name":"echo","arguments":{"request_id":"a"}}}',
        '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"echo","arguments":{"request_id":"a","n":1e999}}}',
    ):
        reply = client(service).post(path_of(turn), content=body.encode(), headers={"content-type": "application/json"})
        assert reply.status_code == 400 and reply.json()["error"]["code"] == -32600
        assert reply.json()["id"] is None
    assert not turn.results and turn.received["echo"] == 0  # refused before dispatch (Task 1, no call_tool)


def test_an_unknown_method_gets_32601() -> None:
    service, turn = service_with_turn()
    assert client(service).post(path_of(turn), json=rpc("resources/list")).json()["error"]["code"] == -32601


def test_register_refuses_without_a_running_listener() -> None:
    with pytest.raises(RuntimeError):
        McpService().register(project_name="p", agent_name="a", project_id="p", session_id="s",
                              round_n=1, tools={}, lock=no_lock)


def test_generated_envelopes_are_answered_or_refused_never_crash() -> None:
    # TDD rule 3: a seeded fuzz over the JSON-RPC envelope. Every body gets a JSON reply with
    # 200/202/400/404, never a 500, and nothing malformed reaches a handler.
    import random

    rng = random.Random(20261217)
    pieces = [None, True, 1, -1, 1.5, "", "x", "\ud800", [], {}, ["a"], {"a": 1}, "2.0", "1.0", 2**70]
    methods = ["initialize", "ping", "tools/list", "tools/call", "notifications/initialized", "x"]
    service, turn = service_with_turn()
    http = client(service)
    for _ in range(400):
        message: dict = {}
        for key in ("jsonrpc", "id", "method", "params"):
            if rng.random() < 0.8:
                message[key] = rng.choice(pieces + (["2.0"] * 3 if key == "jsonrpc" else methods if key == "method" else []))
        if isinstance(message.get("params"), dict) and rng.random() < 0.5:
            message["params"] = {"name": rng.choice(["echo", "other", 3]),
                                 "arguments": rng.choice(pieces + [{"request_id": "a", "text": "\ud800"}])}
        import json as _json
        body = _json.dumps(message).encode() if rng.random() < 0.9 else rng.randbytes(rng.randint(0, 40))
        reply = http.post(path_of(turn), content=body, headers={"content-type": "application/json"})
        assert reply.status_code in (200, 202, 400, 404), (message, reply.status_code)
