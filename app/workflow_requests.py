"""What one workflow turn may send Delibra: questions for the user, forms and plan changes (R2, R7).

The channel is the turn's own (app/request_channels.py): Delibra's MCP tools, or files in the
workspace's `questions/` folder. A question is saved as it arrives. A form is checked as it arrives
and counts only once its turn has completed; of several in one turn the last one counts.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from app.live_questions import LiveQuestions
from app.mcp_endpoint import McpTurn, Tool, ToolError
from app.prompts import PAUSE_TASK, Prompts
from app.question_tool import QuestionTool
from app.questions import (
    LEGACY_OUTBOX_NAME, QUESTIONS_DIR, SPOOL_NAME, VIEW_COPY_NAME, OutboxError, Question, QuestionStore,
    prepare_spool, questions_prompt, take_outbox,
)
from app.storage import atomic_write_bytes, first_unsafe_writable_root_character
from app.workflow_forms import FORM_MAX_BYTES, FORMS, FormError, digest, parse_form

UNCHECKED = "Delibra could not match this turn's {title} with the agent's own report, so it waits for you"


@dataclass(frozen=True)
class Submission:
    content: dict[str, Any]
    confirmed: bool


@dataclass
class TurnRequests:
    """Built by the workflow manager, opened by the runner under the turn's locks, and read by
    the manager when the turn has ended."""

    session_id: str
    role: str
    cycle: int | None
    # Checks for the forms this turn may submit, by kind.
    forms: dict[str, Callable[[object], dict[str, Any]]]
    # The state of each form, in words, for the prompt.
    state: dict[str, str]
    # The run's questions, with the user's answers; None when nobody asked and this turn may not either.
    questions: QuestionStore | None
    # Whether this turn may ask; if not, it only reads the answers.
    asks: bool
    changed: Callable[[], object]
    channel: str = "files"
    live: LiveQuestions | QuestionTool | None = None
    mcp_turn: McpTurn | None = None
    warnings: list[str] = field(default_factory=list)
    _workspace: Path | None = None
    _view: Path | None = None
    _received: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Every different content received, by kind; one means that every caller sent the same.
    _contents: dict[str, set[str]] = field(default_factory=dict)
    # After the turn: why its last attempt at a form came to nothing, by kind.
    refused: dict[str, str] = field(default_factory=dict)

    def prepare(self, project_path: Path, workspace: Path, channel: str) -> None:
        """Before the round exists: an empty questions/ folder, and the answers so far."""

        self.channel, self._workspace = channel, workspace
        prepare_spool(workspace, QUESTIONS_DIR, SPOOL_NAME,
                      (LEGACY_OUTBOX_NAME, VIEW_COPY_NAME, *(form.file for form in FORMS.values())),
                      create=channel == "files")
        if self.questions is None:
            return
        view = self.questions.refresh_view()
        self._view = self.questions.view_path
        if first_unsafe_writable_root_character(str(project_path)) is not None:
            # As in Auto: agents cannot be given this folder, so they get a turn-start copy.
            self._view = workspace / QUESTIONS_DIR / VIEW_COPY_NAME
            atomic_write_bytes(self._view, view.data)

    def begin(self, round_n: int) -> None:
        if self.questions is None or not self.asks:
            return
        who: dict[str, Any] = {"asked_by": self.session_id, "asked_by_name": self.role, "auto_run": None,
                               "cycle": self.cycle, "round_n": round_n}
        assert self._workspace is not None
        self.live = (QuestionTool(self.questions, **who) if self.channel == "mcp" else
                     LiveQuestions(self.questions, self._workspace / QUESTIONS_DIR / SPOOL_NAME, **who))

    def tools(self) -> dict[str, Tool]:
        tools = {FORMS[kind].tool: Tool(FORMS[kind].tool, FORMS[kind].description, FORMS[kind].schema,
                                        partial(self._submit, kind)) for kind in self.forms}
        if isinstance(self.live, QuestionTool):
            tools["ask_user"] = self.live.tool(after=self.changed)
        return tools

    def _submit(self, kind: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            content = self.forms[kind]({key: value for key, value in arguments.items() if key != "request_id"})
        except FormError as exc:
            raise ToolError(str(exc)) from exc
        self._received[kind] = content
        self._contents.setdefault(kind, set()).add(digest(content))
        return {"received": True, "note": "Counts when your turn completes. It approves nothing."}

    def note(self, prompts: Prompts) -> str:
        """How to use the channel this turn, for the end of the prompt."""

        parts = []
        for kind in self.forms:
            form = FORMS[kind]
            how = (f"call the {form.tool} tool from Delibra's MCP server with a request_id you choose. If a call gets "
                   "no answer, call again with the same request_id and arguments; if it returns an error, fix what "
                   "the error names and use a new request_id"
                   if self.channel == "mcp" else
                   f"write {QUESTIONS_DIR}/{form.file} in your workspace as JSON in exactly this shape: {form.example}")
            parts.append(f"{self.state[kind]} To submit one, {how}. Of several in one turn, the last one counts.")
        if self.questions is not None:
            assert self._view is not None
            spool = self.live.spool_dir if isinstance(self.live, LiveQuestions) else None
            parts.append(questions_prompt(self._view, spool, pause_enabled=True, prompts=prompts,
                                          tool=self.asks and self.channel == "mcp", pause=PAUSE_TASK).strip())
        return "\n\n".join(["\n\nFrom Delibra, about this turn:", *parts])

    def finish(self, status: str) -> tuple[dict[str, Submission], list[Question]]:
        """After the turn: its submissions and questions. A turn that did not complete keeps its
        questions, marked with how it ended. None of its forms counts, but that it sent one is kept."""

        complete = status == "complete"
        asked: list[Question] = []
        if self.live is not None:
            self.live.harvest(final=True)
            asked = self.live.asked
            self.warnings += self.live.warnings
            if not complete:
                self.live.mark_outcome("stopped" if status == "cancelled" else "failed")
        found: dict[str, Submission] = {}
        if self.mcp_turn is not None:
            for name, reason in self._refusals(self.mcp_turn):
                if name == "ask_user":
                    self.warnings.append(f"a question may be missing: {reason}")
                else:
                    self.refused[name] = reason
        for kind in self.forms:
            content = self._received.get(kind) if self.channel == "mcp" else self._from_file(kind)
            if content is not None and complete:
                found[kind] = Submission(content, self.channel != "mcp" or self._reported(kind))
            elif content is not None:
                self.refused.setdefault(kind, "the turn that sent it did not complete")
            if kind in self.refused:
                self.warnings.append(f"{FORMS[kind].title} ignored: {self.refused[kind]}")
        return found, asked

    def _refusals(self, turn: McpTurn) -> list[tuple[str, str]]:
        names = {FORMS[kind].tool: kind for kind in self.forms} | {"ask_user": "ask_user"}
        return [(name, reason) for tool, name in names.items() if (reason := turn.refusal(tool)) is not None]

    def _reported(self, kind: str) -> bool:
        """Whether the form is the CLI's own (C8): the turn's URL is its only key, so another program
        could have used it. The CLI reports a call by name only. So either it reports as many
        successful calls as Delibra answered, or it made one and all calls had the same content."""

        turn, tool = self.mcp_turn, FORMS[kind].tool
        own = 0 if turn is None else turn.cli_reported[tool] - turn.cli_failed[tool]
        reported = turn is not None and own > 0 and (own == turn.answered[tool] or len(self._contents[kind]) == 1)
        if not reported:
            self.warnings.append(UNCHECKED.format(title=FORMS[kind].title))
        return reported

    def _from_file(self, kind: str) -> dict[str, Any] | None:
        assert self._workspace is not None
        name = FORMS[kind].file
        try:
            data = take_outbox(self._workspace, name=name, limit=2 * FORM_MAX_BYTES)
            return None if data is None else parse_form(data, self.forms[kind])
        except (FormError, OutboxError, OSError) as exc:
            self.refused[kind] = str(exc)
            return None
