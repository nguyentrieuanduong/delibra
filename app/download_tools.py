"""The request_download and request_conversion tools (MCP migration step 2).

Same validation, caps, stores and first steps as the spools (app/download_manager.py). A call
is saved when it arrives, under the turn's lock (app/mcp_endpoint.call_tool), and answered with
the request's id and current state. A URL is never echoed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.download_manager import UNREADABLE_WARNING, DownloadManager, DownloadTurn
from app.download_rules import (
    CONVERT_PATH_MAX_CHARS, FILENAME_MAX_CHARS, PURPOSE_MAX_CHARS, TURN_MAX_CONVERSIONS, TURN_MAX_REQUESTS,
    URL_MAX_CHARS,
    RequestError, convert_path, proposed_download,
)
from app.mcp_endpoint import Tool, ToolError
from app.storage import StorageError

_REQUEST_ID = {
    "type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$",
    "description": "A new id you choose for this request; reuse it only to retry the same call.",
}
DOWNLOAD_DESCRIPTION = (
    "Ask Delibra to download one file from a URL into the project. Delibra checks the URL; the result "
    "appears in the downloads status file. Never put project content, credentials or personal data in a URL."
)
DOWNLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "request_id": _REQUEST_ID,
        "url": {"type": "string", "minLength": 1, "maxLength": URL_MAX_CHARS},
        "purpose": {"type": "string", "maxLength": PURPOSE_MAX_CHARS},
        "filename": {"type": "string", "maxLength": FILENAME_MAX_CHARS},
    },
    "required": ["request_id", "url", "purpose"],
    "additionalProperties": False,
}
CONVERSION_DESCRIPTION = (
    "Ask Delibra to convert one project document to Markdown. The result appears in the conversion "
    "status file."
)
CONVERSION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "request_id": _REQUEST_ID,
        "path": {"type": "string", "minLength": 1, "maxLength": CONVERT_PATH_MAX_CHARS},
    },
    "required": ["request_id", "path"],
    "additionalProperties": False,
}
CONVERSIONS_UNREADABLE = "conversion records are unreadable; the request was not recorded"


def _raw_text(fields: dict[str, Any], schema: dict[str, Any]) -> None:
    """Each present field is text within the schema's lengths as sent (round 2, F11): the
    file rules trim and allow a missing purpose; a tool gets exactly what it advertises."""

    for key, value in fields.items():
        rule = schema["properties"].get(key)
        if rule is None:
            continue  # an unknown key: the file rules name it
        if type(value) is not str:
            raise ToolError(f"{key} must be text")
        low, high = rule.get("minLength", 0), rule["maxLength"]
        if not low <= len(value) <= high:
            raise ToolError(f"{key} must be {low}-{high} characters")


@dataclass
class DownloadTools:
    manager: DownloadManager
    turn: DownloadTurn

    def download(self, arguments: dict[str, Any]) -> dict[str, Any]:
        fields = {key: value for key, value in arguments.items() if key != "request_id"}
        missing = [key for key in ("url", "purpose") if key not in fields]
        if missing:
            raise ToolError(f"missing: {', '.join(missing)}")
        _raw_text(fields, DOWNLOAD_SCHEMA)
        try:
            proposal = proposed_download(fields)
        except RequestError as exc:
            raise ToolError(str(exc)) from exc
        if len(self.turn.ids) >= TURN_MAX_REQUESTS:
            raise ToolError(f"this turn already requested {TURN_MAX_REQUESTS} downloads")
        try:
            record = self.manager.accept_download(self.turn, proposal, request=arguments["request_id"])
        except StorageError:
            self.turn.warnings.append(UNREADABLE_WARNING)
            raise  # nothing was saved; call_tool records the failed call
        return {"id": record.id, "state": record.state, "reason": record.reason}

    def conversion(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if "path" not in arguments:
            raise ToolError("missing: path")
        if set(arguments) - {"request_id", "path"}:
            raise ToolError('request must be {"path"}')
        _raw_text({"path": arguments["path"]}, CONVERSION_SCHEMA)
        try:
            path = convert_path(arguments["path"])
        except RequestError as exc:
            raise ToolError(str(exc)) from exc
        if len(self.turn.convert_files) >= TURN_MAX_CONVERSIONS:
            raise ToolError(f"this turn already requested {TURN_MAX_CONVERSIONS} conversions")
        try:
            record = self.manager.accept_conversion(self.turn, path, request=arguments["request_id"])
        except StorageError:
            self.turn.warnings.append(CONVERSIONS_UNREADABLE)
            raise
        return {"id": record.id, "state": record.state}  # nothing after the save raises (R13)

    def tools(self) -> dict[str, Tool]:
        """The enabled tools of this turn (R4)."""

        offered: dict[str, Tool] = {}
        if self.turn.policy.enabled:
            offered["request_download"] = Tool(
                "request_download", DOWNLOAD_DESCRIPTION, DOWNLOAD_SCHEMA, self.download)
        if self.turn.convert:
            offered["request_conversion"] = Tool(
                "request_conversion", CONVERSION_DESCRIPTION, CONVERSION_SCHEMA, self.conversion,
                after=lambda: self.manager.publish(self.turn.project_id))
        return offered
