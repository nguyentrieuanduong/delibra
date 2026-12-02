from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.convert_store import ConversionStore
from app.download_store import DownloadStore
from app.models import AutoRoundDescriptor, ContextObservation, RoundRecord
from app.notes import NoteStore
from app.questions import ProposedQuestion, QuestionStore
from app.storage import ConflictError, ProjectStore, atomic_write_json_recovery_pair
from tests.test_auto_storage import auto_project_store, create_numeric_auto_run, legacy_round_record
from tests.test_storage import session_config


def write_legacy_run(store: ProjectStore, number: int, kind: str) -> str:
    manifest = store._load_manifest()
    manifest.pop("build_runs_removed", None)
    atomic_write_json_recovery_pair(store.manifest_path, manifest)
    run_id = f"{number:032x}"
    record = create_numeric_auto_run(store, number=number, auto_id=run_id).to_dict()
    record.update(kind=kind, status="stopped")
    atomic_write_json_recovery_pair(store.auto_runs_root / str(number) / "config.json", record)
    return run_id


def test_remove_build_runs_deletes_only_owned_data_and_reserves_numbers(tmp_path: Path) -> None:
    store = auto_project_store(tmp_path)
    write_legacy_run(store, 1, "discussion")
    run_id = write_legacy_run(store, 2, "build")
    session = store.create_session(session_config("c" * 32, "Alpha"))
    for n in (1, 2):
        row = RoundRecord.from_dict(dict(legacy_round_record(), n=n))
        if n == 2:
            row.auto = AutoRoundDescriptor(run_id, "discussion", 1, 0, "auto-context.md", "a" * 64)
        session.rounds.append(row)
        inputs = store.workspace_dir(session.id) / "inputs" / f"round-{n:02d}"
        inputs.mkdir(parents=True)
        (inputs / "source.md").write_text("copy")
        for suffix in ("md", "prompt.md", "partial.md"):
            (store.rounds_dir(session.id) / f"round-{n:02d}.{suffix}").write_text("body")
    session.context_observation = ContextObservation(None, None, "claude_final_assistant", None, 2, "2026-01-01T00:00:00Z")
    store.save_session(session)
    questions = QuestionStore(store.root, 96 * 1024)
    notes = NoteStore(store.root)
    downloads = DownloadStore(store.root)
    conversions = ConversionStore(store.root)
    for n in (1, 2):
        questions.add([ProposedQuestion(f"question {n}", "", False)], asked_by=session.id,
                      asked_by_name="Alpha", auto_run=n, cycle=1, round_n=n)
        notes.add(f"note {n}", auto_run=n)
        download = downloads.add("https://example.com/a", purpose="reference", flags=[], filename=None,
                      folder="downloads", auto_run=n, cycle=1, round_n=n, agent=session.id, agent_name="Alpha")
        downloads.update(download.id, state="downloaded")
        conversion = conversions.add("downloads/a.pdf", request="a.json", auto_run=n, round_n=n, agent=session.id)
        conversions.update(conversion.id, state="converted")
    artifact = store.project_path / "downloads" / "a.pdf"
    artifact.parent.mkdir()
    artifact.write_bytes(b"preserve")
    result = store.remove_build_runs()
    assert (result.removed, result.unresolved) == (1, [])
    assert [r.number for r in store.list_auto_runs()] == [1]
    assert store.reserve_auto_run_number() == 3
    assert store.allocate_round(session.id) == 3
    assert [r.n for r in store.load_session(session.id).rounds] == [1]
    assert store.load_session(session.id).context_observation is None
    assert {p.name for p in store.rounds_dir(session.id).iterdir()} == {
        "round-01.md", "round-01.prompt.md", "round-01.partial.md",
    }
    assert [p.name for p in (store.workspace_dir(session.id) / "inputs").iterdir()] == ["round-01"]
    assert [q.auto_run for q in questions.load().questions] == [1]
    assert [note.auto_run for note in notes.load().notes] == [1]
    assert [r.auto_run for r in downloads.load().requests] == [1]
    assert [r.auto_run for r in conversions.load()] == [1]
    assert artifact.read_bytes() == b"preserve"
    assert store._load_manifest()["build_runs_removed"] is True
    assert store.remove_build_runs().removed == 0


def test_remove_build_runs_retries_unreadable_directory(tmp_path: Path) -> None:
    store = auto_project_store(tmp_path)
    write_legacy_run(store, 1, "build")
    write_legacy_run(store, 2, "build")
    broken = store.auto_runs_root / "2" / "config.json"
    good = broken.read_bytes()
    broken.write_text("{")
    broken.with_suffix(".json.bak").unlink()
    result = store.remove_build_runs()
    assert (result.removed, result.unresolved) == (1, ["2"])
    assert not store._load_manifest().get("build_runs_removed")
    broken.write_bytes(good)
    assert store.remove_build_runs().removed == 1
    assert store.reserve_auto_run_number() == 3


def test_remove_build_runs_blocks_active_run(tmp_path: Path) -> None:
    store = auto_project_store(tmp_path)
    run_id = write_legacy_run(store, 1, "build")
    manifest = store._load_manifest()
    manifest["active_auto_run_id"] = run_id
    atomic_write_json_recovery_pair(store.manifest_path, manifest)
    with pytest.raises(ConflictError):
        store.remove_build_runs()
    assert (store.auto_runs_root / "1").is_dir()
    assert store.remove_build_runs(reconcile_interrupted=True).removed == 1
    assert store.active_auto_run_id() is None


def test_remove_build_runs_keeps_mismatched_round_owner(tmp_path: Path) -> None:
    store = auto_project_store(tmp_path)
    write_legacy_run(store, 1, "build")
    session = store.create_session(session_config("b" * 32, "Alpha"))
    session.rounds.append(RoundRecord.from_dict(legacy_round_record()))
    store.save_session(session)
    path = store.auto_runs_root / "1" / "config.json"
    data = json.loads(path.read_bytes())
    data["discussion"] = [dict(phase="discussion", session_id=session.id, cycle=1,
                               position=0, round_n=1, output_sha256="a" * 64)]
    atomic_write_json_recovery_pair(path, data)
    assert store.remove_build_runs().unresolved == ["1"]
    assert [r.n for r in store.load_session(session.id).rounds] == [1]
    assert path.exists()


def test_leftover_build_is_hidden_from_listings_and_cannot_resume(tmp_path: Path) -> None:
    from app.storage import NotFoundError

    store = auto_project_store(tmp_path)
    write_legacy_run(store, 1, "discussion")
    run_id = write_legacy_run(store, 2, "build")
    assert [r.number for r in store.list_auto_runs()] == [1]
    assert [r.number for r in store.auto_migration_status().readable_records] == [1]
    with pytest.raises(NotFoundError, match="removed"):
        store.load_auto_run_reference("2")
    with pytest.raises(NotFoundError):
        store.load_auto_run(run_id)


@pytest.mark.parametrize("book", ["questions", "notes"])
@pytest.mark.parametrize("suffix", ["", ".bak"])
def test_removal_preserves_run_if_history_is_not_owned(tmp_path, book, suffix):
    store = auto_project_store(tmp_path)
    write_legacy_run(store, 1, "build")
    path = store.root / f"{book}-history.json"
    book_data = (QuestionStore(store.root, 1024) if book == "questions" else NoteStore(store.root)).load().to_dict()
    atomic_write_json_recovery_pair(path, book_data)
    linked = path.with_name(path.name + suffix)
    linked.unlink()
    linked.symlink_to(tmp_path / "missing-history")
    before = (store.auto_runs_root / "1" / "config.json").read_bytes()
    assert store.remove_build_runs().unresolved == ["1"]
    assert linked.is_symlink()
    assert (store.auto_runs_root / "1" / "config.json").read_bytes() == before


def test_removal_recovers_a_missing_primary_history(tmp_path):
    store = auto_project_store(tmp_path)
    write_legacy_run(store, 1, "build")
    notes = NoteStore(store.root)
    notes.add("survivor", auto_run=2)
    path = notes.history_path
    path.rename(path.with_suffix(".json.bak"))
    assert store.remove_build_runs().removed == 1
    assert [note.text for note in notes.load().notes] == ["survivor"]


def test_removal_keeps_a_number_claimed_by_an_unreadable_directory(tmp_path):
    store = auto_project_store(tmp_path)
    run_id = write_legacy_run(store, 9, "build")
    canonical = store.auto_runs_root / "9"
    canonical.rename(store.auto_runs_root / run_id)
    canonical.mkdir()
    notes = NoteStore(store.root)
    notes.add("ambiguous", auto_run=9)
    assert set(store.remove_build_runs().unresolved) == {"9", run_id}
    assert [note.text for note in notes.load().notes] == ["ambiguous"]


def test_removal_reserves_legacy_number_without_an_index(tmp_path):
    store = auto_project_store(tmp_path)
    run_id = write_legacy_run(store, 29, "build")
    (store.auto_runs_root / "29").rename(store.auto_runs_root / run_id)
    store.auto_index_path.unlink(missing_ok=True)
    store.auto_index_path.with_suffix(".json.bak").unlink(missing_ok=True)
    assert store.remove_build_runs().removed == 1
    assert store.reserve_auto_run_number() == 30


@pytest.mark.parametrize("reserved", [False, True])
def test_retired_active_run_requires_explicit_local_stop_and_retry(tmp_path, reserved):
    from fastapi.testclient import TestClient
    from app.storage import RegistryStore
    from tests.test_routes_projects import LAN, LOCAL, project_app

    app, settings = project_app(tmp_path)
    folder = tmp_path / "example"
    folder.mkdir()
    project = RegistryStore(settings.home).register("Example", folder)
    store = ProjectStore(project)
    run_id = write_legacy_run(store, 7, "build")
    config = store.auto_runs_root / "7" / "config.json"
    data = json.loads(config.read_bytes())
    data["status"] = "discussing"
    atomic_write_json_recovery_pair(config, data)
    if reserved:
        atomic_write_json_recovery_pair(store.manifest_path, dict(store._load_manifest(), active_auto_run_id=run_id))
    base = "/projects/Example"
    stop = f"{base}/auto-runs/7/stop"
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        assert config.is_file()
        settings_page = client.get(f"{base}/settings")
        assert "Stop the retired run" in settings_page.text
        assert stop not in settings_page.text
        assert client.post(stop).status_code == 403
        client.post(f"{base}/auto-migration/retry")
        assert json.loads(config.read_bytes())["status"] == "discussing"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        assert stop in client.get(f"{base}/settings").text
        assert client.post(stop, follow_redirects=False).status_code == 303
        assert json.loads(config.read_bytes())["status"] == "stopped"
        assert client.post(f"{base}/auto-migration/retry", follow_redirects=False).status_code == 303
        assert not config.exists()
        assert store.active_auto_run_id() is None


@pytest.mark.parametrize("kind", ["download", "conversion"])
def test_retry_preserves_busy_transfer_and_uses_transfer_writers_event_loop(tmp_path, monkeypatch, kind):
    import asyncio
    import threading
    from fastapi.testclient import TestClient
    from app.storage import RegistryStore
    from tests.test_routes_projects import LOCAL, project_app

    app, settings = project_app(tmp_path)
    folder = tmp_path / "fixture"
    folder.mkdir()
    store = ProjectStore(RegistryStore(settings.home).register("Example", folder))
    transfers = DownloadStore(store.root)
    conversions = ConversionStore(store.root)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        write_legacy_run(store, 3, "build")
        owner = "a" * 32
        def download(number):
            return transfers.add("https://example.com/file", purpose="fixture", filename=None, flags=[],
                                 auto_run=number, cycle=1, round_n=1, agent=owner, agent_name="Agent", folder="downloads")
        survivor = download(2)
        retained = conversions.add("downloads/retained", request="kept", auto_run=2, round_n=1, agent=owner)
        busy = download(3) if kind == "download" else conversions.add(
            "downloads/fixture", request="fixture", auto_run=3, round_n=1, agent=owner,
        )
        retry = "/projects/Example/auto-migration/retry"
        assert client.post(retry, follow_redirects=False).status_code == 303
        assert (store.auto_runs_root / "3").is_dir()
        if kind == "download":
            transfers.update(busy.id, state="downloaded")
        else:
            conversions.update(busy.id, state="converted")
        loop = client.portal.call(asyncio.get_running_loop)
        loop_thread = client.portal.call(threading.get_ident)
        completed = threading.Event()
        def finish_transfers():
            transfers.update(survivor.id, state="downloaded")
            conversions.update(retained.id, state="converted")
            completed.set()

        # Schedule ordinary completion writes after pruning has loaded the
        # retained records and before its save. On the loop they run next.
        original_save = DownloadStore._save if kind == "download" else ConversionStore._save
        def save_during_completion(self, *args):
            monkeypatch.setattr(type(self), "_save", original_save)
            loop.call_soon_threadsafe(finish_transfers)
            if threading.get_ident() != loop_thread:
                assert completed.wait(2)
            return original_save(self, *args)

        chosen = DownloadStore if kind == "download" else ConversionStore
        monkeypatch.setattr(chosen, "_save", save_during_completion)
        assert client.post(retry, follow_redirects=False).status_code == 303
        assert completed.wait(2)
        assert not (store.auto_runs_root / "3").exists()
        assert transfers.get(survivor.id).state == "downloaded"
        assert [(r.id, r.state) for r in conversions.load()] == [(retained.id, "converted")]


def test_unreadable_uuid_directory_reserves_its_owned_rounds(tmp_path):
    store = auto_project_store(tmp_path)
    run_id = write_legacy_run(store, 6, "build")
    (store.auto_runs_root / run_id).mkdir()
    session = store.create_session(session_config("b" * 32, "Alpha"))
    row = RoundRecord.from_dict(legacy_round_record())
    row.auto = AutoRoundDescriptor(run_id, "discussion", 1, 0, "auto-context.md", "a" * 64)
    session.rounds.append(row)
    store.save_session(session)
    assert set(store.remove_build_runs().unresolved) == {run_id, "6"}
    assert [r.n for r in store.load_session(session.id).rounds] == [row.n]


def test_malformed_legacy_id_cannot_release_its_claimed_number(tmp_path):
    store = auto_project_store(tmp_path)
    write_legacy_run(store, 4, "build")
    other = store.auto_runs_root / ("b" * 32)
    other.mkdir()
    data = json.loads((store.auto_runs_root / "4" / "config.json").read_bytes())
    atomic_write_json_recovery_pair(other / "config.json", dict(data, id=None))
    notes = NoteStore(store.root)
    notes.add("keep", auto_run=4)
    assert set(store.remove_build_runs().unresolved) == {other.name, "4"}
    assert [note.text for note in notes.load().notes] == ["keep"]


def test_startup_preserves_a_legacy_discussion_next_to_a_numbered_build(tmp_path):
    from fastapi.testclient import TestClient
    from app.storage import RegistryStore
    from tests.test_auto_storage import create_legacy_auto_run
    from tests.test_routes_projects import LOCAL, project_app

    app, settings = project_app(tmp_path)
    folder = tmp_path / "fixture"
    folder.mkdir()
    store = ProjectStore(RegistryStore(settings.home).register("Example", folder))
    write_legacy_run(store, 1, "build")
    discussion = create_legacy_auto_run(store, auto_id="d" * 32)
    with TestClient(app, base_url="http://localhost", client=LOCAL):
        assert store._load_manifest().get("build_runs_removed") is True
        assert store.load_auto_run(discussion.id).number == 2
        assert store.reserve_auto_run_number() == 3


def test_startup_keeps_the_original_index_if_its_recovery_path_is_unsafe(tmp_path):
    from fastapi.testclient import TestClient
    from app.storage import RegistryStore
    from tests.test_routes_projects import LOCAL, project_app

    app, settings = project_app(tmp_path)
    folder = tmp_path / "fixture"
    folder.mkdir()
    store = ProjectStore(RegistryStore(settings.home).register("Example", folder))
    write_legacy_run(store, 1, "build")
    atomic_write_json_recovery_pair(store.auto_index_path, {"format": "delibra-auto-index/1", "runs": {}, "next_number": 40})
    backup = store.auto_index_path.with_suffix(".json.bak")
    backup.unlink()
    backup.symlink_to(tmp_path / "missing-index")
    before = store.auto_index_path.read_bytes()
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        assert (store.auto_runs_root / "1").is_dir()
        assert backup.is_symlink()
        assert store.auto_index_path.read_bytes() == before
        assert "Retry Auto migration" in client.get("/projects/Example/settings").text
        backup.unlink()
        client.post("/projects/Example/auto-migration/retry")
        assert store.reserve_auto_run_number() == 40


@pytest.mark.parametrize("filename", ["config.json", "config.json.bak"])
def test_auto_listing_survives_metadata_rotation_at_open(tmp_path, monkeypatch, filename):
    from app.storage import atomic_write_json

    store = auto_project_store(tmp_path)
    run_id = write_legacy_run(store, 1, "discussion")
    config = store.auto_runs_root / "1" / "config.json"
    record = json.loads(config.read_bytes())
    original_open = os.open
    rotated = False

    def open_during_save(path, flags, *args, **kwargs):
        nonlocal rotated
        if path == filename and kwargs.get("dir_fd") is not None and not rotated:
            rotated = True
            atomic_write_json(config, record)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_during_save)
    assert [run.id for run in store.list_auto_runs()] == [run_id]
    assert rotated


def test_removal_keeps_histories_claimed_by_an_indexed_unreadable_uuid(tmp_path):
    store = auto_project_store(tmp_path)
    run_id = write_legacy_run(store, 9, "build")
    indexed = "b" * 32
    (store.auto_runs_root / indexed).mkdir()
    write_legacy_run(store, 10, "build")
    index = {"format": "delibra-auto-index/1", "next_number": 12, "runs": {indexed: 9}}
    atomic_write_json_recovery_pair(store.auto_index_path, index)
    notes = NoteStore(store.root)
    notes.add("must survive", auto_run=9)
    result = store.remove_build_runs()
    assert result.removed == 1
    assert set(result.unresolved) == {"9", indexed}
    assert json.loads((store.auto_runs_root / "9" / "config.json").read_bytes())["id"] == run_id
    assert [note.text for note in notes.load().notes] == ["must survive"]
    assert store._load_auto_index() == index


def test_unresolved_uuid_builds_reserve_numbers_even_without_a_deletion(tmp_path):
    store = auto_project_store(tmp_path)
    for number in (1, 2):
        run_id = write_legacy_run(store, number, "build")
        path = (store.auto_runs_root / str(number))
        path.rename(store.auto_runs_root / run_id)
        config = store.auto_runs_root / run_id / "config.json"
        atomic_write_json_recovery_pair(config, dict(json.loads(config.read_bytes()), number=1))
    assert len(store.remove_build_runs().unresolved) == 2
    assert store.reserve_auto_run_number() == 2


def test_reserved_ambiguous_builds_keep_settings_issues_and_reservation(tmp_path):
    from fastapi.testclient import TestClient
    from app.storage import RegistryStore
    from tests.test_routes_projects import LOCAL, project_app

    app, settings = project_app(tmp_path)
    folder = tmp_path / "fixture"
    folder.mkdir()
    store = ProjectStore(RegistryStore(settings.home).register("Example", folder))
    run_id = write_legacy_run(store, 1, "build")
    (store.auto_runs_root / run_id).mkdir()
    config = json.loads((store.auto_runs_root / "1" / "config.json").read_bytes())
    atomic_write_json_recovery_pair(store.auto_runs_root / run_id / "config.json", config)
    atomic_write_json_recovery_pair(store.manifest_path, dict(store._load_manifest(), active_auto_run_id=run_id))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        for _ in range(2):
            assert store.active_auto_run_id() == run_id
            assert {issue.child for issue in store.build_removal_issues()} == {"1", run_id}
            assert not store.retired_runs_to_stop()
            assert "Retry Auto migration" in client.get("/projects/Example/settings").text
            assert client.post("/projects/Example/auto-migration/retry", follow_redirects=False).status_code == 303


def test_startup_isolates_generated_invalid_build_statuses(tmp_path):
    from fastapi.testclient import TestClient
    from app.storage import RegistryStore
    from tests.test_routes_projects import LOCAL, project_app

    app, settings = project_app(tmp_path)
    registry = RegistryStore(settings.home)
    folder = tmp_path / "fixture"
    folder.mkdir()
    store = ProjectStore(registry.register("Example", folder))
    directory_names = set()
    for number, value in enumerate(({}, [False], None, True, 7, 0.5, "unknown", "missing"), 1):
        write_legacy_run(store, number, "build")
        config = store.auto_runs_root / str(number) / "config.json"
        data = dict(json.loads(config.read_bytes()), status=value)
        if value == "missing":
            del data["status"]
        atomic_write_json_recovery_pair(config, data)
        directory_names.add(str(number))
    write_legacy_run(store, 11, "build")
    write_legacy_run(store, 12, "discussion")
    neighbor = tmp_path / "neighbor"
    neighbor.mkdir()
    other = ProjectStore(registry.register("Neighbor", neighbor))
    write_legacy_run(other, 1, "build")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        assert client.get("/projects/Example/settings").status_code == 200
        assert {issue.child for issue in store.build_removal_issues()} == directory_names
        assert not (store.auto_runs_root / "11").exists()
        assert [r.number for r in store.list_auto_runs()] == [12]
        assert other._load_manifest()["build_runs_removed"] is True


def test_stop_preserves_retired_run_with_changed_status_shape(tmp_path):
    from app.remove_build_runs import stop_retired_run

    store = auto_project_store(tmp_path)
    run_id = write_legacy_run(store, 1, "build")
    config = store.auto_runs_root / "1" / "config.json"
    data = json.loads(config.read_bytes())
    atomic_write_json_recovery_pair(config, dict(data, status="discussing"))
    store.remove_build_runs(reconcile_interrupted=True)
    for invalid in ([], {}):
        atomic_write_json_recovery_pair(config, dict(data, status=invalid))
        with pytest.raises(ConflictError):
            stop_retired_run(store, run_id)
        assert json.loads(config.read_bytes())["status"] == invalid


def test_legacy_assignment_honors_indexed_owner_and_dangling_number(tmp_path):
    from tests.test_auto_storage import create_legacy_auto_run

    store = auto_project_store(tmp_path)
    write_legacy_run(store, 1, "build")
    mapped = create_legacy_auto_run(store, auto_id="d" * 32)
    fresh = create_legacy_auto_run(store, auto_id="e" * 32)
    index = {"format": "delibra-auto-index/1", "next_number": 2, "runs": {mapped.id: 7, "f" * 32: 9}}
    atomic_write_json_recovery_pair(store.auto_index_path, index)
    notes = NoteStore(store.root)
    notes.add("reserved", auto_run=9)
    assert store.migrate_auto_run_directories().complete
    assert store.remove_build_runs().removed == 1
    assert store.load_auto_run(mapped.id).number == 7
    assert store.load_auto_run(fresh.id).number == 10
    assert store.reserve_auto_run_number() == 11
    assert [note.auto_run for note in notes.load().notes] == [9]


def test_removal_keeps_a_build_whose_number_the_index_gives_a_missing_uuid(tmp_path):
    store = auto_project_store(tmp_path)
    run_id = write_legacy_run(store, 9, "build")
    owner = "c" * 32
    index = {"format": "delibra-auto-index/1", "next_number": 10, "runs": {owner: 9}}
    atomic_write_json_recovery_pair(store.auto_index_path, index)
    notes = NoteStore(store.root)
    notes.add("belongs to the indexed owner", auto_run=9)
    result = store.remove_build_runs()
    assert result.removed == 0
    assert "9" in result.unresolved
    assert json.loads((store.auto_runs_root / "9" / "config.json").read_bytes())["id"] == run_id
    assert [note.text for note in notes.load().notes] == ["belongs to the indexed owner"]
    assert "build_runs_removed" not in store._load_manifest()


needs_permissions = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")


@needs_permissions
@pytest.mark.parametrize("filename", ["config.json", "config.json.bak"])
def test_an_unreadable_regular_metadata_file_falls_back_to_the_other(tmp_path, filename):

    store = auto_project_store(tmp_path)
    run_id = write_legacy_run(store, 1, "discussion")
    unreadable = store.auto_runs_root / "1" / filename
    os.chmod(unreadable, 0)
    try:
        assert [run.id for run in store.list_auto_runs()] == [run_id]
        assert store.load_auto_run(run_id).number == 1
    finally:
        os.chmod(unreadable, 0o600)


@needs_permissions
def test_an_unreadable_primary_without_a_backup_is_not_treated_as_missing(tmp_path):
    from app.storage import ProjectFileDisplayError, load_owned_json_recover

    path = tmp_path / "meta.json"
    path.write_text("{}")
    os.chmod(path, 0)
    try:
        with pytest.raises(ProjectFileDisplayError):
            load_owned_json_recover(path, tmp_path, missing={"default": True})
    finally:
        os.chmod(path, 0o600)


def test_a_symlinked_or_special_primary_is_still_rejected_despite_a_backup(tmp_path):
    from app.storage import ProjectFileDisplayError, ProjectFileSecurityError, load_owned_json_recover

    (tmp_path / "meta.json.bak").write_text('{"ok": true}')
    (tmp_path / "target.json").write_text('{"ok": false}')
    (tmp_path / "meta.json").symlink_to(tmp_path / "target.json")
    with pytest.raises(ProjectFileSecurityError):
        load_owned_json_recover(tmp_path / "meta.json", tmp_path)
    (tmp_path / "meta.json").unlink()
    os.mkfifo(tmp_path / "meta.json")
    with pytest.raises(ProjectFileDisplayError):
        load_owned_json_recover(tmp_path / "meta.json", tmp_path)


@needs_permissions
def test_removal_keeps_everything_when_the_index_cannot_be_read(tmp_path):
    store = auto_project_store(tmp_path)
    write_legacy_run(store, 9, "build")
    from app.storage import atomic_write_json
    atomic_write_json(store.auto_index_path,
                      {"format": "delibra-auto-index/1", "next_number": 10, "runs": {"c" * 32: 9}})
    store.auto_index_path.with_name(f"{store.auto_index_path.name}.bak").unlink(missing_ok=True)
    notes = NoteStore(store.root)
    notes.add("may belong to the indexed owner", auto_run=9)
    os.chmod(store.auto_index_path, 0)
    try:
        result = store.remove_build_runs()
    finally:
        os.chmod(store.auto_index_path, 0o600)
    assert result.removed == 0
    assert {store.auto_index_path.name, "9"} <= set(result.unresolved)
    assert (store.auto_runs_root / "9" / "config.json").exists()
    assert [note.text for note in notes.load().notes] == ["may belong to the indexed owner"]
    assert "build_runs_removed" not in store._load_manifest()
    assert store._load_auto_index()["runs"] == {"c" * 32: 9}


@needs_permissions
def test_an_unreadable_index_pair_is_an_issue_not_a_rebuild(tmp_path):
    store = auto_project_store(tmp_path)
    write_legacy_run(store, 1, "discussion")
    run_id = f"{1:032x}"
    atomic_write_json_recovery_pair(
        store.auto_index_path, {"format": "delibra-auto-index/1", "next_number": 20, "runs": {run_id: 1}})
    backup = store.auto_index_path.with_name(f"{store.auto_index_path.name}.bak")
    for path in (store.auto_index_path, backup):
        os.chmod(path, 0)
    try:
        status = store.migrate_auto_run_directories()
    finally:
        for path in (store.auto_index_path, backup):
            os.chmod(path, 0o600)
    assert not status.complete
    assert store._load_auto_index()["next_number"] == 20


def test_removal_keeps_everything_when_reading_the_index_fails(tmp_path, monkeypatch):
    import errno
    import app.storage as storage

    store = auto_project_store(tmp_path)
    write_legacy_run(store, 9, "build")
    storage.atomic_write_json(store.auto_index_path,
                              {"format": "delibra-auto-index/1", "next_number": 12, "runs": {"c" * 32: 9}})
    store.auto_index_path.with_name(f"{store.auto_index_path.name}.bak").unlink(missing_ok=True)
    notes = NoteStore(store.root)
    notes.add("may belong to the indexed owner", auto_run=9)
    real_loads = json.loads

    def load(source):
        data = source.read()
        if b"delibra-auto-index" in data:
            raise OSError(errno.EIO, "I/O error")
        return real_loads(data)

    monkeypatch.setattr(storage.json, "load", load)
    result = store.remove_build_runs()
    monkeypatch.undo()
    assert result.removed == 0
    assert store.auto_index_path.name in result.unresolved
    assert store._load_auto_index() == {
        "format": "delibra-auto-index/1", "next_number": 12, "runs": {"c" * 32: 9}}
    assert store.remove_build_runs().removed == 0
    assert (store.auto_runs_root / "9" / "config.json").exists()
    assert [note.text for note in notes.load().notes] == ["may belong to the indexed owner"]
