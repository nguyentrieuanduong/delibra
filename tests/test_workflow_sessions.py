"""Workflow task sessions and the project's reservation for one running workflow."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.code_execution import agents_have_code_execution
from app.models import SessionConfig, WorkflowSession
from app.storage import ConflictError, ProjectStore, RegistryStore, atomic_write_json

RUN, OTHER = "a" * 32, "b" * 32
AGENT, COPY = "1" * 32, "2" * 32


def session(session_id: str, name: str, **more) -> SessionConfig:
    return SessionConfig(id=session_id, name=name, agent="claude", model="", effort="low", role_instructions="",
                         cli_session_id=None, status="idle", created_at="2026-12-22T00:00:00Z", **more)


@pytest.fixture
def store(tmp_path: Path) -> ProjectStore:
    folder = tmp_path / "project"
    folder.mkdir()
    store = ProjectStore(RegistryStore(tmp_path / "home").register("P", folder))
    store.create_session(session(AGENT, "Ann"))
    store.create_session(session(COPY, "Ann copy", code_execution=True, workflow=WorkflowSession(RUN, "a", AGENT)))
    return store


def test_a_workflow_session_is_no_project_agent_and_an_agents_file_is_unchanged(store: ProjectStore) -> None:
    assert [item.id for item in store.list_sessions()] == [AGENT]
    assert [item.id for item in store.list_workflow_sessions()] == [COPY]
    assert store.load_session(COPY).workflow == WorkflowSession(RUN, "a", AGENT)
    assert "workflow" not in store.load_session(AGENT).to_dict()
    assert agents_have_code_execution(store, [COPY])


def test_one_workflow_reserves_the_project(store: ProjectStore) -> None:
    store.set_active_workflow_run(RUN)
    with pytest.raises(ConflictError, match="pause it first"):
        store.require_auto_inactive()
    with pytest.raises(ConflictError, match="pause it first"):
        store.set_active_workflow_run(OTHER)
    store.require_workflow_owner(RUN)
    with pytest.raises(ConflictError, match="not running"):
        store.require_workflow_owner(OTHER)
    store.clear_active_workflow_run(OTHER)
    assert store.active_workflow_run_id() == RUN
    store.clear_active_workflow_run(RUN)
    store.require_auto_inactive()


def test_copied_code_execution_is_reset_with_the_agents(store: ProjectStore) -> None:
    store.reset_code_execution()
    assert store.load_session(COPY).code_execution is False


def test_agents_can_be_listed_while_one_is_being_created(store: ProjectStore, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def write(path: Path, data: object) -> None:
        seen.append([item.id for item in ProjectStore(store.project).list_all_sessions()])
        atomic_write_json(path, data)

    monkeypatch.setattr("app.storage.atomic_write_json", write)
    store.create_session(session("3" * 32, "Bob"))
    assert seen == [[AGENT, COPY]]
    assert store.load_session("3" * 32).name == "Bob"
    assert sorted(item.name for item in store.sessions_root.iterdir()) == ["Ann", "Ann copy", "Bob"]
