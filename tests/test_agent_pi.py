from __future__ import annotations

import json

import pytest

from app.agents.pi import PiReader, pi_arguments


def answer(text: str = "Hello", reason: str = "stop", **more: object) -> dict:
    usage = {"input": 10, "output": 5, "cacheRead": 100, "cacheWrite": 0, "reasoning": 2, "totalTokens": 115}
    return {"type": "message_end", "message": {"role": "assistant", "stopReason": reason, "usage": usage,
                                               "content": [{"type": "thinking", "thinking": "x"}, {"type": "text", "text": text}],
                                               **more}}


SETTLED = {"type": "agent_settled", "aborted": False}
FAILED = answer("", "error", errorMessage="Connection error.")


def read(*events: object, code: int | None = 0, stderr: str = ""):
    reader = PiReader()
    for event in events:
        reader.feed(event if isinstance(event, str) else json.dumps(event))
    return reader.outcome(code, stderr)


def test_a_finished_turn_gives_the_last_answer_and_the_whole_cost() -> None:
    result = read({"type": "agent_start"}, answer("Let me look", "toolUse"), answer("Done "), SETTLED)
    assert (result.text, result.error, result.context_used) == ("Done", None, 115)
    assert (result.usage.input_tokens, result.usage.cache_read_tokens, result.usage.output_tokens) == (20, 200, 10)


def test_an_error_before_a_successful_retry_does_not_count() -> None:
    result = read({"type": "agent_start"}, FAILED, {"type": "auto_retry_start"}, {"type": "agent_start"}, answer(), SETTLED)
    assert (result.text, result.error) == ("Hello", None)


@pytest.mark.parametrize(("events", "code", "stderr", "error"), [
    ([FAILED, SETTLED], 0, "", "Connection error."),  # Pi exits 0 when the server is off
    ([answer(), {"type": "agent_settled", "aborted": True}], 0, "", "Pi aborted the turn"),
    ([answer(), {"type": "agent_settled"}], 0, "", "Pi aborted the turn"),
    ([answer("", "aborted"), SETTLED], 0, "", "Pi aborted the turn"),
    ([answer()], 0, "", "Pi ended before its work was complete"),
    ([answer(), SETTLED, {"type": "agent_start"}], 0, "", "Pi ended before its work was complete"),
    ([answer(), SETTLED, {"type": "turn_start"}, SETTLED], 0, "", "Pi ended without an answer"),  # not the turn before
    ([SETTLED, answer()], 0, "", "Pi ended before its work was complete"),
    ([answer("Hel", "error", errorMessage="\x00\x07"), SETTLED], 0, "", "The model server reported an error"),
    ([answer("Hel", "error", errorMessage="near \ud83d"), SETTLED], 0, "", "near ?"),  # half an emoji can't be shown
    ([answer("Hel", "length"), SETTLED], 0, "", "The answer reached the output limit"),
    ([answer("", "stop"), SETTLED], 0, "", "Pi returned an empty answer"),
    ([answer("Hi", "toolUse"), SETTLED], 0, "", "Pi ended without an answer"),
    ([SETTLED], 0, "", "Pi ended without an answer"),
    ([answer(), SETTLED], 1, "srt: refused\n", "srt: refused"),
    ([answer(), SETTLED], None, "", "Pi was stopped before it finished"),
    ([answer(), "{broken", SETTLED], 0, "", "Pi emitted malformed JSON"),
    ([answer(), "[" * 100_000, SETTLED], 0, "", "Pi emitted malformed JSON"),
])
def test_nothing_else_counts_as_an_answer(events: list, code: int | None, stderr: str, error: str) -> None:
    result = read(*events, code=code, stderr=stderr)
    assert (result.text, result.error) == ("", error)


def test_live_events() -> None:
    reader = PiReader()
    events = [event for line in (
        {"type": "session", "id": "abc"}, {"type": "message_update", "assistantMessageEvent": {"type": "thinking_delta", "delta": "h"}},
        {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "Hi"}},
        {"type": "tool_execution_start", "toolName": "read"}, {"type": "new_in_a_later_version"},
    ) for event in reader.feed(json.dumps(line))]
    assert [(event.kind, event.text, event.cli_session_id) for event in events] == [
        ("init", "", "abc"), ("text_delta", "Hi", None), ("progress", "Working with files", None)]


def test_only_tools_that_worked_are_named() -> None:
    ends = [{"type": "tool_execution_end", "toolName": name, "isError": failed}
            for name, failed in (("grep", False), ("read", True), ("write", None), (5, False))]
    assert read({"type": "tool_execution_start", "toolName": "edit"}, *ends, answer(), SETTLED).tools == {"grep"}


def test_strange_usage_is_unknown_not_zero() -> None:
    message = answer()
    message["message"]["usage"] = {"input": "10", "output": -1, "totalTokens": True}
    result = read(message, SETTLED)
    assert (result.text, result.usage, result.context_used) == ("Hello", None, None)


def test_a_turn_has_no_shell_and_loads_nothing_of_the_users() -> None:
    argv = pi_arguments(thinking="low", system="Rules", session_id="s")
    assert argv[argv.index("--tools") + 1] == "read,grep,find,ls,edit,write"
    assert {"--no-approve", "--offline", "-ne", "-ns", "-np", "-nc"} <= set(argv)
    assert "--session-id" not in pi_arguments(thinking="low")
