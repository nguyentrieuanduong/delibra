"""A must-read note keeps agreement from ending an Auto run until every agent has it (AP2)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.code_execution import set_lan_code_execution
from app.notes import NoteBook, NoteStore, StaleNote
from app.security import CODE_EXECUTION_HERE
from app.storage import ConflictError, StorageError
from tests.test_auto import PlannedOutput, auto_manager_fixture, seed_durable_auto, wait_for_auto_terminal
from tests.test_routes_notes import ALPHA, base, notes_app


async def _run(tmp_path: Path, decisions: list[str], posts: dict[int, Callable[[NoteStore], object]],
               policy: str = "all_agree", threshold: int | None = None, cycles: int = 3, **fixture):
    """`posts`: what the user does while the turn with that index runs, after its notes view was made."""

    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput(f"Turn {n}", decision) for n, decision in enumerate(decisions)], **fixture)
    notes = NoteStore(store.root)
    factory.on_call = lambda index: posts[index](notes) if index in posts else None
    created = await manager.create(
        project_id, topic="Notes", participant_ids=session_ids, agreement_policy=policy,
        agreement_threshold=threshold, max_cycles=cycles, preparation_enabled=False)
    return manager, project_id, store, await wait_for_auto_terminal(manager, project_id, created.id)


# The state of a note that nobody changed since it was sent, as its forms send it.
SHOWN = {"edits": "0", "switches": "0"}


def _post(notes: NoteStore) -> object:
    return notes.add("Answer this", auto_run=1, must_read=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy, threshold, turns", [
    ("all_agree", None, 4), ("first_agree", None, 3), ("n_agree", 1, 3), ("n_agree", 2, 4)])
async def test_agreement_waits_until_every_agent_has_the_note(
    tmp_path: Path, policy: str, threshold: int | None, turns: int
) -> None:
    _, _, store, record = await _run(tmp_path, ["agree"] * 6, {0: _post}, policy, threshold)

    assert (record.status, len(record.discussion)) == ("converged", turns)
    assert NoteStore(store.root).load().notes[0].status == "delivered"


@pytest.mark.asyncio
async def test_an_ordinary_note_does_not_hold_the_run(tmp_path: Path) -> None:
    _, _, store, record = await _run(tmp_path, ["agree"] * 2, {0: lambda notes: notes.add("FYI", auto_run=1)})

    assert (record.status, len(record.discussion)) == ("converged", 2)
    assert NoteStore(store.root).load().notes[0].status == "pending"


@pytest.mark.asyncio
async def test_each_must_read_note_holds_the_run(tmp_path: Path) -> None:
    _, _, _, record = await _run(tmp_path, ["agree"] * 6, {0: _post, 2: _post}, "first_agree")

    assert (record.status, len(record.discussion)) == ("converged", 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("release", [
    lambda notes: notes.set_must_read("N1", False, edits=0, switches=0), lambda notes: notes.delete("N1")])
async def test_switching_off_or_deleting_the_note_releases_the_run(tmp_path: Path, release) -> None:
    _, _, _, record = await _run(tmp_path, ["agree"] * 2, {0: _post, 1: release})

    assert (record.status, len(record.discussion)) == ("converged", 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("last, status", [("agree", "converged"), ("continue", "limit_reached")])
async def test_the_last_turn_ends_the_run_with_the_note_pending(tmp_path: Path, last: str, status: str) -> None:
    # Turn 3 agrees and is held; the last turn's own vote then decides how the run ends.
    _, _, store, record = await _run(
        tmp_path, ["continue", "continue", "agree", last], {2: _post}, "first_agree", cycles=2)

    assert (record.status, len(record.discussion)) == (status, 4)
    assert NoteStore(store.root).load().notes[0].status == "pending"


@pytest.mark.asyncio
async def test_unreadable_notes_pause_an_agreed_run_and_keep_the_turn(tmp_path: Path) -> None:
    saved: dict[Path, bytes] = {}

    def damage(notes: NoteStore) -> None:
        for path in (notes.history_path, notes.history_path.with_name(notes.history_path.name + ".bak")):
            saved[path] = path.read_bytes()
            path.write_text("{", encoding="utf-8")

    manager, project_id, store, record = await _run(tmp_path, ["agree"] * 4, {0: _post, 1: damage})

    assert (record.status, len(record.discussion)) == ("stopped", 2)
    assert record.terminal_reason == "paused: the agents agreed, but the notes could not be read"
    assert (record.current_cycle, record.next_participant) == (2, 0)
    for path, data in saved.items():
        path.write_bytes(data)
    await manager.resume(project_id, record.id, max_cycles=4, turn_timeout_seconds=30)
    ended = await wait_for_auto_terminal(manager, project_id, record.id)
    assert (ended.status, len(ended.discussion)) == ("converged", 4)


@pytest.mark.asyncio
async def test_a_marks_file_cannot_credit_a_note_the_turns_copy_lacked(tmp_path: Path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", notes_read='{"read": ["N1"]}'), PlannedOutput("B")], project_dir_name="pro,ject")
    notes = NoteStore(store.root)
    factory.on_call = lambda index: _post(notes) if index == 0 else None
    created = await manager.create(
        project_id, topic="Notes", participant_ids=session_ids, agreement_policy="all_agree",
        max_cycles=1, preparation_enabled=False)
    await wait_for_auto_terminal(manager, project_id, created.id)

    assert notes.load().notes[0].delivered_to == [session_ids[1]]


@pytest.mark.parametrize("change, held", [
    (_post, True),
    (lambda notes: (_post(notes), notes.set_must_read("N2", False, edits=0, switches=0)), False),
    (lambda notes: (_post(notes), notes.delete("N2")), False),
])
def test_a_recovered_backup_holds_what_the_user_last_chose(tmp_path: Path, change, held: bool) -> None:
    notes = NoteStore(tmp_path)
    notes.add("Earlier", auto_run=1)
    change(notes)
    notes.history_path.write_text("{", encoding="utf-8")

    pending = [note.text for note in notes.load().unread_must_read(1, {ALPHA})]
    assert pending == (["Answer this"] if held else [])


def test_the_switch_is_saved_counted_and_refused_once_settled(tmp_path: Path) -> None:
    notes = NoteStore(tmp_path)
    note = notes.add("Plain", auto_run=1)
    assert not {"must_read", "switches"} & set(note.to_dict())
    before = notes.load().revision
    notes.set_must_read("N1", True, edits=0, switches=0)
    notes.set_must_read("N1", True, edits=0, switches=0)
    assert notes.load().revision == before + 1
    notes.set_must_read("N1", False, edits=0, switches=1)
    assert notes.load().revision == before + 2
    with pytest.raises(StaleNote):  # another page still shows the first "off"
        notes.set_must_read("N1", True, edits=0, switches=0)
    assert notes.load().revision == before + 2
    notes.record_delivery(1, ALPHA, ["N1"], {ALPHA})
    with pytest.raises(ConflictError, match="already delivered"):
        notes.set_must_read("N1", True, edits=0, switches=2)


@pytest.mark.parametrize("bad", [{"must_read": "yes"}, {"must_read": 1}, {"switches": -1}, {"switches": True}])
def test_a_history_with_a_bad_switch_is_refused(tmp_path: Path, bad: dict) -> None:
    data = NoteStore(tmp_path).add("Plain", auto_run=1).to_dict()
    with pytest.raises((ValueError, StorageError)):
        NoteBook.from_dict({"format": "delibra-notes/1", "next_id": 2, "notes": [{**data, **bad}]})


def test_the_page_posts_switches_and_names_who_has_not_read(tmp_path: Path) -> None:
    app, project, store = notes_app(tmp_path)
    record = seed_durable_auto(store, auto_id="a" * 32, status="discussing", publish=False)
    with TestClient(app, base_url="http://localhost") as client:
        # Start-up ends a run without a process; the page is asked about a live one.
        store.save_auto_run(record)
        run = {"auto_id": record.id}
        posted = client.post(f"{base(project)}/auto-notes", data={"text": "Read me", "must_read": "true"})
        status = client.get(f"{base(project)}/auto-runs/{record.number}").text
        first_load = client.get(f"{base(project)}/chat").text
        off = client.post(f"{base(project)}/auto-notes/N1/must-read", data={"on": "false", **SHOWN, **run})
        page = client.get(f"{base(project)}/chat").text
        stale = client.post(f"{base(project)}/auto-notes/N1/must-read", data={"on": "true", **SHOWN, **run})
        other = {"auto_id": "f" * 32}
        elsewhere = [
            client.post(f"{base(project)}/auto-notes/N1/must-read", data={"on": "true", "edits": "0", "switches": "1", **other}),
            client.post(f"{base(project)}/auto-notes/N1/delete", data={**SHOWN, **other})]
        after = client.get(f"{base(project)}/auto-runs/{record.number}").text
        unknown = client.post(f"{base(project)}/auto-notes/N9/must-read", data={"on": "true", **SHOWN, **run})
        client.post(f"{base(project)}/auto-notes/N1/delete")
        late = client.post(f"{base(project)}/auto-notes/N1/must-read", data={"on": "true", "edits": "0", "switches": "1", **run})

    assert "N1 · pending · must read" in posted.text and 'aria-pressed="true"' in posted.text
    for shown in (status, first_load):
        assert shown.count("N1 (not yet by Alpha, Beta)") == 1
        assert shown.count('id="auto-notes-list"') == 1
    assert "not yet by" not in page
    for refused in (stale, *elsewhere):
        assert (refused.status_code, refused.headers["HX-Trigger"]) == (409, "page-outdated")
    assert 'aria-pressed="false"' in off.text and "not yet by" not in after
    assert (unknown.status_code, late.status_code) == (404, 409)


def test_the_pages_say_why_a_run_paused_when_its_notes_cannot_be_read(tmp_path: Path) -> None:
    app, project, store = notes_app(tmp_path)
    record = seed_durable_auto(store, auto_id="a" * 32, status="stopped", publish=False)
    record.terminal_reason = "paused: the agents agreed, but the notes could not be read"
    store.save_auto_run(record)
    notes = NoteStore(store.root)
    notes.add("Hold", auto_run=record.number, must_read=True)
    backup = notes.history_path.with_name(notes.history_path.name + ".bak")
    good = notes.history_path.read_bytes()
    with TestClient(app, base_url="http://localhost") as client:
        for path in (notes.history_path, backup):
            path.write_text("{", encoding="utf-8")
        pages = [client.get(f"{base(project)}/{path}") for path in (f"auto-runs/{record.number}", "chat", "chat?auto_setup=1")]
        sent = client.post(f"{base(project)}/auto-notes", data={"text": "x"})
        notes.history_path.write_bytes(good)
        repaired = client.get(f"{base(project)}/chat").text

    for page in pages:
        assert page.status_code == 200 and record.terminal_reason in page.text
        assert page.text.count('class="auto-notes-unreadable') == 1
        assert 'data-auto-notes-open="false"' in page.text
    assert sent.status_code == 422
    assert "auto-notes-unreadable" not in repaired and "N1 · pending · must read" in repaired


@pytest.mark.parametrize("opted_in", [False, True])
def test_only_allowed_clients_release_a_code_execution_run(tmp_path: Path, opted_in: bool) -> None:
    app, project, store = notes_app(tmp_path)
    config = store.load_session(ALPHA)
    config.code_execution = True
    store.save_session(config)
    record = seed_durable_auto(store, auto_id="6" * 32, status="stopped", publish=False)
    if opted_in:
        set_lan_code_execution(app.state.settings.home, True)
    notes = NoteStore(store.root)
    notes.add("Hold", auto_run=record.number, must_read=True)
    notes.add("Plain", auto_run=record.number)

    with TestClient(app, base_url="http://localhost", client=("192.168.1.20", 5000)) as lan:
        run = {"auto_id": record.id}
        plain = lan.post(f"{base(project)}/auto-notes/N2/delete", data=run)
        answers = [
            lan.post(f"{base(project)}/auto-notes/N1/must-read", data={"on": "true", **SHOWN, **run}),
            *([] if opted_in else [
                lan.post(f"{base(project)}/auto-notes/N1/delete", data={**SHOWN, **run}),
                lan.post(f"{base(project)}/reset", data={"scope": "all"}, follow_redirects=False)]),
            lan.post(f"{base(project)}/reset", data={"scope": "notes"}, follow_redirects=False),
        ]

    if opted_in:  # the rule for sending a note
        assert [answer.status_code for answer in answers] == [200, 303]
        assert notes.load().notes == []
        return
    for response in answers:
        assert (response.status_code, response.json()["detail"]) == (403, CODE_EXECUTION_HERE)
    assert plain.status_code == 200  # the user's decision of 2026-12-28 stands for ordinary notes
    assert notes.load().find("N1").must_read
    # With only ordinary notes pending, a reset stays as free as before.
    notes.set_must_read("N1", False, edits=0, switches=0)
    with TestClient(app, base_url="http://localhost", client=("192.168.1.20", 5000)) as lan:
        assert lan.post(f"{base(project)}/reset", data={"scope": "notes"}, follow_redirects=False).status_code == 303


def _two_runs(tmp_path: Path):
    """Auto 1 was continued after Auto 2 and stopped with notes pending, so the project shows Auto 2."""

    app, project, store = notes_app(tmp_path)
    first = seed_durable_auto(store, auto_id="1" * 32, status="stopped", publish=False)
    latest = seed_durable_auto(store, auto_id="2" * 32, status="stopped", publish=False)
    notes = NoteStore(store.root)
    notes.add("Hold", auto_run=first.number, must_read=True)
    notes.add("Plain", auto_run=first.number)
    return app, project, store, first, latest, notes


def test_an_earlier_runs_page_changes_its_own_notes(tmp_path: Path) -> None:
    app, project, _, first, latest, notes = _two_runs(tmp_path)
    url = f"{base(project)}/auto-notes/N1"
    with TestClient(app, base_url="http://localhost") as client:
        shown = client.get(f"{base(project)}/auto-runs/{first.number}").text
        wrong = client.post(f"{url}/must-read", data={"on": "false", **SHOWN, "auto_id": latest.id})
        off = client.post(f"{url}/must-read", data={"on": "false", **SHOWN, "auto_id": first.id})
        gone = client.post(f"{url}/delete", data={"edits": "0", "switches": "1", "auto_id": first.id})

    assert f'value="{first.id}"' in shown and "/auto-notes/N1/must-read" in shown
    assert (wrong.status_code, wrong.headers["HX-Trigger"]) == (409, "page-outdated")
    for answer in (off, gone):  # the list the page shows, not the latest run's empty one
        assert answer.status_code == 200 and "Plain" in answer.text
    assert notes.load().find("N1").status == "deleted"


@pytest.mark.parametrize("opted_in", [False, True])
def test_the_run_a_note_belongs_to_decides_who_may_release_it(tmp_path: Path, opted_in: bool) -> None:
    app, project, store, first, latest, notes = _two_runs(tmp_path)
    config = store.load_session(ALPHA)
    config.code_execution = True
    store.save_session(config)
    # Only the earlier run has the agent with code execution.
    latest.participants = [item for item in latest.participants if item.session_id != ALPHA]
    latest.participants += [replace(latest.participants[0], session_id="9" * 32, name="Gone")]
    store.save_auto_run(latest)
    if opted_in:
        set_lan_code_execution(app.state.settings.home, True)
    run = {"auto_id": first.id}
    with TestClient(app, base_url="http://localhost", client=("192.168.1.20", 5000)) as lan:
        plain = lan.post(f"{base(project)}/auto-notes/N2/delete", data={**SHOWN, **run})
        answers = [
            lan.post(f"{base(project)}/auto-notes/N1/must-read", data={"on": "false", **SHOWN, **run}),
            lan.post(f"{base(project)}/auto-notes/N1/must-read", data={"on": "true", "edits": "0", "switches": "1", **run}),
            lan.post(f"{base(project)}/auto-notes/N1/edit", data={"text": "New words"}),
            lan.post(f"{base(project)}/auto-notes/N1/delete", data={**SHOWN, **run}) if not opted_in else None,
            lan.post(f"{base(project)}/reset", data={"scope": "notes"}, follow_redirects=False),
        ]

    assert plain.status_code == 200
    assert [answer.status_code for answer in answers if answer is not None] == (
        [200, 200, 200, 303] if opted_in else [403] * 5)
    assert len(notes.load().notes) == (0 if opted_in else 2)


@pytest.mark.parametrize("change", [
    lambda notes: notes.edit("N1", "Other words"),
    lambda notes: notes.set_must_read("N1", False, edits=0, switches=0),
    lambda notes: [notes.set_must_read("N1", on, edits=0, switches=n) for n, on in enumerate((False, True, False))],
])
def test_a_page_that_shows_an_older_note_changes_nothing(tmp_path: Path, change) -> None:
    app, project, store = notes_app(tmp_path)
    record = seed_durable_auto(store, auto_id="a" * 32, status="stopped", publish=False)
    notes = NoteStore(store.root)
    notes.add("Hold", auto_run=record.number, must_read=True)
    change(notes)
    before = notes.load()
    url, run = f"{base(project)}/auto-notes/N1", {"auto_id": record.id}
    with TestClient(app, base_url="http://localhost") as client:
        answers = [client.post(f"{url}/delete", data={**SHOWN, **run})]
        if before.notes[0].switches != 1:  # one switch: the same click twice, which is no conflict
            answers.append(client.post(f"{url}/must-read", data={"on": "false", **SHOWN, **run}))

    for answer in answers:
        assert (answer.status_code, answer.headers["HX-Trigger"]) == (409, "page-outdated")
    assert notes.load() == before


def test_a_page_from_before_must_read_notes_cannot_delete_one(tmp_path: Path) -> None:
    app, project, _, first, _, notes = _two_runs(tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        held = client.post(f"{base(project)}/auto-notes/N1/delete")
        plain = client.post(f"{base(project)}/auto-notes/N2/delete")
        missing = client.post(f"{base(project)}/auto-notes/N9/delete", data={"auto_id": first.id})

    assert (held.status_code, plain.status_code, missing.status_code) == (409, 200, 404)
    assert notes.load().find("N1").status == "pending"


def test_a_copy_with_an_invalid_field_is_recovered_from_the_other(tmp_path: Path) -> None:
    notes = NoteStore(tmp_path)
    assert notes.load() == NoteBook()  # a new project has neither file
    _post(notes)
    good = notes.load()
    for path in (notes.history_path, notes.history_path.with_name(notes.history_path.name + ".bak")):
        path.write_text(path.read_text(encoding="utf-8").replace('"must_read": true', '"must_read": "yes"'), encoding="utf-8")
        if path == notes.history_path:
            assert notes.load() == good
    with pytest.raises(StorageError):
        notes.load()


@pytest.mark.parametrize("remove", [lambda notes: notes.clear(), lambda notes: notes.drop_runs({1}, 2)])
def test_a_removed_note_never_makes_the_list_look_older(tmp_path: Path, remove) -> None:
    notes = NoteStore(tmp_path)
    _post(notes)
    for switches, on in enumerate((False, True, False)):
        notes.set_must_read("N1", on, edits=0, switches=switches)
    shown = notes.load().revision
    remove(notes)
    emptied = notes.load().revision
    remove(notes)
    assert notes.load().revision == emptied  # nothing was taken out
    _post(notes)

    assert shown < emptied < notes.load().revision


@pytest.mark.parametrize("must_read, coded, status", [(True, True, 403), (False, True, 202), (True, False, 202)])
def test_a_new_run_from_the_lan_cannot_release_an_earlier_runs_note(
    tmp_path: Path, must_read: bool, coded: bool, status: int
) -> None:
    """Starting a run retires earlier runs' pending notes, so it releases them like deleting does."""

    app, project, store = notes_app(tmp_path)
    others = ["3" * 32, "4" * 32]
    for session_id in others:
        store.create_session(replace(store.load_session(ALPHA), id=session_id, name=f"Extra {session_id[0]}"))
    first = seed_durable_auto(store, auto_id="1" * 32, status="stopped", publish=False)
    config = store.load_session(ALPHA)
    config.code_execution = coded
    store.save_session(config)
    notes = NoteStore(store.root)
    notes.add("Hold", auto_run=first.number, must_read=must_read)
    with TestClient(app, base_url="http://localhost", client=("192.168.1.20", 5000)) as lan:
        started = lan.post(f"{base(project)}/auto-runs", data={
            "topic": "x", "participant_id": others, "agreement_policy": "all_agree", "max_cycles": "1",
            "turn_timeout_seconds": "60"})

    assert started.status_code == status, started.text
    assert notes.load().find("N1").status == ("pending" if status == 403 else "undelivered")


@pytest.mark.parametrize("settled", ["deleted", "delivered"])
def test_a_page_showing_a_settled_note_is_refreshed(tmp_path: Path, settled: str) -> None:
    app, project, store = notes_app(tmp_path)
    record = seed_durable_auto(store, auto_id="a" * 32, status="stopped", publish=False)
    notes = NoteStore(store.root)
    notes.add("Hold", auto_run=record.number, must_read=True)
    if settled == "deleted":
        notes.delete("N1")
    else:
        notes.record_delivery(record.number, ALPHA, ["N1"], {ALPHA})
    url, shown = f"{base(project)}/auto-notes/N1", {**SHOWN, "auto_id": record.id}
    with TestClient(app, base_url="http://localhost") as client:
        answers = [client.post(f"{url}/must-read", data={"on": "false", **shown}), client.post(f"{url}/delete", data=shown)]

    for answer in answers:
        assert (answer.status_code, answer.headers.get("HX-Trigger")) == (409, "page-outdated")
        assert f"already {settled}" in answer.text


@pytest.mark.parametrize("save", [
    lambda notes: notes.edit("N2", "Plain"),
    lambda notes: notes.mark_read(1, ALPHA, ["N1"]),
])
def test_a_save_after_recovery_does_not_spoil_the_good_copy(tmp_path: Path, save) -> None:
    notes = NoteStore(tmp_path)
    notes.add("Hold", auto_run=1, must_read=True)
    notes.add("Plain", auto_run=1)
    notes.set_must_read("N1", False, edits=0, switches=0)
    notes.set_must_read("N1", True, edits=0, switches=1)  # both copies hold both notes
    text = notes.history_path.read_text(encoding="utf-8")
    notes.history_path.write_text(text.replace('"must_read": true', '"must_read": "yes"'), encoding="utf-8")
    save(notes)
    notes.history_path.write_text("{", encoding="utf-8")

    assert [(note.text, note.must_read) for note in notes.load().notes] == [("Hold", True), ("Plain", False)]


def test_this_machine_can_clear_notes_when_a_run_cannot_be_read(tmp_path: Path) -> None:
    app, project, store, first, _, notes = _two_runs(tmp_path)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 5000)) as client:
        damaged = [path for path in (store.root / "auto-runs").rglob("config.json*") if first.id in path.read_text()]
        for path in damaged:
            path.write_text("{", encoding="utf-8")
        answer = client.post(f"{base(project)}/reset", data={"scope": "notes"}, follow_redirects=False)
    assert damaged and answer.status_code == 303
    assert notes.load().notes == []
