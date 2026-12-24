"""Saved workflows, shared by every project: $DELIBRA_HOME/workflows/<id>.json (R6)."""

from __future__ import annotations

import json
from pathlib import Path

from app.storage import (
    ConflictError, NotFoundError, StorageError, atomic_write_json, ensure_owned_directory, load_owned_json_recover,
)
from app.workflows import BUILT_IN_IDS, ITEM_ID, Workflow, WorkflowError, built_in_workflows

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
                except (StorageError, WorkflowError, OSError, ValueError):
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
        except (WorkflowError, json.JSONDecodeError) as exc:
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
