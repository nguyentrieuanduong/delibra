"""The request_access and request_commit tools (MCP step 4): a code-execution turn's requests.

Same validation, caps, stores and rules as the files (app/access_requests.py,
app/commit_requests.py). An access call is saved under the project lock and answered with what
was decided at once; what waits for the user still waits. A commit is carried out during the call,
under the project's commit lock, and answered with its result.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, ExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from app import access_requests, commit_requests
from app.access_requests import (
    ITEMS_PER_FILE, OVER_CAP, REASON_MAX, TARGET_MAX, AccessTurn, Batch, RequestFileError, TooManyItemsError,
)
from app.commit_requests import MESSAGE_MAX, PATHS_MAX, CommitFileError, CommitRequest, CommitTurn
from app.mcp_endpoint import Tool, ToolError, request_id_schema, tool_fields
from app.project_git import GitReserved, git_reserved
from app.questions import SPOOL_FILE_MAX_BYTES

# Ready 10 + this 75 + the commit 60 + stopping Git 5 + judging a timeout 10 + 3, and the Claude
# start-up check 10: 173 s, inside the 180 s the CLIs are given (app/agents: COMMIT_CALL_SECONDS).
COMMIT_LOCK_SECONDS = 75
READY_SECONDS = 10
_REASON = {"type": "string", "minLength": 1, "maxLength": REASON_MAX}
ACCESS_DESCRIPTION = (
    "Ask the user for write access to other places in the project, or for shell network access to other hosts. "
    "It grants nothing by itself: the answer says what was decided at once and what waits for the user."
)
ACCESS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "request_id": request_id_schema(),
        "access": {
            "type": "array", "minItems": 1, "maxItems": ITEMS_PER_FILE,
            "items": {
                "type": "object",
                "properties": {
                    "write": {"type": "string", "maxLength": TARGET_MAX,
                              "description": "A path relative to the project. Give write or host, not both."},
                    "create": {"type": "string", "enum": ["folder", "file"],
                               "description": "With write, for a path that does not exist yet; folder by default."},
                    "host": {"type": "string", "maxLength": TARGET_MAX, "description": "One exact host name."},
                    "reason": _REASON,
                },
                "required": ["reason"],
                "additionalProperties": False,
            },
        },
        "blocking": {"type": "boolean", "description": "True when you cannot continue without the access."},
    },
    "required": ["request_id", "access", "blocking"],
    "additionalProperties": False,
}
COMMIT_DESCRIPTION = (
    "Commit exactly the listed files in the project's Git repository. The commit is made during the call, which "
    "answers with the revision, the reason it was refused, or that Git did not say (then read git log)."
)
COMMIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "request_id": request_id_schema(),
        "message": {"type": "string", "minLength": 1, "maxLength": MESSAGE_MAX},
        "paths": {"type": "array", "minItems": 1, "maxItems": PATHS_MAX, "items": {"type": "string", "minLength": 1},
                  "description": "Files, not folders, relative to the project; deleted files too."},
    },
    "required": ["request_id", "message", "paths"],
    "additionalProperties": False,
}


@dataclass
class CodeTools:
    """Registered before the CLI starts. The runner opens it with the turn's own state right
    after the start, so a very early call waits for that."""

    commit_lock: Callable[[], AbstractAsyncContextManager[Any]]
    # After a saved access request, outside the lock: the page's live update. It stores nothing.
    publish: Callable[[], None]
    access: AccessTurn | None = None
    commits: CommitTurn | None = None
    _ready: asyncio.Event = field(default_factory=asyncio.Event)

    def open(self, access: AccessTurn, commits: CommitTurn) -> None:
        self.access, self.commits = access, commits
        self._ready.set()

    async def _opened(self) -> None:
        try:
            async with asyncio.timeout(READY_SECONDS):
                await self._ready.wait()
        except TimeoutError:
            raise ToolError("this turn is still starting; the call was not recorded, so call again") from None

    @asynccontextmanager
    async def _place_commit(self, arguments: dict[str, Any], admits: Callable[[], bool]) -> AsyncIterator[CommitRequest]:
        """A bad call or one past the cap is told so before any wait: nothing is listed or kept."""

        assert self.commits is not None
        with ExitStack() as held:
            try:
                request = commit_requests.checked(tool_fields(arguments, COMMIT_SCHEMA))
                held.enter_context(self.commits.place(arguments["request_id"]))
            except CommitFileError as exc:
                raise ToolError(str(exc)) from exc
            yield request

    @asynccontextmanager
    async def _read_access(
        self, arguments: dict[str, Any], admits: Callable[[], bool],
    ) -> AsyncIterator[tuple[Batch, GitReserved | None, dict[str, str]]]:
        """Everything slow, before the project lock: what git runs as the user, and where each host
        resolves. The request is saved with its host warnings, so nobody decides without them. Its
        place under the limits is taken first: a call past them looks nothing up. Each read asks
        `admits` as it starts, also in its thread: the turn may end while it waits for one."""

        assert self.access is not None
        project = self.access.store.project_path
        with ExitStack() as held:
            try:
                batch = access_requests.checked(tool_fields(arguments, ACCESS_SCHEMA))
                held.enter_context(self.access.room_for(batch))
                warnings = await self.access.host_warnings(batch, admits)
            except RequestFileError as exc:
                if isinstance(exc, TooManyItemsError):
                    self.access.warn(OVER_CAP)
                raise ToolError(str(exc)) from exc
            yield batch, await asyncio.to_thread(lambda: git_reserved(project) if admits() else None), warnings

    def request_access(
        self, arguments: dict[str, Any], prepared: tuple[Batch, GitReserved | None, dict[str, str]],
    ) -> dict[str, Any]:
        assert self.access is not None
        batch, reserved, warnings = prepared
        request = self.access.accept(batch, reserved, warnings)
        return {"id": request.id, "items": [
            {item.kind: item.target, "status": access_requests.DECISION_LABELS[item.status],
             **({"note": item.note} if item.note else {})} for item in request.items]}

    async def request_commit(self, arguments: dict[str, Any], request: CommitRequest) -> dict[str, Any]:
        assert self.commits is not None
        return (await self.commits.accept(arguments["request_id"], request)).for_agent()

    def tools(self) -> dict[str, Tool]:
        return {
            "request_access": Tool("request_access", ACCESS_DESCRIPTION, ACCESS_SCHEMA, self.request_access,
                                   after=self.publish, ready=self._opened, prepare=self._read_access,
                                   payload_limit=SPOOL_FILE_MAX_BYTES),
            "request_commit": Tool("request_commit", COMMIT_DESCRIPTION, COMMIT_SCHEMA, self.request_commit,
                                   ready=self._opened, prepare=self._place_commit, lock=self.commit_lock,
                                   lock_seconds=COMMIT_LOCK_SECONDS, payload_limit=SPOOL_FILE_MAX_BYTES),
        }
