from __future__ import annotations

import json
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
        downloads.add("https://example.com/a", purpose="reference", flags=[], filename=None,
                      folder="downloads", auto_run=n, cycle=1, round_n=n, agent=session.id, agent_name="Alpha")
        conversions.add("downloads/a.pdf", request="a.json", auto_run=n, round_n=n, agent=session.id)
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
