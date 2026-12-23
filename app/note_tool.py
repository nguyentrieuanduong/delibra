"""The mark_notes_read tool (MCP step 3): read marks saved when the call arrives.

A mark is not a delivery (N3): it only adds the agent to the note's ``marked_by``. The turn
keeps the ids, and its completion credits them with the turn-start view and the marks file.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.mcp_endpoint import Tool, ToolError
from app.notes import MARKS_MAX_IDS, NOTE_ID, NoteStore

TURN_MAX_MARK_CALLS = 100
MARK_NOTES_DESCRIPTION = (
    "Tell Delibra which of the user's notes you have read, by id. Call it right after you read a note."
)
MARK_NOTES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "request_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$",
                       "description": "A new id you choose for this call; reuse it only to retry the same call."},
        "notes": {"type": "array", "minItems": 1, "maxItems": MARKS_MAX_IDS,
                  "items": {"type": "string", "pattern": f"^{NOTE_ID.pattern}$"}},
    },
    "required": ["request_id", "notes"],
    "additionalProperties": False,
}


@dataclass
class NoteTool:
    store: NoteStore
    auto_run: int
    session_id: str
    # The ids in a turn-start copy; None for a live view, where later notes are visible too (N9).
    visible: frozenset[str] | None = None
    marked: dict[str, None] = field(default_factory=dict)
    calls: int = 0
    changed: bool = False

    def handle(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Under the turn's lock (app/mcp_endpoint.call_tool); exact retries never get here."""

        unknown_keys = set(arguments) - {"request_id", "notes"}
        if unknown_keys:
            raise ToolError(f"unknown keys: {', '.join(sorted(unknown_keys))}")
        ids = arguments.get("notes")
        if not isinstance(ids, list) or not 1 <= len(ids) <= MARKS_MAX_IDS:
            raise ToolError(f"notes must list 1 to {MARKS_MAX_IDS} note ids")
        if not all(isinstance(item, str) and NOTE_ID.fullmatch(item) for item in ids):
            raise ToolError('notes must hold note ids such as "N1"')
        if self.calls >= TURN_MAX_MARK_CALLS:
            raise ToolError(f"this turn already made {TURN_MAX_MARK_CALLS} calls")
        self.calls += 1
        asked = list(dict.fromkeys(ids))
        allowed = [item for item in asked if self.visible is None or item in self.visible]
        recorded, saved = self.store.mark_read(self.auto_run, self.session_id, allowed)
        self.changed = self.changed or saved
        self.marked.update(dict.fromkeys(recorded))
        return {"recorded": recorded, "unknown": [item for item in asked if item not in recorded]}

    def with_file(self, from_file: list[str]) -> list[str]:
        """The turn's marks for its delivery credit: the tool's, then the file's (N7). A file
        can no more credit a note outside the turn-start copy than a call can (N9)."""

        seen = [item for item in from_file if self.visible is None or item in self.visible]
        return list(dict.fromkeys([*self.marked, *seen]))

    def tool(self, after: Callable[[], object] | None = None) -> Tool:
        def announce() -> None:
            if self.changed and after is not None:
                self.changed = False
                after()

        return Tool("mark_notes_read", MARK_NOTES_DESCRIPTION, MARK_NOTES_SCHEMA, self.handle, announce)
