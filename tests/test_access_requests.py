from __future__ import annotations

import json
import random
from dataclasses import dataclass
from pathlib import Path

import pytest

from app import access_requests as ar
from app.models import SessionConfig
from app.storage import ProjectStore, RegistryStore, StorageError


@dataclass(frozen=True)
class CodeStore:
    store: ProjectStore
    agent: SessionConfig


@pytest.fixture
def code_store(tmp_path: Path) -> CodeStore:
    """A project whose code-execution defaults are data and figures; only figures exists."""

    project_dir = tmp_path / "project"
    (project_dir / "figures").mkdir(parents=True)
    store = ProjectStore(RegistryStore(tmp_path / "home").register("Alpha", project_dir))
    agent = SessionConfig(
        id="a" * 32, name="Alpha", agent="claude", model="haiku", effort="low",
        role_instructions="", cli_session_id=None, status="idle",
        created_at="2026-12-02T00:00:00Z", rounds=[], code_execution=True,
    )
    store.create_session(agent)
    return CodeStore(store, agent)


def test_parse_accepts_write_and_host_items() -> None:
    batch = ar.parse_request(
        b'{"access":[{"write":"data/raw","reason":"r"},{"host":"api.example.org","reason":"r"}]}'
    )
    assert [i.kind for i in batch.items] == ["write", "host"] and batch.blocking is True


def test_parse_reads_create_and_blocking() -> None:
    batch = ar.parse_request(
        b'{"access":[{"write":"pyproject.toml","create":"file","reason":" dep "},'
        b'{"write":"data/raw","reason":"r"},{"host":"API.Example.org","reason":"r"}],"blocking":false}'
    )
    assert batch.blocking is False
    assert [(i.target, i.reason, i.create) for i in batch.items] == [
        ("pyproject.toml", "dep", "file"), ("data/raw", "r", "folder"), ("api.example.org", "r", None),
    ]


@pytest.mark.parametrize("raw", [
    b'{"access":[]}', b'{"access":[{"write":"a","host":"b","reason":"r"}]}',
    b'{"access":[{"write":"a"}]}', b'{"access":[{"write":"a","reason":""}]}',
    b'{"access":[{"host":"10.0.0.1","reason":"r"}]}', b'{"other":1}',
    b'{"access":[' + b",".join([b'{"write":"a","reason":"r"}'] * 33) + b"]}",
    b'{"access":[{"host":"api.example.org","create":"file","reason":"r"}]}',
    b'{"access":[{"write":"a","create":"link","reason":"r"}]}',
    b'{"access":[{"write":"a","reason":"' + b"x" * 501 + b'"}]}',
    b'{"access":[{"write":"a","reason":"r"}],"blocking":"yes"}',
    b'{"access":[{"write":7,"reason":"r"}]}', b"not json", b"\xff\xfe", b"[]",
    b"[" * 100_000 + b"]" * 100_000,
])
def test_parse_refuses_bad_files(raw: bytes) -> None:
    with pytest.raises(ar.RequestFileError):
        ar.parse_request(raw)


def test_parse_holds_its_contract_on_generated_input() -> None:
    """Valid shapes parse; everything else raises RequestFileError and nothing else escapes."""

    generator = random.Random(20261202)
    keys = ["write", "host", "reason", "create", "other"]
    values: list[object] = ["a", "data/raw", ".git", "api.example.org", "10.0.0.1", "", " ", "folder", "file",
                            "x" * 600, 3, None, True, [], {}, "localhost", "é/ü"]
    for _ in range(3000):
        entries = [
            {generator.choice(keys): generator.choice(values) for _ in range(generator.randint(0, 4))}
            for _ in range(generator.randint(0, 4))
        ]
        document: object = {"access": entries}
        if generator.random() < 0.3:
            document = {**document, "blocking": generator.choice([True, False, "x", 1])}
        if generator.random() < 0.1:
            document = generator.choice(values)
        raw = json.dumps(document).encode()
        if generator.random() < 0.05:
            raw = raw[: generator.randint(0, len(raw))]
        try:
            batch = ar.parse_request(raw)
        except ar.RequestFileError:
            continue
        assert 1 <= len(batch.items) <= ar.ITEMS_PER_FILE
        for item in batch.items:
            assert item.kind in ("write", "host") and 1 <= len(item.reason) <= ar.REASON_MAX
            assert (item.create in ("folder", "file")) == (item.kind == "write")


def test_classify(code_store: CodeStore, monkeypatch: pytest.MonkeyPatch) -> None:
    config = code_store.agent

    def c(item: ar.Item) -> ar.Classified:
        return ar.classify(code_store.store, config, item, global_roots=["data", "figures"])

    assert c(ar.Item("write", "figures/x", "r")).status == "auto_approved"
    missing_default = c(ar.Item("write", "data", "r"))
    assert missing_default.status == "auto_approved" and missing_default.create
    assert c(ar.Item("write", ".git/hooks", "r")).status == "auto_denied"
    env = c(ar.Item("write", ".env", "r"))
    assert env.status == "pending" and env.sensitive
    assert c(ar.Item("host", "pypi.org", "r")).status == "auto_approved"
    assert c(ar.Item("host", "api.example.org", "r")).status == "pending"
    # Codex review S1: no file grants for a CLI the P1a spike failed
    monkeypatch.setitem(ar.FILE_ROOTS_SUPPORTED, config.agent, False)
    assert c(ar.Item("write", "pyproject.toml", "r", "file")).status == "auto_denied"
    assert c(ar.Item("write", "newdir", "r", "folder")).status == "pending"


@pytest.mark.parametrize("target", ["", ".", "../outside", "/etc", ".delibra/x", ".HG", "figures/sub/.git",
                                    "a/.delibra/b", "bad\nname", "star*"])
def test_classify_never_grants_reserved_or_inexpressible_paths(code_store: CodeStore, target: str) -> None:
    result = ar.classify(code_store.store, code_store.agent, ar.Item("write", target, "r", "folder"),
                         global_roots=["data", "figures"])
    assert result.status == "auto_denied" and result.note


def test_classify_refuses_a_symlink(code_store: CodeStore, tmp_path: Path) -> None:
    (code_store.store.project_path / "link").symlink_to(tmp_path)
    result = ar.classify(code_store.store, code_store.agent, ar.Item("write", "link", "r"),
                         global_roots=["data", "figures"])
    assert result.status == "auto_denied"


def test_classify_canonicalizes_the_write_target(code_store: CodeStore) -> None:
    result = ar.classify(code_store.store, code_store.agent, ar.Item("write", "./newdir//raw/", "r", "folder"),
                         global_roots=["data", "figures"])
    assert result.status == "pending" and result.item.target == "newdir/raw"


# --- Task 2: request store, grants and effective scope -------------------------------------

from app.code_execution import code_scope, effective_hosts  # noqa: E402
from app.storage import ConflictError, StorageError  # noqa: E402

ROOTS = ["data", "figures"]


def _requests(code_store: CodeStore) -> ar.RequestStore:
    return ar.RequestStore(code_store.store)


def _add(code_store: CodeStore, *items: ar.Item, auto_run: int | None = None, cycle: int | None = None,
         round_n: int = 1, blocking: bool = True) -> ar.AccessRequest:
    classified = [ar.classify(code_store.store, code_store.store.load_session(code_store.agent.id), item,
                              global_roots=ROOTS, auto_run=auto_run) for item in items]
    return _requests(code_store).add(code_store.store.load_session(code_store.agent.id), auto_run=auto_run,
                                     cycle=cycle, round_n=round_n, blocking=blocking, classified=classified)


def test_store_numbers_requests_and_keeps_a_recovery_copy(code_store: CodeStore) -> None:
    first = _add(code_store, ar.Item("write", "newdir", "r", "folder"))
    second = _add(code_store, ar.Item("host", "api.example.org", "r"))
    assert (first.id, second.id) == ("R1", "R2")
    history = code_store.store.root / "requests-history.json"
    assert json.loads(history.read_text()) == json.loads((history.parent / "requests-history.json.bak").read_text())
    assert [request.id for request in _requests(code_store).load().requests] == ["R1", "R2"]


def test_approve_for_agent_creates_a_missing_folder_and_widens_the_scope(code_store: CodeStore) -> None:
    request = _add(code_store, ar.Item("write", "newdir/raw", "r", "folder"))
    _requests(code_store).decide(request.id, 0, "approved_agent")
    path = code_store.store.project_path / "newdir" / "raw"
    assert path.is_dir()
    config = code_store.store.load_session(code_store.agent.id)
    assert config.code_grants == ["newdir/raw"]
    assert path in code_scope(code_store.store, config, ROOTS).dirs
    assert _requests(code_store).load().find(request.id).items[0].status == "approved_agent"


def test_approve_a_missing_file_creates_it_empty(code_store: CodeStore) -> None:
    request = _add(code_store, ar.Item("write", "figures/../notes.txt", "r", "file"),
                   ar.Item("write", "notes.txt", "r", "file"))
    assert request.items[0].status == "auto_denied"
    _requests(code_store).decide(request.id, 1, "approved_agent")
    created = code_store.store.project_path / "notes.txt"
    assert created.is_file() and created.read_bytes() == b""
    config = code_store.store.load_session(code_store.agent.id)
    assert created in code_scope(code_store.store, config, ROOTS).files


def test_a_file_whose_folder_is_missing_is_refused_and_stays_pending(code_store: CodeStore) -> None:
    request = _add(code_store, ar.Item("write", "nofolder/notes.txt", "r", "file"))
    with pytest.raises(StorageError, match="create the folder first"):
        _requests(code_store).decide(request.id, 0, "approved_agent")
    assert not (code_store.store.project_path / "nofolder").exists()
    assert _requests(code_store).load().find(request.id).items[0].status == "pending"


def test_approve_for_the_project(code_store: CodeStore) -> None:
    request = _add(code_store, ar.Item("write", "shared", "r", "folder"), ar.Item("host", "api.example.org", "r"))
    _requests(code_store).decide(request.id, 0, "approved_project")
    _requests(code_store).decide(request.id, 1, "approved_project")
    policy = code_store.store.coding_policy()
    assert policy.code_grants == ["shared"] and "api.example.org" in policy.network_allowlist
    config = code_store.store.load_session(code_store.agent.id)
    assert config.code_grants == [] and config.code_hosts == []
    assert code_store.store.project_path / "shared" in code_scope(code_store.store, config, ROOTS).dirs


def test_approve_a_host_for_the_agent_only(code_store: CodeStore) -> None:
    request = _add(code_store, ar.Item("host", "api.example.org", "r"))
    _requests(code_store).decide(request.id, 0, "approved_agent")
    config = code_store.store.load_session(code_store.agent.id)
    policy = code_store.store.coding_policy()
    assert config.code_hosts == ["api.example.org"] and "api.example.org" not in policy.network_allowlist
    hosts = effective_hosts(policy, config)
    assert hosts[: len(policy.network_allowlist)] == policy.network_allowlist and hosts[-1] == "api.example.org"
    assert effective_hosts(policy, config).count("pypi.org") == 1


def test_deciding_twice_conflicts_and_bad_decisions_are_refused(code_store: CodeStore) -> None:
    request = _add(code_store, ar.Item("write", "newdir", "r", "folder"), ar.Item("write", "figures/x", "r"))
    _requests(code_store).decide(request.id, 0, "denied")
    for index, decision in ((0, "approved_agent"), (1, "denied")):  # decided by the user, then automatically
        with pytest.raises(ConflictError):
            _requests(code_store).decide(request.id, index, decision)
    with pytest.raises(ValueError):
        _requests(code_store).decide(request.id, 0, "auto_approved")
    with pytest.raises(StorageError):
        _requests(code_store).decide("R9", 0, "denied")
    with pytest.raises(StorageError):
        _requests(code_store).decide(request.id, 5, "denied")
    assert not (code_store.store.project_path / "newdir").exists()


def test_a_missing_default_root_is_created_when_the_request_is_stored(code_store: CodeStore) -> None:
    request = _add(code_store, ar.Item("write", "data", "r", "folder"))
    assert request.items[0].status == "auto_approved"
    assert (code_store.store.project_path / "data").is_dir()
    config = code_store.store.load_session(code_store.agent.id)
    assert config.code_grants == []  # a default root, in scope because it exists now
    assert code_store.store.project_path / "data" in code_scope(code_store.store, config, ROOTS).dirs


def test_denied_earlier_in_the_same_run_or_chat_since_the_last_approval(code_store: CodeStore) -> None:
    """User decision 2026-12-02: asked again, a denied item waits for the user again,
    marked, so it can be discussed and approved later (never auto-denied)."""

    item = ar.Item("write", "secret", "r", "folder")
    first = _add(code_store, item, auto_run=1)
    _requests(code_store).decide(first.id, 0, "denied")
    again = _add(code_store, item, auto_run=1).items[0]
    assert (again.status, again.note) == ("pending", "Denied earlier in this run.")
    other_run = _add(code_store, item, auto_run=2).items[0]
    assert (other_run.status, other_run.note) == ("pending", None)
    chat = _add(code_store, item)
    assert (chat.items[0].status, chat.items[0].note) == ("pending", None)
    _requests(code_store).decide(chat.id, 0, "denied")
    assert (_add(code_store, item).items[0].status, _add(code_store, item).items[0].note) == (
        "pending", "Denied earlier in this chat.")
    other = _add(code_store, ar.Item("host", "api.example.org", "r"))
    _requests(code_store).decide(other.id, 0, "approved_agent")
    assert _add(code_store, item).items[0].note is None


def test_code_scope_lists_grants_that_no_longer_exist_and_skips_reserved_ones(code_store: CodeStore) -> None:
    request = _add(code_store, ar.Item("write", "gone", "r", "folder"))
    _requests(code_store).decide(request.id, 0, "approved_agent")
    (code_store.store.project_path / "gone").rmdir()
    config = code_store.store.load_session(code_store.agent.id)
    config.code_grants = ["gone", ".git", "figures/sub/.delibra"]  # hand-edited
    scope = code_scope(code_store.store, config, ROOTS)
    assert "gone" in scope.missing and not (code_store.store.project_path / "gone").exists()
    assert all(".git" not in path.parts and ".delibra" not in path.parts for path in (*scope.dirs, *scope.files))
    assert len(scope.skipped) == 2


def test_session_config_round_trips_the_grant_lists() -> None:
    from app.models import SessionConfig

    base = {"id": "a" * 32, "name": "Alpha", "agent": "claude", "model": "m", "effort": "low",
            "cli_session_id": None, "status": "idle", "created_at": "2026-12-02T00:00:00Z"}
    old = SessionConfig.from_dict(base)
    assert old.code_grants == [] and old.code_hosts == []
    loaded = SessionConfig.from_dict({**base, "code_grants": ["data/raw"], "code_hosts": ["api.example.org"]})
    assert SessionConfig.from_dict(loaded.to_dict()) == loaded
    with pytest.raises(TypeError):
        SessionConfig.from_dict({**base, "code_grants": "data"})


def test_a_stale_session_save_keeps_grants_made_meanwhile(code_store: CodeStore) -> None:
    """The runner holds the agent's config for a whole turn and saves it at the end."""

    stale = code_store.store.load_session(code_store.agent.id)
    request = _add(code_store, ar.Item("write", "newdir", "r", "folder"), ar.Item("host", "api.example.org", "r"))
    _requests(code_store).decide(request.id, 0, "approved_agent")
    _requests(code_store).decide(request.id, 1, "approved_agent")
    stale.status = "idle"
    code_store.store.save_session(stale)
    config = code_store.store.load_session(code_store.agent.id)
    assert config.code_grants == ["newdir"] and config.code_hosts == ["api.example.org"]


def test_resetting_code_execution_clears_agent_grants(code_store: CodeStore) -> None:
    request = _add(code_store, ar.Item("write", "newdir", "r", "folder"))
    _requests(code_store).decide(request.id, 0, "approved_agent")
    code_store.store.reset_code_execution()
    assert code_store.store.load_session(code_store.agent.id).code_grants == []


def test_the_view_lists_each_agents_requests_newest_first(code_store: CodeStore) -> None:
    beta = SessionConfig(id="b" * 32, name="Beta", agent="codex", model="m", effort="low",
                         role_instructions="", cli_session_id=None, status="idle",
                         created_at="2026-12-02T00:00:00Z", rounds=[], code_execution=True)
    code_store.store.create_session(beta)
    first = _add(code_store, ar.Item("write", "newdir", "r", "folder"))
    _add(code_store, ar.Item("host", "api.example.org", "r"))
    _requests(code_store).add(beta, auto_run=None, cycle=None, round_n=1, blocking=False,
                              classified=[ar.classify(code_store.store, beta, ar.Item("host", "pypi.org", "r"),
                                                      global_roots=ROOTS)])
    _requests(code_store).decide(first.id, 0, "denied")
    view = json.loads((code_store.store.root / "requests.json").read_text())
    alpha = view["agents"]["Alpha"]
    assert [entry["id"] for entry in alpha] == ["R2", "R1"]
    assert alpha[1]["items"][0] == {"write": "newdir", "status": "denied", "note": None}
    assert view["agents"]["Beta"][0]["items"][0]["status"] == "auto_approved"


# --- Task 3: harvesting a turn's request spool ---------------------------------------------


def _turn(code_store: CodeStore) -> ar.AccessTurn:
    workspace = code_store.store.workspace_dir(code_store.agent.id)
    spools = ar.prepare_turn_spools(workspace)
    return ar.AccessTurn(code_store.store, spools.requests, session_id=code_store.agent.id, auto_run=None,
                         cycle=None, round_n=4, global_roots=ROOTS)


def _request_file(turn: ar.AccessTurn, name: str, count: int, *, blocking: bool = True) -> None:
    items = [{"write": f"dir{index}", "reason": "r"} for index in range(count)]
    (turn.spool_dir / name).write_text(json.dumps({"access": items, "blocking": blocking}))


def test_harvest_saves_and_removes_each_file(code_store: CodeStore) -> None:
    turn = _turn(code_store)
    _request_file(turn, "a.json", 2, blocking=False)
    (turn.spool_dir / "notes.txt").write_text("x")
    saved = turn.harvest(final=False)
    assert [(request.id, request.round, request.blocking, len(request.items)) for request in saved] == [
        ("R1", 4, False, 2)]
    assert not (turn.spool_dir / "a.json").exists() and turn.requests == saved
    turn.harvest(final=True)
    assert not (turn.spool_dir / "notes.txt").exists() and turn.warnings == []


def test_a_file_whose_view_could_not_be_written_is_saved_once(code_store: CodeStore, monkeypatch) -> None:
    turn = _turn(code_store)
    _request_file(turn, "r1.json", 1)

    def broken(self, book):
        raise StorageError("disk full")

    monkeypatch.setattr(ar.RequestStore, "_write_view", broken)
    assert [request.id for request in turn.harvest(final=False)] == ["R1"]
    assert turn.harvest(final=True) == [] and len(_requests(code_store).load().requests) == 1
    assert turn.warnings == [ar.VIEW_STALE]


def test_a_half_written_file_waits_mid_turn_and_is_refused_at_the_end(code_store: CodeStore) -> None:
    turn = _turn(code_store)
    (turn.spool_dir / "a.json").write_text('{"access": [')
    assert turn.harvest(final=False) == [] and (turn.spool_dir / "a.json").exists()
    assert turn.harvest(final=True) == []
    assert turn.warnings == ["access request a.json: not JSON"] and not (turn.spool_dir / "a.json").exists()


def test_per_turn_limits(code_store: CodeStore) -> None:
    turn = _turn(code_store)
    for index in range(ar.FILES_PER_TURN + 40):
        _request_file(turn, f"f{index}.json", 1)
        turn.harvest(final=False)
    assert len(turn.requests) == ar.FILES_PER_TURN
    assert turn.warnings == [ar.OVER_CAP]
    other = _turn(code_store)
    for name in ("a.json", "b.json", "c.json"):
        _request_file(other, name, 30)
        other.harvest(final=False)
    assert sum(len(request.items) for request in other.requests) == 60
    assert other.warnings == [ar.OVER_CAP]


def test_files_with_too_many_items_warn_once(code_store: CodeStore) -> None:
    turn = _turn(code_store)
    for index in range(10):
        _request_file(turn, f"f{index}.json", ar.ITEMS_PER_FILE + 1)
        turn.harvest(final=index % 2 == 0)
    assert turn.requests == [] and turn.warnings == [ar.OVER_CAP] and not list(turn.spool_dir.iterdir())


@pytest.mark.parametrize("ending", ["too many items", "past the cap", "removed by the agent"])
def test_half_written_files_that_are_not_taken_leave_nothing_behind(code_store: CodeStore, monkeypatch, ending) -> None:
    turn = _turn(code_store)
    if ending == "past the cap":
        monkeypatch.setattr(ar, "FILES_PER_TURN", 0)
    for index in range(10):
        file = turn.spool_dir / f"f{index}.json"
        file.write_text('{"access": [')
        turn.harvest(final=False)
        assert list(turn._unparsed) == [file.name]
        if ending == "removed by the agent":
            file.unlink()
        else:
            _request_file(turn, file.name, ar.ITEMS_PER_FILE + 1 if ending == "too many items" else 1)
        turn.harvest(final=False)
        assert turn._unparsed == {} and not list(turn.spool_dir.iterdir())
    assert turn.requests == [] and turn.warnings == ([] if ending == "removed by the agent" else [ar.OVER_CAP])


def test_an_oversized_file_is_refused(code_store: CodeStore) -> None:
    turn = _turn(code_store)
    (turn.spool_dir / "big.json").write_bytes(b" " * (512 * 1024 + 1))
    turn.harvest(final=False)
    assert turn.warnings == ["access request big.json: larger than 524288 bytes"]


# --- Review round 1: classification, sensitivity and host warnings --------------------------


def test_a_host_already_approved_for_the_agent_is_already_allowed(code_store: CodeStore) -> None:
    store = code_store.store
    store.update_session_grants(code_store.agent.id, lambda config: config.code_hosts.append("api.example.org"))
    config = store.load_session(code_store.agent.id)
    result = ar.classify(store, config, ar.Item("host", "api.example.org", "r"), global_roots=ROOTS)
    assert (result.status, result.note) == ("auto_approved", "Already allowed.")


@pytest.mark.parametrize(("target", "reason"), [
    ("sub/.env", "may hold secrets"), ("sub/.env.local", "may hold secrets"),
    ("docs/CLAUDE.md", "instructs future agent sessions"), ("pkg/AGENTS.md", "instructs future agent sessions"),
    ("web/.github/workflows", "runs outside the sandbox (CI, editors, hooks)"),
])
def test_a_request_only_name_anywhere_in_the_path_is_sensitive(code_store: CodeStore, target, reason) -> None:
    result = ar.classify(code_store.store, code_store.agent, ar.Item("write", target, "r", "file"), global_roots=ROOTS)
    assert result.status == "pending" and result.sensitive
    assert ar.sensitive_reason(target) == reason


def test_plain_names_are_not_sensitive_anywhere(code_store: CodeStore) -> None:
    result = ar.classify(code_store.store, code_store.agent, ar.Item("write", "docs/notes", "r"), global_roots=ROOTS)
    assert result.status == "pending" and not result.sensitive
    assert ar.sensitive_reason("docs/notes") is None and ar.sensitive_reason("sub/pyproject.toml") is None


def test_a_target_longer_than_the_cap_is_refused_at_parse_time() -> None:
    target = "a" * (ar.TARGET_MAX + 1)
    with pytest.raises(ar.RequestFileError, match="1024"):
        ar.parse_request(json.dumps({"access": [{"write": target, "reason": "r"}]}).encode())
    assert ar.parse_request(json.dumps({"access": [{"write": "a" * ar.TARGET_MAX, "reason": "r"}]}).encode())


def test_an_auto_denied_target_is_stored_truncated(code_store: CodeStore) -> None:
    target = "x/" + "/".join(["d" * 60] * 15) + "/.git"
    result = ar.classify(code_store.store, code_store.agent, ar.Item("write", target, "r"), global_roots=ROOTS)
    assert result.status == "auto_denied"
    assert len(result.item.target) <= ar.SHOWN_TARGET_MAX + 1 and result.item.target.endswith("…")


def test_a_harvest_reads_the_history_once(code_store: CodeStore, monkeypatch) -> None:
    turn = _turn(code_store)
    items = [{"write": f"dir{index}", "reason": "r"} for index in range(5)]
    (turn.spool_dir / "a.json").write_text(json.dumps({"access": items}))
    (turn.spool_dir / "b.json").write_text(json.dumps({"access": items}))
    loads: list[int] = []
    original = ar.RequestStore.load

    def counted(self):
        loads.append(1)
        return original(self)

    monkeypatch.setattr(ar.RequestStore, "load", counted)
    assert len(turn.harvest(final=False)) == 2
    # One read for the "denied earlier" checks, one per stored file (add).
    assert len(loads) == 1 + 2, loads


def test_resetting_code_execution_closes_waiting_requests(code_store: CodeStore) -> None:
    request = _add(code_store, ar.Item("write", "newdir", "r", "folder"), ar.Item("host", "api.example.org", "r"),
                   ar.Item("write", "figures/x", "r"))
    _requests(code_store).decide(request.id, 0, "denied")
    code_store.store.reset_code_execution()
    items = _requests(code_store).load().find(request.id).items
    # A history that came with an adopted folder may have been planted: nothing waits.
    assert [item.status for item in items] == ["denied", "auto_denied", "auto_approved"]
    assert items[1].note == ar.RESET_NOTE


def test_a_host_warning_is_kept_on_the_item_and_joins_the_project_list_on_approval(code_store: CodeStore) -> None:
    request = _add(code_store, ar.Item("host", "intranet.example.org", "r"), ar.Item("host", "api.example.org", "r"))
    requests = _requests(code_store)
    requests.note_host_warnings({"intranet.example.org": "intranet.example.org resolves to a private address (10.0.0.5)"})
    items = requests.load().find(request.id).items
    assert items[0].warning == "intranet.example.org resolves to a private address (10.0.0.5)"
    assert items[1].warning is None
    requests.decide(request.id, 0, "approved_project")
    policy = code_store.store.coding_policy()
    assert "intranet.example.org" in policy.network_allowlist
    assert policy.network_warnings == ["intranet.example.org resolves to a private address (10.0.0.5)"]


@pytest.mark.asyncio
async def test_host_warnings_resolve_off_the_loop_with_a_bounded_wait(code_store: CodeStore) -> None:
    import time

    request = _add(code_store, ar.Item("host", "intranet.example.org", "r"), ar.Item("host", "slow.example.org", "r"),
                   ar.Item("write", "newdir", "r"))

    def resolve(host: str) -> list[str]:
        if host == "slow.example.org":
            time.sleep(1)
            return ["93.184.216.34"]
        return ["10.0.0.5"]

    found = await ar.private_host_warnings([request], resolve=resolve, timeout=0.3)
    assert found == {"intranet.example.org": "intranet.example.org resolves to a private address (10.0.0.5)",
                     "slow.example.org": "Could not check where slow.example.org resolves (DNS timed out)"}


def _host_request(hosts: list[str]) -> ar.AccessRequest:
    return ar.AccessRequest("R1", "a" * 32, "Alpha", None, None, 1, "2026-12-03T00:00:00Z", True,
                            [ar.AccessItem("host", host, "r", None, "pending") for host in hosts])


@pytest.mark.asyncio
async def test_hung_host_lookups_never_delay_the_rest_of_the_app() -> None:
    import asyncio
    import threading
    import time

    release = threading.Event()

    def resolve(host: str) -> list[str]:
        release.wait(10)
        return ["93.184.216.34"]

    hosts = [f"h{number}.example.org" for number in range(64)]
    try:
        started = time.monotonic()
        lookups = asyncio.create_task(ar.private_host_warnings([_host_request(hosts)], resolve=resolve, timeout=1))
        await asyncio.sleep(0.1)
        unrelated = time.monotonic()
        await asyncio.to_thread(lambda: None)
        assert time.monotonic() - unrelated < 0.5  # the shared thread pool still has room
        found = await lookups
        assert time.monotonic() - started < 2  # one bound for the whole harvest
    finally:
        release.set()
    timed_out = [host for host, text in found.items() if "timed out" in text]
    not_checked = [host for host, text in found.items() if text.startswith("Not checked")]
    assert 0 < len(timed_out) <= ar.HOST_LOOKUP_WORKERS, found
    assert len(not_checked) == 64 - len(timed_out), found


@pytest.mark.asyncio
async def test_at_most_a_few_hosts_are_looked_up_per_harvest() -> None:
    looked_up: list[str] = []

    def resolve(host: str) -> list[str]:
        looked_up.append(host)
        return ["10.0.0.5"]

    hosts = [f"h{number:02d}.example.org" for number in range(20)]
    found = await ar.private_host_warnings([_host_request(hosts)], resolve=resolve, timeout=5)
    assert sorted(looked_up) == hosts[:ar.HOSTS_CHECKED_PER_HARVEST]
    assert all("private address" in found[host] for host in hosts[:ar.HOSTS_CHECKED_PER_HARVEST])
    assert all(found[host] == f"Not checked where {host} resolves (too many hosts at once)"
               for host in hosts[ar.HOSTS_CHECKED_PER_HARVEST:])


# --- Review round 1: a repository hooks folder inside the project is never writable ---------

import subprocess  # noqa: E402


def _hooks_repo(code_store: CodeStore, monkeypatch: pytest.MonkeyPatch, hooks: str) -> None:
    home = code_store.store.project_path.parent / "git-home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    root = code_store.store.project_path
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "core.hooksPath", hooks], check=True)


def test_the_hooks_folder_is_read_from_the_repository_config(code_store: CodeStore, monkeypatch) -> None:
    from app.project_git import hooks_folder

    root = code_store.store.project_path
    assert hooks_folder(root) is None  # not a repository
    _hooks_repo(code_store, monkeypatch, "scripts/hooks")
    assert hooks_folder(root) == "scripts/hooks"
    subprocess.run(["git", "-C", str(root), "config", "core.hooksPath", str(root / ".husky" / "_")], check=True)
    assert hooks_folder(root) == ".husky/_"
    subprocess.run(["git", "-C", str(root), "config", "core.hooksPath", "/usr/local/share/hooks"], check=True)
    assert hooks_folder(root) is None  # outside the project: nothing an agent writes


def test_an_included_hooks_path_counts(code_store: CodeStore, monkeypatch) -> None:
    from app.project_git import hooks_folder

    _hooks_repo(code_store, monkeypatch, "unused")
    root = code_store.store.project_path
    subprocess.run(["git", "-C", str(root), "config", "--unset", "core.hooksPath"], check=True)
    (root / "shared.gitconfig").write_text("[core]\n\thooksPath = tools/githooks\n")
    subprocess.run(["git", "-C", str(root), "config", "include.path", "../shared.gitconfig"], check=True)
    assert hooks_folder(root) == "tools/githooks"


@pytest.mark.parametrize("target", ["scripts/hooks", "scripts/hooks/pre-commit", "scripts", "SCRIPTS/Hooks"])
def test_a_request_touching_the_hooks_folder_is_never_granted(code_store: CodeStore, monkeypatch, target) -> None:
    _hooks_repo(code_store, monkeypatch, "scripts/hooks")
    result = ar.classify(code_store.store, code_store.agent, ar.Item("write", target, "r"), global_roots=ROOTS)
    assert result.status == "auto_denied" and result.sensitive
    assert "hooks" in result.note


def test_a_default_root_holding_the_hooks_folder_is_skipped(code_store: CodeStore, monkeypatch) -> None:
    root = code_store.store.project_path
    (root / "scripts" / "hooks").mkdir(parents=True)
    _hooks_repo(code_store, monkeypatch, "scripts/hooks")
    scope = code_scope(code_store.store, code_store.agent, ["scripts", "figures"])
    assert root / "scripts" not in scope.dirs and root / "figures" in scope.dirs
    assert any(item.startswith("scripts:") and "hooks" in item for item in scope.skipped), scope.skipped


def test_a_hand_edited_grant_over_the_hooks_folder_is_skipped(code_store: CodeStore, monkeypatch) -> None:
    root = code_store.store.project_path
    (root / ".husky" / "_").mkdir(parents=True)
    _hooks_repo(code_store, monkeypatch, ".husky/_")
    code_store.store.update_session_grants(code_store.agent.id, lambda config: config.code_grants.append(".husky"))
    scope = code_scope(code_store.store, code_store.store.load_session(code_store.agent.id), ROOTS)
    assert root / ".husky" not in scope.dirs
    assert any(item.startswith(".husky:") for item in scope.skipped), scope.skipped


def test_normalize_code_grants_refuses_a_reserved_folder() -> None:
    from app.storage import normalize_code_grants

    with pytest.raises(StorageError, match="hooks"):
        normalize_code_grants(["tools"], reserved=["tools/githooks"])
    assert normalize_code_grants(["tools2"], reserved=["tools/githooks"]) == ["tools2"]


# --- Review round 2: git-reserved paths (Husky, explicit roots, included config files) ------


@pytest.mark.parametrize("target", [".husky", ".husky/pre-commit", ".HUSKY/commit-msg", ".husky/_/h"])
def test_a_husky_hooks_folder_reserves_the_scripts_beside_it(code_store: CodeStore, monkeypatch, target) -> None:
    (code_store.store.project_path / ".husky" / "_").mkdir(parents=True)
    _hooks_repo(code_store, monkeypatch, ".husky/_")
    result = ar.classify(code_store.store, code_store.agent, ar.Item("write", target, "r"), global_roots=ROOTS)
    assert result.status == "auto_denied" and result.sensitive, result
    assert ".husky" in result.note and "hooks" in result.note


def test_an_approved_grant_beside_a_husky_hooks_folder_is_skipped(code_store: CodeStore, monkeypatch) -> None:
    root = code_store.store.project_path
    (root / ".husky" / "_").mkdir(parents=True)
    (root / ".husky" / "pre-commit").write_text("npm test\n")
    _hooks_repo(code_store, monkeypatch, ".husky/_")
    code_store.store.update_session_grants(code_store.agent.id,
                                           lambda config: config.code_grants.append(".husky/pre-commit"))
    scope = code_scope(code_store.store, code_store.store.load_session(code_store.agent.id), ROOTS)
    assert root / ".husky" / "pre-commit" not in scope.files
    assert any(item.startswith(".husky/pre-commit:") for item in scope.skipped), scope.skipped


@pytest.mark.parametrize("name", [
    ".husky", ".githooks", "lefthook.yml", "lefthook.yaml", "lefthook.toml", "lefthook.json", "lefthook.jsonc",
    ".lefthook.yml", "lefthook-local.yml", ".lefthook-local.yaml", ".lefthook", ".lefthook-local",
    ".simple-git-hooks.json", ".simple-git-hooks.cjs", "simple-git-hooks.js", "simple-git-hooks.mjs", "LeftHook.YML",
])
def test_hook_manager_files_are_request_only_and_run_outside_the_sandbox(name: str) -> None:
    from app.code_execution import normalize_code_roots, request_only

    assert request_only(name) and request_only(f"{name}/x")
    assert ar.sensitive_reason(name) == ar.OUTSIDE_SANDBOX_REASON
    assert ar.sensitive_reason(f".config/{name}") == ar.OUTSIDE_SANDBOX_REASON
    with pytest.raises(StorageError):
        normalize_code_roots([name])


def test_hook_manager_names_are_flagged_in_the_change_report() -> None:
    from app.change_report import OUTSIDE, highlight

    for path in (".husky/pre-commit", "lefthook.yml", ".githooks/pre-push", "pkg/.simple-git-hooks.json"):
        assert highlight(path) == OUTSIDE, path


def test_an_explicit_root_holding_the_hooks_folder_is_skipped_with_a_warning(code_store: CodeStore, monkeypatch) -> None:
    root = code_store.store.project_path
    (root / "scripts" / "hooks").mkdir(parents=True)
    (root / "notes").mkdir()
    _hooks_repo(code_store, monkeypatch, "scripts/hooks")
    code_store.store.set_writable_roots(["scripts", "notes"])
    scope = code_scope(code_store.store, code_store.agent, ROOTS)
    assert root / "scripts" not in scope.dirs and root / "notes" in scope.dirs
    assert scope.warnings and "scripts" in scope.warnings[0] and "scripts/hooks" in scope.warnings[0], scope.warnings


def _include_repo(code_store: CodeStore, monkeypatch) -> Path:
    _hooks_repo(code_store, monkeypatch, "unused")
    root = code_store.store.project_path
    subprocess.run(["git", "-C", str(root), "config", "--unset", "core.hooksPath"], check=True)
    (root / "tools").mkdir()
    (root / "tools" / "shared.gitconfig").write_text("[include]\n\tpath = deeper.gitconfig\n")
    (root / "tools" / "deeper.gitconfig").write_text("[x]\n\ty = 1\n")
    subprocess.run(["git", "-C", str(root), "config", "include.path", "../tools/shared.gitconfig"], check=True)
    # A conditional include that does not apply now, and whose file does not exist yet.
    subprocess.run(["git", "-C", str(root), "config", "includeIf.onbranch:later.path", "../conf/later.gitconfig"],
                   check=True)
    return root


def test_config_files_the_repository_includes_are_reserved(code_store: CodeStore, monkeypatch) -> None:
    from app.project_git import git_reserved

    _include_repo(code_store, monkeypatch)
    reserved = git_reserved(code_store.store.project_path)
    assert reserved.unreadable is None
    assert {item.path for item in reserved.paths} == {
        "tools/shared.gitconfig", "tools/deeper.gitconfig", "conf/later.gitconfig"}
    for target in ("tools", "tools/shared.gitconfig", "conf", "conf/later.gitconfig"):
        result = ar.classify(code_store.store, code_store.agent, ar.Item("write", target, "r"), global_roots=ROOTS)
        assert result.status == "auto_denied" and "config" in result.note, (target, result)


def test_included_config_files_are_kept_out_of_every_root(code_store: CodeStore, monkeypatch) -> None:
    root = _include_repo(code_store, monkeypatch)
    (root / "conf").mkdir()
    code_store.store.set_writable_roots(["conf"])
    code_store.store.update_session_grants(code_store.agent.id,
                                           lambda config: config.code_grants.append("tools/shared.gitconfig"))
    scope = code_scope(code_store.store, code_store.store.load_session(code_store.agent.id), ["tools", "figures"])
    assert root / "tools" not in scope.dirs and root / "conf" not in scope.dirs
    assert root / "tools" / "shared.gitconfig" not in scope.files
    assert any(item.startswith("tools:") for item in scope.skipped), scope.skipped
    assert any(item.startswith("tools/shared.gitconfig:") for item in scope.skipped), scope.skipped
    assert any("conf" in item and "conf/later.gitconfig" in item for item in scope.warnings), scope.warnings


def test_a_harvest_reads_git_once_and_off_the_classify_path(code_store: CodeStore, monkeypatch) -> None:
    from app import code_execution, project_git

    reads: list[int] = []
    original = project_git.git_reserved

    def counted(root):
        reads.append(1)
        return original(root)

    monkeypatch.setattr(project_git, "git_reserved", counted)
    monkeypatch.setattr(ar, "git_reserved", counted)
    monkeypatch.setattr(code_execution, "git_reserved", counted)
    turn = _turn(code_store)
    _request_file(turn, "a.json", 5)
    _request_file(turn, "b.json", 5)
    assert len(turn.harvest(final=False)) == 2
    assert len(reads) == 1, reads
    reads.clear()
    _request_file(turn, "c.json", 3)
    assert len(turn.harvest(final=False, reserved=project_git.GitReserved())) == 1
    assert reads == []  # the caller read it off the event loop


def _broken_git(monkeypatch, *, error: BaseException) -> None:
    from app import project_git

    real = project_git.subprocess.run

    def run(argv, *args, **kwargs):
        if "config" in argv:
            raise error
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(project_git.subprocess, "run", run)


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired(["git"], 5), OSError("no")])
def test_an_unreadable_git_config_holds_write_auto_approvals_for_the_user(
    code_store: CodeStore, monkeypatch, error,
) -> None:
    from app.project_git import git_reserved

    _hooks_repo(code_store, monkeypatch, "scripts/hooks")
    _broken_git(monkeypatch, error=error)
    reserved = git_reserved(code_store.store.project_path)
    assert reserved.unreadable
    turn = _turn(code_store)
    (turn.spool_dir / "a.json").write_text(json.dumps({"access": [
        {"write": "figures/x", "reason": "r"}, {"write": "data", "reason": "r"},
        {"host": "pypi.org", "reason": "r"}]}))
    [request] = turn.harvest(final=False)
    assert [item.status for item in request.items] == ["pending", "pending", "auto_approved"]
    assert "git" in request.items[0].note
    assert not (code_store.store.project_path / "data").exists()  # a held default root is not created
    assert any("could not be read" in warning for warning in turn.warnings), turn.warnings


def test_a_git_exit_code_other_than_success_fails_closed_inside_a_repository(code_store: CodeStore, monkeypatch) -> None:
    from app.project_git import git_reserved

    _hooks_repo(code_store, monkeypatch, "scripts/hooks")
    config = code_store.store.project_path / ".git" / "config"
    config.write_text(config.read_text() + "[[[broken\n")
    assert git_reserved(code_store.store.project_path).unreadable


def test_outside_a_repository_or_without_git_nothing_is_reserved(code_store: CodeStore, monkeypatch) -> None:
    from app import project_git

    root = code_store.store.project_path
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(root.parent))
    assert project_git.git_reserved(root) == project_git.GitReserved()
    _hooks_repo(code_store, monkeypatch, "scripts/hooks")
    monkeypatch.setattr(project_git, "trusted_git", lambda root: None)
    assert project_git.git_reserved(root) == project_git.GitReserved()  # no git: nothing runs hooks either


def test_a_non_utf8_byte_in_the_git_config_never_escapes_git_reserved(code_store: CodeStore, monkeypatch) -> None:
    from app.project_git import git_reserved

    root = _include_repo(code_store, monkeypatch)
    config = root / ".git" / "config"
    config.write_bytes(config.read_bytes() + b"[user]\n\tname = caf\xe9\n")
    reserved = git_reserved(root)  # used to raise UnicodeDecodeError
    assert reserved.unreadable is None
    assert {item.path for item in reserved.paths} == {
        "tools/shared.gitconfig", "tools/deeper.gitconfig", "conf/later.gitconfig"}


def test_an_include_path_that_is_not_utf8_fails_closed(code_store: CodeStore, monkeypatch) -> None:
    from app.project_git import git_reserved

    root = _include_repo(code_store, monkeypatch)
    config = root / ".git" / "config"
    config.write_bytes(config.read_bytes() + b"[include]\n\tpath = ../tools/caf\xe9.gitconfig\n")
    reserved = git_reserved(root)
    assert reserved.unreadable and "UTF-8" in reserved.unreadable


def test_a_link_on_an_include_path_is_reserved_as_well_as_its_target(code_store: CodeStore, monkeypatch) -> None:
    from app.project_git import git_reserved

    root = _include_repo(code_store, monkeypatch)
    (root / "real").mkdir()
    (root / "real" / "hooks").mkdir()
    (root / "alias").symlink_to(root / "real")
    subprocess.run(["git", "-C", str(root), "config", "include.path", "../alias/linked.gitconfig"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "core.hooksPath", "alias/hooks"], check=True)
    reserved = {item.path for item in git_reserved(root).paths}
    assert {"alias/linked.gitconfig", "real/linked.gitconfig", "alias/hooks", "real/hooks"} <= reserved, reserved


def test_text_that_is_not_unicode_is_a_bad_request() -> None:
    with pytest.raises(ar.RequestFileError, match="valid Unicode"):
        ar.parse_request(rb'{"access": [{"write": "data/\ud800", "reason": "r"}]}')
