"""Restoring an archive that holds workflow runs (WF1 with AR)."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import zipfile

from fastapi.testclient import TestClient
import pytest

from app import restore
from app.models import SessionConfig, WorkflowSession
from app.project_reset import clear_project
from app.storage import ProjectStore, RegistryStore, StorageError
from app.workflow_runs import BoundAgent, TurnRef, WorkflowRunStore
from tests.test_auto import PlannedOutput
from tests.test_restore import rewrite
from tests.test_routes_projects import project_app
from tests.test_workflow_branching import back
from tests.test_workflow_requests import files
from tests.test_workflow_wiring import Site, definition, task

ANN, COPY = "1" * 32, "a" * 32


def fresh(store: ProjectStore) -> ProjectStore:
    return ProjectStore(store.project)


def with_a_paused_run(store: ProjectStore) -> ProjectStore:
    ann = SessionConfig(id=ANN, name="Ann", agent="fake", model="success", effort="low", role_instructions="",
                        cli_session_id=None, status="idle", created_at="2026-12-22T00:00:00Z")
    store.create_session(ann)
    runs = WorkflowRunStore(store)
    run = runs.create("e" * 32, definition(task("a"), task("b")), "Topic",
                      {"Lead": BoundAgent(ANN, "Ann", "fake", "success", "low")}, local=True)
    store.create_session(replace(ann, id=COPY, name="Ann · W1 1", cli_session_id="native", code_execution=True,
                                 workflow=WorkflowSession(run.id, "a", ANN)))
    (store.rounds_dir(COPY) / "round-01.md").write_text("Found it", encoding="utf-8")
    run.status = "paused"
    run.tasks["a"].status = "paused"
    run.tasks["a"].sessions["Lead"] = COPY
    run.tasks["a"].turns.append(TurnRef(COPY, 1, "Lead", "single", "complete"))
    runs.save(run)
    return fresh(store)


@pytest.fixture
def store(tmp_path: Path) -> ProjectStore:
    folder = tmp_path / "project"
    folder.mkdir()
    return with_a_paused_run(ProjectStore(RegistryStore(tmp_path / "home").register("Flow", folder)))


def bring_back(store: ProjectStore, name: str) -> restore.Preview:
    shown = restore.preview(store, name)
    prepared = restore.prepare(store, name, shown.level, shown.token)
    restore.swap(prepared)
    restore.finish(prepared)
    return shown


@pytest.mark.parametrize("level", ["history", "agents", "full"])
def test_a_restored_run_is_readable_history_that_cannot_go_on(store: ProjectStore, level: str) -> None:
    archive = clear_project(store, level, view_limit=1000)
    assert WorkflowRunStore(fresh(store)).list() == ([], [])

    shown = bring_back(fresh(store), archive.name)

    assert (shown.archived.workflows, shown.now.workflows) == (1, 0)
    # Only the agent counts; its copy never runs again, so its code execution is not listed as access.
    assert shown.archived.agents == 1
    assert not any("W1" in line for line in shown.permissions)
    store = fresh(store)
    runs = WorkflowRunStore(store)
    (run,) = runs.list()[0]
    assert (run.number, run.status, run.reason) == (1, "stopped", "Restored from an archive; start a new run to go on")
    assert runs.reply(run.tasks["a"].turns[0]) == "Found it"
    assert [item.name for item in store.list_sessions()] == ["Ann"]
    assert store.load_session(COPY).cli_session_id is None
    assert store.active_workflow_run_id() is None


def test_a_later_run_is_archived_and_its_number_is_not_reused(store: ProjectStore) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    runs = WorkflowRunStore(fresh(store))
    agents = {"Lead": BoundAgent(ANN, "Ann", "fake", "success", "low")}
    later = runs.create("d" * 32, definition(task("a")), "Later", agents, local=True)
    later.status = "done"
    runs.save(later)
    assert later.number == 2

    bring_back(fresh(store), archive.name)

    runs = WorkflowRunStore(fresh(store))
    assert [run.number for run in runs.list()[0]] == [1]
    assert runs.create("c" * 32, definition(task("a")), "New", agents, local=True).number == 3
    (backup,) = (store.root / "archive").glob("*before-restore*.zip")
    assert "workflow-runs/run-2/run.json" in zipfile.ZipFile(backup).namelist()


def test_a_run_that_cannot_be_read_refuses_and_changes_nothing(store: ProjectStore) -> None:
    path = store.root / "workflow-runs" / "run-1" / "run.json"
    path.write_text(path.read_text(encoding="utf-8").replace("delibra-workflow-run/1", "other/9"), encoding="utf-8")
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    shown = restore.preview(store, archive.name)
    with pytest.raises(StorageError, match="workflow run Delibra cannot read"):
        restore.prepare(store, archive.name, shown.level, shown.token)
    assert WorkflowRunStore(fresh(store)).list() == ([], [])


@pytest.mark.parametrize("name", [
    "workflow-runs", "Workflow-Runs/run-1/run.json", "workflow-runs/RUN-1/run.json", "workflow-runs/INDEX.json",
    "workflow-runs/run-7/Run.json",
])
def test_another_spelling_of_a_run_is_refused(store: ProjectStore, name: str) -> None:
    """A drive that ignores case would give the run store what the preview did not count."""

    archive = clear_project(store, "history", view_limit=1000)
    rewrite(archive, lambda entries: entries.append((zipfile.ZipInfo(name), b"{}")))
    with pytest.raises(StorageError, match="does not belong|another spelling"):
        restore.preview(fresh(store), archive.name)


def test_a_run_of_another_project_is_refused(store: ProjectStore) -> None:
    archive = clear_project(store, "history", view_limit=1000)

    def foreign(entries: list) -> None:
        for index, (item, data) in enumerate(entries):
            if item.filename == "workflow-runs/run-1/run.json":
                entries[index] = item, data.replace(store.project.id.encode(), b"f" * 32)

    rewrite(archive, foreign)
    with pytest.raises(StorageError, match="another project"):
        restore.preview(fresh(store), archive.name)


def test_a_recovery_copy_cannot_bring_a_restored_run_back_to_life(store: ProjectStore) -> None:
    runs = WorkflowRunStore(store)
    runs.save(runs.load(1))  # the save before, still paused, becomes the recovery copy
    archive = clear_project(store, "history", view_limit=1000)
    bring_back(fresh(store), archive.name)
    (store.root / "workflow-runs" / "run-1" / "run.json").write_text("{", encoding="utf-8")
    assert WorkflowRunStore(fresh(store)).load(1).status == "stopped"


def test_the_page_restores_a_project_that_has_workflow_runs(tmp_path: Path) -> None:
    app, settings = project_app(tmp_path)
    folder = tmp_path / "flow"
    folder.mkdir()
    store = with_a_paused_run(ProjectStore(RegistryStore(settings.home).register("Flow", folder)))
    archive = clear_project(store, "history", view_limit=1000)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        page = client.get(f"/projects/Flow/reset/archives/{archive.name}")
        assert "Workflow runs" in page.text and "come back as ended" in page.text
        token = restore.preview(fresh(store), archive.name).token
        done = client.post("/projects/Flow/reset/restore",
                           data={"name": archive.name, "level": "history", "token": token})
    assert done.status_code == 200 and "before-restore-history" in done.text
    assert WorkflowRunStore(fresh(store)).load(1).status == "stopped"


def _change_copy(archive: Path, **fields: object) -> None:
    def change(entries: list) -> None:
        for index, (item, data) in enumerate(entries):
            if item.filename.endswith("/config.json") and (config := json.loads(data)).get("id") == COPY:
                entries[index] = item, json.dumps({**config, **fields}).encode()
                return
        raise AssertionError("the archive has no agent copy")

    rewrite(archive, change)


def test_a_restored_copy_holds_no_access(store: ProjectStore) -> None:
    """It never runs again, and a grant that cannot be read would stop the user from removing the
    agent's own."""

    archive = clear_project(store, "history", view_limit=1000)
    _change_copy(archive, code_execution=True, code_grants=["corpus", "../outside"], code_hosts=["not a host"],
                 writable_roots=["../elsewhere"], create_missing_writable_roots=True, web_access=True)

    bring_back(fresh(store), archive.name)

    path = fresh(store).session_dir(COPY) / "config.json"
    for saved in (path, path.with_name("config.json.bak")):
        copy = json.loads(saved.read_text(encoding="utf-8"))
        assert (copy["code_execution"], copy["code_grants"], copy["code_hosts"], copy["writable_roots"],
                copy["create_missing_writable_roots"]) == (False, [], [], [], False)
        assert "web_access" not in copy


def test_a_copy_without_its_run_is_left_out(store: ProjectStore) -> None:
    """A clear that stopped halfway leaves such copies; the next archive must still come back."""

    archive = clear_project(store, "history", view_limit=1000)
    _change_copy(archive, workflow={"run_id": "f" * 32, "task_id": "a", "source_id": ANN})
    bring_back(fresh(store), archive.name)
    assert fresh(store).list_workflow_sessions() == []
    assert [item.name for item in fresh(store).list_sessions()] == ["Ann"]


def test_a_copy_of_an_agent_its_run_does_not_use_is_refused(store: ProjectStore) -> None:
    """Access approved for it would go to that agent."""

    archive = clear_project(store, "history", view_limit=1000)
    _change_copy(archive, workflow={"run_id": "e" * 32, "task_id": "a", "source_id": "2" * 32})
    store = fresh(store)
    shown = restore.preview(store, archive.name)
    with pytest.raises(StorageError, match="another agent"):
        restore.prepare(store, archive.name, shown.level, shown.token)


@pytest.mark.parametrize("change", [
    {"unsent": 5}, {"unsent": "\ud800"}, {"max_cycles": "x"}, {"cycle": None}, {"sessions": {"Lead": 1}},
    {"decisions": 1}, {"turns": [{"session_id": COPY, "round_n": "1", "role": "Lead", "phase": "single", "status": "complete"}]},
])
def test_a_run_record_with_wrong_values_is_unreadable_not_a_server_error(store: ProjectStore, change: dict) -> None:
    path = store.root / "workflow-runs" / "run-1" / "run.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["tasks"]["a"].update(change)
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(StorageError, match="cannot be read"):
        WorkflowRunStore(fresh(store)).load(1)


@pytest.mark.parametrize("change", [
    lambda run: run["agents"].clear(), lambda run: run["tasks"]["a"].update(id="b"),
])
def test_a_run_whose_agents_or_tasks_do_not_fit_is_unreadable(store: ProjectStore, change) -> None:
    path = store.root / "workflow-runs" / "run-1" / "run.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(StorageError, match="cannot be read"):
        WorkflowRunStore(fresh(store)).load(1)


def test_a_clear_that_stops_halfway_leaves_no_run_without_its_record(store: ProjectStore, monkeypatch) -> None:
    """Such a run would keep the next archive from being restored."""

    def dies(path: Path) -> None:
        for record in path.glob("run.json*"):
            record.unlink()
        raise OSError("killed")

    with monkeypatch.context() as patch:
        patch.setattr("app.workflow_runs._remove_owned_entry", dies)
        with pytest.raises(OSError, match="killed"):
            WorkflowRunStore(store).clear()
    assert WorkflowRunStore(fresh(store)).list() == ([], [])
    archive = clear_project(fresh(store), "history", view_limit=1000)
    assert {path.name for path in (store.root / "workflow-runs").iterdir()} == {"index.json", "index.json.bak"}
    bring_back(fresh(store), archive.name)
    assert WorkflowRunStore(fresh(store)).list() == ([], [])


@pytest.mark.parametrize("step", ["save", "contexts", "keep_plan"])
def test_a_run_that_could_not_be_saved_leaves_nothing_behind(store: ProjectStore, monkeypatch, step: str) -> None:
    """Its folder without a record would keep the next archive from being restored."""

    runs = WorkflowRunStore(store)
    old = runs.load(1)

    def full(_self, _run) -> None:
        raise StorageError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(WorkflowRunStore, step, full)
        with pytest.raises(StorageError, match="disk full"):
            runs.create("d" * 32, old.workflow, "Later", old.agents, local=True)
    assert [run.number for run in runs.list()[0]] == [1] and runs.list()[1] == []
    archive = clear_project(fresh(store), "history", view_limit=1000)
    assert bring_back(fresh(store), archive.name).archived.workflows == 1


def test_questions_forms_and_proposals_come_back_as_history(tmp_path: Path) -> None:
    record = {"question": "Q", "options": [{"name": "Buy"}], "recommendation": "BUY IT"}
    change = {"revision": 1, "reason": "A GAP", "changes": [{"action": "remove", "task": "b"}]}
    turn = PlannedOutput("x", outbox=json.dumps({"questions": [
        {"question": "WHICH YEAR?", "assumption": "", "blocking": True}]}),
        shell=files("", decision=record, change=change).shell)
    site = Site(tmp_path, definition(task("a", decision=True), task("b")), [turn])
    with site.client() as client:
        site.start(client)
        site.until(lambda run: run.tasks["a"].status == "paused")
    project = ProjectStore(site.store.project)
    archive = clear_project(project, "history", view_limit=1000)
    names = zipfile.ZipFile(archive).namelist()
    assert "workflow-runs/run-1/questions-history.json" in names

    bring_back(fresh(project), archive.name)

    with site.client() as client:
        page = client.get(f"{site.url}/1").text
        assert "WHICH YEAR?" in page and "BUY IT" in page and "Save answer" not in page
        assert "Approve the change" not in page
        for path, data in (("questions/Q1", {"answer": "2025"}), ("changes/1", {"approve": "true"})):
            assert client.post(f"{site.url}/1/{path}", data=data).status_code == 409
    run = WorkflowRunStore(fresh(project)).load(1)
    assert (run.status, run.tasks["a"].forms[0].content["recommendation"]) == ("stopped", "BUY IT")
    assert run.proposals[0].status == "outdated"


def test_paths_and_earlier_results_come_back_as_history(tmp_path: Path) -> None:
    site = Site(tmp_path, definition(task("a"), task("e", compare=True, approval=True)),
                [PlannedOutput("ONE"), files("x", review=back("a")), PlannedOutput("TWO"), files("y", review=back("a"))])
    with site.client() as client:
        site.start(client)
        site.until(lambda run: run.tasks["e"].status == "approval")
        assert client.post(f"{site.url}/1/tasks/e/follow", data={"shown": "1", "attempt": "1"}).status_code == 204
        site.until(lambda run: run.tasks["e"].status == "approval" and run.tasks["e"].attempt == 2)
        assert client.post(f"{site.url}/1/pause").status_code == 204
        site.until(lambda run: run.status == "paused")
    archive = clear_project(fresh(site.store), "history", view_limit=1000)
    bring_back(fresh(site.store), archive.name)
    runs = WorkflowRunStore(fresh(site.store))
    (run,) = runs.list()[0]
    assert (run.status, run.paths[0].returns) == ("stopped", 1)
    assert [runs.reply(turn) for turn in run.history[0].turns] == ["ONE"]
