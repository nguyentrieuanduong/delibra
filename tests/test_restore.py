"""Restoring a Clear-and-reset archive (AR)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import threading
import time
import tracemalloc
import zipfile

import pytest

from app import restore
from app.coding import CodingEnvState, DownloadPolicy
from app.models import RoundRecord, SessionConfig
from app.model_servers import ModelServer
from app.notes import NoteStore, chat_note_store
from app.project_reset import clear_project
from app.questions import ProposedQuestion, QuestionStore
from app.storage import ConflictError, ProjectStore, RegistryStore, StorageError

ALPHA, BETA = "1" * 32, "2" * 32


def agent(store: ProjectStore, sid: str, name: str, **changes) -> None:
    store.create_session(SessionConfig(
        id=sid, name=name, agent=changes.pop("agent", "fake"), model="success", effort="low", role_instructions="",
        cli_session_id="native", status="idle", created_at="2026-07-19T00:00:00Z", **changes))


def rounds(store: ProjectStore, sid: str, *numbers: int) -> None:
    session = store.load_session(sid)
    for n in numbers:
        (store.rounds_dir(sid) / f"round-{n:02d}.md").write_text(f"round {n}", encoding="utf-8")
        session.rounds.append(RoundRecord.from_dict({
            "n": n, "status": "complete", "agent": "fake", "model": "success", "effort": "low", "started_at": "2026-07-19T00:00:00Z",
            "finished_at": "2026-07-19T00:01:00Z", "prompt": "p"}))
    store.save_session(session)


@pytest.fixture
def store(tmp_path: Path) -> ProjectStore:
    folder = tmp_path / "project"
    folder.mkdir()
    store = ProjectStore(RegistryStore(tmp_path / "home").register("Restore", folder))
    agent(store, ALPHA, "Alpha")
    rounds(store, ALPHA, 1, 2, 3)
    (store.workspace_dir(ALPHA) / "result.txt").write_text("kept", encoding="utf-8")
    ask(store, "Old?")
    NoteStore(store.root).add("Old note", auto_run=1)
    chat_note_store(store, ALPHA).add("Chat note", name="Alpha")
    return store


def ask(store: ProjectStore, text: str) -> None:
    QuestionStore(store.root, 1000).add([ProposedQuestion(text, "", False)], asked_by=ALPHA, asked_by_name="Alpha",
                                        auto_run=1, cycle=1, round_n=1)


def fresh(store: ProjectStore) -> ProjectStore:
    return ProjectStore(store.project)


def run(store: ProjectStore, name: str, level: str | None = None) -> restore.Prepared:
    shown = restore.preview(store, name, level)
    prepared = restore.prepare(store, name, shown.level, shown.token)
    restore.swap(prepared)
    restore.finish(prepared)
    return prepared


def snapshot(store: ProjectStore) -> dict:
    store = fresh(store)
    return {
        "questions": [q.question for q in QuestionStore(store.root, 1000).load().questions],
        "notes": [n.text for n in NoteStore(store.root).load().notes],
        "agents": {s.name: (s.id, s.agent, s.effort, [r.n for r in s.rounds],
                            [n.text for n in chat_note_store(store, s.id).load().notes],
                            sorted(p.name for p in store.rounds_dir(s.id).iterdir()),
                            (store.workspace_dir(s.id) / "result.txt").exists())
                   for s in store.list_sessions()},
        "downloads": store.coding_policy().downloads.enabled,
    }


@pytest.mark.parametrize("level", ["history", "agents", "full"])
def test_reset_then_restore_gives_everything_back(store: ProjectStore, level: str) -> None:
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True)
    store.replace_coding_policy(policy)
    before = snapshot(store)
    archive = clear_project(store, level, view_limit=1000)
    assert snapshot(store) != before
    run(fresh(store), archive.name)
    assert snapshot(store) == before
    assert fresh(store).load_session(ALPHA).cli_session_id is None
    assert not (store.root / ".restore").exists()


def test_undo_of_a_history_restore_removes_the_agents_it_added(store: ProjectStore) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    store.delete_session(ALPHA)
    agent(store, BETA, "Beta")
    rounds(store, BETA, 1)
    before = snapshot(store)
    shown = restore.preview(store, archive.name)
    assert (shown.added, shown.removed, shown.backup_level) == (["Alpha"], ["Beta"], "agents")
    backup = run(store, archive.name).backup
    between = snapshot(store)
    assert set(between["agents"]) == {"Alpha", "Beta"} and between["agents"]["Beta"][3] == []
    assert "-before-restore-agents-" in backup.name
    run(fresh(store), backup.name)
    assert snapshot(store) == before


def test_history_keeps_current_settings_and_numbers_go_on(store: ProjectStore) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    session = store.load_session(ALPHA)
    session.effort = "high"
    store.save_session(session)
    rounds(store, ALPHA, 4, 8)
    ask(store, "Newer?")
    revision = NoteStore(store.root).load().revision
    run(store, archive.name)
    store = fresh(store)
    session = store.load_session(ALPHA)
    assert session.effort == "high" and [r.n for r in session.rounds] == [1, 2, 3]
    assert session.context_baseline_round == 0  # rounds 1-3 are sent again
    assert store.allocate_round(ALPHA) == 9
    assert QuestionStore(store.root, 1000).load().next_id == 3
    assert NoteStore(store.root).load().revision > revision
    config = store.session_dir(ALPHA) / "config.json"
    config.write_text("broken", encoding="utf-8")  # the recovery copy is the restored one too
    assert fresh(store).allocate_round(ALPHA) == 9


def test_a_changed_provider_or_reused_name_needs_the_agents_level(store: ProjectStore) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    store.delete_session(ALPHA)
    agent(store, BETA, "Alpha", agent="codex")
    shown = restore.preview(store, archive.name)
    assert shown.conflicts == ("Another agent is now named Alpha (codex)",)
    before = snapshot(store)
    with pytest.raises(ConflictError, match="now named Alpha"):
        restore.prepare(store, archive.name, "history", shown.token)
    assert snapshot(store) == before
    run(store, archive.name, "agents")
    assert snapshot(store)["agents"]["Alpha"][0] == ALPHA


def test_a_history_restore_keeps_a_pi_agent_on_its_model_server(store: ProjectStore) -> None:
    home, away = (ModelServer(f"server-{letter * 32}", name, f"http://127.0.0.1:{port}/v1", "m")
                  for letter, name, port in (("a", "Home", 1), ("b", "Away", 2)))
    servers = {home.id: home, away.id: away}

    def use(server: ModelServer, url: str) -> None:
        session = store.load_session(ALPHA)
        session.agent, session.server, session.server_url = "pi", server.id, url
        store.save_session(session)

    use(home, "http://127.0.0.1:9/v1")
    archive = clear_project(store, "history", view_limit=1000)
    use(away, "")
    shown = restore.preview(store, archive.name, servers=servers)
    said = "Alpha used pi on Home (http://127.0.0.1:9/v1) in the archive and uses pi on Away (http://127.0.0.1:2/v1) now"
    assert shown.conflicts == (said,)
    with pytest.raises(ConflictError, match="uses pi on Away"):
        restore.prepare(store, archive.name, "history", shown.token, servers=servers)
    whole = restore.preview(store, archive.name, "agents", servers=servers)
    assert whole.changed == ["Alpha (pi on Away (http://127.0.0.1:2/v1)) becomes Alpha (pi on Home (http://127.0.0.1:9/v1))"]
    assert "Alpha: sends its work to http://127.0.0.1:9/v1" in whole.permissions
    use(home, "http://127.0.0.1:1/v1")
    run(store, archive.name, "history")
    # The restored chat went to that address; a turn compares it with the server's present one.
    assert store.load_session(ALPHA).server_url == "http://127.0.0.1:9/v1"


def test_web_access_is_a_setting_that_history_keeps_and_a_full_restore_names(store: ProjectStore) -> None:
    def switch(on: bool) -> None:
        session = store.load_session(ALPHA)
        session.agent, session.web_access = "pi", on
        store.save_session(session)

    switch(True)
    archive = clear_project(store, "history", view_limit=1000)
    switch(False)
    assert "Alpha: web access on" in restore.preview(store, archive.name, "agents").permissions
    run(store, archive.name, "history")
    assert store.load_session(ALPHA).web_access is False


def test_undo_after_an_agent_known_only_by_its_recovery_copy(store: ProjectStore) -> None:
    session = store.load_session(ALPHA)
    session.code_execution = True
    store.save_session(session, grants=True)
    store.save_session(store.load_session(ALPHA))  # the recovery copy now holds the permission too
    archive = clear_project(store, "history", view_limit=1000)
    rewrite(archive, lambda entries: [e for e in entries if e[0].filename != "sessions/Alpha/config.json"])
    store = fresh(store)
    store.delete_session(ALPHA)
    agent(store, BETA, "Beta")
    before = snapshot(store)
    shown = restore.preview(store, archive.name)
    assert (shown.added, shown.backup_level) == (["Alpha"], "agents")
    assert "Alpha: code execution on" in shown.permissions
    backup = run(store, archive.name).backup
    run(fresh(store), backup.name)
    assert snapshot(store) == before and set(before["agents"]) == {"Beta"}


def test_current_data_that_could_not_be_restored_again_is_refused(store: ProjectStore, monkeypatch) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    record = store.rounds_dir(ALPHA) / "context.json"
    record.write_text('"' + "x" * 6998 + '"', encoding="utf-8")
    monkeypatch.setattr(restore, "RECORD_MAX_BYTES", 7000)
    shown = restore.preview(store, archive.name)
    at_the_limit = restore.prepare(store, archive.name, shown.level, shown.token)
    at_the_limit.backup.unlink()
    restore.recover(store.root)
    record.write_text('"' + "x" * 6999 + '"', encoding="utf-8")
    before, archives = snapshot(store), restore.list_archives(store.root)
    shown = restore.preview(store, archive.name)
    with pytest.raises(StorageError, match="could not be restored from its own archive"):
        restore.prepare(store, archive.name, shown.level, shown.token)
    assert snapshot(store) == before and restore.list_archives(store.root) == archives
    assert not (store.root / ".restore").exists()


@pytest.mark.parametrize("broken", ["run", "chat notes"])
def test_a_record_only_the_undo_would_refuse_stops_the_restore(tmp_path: Path, broken: str) -> None:
    """The index and the JSON are fine, so only the stores' own checks find it (AR-6)."""

    from tests.test_auto_storage import auto_project_store
    from tests.test_remove_build_runs import write_legacy_run

    store = auto_project_store(tmp_path)
    archive = clear_project(store, "agents", view_limit=1000)
    store = fresh(store)
    agent(store, BETA, "Beta")
    write_legacy_run(store, 1, "discussion")
    store.remove_build_runs()
    assert store.auto_index_path.exists()
    if broken == "run":
        for path in (store.auto_runs_root / "1").glob("config.json*"):
            path.write_text(json.dumps(json.loads(path.read_text()) | {"agreement_policy": "unknown"}))
    else:
        notes = chat_note_store(store, BETA)
        notes.add("Note", name="Beta")
        for path in notes.store.history_path.parent.glob(f"{notes.store.history_path.name}*"):
            path.write_text(json.dumps(json.loads(path.read_text()) | {"next_id": 1}))
    before = tree(store.root)
    if broken == "run":
        shown = restore.preview(store, archive.name)
        with pytest.raises(StorageError, match="could not be restored from its own archive.*Clear and reset"):
            restore.prepare(store, archive.name, shown.level, shown.token)
    else:  # the preview counts these
        with pytest.raises(StorageError, match="chat notes of Beta cannot be read.*Clear and reset"):
            restore.preview(store, archive.name)
    assert tree(store.root) == before
    if broken == "run":  # without the list of runs it is found earlier, and says the same
        for path in store.auto_runs_root.glob(".index.json*"):
            path.unlink()
        with pytest.raises(StorageError, match="Auto runs cannot be read.*Clear and reset"):
            restore.preview(fresh(store), archive.name)
    clear_project(fresh(store), "agents", view_limit=1000)  # what the message says helps
    run(fresh(store), archive.name)


def test_a_level_that_contradicts_the_file_name_is_refused(store: ProjectStore) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    renamed = archive.rename(archive.with_name(archive.name.replace("-history-", "-agents-")))
    with pytest.raises(StorageError, match="disagree about its level"):
        restore.preview(fresh(store), renamed.name)


def test_archived_settings_meet_todays_environment(store: ProjectStore) -> None:
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, folder="papers", approval="automatic", model_check=True,
                                      page_capture=False)
    store.replace_coding_policy(policy)
    archive = clear_project(store, "full", view_limit=1000)
    store = fresh(store)
    assert "Project: downloads on, saved in papers, approval automatic, model check" in (
        restore.preview(store, archive.name).permissions)
    policy = store.coding_policy()
    policy.env = CodingEnvState(status="ready", dir="papers/env")
    store.replace_coding_policy(policy)
    shown, before = restore.preview(store, archive.name), snapshot(store)
    assert len(shown.conflicts) == 1 and "must not overlap" in shown.conflicts[0]
    with pytest.raises(ConflictError, match="must not overlap"):
        restore.prepare(store, archive.name, "full", shown.token)
    assert snapshot(store) == before


@pytest.mark.parametrize("change", ["archive", "data", "same-size-and-time"])
def test_a_change_after_the_preview_is_refused(store: ProjectStore, change: str) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    shown = restore.preview(store, archive.name)
    if change == "archive":
        info, data = archive.stat(), bytearray(archive.read_bytes())
        data[len(data) // 2] ^= 1
        archive.write_bytes(data)
        os.utime(archive, ns=(info.st_atime_ns, info.st_mtime_ns))  # same size and time
    elif change == "data":
        NoteStore(store.root).add("New", auto_run=2)
    else:
        path = store.root / "notes-history.json"
        info, text = path.stat(), path.read_text(encoding="utf-8")
        path.write_text(text[::-1], encoding="utf-8")
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    with pytest.raises(ConflictError, match="preview it again"):
        restore.prepare(store, archive.name, "history", shown.token)


def rewrite(archive: Path, change) -> None:
    """The same zip with its entries changed by `change(entries)`: a list of (ZipInfo, bytes)."""

    with zipfile.ZipFile(archive) as source:
        entries, comment = [(item, source.read(item)) for item in source.infolist()], source.comment
    entries = change(entries) or entries
    with zipfile.ZipFile(archive, "w") as target:
        target.comment = comment
        for item, data in entries:
            target.writestr(item, data)


def link(name: str, target: str) -> tuple[zipfile.ZipInfo, bytes]:
    item = zipfile.ZipInfo(name)
    item.external_attr = (stat.S_IFLNK | 0o777) << 16
    return item, target.encode()


@pytest.mark.parametrize("name", [
    "../evil", "/evil", "auto-runs/../../evil", "archive/x.zip", "manifest.json", "sessions//x", "auto-runs\\x",
    "Sessions/Alpha", "SESSIONS/Alpha/config.json", "notes.json",
])
def test_names_that_do_not_belong_are_refused(store: ProjectStore, name: str) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    rewrite(archive, lambda entries: entries.append((zipfile.ZipInfo(name), b"x")))
    before = snapshot(store)
    with pytest.raises(StorageError):
        restore.preview(fresh(store), archive.name)
    assert snapshot(store) == before


@pytest.mark.parametrize("parent", ["link", "linked twice", "another spelling", "file", "link as a folder"])
def test_nothing_is_unpacked_through_a_link_or_a_file(store: ProjectStore, parent: str) -> None:
    """A link to a live folder, then an entry below it: unpacking would write into that folder."""

    live = store.workspace_dir(ALPHA) / "papers"
    live.mkdir()
    base = "sessions/Alpha/workspace"
    archive = clear_project(store, "history", view_limit=1000)
    live.mkdir(parents=True)
    below = link(f"{base}/{'SHORTCUT' if parent == 'another spelling' else 'shortcut'}/new", "result.txt")
    above = [link(f"{base}/shortcut", str(live))]
    if parent == "linked twice":
        above = [link(f"{base}/first", str(live)), link(f"{base}/shortcut", "first")]
    elif parent == "file":
        above = [(zipfile.ZipInfo(f"{base}/shortcut"), b"x")]
    elif parent == "link as a folder":
        above, below = [link(f"{base}/shortcut/", str(live))], (zipfile.ZipInfo(f"{base}/other"), b"x")
    rewrite(archive, lambda entries: entries.extend([*above, below]))
    before = tree(store.root)
    with pytest.raises(StorageError, match="below a file or link|did not write"):
        restore.preview(fresh(store), archive.name)
    assert tree(store.root) == before


def test_unpacking_itself_follows_no_link(store: ProjectStore, tmp_path: Path) -> None:
    """The second layer, should a wrong list of links ever get past the check of the names."""

    live, archive = tmp_path / "live", tmp_path / "empty.zip"
    live.mkdir()
    with zipfile.ZipFile(archive, "w"):
        pass
    with zipfile.ZipFile(archive) as opened, pytest.raises(OSError):
        restore._extract(opened, [], {"a": str(live), "a/new/inner": "x"}, tmp_path / "staged")
    assert list(live.iterdir()) == []


@pytest.mark.parametrize("packed", ["bzip2", "lzma", "more than it says"])
def test_a_small_archive_cannot_fill_the_memory(store: ProjectStore, packed: str) -> None:
    """zipfile unpacks bzip2 and LZMA without a limit, and a whole read ignores the declared size."""

    archive = clear_project(store, "history", view_limit=1000)
    bomb = b" " * (64 * 1024 * 1024 + 74565)  # a size found nowhere else in the zip
    method = {"bzip2": zipfile.ZIP_BZIP2, "lzma": zipfile.ZIP_LZMA}.get(packed, zipfile.ZIP_DEFLATED)

    def change(entries):
        kept = [(item, data) for item, data in entries if item.filename != "notes-history.json"]
        entry = zipfile.ZipInfo("notes-history.json")
        entry.compress_type = method
        return [*kept, (entry, bomb)]

    rewrite(archive, change)
    if packed == "more than it says":
        data = bytearray(archive.read_bytes())
        size = len(bomb).to_bytes(4, "little")
        assert data.count(size) == 2  # the entry's own header and the list at the end
        archive.write_bytes(data.replace(size, (10).to_bytes(4, "little")))
    before = tree(store.root)
    tracemalloc.start()
    try:
        with pytest.raises(StorageError):
            restore.preview(fresh(store), archive.name)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 16 * 1024 * 1024
    assert tree(store.root) == before


def test_damaged_foreign_and_oversized_archives_are_refused(store: ProjectStore, monkeypatch) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    good = archive.read_bytes()
    store = fresh(store)
    archive.write_bytes(good[:-400])
    with pytest.raises(StorageError, match="damaged"):
        restore.preview(store, archive.name)
    archive.write_bytes(good.replace(store.project.id.encode(), b"9" * 32))
    with pytest.raises(StorageError, match="another project"):
        restore.preview(store, archive.name)
    archive.write_bytes(good)
    for limit, value in (("MAX_ENTRIES", 2), ("RECORD_MAX_BYTES", 10), ("DIRECTORY_MAX_BYTES", 10)):
        with monkeypatch.context() as patch:
            patch.setattr(restore, limit, value)
            with pytest.raises(StorageError):
                restore.preview(store, archive.name)


def test_a_wrong_checksum_changes_nothing(store: ProjectStore) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    with zipfile.ZipFile(archive) as source:
        item = source.getinfo("sessions/Alpha/rounds/round-01.md")
        at = item.header_offset + 30 + len(item.filename) + 20 + 2
    data = bytearray(archive.read_bytes())
    data[at] ^= 0xFF
    archive.write_bytes(data)
    store = fresh(store)
    before = snapshot(store)
    shown = restore.preview(store, archive.name)
    with pytest.raises(StorageError):
        restore.prepare(store, archive.name, "history", shown.token)
    assert snapshot(store) == before and not (store.root / ".restore").exists()


def test_links_inside_a_workspace_return_and_others_are_left_out(store: ProjectStore, tmp_path: Path) -> None:
    workspace = store.workspace_dir(ALPHA)
    (workspace / "sub").mkdir()
    (workspace / "absolute").symlink_to(workspace / "result.txt")
    (workspace / "sub" / "relative").symlink_to("../result.txt")
    (workspace / "up").symlink_to("sub/../..")
    (workspace / "chain").symlink_to("up/config.json")
    (workspace / "loop").symlink_to("loop")
    (workspace / "outside").symlink_to(tmp_path)
    archive = clear_project(store, "history", view_limit=1000)
    prepared = run(fresh(store), archive.name)
    base = "sessions/Alpha/workspace/"
    assert prepared.skipped_links == [base + name for name in ("chain", "loop", "outside", "up")]
    assert (workspace / "absolute").read_text() == (workspace / "sub" / "relative").read_text() == "kept"
    assert not any(os.path.lexists(workspace / name) for name in ("chain", "loop", "outside", "up"))


@pytest.mark.skipif(not (Path(__file__).parent / "TEST_RESTORE.py").exists(), reason="needs a volume that ignores case")
def test_a_link_reached_by_another_spelling_is_followed(store: ProjectStore) -> None:
    workspace = store.workspace_dir(ALPHA)
    composed, decomposed = "caf\u00e9", "cafe\u0301"
    for number, (name, spelled) in enumerate((("Door", "door"), (composed, decomposed), ("Stra\u00dfe", "STRASSE"))):
        (workspace / name).symlink_to("../..")
        (workspace / f"through{number}").symlink_to(f"{spelled}/Alpha/config.json")
    (workspace / "Fine").symlink_to("result.txt")
    (workspace / "also-fine").symlink_to("fine")
    archive = clear_project(store, "history", view_limit=1000)
    left_out = {Path(name).name for name in run(fresh(store), archive.name).skipped_links}
    assert {"through0", "through1", "through2", "Door"} <= left_out
    kept = [path for path in workspace.iterdir() if path.is_symlink()]
    assert {path.name for path in kept} == {"Fine", "also-fine"}
    assert all(path.resolve().is_relative_to(workspace.resolve()) for path in kept)


class Killed(BaseException):
    """The process died here."""


def test_a_kill_at_any_rename_leaves_one_whole_state(store: ProjectStore, monkeypatch) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    ask(store, "After the reset?")
    before, killed = snapshot(store), 0
    names = ("rename", "link", "unlink")  # a file is linked into place, so it can never replace one
    real = {name: getattr(os, name) for name in names}

    def dying(limit: int) -> None:
        calls = iter(range(1000))

        def step(name: str):
            def run(source, *args, **kwargs):
                if next(calls) == limit:
                    raise Killed
                return real[name](source, *args, **kwargs)
            return run

        for name in names:
            monkeypatch.setattr(os, name, step(name))

    def alive() -> None:
        for name in names:
            monkeypatch.setattr(os, name, real[name])

    for stop in range(200):
        shown = restore.preview(store, archive.name)
        prepared = restore.prepare(store, archive.name, "history", shown.token)
        dying(stop)
        try:
            restore.swap(prepared)
        except Killed:
            killed += 1
        else:
            alive()
            break
        alive()
        if json.loads((store.root / ".restore/journal.json").read_text())["committed"]:
            prepared.backup.unlink()
            restore.recover(store.root)
            break  # killed after the commit: the new state, checked below
        for again in range(200):  # recovery itself is killed at each of its steps, then runs whole
            dying(again)
            try:
                restore.recover(store.root)
                break
            except Killed:
                pass
        alive()
        assert snapshot(store) == before, stop
        assert not (store.root / ".restore").exists()
        prepared.backup.unlink()
    assert killed >= 10
    restore.recover(store.root)  # committed: start-up cleans up and keeps the restored state
    assert snapshot(store)["questions"] == ["Old?"] and not (store.root / ".restore").exists()


def test_the_list_ignores_other_files_and_is_newest_first(store: ProjectStore) -> None:
    first = clear_project(store, "history", view_limit=1000)
    folder = first.parent
    first.rename(folder / "20260101T000000Z-history-0a0a0a0a.zip")
    second = clear_project(fresh(store), "full", view_limit=1000)
    (folder / "notes.zip").write_bytes(b"x")
    (folder / "20260101T000000Z-history-0b0b0b0b.zip").symlink_to(second)
    found = restore.list_archives(store.root)
    assert [info.name for info in found] == [second.name, "20260101T000000Z-history-0a0a0a0a.zip"]
    assert found[0].levels == ("history", "agents", "full") and found[1].levels == ("history", "agents")


def test_a_retired_build_run_is_left_in_the_zip(tmp_path: Path) -> None:
    from tests.test_auto_storage import auto_project_store
    from tests.test_remove_build_runs import write_legacy_run

    store = auto_project_store(tmp_path)
    write_legacy_run(store, 1, "discussion")
    write_legacy_run(store, 2, "build")
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    store.remove_build_runs()
    assert restore.preview(store, archive.name).contents.build_runs == 1
    run(store, archive.name)
    store = fresh(store)
    assert [record.number for record in store.list_auto_runs()] == [1]
    assert store.reserve_auto_run_number() == 3
    assert store._load_manifest()["build_runs_removed"] is True


def test_preview_lists_the_access_a_restore_brings_back(store: ProjectStore) -> None:
    session = store.load_session(ALPHA)
    session.code_execution, session.code_grants, session.code_hosts = True, ["corpus"], ["api.example.org"]
    store.save_session(session, grants=True)
    archive = clear_project(store, "full", view_limit=1000)
    store = fresh(store)
    lines = restore.preview(store, archive.name).permissions
    assert {"Alpha: code execution on", "Alpha: approved paths corpus", "Alpha: approved hosts api.example.org"} <= set(lines)
    assert any(line.startswith("Project: allowed hosts ") for line in lines)


def test_recovery_never_deletes_work_saved_after_it_failed(store: ProjectStore, monkeypatch) -> None:
    archive = clear_project(store, "agents", view_limit=1000)
    store = fresh(store)
    shown = restore.preview(store, archive.name)
    prepared = restore.prepare(store, archive.name, shown.level, shown.token)
    os.rename(store.root / "auto-runs", store.root / ".restore" / "old" / "auto-runs")
    (store.root / "auto-runs").mkdir()
    (store.root / "auto-runs" / "new.txt").write_text("later work")
    with pytest.raises(restore.RecoveryRequired, match="changed during a restore"):
        restore.recover(store.root)
    assert (store.root / "auto-runs" / "new.txt").read_text() == "later work"
    assert prepared.backup.exists()


@pytest.mark.parametrize("change", ["a note", "a permission"])
def test_a_change_while_the_preview_reads_is_refused(store: ProjectStore, monkeypatch, change: str) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    really_permissions = restore.permissions

    def meanwhile(*args):
        if change == "a note":
            NoteStore(store.root).add("Later", auto_run=1)
        else:
            session = store.load_session(ALPHA)
            session.code_hosts = ["later.example.org"]
            store.save_session(session, grants=True)
        return really_permissions(*args)

    with monkeypatch.context() as patch:
        patch.setattr(restore, "permissions", meanwhile)
        with pytest.raises(ConflictError, match="changed while it was read"):
            restore.preview(store, archive.name)
    assert restore.preview(store, archive.name).now.notes == (change == "a note")


@pytest.mark.parametrize("level", ["history", "full"])
def test_a_cleanup_stopped_anywhere_goes_on_after_later_changes(store: ProjectStore, monkeypatch, level: str) -> None:
    archive = clear_project(store, level, view_limit=1000)
    for stop in range(4):  # the folder rename, new/, the journal, the rest
        store = fresh(store)
        shown = restore.preview(store, archive.name)
        prepared = restore.prepare(store, archive.name, shown.level, shown.token)
        restore.swap(prepared)
        steps, calls = [(os, "rename"), (restore.shutil, "rmtree"), (Path, "unlink"), (restore.shutil, "rmtree")], []
        with monkeypatch.context() as patch:
            for owner, name in set(steps):
                real = getattr(owner, name)

                def step(*args, real=real, **kwargs):
                    if len(calls) == stop:
                        raise Killed
                    calls.append(args)
                    return real(*args, **kwargs)

                patch.setattr(owner, name, step)
            with pytest.raises(Killed):
                restore.finish(prepared)
        if stop:  # the check is done, so a reset meanwhile does not block the next start
            QuestionStore(store.root, 1000).clear()
        restore.recover(store.root)
        assert not (store.root / ".restore").exists() and snapshot(store)["notes"] == ["Old note"]


@pytest.mark.parametrize("change", ["edit", "same size and time", "new file", "deleted", "history record", "record in place", "while moving"])
def test_a_change_after_the_backup_was_written_is_never_lost(store: ProjectStore, monkeypatch, change: str) -> None:
    """The backup holds the old text, so the swap gives everything back and refuses (AR-11)."""

    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    draft = store.workspace_dir(ALPHA) / "draft.txt"
    draft.write_text("before")
    NoteStore(store.root).add("Live", auto_run=1)
    shown = restore.preview(store, archive.name)
    prepared = restore.prepare(store, archive.name, shown.level, shown.token)
    if change == "edit":
        draft.write_text("a late edit")
    elif change == "same size and time":
        info = draft.stat()
        draft.write_text("BEFORE")
        os.utime(draft, ns=(info.st_atime_ns, info.st_mtime_ns))
    elif change == "new file":
        (draft.parent / "later.txt").write_text("later")
    elif change == "deleted":
        draft.unlink()
    elif change == "record in place":
        record = store.root / "notes-history.json"
        info, data = record.stat(), record.read_bytes()
        record.write_bytes(data.replace(b"Live", b"LIVE"))
        os.utime(record, ns=(info.st_atime_ns, info.st_mtime_ns))
        assert record.read_bytes() != data and record.stat().st_ino == info.st_ino
    elif change == "history record":
        NoteStore(store.root).add("Later", auto_run=1)
    before = {name: data for name, data in tree(store.root).items() if not name.startswith((".restore", "archive/"))}
    with monkeypatch.context() as patch:
        if change == "while moving":  # by a program that has the file open since before
            record, rename = store.root / "notes-history.json", os.rename
            data, info = record.read_bytes().replace(b"Live", b"LIVE"), record.stat()

            def late(source, target, handle=os.open(record, os.O_WRONLY)):
                rename(source, target)
                if Path(source) == record:
                    os.pwrite(handle, data, 0)
                    os.utime(handle, ns=(info.st_atime_ns, info.st_mtime_ns))

            patch.setattr(os, "rename", late)
            before[record.name] = (info.st_ino, data)
        with pytest.raises(ConflictError, match="changed during the restore; preview it again"):
            restore.swap(prepared)
    after = tree(store.root)
    assert {name: data for name, data in after.items() if not name.startswith("archive/")} == before
    assert not prepared.backup.exists() and (store.root / "archive" / archive.name).exists()
    run(fresh(store), archive.name)
    assert snapshot(store)["notes"] == ["Old note"]


def tree(root: Path) -> dict[str, tuple[int, bytes]]:
    return {path.relative_to(root).as_posix(): (path.lstat().st_ino, path.read_bytes() if path.is_file() else b"")
            for path in sorted(root.rglob("*"))}


def _bad_journals() -> dict[str, object]:
    moves = [{"path": path, "had": path == "sessions", "new": path == "sessions"} for path in restore._paths("history")]
    at = next(index for index, move in enumerate(moves) if move["path"] == "sessions")
    before, move, after = moves[:at], moves[at], moves[at + 1:]
    good = {"version": 1, "level": "history", "committed": False, "moves": moves}
    return {
        "empty": b"", "not json": b"{", "a list": [], "no version": {"committed": True, "moves": []},
        "another version": good | {"version": 2}, "a true version": good | {"version": True},
        "a number as committed": good | {"committed": 1}, "moves not a list": good | {"moves": {}},
        "a path outside": good | {"moves": [*before, move | {"path": "../project"}, *after]},
        "an absolute path": good | {"moves": [*before, move | {"path": "/etc"}, *after]},
        "a path never restored": good | {"moves": [*before, move | {"path": "archive"}, *after]},
        "a list as path": good | {"moves": [*before, move | {"path": ["sessions"]}, *after]},
        "the same path twice": good | {"moves": [*moves, move]},
        "a text flag": good | {"moves": [*before, move | {"had": "yes"}, *after]},
        "an extra field": good | {"moves": [*before, move | {"to": "/tmp"}, *after]},
        "no level": {key: value for key, value in good.items() if key != "level"},
        "an unknown level": good | {"level": "some"},
        "another level's list": good | {"level": "full"},
        "a missing move": good | {"moves": [*before, *after]},
        "an oversized one": b" " * (restore.JOURNAL_MAX_BYTES + 1),
    }


@pytest.mark.parametrize("case", [*_bad_journals(), "a link", "no journal", "old is a link", "new is missing", "old copy lost"])
def test_a_damaged_recovery_moves_and_deletes_nothing(store: ProjectStore, tmp_path: Path, case: str) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    shown = restore.preview(store, archive.name)
    restore.prepare(store, archive.name, shown.level, shown.token)
    base = store.root / ".restore"
    os.rename(store.root / "sessions", base / "old" / "sessions")
    os.rename(base / "new" / ".delibra" / "sessions", store.root / "sessions")
    journal, elsewhere = base / "journal.json", tmp_path / "elsewhere"
    if case in _bad_journals():
        data = _bad_journals()[case]
        journal.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
    elif case == "a link":
        journal.rename(elsewhere)
        journal.symlink_to(elsewhere)
    elif case == "no journal":
        journal.unlink()
    elif case == "old is a link":
        (base / "old").rename(elsewhere)
        (base / "old").symlink_to(elsewhere)
    elif case == "new is missing":
        (base / "new").rename(elsewhere)
    else:
        (base / "old" / "sessions").rename(elsewhere)
    before = tree(tmp_path)
    with pytest.raises(restore.RecoveryRequired):
        restore.recover(store.root)
    assert tree(tmp_path) == before


@pytest.mark.parametrize("level", ["history", "full"])
@pytest.mark.parametrize("committed", [False, True])
def test_one_lost_line_or_wrong_flag_never_costs_the_earlier_data(
    store: ProjectStore, monkeypatch, committed: bool, level: str
) -> None:
    """Every single change of a real journal, half way and after the commit, keeps every file or restores it."""

    archive = clear_project(store, level, view_limit=1000)
    store = fresh(store)
    ask(store, "After the reset?")
    NoteStore(store.root).add("Live", auto_run=1)
    before = snapshot(store)
    shown = restore.preview(store, archive.name)
    prepared = restore.prepare(store, archive.name, shown.level, shown.token)
    base = store.root / ".restore"
    if committed:
        restore.swap(prepared)
    else:
        for move in prepared.moves[: len(prepared.moves) // 2]:
            if move["had"]:
                os.rename(store.root / move["path"], base / "old" / move["path"])
            if move["new"]:
                os.rename(base / "new/.delibra" / move["path"], store.root / move["path"])
    journal = base / "journal.json"
    good = json.loads(journal.read_text())
    assert good["committed"] is committed
    changes = [good | {"committed": not committed}]
    for number, move in enumerate(good["moves"]):
        rest = good["moves"][:number], good["moves"][number + 1:]
        changes.append(good | {"moves": [*rest[0], *rest[1]]})
        changes += [good | {"moves": [*rest[0], move | {flag: not move[flag]}, *rest[1]]} for flag in ("had", "new")]
    whole = [before, snapshot(store)] if committed else [before]
    kept = tree(store.root)
    copy = store.root.parent / "copy"
    for changed in changes:
        restore.shutil.copytree(store.root, copy, symlinks=True)
        journal.write_text(json.dumps(changed))
        try:
            restore.recover(store.root)
        except restore.RecoveryRequired:
            assert {name: data for name, (_inode, data) in tree(store.root).items() if name != ".restore/journal.json"} == {
                name: data for name, (_inode, data) in kept.items() if name != ".restore/journal.json"}
        else:  # the change did not matter: one of the two states, whole
            assert snapshot(store) in whole, changed
        restore.shutil.rmtree(store.root)
        copy.rename(store.root)


def test_an_unlisted_copy_is_never_deleted(store: ProjectStore) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    shown = restore.preview(store, archive.name)
    prepared = restore.prepare(store, archive.name, shown.level, shown.token)
    base = store.root / ".restore"
    places = ("old/manifest.json", "new/.delibra/unlisted", "new/unlisted", "unlisted")
    for state in ("prepared", "committed", "no journal"):
        if state == "committed":
            restore.swap(prepared)
        elif state == "no journal":
            restore.recover(store.root)
            (base / "new/.delibra").mkdir(parents=True)
            (base / "old").mkdir()
        for place in places if state != "committed" else (*places, "new/.delibra/sessions"):
            stray = base / place
            stray.write_text("whose is this?")
            before = tree(store.root)
            with pytest.raises(restore.RecoveryRequired):
                restore.recover(store.root)
            assert tree(store.root) == before, (state, place)
            stray.unlink()


@pytest.mark.parametrize("when", ["while unpacking", "before the backup"])
def test_the_confirmed_state_holds_until_the_backup(store: ProjectStore, monkeypatch, when: str) -> None:
    """What the user confirmed is what is replaced: a change meanwhile refuses, without a backup (AR-11)."""

    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    draft = store.workspace_dir(ALPHA) / "draft"
    draft.write_text("first")
    shown = restore.preview(store, archive.name)
    at = {"while unpacking": "_extract", "before the backup": "_merge"}[when]
    really = getattr(restore, at)

    def meanwhile(*args):
        draft.write_text("next")
        return really(*args)

    monkeypatch.setattr(restore, at, meanwhile)
    with pytest.raises(ConflictError, match="changed during the restore; preview it again"):
        restore.prepare(store, archive.name, shown.level, shown.token)
    assert draft.read_text() == "next" and not (store.root / ".restore").exists()
    assert [path.name for path in (store.root / "archive").iterdir()] == [archive.name]


def _no_notes(store: ProjectStore) -> None:
    for name in ("notes-history.json", "notes-history.json.bak", "notes.json"):
        (store.root / name).unlink(missing_ok=True)


@pytest.mark.parametrize("archived", [True, False])
def test_a_list_made_after_the_preparation_is_never_replaced(store: ProjectStore, archived: bool) -> None:
    if not archived:
        _no_notes(store)
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    _no_notes(store)
    shown = restore.preview(store, archive.name)
    prepared = restore.prepare(store, archive.name, shown.level, shown.token)
    assert [move["had"] for move in prepared.moves if move["path"] == "notes-history.json"] == [False]
    NoteStore(store.root).add("A late note", auto_run=1)
    with pytest.raises(ConflictError, match="changed during the restore; preview it again"):
        restore.swap(prepared)
    assert snapshot(store)["notes"] == ["A late note"]
    assert not (store.root / ".restore").exists() and not prepared.backup.exists()
    run(fresh(store), archive.name)
    assert snapshot(store)["notes"] == (["Old note"] if archived else [])


@pytest.mark.parametrize("kind", ["file", "folder"])
@pytest.mark.parametrize("archived", [True, False])
def test_a_place_taken_between_two_renames_is_never_replaced(
    store: ProjectStore, monkeypatch, kind: str, archived: bool
) -> None:
    """Past the check, right before the restored item goes there."""

    if not archived:
        _no_notes(store)
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    _no_notes(store)
    taken = store.root / ("notes-history.json" if kind == "file" else "auto-runs")
    shown = restore.preview(store, archive.name)
    prepared = restore.prepare(store, archive.name, shown.level, shown.token)
    really, done = restore._place, []

    def place(source: Path, target: Path) -> None:
        if target == taken and not done:
            done.append(taken)
            if kind == "file":
                taken.write_text("late")
            else:
                taken.mkdir()
                (taken / "late").write_text("late")
        really(source, target)

    monkeypatch.setattr(restore, "_place", place)
    if kind == "file":
        with pytest.raises(ConflictError, match="changed during the restore; preview it again"):
            restore.swap(prepared)
        assert taken.read_text() == "late" and not (store.root / ".restore").exists()
    else:  # there was one before too: which of the two counts is the user's decision, so both stay
        with pytest.raises(restore.RecoveryRequired, match="changed during a restore"):
            restore.swap(prepared)
        assert (taken / "late").read_text() == "late" and (store.root / ".restore/old/auto-runs").is_dir()


def test_a_missing_run_list_does_not_look_like_a_change(store: ProjectStore) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    restore.shutil.rmtree(store.root / "auto-runs")  # reading it writes a new one
    run(store, archive.name)
    assert snapshot(store)["notes"] == ["Old note"]


def test_a_list_deleted_after_the_preparation_only_refuses(store: ProjectStore) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    shown = restore.preview(store, archive.name)
    prepared = restore.prepare(store, archive.name, shown.level, shown.token)
    (store.root / "notes-history.json").unlink()
    with pytest.raises(ConflictError, match="changed during the restore"):
        restore.swap(prepared)
    assert not (store.root / ".restore").exists()


def test_a_skipped_link_never_hides_a_permission(store: ProjectStore, monkeypatch) -> None:
    """The preview reads only what a restore unpacks, so the recovery copy counts in both (AR-14)."""

    archive, config = clear_project(store, "agents", view_limit=1000), "sessions/Alpha/config.json"
    store = fresh(store)

    def change(entries):
        original = next(data for item, data in entries if item.filename == config)
        allowed = json.dumps(dict(json.loads(original), code_execution=True)).encode()
        rows = [(item, data) for item, data in entries if item.filename not in (config, f"{config}.bak")]
        return [*rows, link(config, original.decode()), (zipfile.ZipInfo(f"{config}.bak"), allowed)]

    rewrite(archive, change)
    shown = restore.preview(store, archive.name)
    assert "Alpha: code execution on" in shown.permissions and config in shown.contents.skipped_links
    # Whatever else could differ: access the preview did not show is never restored.
    really = restore._extract

    def extract(archive, entries, links, target):
        really(archive, entries, links, target)
        for path in target.glob("sessions/*/config.json*"):
            path.write_text(json.dumps(dict(json.loads(path.read_text()), code_hosts=["later.example.org"])))

    with monkeypatch.context() as patch:
        patch.setattr(restore, "_extract", extract)
        with pytest.raises(restore.ArchiveRefused, match="access the preview did not show"):
            restore.prepare(store, archive.name, shown.level, shown.token)
    run(store, archive.name)
    assert fresh(store).load_session(ALPHA).code_execution


@pytest.mark.parametrize("removed_by", ["restore", "reset", "delete"])
def test_a_removed_agents_numbers_are_never_used_again(store: ProjectStore, removed_by: str) -> None:
    """Its folder is gone, but its highest round and note numbers are kept (AR-16)."""

    old = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    store.delete_session(ALPHA)
    agent(store, BETA, "Beta")
    other = clear_project(store, "agents", view_limit=1000)
    run(fresh(store), old.name, "agents")
    store = fresh(store)
    rounds(store, ALPHA, 4, 5, 6, 7, 8)
    for text in ("two", "three"):
        chat_note_store(store, ALPHA).add(text, name="Alpha")
    if removed_by == "restore":
        run(store, other.name)
    elif removed_by == "reset":
        clear_project(store, "agents", view_limit=1000)
    else:
        store.delete_session(ALPHA)
    assert ALPHA not in {session.id for session in fresh(store).list_sessions()}
    run(fresh(store), old.name, "agents")
    store = fresh(store)
    assert [record.n for record in store.load_session(ALPHA).rounds] == [1, 2, 3]
    assert store.allocate_round(ALPHA) == 9 and chat_note_store(store, ALPHA).load().next_id == 4


@pytest.mark.parametrize("at", ["counters", "journal", "check"])
def test_a_failure_before_the_first_move_leaves_no_trace(store: ProjectStore, monkeypatch, at: str) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    shown, before = restore.preview(store, archive.name), snapshot(store)

    def fails(*args, **kwargs):
        raise {"counters": StorageError, "journal": OSError}[at]("disk full") if at != "check" else FileNotFoundError("gone")

    with monkeypatch.context() as patch:
        if at != "check":
            patch.setattr(restore, "remember" if at == "counters" else "_save_journal", fails)
            with pytest.raises(StorageError, match="disk full"):
                restore.prepare(store, archive.name, shown.level, shown.token)
        else:
            prepared = restore.prepare(store, archive.name, shown.level, shown.token)
            patch.setattr(restore, "_state", fails)
            with pytest.raises(ConflictError, match="changed during the restore"):
                restore.swap(prepared)
    assert snapshot(store) == before and not (store.root / ".restore").exists()
    assert [path.name for path in (store.root / "archive").iterdir()] == [archive.name]


def test_unreadable_counters_block_neither_a_delete_nor_a_restore(store: ProjectStore) -> None:
    archive = clear_project(store, "agents", view_limit=1000)
    for name in ("agent-counters.json", "agent-counters.json.bak"):
        (store.root / name).write_text("broken")
    run(fresh(store), archive.name)
    store = fresh(store)
    store.delete_session(ALPHA)
    assert json.loads((store.root / "agent-counters.json").read_text())["agents"][ALPHA] == {"rounds": 3, "next_note": 2}


@pytest.mark.parametrize("name", [
    "journal.json-older/draft", "journal.json/x", ".journal.json.tmp", "journal.json.bak/x", ".journal.json." + "0" * 32 + ".tmp/x",
    "done/x", "done/.delibra", "trial/x", "a link", "trial/.delibra/draft", "trial/.delibra/notes.json/draft",
    "done/notes-history.json/draft", "old/notes-history.json/draft", "new/.delibra/manifest.json/draft",
    "trial/.delibra/.draft.bak.tmp",
])
def test_only_exact_names_and_kinds_are_cleaned_up(store: ProjectStore, name: str) -> None:
    """After a crash in the cleanup; what Delibra did not put there stays (AR-9)."""

    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    shown = restore.preview(store, archive.name)
    prepared = restore.prepare(store, archive.name, shown.level, shown.token)
    restore.swap(prepared)
    base = store.root / ".restore"
    if name.startswith("done/"):
        os.rename(base / "old", base / "done")
    if name == "a link":
        (base / ".journal.json.bak.tmp").symlink_to(archive)
    else:
        stray = base / name
        if stray.parent.is_file():
            stray.parent.unlink()
        stray.parent.mkdir(parents=True, exist_ok=True)
        stray.write_text("held")
    before = tree(store.root)
    with pytest.raises(restore.RecoveryRequired, match=r"\.delibra/\.restore"):  # says where
        restore.finish(prepared)
    assert tree(store.root) == before


def test_the_writers_own_leftovers_are_cleaned_up(store: ProjectStore) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    shown = restore.preview(store, archive.name)
    prepared = restore.prepare(store, archive.name, shown.level, shown.token)
    restore.swap(prepared)
    for name in (f".journal.json.{'a' * 32}.tmp", ".journal.json.bak.tmp"):  # stopped while the journal was written
        (store.root / ".restore" / name).write_text("{")
    restore.finish(prepared)
    assert not (store.root / ".restore").exists()
    for staged in ("new", "trial"):  # or while a record was staged
        folder = store.root / ".restore" / staged / ".delibra"
        folder.mkdir(parents=True)
        for name in (f".notes-history.json.bak.{'b' * 32}.tmp", ".manifest.json.bak.tmp"):
            (folder / name).write_text("{")
    restore.recover(store.root)
    assert not (store.root / ".restore").exists()


@pytest.mark.parametrize("name", ["notes.json", "questions.json"])
def test_live_data_of_another_kind_is_refused_before_anything_moves(store: ProjectStore, name: str) -> None:
    """The cleanup would not accept it later, so it must not go in."""

    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    (store.root / name).unlink(missing_ok=True)
    (store.root / name).mkdir()
    (store.root / name / "draft").write_text("mine")
    shown, before = restore.preview(store, archive.name), tree(store.root)
    with pytest.raises(ConflictError, match=rf"\.delibra/{name} is not a file or folder Delibra made"):
        restore.prepare(store, archive.name, shown.level, shown.token)
    assert tree(store.root) == before


def test_a_failed_counter_write_keeps_the_agent(store: ProjectStore, monkeypatch) -> None:
    """Nothing else holds its numbers, so neither a deletion nor a reset may go on (AR-16)."""

    from app import agent_counters

    old = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    rounds(store, ALPHA, 4, 5, 6, 7, 8)
    before = tree(store.root)
    with monkeypatch.context() as patch:
        def full(*args) -> None:
            raise StorageError("disk full")

        patch.setattr(agent_counters, "atomic_write_json_recovery_pair", full)
        for remove in (lambda: store.delete_session(ALPHA), lambda: clear_project(store, "agents", view_limit=1000)):
            with pytest.raises(StorageError, match="disk full"):
                remove()
            assert tree(store.root) == before
    store.delete_session(ALPHA)
    run(fresh(store), old.name, "agents")
    assert fresh(store).allocate_round(ALPHA) == 9


def test_counters_that_cannot_be_read_are_not_replaced(store: ProjectStore) -> None:
    clear_project(store, "agents", view_limit=1000)
    counters = store.root / "agent-counters.json"
    kept = counters.read_bytes()
    store = fresh(store)
    agent(store, BETA, "Beta")
    rounds(store, BETA, 1)
    counters.chmod(0)
    try:
        with pytest.raises(StorageError, match="agent-counters.json cannot be read"):
            store.delete_session(BETA)
    finally:
        counters.chmod(0o600)
    assert counters.read_bytes() == kept and store.load_session(BETA).name == "Beta"


@pytest.mark.parametrize("damage", ["chat notes", "rounds folder"])
def test_a_damaged_agent_can_be_deleted_and_keeps_its_numbers(store: ProjectStore, damage: str) -> None:
    if damage == "chat notes":
        for path in store.session_dir(ALPHA).glob("notes-history.json*"):
            path.write_text('{"next_id": 1, "notes": [{"id": "N6"')
    else:
        restore.shutil.rmtree(store.rounds_dir(ALPHA))
    store.delete_session(ALPHA)
    kept = json.loads((store.root / "agent-counters.json").read_text())["agents"][ALPHA]
    assert kept == ({"rounds": 3, "next_note": 7} if damage == "chat notes" else {"rounds": 3, "next_note": 2})


@pytest.mark.parametrize("copies", [1, 2])
def test_project_settings_never_come_from_a_skipped_link(store: ProjectStore, copies: int) -> None:
    """With no readable record left, the archive is refused before anything is unpacked (AR-14)."""

    archive = clear_project(store, "full", view_limit=1000)
    store = fresh(store)

    def change(entries):
        settings = json.loads(next(data for item, data in entries if item.filename == "manifest.json"))
        settings["coding"] = {"downloads": {"enabled": True}}
        rows = [(item, data) for item, data in entries if item.filename not in ("manifest.json", "manifest.json.bak")]
        first = link("manifest.json", json.dumps(settings)) if copies == 2 else (zipfile.ZipInfo("manifest.json"), b"broken")
        return [*rows, first, link("manifest.json.bak", json.dumps(settings))]

    rewrite(archive, change)
    with pytest.raises(restore.ArchiveRefused, match="unreadable record|no project settings"):
        restore.preview(store, archive.name)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("convert", [False, True])
def test_the_preview_and_the_restored_download_settings_agree(store: ProjectStore, enabled: bool, convert: bool) -> None:
    """Conversion works with downloads off, so it has its own line (AR-17)."""

    policy = store.coding_policy()
    policy.downloads = wanted = DownloadPolicy(enabled=enabled, convert=convert)
    store.replace_coding_policy(policy)
    archive = clear_project(store, "full", view_limit=1000)
    store = fresh(store)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=not enabled, convert=not convert)
    store.replace_coding_policy(policy)
    lines = restore.preview(store, archive.name).permissions
    run(store, archive.name)
    restored = fresh(store).coding_policy().downloads
    assert restored == wanted
    assert any(line.startswith(f"Project: downloads {'on' if restored.enabled else 'off'}") for line in lines)
    assert f"Project: document conversion {'on' if restored.convert else 'off'}" in lines


def test_another_agent_with_the_same_name_is_shown_as_another(store: ProjectStore) -> None:
    """The History conflict sends the user to the Agents level, which replaces it (AR-18)."""

    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    store.delete_session(ALPHA)
    other = "1" * 10 + "2" * 22
    agent(store, other, "alpha", agent="codex")
    assert restore.preview(store, archive.name).conflicts
    shown = restore.preview(store, archive.name, "agents")
    assert (shown.added, shown.removed, shown.changed) == (
        ["Alpha (fake, id 11111111111)"], ["alpha (codex, id 11111111112)"], [])
    run(store, archive.name, "agents")
    assert [(s.id, s.agent) for s in fresh(store).list_sessions()] == [(ALPHA, "fake")]
    session = fresh(store).load_session(ALPHA)
    session.agent = "codex"
    fresh(store).save_session(session)
    shown = restore.preview(fresh(store), archive.name, "agents")
    assert (shown.added, shown.removed, shown.changed) == ([], [], ["Alpha (codex) becomes Alpha (fake)"])


def test_chat_notes_are_counted_by_themselves(store: ProjectStore) -> None:
    NoteStore(store.root).clear()
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    for text in ("New", "Newer"):
        chat_note_store(store, ALPHA).add(text, name="Alpha")
    shown = restore.preview(store, archive.name)
    assert (shown.archived.notes, shown.now.notes) == (0, 0)
    assert (shown.archived.chat_notes, shown.now.chat_notes) == (1, 2)


# Fields of the project's settings that give an agent nothing to reach or run.
NOT_ACCESS = {"format", "id", "name", "created_at", "turn_timeout_seconds", "use_global_instruction", "pass_prompt_template",
              "active_auto_run_id", "build_runs_removed", "build_removal_issues"}
# Kept from today, or a list of what to leave out of Git.
NOT_ACCESS_CODING = {"env", "docker", "network_warnings", "git_exclude"}


def test_every_project_setting_that_gives_access_is_shown(store: ProjectStore, tmp_path: Path) -> None:
    for name in ("src", "gen", "made"):
        (store.project_path / name).mkdir()
    skill, guide = tmp_path / "skill.md", tmp_path / "guide.md"
    skill.write_text("s"), guide.write_text("g")
    store.set_writable_roots(["src"], create_missing=True)
    store.set_chat_skills([str(skill)])
    store.set_prompt_override("pass", "{{ topic }} my own words")
    policy = store.coding_policy()
    policy.enabled, policy.network_allowlist = True, ["example.org"]
    policy.guidance_files, policy.guidance_skills = [str(guide)], [str(skill)]
    policy.code_roots, policy.code_grants = ["gen"], ["made"]
    store.replace_coding_policy(policy)
    session = store.load_session(ALPHA)
    session.writable_roots, session.create_missing_writable_roots = ["src"], True
    store.save_session(session)
    manifest = json.loads(store.manifest_path.read_text())
    archive = clear_project(store, "full", view_limit=1000)
    store = fresh(store)
    shown = restore.preview(store, archive.name).permissions
    expected = {
        "writable_roots": "Project: every agent may write to src", "create_missing_writable_roots": "Project: missing write folders are created",
        "chat_skills": f"Project: chat skills {skill}", "prompt_overrides": "Project: own prompts pass",
        "guidance_files": f"Project: guidance files {guide}", "guidance_skills": f"Project: skills for code execution {skill}",
        "code_roots": "Project: write folders for code execution gen", "code_grants": "Project: approved paths made",
        "network_allowlist": "Project: allowed hosts example.org", "enabled": "Project: coding on",
        "downloads": "Project: downloads off, saved in",
    }
    # A setting added later must be shown, or be named above as giving no access.
    assert (set(manifest) - NOT_ACCESS - {"coding"}) | (set(manifest["coding"]) - NOT_ACCESS_CODING) == set(expected)
    for line in (*expected.values(), "Alpha: may write to src", "Alpha: missing write folders are created"):
        assert any(found.startswith(line) for found in shown), line
    run(store, archive.name)
    assert fresh(store).effective_writable_roots() == ["src"]


def test_write_folders_that_follow_the_global_list_are_shown(store: ProjectStore) -> None:
    archive = clear_project(store, "full", view_limit=1000)
    assert "Project: write folders for code execution follow the global list" in (
        restore.preview(fresh(store), archive.name).permissions)


def test_a_read_only_folder_in_the_replaced_data_is_cleaned_up(store: ProjectStore, tmp_path: Path) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o500)
    module = store.workspace_dir(ALPHA) / "module" / "deep"  # as Go's module cache makes them
    module.mkdir(parents=True)
    (module / "file").write_text("x")
    (module / "link").symlink_to(outside)
    module.chmod(0o555), module.parent.chmod(0o555)
    run(fresh(store), archive.name)
    assert not (store.root / ".restore").exists()
    assert stat.S_IMODE(outside.stat().st_mode) == 0o500


def test_leftovers_that_cannot_be_deleted_do_not_close_the_project(store: ProjectStore, monkeypatch) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    shown = restore.preview(store, archive.name)
    prepared = restore.prepare(store, archive.name, shown.level, shown.token)
    restore.swap(prepared)
    really = restore.shutil.rmtree

    def stuck(path, *args, **kwargs):
        if Path(path).name == ".restore":
            raise PermissionError(13, "Permission denied")
        return really(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(restore.shutil, "rmtree", stuck)
        restore.finish(prepared)
        restore.recover(store.root)  # the next start
        assert snapshot(store)["notes"] == ["Old note"]
        shown = restore.preview(store, archive.name)
        with pytest.raises(StorageError, match=r"\.delibra/\.restore could not be deleted"):
            restore.prepare(store, archive.name, shown.level, shown.token)
        assert snapshot(store)["notes"] == ["Old note"]
    run(store, archive.name)
    assert not (store.root / ".restore").exists()


def test_a_drive_without_hard_links_is_refused_before_anything_moves(store: ProjectStore, monkeypatch) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    ask(store, "Current?")
    before, archives = tree(store.root), restore.list_archives(store.root)
    shown = restore.preview(store, archive.name)

    def link(*_args, **_kwargs):
        raise OSError(45, "Operation not supported")

    monkeypatch.setattr(os, "link", link)
    with pytest.raises(StorageError, match="drive"):
        restore.prepare(store, archive.name, shown.level, shown.token)
    assert tree(store.root) == before and restore.list_archives(store.root) == archives


NESTED = b"[" * 60_000


@pytest.mark.parametrize("place", ["record", "comment", "journal", "counters"])
def test_deeply_nested_json_is_only_unreadable(store: ProjectStore, place: str) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    store = fresh(store)
    if place == "journal":
        (store.root / ".restore").mkdir()
        (store.root / ".restore/journal.json").write_bytes(NESTED)
        with pytest.raises(restore.RecoveryRequired, match="cannot be read"):
            restore.recover(store.root)
    elif place == "counters":
        (store.root / "agent-counters.json").write_bytes(NESTED)
        store.delete_session(ALPHA)
        assert store.list_sessions() == []
    elif place == "record":
        rewrite(archive, lambda entries: [(item, NESTED if "notes-history" in item.filename else data) for item, data in entries])
        with pytest.raises(StorageError, match="unreadable record"):
            restore.preview(store, archive.name)
    else:
        with zipfile.ZipFile(archive, "a") as opened:
            opened.comment = NESTED
        assert not restore.preview(store, archive.name).contents.project_known


def test_many_long_links_are_checked_quickly_or_refused(store: ProjectStore, monkeypatch) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    base = "sessions/Alpha/workspace"
    long = "/".join(["a"] * 2000)
    rewrite(archive, lambda entries: entries.extend(link(f"{base}/l{n}", long) for n in range(100)))
    store, start = fresh(store), time.perf_counter()
    restore.preview(store, archive.name)
    assert time.perf_counter() - start < 5  # 40 s when each step read the whole path again
    chain = [link(f"{base}/c{n}", f"{'a/../' * 700}c{n + 1}") for n in range(39)]
    rewrite(archive, lambda entries: entries.extend([*chain, *(link(f"{base}/to{n}", "c0") for n in range(5000))]))
    start = time.perf_counter()
    with pytest.raises(StorageError, match="links"):  # what a chain adds to follow counts too
        restore.preview(store, archive.name)
    assert time.perf_counter() - start < 5
    monkeypatch.setattr(restore, "LINK_STEPS", 1000)
    with pytest.raises(StorageError, match="links"):
        restore.preview(store, archive.name)


@pytest.mark.parametrize("shape", [
    b"{}", b'{"a":0}', b"[]", b"[[[]]]", b"[0]", b'"abcde"', b"12345", b'{"a":{"b":{}}}', b'"' + b"x" * 200 + b'"',
    '"{}\U0001f600"'.format("x" * 200).encode(), b'"' + b"x" * 200 + b'\\ud83d\\ude00"'])
def test_the_memory_estimate_is_never_too_low(shape: bytes) -> None:
    data = b"[" + b",".join([shape] * (400_000 // len(shape))) + b"]"
    tracemalloc.start()
    try:
        held = json.loads(data)
        real = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert held and real <= restore._parsed_size(data)


@pytest.mark.parametrize("name", ["config.json", "config.json.bak", "CONTEXT.JSON"])
def test_records_that_would_fill_the_memory_are_refused(store: ProjectStore, name: str) -> None:
    """All agents are held at once, and 24 MB of these took 600 MB of memory from a 25 KB zip."""

    archive = clear_project(store, "history", view_limit=1000)
    bomb = b'{"x":[' + b",".join([b"{}"] * 1_200_000) + b"]}"
    rewrite(archive, lambda entries: entries.extend(
        (zipfile.ZipInfo(f"sessions/Agent{n}/{'rounds/' if name.isupper() else ''}{name}"), bomb) for n in range(3)))
    tracemalloc.start()
    try:
        with pytest.raises(StorageError, match="memory"):
            restore.preview(fresh(store), archive.name)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 32 * 1024 * 1024


@pytest.mark.parametrize("name", [
    "sessions/Alpha/NOTES-HISTORY.JSON", "sessions/Alpha/Config.json.bak", "sessions/Alpha/ROUNDS/round-09.md",
    "sessions/ALPHA/rounds/round-09.md", "auto-runs/1/CONFIG.JSON"])
def test_another_spelling_of_a_record_is_refused(store: ProjectStore, name: str) -> None:
    """On a drive that ignores case the stores would read it, and the preview would not show it."""

    archive = clear_project(store, "history", view_limit=1000)
    rewrite(archive, lambda entries: [*((i, d) for i, d in entries if i.filename != "sessions/Alpha/notes-history.json"),
                                      (zipfile.ZipInfo(name), b"{}")])
    with pytest.raises(StorageError, match="spelling"):
        restore.preview(fresh(store), archive.name)


@pytest.mark.parametrize("change", [
    {"writable_roots": [1]}, {"writable_roots": 5}, {"writable_roots": ["../out"]}, {"create_missing_writable_roots": "no"},
    {"chat_skills": [1]}, {"chat_skills": "/x"}, {"chat_skills": ["x"]}, {"prompt_overrides": 5},
    {"prompt_overrides": {"pass": 3}}, {"pass_prompt_template": 3}, {"coding": {"guidance_files": [1]}}])
def test_settings_the_project_could_not_read_are_refused(store: ProjectStore, change: dict) -> None:
    archive = clear_project(store, "full", view_limit=1000)

    def edit(entries):
        return [(item, json.dumps(json.loads(data) | change).encode() if item.filename.startswith("manifest.json") else data)
                for item, data in entries]

    rewrite(archive, edit)
    with pytest.raises(StorageError, match="unreadable project settings"):
        restore.preview(fresh(store), archive.name)


def test_a_backslash_in_a_workspace_name_returns(store: ProjectStore) -> None:
    odd = store.workspace_dir(ALPHA) / "a\\b.txt"
    odd.write_text("kept")
    archive = clear_project(store, "history", view_limit=1000)
    run(fresh(store), archive.name)
    assert odd.read_text() == "kept"


def test_names_equal_only_after_a_second_normalization_are_one() -> None:
    assert restore._folded(["\u0390"]) == restore._folded(["\u0399\u0308\u0301"])


@pytest.mark.parametrize("kind", ["fifo", "link", "large"])
def test_counters_of_another_kind_never_hang(store: ProjectStore, tmp_path: Path, monkeypatch, kind: str) -> None:
    path = store.root / "agent-counters.json"
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "link":
        (tmp_path / "elsewhere").write_text("{}")
        path.symlink_to(tmp_path / "elsewhere")
    else:
        monkeypatch.setattr("app.agent_counters.MAX_BYTES", 10)
        path.write_text(" " * 11)
    failed: list[BaseException] = []

    def delete() -> None:
        try:
            store.delete_session(ALPHA)
        except StorageError as exc:
            failed.append(exc)

    thread = threading.Thread(target=delete, daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive() and len(failed) == 1 and "agent-counters.json" in str(failed[0])
    assert [session.id for session in store.list_sessions()] == [ALPHA]


@pytest.mark.parametrize("place", ["target", "name"])
def test_a_link_with_characters_some_drives_ignore_is_left_out(store: ProjectStore, place: str) -> None:
    """HFS+ takes `d` and `d` with a zero-width joiner for one name, so the check could not follow it."""

    archive = clear_project(store, "history", view_limit=1000)
    base = "sessions/Alpha/workspace"
    odd = link(f"{base}/e", "a/b/c/d\u200d/../../../../secret") if place == "target" else link(f"{base}/e\u200d", "result.txt")
    rewrite(archive, lambda entries: entries.extend([link(f"{base}/a/b/c/d", "../../.."), odd]))
    assert restore.preview(fresh(store), archive.name).contents.skipped_links == (odd[0].filename,)


@pytest.mark.parametrize("shape", ["text", "wide text", "records"])
def test_a_repeated_restore_stays_near_its_memory_limit(store: ProjectStore, monkeypatch, shape: str) -> None:
    """An accepted archive over data as large as itself: all copies a restore holds count (S5)."""

    session = store.load_session(ALPHA)
    text = {"text": "x" * 1000, "wide text": "x" * 1000 + "\U00100000", "records": "p"}[shape]
    session.rounds = [RoundRecord.from_dict({
        "n": n, "status": "complete", "agent": "fake", "model": "success", "effort": "low", "started_at": "2026-07-19T00:00:00Z",
        "finished_at": "2026-07-19T00:01:00Z", "prompt": text}) for n in range(1, 4001)]
    store.save_session(session)
    estimate = restore._parsed_size((store.session_dir(ALPHA) / "config.json").read_bytes())
    archive = clear_project(store, "history", view_limit=1000)
    run(fresh(store), archive.name)
    tracemalloc.start()
    try:
        run(fresh(store), archive.name)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 10 * estimate and 10 * restore.RECORDS_MAX_MEMORY <= 1000 * 1024 ** 2  # the budget is 1 GB


def test_text_beyond_any_plane_is_counted_whole() -> None:
    for sign in "\U00040000\U00080000\U000c0000\U00100000":
        text = "x" * 100_000 + sign
        assert restore._parsed_size(json.dumps(text, ensure_ascii=False).encode()) >= 4 * len(text)


@pytest.mark.parametrize("name", ["sessions/Alpha/notes-hist\u200dory.json", "sessions/Alpha/notes-history.json\u200d",
                                  "sessions/Al\u200dpha/rounds/round-09.md"])
def test_a_record_name_with_characters_some_drives_ignore_is_refused(store: ProjectStore, name: str) -> None:
    archive = clear_project(store, "history", view_limit=1000)
    rewrite(archive, lambda entries: entries.append((zipfile.ZipInfo(name), b"{}")))
    with pytest.raises(StorageError, match="spelling"):
        restore.preview(fresh(store), archive.name)


def test_a_family_emoji_in_an_agents_name_or_files_is_no_problem(store: ProjectStore) -> None:
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
    agent(store, BETA, f"Beta {family}")
    (store.workspace_dir(BETA) / f"{family}.json").write_text("kept")
    archive = clear_project(store, "history", view_limit=1000)
    run(fresh(store), archive.name)
    assert (store.workspace_dir(BETA) / f"{family}.json").read_text() == "kept"


def test_unreadable_project_settings_do_not_stop_a_level_without_them(store: ProjectStore) -> None:
    archive = clear_project(store, "full", view_limit=1000)
    rewrite(archive, lambda entries: [
        (item, json.dumps(json.loads(data) | {"chat_skills": ["x"]}).encode() if item.filename.startswith("manifest.json") else data)
        for item, data in entries])
    with pytest.raises(StorageError, match="unreadable project settings"):
        restore.preview(fresh(store), archive.name, "full")
    for level in ("history", "agents"):
        shown = restore.preview(fresh(store), archive.name, level)
        prepared = restore.prepare(fresh(store), archive.name, level, shown.token)
        restore.swap(prepared)
        restore.finish(prepared)
        assert snapshot(store)["notes"] == ["Old note"]


@pytest.mark.parametrize("place", ["prompt", "agent"])
def test_text_that_cannot_be_shown_is_refused(store: ProjectStore, place: str) -> None:
    archive = clear_project(store, "full", view_limit=1000)
    file, change = (("manifest.json", {"prompt_overrides": {"\ud800": "x"}}) if place == "prompt" else
                    ("sessions/Alpha/config.json", {"writable_roots": ["a\ud800"]}))
    rewrite(archive, lambda entries: [
        (item, json.dumps(json.loads(data) | change).encode() if item.filename.startswith(file) else data) for item, data in entries])
    with pytest.raises(StorageError, match="unreadable"):
        restore.preview(fresh(store), archive.name)
