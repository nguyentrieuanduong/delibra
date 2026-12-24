"""What agents submit in a workflow: a decision record, a repeat's list, a review of the paths,
a plan change (R2, R4, D13).

Pure: each `clean_*` checks one submission and returns its canonical content; the same rules hold
for a file, an MCP call and what the user edits. Nothing here can approve anything.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import Any

from app.workflow_paths import REPORTS
from app.workflows import (
    INSTRUCTIONS_MAX, MAX_ITEMS, MODES, NAME_MAX, ItemList, Workflow, WorkflowError, WorkItem,
    clean_text, new_item_id,
)

FORM_MAX_BYTES = 48_000  # below the MCP request limit (app/mcp_endpoint.py BODY_LIMIT)
TEXT_MAX = 4_000
SHORT_MAX = 300
MAX_OPTIONS = 12
MAX_ASPECTS = 50
MAX_SOURCES = 30
MAX_CHANGES = 20


class FormError(ValueError):
    """The submission breaks its contract; the agent or the user gets this message."""


def canonical(content: dict[str, Any]) -> str:
    return json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(content: dict[str, Any]) -> str:
    return sha256(canonical(content).encode("utf-8")).hexdigest()


def _keys(data: object, allowed: tuple[str, ...], label: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise FormError(f"{label} must be an object")
    if unknown := set(data) - set(allowed):
        # Counted, not named: reasons go into prompts, where an agent's words must not pass for Delibra's.
        raise FormError(f"{label} has {len(unknown)} unknown field{'s' if len(unknown) > 1 else ''}; "
                        f"allowed: {', '.join(allowed)}")
    return data


def _text(data: dict[str, Any], key: str, label: str, maximum: int = TEXT_MAX, *, required: bool = False,
          lines: bool = True) -> str:
    value = data.get(key, "")
    if not lines and isinstance(value, str):
        value = value.replace("\t", " ")  # often copied from a table
    try:
        text = clean_text(value, label, maximum, required=required, lines=lines)
    except WorkflowError as exc:
        raise FormError(str(exc)) from exc
    return text if lines else re.sub(" {2,}", " ", text)  # a gap would push the rest out of its field


def _list(data: dict[str, Any], key: str, label: str, maximum: int, *, required: bool = False) -> list[Any]:
    value = data.get(key, [])
    if not isinstance(value, list):
        raise FormError(f"{label} must be a list")
    if required and not value:
        raise FormError(f"{label} must not be empty")
    if len(value) > maximum:
        raise FormError(f"{label} can have at most {maximum} entries")
    return value


def _texts(data: dict[str, Any], key: str, label: str, maximum: int, length: int) -> list[str]:
    return [_text({"value": value}, "value", f"{label} {place}", length, required=True, lines=False)
            for place, value in enumerate(_list(data, key, label, maximum), start=1)]


def _sized(content: dict[str, Any]) -> dict[str, Any]:
    if len(canonical(content).encode("utf-8")) > FORM_MAX_BYTES:
        raise FormError(f"the form is larger than {FORM_MAX_BYTES} bytes")
    return content


# --- The decision record (D13) -----------------------------------------------------------------

RECORD_TEXTS = (
    ("question", "The question to decide"), ("constraints", "Constraints"),
    ("recommendation", "Recommendation"), ("objection", "Strongest objection"),
    ("uncertainty", "What is uncertain or unverified"), ("would_change", "What would change the recommendation"),
)
OPTION_TEXTS = (
    ("solves", "Solves"), ("shortfalls", "Falls short"), ("costs", "Costs"), ("risks", "Risks and side effects"),
)


def clean_decision(raw: object) -> dict[str, Any]:
    data = _keys(raw, (*(key for key, _ in RECORD_TEXTS), "options"), "the decision record")
    record: dict[str, Any] = {
        key: _text(data, key, label, required=key in ("question", "recommendation")) for key, label in RECORD_TEXTS}
    options = []
    for place, raw_option in enumerate(_list(data, "options", "Options", MAX_OPTIONS, required=True), start=1):
        label = f"Option {place}"
        option = _keys(raw_option, ("name", *(key for key, _ in OPTION_TEXTS), "sources"), label)
        options.append({
            "name": _text(option, "name", f"{label}: name", SHORT_MAX, required=True, lines=False),
            **{key: _text(option, key, f"{label}: {name}") for key, name in OPTION_TEXTS},
            "sources": _texts(option, "sources", f"{label}: source", MAX_SOURCES, 1_000)})
    if len({option["name"].casefold() for option in options}) != len(options):
        raise FormError("two options have the same name")
    return _sized({**record, "options": options})


# --- A repeat's list (D3, D7) --------------------------------------------------------------------


def clean_items(raw: object, grouping: str) -> dict[str, Any]:
    data = _keys(raw, ("items",), "the list")
    items = []
    for place, raw_item in enumerate(_list(data, "items", "The list", MAX_ITEMS, required=True), start=1):
        label = f"Item {place}"
        item = _keys(raw_item, ("title", "aspects", "sources"), label)
        title = _text(item, "title", f"{label}: title", SHORT_MAX, required=True, lines=False)
        aspects = _texts(item, "aspects", f"{label}: aspect", MAX_ASPECTS, SHORT_MAX)
        if grouping == "separate" and len(aspects) > 1:
            raise FormError(f"{label} has {len(aspects)} aspects, but this workflow runs once per aspect")
        items.append({"title": title, "aspects": aspects or [title],
                      "sources": _texts(item, "sources", f"{label}: source", MAX_SOURCES, 1_000)})
    if len({item["title"].casefold() for item in items}) != len(items):
        raise FormError("two items have the same title")
    aspects = [aspect.casefold() for item in items for aspect in item["aspects"]]
    if len(set(aspects)) != len(aspects):
        raise FormError("an aspect is in the list twice")
    return _sized({"items": items})


def item_list(content: dict[str, Any], allowed: int | None) -> ItemList:
    """`allowed` None: the user approved every item."""

    items = tuple(WorkItem(item["title"], tuple(item["aspects"]), tuple(item["sources"])) for item in content["items"])
    return ItemList(items, len(items) if allowed is None else min(allowed, len(items)))


# --- The review of the paths (D12, R4) -------------------------------------------------------------

OUTCOMES = ("proceed", "return", "branch")


def clean_review(raw: object) -> dict[str, Any]:
    """The shape only; app/workflow_branches.py checks it against the run's paths and tasks. A run may
    have any number of both, so only the form's size limits them."""

    data = _keys(raw, ("outcome", "summary", "paths", "report", "tasks", "question", "name"), "the review")
    outcome = data.get("outcome")
    if outcome not in OUTCOMES:
        raise FormError("outcome must be proceed, return or branch")
    paths = []
    for place, raw_path in enumerate(_list(data, "paths", "paths", FORM_MAX_BYTES, required=True), start=1):
        label = f"Path entry {place}"
        path = _keys(raw_path, ("path", "accept", "assessment"), label)
        if type(path.get("path")) is not int or type(path.get("accept", False)) is not bool:
            raise FormError(f"{label}: give the path's number, and accept as true or false")
        paths.append({"path": path["path"], "accept": path.get("accept", False) and outcome == "proceed",
                      "assessment": _text(path, "assessment", f"{label}: assessment", required=True)})
    if len({path["path"] for path in paths}) != len(paths):
        raise FormError("a path is in the review twice")
    review: dict[str, Any] = {
        "outcome": outcome, "summary": _text(data, "summary", "summary", required=True),
        "paths": sorted(paths, key=lambda path: path["path"])}
    if outcome == "proceed":
        report = data.get("report", "joint")
        if report not in REPORTS:
            raise FormError("report must be joint or separate")
        if not any(path["accept"] for path in paths):
            raise FormError("accept at least one path, or choose return or branch")
        return _sized({**review, "report": report})
    review |= {"tasks": _texts(data, "tasks", "Task", FORM_MAX_BYTES, 60),
               "question": _text(data, "question", "question", required=True)}
    if not review["tasks"]:
        raise FormError("name at least one task to do again")
    if outcome == "branch":
        review["name"] = _text(data, "name", "name", NAME_MAX, required=True, lines=False)
    return _sized(review)


# --- A change to the plan (D1, C14) ----------------------------------------------------------------


def clean_change(raw: object) -> dict[str, Any]:
    data = _keys(raw, ("revision", "reason", "changes"), "the plan change")
    revision = data.get("revision")
    if type(revision) is not int or revision < 1:
        raise FormError("revision must be the plan's revision number")
    changes: list[dict[str, Any]] = []
    for place, item in enumerate(_list(data, "changes", "changes", MAX_CHANGES, required=True), start=1):
        label = f"Change {place}"
        action = item.get("action") if isinstance(item, dict) else None
        if action == "add":
            change = _keys(item, ("action", "after", "name", "mode", "instructions"), label)
            if change.get("mode") not in MODES:
                raise FormError(f"{label}: mode must be chat, single or debate")
            changes.append({
                "action": "add", "after": _text(change, "after", f"{label}: after", 40, required=True),
                "name": _text(change, "name", f"{label}: name", NAME_MAX, required=True), "mode": change["mode"],
                "instructions": _text(change, "instructions", f"{label}: instructions", INSTRUCTIONS_MAX,
                                      required=True)})
        elif action == "change":
            change = _keys(item, ("action", "task", "name", "instructions"), label)
            wanted = {key: _text(change, key, f"{label}: {key}", maximum, required=True)
                      for key, maximum in (("name", NAME_MAX), ("instructions", INSTRUCTIONS_MAX)) if key in change}
            if not wanted:
                raise FormError(f"{label}: give a new name or new instructions")
            changes.append({"action": "change", "task": _text(change, "task", f"{label}: task", 40, required=True),
                            **wanted})
        elif action == "remove":
            change = _keys(item, ("action", "task"), label)
            changes.append({"action": "remove", "task": _text(change, "task", f"{label}: task", 40, required=True)})
        else:
            raise FormError(f"{label}: action must be add, change or remove")
    return _sized({"revision": revision, "reason": _text(data, "reason", "reason", required=True), "changes": changes})


def changed_workflow(workflow: Workflow, changes: list[dict[str, Any]], ids: list[str] | None = None) -> Workflow:
    """The workflow with the changes applied in order; `ids` are the new tasks' ids."""

    data = workflow.to_dict()
    fresh = iter(ids if ids is not None else [new_item_id() for _ in changes])
    added: set[str] = set()

    def place(item_id: str) -> tuple[list[dict[str, Any]], int]:
        for stage in data["stages"]:
            for siblings in (stage["items"], *(item["tasks"] for item in stage["items"] if item["kind"] == "substage")):
                for index, item in enumerate(siblings):
                    if item["id"] == item_id:
                        return siblings, index
        raise FormError("a change names an item the plan does not have")

    for change in changes:
        siblings, index = place(change.get("after") or change["task"])
        if change["action"] == "add":
            index += 1
            # Behind what runs at the same time as that task, and behind what was just added there.
            grouped = siblings[index - 1]["kind"] == "task"
            while index < len(siblings) and (
                (grouped and siblings[index].get("with_previous")) or siblings[index]["id"] in added
            ):
                index += 1
            added.add(new_id := next(fresh))
            if not grouped and index < len(siblings) and siblings[index]["kind"] == "task":
                siblings[index]["with_previous"] = False  # it meant nothing after a sub-stage, and still does
            siblings.insert(index, {
                "kind": "task", "id": new_id, "name": change["name"], "mode": change["mode"],
                "instructions": change["instructions"], "prepare": change["mode"] == "debate"})
            continue
        if siblings[index]["kind"] != "task":
            raise FormError(f"{change['task']} is a sub-stage; name a task")
        if change["action"] == "remove":
            removed = siblings.pop(index)
            if index < len(siblings) and siblings[index]["kind"] == "task" and not removed.get("with_previous"):
                siblings[index]["with_previous"] = False  # else it would join, and not wait for, the task before
        else:
            siblings[index].update({key: change[key] for key in ("name", "instructions") if key in change})
    try:
        return Workflow.from_dict(data)
    except WorkflowError as exc:
        raise FormError(str(exc)) from exc


# --- What a turn is offered --------------------------------------------------------------------------


def _object(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def _string(maximum: int = TEXT_MAX, description: str = "") -> dict[str, Any]:
    return {"type": "string", "maxLength": maximum, **({"description": description} if description else {})}


_REQUEST_ID = {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$",
               "description": "A new id you choose for this call; reuse it only to retry the same call."}


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return _object({"request_id": _REQUEST_ID, **properties}, ["request_id", *required])


@dataclass(frozen=True)
class FormKind:
    tool: str
    file: str  # in the turn's questions/ folder
    title: str
    description: str
    schema: dict[str, Any]
    example: str


FORMS: dict[str, FormKind] = {
    "decision": FormKind(
        "submit_decision_record", "decision-record.json", "decision record",
        "Submit the comparison the user decides on. The user edits and decides; you cannot approve it.",
        _schema(
            {**{key: _string(description=label) for key, label in RECORD_TEXTS},
             "options": {"type": "array", "minItems": 1, "maxItems": MAX_OPTIONS, "items": _object(
                 {"name": _string(SHORT_MAX), **{key: _string(description=label) for key, label in OPTION_TEXTS},
                  "sources": {"type": "array", "maxItems": MAX_SOURCES, "items": _string(1_000)}}, ["name"])}},
            ["question", "options", "recommendation"]),
        '{"question": "...", "constraints": "...", "options": [{"name": "...", "solves": "...", "shortfalls": "...", '
        '"costs": "...", "risks": "...", "sources": ["file path or URL"]}], "recommendation": "...", '
        '"objection": "...", "uncertainty": "...", "would_change": "..."}'),
    "items": FormKind(
        "submit_item_list", "item-list.json", "item list",
        "Submit the list of items a later part of the workflow runs for, one run per item.",
        _schema({"items": {"type": "array", "minItems": 1, "maxItems": MAX_ITEMS, "items": _object(
            {"title": _string(SHORT_MAX),
             "aspects": {"type": "array", "maxItems": MAX_ASPECTS, "items": _string(SHORT_MAX)},
             "sources": {"type": "array", "maxItems": MAX_SOURCES, "items": _string(1_000)}}, ["title"])}},
            ["items"]),
        '{"items": [{"title": "...", "aspects": ["...", "..."], "sources": ["earlier task name, file path or URL"]}]}'),
    "review": FormKind(
        "submit_path_review", "path-review.json", "review of the paths",
        "Submit what follows from comparing the paths: proceed to the report, return to earlier tasks, or branch.",
        _schema(
            {"outcome": {"enum": list(OUTCOMES)}, "summary": _string(description="What the comparison shows"),
             "paths": {"type": "array", "minItems": 1, "items": _object(
                 {"path": {"type": "integer", "minimum": 1}, "accept": {"type": "boolean"},
                  "assessment": _string(description="Findings, gaps and doubts of this path")}, ["path", "assessment"])},
             "report": {"enum": list(REPORTS)},
             "tasks": {"type": "array", "items": _string(60),
                       "description": "return or branch: ids of tasks of one path and one stage to do again"},
             "question": _string(description="return or branch: what to recheck or explore"),
             "name": _string(NAME_MAX, "branch: a short name")},
            ["outcome", "summary", "paths"]),
        '{"outcome": "proceed", "summary": "...", "paths": [{"path": 1, "accept": true, "assessment": "..."}], '
        '"report": "joint"} or {"outcome": "return", "summary": "...", "paths": [{"path": 1, "assessment": "..."}], '
        '"tasks": ["task id"], "question": "..."} or the same with "outcome": "branch" and "name": "..."'),
    "change": FormKind(
        "propose_plan_change", "plan-change.json", "plan change",
        "Propose adding, changing or removing tasks that have not started. Only the user can approve it.",
        _schema(
            {"revision": {"type": "integer", "minimum": 1}, "reason": _string(),
             "changes": {"type": "array", "minItems": 1, "maxItems": MAX_CHANGES, "items": _object(
                 {"action": {"enum": ["add", "change", "remove"]},
                  "after": _string(40, "add: the id of the item it follows"),
                  "task": _string(40, "change or remove: the task's id"), "name": _string(NAME_MAX),
                  "mode": {"enum": list(MODES)}, "instructions": _string(INSTRUCTIONS_MAX)}, ["action"])}},
            ["revision", "reason", "changes"]),
        '{"revision": 1, "reason": "...", "changes": [{"action": "add", "after": "task id", "name": "...", '
        '"mode": "debate", "instructions": "..."}, {"action": "change", "task": "task id", "instructions": "..."}, '
        '{"action": "remove", "task": "task id"}]}'),
}


def parse_form(data: bytes, clean: Callable[[object], dict[str, Any]]) -> dict[str, Any]:
    """A form file's content, checked."""

    if len(data) > 2 * FORM_MAX_BYTES:
        raise FormError("the file is too large")
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise FormError("the file is not valid UTF-8 JSON") from exc
    return clean(payload)
