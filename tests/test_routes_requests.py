"""Deciding access requests and continuing (P2 Task 5): routes, from this machine and the LAN."""

from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from app.access_requests import Item, RequestStore, classify
from app.config import Settings
from app.main import create_app
from app.models import SessionConfig
from app.storage import ProjectStore, RegistryStore
from tests.test_auto import (
    PlannedOutput, RecordingAutoFactory, _access, _write, auto_manager_fixture, enable_code, seed_durable_auto,
    wait_for_auto_terminal,
)
from tests.test_routes_chat import ChatAdapter

LOCAL = ("127.0.0.1", 5000)
LAN = ("192.168.1.20", 5000)
ALPHA, BETA = "1" * 32, "2" * 32
ROOTS = ["data", "figures"]


def make_app(tmp_path: Path):
    settings = Settings(home=tmp_path / "home", run_timeout=10, allowed_clients=("192.168.1.0/24",))
    project_dir = tmp_path / "project"
    (project_dir / "figures").mkdir(parents=True)
    store = ProjectStore(RegistryStore(settings.home).register("Req", project_dir))
    for session_id, name in ((ALPHA, "Alpha"), (BETA, "Beta")):
        store.create_session(SessionConfig(
            id=session_id, name=name, agent="claude", model="fake", effort="low", role_instructions="",
            cli_session_id=None, status="idle", created_at="2026-12-02T00:00:00Z", rounds=[],
        ))
    app = create_app(settings_override=settings,
                     provider_commands={"claude": "/missing/claude", "codex": "/missing/codex"},
                     adapter_factory_override=lambda config: ChatAdapter("success"))
    return app, store, f"/projects/{quote(store.project.name, safe='')}"


def add_request(store: ProjectStore, *items: Item, auto_run: int | None = None, round_n: int = 1,
                blocking: bool = True):
    config = store.load_session(ALPHA)
    classified = [classify(store, config, item, global_roots=ROOTS, auto_run=auto_run) for item in items]
    return RequestStore(store).add(config, auto_run=auto_run, cycle=1 if auto_run else None, round_n=round_n,
                                   blocking=blocking, classified=classified)


def statuses(store: ProjectStore, request_id: str = "R1") -> list[str]:
    return [item.status for item in RequestStore(store).load().find(request_id).items]


def test_deciding_an_item_from_this_machine_grants_it(tmp_path) -> None:
    app, store, prefix = make_app(tmp_path)
    add_request(store, Item("write", "corpus", "pages", "folder"), Item("host", "api.example.org", "api"))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        first = local.post(f"{prefix}/requests/R1/items/1", data={"decision": "approved_agent"})
        second = local.post(f"{prefix}/requests/R1/items/2", data={"decision": "approved_project"})
        again = local.post(f"{prefix}/requests/R1/items/1", data={"decision": "denied"})
        bad = local.post(f"{prefix}/requests/R1/items/2", data={"decision": "auto_approved"})
        missing = local.post(f"{prefix}/requests/R9/items/1", data={"decision": "denied"})
    assert first.status_code == 204 and first.headers["HX-Trigger"] == "access-requests-changed"
    assert second.status_code == 204
    assert again.status_code == 409 and again.json()["detail"] == "R1 item 1 is already decided"
    assert bad.status_code == 422 and missing.status_code == 404
    assert statuses(store) == ["approved_agent", "approved_project"]
    assert store.load_session(ALPHA).code_grants == ["corpus"]
    assert "api.example.org" in store.coding_policy().network_allowlist


def test_a_lan_client_sees_requests_but_cannot_decide_or_continue(tmp_path) -> None:
    app, store, prefix = make_app(tmp_path)
    add_request(store, Item("write", ".env", "key", "file"))
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        listed = lan.get(f"{prefix}/requests")
        decided = lan.post(f"{prefix}/requests/R1/items/1", data={"decision": "approved_agent"})
        continued = lan.post(f"{prefix}/requests/R1/continue")
    assert listed.status_code == 200 and "R1" in listed.text and ".env" in listed.text
    for response in (decided, continued):
        assert response.status_code == 403 and response.json()["detail"] == "Only this machine can approve access."
    assert statuses(store) == ["pending"] and store.load_session(ALPHA).code_grants == []


def test_continue_is_refused_while_an_item_is_pending_and_changes_no_decision(tmp_path) -> None:
    app, store, prefix = make_app(tmp_path)
    add_request(store, Item("write", "corpus", "pages", "folder"), Item("write", ".env", "key", "file"))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        local.post(f"{prefix}/requests/R1/items/1", data={"decision": "approved_agent"})
        refused = local.post(f"{prefix}/requests/R1/continue")
        listed = local.get(f"{prefix}/requests")
    assert refused.status_code == 409 and refused.json()["detail"] == "Decide every item first."
    assert statuses(store) == ["approved_agent", "pending"]
    assert "Sensitive: may hold secrets" in listed.text


def _paused_run(store: ProjectStore):
    record = seed_durable_auto(store, auto_id="5" * 32, status="stopped", publish=False)
    record.current_cycle, record.next_participant = 1, 0
    record.continuation_of, record.resume_same_speaker = 1, True
    record.terminal_reason = "paused: Alpha needs access (R1)"
    store.save_auto_run(record)
    return store.load_auto_run(record.id)


def test_continue_resumes_the_auto_run_paused_for_the_request_and_keeps_every_decision(
    tmp_path, monkeypatch
) -> None:
    app, store, prefix = make_app(tmp_path)
    record = _paused_run(store)
    add_request(store, Item("write", "corpus", "pages", "folder"), Item("host", "api.example.org", "api"),
                auto_run=record.number)
    calls: list[tuple] = []

    async def resume(project_id, auto_id, **options):
        calls.append((project_id, auto_id, options))
        return store.load_auto_run(auto_id)

    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        monkeypatch.setattr(app.state.auto_manager, "resume", resume)
        local.post(f"{prefix}/requests/R1/items/1", data={"decision": "approved_agent"})
        local.post(f"{prefix}/requests/R1/items/2", data={"decision": "denied"})
        continued = local.post(f"{prefix}/requests/R1/continue")
    assert continued.status_code == 202 and 'id="auto-status"' in continued.text
    assert calls == [(store.project.id, record.id, {
        "max_cycles": 1, "turn_timeout_seconds": record.future_turn_timeout_seconds,
        "pause_on_blocking_questions": True, "local": True})]
    assert statuses(store) == ["approved_agent", "denied"]


def test_continue_is_refused_when_the_run_is_not_paused_for_this_request(tmp_path, monkeypatch) -> None:
    app, store, prefix = make_app(tmp_path)
    record = _paused_run(store)
    add_request(store, Item("write", "corpus", "pages", "folder"), auto_run=record.number, round_n=2)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        local.post(f"{prefix}/requests/R1/items/1", data={"decision": "denied"})
        refused = local.post(f"{prefix}/requests/R1/continue")
    assert refused.status_code == 409 and refused.json()["detail"] == "Auto is not paused for this request."


def _wait_idle(store: ProjectStore, session_id: str, rounds: int) -> None:
    for _ in range(200):
        config = store.load_session(session_id)
        if len(config.rounds) >= rounds and config.status != "running":
            return
        time.sleep(0.05)
    raise AssertionError("the reply did not finish")


def test_continue_in_chat_sends_the_continuation_message(tmp_path) -> None:
    app, store, prefix = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        local.post(f"/projects/{store.project.id}/chat/run", data={"session_id": ALPHA, "prompt": "Crawl"})
        _wait_idle(store, ALPHA, 1)
        add_request(store, Item("write", "corpus", "pages", "folder"), Item("write", "secret", "no", "folder"))
        local.post(f"{prefix}/requests/R1/items/1", data={"decision": "approved_agent"})
        local.post(f"{prefix}/requests/R1/items/2", data={"decision": "denied"})
        continued = local.post(f"{prefix}/requests/R1/continue")
        _wait_idle(store, ALPHA, 2)
        stale = local.post(f"{prefix}/requests/R1/continue")
    assert continued.status_code == 202
    prompt = (store.rounds_dir(ALPHA) / "round-02.prompt.md").read_text()
    # In chat nothing follows the decisions: the round names the work (user decision 2026-12-03).
    assert prompt.strip() == ('Your access request R1 was decided: "corpus" (write): approved for this agent; '
                              '"secret" (write): denied. Continue the work from your reply in round 1.')
    assert statuses(store) == ["approved_agent", "denied"]
    assert stale.status_code == 409 and stale.json()["detail"] == "Only the agent's latest reply continues."


def test_a_non_blocking_request_has_no_continue(tmp_path) -> None:
    app, store, prefix = make_app(tmp_path)
    add_request(store, Item("write", "corpus", "pages", "folder"), blocking=False)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        local.post(f"{prefix}/requests/R1/items/1", data={"decision": "denied"})
        refused = local.post(f"{prefix}/requests/R1/continue")
    assert refused.status_code == 409 and refused.json()["detail"] == "Only a blocking request continues a turn."


def test_a_chat_round_shows_one_status_line_and_no_buttons(tmp_path) -> None:
    app, store, prefix = make_app(tmp_path)
    add_request(store, Item("write", "corpus", "pages", "folder"), Item("host", "api.example.org", "api"))
    url = f"{prefix}/requests?session={ALPHA}&round=1"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        waiting = local.get(url).text
        local.post(f"{prefix}/requests/R1/items/1", data={"decision": "denied"})
        local.post(f"{prefix}/requests/R1/items/2", data={"decision": "denied"})
        decided = local.get(url).text
    assert "Access request R1 · 2 waiting" in waiting and "<button" not in waiting
    assert 'data-open-access-request="access-requests-R1"' in waiting
    assert "Access request R1 · decided" in decided


def test_network_clients_see_every_access_control_disabled(tmp_path) -> None:
    import re

    app, store, prefix = make_app(tmp_path)
    add_request(store, Item("write", "corpus", "pages", "folder"))
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        remote = lan.get(f"{prefix}/requests").text
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        here = local.get(f"{prefix}/requests").text
    remote_buttons = re.findall(r"<button[^>]*>", remote)
    assert len(remote_buttons) == 4 and all(" disabled" in tag for tag in remote_buttons)
    assert "Only this machine can approve access." in remote
    assert not any(" disabled" in tag for tag in re.findall(r"<button[^>]*>", here)[:3])


def test_continue_auto_is_refused_while_the_paused_request_has_a_waiting_item(tmp_path) -> None:
    app, store, prefix = make_app(tmp_path)
    record = _paused_run(store)
    add_request(store, Item("write", "corpus", "pages", "folder"), Item("write", "more", "x", "folder"),
                auto_run=record.number)
    form = {"additional_cycles": "1", "turn_timeout_seconds": "120", "pause_on_blocking_questions": "true"}
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        local.post(f"{prefix}/requests/R1/items/1", data={"decision": "approved_agent"})
        refused = local.post(f"/projects/{store.project.id}/auto-runs/{record.number}/resume", data=form)
    assert refused.status_code == 409 and refused.json()["detail"] == "Decide every access item first."
    assert store.load_auto_run(record.id).status == "stopped"


def test_every_waiting_item_shows_its_disabled_button_row_to_network_clients(tmp_path) -> None:
    import re

    app, store, prefix = make_app(tmp_path)
    record = _paused_run(store)
    add_request(store, Item("write", ".env", "key", "file"), auto_run=record.number)
    add_request(store, Item("write", "notebooks", "nb", "folder"), Item("host", "pypi.org", "already"))
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        html = lan.get(f"{prefix}/requests").text
    rows = re.findall(r'class="access-item access-item-pending">(.*?)</li>', html, flags=re.DOTALL)
    assert len(rows) == 2
    for row in rows:
        buttons = re.findall(r"<button[^>]*>([^<]*)</button>", row)
        tags = re.findall(r"<button[^>]*>", row)
        assert buttons == ["Approve for this agent", "Approve for the project", "Deny"]
        assert all(" disabled" in tag for tag in tags)


@pytest.mark.parametrize("resumes", [True, False])
def test_chat_continue_resumes_natively_only_where_the_spike_passed(tmp_path, monkeypatch, resumes) -> None:
    from app import code_execution

    app, store, prefix = make_app(tmp_path)
    monkeypatch.setitem(code_execution.RESUME_NEW_SANDBOX, "claude", resumes)
    starts: list[dict] = []
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        local.post(f"/projects/{store.project.id}/chat/run", data={"session_id": ALPHA, "prompt": "Crawl"})
        _wait_idle(store, ALPHA, 1)
        add_request(store, Item("write", "corpus", "pages", "folder"))
        local.post(f"{prefix}/requests/R1/items/1", data={"decision": "approved_agent"})
        real_start = app.state.manager.start

        async def start(project_id, session_id, prompt, **options):
            starts.append(options)
            return await real_start(project_id, session_id, prompt, **options)

        monkeypatch.setattr(app.state.manager, "start", start)
        assert local.post(f"{prefix}/requests/R1/continue").status_code == 202
        _wait_idle(store, ALPHA, 2)
    assert [options.get("force_stateless", False) for options in starts] == [not resumes]


@pytest.mark.asyncio
async def test_a_decision_and_a_grant_removal_hold_the_agents_session_lock(tmp_path, monkeypatch) -> None:
    import httpx

    from app import access_requests
    from app.storage import ProjectStore as Store

    app, store, prefix = make_app(tmp_path)
    add_request(store, Item("write", "corpus", "pages", "folder"))
    held: list[tuple[str, bool, bool]] = []

    def recorder(name, original):
        def wrapped(*args, **kwargs):
            # Runs in a worker thread: only reads the lock state the route left.
            locks = app.state.locks
            held.append((name, locks.project_lock(store.project.id).locked(),
                         locks.session_lock(store.project.id, ALPHA).locked()))
            return original(*args, **kwargs)
        return wrapped

    monkeypatch.setattr(access_requests.RequestStore, "decide",
                        recorder("decide", access_requests.RequestStore.decide))
    monkeypatch.setattr(Store, "update_session_grants", recorder("remove", Store.update_session_grants))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=LOCAL),
                                     base_url="http://localhost") as client:
            decided = await client.post(f"{prefix}/requests/R1/items/1", data={"decision": "approved_agent"})
            removed = await client.post(f"{prefix}/sessions/{ALPHA}/code-grants",
                                        data={"kind": "write", "value": "corpus"})
    assert decided.status_code == 204 and removed.status_code == 200
    # The runner saves an agent's config under its session lock only (turn finalize): a
    # grant write under the project lock alone could lose the round's end or the grant.
    assert ("decide", True, True) in held and ("remove", True, True) in held, held


@pytest.mark.asyncio
async def test_a_turn_ending_during_a_decision_keeps_both_the_round_and_the_grant(tmp_path, monkeypatch) -> None:
    import asyncio
    import threading

    import httpx

    from app.storage import ProjectStore as Store

    app, store, prefix = make_app(tmp_path)
    add_request(store, Item("write", "corpus", "pages", "folder"))
    config = store.load_session(ALPHA)
    config.status = "running"
    store.save_session(config)
    loaded, finalized = threading.Event(), threading.Event()
    original = Store.update_session_grants

    def paused_between_load_and_save(self, session_id, change):
        def change_then_wait(config):
            change(config)
            loaded.set()  # the decision holds a copy of the config from before the turn ended
            finalized.wait(5)
        return original(self, session_id, change_then_wait)

    monkeypatch.setattr(Store, "update_session_grants", paused_between_load_and_save)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=LOCAL),
                                     base_url="http://localhost") as client:
            lock = app.state.locks.session_lock(store.project.id, ALPHA)
            await lock.acquire()  # the runner finalizing the turn
            decision = asyncio.create_task(
                client.post(f"{prefix}/requests/R1/items/1", data={"decision": "approved_agent"}))
            await asyncio.to_thread(loaded.wait, 1)  # set at once only when the lock is not taken
            ended = store.load_session(ALPHA)
            ended.status, ended.cli_session_id = "idle", "native-1"
            store.save_session(ended)
            lock.release()
            finalized.set()
            response = await decision
    assert response.status_code == 204
    saved = store.load_session(ALPHA)
    assert (saved.status, saved.cli_session_id, saved.code_grants) == ("idle", "native-1", ["corpus"])


def test_sensitivity_is_read_from_the_target_when_shown(tmp_path) -> None:
    app, store, prefix = make_app(tmp_path)
    add_request(store, Item("write", "sub/.env", "key", "file"), Item("write", "notes", "n", "folder"))
    requests = RequestStore(store)
    book = requests.load()
    for item in book.requests[0].items:
        item.sensitive = False  # as stored before nested names were flagged
    requests._save(book)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        listed = local.get(f"{prefix}/requests")
    assert listed.text.count("Sensitive: may hold secrets") == 1


def test_a_waiting_hosts_private_resolution_warning_is_shown_in_its_row(tmp_path) -> None:
    app, store, prefix = make_app(tmp_path)
    add_request(store, Item("host", "intranet.example.org", "wiki"))
    RequestStore(store).note_host_warnings(
        {"intranet.example.org": "intranet.example.org resolves to a private address (10.0.0.5)"})
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        listed = local.get(f"{prefix}/requests")
        local.post(f"{prefix}/requests/R1/items/1", data={"decision": "denied"})
        decided = local.get(f"{prefix}/requests")
    row = listed.text.split('id="access-requests-R1-1"', 1)[1].split("</li>", 1)[0]
    assert "Warning: intranet.example.org resolves to a private address (10.0.0.5)" in row
    assert "resolves to a private address" not in decided.text


def test_every_waiting_request_is_listed_even_behind_many_settled_ones(tmp_path) -> None:
    from app.routes.requests import SHOWN

    app, store, prefix = make_app(tmp_path)
    add_request(store, Item("write", "oldest", "r", "folder"))  # R1 stays waiting
    for index in range(SHOWN + 3):
        add_request(store, Item("write", f"later{index}", "r", "folder"))
        RequestStore(store).decide(f"R{index + 2}", 0, "denied")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        listed = local.get(f"{prefix}/requests")
    assert 'id="access-requests-R1-1"' in listed.text
    shown = listed.text.count('class="access-request ') + listed.text.count('class="access-request"')
    assert shown == SHOWN
    assert f'id="access-requests-R{SHOWN + 4}"' in listed.text and 'id="access-requests-R5"' not in listed.text


def test_the_list_revision_follows_what_continue_allows(tmp_path) -> None:
    from app.routes.requests import access_state

    app, store, prefix = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        local.post(f"/projects/{store.project.id}/sessions/{ALPHA}/run", data={"prompt": "Hi"})
        _wait_idle(store, ALPHA, 1)
        add_request(store, Item("write", "corpus", "pages", "folder"))
        RequestStore(store).decide("R1", 0, "approved_agent")
        config = store.load_session(ALPHA)
        config.status = "running"  # the reply that filed it still runs
        store.save_session(config)
        replying = access_state(store)
        shown = local.get(f"{prefix}/requests").text
        config.status = "idle"
        store.save_session(config)
        ended = access_state(store)
    # The stream sends access_state; the page compares it with the section's data-revision.
    assert f'data-revision="{replying}"' in shown
    assert ended != replying


def test_continue_is_refused_for_a_request_from_a_cleared_context(tmp_path) -> None:
    from app.access_requests import CLEARED_CONTEXT

    app, store, prefix = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        local.post(f"/projects/{store.project.id}/chat/run", data={"session_id": ALPHA, "prompt": "Crawl"})
        _wait_idle(store, ALPHA, 1)
        add_request(store, Item("write", "corpus", "pages", "folder"))
        local.post(f"{prefix}/requests/R1/items/1", data={"decision": "approved_agent"})
        cleared = local.post(f"/projects/{store.project.id}/sessions/{ALPHA}/context/clear")
        refused = local.post(f"{prefix}/requests/R1/continue")
        listed = local.get(f"{prefix}/requests")
    assert cleared.status_code < 400, cleared.text
    assert CLEARED_CONTEXT == "This request belongs to a cleared context. Start a new message to continue the work."
    assert refused.status_code == 409 and refused.json()["detail"] == CLEARED_CONTEXT
    assert CLEARED_CONTEXT in listed.text
    assert len(store.load_session(ALPHA).rounds) == 1


@pytest.mark.asyncio
async def test_a_continuation_turn_refuses_when_the_context_was_cleared_meanwhile(tmp_path) -> None:
    from app.access_requests import CLEARED_CONTEXT
    from app.storage import ConflictError

    app, store, prefix = make_app(tmp_path)
    async with app.router.lifespan_context(app):
        manager = app.state.manager
        await manager.wait(await manager.start(store.project.id, ALPHA, "Crawl"))
        # Continue passed its check, then Clear context won the lock before the turn started.
        await manager.clear_context(store.project.id, ALPHA)
        with pytest.raises(ConflictError, match="cleared context"):
            await manager.start(store.project.id, ALPHA, "continue", continues_round=1)
    assert len(store.load_session(ALPHA).rounds) == 1
    assert CLEARED_CONTEXT


def test_a_save_during_a_page_render_never_leaves_a_stale_page_with_the_current_revision(
    tmp_path, monkeypatch,
) -> None:
    import re

    from app.routes.requests import access_state

    app, store, prefix = make_app(tmp_path)
    add_request(store, Item("host", "intranet.example.org", "api"))
    original = RequestStore.load
    saved: list[int] = []

    def load_then_save_concurrently(self):
        book = original(self)
        if not saved:
            saved.append(1)
            time.sleep(0.01)  # a new mtime for the concurrent save
            RequestStore(store).note_host_warnings({"intranet.example.org": "resolves to 10.0.0.5"})
        return book

    monkeypatch.setattr(RequestStore, "load", load_then_save_concurrently)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        page = local.get(f"{prefix}/requests")
    monkeypatch.setattr(RequestStore, "load", original)

    assert page.status_code == 200 and "10.0.0.5" not in page.text  # rendered from the earlier history
    shown = re.search(r'data-revision="([^"]+)"', page.text).group(1)
    assert shown != access_state(store)  # so the next state the stream sends refreshes it


@pytest.mark.asyncio
@pytest.mark.parametrize(("then", "status", "turns"), [("agree", "converged", 6), ("continue", "limit_reached", 7)])
async def test_continue_after_a_restart_keeps_a_saved_n_agree(tmp_path, monkeypatch, then, status, turns) -> None:
    outputs = [PlannedOutput(f"one {i}", "continue") for i in range(3)]
    outputs += [PlannedOutput("two", "agree"), PlannedOutput("Need a folder", access=_access(_write("corpus")))]
    manager, _factory, project_id, ids, store = auto_manager_fixture(tmp_path, outputs, participants=3)
    enable_code(store, monkeypatch, ids[1])
    created = await manager.create(project_id, topic="T", participant_ids=ids, agreement_policy="n_agree",
                                   agreement_threshold=2, max_cycles=2, preparation_enabled=False)
    paused = await wait_for_auto_terminal(manager, project_id, created.id)
    assert paused.terminal_reason == "paused: Agent 2 needs access (R1)"

    # A new server over the same home: only what is on disk is left.
    app = create_app(settings_override=Settings(home=tmp_path / "home", run_timeout=10),
                     provider_commands={"claude": "/missing/claude", "codex": "/missing/codex"},
                     adapter_factory_override=RecordingAutoFactory(
                         [PlannedOutput("more", then), PlannedOutput("last", "continue")]))
    prefix = f"/projects/{project_id}"
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=LOCAL)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            assert (await client.post(f"{prefix}/requests/R1/items/1", data={"decision": "denied"})).status_code == 204
            assert (await client.post(f"{prefix}/requests/R1/continue")).status_code == 202
        record = await wait_for_auto_terminal(app.state.auto_manager, project_id, created.id)
    assert (record.status, len(record.discussion)) == (status, turns), record.terminal_reason
    assert (record.agreement_policy, record.agreement_threshold) == ("n_agree", 2)
    last = ProjectStore(store.project).load_auto_run(created.id).resumptions[-1]
    assert (last.agreement_policy, last.agreement_threshold) == ("n_agree", 2)
    if then == "agree":
        assert record.terminal_reason == "2 of 3 participants agreed"
