"""The mark_notes_read tool over the notes stores (MCP step 3)."""

from __future__ import annotations

import asyncio

import pytest

from app.mcp_endpoint import ToolError, call_tool
from app.note_tool import MARK_NOTES_SCHEMA, NoteTool
from app.notes import CHAT_NOTES_RUN, ChatNoteStore, NoteStore
from tests.test_mcp_endpoint import service_with_turn


def make(tmp_path, *texts: str, visible=None) -> tuple[NoteTool, NoteStore]:
    store = NoteStore(tmp_path)
    for text in texts:
        store.add(text, auto_run=1)
    return NoteTool(store, 1, "s1", visible=visible), store


def mark(tool, *ids, request_id="r1", **extra):
    return tool.handle({"request_id": request_id, "notes": list(ids), **extra})


def test_a_mark_is_saved_at_once_and_is_not_a_delivery(tmp_path) -> None:
    tool, store = make(tmp_path, "one", "two")
    assert mark(tool, "N1", "N9") == {"recorded": ["N1"], "unknown": ["N9"]}
    first, second = store.load().notes
    assert (first.marked_by, first.delivered_to, first.status) == (["s1"], [], "pending")
    assert second.marked_by == [] and tool.with_file(["N2", "N1"]) == ["N1", "N2"]


def test_a_repeated_mark_writes_nothing(tmp_path) -> None:
    tool, store = make(tmp_path, "one")
    mark(tool, "N1")
    before = store.history_path.stat().st_mtime_ns, store.load().revision
    assert mark(tool, "N1", request_id="r2") == {"recorded": ["N1"], "unknown": []}
    assert (store.history_path.stat().st_mtime_ns, store.load().revision) == before


def test_only_notes_this_turn_can_see_are_marked(tmp_path) -> None:
    tool, store = make(tmp_path, "in the copy", "posted later", visible=frozenset({"N1"}))
    assert mark(tool, "N1", "N2") == {"recorded": ["N1"], "unknown": ["N2"]}
    live = NoteTool(store, 1, "s2")
    store.delete("N1")
    store.add("another run", auto_run=2)
    assert mark(live, "N1", "N2", "N3") == {"recorded": ["N2"], "unknown": ["N1", "N3"]}


@pytest.mark.parametrize(("notes", "message"), [
    ([], "1 to 100"), ("N1", "1 to 100"), (["N1"] * 101, "1 to 100"), (["one"], 'such as "N1"'), ([1], 'such as "N1"'),
])
def test_bad_ids_are_refused(tmp_path, notes, message) -> None:
    tool, _ = make(tmp_path, "one")
    with pytest.raises(ToolError, match=message):
        tool.handle({"request_id": "r1", "notes": notes})
    with pytest.raises(ToolError, match="unknown keys: read"):
        mark(tool, "N1", read=1)


def test_calls_are_capped_per_turn(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.note_tool.TURN_MAX_MARK_CALLS", 2)
    tool, _ = make(tmp_path, "one")
    mark(tool, "N9"), mark(tool, "N1")  # a call that records nothing counts too
    with pytest.raises(ToolError, match="already made 2 calls"):
        mark(tool, "N1")


def test_a_chat_mark_survives_a_restart_before_its_credit(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    chat = ChatNoteStore(tmp_path, workspace)
    chat.add("mid-turn", name="Alpha")
    tool = NoteTool(chat.store, CHAT_NOTES_RUN, "s1")
    mark(tool, "N1")
    chat.record_intent(4, (), tool.with_file([]))
    ChatNoteStore(tmp_path, workspace).reconcile("s1", {4: "complete"}.get)
    [note] = chat.load().notes
    assert (note.status, note.delivered_to) == ("delivered", ["s1"])


def test_a_marks_file_cannot_credit_a_note_the_turn_never_saw(tmp_path) -> None:
    copy, store = make(tmp_path, "one", visible=frozenset({"N1"}))
    store.add("posted during the turn", auto_run=1)
    assert copy.with_file(["N1", "N2"]) == ["N1"]
    store.record_delivery(1, "s1", ("N1",), ("s1",), marked=copy.with_file(["N1", "N2"]))
    assert [note.status for note in store.load().notes] == ["delivered", "pending"]
    assert NoteTool(store, 1, "s1").with_file(["N2"]) == ["N2"]  # a live view shows it


@pytest.mark.asyncio
async def test_the_cap_holds_for_calls_at_once_and_only_changes_are_announced(tmp_path) -> None:
    tool, store = make(tmp_path, "one", "two")
    events: list[int] = []
    _service, turn = service_with_turn([tool.tool(after=lambda: events.append(1))])

    async def call(number: int, *ids: str):
        return await call_tool(turn, "mark_notes_read", {"request_id": f"r{number}", "notes": list(ids)})

    first = await call(0, "N1")
    store.delete("N2")  # the user deletes it before the agent marks it
    assert await call(1, "N2") == ({"recorded": [], "unknown": ["N2"]}, False)
    results = await asyncio.gather(*(call(n, "N1") for n in range(2, 101)))
    assert [failed for _result, failed in results].count(True) == 1  # the 101st of the turn
    assert await call(0, "N1") == first  # an exact retry is answered at the cap
    assert tool.calls == 100 and events == [1]


def test_the_schema_limits() -> None:
    notes = MARK_NOTES_SCHEMA["properties"]["notes"]
    assert (notes["minItems"], notes["maxItems"]) == (1, 100) and notes["items"]["pattern"] == "^N[1-9][0-9]{0,8}$"


@pytest.mark.asyncio
async def test_a_mark_kept_from_a_failed_turn_is_credited_but_not_announced_again(tmp_path) -> None:
    first, store = make(tmp_path, "one", "two")
    mark(first, "N1")  # that turn then fails: its mark stays and the note is still pending
    before = store.load().revision
    again, events = NoteTool(store, 1, "s1"), []
    _service, turn = service_with_turn([again.tool(after=lambda: events.append(1))])
    assert (await call_tool(turn, "mark_notes_read", {"request_id": "r1", "notes": ["N1"]}))[0]["recorded"] == ["N1"]
    assert (events, store.load().revision, again.with_file([])) == ([], before, ["N1"])
    await call_tool(turn, "mark_notes_read", {"request_id": "r2", "notes": ["N1", "N2"]})
    assert events == [1] and store.load().revision == before + 1
