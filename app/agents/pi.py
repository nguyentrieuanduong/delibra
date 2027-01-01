"""Pi's JSON events (Pi 1.12.0, docs/json.md), read into one outcome.

Pi exits 0 after a failed answer, so success is decided here and never by the exit code alone.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
from typing import Any
from uuid import uuid4

from app.agents.base import AgentEvent, Command, RunContext, stateless_prompt, system_instructions
from app.models import SessionConfig, TurnUsage

THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh")
# No shell (P-D6): Pi and its commands share one network policy.
RESEARCH_TOOLS = ("read", "grep", "find", "ls", "edit", "write")
ERROR_MAX = 2_000
MALFORMED = "Pi emitted malformed JSON"


# Small contexts are common on a home server, and the prompts name files that can be larger. Nothing is left out for
# that: Pi reads a file in parts and shortens its own conversation, but the model has to know.
TURN_NOTE = (
    "You have no shell and no web search. Your tools are {tools}. Your context holds about {context:,} tokens, prompt and "
    "answer included. Search a large file with grep, or read it in parts with the offset and limit of the read tool, and "
    "note what matters before you read on.")


def turn_note(context: int) -> str:
    return TURN_NOTE.format(tools=", ".join(RESEARCH_TOOLS), context=context)


def pi_arguments(*, thinking: str, system: str = "", session_id: str | None = None) -> list[str]:
    """Pi's own options for a turn without a shell. The prompt goes through stdin."""

    return [
        "--mode", "json", "--thinking", thinking, *(["--session-id", session_id] if session_id is not None else []),
        *(["--append-system-prompt", system] if system else []), "--tools", ",".join(RESEARCH_TOOLS),
        # -ne also switches Pi's own MCP client off; PI2 adds `-e builtin:mcp`.
        "--no-approve", "--offline", "-ne", "-ns", "-np", "-nc", "--no-themes",
    ]


@dataclass(frozen=True)
class PiOutcome:
    text: str = ""
    error: str | None = None
    usage: TurnUsage | None = None
    context_used: int | None = None
    tools: frozenset[str] = frozenset()  # those that worked at least once


def _count(container: Any, key: str) -> int | None:
    value = container.get(key) if isinstance(container, dict) else None
    return value if type(value) is int and value >= 0 else None


def _clean(text: str) -> str:
    return writable("".join(char for char in text[:ERROR_MAX] if char >= " " or char == "\n")).strip()


def writable(text: str) -> str:
    """JSON may hold half an emoji (a lone surrogate), which no page or file can: it becomes "?"."""

    return text.encode("utf-8", "replace").decode("utf-8")


class PiReader:
    """Feed every stdout line, then ask for the outcome of the finished process."""

    def __init__(self) -> None:
        self._settled: bool | None = None  # None: not seen; else whether Pi called it aborted
        self._last: dict[str, Any] | None = None
        self._broken = False
        self._tools: set[str] = set()
        self._sums = dict.fromkeys(("input", "output", "cacheRead", "cacheWrite", "reasoning"), 0)
        self._reported = False
        self.session_id: str | None = None

    def feed(self, line: str) -> list[AgentEvent]:
        if not line.strip():
            return []
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            event = None
        if not isinstance(event, dict):
            self._broken = True
            return []
        kind = event.get("type")
        if kind == "session" and isinstance(event.get("id"), str):
            self.session_id = event["id"]
            return [AgentEvent("init", cli_session_id=self.session_id)]
        if kind in ("agent_start", "turn_start"):
            self._settled = self._last = None  # an earlier answer says nothing about this turn
        elif kind == "message_update":
            update = event.get("assistantMessageEvent")
            if isinstance(update, dict) and update.get("type") == "text_delta" and isinstance(update.get("delta"), str):
                return [AgentEvent("text_delta", update["delta"])]
        elif kind == "message_end":
            self._message(event.get("message"))
        elif kind == "tool_execution_start":
            return [AgentEvent("progress", "Working with files")]
        elif kind == "tool_execution_end":
            if event.get("isError") is False and isinstance(event.get("toolName"), str):
                self._tools.add(event["toolName"])
        elif kind == "auto_retry_start":
            return [AgentEvent("progress", "The model server failed; trying again")]
        elif kind == "compaction_start":
            return [AgentEvent("progress", "Shortening the conversation to fit the model's context")]
        elif kind == "agent_settled":
            self._settled = event.get("aborted") is not False
        return []

    def _message(self, message: Any) -> None:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            return
        self._last, self._settled = message, None  # Pi must settle after its last answer
        usage = message.get("usage")
        for key in self._sums:
            count = _count(usage, key)
            if count is not None:
                self._sums[key] += count
                self._reported = self._reported or count > 0

    def outcome(self, exit_code: int | None, stderr: str = "") -> PiOutcome:
        """`exit_code` None: the process was cancelled or ran out of time."""

        usage = TurnUsage(
            input_tokens=self._sums["input"], output_tokens=self._sums["output"],
            cache_read_tokens=self._sums["cacheRead"], cache_creation_tokens=self._sums["cacheWrite"],
            reasoning_tokens=self._sums["reasoning"]) if self._reported else None
        last = self._last or {}
        used = _count(last.get("usage"), "totalTokens") or None
        text = "".join(part["text"] for part in last["content"] if isinstance(part, dict)
                       and part.get("type") == "text" and isinstance(part.get("text"), str)
                       ) if isinstance(last.get("content"), list) else ""
        error = self._error(last, text, exit_code, stderr)
        return PiOutcome("" if error else text.strip(), error, usage, used, frozenset(self._tools))

    def _error(self, last: dict[str, Any], text: str, exit_code: int | None, stderr: str) -> str | None:
        reason, message = last.get("stopReason"), last.get("errorMessage")
        if exit_code is None:
            return "Pi was stopped before it finished"
        if reason == "error":
            return (_clean(message) if isinstance(message, str) else "") or "The model server reported an error"
        if reason == "length":
            return "The answer reached the output limit"
        if exit_code != 0:
            return _clean(stderr) or f"Pi stopped with exit code {exit_code}"
        if self._broken:
            return MALFORMED
        if self._settled is None:
            return "Pi ended before its work was complete"
        if self._settled or reason == "aborted":
            return "Pi aborted the turn"
        if reason != "stop":
            return "Pi ended without an answer"
        return None if text.strip() else "Pi returned an empty answer"


class PiAdapter:
    """One turn. Its command holds Pi's own options only: `app/pi_turns.py` adds the sandbox, the server and the folders
    when the server has a place."""

    EFFORT_LEVELS = list(THINKING_LEVELS)
    # The model and the thinking level are options of every launch, and a session holds none of them.
    RESUME_AFTER_CONFIG_CHANGE = True

    def __init__(self) -> None:
        self._reader = PiReader()
        self._session_id: str | None = None
        self._outcome = PiOutcome()

    def build_command(self, config: SessionConfig, context: RunContext) -> Command:
        if config.effort not in self.EFFORT_LEVELS:
            raise ValueError(f"unsupported Pi thinking level: {config.effort}")
        self._session_id = (context.resume_id or str(uuid4())) if context.keep_session else None
        # Unlike the other CLIs, Pi reads the system text on every turn of a chat, so it is never repeated in the prompt.
        prompt = (stateless_prompt(config, replace(context, system_once=True))
                  if context.resume_strategy == "stateless" else context.user_prompt)
        return Command(pi_arguments(thinking=config.effort, system=system_instructions(config, context),
                                    session_id=self._session_id), prompt)

    def parse_line(self, line: str) -> list[AgentEvent]:
        # Pi names a session also when it keeps none, so the id is Delibra's own.
        return [event if event.kind != "init" else replace(event, cli_session_id=self._session_id)
                for event in self._reader.feed(line) if event.kind != "init" or self._session_id is not None]

    def finished(self, exit_code: int | None, stderr: str) -> PiOutcome:
        """The process has ended; only now is it known whether the turn succeeded."""

        self._outcome = self._reader.outcome(exit_code, stderr)
        return self._outcome

    def final_text(self) -> str:
        return self._outcome.text
