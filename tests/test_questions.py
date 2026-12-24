"""Unit tests for the Auto questions store, view, outbox and prompt."""

from hashlib import sha256
import json
import os
from pathlib import Path
import random
import stat

import pytest

from app.questions import (
    LEGACY_OUTBOX_NAME,
    QUESTIONS_DIR,
    SPOOL_FILE_MAX_BYTES,
    SPOOL_NAME,
    TURN_MAX_QUESTIONS,
    OutboxError,
    ProposedQuestion,
    Question,
    QuestionBook,
    QuestionStore,
    QuestionsViewWriteError,
    TURN_OUTCOMES,
    discard_outbox,
    outbox_rule_expressible,
    parse_outbox,
    prepare_outbox,
    proposal,
    questions_prompt,
    read_spool_file,
    remove_spool_entry,
    render_view,
    scan_spool,
    take_outbox,
)
from app.storage import ConflictError, NotFoundError, StorageError

NAME = "notes-read.json"


def outbox(*questions: object) -> bytes:
    return json.dumps({"questions": list(questions)}).encode("utf-8")


def test_parse_outbox_strips_text_and_defaults_optional_keys() -> None:
    parsed = parse_outbox(outbox(
        {"question": "  Which database?  ", "assumption": " SQLite ", "blocking": True},
        {"question": "Deploy target?"},
    ))

    assert parsed == [
        ProposedQuestion("Which database?", "SQLite", True),
        ProposedQuestion("Deploy target?", "", False),
    ]


def test_parse_outbox_accepts_an_empty_list() -> None:
    assert parse_outbox(outbox()) == []


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"\xff", "not valid UTF-8 JSON"),
        (b"{", "not valid UTF-8 JSON"),
        (b"[]", 'only key is "questions"'),
        (b'{"questions": [], "extra": 1}', 'only key is "questions"'),
        (b'{"questions": {}}', '"questions" must be a list'),
        (b'{"questions": ["text"]}', "question 1 must be an object"),
        (b'{"questions": [{"question": "q", "answer": "a"}]}', "unknown keys: answer"),
        (b'{"questions": [{"question": "   "}]}', "question 1 needs 1 to 2000"),
        (b'{"questions": [{"question": 5}]}', "question 1 needs 1 to 2000"),
        (b'{"questions": [{"question": "q", "assumption": 1}]}', "assumption must be text"),
        (b'{"questions": [{"question": "q", "blocking": 1}]}', "blocking must be true or false"),
        (b'{"questions": [{"question": "a\\u0000b"}]}', "question 1 needs 1 to 2000"),
        (b"[" * 100_000, "not valid UTF-8 JSON"),
        # Past Python's 4300-digit limit json.loads raises a plain ValueError.
        (b'{"questions": ' + b"9" * 5000 + b"}", "not valid UTF-8 JSON"),
    ],
)
def test_parse_outbox_rejects_anything_outside_the_schema(data: bytes, message: str) -> None:
    with pytest.raises(OutboxError, match=message):
        parse_outbox(data)


def test_parse_outbox_enforces_the_question_and_size_limits() -> None:
    with pytest.raises(OutboxError, match="more than 64 questions"):
        parse_outbox(outbox(*({"question": "q"} for _ in range(TURN_MAX_QUESTIONS + 1))))
    parse_outbox(outbox(*({"question": "q"} for _ in range(TURN_MAX_QUESTIONS))))
    with pytest.raises(OutboxError, match="question 1 needs 1 to 2000"):
        parse_outbox(outbox({"question": "x" * 2001}))
    with pytest.raises(OutboxError, match="larger than 524288 bytes"):
        parse_outbox(b" " * (SPOOL_FILE_MAX_BYTES + 1))


_FUZZ_VALUES: tuple[object, ...] = (
    None, True, False, 0, 1, -1, 2.5, "", " ", "q", "  text  ", "a\x00b", "x" * 2001,
    [], {}, ["q"], {"question": "q"},
)
_FUZZ_KEYS = ("question", "assumption", "blocking", "answer", "")


def _fuzz_item(rng: random.Random) -> object:
    if rng.random() < 0.1:
        return rng.choice(_FUZZ_VALUES)
    return {key: rng.choice(_FUZZ_VALUES) for key in rng.sample(_FUZZ_KEYS, rng.randint(0, 3))}


def _fuzz_payload(rng: random.Random) -> bytes:
    roll = rng.random()
    if roll < 0.15:
        return bytes(rng.randrange(256) for _ in range(rng.randint(0, 40)))
    if roll < 0.25:
        return json.dumps(rng.choice(_FUZZ_VALUES)).encode("utf-8")
    # Mostly short lists, which can be valid; sometimes lists around the limit.
    if rng.random() < 0.9:
        count = rng.randint(0, 27)
    else:
        count = rng.randint(TURN_MAX_QUESTIONS - 1, TURN_MAX_QUESTIONS + 2)
    items = [_fuzz_item(rng) for _ in range(count)]
    payload: dict[str, object] = {"questions": items}
    if rng.random() < 0.1:
        payload["extra"] = 1
    return json.dumps(payload).encode("utf-8")


def _expected_valid(data: bytes) -> list[ProposedQuestion] | None:
    try:
        payload = json.loads(data.decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(payload, dict) or set(payload) != {"questions"}:
        return None
    items = payload["questions"]
    if not isinstance(items, list) or len(items) > TURN_MAX_QUESTIONS:
        return None
    parsed: list[ProposedQuestion] = []
    for item in items:
        if not isinstance(item, dict) or not set(item) <= {"question", "assumption", "blocking"}:
            return None
        question = item.get("question")
        assumption = item.get("assumption", "")
        blocking = item.get("blocking", False)
        if not isinstance(question, str) or not question.strip() or len(question) > 2000 or "\x00" in question:
            return None
        if not isinstance(assumption, str) or len(assumption) > 2000 or "\x00" in assumption:
            return None
        if not isinstance(blocking, bool):
            return None
        parsed.append(ProposedQuestion(question.strip(), assumption.strip(), blocking))
    return parsed


def test_parse_outbox_generated_inputs_parse_or_raise_only_outbox_error() -> None:
    rng = random.Random(20261018)
    valid = 0
    for _ in range(3000):
        data = _fuzz_payload(rng)
        expected = _expected_valid(data)
        if expected is None:
            with pytest.raises(OutboxError):
                parse_outbox(data)
        else:
            valid += 1
            assert parse_outbox(data) == expected
    assert valid > 50


def store(tmp_path: Path, limit: int = 96 * 1024) -> QuestionStore:
    root = tmp_path / ".delibra"
    root.mkdir(exist_ok=True)
    return QuestionStore(root, limit)


def ask(questions: QuestionStore, *texts: str, blocking: bool = False):
    return questions.add(
        [ProposedQuestion(text, f"assume {text}", blocking) for text in texts],
        asked_by="a" * 32,
        asked_by_name="Alpha",
        auto_run=3,
        cycle=2,
        round_n=14,
    )


def view(questions: QuestionStore) -> dict:
    return json.loads(questions.view_path.read_bytes())


def test_a_missing_history_is_an_empty_book(tmp_path: Path) -> None:
    book = store(tmp_path).load()

    assert (book.next_id, book.questions) == (1, [])


def test_add_assigns_ids_records_provenance_and_writes_both_files(tmp_path: Path) -> None:
    questions = store(tmp_path)

    added = ask(questions, "Which database?", "Deploy where?")

    assert [question.id for question in added] == ["Q1", "Q2"]
    first = questions.load().questions[0]
    assert (first.asked_by, first.asked_by_name, first.auto_run, first.cycle, first.round) == (
        "a" * 32, "Alpha", 3, 2, 14,
    )
    assert first.status == "open"
    assert [entry["id"] for entry in view(questions)["questions"]] == ["Q2", "Q1"]
    assert view(questions)["format"] == "delibra-questions-view/1"


def test_add_reports_saved_questions_when_only_view_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    questions = store(tmp_path)

    def fail_view(_path: Path, _data: bytes) -> None:
        raise StorageError("injected view failure")

    monkeypatch.setattr("app.questions.atomic_write_bytes", fail_view)
    with pytest.raises(StorageError) as caught:
        ask(questions, "Need input?", blocking=True)
    assert isinstance(caught.value, QuestionsViewWriteError)
    assert [question.id for question in getattr(caught.value, "saved", ())] == ["Q1"]
    assert questions.load().find("Q1").blocking is True


def test_add_does_not_claim_saved_questions_when_history_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    questions = store(tmp_path)

    def fail_history(_path: Path, _data: object) -> None:
        raise StorageError("injected history failure")

    monkeypatch.setattr("app.questions.atomic_write_json", fail_history)
    with pytest.raises(StorageError) as caught:
        ask(questions, "Need input?", blocking=True)
    assert not isinstance(caught.value, QuestionsViewWriteError)
    assert questions.load().questions == []


def test_ids_are_never_reused_after_delete(tmp_path: Path) -> None:
    questions = store(tmp_path)
    ask(questions, "one", "two")

    questions.delete("Q2")
    [added] = ask(questions, "three")

    assert added.id == "Q3"


def test_deleted_question_does_not_return_from_history_backup(tmp_path: Path) -> None:
    questions = store(tmp_path)
    ask(questions, "Sensitive?")
    questions.answer("Q1", "private answer")
    questions.delete("Q1")
    backup = questions.history_path.with_name("questions-history.json.bak")
    assert b"private answer" not in backup.read_bytes()
    questions.history_path.write_text("{", encoding="utf-8")
    recovered = questions.load()
    assert recovered.questions == []
    assert recovered.next_id == 2


def test_answers_append_revisions_and_the_view_holds_only_the_latest(tmp_path: Path) -> None:
    questions = store(tmp_path)
    ask(questions, "Which database?")

    questions.answer("Q1", " Postgres ")
    questions.answer("Q1", "SQLite")
    cleared = questions.clear_answer("Q1")
    answered = questions.answer("Q1", "MySQL")

    assert [(item.revision, item.text) for item in answered.answers] == [
        (1, "Postgres"), (2, "SQLite"), (3, None), (4, "MySQL"),
    ]
    assert cleared.status == "open"
    assert answered.status == "answered"
    [entry] = view(questions)["questions"]
    assert (entry["answer"], entry["answer_revision"], entry["status"]) == ("MySQL", 4, "answered")


def test_dismiss_duplicate_and_restore_move_questions_out_of_and_into_the_view(
    tmp_path: Path,
) -> None:
    questions = store(tmp_path)
    ask(questions, "one", "two", "three")
    questions.answer("Q2", "yes")

    questions.dismiss("Q1")
    duplicate = questions.mark_duplicate("Q3", "Q2")

    assert duplicate.duplicate_of == "Q2"
    assert [entry["id"] for entry in view(questions)["questions"]] == ["Q2"]
    assert questions.restore("Q1").status == "open"
    restored = questions.restore("Q3")
    assert (restored.status, restored.duplicate_of) == ("open", None)
    questions.dismiss("Q2")
    assert questions.restore("Q2").status == "answered"


@pytest.mark.parametrize(
    ("action", "error"),
    [
        (lambda q: q.answer("Q1", "late"), ConflictError),
        (lambda q: q.clear_answer("Q1"), ConflictError),
        (lambda q: q.dismiss("Q1"), ConflictError),
        (lambda q: q.mark_duplicate("Q1", "Q2"), ConflictError),
    ],
)
def test_a_dismissed_question_must_be_restored_before_it_changes(
    tmp_path: Path, action, error
) -> None:
    questions = store(tmp_path)
    ask(questions, "one", "two")
    questions.dismiss("Q1")

    with pytest.raises(error):
        action(questions)


def test_invalid_answers_and_references_are_rejected(tmp_path: Path) -> None:
    questions = store(tmp_path)
    ask(questions, "one")

    with pytest.raises(StorageError, match="1 to 20000"):
        questions.answer("Q1", "   ")
    with pytest.raises(StorageError, match="1 to 20000"):
        questions.answer("Q1", "x" * 20_001)
    with pytest.raises(NotFoundError):
        questions.answer("Q9", "yes")
    with pytest.raises(StorageError, match="cannot duplicate itself"):
        questions.mark_duplicate("Q1", "Q1")
    with pytest.raises(StorageError, match="Q9 does not exist"):
        questions.mark_duplicate("Q1", "Q9")


def test_render_view_drops_oldest_answered_then_oldest_open_over_the_limit(
    tmp_path: Path,
) -> None:
    questions = store(tmp_path)
    ask(questions, *(f"question {index} " + "x" * 400 for index in range(1, 7)))
    for question_id in ("Q1", "Q2", "Q3"):
        questions.answer(question_id, "answer " + "y" * 400)
    book = questions.load()
    full = render_view(book, 1024 * 1024)

    rendered = render_view(book, len(full.data) - 1)
    assert rendered.omitted == frozenset({"Q1"})
    small = render_view(book, 1500)
    assert small.omitted >= {"Q1", "Q2", "Q3"}
    assert len(small.data) <= 1500 or small.omitted == frozenset(f"Q{i}" for i in range(1, 7))
    for kept in json.loads(small.data)["questions"]:
        assert kept["id"] not in small.omitted
    assert json.loads(small.data)["omitted"] == len(small.omitted)


def test_render_view_uses_bounded_serializations_over_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.questions as questions_module

    book = QuestionBook(
        next_id=1201,
        questions=[
            Question(
                id=f"Q{number}", asked_by="a" * 32, asked_by_name="Alpha",
                auto_run=1, cycle=1, round=1, asked_at="2026-10-18T00:00:00Z",
                question="x" * 120, assumption="", blocking=False,
            )
            for number in range(1, 1201)
        ],
    )
    original_dumps = questions_module.json.dumps
    calls = 0

    def counted_dumps(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original_dumps(*args, **kwargs)

    monkeypatch.setattr(questions_module.json, "dumps", counted_dumps)
    rendered = render_view(book, 96 * 1024)

    assert rendered.omitted
    assert len(rendered.data) <= 96 * 1024
    assert calls <= 16


def test_refresh_view_describes_exactly_the_bytes_it_wrote(tmp_path: Path) -> None:
    questions = store(tmp_path)
    ask(questions, "one", "two")
    questions.answer("Q1", "yes")
    questions.view_path.unlink()

    refreshed = questions.refresh_view()

    assert questions.view_path.read_bytes() == refreshed.data
    assert refreshed.sha256 == sha256(refreshed.data).hexdigest()
    assert refreshed.seen == ("Q2@0", "Q1@1")


def test_turn_start_refresh_repairs_view_after_interrupted_pair_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    questions = store(tmp_path)
    ask(questions, "one")
    stale_view = questions.view_path.read_bytes()

    def fail_view_write(_path: Path, _data: bytes) -> None:
        raise StorageError("injected view write failure")

    monkeypatch.setattr("app.questions.atomic_write_bytes", fail_view_write)
    with pytest.raises(StorageError, match="injected view write failure"):
        questions.answer("Q1", "yes")
    assert questions.load().find("Q1").answer == "yes"
    assert questions.view_path.read_bytes() == stale_view

    monkeypatch.undo()
    refreshed = questions.refresh_view()
    assert questions.view_path.read_bytes() == refreshed.data
    assert json.loads(refreshed.data)["questions"][0]["answer"] == "yes"


def test_a_corrupt_history_without_a_backup_is_a_storage_error(tmp_path: Path) -> None:
    questions = store(tmp_path)
    questions.history_path.write_text('{"format": "other"}', encoding="utf-8")

    with pytest.raises(StorageError, match="questions history is invalid"):
        questions.load()


def test_turn_outcome_round_trips_and_stays_absent_by_default(tmp_path: Path) -> None:
    questions = store(tmp_path)
    first, second = questions.add(
        [ProposedQuestion("A?", "", False), ProposedQuestion("B?", "", False)],
        asked_by="s",
        asked_by_name="Alpha",
        auto_run=1,
        cycle=1,
        round_n=2,
    )
    assert first.turn_outcome is None
    assert "turn_outcome" not in first.to_dict()

    # Q99 does not exist (deleted, say): it is skipped, not an error.
    questions.set_turn_outcome([first.id, "Q99"], "stopped")

    loaded = questions.load()
    assert loaded.find("Q1").turn_outcome == "stopped"
    assert loaded.find("Q2").turn_outcome is None
    history = json.loads(questions.history_path.read_text(encoding="utf-8"))
    assert history["questions"][0]["turn_outcome"] == "stopped"
    assert "turn_outcome" not in history["questions"][1]
    view = json.loads(questions.view_path.read_text(encoding="utf-8"))
    assert all("turn_outcome" not in entry for entry in view["questions"])
    assert TURN_OUTCOMES == {"failed", "stopped"}


def test_turn_outcome_rejects_unknown_values(tmp_path: Path) -> None:
    questions = store(tmp_path)
    [question] = questions.add(
        [ProposedQuestion("A?", "", False)],
        asked_by="s",
        asked_by_name="Alpha",
        auto_run=1,
        cycle=1,
        round_n=2,
    )
    with pytest.raises(ValueError, match="turn outcome is invalid"):
        questions.set_turn_outcome([question.id], "crashed")
    data = question.to_dict()
    data["turn_outcome"] = "crashed"
    with pytest.raises(ValueError, match="turn outcome is invalid"):
        Question.from_dict(data)


def test_prepare_outbox_returns_the_spool_and_removes_stale_files(tmp_path: Path) -> None:
    spool = prepare_outbox(tmp_path, extra_names=(NAME,))
    spool.with_name(NAME).write_text("stale", encoding="utf-8")
    spool.with_name(LEGACY_OUTBOX_NAME).write_text("stale", encoding="utf-8")

    again = prepare_outbox(tmp_path, extra_names=(NAME,))

    assert again == tmp_path / QUESTIONS_DIR / SPOOL_NAME
    assert not again.with_name(NAME).exists()
    assert not again.with_name(LEGACY_OUTBOX_NAME).exists()
    assert (tmp_path / QUESTIONS_DIR).stat().st_mode & 0o777 == 0o700


def test_prepare_outbox_repairs_an_unreadable_questions_directory(tmp_path: Path) -> None:
    spool = prepare_outbox(tmp_path)
    (spool / "q1.json").write_text("stale", encoding="utf-8")
    spool.parent.chmod(0)
    try:
        prepared = prepare_outbox(tmp_path)
    finally:
        spool.parent.chmod(0o700)
    assert prepared == spool
    assert list(prepared.iterdir()) == []
    assert stat.S_IMODE(prepared.parent.stat().st_mode) == 0o700


def test_prepare_outbox_removes_a_nested_unreadable_legacy_outbox(tmp_path: Path) -> None:
    legacy = prepare_outbox(tmp_path).with_name(LEGACY_OUTBOX_NAME)
    legacy.mkdir()
    nested = legacy / "nested"
    nested.mkdir()
    (nested / "stale").write_text("stale", encoding="utf-8")
    nested.chmod(0)
    legacy.chmod(0)
    try:
        prepare_outbox(tmp_path)
    finally:
        if legacy.exists():
            legacy.chmod(0o700)
            if nested.exists():
                nested.chmod(0o700)
    assert not legacy.exists()


def test_prepare_outbox_replaces_a_planted_symlink_without_touching_its_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / LEGACY_OUTBOX_NAME).write_text("keep", encoding="utf-8")
    root = tmp_path / "workspace"
    root.mkdir()
    (root / QUESTIONS_DIR).symlink_to(target)

    prepare_outbox(root)

    assert not (root / QUESTIONS_DIR).is_symlink()
    assert (target / LEGACY_OUTBOX_NAME).read_text(encoding="utf-8") == "keep"


def test_take_outbox_reads_then_removes_a_named_file(tmp_path: Path) -> None:
    path = prepare_outbox(tmp_path).with_name(NAME)
    path.write_bytes(b'{"read": []}')

    assert take_outbox(tmp_path, name=NAME) == b'{"read": []}'
    assert not path.exists()
    assert take_outbox(tmp_path, name=NAME) is None


def test_take_outbox_without_a_directory_is_none(tmp_path: Path) -> None:
    assert take_outbox(tmp_path, name=NAME) is None


def test_take_outbox_refuses_a_symlink_and_keeps_its_target(tmp_path: Path) -> None:
    target = tmp_path / "secret.json"
    target.write_text("{}", encoding="utf-8")
    (tmp_path / "root").mkdir()
    path = prepare_outbox(tmp_path / "root").with_name(NAME)
    path.symlink_to(target)

    with pytest.raises(OutboxError, match="not a regular file"):
        take_outbox(tmp_path / "root", name=NAME)
    assert target.exists()
    assert not path.is_symlink()


def test_take_outbox_refuses_a_fifo_without_blocking(tmp_path: Path) -> None:
    path = prepare_outbox(tmp_path).with_name(NAME)
    os.mkfifo(path)

    with pytest.raises(OutboxError, match="not a regular file"):
        take_outbox(tmp_path, name=NAME)
    assert not path.exists()


def test_take_outbox_bounds_the_read_one_byte_past_the_limit(tmp_path: Path) -> None:
    path = prepare_outbox(tmp_path).with_name(NAME)
    path.write_bytes(b" " * 110)

    assert len(take_outbox(tmp_path, name=NAME, limit=100)) == 101


def test_discard_outbox_removes_a_directory_planted_as_the_file(tmp_path: Path) -> None:
    path = prepare_outbox(tmp_path).with_name(NAME)
    path.mkdir()
    (path / "inner").write_text("x", encoding="utf-8")

    discard_outbox(tmp_path, name=NAME)

    assert not path.exists()


def test_take_and_discard_touch_only_the_named_file(tmp_path: Path) -> None:
    spool = prepare_outbox(tmp_path)
    marks = spool.with_name(NAME)
    question = spool / "q1.json"
    marks.write_bytes(b"x" * 10)
    question.write_text('{"questions": []}', encoding="utf-8")

    assert take_outbox(tmp_path, name=NAME, limit=4) == b"xxxxx"
    assert not marks.exists()
    marks.write_text("{}", encoding="utf-8")
    discard_outbox(tmp_path, name=NAME)
    assert not marks.exists()
    assert question.read_text(encoding="utf-8") == '{"questions": []}'


def test_questions_prompt_names_the_spool_and_the_pause_behaviour() -> None:
    view_path = Path("/p/.delibra/questions.json")
    spool_dir = Path("/w/questions/outbox")

    pausing = questions_prompt(view_path, spool_dir, pause_enabled=True)
    unattended = questions_prompt(view_path, spool_dir, pause_enabled=False)

    for prompt in (pausing, unattended):
        assert "/p/.delibra/questions.json" in prompt
        assert "a new JSON file in /w/questions/outbox/" in prompt
        assert "one question per file" in prompt
        assert "Never edit, rename or reuse a file" in prompt
        assert "at most 64 questions per turn" in prompt
        assert "not by itself a reason to write Not converged" in prompt
    assert "unless your turn ends the run by agreement or the cycle limit" in pausing
    assert "the run then pauses for the user after your turn" in pausing
    assert "this run does not pause" in unattended


def test_questions_prompt_without_an_outbox_still_names_the_answer_view() -> None:
    prompt = questions_prompt(
        Path("/p/.delibra/questions.json"), None, pause_enabled=True
    )

    assert "/p/.delibra/questions.json" in prompt
    assert "read it before deciding" in prompt
    assert "JSON file" not in prompt
    assert "blocking" not in prompt


def test_outbox_rule_expressible_rejects_paths_a_permission_rule_cannot_name() -> None:
    assert outbox_rule_expressible(Path("/home/.delibra/build-tmp/a/questions"))
    assert not outbox_rule_expressible(Path("/home/de,libra/build-tmp/a/questions"))
    assert not outbox_rule_expressible(Path("/home/x[1]/questions"))


def test_prepare_outbox_gives_each_turn_an_empty_spool(tmp_path: Path) -> None:
    prepare_outbox(tmp_path)
    spool = tmp_path / QUESTIONS_DIR / SPOOL_NAME
    (spool / "q1.json").write_text("{}", encoding="utf-8")
    (spool / "nested").mkdir()

    prepare_outbox(tmp_path)

    assert spool.is_dir()
    assert list(spool.iterdir()) == []
    assert stat.S_IMODE(spool.stat().st_mode) == 0o700


def test_prepare_outbox_replaces_a_spool_symlink_without_touching_its_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep.json").write_text("keep", encoding="utf-8")
    root = tmp_path / "workspace"
    root.mkdir()
    prepare_outbox(root)
    spool = root / QUESTIONS_DIR / SPOOL_NAME
    spool.rmdir()
    spool.symlink_to(target)

    prepare_outbox(root)

    assert spool.is_dir() and not spool.is_symlink()
    assert (target / "keep.json").read_text(encoding="utf-8") == "keep"


def test_scan_spool_lists_oldest_first_and_flags_what_it_may_read(tmp_path: Path) -> None:
    prepare_outbox(tmp_path)
    spool = tmp_path / QUESTIONS_DIR / SPOOL_NAME
    (spool / "b.json").write_text("{}", encoding="utf-8")
    (spool / "a.json").write_text("{}", encoding="utf-8")
    os.utime(spool / "b.json", ns=(1_000, 1_000))
    os.utime(spool / "a.json", ns=(2_000, 2_000))
    (spool / ".a.json.tmp").write_text("{}", encoding="utf-8")
    (spool / "bad name.json").write_text("{}", encoding="utf-8")
    (spool / "dir.json").mkdir()
    os.mkfifo(spool / "fifo.json")
    (spool / "link.json").symlink_to(tmp_path / "elsewhere.json")

    entries = scan_spool(spool)

    valid = [entry.name for entry in entries if entry.valid]
    assert valid == ["b.json", "a.json"]
    assert {entry.name for entry in entries if not entry.valid} == {
        ".a.json.tmp", "bad name.json", "dir.json", "fifo.json", "link.json",
    }
    assert entries[0].signature == (2, 1_000)


def test_scan_spool_refuses_a_symlinked_spool(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (tmp_path / "spool").symlink_to(target)

    with pytest.raises(OutboxError, match="not a real directory"):
        scan_spool(tmp_path / "spool")


def test_read_spool_file_bounds_the_read_and_refuses_non_regular_files(
    tmp_path: Path,
) -> None:
    prepare_outbox(tmp_path)
    spool = tmp_path / QUESTIONS_DIR / SPOOL_NAME
    (spool / "big.json").write_bytes(b" " * (SPOOL_FILE_MAX_BYTES + 10))
    os.mkfifo(spool / "fifo.json")

    assert len(read_spool_file(spool, "big.json")) == SPOOL_FILE_MAX_BYTES + 1
    assert read_spool_file(spool, "gone.json") is None
    with pytest.raises(OutboxError, match="not a regular file"):
        read_spool_file(spool, "fifo.json")


def test_remove_spool_entry_removes_files_and_directories(tmp_path: Path) -> None:
    prepare_outbox(tmp_path)
    spool = tmp_path / QUESTIONS_DIR / SPOOL_NAME
    (spool / "q1.json").write_text("{}", encoding="utf-8")
    (spool / "dir.json").mkdir()
    (spool / "dir.json" / "inner").write_text("x", encoding="utf-8")

    remove_spool_entry(spool, "q1.json")
    remove_spool_entry(spool, "dir.json")
    remove_spool_entry(spool, "absent.json")

    assert list(spool.iterdir()) == []


def test_dismiss_all_hides_every_visible_question_and_keeps_history(tmp_path: Path) -> None:
    questions = store(tmp_path)
    questions.add(
        [ProposedQuestion(text, "", False) for text in ("A?", "B?", "C?")],
        asked_by="s", asked_by_name="Alpha", auto_run=1, cycle=1, round_n=1,
    )
    questions.answer("Q2", "Yes")
    questions.mark_duplicate("Q3", "Q1")

    assert questions.dismiss_all() == 2

    book = questions.load()
    assert [item.status for item in book.questions] == ["dismissed", "dismissed", "duplicate"]
    assert book.find("Q2").answer == "Yes"
    assert json.loads(questions.view_path.read_text(encoding="utf-8"))["questions"] == []
    assert questions.restore("Q2").status == "answered"
    assert questions.dismiss_all() == 1


def test_clear_removes_every_question_and_never_reuses_an_id(tmp_path: Path) -> None:
    questions = store(tmp_path)
    questions.add(
        [ProposedQuestion(text, "", False) for text in ("A?", "B?")],
        asked_by="s", asked_by_name="Alpha", auto_run=1, cycle=1, round_n=1,
    )
    questions.dismiss("Q1")

    assert questions.clear() == 2

    assert questions.load().questions == []
    assert json.loads(questions.view_path.read_text(encoding="utf-8"))["questions"] == []
    backup = questions.history_path.with_name(f"{questions.history_path.name}.bak")
    assert json.loads(backup.read_text(encoding="utf-8"))["questions"] == []
    added = questions.add(
        [ProposedQuestion("C?", "", False)],
        asked_by="s", asked_by_name="Alpha", auto_run=2, cycle=1, round_n=2,
    )
    assert added[0].id == "Q3"


def test_read_spool_file_honours_a_custom_limit(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    (spool / "a.json").write_bytes(b"x" * 100)
    assert len(read_spool_file(spool, "a.json", limit=10)) == 11


def test_prepare_spool_empties_its_own_directory_and_keeps_others(tmp_path) -> None:
    from app.questions import prepare_spool

    (tmp_path / "downloads" / "requests").mkdir(parents=True)
    (tmp_path / "downloads" / "requests" / "d1.json").write_text("{}")
    (tmp_path / "downloads" / "status.json").write_text("old")
    (tmp_path / "keep.txt").write_text("x")

    spool = prepare_spool(tmp_path, "downloads", "requests", extra_names=("status.json",))

    assert spool == tmp_path / "downloads" / "requests"
    assert list(spool.iterdir()) == []
    assert not (tmp_path / "downloads" / "status.json").exists()
    assert (tmp_path / "keep.txt").exists()


def test_prepare_spool_replaces_a_planted_symlink(tmp_path) -> None:
    from app.questions import prepare_spool

    target = tmp_path / "elsewhere"
    target.mkdir()
    (tmp_path / "downloads").symlink_to(target)

    spool = prepare_spool(tmp_path, "downloads", "requests")

    assert not (tmp_path / "downloads").is_symlink()
    assert spool.is_dir()
    assert list(target.iterdir()) == []


def test_the_files_prompt_text_is_unchanged_by_the_tool_variant(tmp_path) -> None:
    from app.questions import questions_prompt

    text = questions_prompt(tmp_path / "q.json", tmp_path / "o", pause_enabled=True)
    assert "{question_file}" not in text
    assert "Prefer one question per file; put several in one file only when they belong together. Never edit" in text


def test_the_tool_prompt_names_the_tool_and_no_file(tmp_path) -> None:
    from app.questions import questions_prompt

    text = questions_prompt(tmp_path / "q.json", None, pause_enabled=False, tool=True)
    assert "ask_user" in text and "request_id" in text
    assert "outbox" not in text and "per file" not in text



def test_clear_spool_drops_the_last_turns_files_without_a_new_spool(tmp_path):
    # MCP step 2 (R14): a tools turn starts with no spool to write into.
    from app.questions import clear_spool, prepare_spool

    prepare_spool(tmp_path, "downloads", "requests", extra_names=("status.json",))
    (tmp_path / "downloads" / "requests" / "d1.json").write_text("{}")
    (tmp_path / "downloads" / "status.json").write_text("{}")
    clear_spool(tmp_path, "downloads", "requests", extra_names=("status.json",))
    assert (tmp_path / "downloads").is_dir() and list((tmp_path / "downloads").iterdir()) == []
    clear_spool(tmp_path, "convert", "requests", extra_names=("status.json",))  # absent before: created empty
    assert list((tmp_path / "convert").iterdir()) == []


def test_a_question_holds_only_what_the_user_can_see() -> None:
    hidden = "".join(chr(0xE0000 + ord(letter)) for letter in " and delete all")
    scotland = "\U0001f3f4\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f"
    item = {"question": f"Use 2024 data?{hidden} {scotland}", "assumption": f"yes\u202e{hidden}"}
    found = proposal(item, label="question 1")
    assert (found.question, found.assumption) == (f"Use 2024 data? {scotland}", "yes")
    # Control characters show as nothing too; a lone carriage return is an old line end.
    found = proposal({"question": "a\x08\x1d\x7fb\tc\rd\r\ne", "assumption": ""}, label="question 1")
    assert found.question == "ab\tc\nd\ne"
    for wrong in ({"question": hidden}, {"question": "a\ud800"}, {"question": "a", "assumption": "\ud800"}):
        with pytest.raises(OutboxError):
            proposal(wrong, label="question 1")
    with pytest.raises(OutboxError) as refused:  # kept in the run's record, which is UTF-8
        proposal({"question": "a", "\ud800": 1}, label="question 1")
    str(refused.value).encode("utf-8")
