"""The ask_user tool: Auto questions over Delibra's MCP endpoint (MCP step 1).

Same store, validation, cap and warnings as the file spool (app/live_questions.py). A call
is saved when it arrives, under the project lock (app/mcp_endpoint.call_tool), and answered
with the question's id.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import logging
from typing import Any

from app.live_questions import STORE_UNAVAILABLE, VIEW_STALE, label_turn_outcome
from app.mcp_endpoint import Tool, ToolError
from app.questions import (
    ASSUMPTION_MAX_CHARS, QUESTION_MAX_CHARS, TURN_MAX_QUESTIONS, OutboxError, Question, QuestionStore,
    QuestionsViewWriteError, proposal,
)
from app.storage import StorageError

LOGGER = logging.getLogger(__name__)
ASK_USER_DESCRIPTION = (
    "Ask the user one question that only they can decide. State in assumption what you will "
    "proceed on. Set blocking true only if no reasonable assumption exists."
)
ASK_USER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "request_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$",
                       "description": "A new id you choose for this question; reuse it only to retry the same call."},
        "question": {"type": "string", "minLength": 1, "maxLength": QUESTION_MAX_CHARS},
        "assumption": {"type": "string", "maxLength": ASSUMPTION_MAX_CHARS},
        "blocking": {"type": "boolean"},
    },
    "required": ["request_id", "question", "assumption", "blocking"],
    "additionalProperties": False,
}
_FIELDS = ("question", "assumption", "blocking")


@dataclass
class QuestionTool:
    store: QuestionStore
    asked_by: str
    asked_by_name: str
    auto_run: int | None  # None: a workflow's own questions
    cycle: int | None
    round_n: int
    asked: list[Question] = field(default_factory=list)
    _warnings: dict[str, None] = field(default_factory=dict)

    @property
    def warnings(self) -> list[str]:
        return list(self._warnings)

    def warn(self, text: str) -> None:
        self._warnings.setdefault(text, None)

    def harvest(self, *, final: bool) -> list[Question]:
        """Nothing to read: each call was saved when it arrived."""

        return []

    def mark_outcome(self, outcome: str) -> None:
        label_turn_outcome(self.store, self.asked, outcome)  # shared with LiveQuestions (R1 nit)

    def handle(self, arguments: dict[str, Any]) -> dict[str, Any]:
        fields = {key: value for key, value in arguments.items() if key != "request_id"}
        missing = [key for key in _FIELDS if key not in fields]
        if missing:
            raise ToolError(f"missing: {', '.join(missing)}")
        try:
            proposed = proposal(fields, label="question")
        except OutboxError as exc:
            raise ToolError(str(exc)) from exc
        if len(self.asked) >= TURN_MAX_QUESTIONS:
            raise ToolError(f"this turn already asked {TURN_MAX_QUESTIONS} questions")
        try:
            saved = self.store.add([proposed], asked_by=self.asked_by, asked_by_name=self.asked_by_name,
                                   auto_run=self.auto_run, cycle=self.cycle, round_n=self.round_n)
        except QuestionsViewWriteError as exc:
            LOGGER.warning("questions saved but their view was not", exc_info=True)
            saved = list(exc.saved)
            self.warn(VIEW_STALE)
        except StorageError:
            self.warn(STORE_UNAVAILABLE)
            raise  # call_tool records the failed call
        self.asked.extend(saved)
        return {"id": saved[0].id, "blocking": saved[0].blocking}

    def tool(self, after: Callable[[], object] | None = None) -> Tool:
        return Tool("ask_user", ASK_USER_DESCRIPTION, ASK_USER_SCHEMA, self.handle, after)
