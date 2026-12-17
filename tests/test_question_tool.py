"""The ask_user tool over the questions store (MCP step 1, Task 10)."""

from __future__ import annotations

import pytest

from app.mcp_endpoint import ToolError
from app.question_tool import ASK_USER_SCHEMA, QuestionTool
from app.questions import QuestionStore, QuestionsViewWriteError


def make_tool(tmp_path) -> QuestionTool:
    return QuestionTool(QuestionStore(tmp_path, 50), asked_by="s1", asked_by_name="Agent 1",
                        auto_run=1, cycle=1, round_n=3)


def ask(tool, request_id="r1", **fields):
    return tool.handle({"request_id": request_id, "question": "Which year?", "assumption": "2026",
                        "blocking": False, **fields})


def test_a_call_saves_one_question_and_returns_its_id(tmp_path) -> None:
    tool = make_tool(tmp_path)
    assert ask(tool) == {"id": "Q1", "blocking": False}
    assert [q.id for q in tool.asked] == ["Q1"]
    assert QuestionStore(tmp_path, 50).load().questions[0].round == 3


@pytest.mark.parametrize(("fields", "message"), [
    ({"question": " "}, "needs 1 to 2000 characters"),
    ({"assumption": 5}, "assumption must be text"),
    ({"blocking": "yes"}, "blocking must be true or false"),
    ({"extra": 1}, "unknown keys: extra"),
])
def test_bad_arguments_are_tool_errors_naming_the_field(tmp_path, fields, message) -> None:
    with pytest.raises(ToolError, match=message):
        ask(make_tool(tmp_path), **fields)


def test_missing_keys_are_named(tmp_path) -> None:
    with pytest.raises(ToolError, match="missing: assumption"):
        make_tool(tmp_path).handle({"request_id": "r", "question": "Q?", "blocking": False})


def test_the_turn_cap_holds(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.question_tool.TURN_MAX_QUESTIONS", 2)
    tool = make_tool(tmp_path)
    ask(tool, "a"), ask(tool, "b")
    with pytest.raises(ToolError, match="already asked 2 questions"):
        ask(tool, "c")


def test_a_stale_view_still_saves_and_warns(tmp_path, monkeypatch) -> None:
    tool = make_tool(tmp_path)
    real_add = QuestionStore.add

    def add(self, *args, **kwargs):
        saved = real_add(self, *args, **kwargs)
        raise QuestionsViewWriteError(saved)

    monkeypatch.setattr(QuestionStore, "add", add)
    assert ask(tool)["id"] == "Q1"
    assert tool.warnings == ["questions saved, but the agent view could not be updated"]


def test_the_schema_matches_the_file_limits() -> None:
    props = ASK_USER_SCHEMA["properties"]
    assert props["question"]["maxLength"] == 2000 and props["assumption"]["maxLength"] == 2000
    assert ASK_USER_SCHEMA["required"] == ["request_id", "question", "assumption", "blocking"]


def test_a_store_failure_warns_and_reaches_call_tool(tmp_path, monkeypatch) -> None:
    from app.storage import StorageError

    def broken(self, *args, **kwargs):
        raise StorageError("disk full")

    monkeypatch.setattr(QuestionStore, "add", broken)
    tool = make_tool(tmp_path)
    with pytest.raises(StorageError):
        ask(tool)
    assert tool.warnings == ["questions store unavailable; some questions were not saved"] and tool.asked == []


def test_the_turn_outcome_labels_only_this_tools_questions(tmp_path) -> None:
    other = make_tool(tmp_path)
    ask(other, "x")
    tool = make_tool(tmp_path)
    ask(tool, "y")
    tool.mark_outcome("failed")
    outcomes = {q.id: q.turn_outcome for q in QuestionStore(tmp_path, 50).load().questions}
    assert outcomes == {"Q1": None, "Q2": "failed"}
