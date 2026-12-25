"""The access and commit tools (MCP step 4), against real throwaway Git repositories."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from types import SimpleNamespace

import pytest

from app import access_requests as ar, code_tools, commit_requests as cr, mcp_endpoint
from app.agents.base import COMMIT_CALL_SECONDS
from app.code_tools import CodeTools
from app.mcp_endpoint import LOCK_BUSY, LOST_MAX, STILL_RUNNING, VERIFY_SECONDS, TurnClosing, call_tool
from app.questions import SPOOL_FILE_MAX_BYTES
from app.storage import StorageError
from tests.test_access_requests import code_store  # noqa: F401
from tests.test_commit_requests import git, index_fails, repo, scripts_scope  # noqa: F401
from tests.test_mcp_endpoint import client, echo_tool, path_of, rpc, service_with_turn


def commit_turn(repo, tmp_path, lock, **changes) -> cr.CommitTurn:
    values = dict(scope=scripts_scope(repo), agent="Alpha", auto_id=None, lock=lock) | changes
    return cr.CommitTurn(repo, tmp_path / "none", tmp_path / "none", **values)


def opened(repo, tmp_path, lock=None):
    lock = lock or asyncio.Lock()

    tools = CodeTools(lambda: lock, lambda: None)
    commits = commit_turn(repo, tmp_path, lock)
    tools.open(SimpleNamespace(), commits)
    _, turn = service_with_turn(list(tools.tools().values()))
    return tools, commits, turn


def commit(turn, request_id="c1", message="Add a", paths=("scripts/a.py",), **extra):
    return call_tool(turn, "request_commit",
                     {"request_id": request_id, "message": message, "paths": list(paths), **extra})


@pytest.fixture
def busy_lock(repo, tmp_path, monkeypatch):
    """(the commit lock, the commit state, the turn): calls give up at once on a lock that the test holds."""

    monkeypatch.setattr(code_tools, "COMMIT_LOCK_SECONDS", 0.02)
    lock = asyncio.Lock()
    _, commits, turn = opened(repo, tmp_path, lock)
    turn.initialized = turn.listed = True
    return lock, commits, turn


@pytest.fixture
def pause_commit(monkeypatch):
    """`pause_commit("before" or "after")` holds every commit at that side of the real one:
    `started` is set when it gets there, and it goes on once `release` is set."""

    def pause(point: str) -> tuple[asyncio.Event, asyncio.Event]:
        started, release, real = asyncio.Event(), asyncio.Event(), cr.execute

        async def paused(*args, **kwargs):
            answer = await real(*args, **kwargs) if point == "after" else None
            started.set()
            await release.wait()
            return answer or await real(*args, **kwargs)

        monkeypatch.setattr(cr, "execute", paused)
        return started, release

    return pause


@pytest.mark.asyncio
async def test_two_commits_with_an_edit_between_make_two_revisions(repo, tmp_path) -> None:
    _, commits, turn = opened(repo, tmp_path)
    (repo / "scripts/a.py").write_text("one")
    first, bad = await commit(turn)
    (repo / "scripts/a.py").write_text("two")
    second, _ = await commit(turn, "c2", "Change a")
    assert not bad and first["status"] == second["status"] == "committed" and first["commit"] != second["commit"]
    assert git(repo, "show", f"{first['commit']}:scripts/a.py") == "one"
    assert git(repo, "show", f"{second['commit']}:scripts/a.py") == "two"
    assert [entry["name"] for entry in commits.commits] == ["c1", "c2"]


@pytest.mark.asyncio
async def test_a_retry_after_a_lost_answer_commits_once(repo, tmp_path) -> None:
    _, commits, turn = opened(repo, tmp_path)
    (repo / "scripts/a.py").write_text("one")
    first, again = await asyncio.gather(commit(turn), commit(turn))
    assert first == again and first[0]["status"] == "committed" and len(commits.commits) == 1
    assert git(repo, "rev-list", "--count", "HEAD").strip() == "2"


@pytest.mark.asyncio
@pytest.mark.parametrize("stuck", [False, True])
async def test_a_retry_repeats_the_warning_about_the_index_and_commits_once(repo, tmp_path, monkeypatch, stuck) -> None:
    _, commits, turn = opened(repo, tmp_path)
    (repo / "scripts/a.py").write_text("one")
    index_fails(repo, monkeypatch, stuck=stuck)
    first, is_error = await commit(turn)
    assert not is_error and cr.INDEX_STALE in first["warning"] and ("index.lock" in first["warning"]) is stuck
    assert [row["warning"] for row in commits.commits] == [first["warning"]]
    assert await commit(turn) == (first, False) and git(repo, "rev-list", "--count", "HEAD").strip() == "2"


@pytest.mark.asyncio
async def test_a_refusal_is_an_answer_and_a_bad_call_is_an_error(repo, tmp_path) -> None:
    _, commits, turn = opened(repo, tmp_path)
    refused, is_error = await commit(turn, paths=("README.md",))
    assert not is_error and refused["status"] == "refused" and "outside your write scope" in refused["reason"]
    assert commits.commits == [{"name": "c1", "refused": refused["reason"]}]
    for extra in ({"paths": ()}, {"message": " "}, {"push": True}):
        answer, is_error = await commit(turn, "c9", **extra)
        assert is_error and answer["error"]
    assert len(commits.commits) == 1


@pytest.mark.asyncio
async def test_calls_at_once_cannot_pass_the_cap(repo, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cr, "REQUESTS_PER_TURN", 2)
    _, commits, turn = opened(repo, tmp_path)
    for name in "abcd":
        (repo / f"scripts/{name}.py").write_text(name)
    answers = await asyncio.gather(*(commit(turn, name, f"Add {name}", (f"scripts/{name}.py",)) for name in "abcd"))
    assert sorted(answer.get("status", "error") for answer, _ in answers) == ["committed", "committed", "error", "error"]
    assert git(repo, "rev-list", "--count", "HEAD").strip() == "3"
    first = next(name for name, (answer, _) in zip("abcd", answers) if "status" in answer)
    for number in range(30):
        answer, is_error = await commit(turn, f"more{number}", paths=("README.md",))
        assert is_error and answer == {"error": cr.OVER_CAP}
    assert len(commits.commits) == len(turn.results) == 2 and commits.warnings == [cr.OVER_CAP]
    again, is_error = await commit(turn, first, f"Add {first}", (f"scripts/{first}.py",))
    assert not is_error and again["status"] == "committed"


@pytest.mark.asyncio
@pytest.mark.parametrize("path, status", [("scripts/a.py", "committed"), ("README.md", "refused")])
async def test_a_retry_is_answered_while_another_commit_holds_the_lock(repo, busy_lock, path, status) -> None:
    lock, commits, turn = busy_lock
    (repo / "scripts/a.py").write_text("one")
    first, _ = await commit(turn, paths=(path,))
    async with lock:
        assert await commit(turn, paths=(path,)) == (first, False)
        assert (await commit(turn, paths=("scripts/b.py",)))[0]["error"].endswith("with other arguments")
    assert first["status"] == status and len(commits.commits) == 1 and turn.warnings() == []


@pytest.mark.asyncio
async def test_a_retry_of_a_commit_still_running_is_told_so(repo, tmp_path, monkeypatch, pause_commit) -> None:
    monkeypatch.setattr(code_tools, "COMMIT_LOCK_SECONDS", 0.02)
    _, commits, turn = opened(repo, tmp_path)
    turn.initialized = turn.listed = True
    started, release = pause_commit("before")
    (repo / "scripts/a.py").write_text("one")
    first = asyncio.create_task(commit(turn))
    await started.wait()
    assert await commit(turn) == ({"error": STILL_RUNNING}, True)
    release.set()
    answer, _ = await first
    assert await commit(turn) == (answer, False) and turn.warnings() == [] and len(commits.commits) == 1


@pytest.mark.asyncio
async def test_a_busy_commit_lock_records_nothing_and_warns_until_a_retry(repo, busy_lock) -> None:
    lock, commits, turn = busy_lock
    (repo / "scripts/a.py").write_text("one")
    async with lock:
        assert await commit(turn) == ({"error": LOCK_BUSY}, True)
    assert commits.commits == [] and turn.warnings() == ["Delibra tool call failed: request_commit"]
    answer, _ = await commit(turn)
    assert answer["status"] == "committed" and turn.warnings() == []


@pytest.mark.asyncio
async def test_replaying_an_earlier_commit_keeps_the_warning_about_a_missed_one(repo, busy_lock) -> None:
    lock, _, turn = busy_lock
    (repo / "scripts/a.py").write_text("one")
    first, _ = await commit(turn)
    (repo / "scripts/a.py").write_text("two")
    async with lock:
        assert await commit(turn, "c2") == ({"error": LOCK_BUSY}, True)
    assert await commit(turn) == (first, False)
    assert turn.warnings() == ["Delibra tool call failed: request_commit"]
    assert (await commit(turn, "c2"))[0]["status"] == "committed" and turn.warnings() == []


@pytest.mark.asyncio
async def test_a_slow_commit_that_ends_later_keeps_the_warning_about_a_missed_one(repo, tmp_path, monkeypatch, pause_commit) -> None:
    monkeypatch.setattr(code_tools, "COMMIT_LOCK_SECONDS", 0.02)
    _, commits, turn = opened(repo, tmp_path)
    turn.initialized = turn.listed = True
    started, release = pause_commit("after")
    (repo / "scripts/a.py").write_text("one")
    first = asyncio.create_task(commit(turn))
    await started.wait()
    (repo / "scripts/a.py").write_text("two")
    assert await commit(turn, "c2") == ({"error": LOCK_BUSY}, True)  # the same message and paths
    release.set()
    await first
    assert turn.warnings() == ["Delibra tool call failed: request_commit"]


@pytest.mark.asyncio
async def test_calls_past_the_cap_neither_wait_nor_leave_anything_behind(repo, tmp_path, monkeypatch) -> None:
    lock = asyncio.Lock()
    _, commits, turn = opened(repo, tmp_path, lock)
    for number in range(cr.REQUESTS_PER_TURN):
        commits.record(f"c{number}", cr.CommitResult("refused", reason="x"))
    async with lock:  # nobody may wait 75 s for it
        async with asyncio.timeout(5):
            answers = await asyncio.gather(*(commit(turn, f"m{number}", f"More {number}") for number in range(31)))
    assert answers == [({"error": cr.OVER_CAP}, True)] * 31 and commits.warnings == [cr.OVER_CAP]
    assert (len(commits.commits), turn.lost, turn.results, turn.running) == (cr.REQUESTS_PER_TURN, {}, {}, {})


@pytest.mark.asyncio
async def test_a_call_past_the_cap_never_waits_for_the_last_one_inside_it(repo, tmp_path, monkeypatch, pause_commit) -> None:
    monkeypatch.setattr(code_tools, "COMMIT_LOCK_SECONDS", 0.05)
    _, commits, turn = opened(repo, tmp_path)
    turn.initialized = turn.listed = True
    for number in range(cr.REQUESTS_PER_TURN - 1):
        commits.record(f"c{number}", cr.CommitResult("refused", reason="x"))
    started, release = pause_commit("before")
    (repo / "scripts/a.py").write_text("one")
    last = asyncio.create_task(commit(turn))
    await started.wait()
    assert await commit(turn, "over") == ({"error": cr.OVER_CAP}, True)
    assert await commit(turn) == ({"error": STILL_RUNNING}, True)  # a retry of the last one shares its place
    release.set()
    assert (await last)[0]["status"] == "committed" and len(commits.commits) == cr.REQUESTS_PER_TURN
    assert commits.warnings == [cr.OVER_CAP] and turn.warnings() == [] and turn.lost == {}


@pytest.mark.asyncio
async def test_a_call_that_never_got_the_lock_gives_its_place_back(repo, busy_lock, monkeypatch) -> None:
    monkeypatch.setattr(cr, "REQUESTS_PER_TURN", 1)
    lock, commits, turn = busy_lock
    (repo / "scripts/a.py").write_text("one")
    async with lock:
        assert await commit(turn) == ({"error": LOCK_BUSY}, True)
        bad, is_error = await commit(turn, "bad", paths=())  # refused at once, without a place
        assert is_error and "paths must list" in bad["error"]
    assert (await commit(turn, "c2"))[0]["status"] == "committed" and commits.warnings == []


@pytest.mark.asyncio
async def test_calls_that_never_got_the_lock_are_remembered_within_a_bound(busy_lock) -> None:
    lock, _, turn = busy_lock
    async with lock:
        for batch in range(4):  # more at once are past the cap
            await asyncio.gather(*(commit(turn, f"m{batch}-{number}", f"More {batch}-{number}")
                                   for number in range(cr.REQUESTS_PER_TURN)))
    assert len(turn.lost) == LOST_MAX and turn.warnings() == ["Delibra tool call failed: request_commit"]


@pytest.mark.asyncio
async def test_a_queued_call_leaves_a_closed_turn_unchanged(repo, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(code_tools, "COMMIT_LOCK_SECONDS", 0.05)
    lock = asyncio.Lock()
    _, commits, turn = opened(repo, tmp_path, lock)
    async with lock:
        waiting = asyncio.create_task(commit(turn))
        await asyncio.sleep(0.01)
        await turn.close()
        with pytest.raises(TurnClosing):  # answered as -32001
            await waiting
    assert (turn.lost, turn.refused, turn.last_refusal, turn.failed, commits.commits) == ({}, {}, {}, {}, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", ["verified", "ready"])
async def test_a_call_waiting_for_the_start_leaves_a_closed_turn_unchanged(monkeypatch, wait) -> None:
    monkeypatch.setattr(code_tools, "READY_SECONDS", 0.05)
    monkeypatch.setattr(mcp_endpoint, "VERIFY_SECONDS", 0.05)
    _, turn = service_with_turn(list(CodeTools(asyncio.Lock, lambda: None).tools().values()))
    if wait == "verified":
        turn.verified.clear()
    waiting = asyncio.create_task(commit(turn))
    await asyncio.sleep(0.01)
    await turn.close()
    with pytest.raises(TurnClosing):
        await waiting
    assert (turn.lost, turn.refused, turn.last_refusal) == ({}, {}, {})


@pytest.mark.asyncio
async def test_a_turn_end_waits_for_a_running_commit_and_refuses_a_waiting_one(repo, tmp_path, pause_commit) -> None:
    _, commits, turn = opened(repo, tmp_path)
    started, release = pause_commit("before")
    (repo / "scripts/a.py").write_text("one")
    first = asyncio.create_task(commit(turn))
    await started.wait()
    second = asyncio.create_task(commit(turn, "c2"))
    closing = asyncio.create_task(turn.close())
    await asyncio.sleep(0.01)
    assert not closing.done()
    release.set()
    await closing
    assert (await first)[0]["status"] == "committed" and len(commits.commits) == 1
    with pytest.raises(TurnClosing):
        await second


@pytest.mark.asyncio
async def test_an_id_in_use_by_a_running_commit_is_refused_to_another_tool(repo, tmp_path, pause_commit) -> None:
    from app.mcp_endpoint import Tool

    _, _, turn = opened(repo, tmp_path)
    started, release = pause_commit("before")
    turn.tools["echo"] = Tool("echo", "Echo.", {}, lambda arguments: {"ok": True})
    running = asyncio.create_task(commit(turn))
    await started.wait()
    answer, is_error = await call_tool(turn, "echo", {"request_id": "c1"})
    release.set()
    await running
    assert is_error and "another tool" in answer["error"]


@pytest.mark.asyncio
async def test_a_call_before_the_turn_is_open_waits_and_then_says_so(monkeypatch) -> None:
    monkeypatch.setattr(code_tools, "READY_SECONDS", 0.02)

    _, turn = service_with_turn(list(CodeTools(asyncio.Lock, lambda: None).tools().values()))
    answer, is_error = await commit(turn)
    assert is_error and "still starting" in answer["error"]
    turn.initialized = turn.listed = True
    assert turn.warnings() == ["Delibra tool call failed: request_commit"]  # unless a retry saves it


def test_the_longest_call_fits_what_the_clis_wait_for() -> None:
    kill = 3  # app/project_git.py _git: 2 s to drain, 1 s to reap
    unlock = 2  # app/project_git.py locked_head: 1 s for each gentle way to stop, before the kill
    longest = (VERIFY_SECONDS + code_tools.READY_SECONDS + code_tools.COMMIT_LOCK_SECONDS
               + cr.COMMIT_BUDGET_SECONDS + unlock + kill + cr.RECONCILE_SECONDS + kill)
    assert longest < COMMIT_CALL_SECONDS


# --- request_access ----------------------------------------------------------------------------


def access_opened(code_store):
    turn_state = ar.AccessTurn(code_store.store, code_store.store.root / "none", session_id=code_store.agent.id,
                               auto_run=None, cycle=None, round_n=1, global_roots=[])
    published = []
    tools = CodeTools(asyncio.Lock, lambda: published.append(len(turn_state.requests)))
    tools.open(turn_state, SimpleNamespace())
    _, turn = service_with_turn(list(tools.tools().values()))
    turn.initialized = turn.listed = True
    return turn_state, turn, ar.RequestStore(code_store.store), published


def ask(turn, request_id="r1", access=None):
    return call_tool(turn, "request_access", {
        "request_id": request_id, "blocking": False, "access": access or [{"host": "intranet.example.org", "reason": "x"}]})


@contextlib.contextmanager
def disk_full(monkeypatch):
    """No history can be written inside the block; the real writer is back after it."""

    def broken(*args):
        raise StorageError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(ar, "atomic_write_json_recovery_pair", broken)
        yield


def writes(count: int, start: int = 0) -> list[dict]:
    return [{"write": f"raw/{number}", "reason": "x"} for number in range(start, start + count)]


@pytest.fixture
def slow_dns(monkeypatch):
    """The host lookup waits for `release`, then finds a private address."""

    started, release = threading.Event(), threading.Event()

    def resolve(host: str) -> list[str]:
        started.set()
        release.wait(5)
        return ["10.0.0.5"]

    monkeypatch.setattr(ar, "system_resolve", resolve)
    yield started, release
    release.set()


@pytest.mark.asyncio
async def test_a_request_can_be_decided_only_with_its_host_warning(code_store, slow_dns) -> None:
    started, release = slow_dns
    _, turn, store, published = access_opened(code_store)
    call = asyncio.create_task(ask(turn))
    assert await asyncio.to_thread(started.wait, 5)
    assert store.load().requests == [] and published == []  # a page refreshed now has nothing to approve
    release.set()
    answer, is_error = await call
    assert not is_error and answer["id"] == "R1" and published == [1]
    store.decide("R1", 0, "approved_project")
    [warning] = code_store.store.coding_policy().network_warnings
    assert "10.0.0.5" in warning


@pytest.mark.asyncio
async def test_a_dns_timeout_is_saved_as_the_warning(code_store, slow_dns, monkeypatch) -> None:
    real = ar.look_up_hosts
    monkeypatch.setattr(ar, "look_up_hosts", lambda names, **options: real(names, **options, timeout=0.05))
    _, turn, store, _ = access_opened(code_store)
    await ask(turn)
    assert "DNS timed out" in store.load().requests[0].items[0].warning


@pytest.mark.asyncio
async def test_nothing_is_written_once_the_turn_has_closed(code_store, slow_dns) -> None:
    started, release = slow_dns
    state, turn, store, published = access_opened(code_store)
    call = asyncio.create_task(ask(turn))
    assert await asyncio.to_thread(started.wait, 5)
    await turn.close()
    before = store.revision()
    release.set()
    with pytest.raises(TurnClosing):
        await call
    assert store.revision() == before and state.requests == published == []


@pytest.mark.asyncio
async def test_a_request_whose_view_failed_is_counted_and_replayed(code_store, monkeypatch) -> None:
    state, turn, store, _ = access_opened(code_store)

    def broken(self, book):
        raise StorageError("disk full")

    monkeypatch.setattr(ar.RequestStore, "_write_view", broken)
    first, is_error = await ask(turn, access=writes(1))
    assert not is_error and first["id"] == "R1" and await ask(turn, access=writes(1)) == (first, False)
    for number in range(2, 12):
        await ask(turn, f"r{number}", writes(1, number))
    assert len(store.load().requests) == len(state.requests) == ar.FILES_PER_TURN
    assert state.warnings == [ar.VIEW_STALE, ar.OVER_CAP]


@pytest.mark.asyncio
async def test_a_request_whose_history_failed_is_not_saved_and_may_be_retried(code_store, monkeypatch) -> None:
    state, turn, store, _ = access_opened(code_store)

    with disk_full(monkeypatch):
        answer, is_error = await ask(turn, access=writes(1))
    assert is_error and state.requests == [] and state.warnings == [ar.STORE_UNAVAILABLE]
    assert (await ask(turn, access=writes(1)))[0]["id"] == "R1" and len(store.load().requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("calls, items, saved", [(12, 1, 8), (4, 32, 2)])
async def test_access_calls_at_once_cannot_pass_the_caps(code_store, calls, items, saved) -> None:
    state, turn, store, _ = access_opened(code_store)
    answers = await asyncio.gather(*(ask(turn, f"r{n}", writes(items, n * items)) for n in range(calls)))
    assert sum(not is_error for _, is_error in answers) == saved == len(store.load().requests) == len(state.requests)
    answer, is_error = await ask(turn, "big", writes(33))
    assert is_error and "1 to 32 items" in answer["error"]


@pytest.fixture
def looked_up(monkeypatch) -> list[str]:
    names: list[str] = []
    monkeypatch.setattr(ar, "system_resolve", lambda host: names.append(host) or [])
    return names


def hosts(count: int, start: int = 0) -> list[dict]:
    return [{"host": f"h{number}.example.org", "reason": "x"} for number in range(start, start + count)]


@pytest.mark.asyncio
@pytest.mark.parametrize("calls, items, saved", [(12, 8, 8), (12, 1, 8), (6, 16, 4)])
async def test_calls_past_the_limits_look_nothing_up(code_store, looked_up, calls, items, saved) -> None:
    state, turn, store, _ = access_opened(code_store)
    answers = await asyncio.gather(*(ask(turn, f"r{n}", hosts(items, n * items)) for n in range(calls)))
    assert sum(not is_error for _, is_error in answers) == saved == len(store.load().requests)
    assert len(looked_up) == len(set(looked_up)) == saved * items
    for number in range(20):
        answer, is_error = await ask(turn, f"more{number}", hosts(32, 1_000 + 32 * number))
        assert is_error and "in one turn" in answer["error"]
    assert len(looked_up) == saved * items and state.warnings == [ar.OVER_CAP] and turn.running == {}


@pytest.mark.asyncio
async def test_a_retry_during_the_lookup_shares_it(code_store, slow_dns, monkeypatch) -> None:
    monkeypatch.setattr(ar, "FILES_PER_TURN", 1)  # the retry must not count as a second request
    started, release = slow_dns
    names, slow = [], ar.system_resolve
    monkeypatch.setattr(ar, "system_resolve", lambda host: names.append(host) or slow(host))
    state, turn, store, _ = access_opened(code_store)
    calls = [asyncio.create_task(ask(turn)) for _ in range(3)]
    assert await asyncio.to_thread(started.wait, 5)
    other, is_error = await ask(turn, access=writes(1))
    assert is_error and other["error"].endswith("with other arguments")
    release.set()
    first, *again = await asyncio.gather(*calls)
    assert first[0]["id"] == "R1" and again == [first, first] and len(names) == 1
    assert len(store.load().requests) == 1 and state.warnings == []


@pytest.mark.asyncio
async def test_a_call_that_failed_gives_its_room_back(code_store, looked_up, monkeypatch) -> None:
    monkeypatch.setattr(ar, "FILES_PER_TURN", 1)
    state, turn, store, _ = access_opened(code_store)

    with disk_full(monkeypatch):
        assert (await ask(turn))[1]
    assert (await ask(turn, "r2"))[0]["id"] == "R1" and state.warnings == [ar.STORE_UNAVAILABLE]


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier", [False, True])  # whether the history file exists already
async def test_a_history_write_that_failed_halfway_saves_one_request(code_store, monkeypatch, earlier) -> None:
    from app import storage

    state, turn, store, _ = access_opened(code_store)
    if earlier:
        await ask(turn, "r0", writes(1, 9))
    saved_before, real = len(state.requests), storage.atomic_write_bytes

    def broken(path, contents, **kwargs):
        if path == store.history_path:  # after the recovery copy was written
            raise StorageError("disk full")
        real(path, contents, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "atomic_write_bytes", broken)
        first = await ask(turn, access=writes(1))
    again, is_error = await ask(turn, access=writes(1))
    assert not is_error and len(store.load().requests) == len(state.requests) == saved_before + 1
    assert first[1] is earlier  # readers see the old history, or the recovery copy when there is none
    if not earlier:
        assert again == first[0]


@pytest.mark.asyncio
async def test_failed_saves_do_not_buy_more_lookups(code_store, looked_up, monkeypatch) -> None:
    state, turn, store, _ = access_opened(code_store)

    with disk_full(monkeypatch):
        for number in range(5):
            assert (await ask(turn, f"r{number}", hosts(16, 16 * number)))[1]
    for number in range(3):
        answer, is_error = await ask(turn, f"more{number}", hosts(1, 1_000 + number))
        assert is_error and "host lookups" in answer["error"]
    assert len(looked_up) == ar.ITEMS_PER_TURN and state.requests == [] and state._held == {}
    assert state.warnings == [ar.STORE_UNAVAILABLE, ar.OVER_CAP] and f"{ar.ITEMS_PER_TURN} host lookups" in ar.OVER_CAP
    # What was looked up already costs nothing: the same request can still be saved.
    assert (await ask(turn, "r0", hosts(16)))[0]["id"] == "R1" and len(looked_up) == ar.ITEMS_PER_TURN


@pytest.mark.asyncio
async def test_every_host_of_a_full_request_is_looked_up(code_store, monkeypatch) -> None:
    names = []
    monkeypatch.setattr(ar, "system_resolve",
                        lambda host: names.append(host) or (["10.0.0.5"] if host.startswith("h16.") else []))
    _, turn, store, _ = access_opened(code_store)
    assert not (await ask(turn, access=hosts(ar.ITEMS_PER_FILE)))[1]
    warnings = [item.warning for item in store.load().requests[0].items]
    assert len(names) == ar.ITEMS_PER_FILE and "10.0.0.5" in warnings[16] and not any(warnings[:16] + warnings[17:])


@pytest.mark.asyncio
async def test_only_lookups_that_started_are_charged_and_kept(code_store, monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    names, release, real = [], threading.Event(), ar.look_up_hosts
    monkeypatch.setattr(ar, "system_resolve", lambda host: names.append(host) or (release.wait(5) and []) or [])
    state, turn, store, _ = access_opened(code_store)
    with ThreadPoolExecutor(1) as one, monkeypatch.context() as patch:
        patch.setattr(ar, "_HOST_LOOKUPS", one)
        patch.setattr(ar, "look_up_hosts", lambda names, **options: real(names, **options, timeout=0.05))
        with disk_full(monkeypatch):
            assert (await ask(turn, access=hosts(4)))[1]
        assert len(names) == state._lookups == 1 and list(state._looked_up) == names
        release.set()
    assert (await ask(turn, access=hosts(4)))[0]["id"] == "R1"
    first, *others = [item.warning for item in store.load().requests[0].items]
    assert "DNS timed out" in first and not any(others) and len(names) == state._lookups == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [0, 1])  # of the one thread's lookups, for each call
async def test_a_cancelled_call_is_charged_only_for_lookups_that_started(code_store, monkeypatch, started) -> None:
    from concurrent.futures import ThreadPoolExecutor

    names, release, occupied = [], threading.Event(), threading.Event()
    monkeypatch.setattr(ar, "system_resolve", lambda host: names.append(host) or (release.wait(5) and []) or [])
    state, turn, store, _ = access_opened(code_store)
    with ThreadPoolExecutor(1) as one:
        monkeypatch.setattr(ar, "_HOST_LOOKUPS", one)
        if not started:
            one.submit(lambda: occupied.wait(5))
        for number in range(2):
            call = asyncio.create_task(ask(turn, f"r{number}", hosts(32, 32 * number)))
            async with asyncio.timeout(5):
                while state._lookups < 32 or (started and not names):
                    await asyncio.sleep(0.005)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            assert state._lookups == len(names) == started  # the second call never gets the thread
        release.set()
        occupied.set()
        answer, is_error = await ask(turn, "last", hosts(32, 1_000))
    assert not is_error and answer["id"] == "R1" and len(names) == state._lookups == started + 32
    assert state.warnings == [] and state._held == {} == turn.running


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["closed", "exited"])
async def test_a_call_let_through_after_the_end_starts_no_work(code_store, looked_up, monkeypatch, ending) -> None:
    state = ar.AccessTurn(code_store.store, code_store.store.root / "none", session_id=code_store.agent.id,
                          auto_run=None, cycle=None, round_n=1, global_roots=[])
    reads = []
    monkeypatch.setattr(code_tools, "git_reserved", lambda path: reads.append(path))
    commits = commit_turn(code_store.store.project_path, code_store.store.root, asyncio.Lock())
    for number in range(cr.REQUESTS_PER_TURN):
        commits.record(f"c{number}", cr.CommitResult("refused", reason="x"))
    tools = CodeTools(asyncio.Lock, lambda: None)
    _, turn = service_with_turn(list(tools.tools().values()))
    waiting = [asyncio.create_task(ask(turn)), asyncio.create_task(commit(turn))]
    await asyncio.sleep(0.01)
    if ending == "closed":
        await turn.close()
    else:
        turn.alive = lambda: False
    tools.open(state, commits)
    for call in waiting:
        with pytest.raises(TurnClosing):
            await call
    assert looked_up == reads == [] and state._held == {} and state.warnings == commits.warnings == []


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["closed", "exited"])
async def test_a_turn_that_ends_during_the_lookups_starts_no_more_work(code_store, monkeypatch, ending) -> None:
    from concurrent.futures import ThreadPoolExecutor

    names, reads, started, release = [], [], threading.Event(), threading.Event()

    def resolve(host: str) -> list[str]:
        names.append(host)
        started.set()
        release.wait(5)
        return []

    monkeypatch.setattr(ar, "system_resolve", resolve)
    monkeypatch.setattr(code_tools, "git_reserved", lambda path: reads.append(path))
    state, turn, store, _ = access_opened(code_store)
    with ThreadPoolExecutor(1) as one:  # three of the four hosts wait for the first
        monkeypatch.setattr(ar, "_HOST_LOOKUPS", one)
        call = asyncio.create_task(ask(turn, access=hosts(4)))
        assert await asyncio.to_thread(started.wait, 5)
        if ending == "closed":
            await turn.close()
        else:
            turn.alive = lambda: False
        release.set()
        with pytest.raises(TurnClosing):
            await call
    assert len(names) == 1 and reads == [] and state._looked_up == {} and store.load().requests == []


@pytest.mark.asyncio
async def test_retrying_one_missed_commit_keeps_the_warning_about_another(repo, busy_lock) -> None:
    lock, _, turn = busy_lock
    async with lock:
        for number in (1, 2):  # the same message and paths, another content
            (repo / "scripts/a.py").write_text(str(number))
            assert await commit(turn, f"c{number}") == ({"error": LOCK_BUSY}, True)
    assert (await commit(turn, "c2"))[0]["status"] == "committed"
    assert turn.warnings() == ["Delibra tool call failed: request_commit"]


@pytest.mark.asyncio
async def test_batches_that_are_too_long_warn_once_and_look_nothing_up(code_store, looked_up) -> None:
    state, turn, store, _ = access_opened(code_store)
    for number in range(10):
        answer, is_error = await ask(turn, f"r{number}", hosts(33, 33 * number))
        assert is_error and "1 to 32 items" in answer["error"]
    assert state.warnings == [ar.OVER_CAP] and looked_up == store.load().requests == []


def post(service, turn, message: dict):
    return client(service).post(path_of(turn), json=message)


def test_a_commit_as_large_as_a_file_may_be_is_carried_out(repo, tmp_path) -> None:
    names = [f"scripts/{number:04}-{'x' * 60}.py" for number in range(cr.PATHS_MAX)]
    for name in names:
        (repo / name).write_text("x")
    tools = CodeTools(lambda: lock, lambda: None)
    lock = asyncio.Lock()
    tools.open(SimpleNamespace(), commit_turn(repo, tmp_path, lock))
    service, turn = service_with_turn([*tools.tools().values(), echo_tool()])
    call = {"name": "request_commit", "arguments": {"request_id": "c1", "message": "Add all", "paths": names}}
    message = rpc("tools/call", call)
    assert len(json.dumps(message)) > mcp_endpoint.BODY_LIMIT
    reply = post(service, turn, message)
    assert reply.status_code == 200 and reply.json()["result"]["structuredContent"]["files"] == cr.PATHS_MAX


def test_the_larger_limit_is_only_for_the_code_tools_of_an_open_turn() -> None:
    service, turn = service_with_turn([*CodeTools(asyncio.Lock, lambda: None).tools().values(), echo_tool()])
    big = "x" * mcp_endpoint.BODY_LIMIT
    assert post(service, turn, rpc("tools/call", {"name": "echo", "arguments": {"request_id": "e", "text": big}})).status_code == 413
    assert post(service, turn, rpc("ping", {"text": big})).status_code == 413
    over = {"request_id": "c", "message": "x", "paths": ["y" * SPOOL_FILE_MAX_BYTES]}
    reply = post(service, turn, rpc("tools/call", {"name": "request_commit", "arguments": over}))
    assert reply.json()["result"]["structuredContent"] == {"error": f"larger than {SPOOL_FILE_MAX_BYTES} bytes"}
    huge = rpc("tools/call", {"name": "request_commit", "arguments": {**over, "message": big}})
    assert post(service, turn, huge).status_code == 413
    turn.state = "closing"
    assert post(service, turn, rpc("ping", {"text": big})).status_code == 413


@pytest.mark.parametrize("name", ["echo", "request_commit"])
def test_a_notification_never_gets_the_larger_limit(name) -> None:
    service, turn = service_with_turn([*CodeTools(asyncio.Lock, lambda: None).tools().values(), echo_tool()])
    message = rpc("tools/call", {"name": name, "arguments": {"request_id": "e", "text": "x" * mcp_endpoint.BODY_LIMIT}})
    del message["id"]
    assert post(service, turn, message).status_code == 413
    message["params"]["arguments"]["text"] = "x"
    assert post(service, turn, message).status_code == 202 and not turn.received
