"""The workflow settings: the saved list, and the editor's form and edit buttons.

The page is one form. Hidden `item` fields mark where each stage, sub-stage and task starts (and
where a sub-stage ends); every other field is named `<item id>.<field>`. A draft may be
incomplete, so everything here works on plain data; `Workflow.from_dict` judges it on Save.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.config import WORKFLOW_POOL_MAX, read_workflow_pools
from app.workflow_library import WorkflowLibrary
from app.workflows import (
    DEFAULT_CYCLES, FORMAT, MAX_ITEMS, MAX_ROLES, Workflow, WorkflowError, built_in_workflows, new_item_id, plan,
)

FLAGS = ("approval", "decision", "prepare", "with_previous", "compare")


def new_task(agents: list[str]) -> dict[str, Any]:
    """A debate with independent preparation, or a single turn where only one agent works."""

    return {"kind": "task", "id": new_item_id(), "name": "New task", "mode": "debate" if len(agents) > 1 else "single",
            "instructions": "", "agents": None, "approval": False, "decision": False, "prepare": True,
            "agreement": "first_agree", "agreement_threshold": None, "max_cycles": DEFAULT_CYCLES,
            "with_previous": False, "repeat": None, "compare": False}


def new_stage(agents: list[str], name: str = "New stage") -> dict[str, Any]:
    return {"id": new_item_id(), "name": name, "approval": False, "agents": None, "items": [new_task(agents)]}


def new_workflow(name: str) -> dict[str, Any]:
    roles = ["Lead", "Second"]
    return {"format": FORMAT, "id": new_item_id(), "name": name, "description": "",
            "roles": roles, "agents": list(roles), "stages": [new_stage(roles, "Stage 1")]}


def _text(form: Any, name: str, default: str = "") -> str:
    value = form.get(name, default)
    return value if isinstance(value, str) else default


def _number(typed: str) -> int | str:
    """Kept as typed when it is not a number, so Save names the problem."""

    typed = typed.strip()
    return int(typed) if typed.isascii() and typed.isdigit() and len(typed) < 5 else typed


def _repeat(form: Any, item_id: str) -> dict[str, Any] | None:
    grouping = _text(form, f"{item_id}.repeat")
    if not grouping:
        return None
    return {"grouping": grouping, "limit": None if (most := _number(_text(form, f"{item_id}.repeat_limit"))) == "" else most,
            "source": _text(form, f"{item_id}.repeat_source")}


def _roles(form: Any) -> tuple[list[str], dict[str, str]]:
    """The roles as typed, and what each earlier name is called now ("" when removed)."""

    typed = [value.strip() if isinstance(value, str) else "" for value in form.getlist("role")]
    before = [value if isinstance(value, str) else "" for value in form.getlist("role_was")]
    renamed = {old: new for old, new in zip(before, typed) if old}
    return [name for name in typed if name], renamed


def parse_form(workflow_id: str, form: Any) -> dict[str, Any]:
    roles, renamed = _roles(form)

    def agents(name: str) -> list[str] | None:
        chosen = [renamed.get(value, value) for value in form.getlist(name) if isinstance(value, str) and value]
        return [value for value in chosen if value] or None

    stages: list[dict[str, Any]] = []
    substage: dict[str, Any] | None = None
    for marker in form.getlist("item"):
        kind, _, item_id = str(marker).partition(":")
        name = _text(form, f"{item_id}.name")
        approval = _text(form, f"{item_id}.approval") == "true"
        if kind == "stage":
            substage = None
            stages.append({"id": item_id, "name": name, "approval": approval,
                           "agents": agents(f"{item_id}.agents"), "items": []})
            continue
        if not stages:
            raise WorkflowError("the form is incomplete; reload the page")
        if kind == "substage":
            substage = {"kind": "substage", "id": item_id, "name": name, "approval": approval,
                        "agents": agents(f"{item_id}.agents"), "tasks": [], "repeat": _repeat(form, item_id)}
            stages[-1]["items"].append(substage)
        elif kind == "end":
            substage = None
        elif kind == "task":
            task = {"kind": "task", "id": item_id, "name": name, "mode": _text(form, f"{item_id}.mode"),
                    "instructions": _text(form, f"{item_id}.instructions"), "agents": agents(f"{item_id}.agents"),
                    "agreement": _text(form, f"{item_id}.agreement", "first_agree"),
                    "agreement_threshold": _number(_text(form, f"{item_id}.agreement_threshold")) or None,
                    "max_cycles": _number(_text(form, f"{item_id}.max_cycles", str(DEFAULT_CYCLES))),
                    "repeat": _repeat(form, item_id),
                    **{flag: _text(form, f"{item_id}.{flag}") == "true" for flag in FLAGS}}
            (substage["tasks"] if substage is not None else stages[-1]["items"]).append(task)
        else:
            raise WorkflowError("the form is incomplete; reload the page")
    return {"format": FORMAT, "id": workflow_id, "name": _text(form, "name"),
            "description": _text(form, "description"), "roles": roles,
            "agents": agents("workflow.agents") or roles, "stages": stages}


def _lists(data: dict[str, Any]):
    """Every list of items: the stages, each stage's items and each sub-stage's tasks."""

    yield data["stages"]
    for stage in data["stages"]:
        yield stage["items"]
        for item in stage["items"]:
            if item["kind"] == "substage":
                yield item["tasks"]


def _agents_above(data: dict[str, Any], item_id: str) -> list[str]:
    """What a stage or sub-stage that names no agents inherits."""

    parent = next((stage for stage in data["stages"] if any(item["id"] == item_id for item in stage["items"])), data)
    return parent["agents"] or data["agents"]


def _writers(data: dict[str, Any]) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Each item with the earlier tasks that could write its list: those that run once, and on the
    same side of a comparison."""

    def after(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        last = max((place for place, task in enumerate(tasks) if task.get("compare")), default=-1)
        return tasks[last + 1:]

    found, earlier = [], []
    for stage in data["stages"]:
        for item in stage["items"]:
            found.append((item, list(earlier)))
            inside = item["tasks"] if item["kind"] == "substage" else []
            for place, task in enumerate(inside):
                found.append((task, [other for other in after([*earlier, *inside[:place]]) if not other.get("repeat")]))
            if not item.get("repeat"):
                earlier = [task for task in after([*earlier, *(inside or [item])]) if not task.get("repeat")]
    return found


def edit(data: dict[str, Any], operation: str) -> None:
    """Apply one button of the editor to a draft. A list whose writer was removed or moved behind
    it becomes the user's to write."""

    _edit(data, operation)
    for item, writers in _writers(data):
        repeat = item.get("repeat")
        if repeat and repeat["source"] not in {task["id"] for task in writers}:
            repeat["source"] = ""


def _edit(data: dict[str, Any], operation: str) -> None:
    action, _, item_id = operation.partition(":")
    if action == "refresh":  # a changed mode or role list: only draw the page again
        return
    if action == "add-stage":
        data["stages"].append(new_stage(data["agents"]))
        return
    for siblings in _lists(data):
        for index, item in enumerate(siblings):
            if item["id"] != item_id:
                continue
            children = item.get("items", item.get("tasks"))
            if action == "remove":
                del siblings[index]
            elif action == "up" and index > 0:
                siblings[index - 1:index + 1] = [item, siblings[index - 1]]
            elif action == "down" and index + 1 < len(siblings):
                siblings[index:index + 2] = [siblings[index + 1], item]
            elif action == "add-task" and children is not None:
                children.append(new_task(item["agents"] or _agents_above(data, item_id)))
            elif action == "add-substage" and "items" in item:
                children.append({"kind": "substage", "id": new_item_id(), "name": "New sub-stage",
                                 "approval": False, "agents": None, "repeat": None,
                                 "tasks": [new_task(item["agents"] or data["agents"])]})
            return
    raise WorkflowError("that item is no longer in the workflow; reload the page")


def editor_view(data: dict[str, Any]) -> dict[str, Any]:
    """The draft with what each level inherits, for the page (D5)."""

    def level(item: dict[str, Any], inherited: list[str], source: str, own: str) -> tuple[list[str], str]:
        item["inherited"], item["inherited_from"] = inherited, source
        return (item["agents"], own) if item["agents"] else (inherited, source)

    for item, writers in _writers(data):
        item["writers"] = writers
    for stage in data["stages"]:
        team, source = level(stage, data["agents"], "workflow", "stage")
        for item in stage["items"]:
            if item["kind"] == "substage":
                inner, inner_source = level(item, team, source, "sub-stage")
                for task in item["tasks"]:
                    level(task, inner, inner_source, "task")
            else:
                level(item, team, source, "task")
    return {"draft": data, "max_items": MAX_ITEMS,
            "role_rows": [*data["roles"], *([""] if len(data["roles"]) < MAX_ROLES else [])]}


def library_context(home: Path, typed_pools: dict[str, str] | None = None) -> dict[str, Any]:
    saved, broken = WorkflowLibrary(home).saved()
    total, project = read_workflow_pools(home)
    return {
        "built_in_workflows": [_summary(item) for item in built_in_workflows()],
        "saved_workflows": [_summary(item) for item in saved],
        "broken_workflows": broken,
        "workflow_pools": typed_pools or {"global": total, "project": project},
        "workflow_pool_max": WORKFLOW_POOL_MAX,
    }


def _summary(workflow: Workflow) -> dict[str, Any]:
    return {"id": workflow.id, "name": workflow.name, "description": workflow.description,
            "roles": workflow.roles, "stages": [stage.name for stage in workflow.stages],
            "task_count": len(plan(workflow))}
