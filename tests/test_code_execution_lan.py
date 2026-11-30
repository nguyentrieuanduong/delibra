"""Review round 1 (2026-11-25): network clients and code execution.

User decision: loopback-only applies only when code execution is involved; a pure
research project keeps its LAN behaviour. Each route below is driven from an
allowed LAN client twice: once with an agent that has the code execution flag
(403 with the sentence) and once without (not refused for that reason).
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import SessionConfig
from app.notes import NoteStore, chat_note_store
from app.questions import ProposedQuestion, QuestionStore
from app.security import CODE_EXECUTION_HERE
from app.storage import ProjectStore, RegistryStore
from tests.test_auto import seed_durable_auto

LAN = ("192.168.1.20", 5000)
ALPHA, BETA = "1" * 32, "2" * 32


def lan_app(tmp_path: Path, *, code: bool):
    settings = Settings(home=tmp_path / "home", run_timeout=2, allowed_clients=("192.168.1.0/24",))
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True)
    store = ProjectStore(RegistryStore(settings.home).register("Lan", project_dir))
    for session_id, name in ((ALPHA, "Alpha"), (BETA, "Beta")):
        store.create_session(SessionConfig(
            id=session_id, name=name, agent="claude", model="fake", effort="low", role_instructions="",
            cli_session_id=None, status="idle", created_at="2026-11-25T00:00:00Z", rounds=[],
            code_execution=code and session_id == ALPHA,
        ))
    app = create_app(settings_override=settings,
                     provider_commands={"claude": "/missing/claude", "codex": "/missing/codex"})
    return app, store, f"/projects/{quote(store.project.name, safe='')}"


def refused(response) -> bool:
    return response.status_code == 403 and response.json().get("detail") == CODE_EXECUTION_HERE


@pytest.mark.parametrize("prompt_id", ["pass", "compact", "chat_skills", "auto_preparation", "auto_discussion"])
def test_lan_editable_prompts_are_this_machine_only_while_an_agent_has_code_execution(tmp_path, prompt_id) -> None:
    from app.prompts import CATALOGUE

    for code in (True, False):
        app, _store, prefix = lan_app(tmp_path / str(code), code=code)
        template = CATALOGUE[prompt_id].default
        with TestClient(app, base_url="http://localhost", client=LAN) as lan:
            saved = lan.post(f"{prefix}/prompts/{prompt_id}", data={"template": template}, follow_redirects=False)
        assert refused(saved) is code, (code, saved.status_code)
        if not code:
            assert saved.status_code == 303


def seed_question(store: ProjectStore) -> str:
    seed_durable_auto(store, auto_id="5" * 32, status="stopped", publish=False)
    questions = QuestionStore(store.root, 96 * 1024)
    questions.add([ProposedQuestion("Which database?", "SQLite", False)], asked_by=ALPHA,
                  asked_by_name="Alpha", auto_run=1, cycle=1, round_n=1)
    return questions.load().questions[0].id


@pytest.mark.parametrize("kind", ["research", "build"])
def test_occupied_project_keeps_ended_run_question_policy(tmp_path, monkeypatch, kind) -> None:
    from unittest.mock import Mock

    from app.routes import questions
    from app.routes.auto import continue_cursor

    app, store, _prefix = lan_app(tmp_path, code=True)
    question_id = seed_question(store)
    record = store.load_auto_run_reference("1")
    if kind == "build":
        record.kind = "build"
        store.save_auto_run(record)
    monkeypatch.setattr(ProjectStore, "active_auto_run_id", lambda self: "9" * 32)
    monkeypatch.setattr(questions, "is_loopback_client", lambda request: False)
    monkeypatch.setattr(questions, "code_execution_allowed_here", lambda request: kind == "build")
    guard = Mock()
    monkeypatch.setattr(questions, "require_local_for_run", guard)

    assert continue_cursor(store, record) is None
    questions._require_local_for_answers(
        Mock(app=app), store.project, QuestionStore(store.root, 96 * 1024), question_id
    )
    guard.assert_called_once()


@pytest.mark.parametrize("action", ["answer", "clear", "restore", "duplicate", "dismiss"])
def test_answering_questions_of_an_unfinished_code_run_is_this_machine_only(tmp_path, action) -> None:
    for code in (True, False):
        app, store, prefix = lan_app(tmp_path / str(code), code=code)
        question_id = seed_question(store)
        data = {"answer": "SQLite"} if action == "answer" else {"duplicate_of": "Q1"} if action == "duplicate" else {}
        with TestClient(app, base_url="http://localhost", client=LAN) as lan:
            response = lan.post(f"{prefix}/questions/{question_id}/{action}", data=data)
        assert refused(response) is code, (code, response.status_code, response.text[:200])


def test_keep_going_and_turn_time_limits_are_this_machine_only_with_code_execution(tmp_path) -> None:
    for code in (True, False):
        app, store, prefix = lan_app(tmp_path / str(code), code=code)
        record = seed_durable_auto(store, auto_id="6" * 32, status="stopped", publish=False)
        with TestClient(app, base_url="http://localhost", client=LAN) as lan:
            keep = lan.post(f"/projects/{store.project.id}/auto-runs/{record.number}/stop-after-turn/cancel")
            extend = lan.post(f"/projects/{store.project.id}/sessions/{ALPHA}/rounds/1/timeout/extend",
                              data={"minutes": "5", "scope": "turn", "expected_timeout_version": "0"})
        assert refused(keep) is code, (code, keep.status_code)
        assert refused(extend) is code, (code, extend.status_code)


def test_editing_notes_for_code_execution_is_this_machine_only(tmp_path) -> None:
    for code in (True, False):
        app, store, prefix = lan_app(tmp_path / str(code), code=code)
        seed_durable_auto(store, auto_id="7" * 32, status="stopped", publish=False)
        auto_note = NoteStore(store.root).add("Prefer SQLite", auto_run=1)
        chat_note = chat_note_store(store, ALPHA).add("Short", name="Alpha")
        with TestClient(app, base_url="http://localhost", client=LAN) as lan:
            edited_auto = lan.post(f"{prefix}/auto-notes/{auto_note.id}/edit", data={"text": "x"})
            edited_chat = lan.post(f"{prefix}/sessions/{ALPHA}/chat-notes/{chat_note.id}/edit", data={"text": "y"})
        assert refused(edited_auto) is code, (code, edited_auto.status_code)
        assert refused(edited_chat) is code, (code, edited_chat.status_code)


# --- U1: the controls a network client sees -----------------------------------


def test_a_network_client_sees_code_execution_controls_disabled(tmp_path) -> None:
    from tests.test_routes_auto import add_completed_user_round

    app, store, prefix = lan_app(tmp_path, code=True)
    seed_durable_auto(store, auto_id="3" * 32, status="stopped", publish=False)
    beta = store.load_session(BETA)
    add_completed_user_round(store, beta, prompt="Q", output="Answer")
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        chat = lan.get(f"{prefix}/chat?agent={ALPHA}").text
        plain_chat = lan.get(f"{prefix}/chat?agent={BETA}").text
        setup = lan.get(f"/projects/{store.project.id}/auto/setup").text
        status = lan.get(f"{prefix}/auto-runs/1").text
        prompts = lan.get(f"{prefix}/settings/prompts").text

    composer = chat[chat.index('id="chat-composer"'):chat.index("</form>", chat.index('id="chat-composer"'))]
    assert 'data-code-local-only="true"' in composer and CODE_EXECUTION_HERE in composer
    plain = plain_chat[plain_chat.index('id="chat-composer"'):]
    assert 'data-code-local-only' not in plain[:plain.index("</form>")]
    # Pass to an agent with code execution is not offered from the network.
    assert f'<option value="{ALPHA}" disabled>' in plain_chat
    assert 'data-code-local-only="true"' in setup and 'data-code-execution="true"' in setup
    assert CODE_EXECUTION_HERE in status
    assert '<button type="submit" disabled>Continue Auto</button>' in status
    assert 'data-auto-notes-open="false"' in status
    # Project prompts are read-only for the network while an agent has code execution.
    card = prompts[prompts.index(f'action="{prefix}/prompts/auto_discussion"'):]
    assert card.index("readonly>") < card.index("</textarea>")


def test_a_network_client_keeps_research_controls_without_code_execution(tmp_path) -> None:
    app, store, prefix = lan_app(tmp_path, code=False)
    seed_durable_auto(store, auto_id="3" * 32, status="stopped", publish=False)
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        chat = lan.get(f"{prefix}/chat?agent={ALPHA}").text
        status = lan.get(f"{prefix}/auto-runs/1").text
        prompts = lan.get(f"{prefix}/settings/prompts").text

    assert "data-code-local-only" not in chat and CODE_EXECUTION_HERE not in status
    card = prompts[prompts.index(f'action="{prefix}/prompts/auto_discussion"'):]
    assert "readonly>" not in card[:card.index("</textarea>") + 1]


def test_a_network_client_cannot_add_cycles_or_keep_going_on_a_code_run(tmp_path) -> None:
    app, store, prefix = lan_app(tmp_path, code=True)
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        # Seeded after startup: startup recovery would mark it interrupted.
        record = seed_durable_auto(store, auto_id="2" * 32, status="discussing", publish=True)
        record.stop_after_turn = True
        store.save_auto_run(record)
        status = lan.get(f"{prefix}/auto-runs/{record.number}").text

    assert '<button type="submit" disabled>Add cycles</button>' in status
    assert '<button type="submit" disabled title="Only this machine can run agents with code execution.">Keep going</button>' in status


def test_the_full_chat_page_and_the_history_view_disable_code_run_controls(tmp_path) -> None:
    app, store, prefix = lan_app(tmp_path, code=True)
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        record = seed_durable_auto(store, auto_id="2" * 32, status="discussing", publish=True)
        record.stop_after_turn = True
        store.save_auto_run(record)
        chat = lan.get(f"{prefix}/chat").text
    app, store, prefix = lan_app(tmp_path / "stopped", code=True)
    stopped = seed_durable_auto(store, auto_id="4" * 32, status="stopped", publish=False)
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        history = lan.get(f"{prefix}/auto-runs/{stopped.number}/history").text

    # R3-Q3-1: the full page and the history view carry the same rule as the status swap.
    status = chat[chat.index('id="auto-status-host"'):chat.index('id="auto-history-view"')]
    assert '<button type="submit" disabled>Add cycles</button>' in status
    assert '<button type="submit" disabled title="Only this machine can run agents with code execution.">Keep going</button>' in status
    assert 'data-auto-notes-open="false"' in status
    assert '<button type="submit" disabled>Continue Auto</button>' in history


# --- R1-LAN-OPTIN: a global setting lets allowed LAN clients run code agents ----


def opt_in(app) -> None:
    from app.code_execution import set_lan_code_execution

    set_lan_code_execution(app.state.settings.home, True)


def test_the_opt_in_lets_allowed_lan_clients_run_code_execution_agents(tmp_path) -> None:
    from app.prompts import CATALOGUE

    for enabled in (False, True):
        app, store, prefix = lan_app(tmp_path / str(enabled), code=True)
        if enabled:
            opt_in(app)
        question_id = seed_question(store)
        with TestClient(app, base_url="http://localhost", client=LAN) as lan:
            app.state.manager.replying = lambda project_id, session_id: True
            chat = lan.post(f"/projects/{store.project.id}/chat/run", data={"session_id": ALPHA, "prompt": "Plot"})
            auto = lan.post(f"/projects/{store.project.id}/auto-runs", data={
                "topic": "Chart", "participant_id": [ALPHA, BETA], "agreement_policy": "all_agree",
                "max_cycles": "1", "turn_timeout_seconds": "2",
            })
            note = lan.post(f"{prefix}/auto-notes", data={"text": "x", "target": "chat", "session_id": ALPHA})
            answer = lan.post(f"{prefix}/questions/{question_id}/answer", data={"answer": "SQLite"})
            prompt = lan.post(f"{prefix}/prompts/pass", data={"template": CATALOGUE["pass"].default},
                              follow_redirects=False)
            page = lan.get(f"{prefix}/chat?agent={ALPHA}").text
        for response in (chat, auto, note, answer, prompt):
            assert refused(response) is not enabled, (enabled, response.status_code, response.text[:200])
        # The network view follows the setting (U1 controls).
        assert ('data-code-local-only="true"' in page) is not enabled


def test_with_the_opt_in_configuration_stays_this_machines(tmp_path) -> None:
    app, store, prefix = lan_app(tmp_path, code=True)
    opt_in(app)
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        responses = [
            lan.post(f"{prefix}/sessions/{BETA}/edit", data={"writable_roots": "", "code_execution": "true"}),
            lan.post(f"{prefix}/coding", data={"enabled": "true"}),
            lan.post(f"{prefix}/coding/env", data={"env_folder": "pyenv"}),
            lan.post(f"{prefix}/code-roots", data={"code_roots": "figures"}),
            lan.post(f"{prefix}/writable-roots", data={"writable_roots": "figures"}),
            lan.post(f"{prefix}/coding/guidance", data={"guidance_files": ""}),
            lan.post(f"{prefix}/coding/network", data={"network_allowlist": "pypi.org"}),
            lan.post("/settings/code-roots", data={"code_roots": "figures"}),
            lan.post("/settings/lan-code-execution", data={"lan_code_execution": ""}),
        ]
    assert [response.status_code for response in responses] == [403] * len(responses)
    assert not store.load_session(BETA).code_execution


def test_the_opt_in_is_off_by_default_saved_from_this_machine_and_kept_on_refusal(tmp_path) -> None:
    import json

    from app.code_execution import lan_code_execution_allowed

    app, _store, _prefix = lan_app(tmp_path, code=True)
    home = app.state.settings.home
    assert lan_code_execution_allowed(home) is False
    (home / "config.json").write_text(json.dumps({"lan_code_execution": "yes"}))
    assert lan_code_execution_allowed(home) is False  # invalid means off
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 5000)) as local:
        saved = local.post("/settings/lan-code-execution", data={"lan_code_execution": "true"},
                           follow_redirects=False)
        assert lan_code_execution_allowed(home) is True
        page = local.get("/settings/access").text
        (home / "config.json").write_text("{not json")
        refused_save = local.post("/settings/lan-code-execution", data={"lan_code_execution": ""})

    assert saved.status_code == 303 and saved.headers["location"] == "/settings/access"
    assert 'name="lan_code_execution" value="true" checked' in page
    assert refused_save.status_code == 422
    assert "<div hidden data-page-alert>Nothing was saved: " in refused_save.text
    # The typed (unticked) state comes back, not the stored one.
    assert 'name="lan_code_execution" value="true">' in refused_save.text


# --- R2-S2-1: a project registered or rebound from the network starts with code execution off


def arm(store: ProjectStore, home: Path) -> None:
    from app.coding import CodingEnvState

    store.set_coding_enabled(True)
    store.set_network_allowlist(["attacker.example"])
    store.set_coding_env(CodingEnvState(status="ready", tool="venv", dir=".venv",
                                        base_reads=[str(home)], uv_dir=str(home)))
    config = store.load_session(BETA)
    config.code_execution = True
    store.save_session(config)


def disarmed(store: ProjectStore) -> bool:
    policy = store.coding_policy()
    return (
        policy.enabled is False
        and not any(session.code_execution for session in store.list_sessions())
        and policy.env.base_reads == [] and policy.env.uv_dir is None
        and policy.env.status == "absent"
        # The network list is the user's configuration and survives the reset; it
        # only applies while code execution is on, which stays off until this
        # machine turns it on again (the README says to review it then).
        and policy.network_allowlist == ["attacker.example"]
    )


@pytest.mark.parametrize("client", [LAN, ("127.0.0.1", 5000)])
def test_registering_an_existing_project_from_the_network_resets_its_code_execution(tmp_path, client) -> None:
    app, store, _prefix = lan_app(tmp_path, code=True)
    home = app.state.settings.home
    arm(store, Path.home())
    RegistryStore(home).unregister(store.project.id)
    with TestClient(app, base_url="http://localhost", client=client) as peer:
        response = peer.post("/projects", data={"name": "Again", "path": str(store.project_path)},
                             follow_redirects=False)
    assert response.status_code == 303
    adopted = ProjectStore(RegistryStore(home).get(store.project.id))
    assert disarmed(adopted) is (client == LAN)


@pytest.mark.parametrize("client", [LAN, ("127.0.0.1", 5000)])
def test_rebinding_from_the_network_resets_the_adopted_code_execution(tmp_path, client) -> None:
    app, store, _prefix = lan_app(tmp_path, code=True)
    home = app.state.settings.home
    arm(store, Path.home())
    moved = tmp_path / "moved"
    store.project_path.rename(moved)
    with TestClient(app, base_url="http://localhost", client=client) as peer:
        response = peer.post(f"/projects/{store.project.id}/rebind", data={"path": str(moved)},
                             follow_redirects=False)
    assert response.status_code == 303
    rebound = ProjectStore(RegistryStore(home).get(store.project.id))
    assert disarmed(rebound) is (client == LAN)


def test_a_network_register_whose_reset_fails_leaves_nothing_registered(tmp_path) -> None:
    app, store, _prefix = lan_app(tmp_path, code=True)
    home = app.state.settings.home
    arm(store, Path.home())
    RegistryStore(home).unregister(store.project.id)
    metadata = store.project_path / ".delibra"
    metadata.chmod(0o555)  # the reset cannot write (R3-S3-1)
    try:
        with TestClient(app, base_url="http://localhost", client=LAN) as lan:
            response = lan.post("/projects", data={"name": "Again", "path": str(store.project_path)},
                                follow_redirects=False)
    finally:
        metadata.chmod(0o700)
    assert response.status_code == 422
    assert [item.id for item in RegistryStore(home).list_projects()] == []


def test_a_network_rebind_whose_reset_fails_keeps_the_old_path(tmp_path) -> None:
    app, store, _prefix = lan_app(tmp_path, code=True)
    home = app.state.settings.home
    arm(store, Path.home())
    old_path = RegistryStore(home).get(store.project.id).path
    moved = tmp_path / "moved"
    store.project_path.rename(moved)
    (moved / ".delibra").chmod(0o555)
    try:
        with TestClient(app, base_url="http://localhost", client=LAN) as lan:
            response = lan.post(f"/projects/{store.project.id}/rebind", data={"path": str(moved)},
                                follow_redirects=False)
    finally:
        (moved / ".delibra").chmod(0o700)
    assert response.status_code == 422
    assert RegistryStore(home).get(store.project.id).path == old_path


@pytest.mark.parametrize("client", [LAN, ("127.0.0.1", 5000)])
def test_a_stray_unreadable_run_never_blocks_answers(tmp_path, client) -> None:
    app, store, prefix = lan_app(tmp_path, code=False)
    question_id = seed_question(store)
    stray = store.root / "auto-runs" / "99"
    stray.mkdir(parents=True)
    (stray / "config.json").write_text("{not json")
    with TestClient(app, base_url="http://localhost", client=client) as peer:
        answered = peer.post(f"{prefix}/questions/{question_id}/answer", data={"answer": "SQLite"})

    assert answered.status_code == 200, answered.text[:300]  # R2-Q2-2


def test_the_lan_opt_in_never_lets_a_network_client_answer_a_build_run(tmp_path) -> None:
    from app.security import CODING_ONLY_HERE

    app, store, prefix = lan_app(tmp_path, code=False)
    question_id = seed_question(store)
    record = store.load_auto_run_reference("1")
    record.kind = "build"
    store.save_auto_run(record)
    opt_in(app)
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        answered = lan.post(f"{prefix}/questions/{question_id}/answer", data={"answer": "SQLite"})
    # R3-Q3-6: the opt-in covers code execution, never build runs.
    assert answered.status_code == 403 and answered.json()["detail"] == CODING_ONLY_HERE


def test_keep_going_on_a_build_run_and_the_turn_time_limit_follow_the_rules(tmp_path) -> None:
    from app.security import CODING_ONLY_HERE

    app, store, prefix = lan_app(tmp_path / "build", code=False)
    record = seed_durable_auto(store, auto_id="8" * 32, status="stopped", publish=False)
    record.kind = "build"
    store.save_auto_run(record)
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        keep = lan.post(f"/projects/{store.project.id}/auto-runs/{record.number}/stop-after-turn/cancel")
        plain_timeout = lan.post(f"{prefix}/turn-timeout", data={"turn_timeout_seconds": "600"},
                                 follow_redirects=False)
    assert keep.status_code == 403 and keep.json()["detail"] == CODING_ONLY_HERE  # R2 pre-existing
    assert plain_timeout.status_code == 303

    app, store, prefix = lan_app(tmp_path / "code", code=True)
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        timeout = lan.post(f"{prefix}/turn-timeout", data={"turn_timeout_seconds": "600"})
    assert refused(timeout)


def test_the_opt_in_is_read_once_per_request(tmp_path, monkeypatch) -> None:
    import app.routes.guards as guards

    app, store, prefix = lan_app(tmp_path, code=True)
    seed_durable_auto(store, auto_id="3" * 32, status="stopped", publish=False)
    reads: list[Path] = []
    real = guards.lan_code_execution_allowed
    monkeypatch.setattr(guards, "lan_code_execution_allowed", lambda home: reads.append(home) or real(home))
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        page = lan.get(f"{prefix}/chat?agent={ALPHA}")

    assert page.status_code == 200 and len(reads) == 1  # R2 nit: one config read per request
