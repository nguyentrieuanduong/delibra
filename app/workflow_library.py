"""Saved workflows, shared by every project: $DELIBRA_HOME/workflows/<id>.json (R6)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from app.storage import (
    ConflictError, NotFoundError, StorageError, atomic_write_json, ensure_owned_directory, load_owned_json_recover,
)
from app.workflows import BUILT_IN_IDS, ITEM_ID, Workflow, WorkflowError, built_in_workflows, copy_workflow

FOLDER = "workflows"
MAX_WORKFLOWS = 200
FILE_MAX_BYTES = 4 * 1024 * 1024


class WorkflowLibrary:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.root = home / FOLDER

    def _path(self, workflow_id: str) -> Path:
        if ITEM_ID.fullmatch(workflow_id) is None:
            raise NotFoundError("workflow not found")
        return self.root / f"{workflow_id}.json"

    def saved(self) -> tuple[list[Workflow], list[str]]:
        """Saved workflows by name, and the files that could not be read."""

        found: list[Workflow] = []
        broken: list[str] = []
        if self.root.is_dir():
            for path in sorted(self.root.glob("*.json")):
                try:
                    found.append(self._load(path))
                except (StorageError, OSError, ValueError, RecursionError):
                    broken.append(path.name)
        return sorted(found, key=lambda item: (item.name.casefold(), item.id)), broken

    def _load(self, path: Path) -> Workflow:
        if path.stat().st_size > FILE_MAX_BYTES:
            raise StorageError("the workflow file is too large")
        workflow = Workflow.from_dict(load_owned_json_recover(path, self.home))
        if workflow.id != path.stem:
            raise StorageError("the workflow file does not match its id")
        return workflow

    def get(self, workflow_id: str) -> Workflow:
        for workflow in built_in_workflows():
            if workflow.id == workflow_id:
                return workflow
        path = self._path(workflow_id)
        if not path.is_file():
            raise NotFoundError("workflow not found")
        try:
            return self._load(path)
        except (ValueError, RecursionError) as exc:
            raise StorageError(f"This workflow cannot be read: {exc}") from exc

    def save(self, workflow: Workflow) -> None:
        if workflow.id in BUILT_IN_IDS:
            raise ConflictError("A built-in workflow cannot be changed; copy it first")
        path = self._path(workflow.id)
        others = [item for item in [*built_in_workflows(), *self.saved()[0]] if item.id != workflow.id]
        if any(item.name.casefold() == workflow.name.casefold() for item in others):
            raise ConflictError("Another workflow already has this name")
        if not path.exists() and len(others) >= MAX_WORKFLOWS:
            raise ConflictError(f"At most {MAX_WORKFLOWS} workflows can be saved")
        ensure_owned_directory(self.root, self.home)
        atomic_write_json(path, workflow.to_dict())

    def add(self, content: bytes) -> Workflow:
        """Add a workflow from its file, shared or backed up. Nothing saved is ever replaced."""

        try:
            data = json.loads(content)
        except (ValueError, RecursionError) as exc:  # ValueError: also a number of thousands of digits
            raise WorkflowError("this is not a workflow file (JSON)") from exc
        workflow = Workflow.from_dict(data)
        if workflow.id in BUILT_IN_IDS or self._path(workflow.id).exists():
            try:
                same = self.get(workflow.id) == workflow
            except StorageError:
                same = False  # the saved file cannot be read; it stays for the user to repair
            if same:
                raise ConflictError("You already have this workflow, with the same content")
            workflow = copy_workflow(workflow, self.free_name(workflow.name))
        elif any(item.name.casefold() == workflow.name.casefold()
                 for item in [*built_in_workflows(), *self.saved()[0]]):
            workflow = replace(workflow, name=self.free_name(workflow.name))
        self.save(workflow)
        return workflow

    def delete(self, workflow_id: str) -> None:
        if workflow_id in BUILT_IN_IDS:
            raise ConflictError("A built-in workflow cannot be deleted")
        path = self._path(workflow_id)
        if not path.is_file():
            raise NotFoundError("workflow not found")
        path.unlink()
        path.with_name(f"{path.name}.bak").unlink(missing_ok=True)

    def free_name(self, name: str) -> str:
        taken = {item.name.casefold() for item in [*built_in_workflows(), *self.saved()[0]]}
        candidate, number = f"{name[:100]} copy", 2
        while candidate.casefold() in taken:
            candidate, number = f"{name[:100]} copy {number}", number + 1
        return candidate
