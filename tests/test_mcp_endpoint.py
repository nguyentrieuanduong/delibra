"""MCP endpoint (design 2026-12-05; amendment 2026-12-17)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal

import httpx
import pytest
from starlette.testclient import TestClient

from app.mcp_endpoint import McpService, Tool, ToolError, TurnClosing, build_app, call_tool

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


def test_a_call_returns_the_handlers_result_and_a_bad_call_the_error() -> None:
    service, turn = service_with_turn()
    ok = client(service).post(path_of(turn), json=rpc("tools/call", {"name": "echo", "arguments": {"request_id": "a", "text": "hi"}}))
    assert ok.json()["result"]["structuredContent"] == {"echo": "hi"} and ok.json()["result"]["isError"] is False
    bad = client(service).post(path_of(turn), json=rpc("tools/call", {"name": "echo", "arguments": {"request_id": "b", "fail": True}}))
    assert bad.json()["result"] == {"content": [{"type": "text", "text": '{"error": "fail was set"}'}],
                                    "structuredContent": {"error": "fail was set"}, "isError": True}
    assert turn.warnings() == ["Delibra tools were unavailable in this turn"]  # no initialize in this test


def test_a_missing_or_bad_request_id_is_a_tool_error() -> None:
    service, turn = service_with_turn()
    for arguments in ({}, {"request_id": "has space"}, {"request_id": "x" * 65}):
        result, is_error = asyncio.run(call_tool(turn, "echo", arguments))
        assert is_error and "request_id" in result["error"]


def test_a_lost_reply_then_a_retry_mutates_once_and_returns_the_same_result() -> None:
    calls = []

    def handler(arguments):
        calls.append(arguments)
        return {"id": f"Q{len(calls)}"}

    service, turn = service_with_turn([Tool("ask", "Ask.", {}, handler)])
    first = asyncio.run(call_tool(turn, "ask", {"request_id": "r1", "q": "x"}))
    again = asyncio.run(call_tool(turn, "ask", {"request_id": "r1", "q": "x"}))
    other = asyncio.run(call_tool(turn, "ask", {"request_id": "r1", "q": "y"}))
    assert first == again == ({"id": "Q1"}, False) and len(calls) == 1
    assert other[1] is True and "already used" in other[0]["error"]


def test_concurrent_calls_against_a_cap_admit_exactly_the_cap() -> None:
    saved = []

    def handler(arguments):
        if len(saved) >= 2:
            raise ToolError("this turn already asked 2 questions")
        saved.append(arguments["request_id"])
        return {"id": f"Q{len(saved)}"}

    lock = asyncio.Lock()

    async def scenario():
        service, turn = service_with_turn([Tool("ask", "Ask.", {}, handler)])
        turn.lock = lambda: lock
        return await asyncio.gather(*(call_tool(turn, "ask", {"request_id": f"r{i}"}) for i in range(5)))

    results = asyncio.run(scenario())
    assert len(saved) == 2 and sum(not is_error for _, is_error in results) == 2


def test_at_turn_end_a_started_call_is_recorded_and_a_queued_one_refused() -> None:
    mutations = []

    async def scenario():
        lock = asyncio.Lock()
        release = asyncio.Event()
        service, turn = service_with_turn()

        @contextlib.asynccontextmanager
        async def slow_lock():
            async with lock:
                yield
                if not release.is_set():
                    await release.wait()  # the first call holds the lock past closing

        def handler(arguments):
            mutations.append(arguments["request_id"])
            return {"rev": arguments["request_id"]}

        turn.tools = {"commit": Tool("commit", "Commit.", {}, handler)}
        turn.lock = slow_lock
        first = asyncio.create_task(call_tool(turn, "commit", {"request_id": "c1"}))
        await asyncio.sleep(0.01)
        second = asyncio.create_task(call_tool(turn, "commit", {"request_id": "c2"}))
        await asyncio.sleep(0.01)
        closing = asyncio.create_task(turn.close())
        await asyncio.sleep(0.01)
        release.set()
        await closing
        return await first, await asyncio.gather(second, return_exceptions=True), turn

    first, second, turn = asyncio.run(scenario())
    assert first == ({"rev": "c1"}, False)
    assert isinstance(second[0], TurnClosing)
    assert mutations == ["c1"] and turn.state == "closed"


def test_a_cli_exit_refuses_queued_and_new_calls_at_once() -> None:
    # R3 B3: the CLI exits while a call waits for the lock; no poll or close() has run yet.
    saved, cli = [], {"alive": True}

    def handler(arguments):
        saved.append(arguments["request_id"])
        return {"id": f"Q{len(saved)}"}

    service, turn = service_with_turn([Tool("ask", "Ask.", {}, handler)])
    turn.alive = lambda: cli["alive"]

    async def queued_call():
        lock = asyncio.Lock()
        turn.lock = lambda: lock
        await lock.acquire()
        call = asyncio.create_task(call_tool(turn, "ask", {"request_id": "q1"}))
        await asyncio.sleep(0.01)
        cli["alive"] = False
        lock.release()
        return await asyncio.gather(call, return_exceptions=True)

    assert isinstance(asyncio.run(queued_call())[0], TurnClosing)
    turn.lock = no_lock
    reply = client(service).post(path_of(turn), json=rpc("tools/call", {"name": "ask", "arguments": {"request_id": "q2"}}))
    assert reply.status_code == 404 and reply.json()["error"]["code"] == -32001
    assert saved == [] and turn.state == "open"  # refused by liveness alone


def test_a_handler_crash_is_recorded_as_a_failed_call() -> None:
    def handler(arguments):
        raise OSError("disk full")

    service, turn = service_with_turn([Tool("ask", "Ask.", {}, handler)])
    turn.initialized = turn.listed = True  # discovery done; otherwise the turn reads as unavailable (R2 B11)
    result, is_error = asyncio.run(call_tool(turn, "ask", {"request_id": "r1"}))
    assert is_error and result == {"error": "Delibra could not record this call"}
    assert turn.warnings() == ["Delibra tool call failed: ask"]


def test_a_cli_reported_failure_that_never_reached_delibra_warns() -> None:
    service, turn = service_with_turn()
    turn.initialized = turn.listed = True
    turn.note_cli_call("echo", False)
    assert turn.warnings() == ["Delibra tool call failed: echo"]
    turn.received["echo"] = 1  # it did reach Delibra: a validation error the agent can fix
    assert turn.warnings() == []
    turn.note_cli_call("echo", True)   # one received call, then a cancelled one (R1 declined item)
    turn.note_cli_call("echo", False)
    assert turn.warnings() == ["Delibra tool call failed: echo"]
    turn.note_cli_call("not-offered", False)
    assert "not-offered" not in turn.cli_reported


def test_initialized_but_never_listed_is_unavailable() -> None:
    service, turn = service_with_turn()
    turn.initialized = True
    assert turn.warnings() == ["Delibra tools were unavailable in this turn"]
    turn.listed = True
    assert turn.warnings() == []


def test_a_failing_live_update_keeps_the_saved_result() -> None:
    saved = []

    def handler(arguments):
        saved.append(arguments["request_id"])
        return {"id": "Q1"}

    def after():
        raise OSError("store unreadable")

    service, turn = service_with_turn([Tool("ask", "Ask.", {}, handler, after)])
    turn.initialized = turn.listed = True
    assert asyncio.run(call_tool(turn, "ask", {"request_id": "r1"})) == ({"id": "Q1"}, False)
    assert asyncio.run(call_tool(turn, "ask", {"request_id": "r1"})) == ({"id": "Q1"}, False)
    assert saved == ["r1"]
    assert turn.warnings() == ["a question was saved but the page did not update live; reload to see it"]


def test_an_unverified_turn_never_writes(monkeypatch) -> None:
    monkeypatch.setattr("app.mcp_endpoint.VERIFY_SECONDS", 0.05)
    saved = []
    service = McpService()
    service.port = PORT
    turn = service.register(project_name="P", agent_name="A", project_id="p", session_id="s", round_n=1,
                            tools={"ask": Tool("ask", "Ask.", {}, lambda a: saved.append(1) or {"id": "Q1"})},
                            lock=no_lock, force=True, verify_init=True)
    result, is_error = asyncio.run(call_tool(turn, "ask", {"request_id": "r1"}))
    assert is_error and "not verified" in result["error"] and saved == [] and not turn.results
    assert client(service).post(path_of(turn), json=rpc("tools/list")).status_code == 200  # discovery ok


def test_the_listener_serves_on_loopback_and_keeps_the_signal_handlers() -> None:
    async def scenario():
        before = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
        service = McpService()
        await service.start()
        try:
            assert service.available and service.port
            turn = service.register(project_name="P", agent_name="A", project_id="p", session_id="s",
                                    round_n=1, tools={"echo": echo_tool()}, lock=no_lock)
            async with httpx.AsyncClient() as http:
                reply = await http.post(turn.url, json=rpc("ping"))
            assert reply.status_code == 200
            assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before
        finally:
            await service.stop()
        assert not service.available and service.port is None

    asyncio.run(scenario())


def test_the_listener_leaves_the_shared_access_logger_alone() -> None:
    access = logging.getLogger("uvicorn.access")
    before = (list(access.handlers), access.propagate, access.level)

    async def scenario():
        service = McpService()
        await service.start()
        await service.stop()

    asyncio.run(scenario())
    assert (list(access.handlers), access.propagate, access.level) == before


def test_mcp_paths_are_dropped_from_access_lines_and_others_kept() -> None:
    from app.main import QuietPollFilter

    def record(path):
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                                 ("127.0.0.1:5", "POST", path, "1.1", 200), None)

    assert QuietPollFilter().filter(record("/mcp/P/A/round-1-abcdefgh")) is False
    assert QuietPollFilter().filter(record("/projects/p/auto")) is True


def test_a_failed_bind_leaves_the_service_unavailable(monkeypatch) -> None:
    def refuse(*args, **kwargs):
        raise OSError("no sockets here")

    # Only the listener's own bind: patching socket.socket would break the loop's socketpair (R1 B9).
    monkeypatch.setattr("app.mcp_endpoint._bind_listener", refuse)

    async def scenario():
        service = McpService()
        await service.start()
        return service.available

    assert asyncio.run(scenario()) is False


def test_a_verify_timeout_warns_that_the_call_failed(monkeypatch) -> None:
    monkeypatch.setattr("app.mcp_endpoint.VERIFY_SECONDS", 0.05)
    service = McpService()
    service.port = PORT
    turn = service.register(project_name="P", agent_name="A", project_id="p", session_id="s", round_n=1,
                            tools={"ask": Tool("ask", "Ask.", {}, lambda a: {"id": "Q1"})},
                            lock=no_lock, force=True, verify_init=True)
    turn.initialized = turn.listed = True
    asyncio.run(call_tool(turn, "ask", {"request_id": "r1", "question": "Lost?"}))
    assert turn.warnings() == ["Delibra tool call failed: ask"]  # a lost question is never silent
    turn.verified.set()  # verified late; the agent retries the same question with a new request_id
    assert asyncio.run(call_tool(turn, "ask", {"request_id": "r2", "question": "Other?"}))[1] is False
    assert turn.warnings() == ["Delibra tool call failed: ask"]  # a different question: still lost
    assert asyncio.run(call_tool(turn, "ask", {"request_id": "r2b", "question": "Lost?"}))[1] is False
    assert turn.warnings() == []  # the lost question was saved after all


@pytest.mark.parametrize("path", [
    "/mcp/P/A/round-3-abcdefgh/", "/mcp/P/A/round-3-abcdefgh/x", "/mcp/a-b/round-12-0a1b2c3d",
])
def test_log_labels_cut_every_suffix(path) -> None:
    from app.mcp_endpoint import log_label

    assert not any(secret in log_label(path) for secret in ("abcdefgh", "0a1b2c3d"))


def test_log_labels_show_control_characters_escaped() -> None:
    from app.mcp_endpoint import log_label

    label = log_label("/mcp/x\r2099 ERROR/\x1b[2Kforged\n")
    assert label.isprintable() and "forged" in label


def test_logs_never_carry_a_turns_random_suffix(caplog) -> None:
    def handler(arguments):
        raise OSError("disk full")

    service, turn = service_with_turn([Tool("ask", "Ask.", {}, handler)])
    suffix = turn.path.rsplit("-", 1)[1]
    with caplog.at_level(logging.DEBUG, logger="app.mcp_endpoint"):
        asyncio.run(call_tool(turn, "ask", {"request_id": "r1"}))
        client(service).post(path_of(turn) + "x", json=rpc("ping"))
    assert caplog.records and all(suffix not in record.getMessage() for record in caplog.records)
    assert any("round-3" in record.getMessage() for record in caplog.records)


def test_a_client_that_disconnects_mid_body_is_dropped_quietly(caplog) -> None:
    service, turn = service_with_turn()
    messages = iter([{"type": "http.request", "body": b"{", "more_body": True}, {"type": "http.disconnect"}])
    sent = []

    async def receive():
        return next(messages)

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": turn.path, "raw_path": turn.path.encode(),
             "query_string": b"", "headers": [(b"host", f"127.0.0.1:{PORT}".encode())],
             "client": ("127.0.0.1", 5), "server": ("127.0.0.1", PORT), "scheme": "http",
             "http_version": "1.1", "root_path": ""}
    with caplog.at_level(logging.DEBUG):
        asyncio.run(build_app(service)(scope, receive, send))
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_a_listener_that_fails_to_start_logs_why(monkeypatch, caplog) -> None:
    async def broken(self, sockets=None):
        raise RuntimeError("cause-of-failure-XYZ")

    monkeypatch.setattr("app.mcp_endpoint._QuietServer.serve", broken)

    async def scenario():
        service = McpService()
        await service.start()
        return service.available

    with caplog.at_level(logging.WARNING, logger="app.mcp_endpoint"):
        assert asyncio.run(scenario()) is False
    assert any(record.exc_info and "cause-of-failure-XYZ" in str(record.exc_info[1]) for record in caplog.records)


def test_a_request_id_is_bound_to_its_tool() -> None:
    # MCP step 2 (F3, R6): a request_id is bound turn-wide to its tool and arguments.
    saved: list[str] = []

    def handler(name):
        return lambda arguments: saved.append(name) or {"id": name}

    tools = [Tool(name, name, {}, handler(name)) for name in ("request_download", "request_conversion")]
    _service, turn = service_with_turn(tools)
    arguments = {"request_id": "r1", "url": "https://example.org/a.pdf"}
    first = asyncio.run(call_tool(turn, "request_download", dict(arguments)))
    again = asyncio.run(call_tool(turn, "request_download", dict(arguments)))
    other = asyncio.run(call_tool(turn, "request_conversion", dict(arguments)))
    assert first == again == ({"id": "request_download"}, False)
    assert other == ({"error": "request_id was already used by another tool"}, True)
    assert saved == ["request_download"]


def test_a_lost_call_is_cleared_only_by_a_retry_of_the_same_tool(monkeypatch) -> None:
    monkeypatch.setattr("app.mcp_endpoint.VERIFY_SECONDS", 0.05)
    _service, turn = service_with_turn([echo_tool("a_tool"), echo_tool("b_tool")])
    turn.initialized = turn.listed = True  # else warnings() reports only "unavailable"
    turn.verified.clear()
    asyncio.run(call_tool(turn, "a_tool", {"request_id": "r1", "x": 1}))
    turn.verified.set()
    assert asyncio.run(call_tool(turn, "b_tool", {"request_id": "r2", "x": 1}))[1] is False
    assert "Delibra tool call failed: a_tool" in turn.warnings()
    # A "not recorded" call binds nothing (R6 round 2): its id is free for another tool.
    assert asyncio.run(call_tool(turn, "b_tool", {"request_id": "r1", "x": 2}))[1] is False
    assert "Delibra tool call failed: a_tool" in turn.warnings()
    asyncio.run(call_tool(turn, "a_tool", {"request_id": "r3", "x": 1}))
    assert "Delibra tool call failed: a_tool" not in turn.warnings()
