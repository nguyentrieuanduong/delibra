"""MCP step 2: the request_download and request_conversion tools (R1, R5, R6, R13)."""

import asyncio
import json
from dataclasses import replace

import pytest

from app.download_manager import DownloadManager
from app.download_store import DownloadStore
from app.download_tools import DownloadTools
from app.mcp_endpoint import McpService, ToolError, call_tool
from tests.test_download_manager import GatedConverter, chat_turn, convert_project, convert_status, settings_for


def tools_for(tmp_path, *, convert=True, **policy):
    manager = DownloadManager(settings_for(tmp_path), {}, converter=GatedConverter())
    turn = replace(chat_turn(tmp_path, session="s" * 32, round_n=1, convert=convert), channel="mcp")
    if policy:
        turn = replace(turn, policy=replace(turn.policy, **policy))
    manager.begin_turn(turn)
    return manager, turn, DownloadTools(manager, turn).tools()


def registered(turn, tools, lock=None):
    service = McpService()
    service.port = 40123
    lock = lock or asyncio.Lock()
    return service.register(project_name="P", agent_name="A", project_id=turn.project_id,
                            session_id=turn.session_id, round_n=1, tools=tools, lock=lambda: lock, force=True)


def test_a_download_call_saves_one_record_and_answers_its_state(tmp_path):
    manager, turn, tools = tools_for(tmp_path)
    result = tools["request_download"].handler(
        {"request_id": "r1", "url": "https://arxiv.org/pdf/1", "purpose": "paper"})
    assert result == {"id": "D1", "state": "awaiting", "reason": "waiting for your approval"}
    status = json.loads((turn.temp_dir / "downloads" / "status.json").read_text())["requests"]
    assert status[0]["request"] == "r1"


def test_a_flagged_url_is_saved_refused_and_never_echoed(tmp_path):
    manager, turn, tools = tools_for(tmp_path)
    result = tools["request_download"].handler(
        {"request_id": "r1", "url": "https://a.org/x?k=sk-" + "A1b2" * 6, "purpose": ""})
    assert result["state"] == "refused" and "sk-" not in json.dumps(result) and "a.org" not in json.dumps(result)


@pytest.mark.parametrize("arguments, message", [
    ({"url": "https://a.org/x"}, "missing: purpose"),
    ({"url": "https://a.org/x.exe", "purpose": ""}, "executable"),
    ({"url": "", "purpose": ""}, "url must be"),
    ({"url": "https://a.org/x", "purpose": "", "filename": None}, "filename must be text"),
    ({"url": "https://a.org/x", "purpose": " " * 501}, "purpose must be 0-500"),
    ({"url": "https://a.org/x", "purpose": 3}, "purpose must be text"),
    ({"url": "https://a.org/x", "purpose": "", "extra": 1}, "request must be"),
])
def test_bad_download_calls_are_tool_errors_with_nothing_saved(tmp_path, arguments, message):
    manager, turn, tools = tools_for(tmp_path)
    with pytest.raises(ToolError, match=message):
        tools["request_download"].handler({"request_id": "r1", **arguments})
    assert DownloadStore(turn.store_root).load().requests == [] and turn.ids == []  # no cap charge


@pytest.mark.parametrize("arguments, message", [
    ({}, "missing: path"), ({"path": ""}, "path must be 1-1024"), ({"path": 3}, "path must be text"),
    ({"path": "a.pdf", "x": 1}, "request must be"),
])
def test_bad_conversion_calls_are_tool_errors_with_nothing_saved(tmp_path, arguments, message):
    manager, turn, tools = tools_for(tmp_path)
    with pytest.raises(ToolError, match=message):
        tools["request_conversion"].handler({"request_id": "r1", **arguments})
    assert turn.convert_files == {}


def test_the_turn_cap_is_a_tool_error(tmp_path, monkeypatch):
    monkeypatch.setattr("app.download_tools.TURN_MAX_REQUESTS", 2)
    manager, turn, tools = tools_for(tmp_path)
    for n in (1, 2):
        tools["request_download"].handler({"request_id": f"r{n}", "url": f"https://arxiv.org/pdf/{n}", "purpose": ""})
    with pytest.raises(ToolError, match="already requested 2 downloads"):
        tools["request_download"].handler({"request_id": "r3", "url": "https://arxiv.org/pdf/3", "purpose": ""})
    assert len(DownloadStore(turn.store_root).load().requests) == 2


def test_concurrent_calls_against_a_cap_save_exactly_the_cap(tmp_path, monkeypatch):
    monkeypatch.setattr("app.download_tools.TURN_MAX_CONVERSIONS", 3)
    convert_project(tmp_path, *(f"{n}.pdf" for n in range(6)))

    async def run():
        manager, turn, tools = tools_for(tmp_path)
        mcp_turn = registered(turn, tools)
        results = await asyncio.gather(*(
            call_tool(mcp_turn, "request_conversion", {"request_id": f"r{n}", "path": f"{n}.pdf"})
            for n in range(6)))
        manager.converter.release.set()
        await manager.idle()
        return turn, results

    turn, results = asyncio.run(run())
    assert sum(1 for _, error in results if not error) == 3
    assert set(convert_status(turn)) == {"C1", "C2", "C3"}


def test_a_conversion_call_queues_once_and_a_retry_returns_the_same_id(tmp_path):
    convert_project(tmp_path, "a.pdf")

    async def run():
        manager, turn, tools = tools_for(tmp_path)
        mcp_turn = registered(turn, tools)
        arguments = {"request_id": "r1", "path": "a.pdf"}
        first = await call_tool(mcp_turn, "request_conversion", dict(arguments))
        again = await call_tool(mcp_turn, "request_conversion", dict(arguments))
        manager.converter.release.set()
        await manager.idle()
        return turn, first, again

    turn, first, again = asyncio.run(run())
    assert first == again == ({"id": "C1", "state": "queued"}, False)
    assert list(convert_status(turn)) == ["C1"]


def test_only_the_enabled_tools_are_offered(tmp_path):
    assert set(tools_for(tmp_path / "a", enabled=False)[2]) == {"request_conversion"}
    assert set(tools_for(tmp_path / "b", convert=False)[2]) == {"request_download"}


def _boom(*args, **kwargs):
    for value in args:
        if asyncio.iscoroutine(value):
            value.close()
    raise RuntimeError("injected")


def _fail_awaiting(original):
    def update(self, rid, **changes):
        if changes.get("state") == "awaiting":
            raise RuntimeError("injected")
        return original(self, rid, **changes)
    return update


@pytest.mark.parametrize("fault, tool, state", [
    ("approval", "request_download", "failed"),          # manual: the awaiting transition fails
    ("model_check", "request_download", "failed"),       # model check on: _queue_check fails
    ("enqueue", "request_download", "failed"),           # automatic: the fetch cannot start
    ("download_status", "request_download", "awaiting"),  # display only: warns (R13 round 2)
    ("convert_enqueue", "request_conversion", "failed"),
    ("convert_status", "request_conversion", "queued"),   # display only: warns
])
def test_a_fault_after_the_save_keeps_one_record_and_a_retry_returns_it(tmp_path, monkeypatch, fault, tool, state):
    convert_project(tmp_path, "a.pdf")
    policy = {"approval": "automatic"} if fault == "enqueue" else {"model_check": True} if fault == "model_check" else {}

    async def run():
        manager, turn, tools = tools_for(tmp_path, **policy)
        {
            "approval": lambda: monkeypatch.setattr(DownloadStore, "update", _fail_awaiting(DownloadStore.update)),
            "model_check": lambda: monkeypatch.setattr(manager, "_queue_check", _boom),
            "enqueue": lambda: monkeypatch.setattr(manager, "_start", _boom),
            "download_status": lambda: monkeypatch.setattr("app.download_manager.write_turn_status", _boom),
            "convert_enqueue": lambda: monkeypatch.setattr(manager._queue, "enqueue", _boom),
            "convert_status": lambda: monkeypatch.setattr("app.download_manager.render_convert_status", _boom),
        }[fault]()
        mcp_turn = registered(turn, tools)
        arguments = ({"request_id": "r1", "url": "https://arxiv.org/pdf/1", "purpose": "p"}
                     if tool == "request_download" else {"request_id": "r1", "path": "a.pdf"})
        first = await call_tool(mcp_turn, tool, dict(arguments))
        again = await call_tool(mcp_turn, tool, dict(arguments))
        jobs = len(manager.conversion_jobs(turn.store_root))
        manager.converter.release.set()
        await manager.idle()
        return manager, turn, first, again, jobs

    manager, turn, first, again, jobs = asyncio.run(run())
    assert first == again and first[1] is False and first[0]["state"] == state
    if tool == "request_download":
        assert [r.id for r in DownloadStore(turn.store_root).load().requests] == ["D1"] and turn.ids == ["D1"]
    else:
        assert list(turn.convert_files) == ["C1"] and jobs <= 1
    assert manager.turn_warnings(turn)  # every fault is named


@pytest.mark.parametrize("tool, store_file, warning", [
    ("request_download", "requests.json", "download records are unreadable"),
    ("request_conversion", "conversions.json", "conversion records are unreadable"),
])
def test_an_unreadable_store_saves_nothing_warns_and_a_later_retry_saves_once(tmp_path, tool, store_file, warning):
    # Review round 1: the StorageError branch: no cached result, so a retry after recovery is saved once.
    convert_project(tmp_path, "a.pdf")

    async def run():
        manager, turn, tools = tools_for(tmp_path)
        mcp_turn = registered(turn, tools)
        stored = turn.store_root / "downloads" / store_file
        stored.parent.mkdir(parents=True, exist_ok=True)
        stored.write_text("not json")
        arguments = ({"request_id": "r1", "url": "https://arxiv.org/pdf/1", "purpose": "p"}
                     if tool == "request_download" else {"request_id": "r1", "path": "a.pdf"})
        first = await call_tool(mcp_turn, tool, dict(arguments))
        stored.unlink()
        again = await call_tool(mcp_turn, tool, dict(arguments))
        manager.converter.release.set()
        await manager.idle()
        return manager, turn, first, again

    manager, turn, first, again = asyncio.run(run())
    assert first[1] is True                                   # an error result, not a saved record
    assert any(text.startswith(warning) for text in manager.turn_warnings(turn))
    assert again[1] is False and again[0]["id"] in ("D1", "C1")
    if tool == "request_download":
        assert [r.id for r in DownloadStore(turn.store_root).load().requests] == ["D1"]
    else:
        assert list(turn.convert_files) == ["C1"]
