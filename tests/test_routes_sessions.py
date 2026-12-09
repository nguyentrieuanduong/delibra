from __future__ import annotations

import json
from pathlib import Path
import sys
from urllib.parse import parse_qs, quote, urlsplit

from fastapi.testclient import TestClient
import pytest

from app.agents.base import AgentEvent, Command, RunContext
from app.agents.claude import ClaudeAdapter
from app.config import Settings
from app.main import create_app
from app.models import (
    ContextObservation,
    RoundRecord,
    SessionConfig,
    SourceDescriptor,
)
from app.storage import (
    ProjectStore,
    RegistryStore,
    SessionMigrationIssue,
    SessionMigrationStatus,
    StorageError,
    atomic_write_json,
)


FAKE_CLI = Path(__file__).with_name("fake_cli.py")


def session_config(session_id: str, name: str) -> SessionConfig:
    return SessionConfig(
        id=session_id,
        name=name,
        agent="claude",
        model="sonnet",
        effort="high",
        role_instructions="",
        cli_session_id=None,
        status="idle",
        created_at="2026-07-29T00:00:00Z",
        rounds=[],
    )


def create_legacy_session(store: ProjectStore, config: SessionConfig) -> Path:
    destination = store.sessions_root / config.id
    destination.mkdir(mode=0o700)
    (destination / "rounds").mkdir(mode=0o700)
    workspace = destination / "workspace"
    workspace.mkdir(mode=0o700)
    (workspace / ".tmp").mkdir(mode=0o700)
    (workspace / "inputs").mkdir(mode=0o700)
    atomic_write_json(destination / "config.json", config.to_dict())
    store._invalidate_session_directory_cache()
    return destination


class RecordingAdapter:
    EFFORT_LEVELS = ["low", "medium", "high", "xhigh", "max"]
    RESUME_AFTER_CONFIG_CHANGE = True

    def __init__(self, observations: list[dict]) -> None:
        self.observations = observations
        self._final = ""

    def build_command(self, config: SessionConfig, context: RunContext) -> Command:
        self.observations.append(
            {
                "model": config.model,
                "effort": config.effort,
                "context": context,
            }
        )
        return Command(
            [sys.executable, str(FAKE_CLI), "--mode", "success"],
            context.user_prompt,
        )

    def parse_line(self, line: str) -> list[AgentEvent]:
        payload = json.loads(line)
        kind = payload.get("kind")
        if kind == "init":
            return [AgentEvent("init", cli_session_id=payload.get("session_id"))]
        if kind == "delta":
            return [AgentEvent("text_delta", payload.get("text", ""))]
        if kind == "progress":
            return [AgentEvent("progress", "Fake progress")]
        if kind == "result":
            self._final = payload.get("text", "")
            return [AgentEvent("result", self._final)]
        return []

    def final_text(self) -> str:
        return self._final


def seeded_client(
    tmp_path: Path,
    *,
    observations: list[dict] | None = None,
    project_name: str = "Sessions",
    local: bool = False,
):
    settings = Settings(home=tmp_path / "home")
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    registry = RegistryStore(settings.home)
    project = registry.register(project_name, project_dir)
    app = create_app(
        settings_override=settings,
        provider_commands={"claude": "/missing/claude", "codex": "/missing/codex"},
        adapter_factory_override=(
            (lambda config: RecordingAdapter(observations))
            if observations is not None
            else None
        ),
    )
    # local: a loopback peer, for this-machine-only routes such as project writable roots.
    peer = {"client": ("127.0.0.1", 5000)} if local else {}
    return TestClient(app, base_url="http://localhost", **peer), project, ProjectStore(project)


def create_session(client: TestClient, project_id: str, **overrides):
    form = {
        "name": "Researcher",
        "agent": "claude",
        "model": "sonnet",
        "effort": "max",
        "role_instructions": "Be rigorous.",
    }
    form.update(overrides)
    return client.post(
        f"/projects/{project_id}/sessions",
        data=form,
        follow_redirects=False,
    )


def created_session_id(response) -> str:
    location = urlsplit(response.headers["location"])
    return parse_qs(location.query)["agent"][0]


def seed_completed_round(store: ProjectStore, session_id: str) -> None:
    config = store.load_session(session_id)
    config.cli_session_id = "original-native-id"
    config.rounds.append(
        RoundRecord(
            n=1,
            status="complete",
            error=None,
            warnings=[],
            agent=config.agent,
            model=config.model,
            effort=config.effort,
            started_at="2026-07-17T00:00:00Z",
            finished_at="2026-07-17T00:00:01Z",
            source=SourceDescriptor(type="user"),
        )
    )
    store.save_session(config)
    rounds = store.rounds_dir(session_id)
    (rounds / "round-01.prompt.md").write_text("Initial question", encoding="utf-8")
    (rounds / "round-01.md").write_text("Initial answer", encoding="utf-8")


def finish_stream(client: TestClient, project_id: str, session_id: str, round_n: int) -> None:
    url = f"/projects/{project_id}/sessions/{session_id}/rounds/{round_n}/stream"
    with client.stream("GET", url) as response:
        assert response.status_code == 200
        assert any(line == "event: done" for line in response.iter_lines())


def test_canonical_project_name_session_urls_and_legacy_uuid_mutation(
    tmp_path: Path,
) -> None:
    client, project, _ = seeded_client(tmp_path, project_name="Route Matrix")
    project_prefix = "/projects/Route%20Matrix"

    with client:
        created = create_session(client, project.id)
        session_id = created_session_id(created)
        page = client.get(f"{project_prefix}/sessions/{session_id}")

    assert created.status_code == 303
    assert created.headers["location"] == f"{project_prefix}/chat?agent={session_id}"
    assert page.status_code == 200
    assert f'href="{project_prefix}"' in page.text
    assert f'hx-post="{project_prefix}/sessions/{session_id}/run"' in page.text


def test_create_session_validates_provider_specific_effort_and_renders_controls(
    tmp_path: Path,
) -> None:
    client, project, store = seeded_client(tmp_path)
    with client:
        claude = create_session(client, project.id)
        assert claude.status_code == 303

        codex = create_session(
            client,
            project.id,
            name="Critic",
            agent="codex",
            model="gpt-5.4",
            effort="minimal",
        )
        assert codex.status_code == 303

        assert create_session(client, project.id, effort="minimal").status_code == 422
        assert create_session(
            client, project.id, agent="codex", effort="max"
        ).status_code == 422
        assert create_session(client, project.id, agent="other").status_code == 422
        assert create_session(client, project.id, model="  ").status_code == 422
        assert create_session(
            client, project.id, role_instructions="x" * 20_001
        ).status_code == 422

        page = client.get(f"/projects/{quote(project.name, safe='')}/settings/agents")
    sessions = store.list_sessions()
    assert {(item.agent, item.effort) for item in sessions} == {
        ("codex", "minimal"),
        ("claude", "max"),
    }
    assert all(item.id in page.text for item in sessions)
    assert 'action="/projects/' in page.text
    assert "Create session" in page.text
    assert "Delete" in page.text
    assert '<optgroup label="Claude" data-effort-agent="claude">' in page.text
    assert '<optgroup label="Codex" data-effort-agent="codex" disabled>' in page.text
    assert 'data-agent-select' in page.text
    assert 'data-effort-select' in page.text


def test_edit_configuration_before_first_round_then_name_is_immutable(
    tmp_path: Path,
) -> None:
    client, project, store = seeded_client(tmp_path)
    with client:
        created = create_session(client, project.id)
        session_id = created_session_id(created)
        edit_path = f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/edit"
        edited = client.post(
            edit_path,
            data={
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "xhigh",
                "role_instructions": "Challenge assumptions.",
            },
            follow_redirects=False,
        )
        assert edited.status_code == 303
        config = store.load_session(session_id)
        assert (
            config.name,
            config.agent,
            config.model,
            config.effort,
            config.role_instructions,
        ) == (
            "Researcher",
            "codex",
            "gpt-5.4",
            "xhigh",
            "Challenge assumptions.",
        )

        config.rounds.append(
            RoundRecord(
                n=1,
                status="complete",
                error=None,
                warnings=[],
                agent=config.agent,
                model=config.model,
                effort=config.effort,
                started_at="2026-07-17T00:00:00Z",
                finished_at="2026-07-17T00:00:01Z",
                source=SourceDescriptor(type="user"),
            )
        )
        store.save_session(config)

        rejected = client.post(
            edit_path,
            data={"agent": "claude"},
            follow_redirects=False,
        )
        assert rejected.status_code == 409
        renamed = client.post(
            edit_path,
            data={"name": "Final name"},
            follow_redirects=False,
        )
        assert renamed.status_code == 409
    persisted = store.load_session(session_id)
    assert persisted.name == "Researcher"
    assert persisted.agent == "codex"
    assert persisted.role_instructions == "Challenge assumptions."


def test_post_round_model_effort_edit_drives_next_run_and_preserves_native_id(
    tmp_path: Path,
) -> None:
    observations: list[dict] = []
    client, project, store = seeded_client(tmp_path, observations=observations)
    with client:
        created = create_session(client, project.id, effort="low")
        session_id = created_session_id(created)
        seed_completed_round(store, session_id)
        edit_path = f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/edit"

        edited = client.post(
            edit_path,
            data={"model": "opus", "effort": "medium"},
            follow_redirects=False,
        )
        assert edited.status_code == 303
        assert store.load_session(session_id).cli_session_id == "original-native-id"

        identical = client.post(
            edit_path,
            data={"model": "opus", "effort": "medium"},
            follow_redirects=False,
        )
        assert identical.status_code == 303
        assert store.load_session(session_id).cli_session_id == "original-native-id"

        started = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/run",
            data={"prompt": "Continue"},
        )
        assert started.status_code == 202
        finish_stream(client, project.id, session_id, 2)

        assert client.post(
            edit_path,
            data={"agent": "codex"},
            follow_redirects=False,
        ).status_code == 409
        assert client.post(
            edit_path,
            data={"role_instructions": "New role"},
            follow_redirects=False,
        ).status_code == 409

    assert observations[0]["model"] == "opus"
    assert observations[0]["effort"] == "medium"
    assert observations[0]["context"].resume_strategy == "native"
    assert observations[0]["context"].resume_id == "original-native-id"
    persisted = store.load_session(session_id)
    assert persisted.rounds[-1].model == "opus"
    assert persisted.rounds[-1].effort == "medium"


def test_a_model_change_invalidates_the_context_observation(tmp_path: Path) -> None:
    """A window measured against one model does not describe another.

    The invalidation cannot live in the branch that clears `cli_session_id`:
    both built-in adapters resume after a config change, so that branch never
    runs for them.
    """

    client, project, store = seeded_client(tmp_path)
    with client:
        created = create_session(client, project.id, effort="low")
        session_id = created_session_id(created)
        seed_completed_round(store, session_id)
        config = store.load_session(session_id)
        config.context_observation = ContextObservation(
            used_tokens=42970,
            context_window=1_000_000,
            numerator_source="claude_final_assistant",
            resolved_model="claude-sonnet-5",
            round_n=1,
            observed_at="2026-09-07T00:00:00Z",
        )
        store.save_session(config)
        edit_path = f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/edit"

        effort_only = client.post(
            edit_path,
            data={"model": config.model, "effort": "medium"},
            follow_redirects=False,
        )
        assert effort_only.status_code == 303
        assert store.load_session(session_id).context_observation is not None

        changed = client.post(
            edit_path,
            data={"model": "opus", "effort": "medium"},
            follow_redirects=False,
        )
        assert changed.status_code == 303
        reloaded = store.load_session(session_id)
        assert reloaded.context_observation is None
        # The native session is a separate provider-policy decision.
        assert reloaded.cli_session_id == "original-native-id"


def test_unsupported_config_change_clears_resume_then_warns_and_adopts_new_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observations: list[dict] = []
    client, project, store = seeded_client(tmp_path, observations=observations)
    monkeypatch.setattr(ClaudeAdapter, "RESUME_AFTER_CONFIG_CHANGE", False)
    with client:
        created = create_session(client, project.id, effort="low")
        session_id = created_session_id(created)
        seed_completed_round(store, session_id)
        edited = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/edit",
            data={"model": "opus", "effort": "medium"},
            follow_redirects=False,
        )
        assert edited.status_code == 303
        assert store.load_session(session_id).cli_session_id is None

        started = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/run",
            data={"prompt": "Continue statelessly"},
        )
        assert started.status_code == 202
        finish_stream(client, project.id, session_id, 2)

    context = observations[0]["context"]
    assert context.resume_strategy == "stateless"
    assert [path.name for path in context.staged_history] == [
        "round-01.prompt.md",
        "round-01.md",
    ]
    persisted = store.load_session(session_id)
    assert persisted.cli_session_id == "fake-native-session"
    assert any(
        "bounded staged history" in warning
        for warning in persisted.rounds[-1].warnings
    )


def test_any_edit_while_running_is_409_and_leaves_snapshot_unchanged(
    tmp_path: Path,
) -> None:
    client, project, store = seeded_client(tmp_path)
    with client:
        created = create_session(client, project.id)
        session_id = created_session_id(created)
        seed_completed_round(store, session_id)
        config = store.load_session(session_id)
        config.status = "running"
        config.rounds.append(
            RoundRecord(
                n=2,
                status="running",
                error=None,
                warnings=[],
                agent=config.agent,
                model=config.model,
                effort=config.effort,
                started_at="2026-07-17T00:00:02Z",
                finished_at=None,
                source=SourceDescriptor(type="user"),
            )
        )
        store.save_session(config)
        before = store.load_session(session_id).to_dict()

        response = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/edit",
            data={"model": "opus", "effort": "medium"},
            follow_redirects=False,
        )
        assert response.status_code == 409

    assert store.load_session(session_id).to_dict() == before


def test_delete_rejects_running_session_and_removes_idle_owned_session(
    tmp_path: Path,
) -> None:
    client, project, store = seeded_client(tmp_path)
    with client:
        created = create_session(client, project.id)
        session_id = created_session_id(created)
        delete_path = f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/delete"
        config = store.load_session(session_id)
        config.status = "running"
        store.save_session(config)
        assert client.post(delete_path, follow_redirects=False).status_code == 409
        assert store.session_dir(session_id).is_dir()

        config.status = "idle"
        store.save_session(config)
        deleted = client.post(delete_path, follow_redirects=False)
        assert deleted.status_code == 303
        assert deleted.headers["location"] == f"/projects/{quote(project.name, safe='')}"
    assert not (store.sessions_root / "Researcher").exists()


def test_active_auto_reservation_blocks_session_mutations(
    tmp_path: Path,
    reserve_auto_run,
) -> None:
    client, project, store = seeded_client(tmp_path)
    with client:
        first = created_session_id(create_session(client, project.id, name="Alpha"))
        create_session(client, project.id, name="Beta", agent="codex", effort="low")
        reserve_auto_run(store)

        # Creating is allowed during Auto (user decision 2026-11-18).
        assert create_session(client, project.id, name="Allowed").status_code == 303
        assert client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{first}/edit",
            data={"model": "opus", "effort": "medium"},
            follow_redirects=False,
        ).status_code == 409
        assert client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{first}/delete",
            follow_redirects=False,
        ).status_code == 409

    assert len(store.list_sessions()) == 3


def test_create_uses_a_unique_permanent_agent_name(tmp_path: Path) -> None:
    client, project, store = seeded_client(tmp_path)
    with client:
        created = create_session(client, project.id, name="Researcher")
        page = client.get(f"/projects/{quote(project.name, safe='')}/chat")
        duplicate = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions",
            headers={"HX-Request": "true"},
            data={
                "name": "researcher",
                "agent": "claude",
                "model": "sonnet",
                "effort": "max",
                "role_instructions": "",
            },
            follow_redirects=False,
        )
    session_id = created_session_id(created)
    assert created.status_code == 303
    assert duplicate.status_code == 409
    assert duplicate.json() == {"detail": "agent name is already in use"}
    assert 'id="chat-errors"' in page.text
    assert store.session_dir(session_id).name == "Researcher"


def test_agent_edit_rejects_name_changes_and_keeps_other_edits(
    tmp_path: Path,
) -> None:
    client, project, store = seeded_client(tmp_path)
    with client:
        created = create_session(client, project.id, name="Researcher")
        session_id = created_session_id(created)
        rejected = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/edit",
            data={
                "name": "Renamed",
                "model": "opus",
                "effort": "medium",
            },
            follow_redirects=False,
        )
        accepted = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/edit",
            data={"model": "opus", "effort": "medium"},
            follow_redirects=False,
        )
    assert rejected.status_code == 409
    assert accepted.status_code == 303
    config = store.load_session(session_id)
    assert config.name == "Researcher"
    assert config.model == "opus"
    assert config.effort == "medium"


def test_legacy_agent_can_set_one_permanent_name(tmp_path: Path) -> None:
    client, project, store = seeded_client(tmp_path)
    legacy = session_config("a" * 32, "bad/name")
    create_legacy_session(store, legacy)
    with client:
        resolved = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{legacy.id}/permanent-name",
            data={"name": "Archivist"},
            follow_redirects=False,
        )
        repeated = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{legacy.id}/permanent-name",
            data={"name": "Another"},
            follow_redirects=False,
        )
    assert resolved.status_code == 303
    assert repeated.status_code == 409
    assert store.session_dir(legacy.id).name == "Archivist"


def test_project_settings_explains_a_blocked_legacy_migration(
    tmp_path: Path,
) -> None:
    client, project, store = seeded_client(tmp_path)
    legacy = session_config("a" * 32, "bad/name")
    create_legacy_session(store, legacy)

    with client:
        response = client.get(f"/projects/{quote(project.name, safe='')}/settings/agents")

    assert response.status_code == 200
    assert "agent name must be one directory component" in response.text
    assert response.text.index(legacy.name) < response.text.index(
        "agent name must be one directory component"
    )


def test_project_settings_escapes_migration_issue_messages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, project, store = seeded_client(tmp_path)
    legacy = session_config("a" * 32, "bad/name")
    create_legacy_session(store, legacy)

    with client:
        monkeypatch.setattr(
            ProjectStore,
            "session_migration_status",
            lambda _store: SessionMigrationStatus(
                legacy_session_ids=(legacy.id,),
                issues=(
                    SessionMigrationIssue(
                        legacy.id,
                        legacy.name,
                        "<script>alert(1)</script>",
                    ),
                ),
            ),
        )
        response = client.get(f"/projects/{quote(project.name, safe='')}/settings/agents")

    assert response.status_code == 200
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text
    assert "<script>alert(1)</script>" not in response.text


@pytest.mark.parametrize("candidate_kind", ["missing", "symlink"])
def test_session_writable_root_create_and_edit_reject_unavailable_candidates(
    tmp_path: Path,
    candidate_kind: str,
) -> None:
    client, project, store = seeded_client(tmp_path, local=True)
    candidate = "missing"
    if candidate_kind == "symlink":
        outside = tmp_path / "outside"
        outside.mkdir()
        (store.project_path / "linked").symlink_to(
            outside,
            target_is_directory=True,
        )
        candidate = "linked"

    with client:
        rejected_create = create_session(
            client,
            project.id,
            writable_roots=candidate,
        )
        assert rejected_create.status_code == 422
        assert store.list_sessions() == []

        created = create_session(client, project.id)
        session_id = created_session_id(created)
        store = ProjectStore(project)
        config_path = store.session_dir(session_id) / "config.json"
        before = config_path.read_bytes()
        rejected_edit = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/edit",
            data={"writable_roots": candidate},
            follow_redirects=False,
        )

    assert rejected_edit.status_code == 422
    assert config_path.read_bytes() == before


def test_session_writable_root_create_rejects_sixty_fifth_effective_root(
    tmp_path: Path,
) -> None:
    client, project, store = seeded_client(tmp_path, local=True)
    roots = [f"root-{index:02d}" for index in range(65)]
    for root in roots:
        (store.project_path / root).mkdir()
    store.set_writable_roots(roots[:64])

    with client:
        response = create_session(
            client,
            project.id,
            writable_roots=roots[64],
        )

    assert response.status_code == 422
    assert store.list_sessions() == []


def test_session_writable_roots_persist_clear_and_render_in_both_forms(
    tmp_path: Path,
) -> None:
    client, project, store = seeded_client(tmp_path, local=True)
    for root in ("docs", "src"):
        (store.project_path / root).mkdir()

    with client:
        created = create_session(
            client,
            project.id,
            writable_roots=" src \n\n docs ",
        )
        session_id = created_session_id(created)
        settings_page = client.get(
            f"/projects/{quote(project.name, safe='')}/settings/agents"
        )
        chat_page = client.get(f"/projects/{quote(project.name, safe='')}/chat")
        cleared = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/edit",
            data={"writable_roots": ""},
            follow_redirects=False,
        )

    assert created.status_code == 303
    assert store.load_session(session_id).writable_roots == []
    assert "docs\nsrc</textarea>" in settings_page.text
    assert "docs\nsrc</textarea>" in chat_page.text
    assert cleared.status_code == 303


def test_session_writable_root_edit_rejects_target_run_and_auto_but_not_other_run(
    tmp_path: Path,
    reserve_auto_run,
) -> None:
    client, project, store = seeded_client(tmp_path, local=True)
    (store.project_path / "src").mkdir()
    with client:
        target_id = created_session_id(
            create_session(client, project.id, name="Target")
        )
        other_id = created_session_id(
            create_session(client, project.id, name="Other")
        )
        route = (
            f"/projects/{quote(project.name, safe='')}/sessions/{target_id}/edit"
        )
        target = store.load_session(target_id)
        target.status = "running"
        store.save_session(target)
        running = client.post(
            route,
            data={"writable_roots": "src"},
            follow_redirects=False,
        )
        target.status = "idle"
        store.save_session(target)
        other = store.load_session(other_id)
        other.status = "running"
        store.save_session(other)
        unrelated = client.post(
            route,
            data={"writable_roots": "src"},
            follow_redirects=False,
        )
        other.status = "idle"
        store.save_session(other)
        reserve_auto_run(store)
        auto = client.post(
            route,
            data={"writable_roots": ""},
            follow_redirects=False,
        )

    assert running.status_code == 409
    assert unrelated.status_code == 303
    assert auto.status_code == 409
    assert store.load_session(target_id).writable_roots == ["src"]


def test_deleted_project_writable_root_does_not_block_unrelated_agent_edit(
    tmp_path: Path,
) -> None:
    client, project, store = seeded_client(tmp_path)
    shared = store.project_path / "shared"
    shared.mkdir()
    store.set_writable_roots(["shared"])
    with client:
        created = create_session(client, project.id)
        session_id = created_session_id(created)
        store = ProjectStore(project)
        shared.rmdir()
        edited = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/edit",
            data={"model": "opus", "effort": "medium"},
            follow_redirects=False,
        )
        started = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/run",
            data={"prompt": "Question"},
        )

    assert edited.status_code == 303
    assert store.load_session(session_id).writable_roots == []
    assert started.status_code == 422
    assert "shared" in started.json()["detail"]
    assert store.load_session(session_id).rounds == []


def test_agent_writable_root_effective_change_controls_native_invalidation(
    tmp_path: Path,
) -> None:
    client, project, store = seeded_client(tmp_path, local=True)
    (store.project_path / "src" / "api").mkdir(parents=True)
    (store.project_path / "tests").mkdir()
    with client:
        created = create_session(
            client,
            project.id,
            writable_roots="src\ntests",
        )
        session_id = created_session_id(created)
        config = store.load_session(session_id)
        config.cli_session_id = "native-id"
        store.save_session(config)
        route = (
            f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/edit"
        )
        unchanged = client.post(
            route,
            data={"writable_roots": "tests\nsrc/api\nsrc"},
            follow_redirects=False,
        )
        assert store.load_session(session_id).cli_session_id == "native-id"
        changed = client.post(
            route,
            data={"writable_roots": "tests"},
            follow_redirects=False,
        )

    assert unchanged.status_code == 303
    assert changed.status_code == 303
    persisted = store.load_session(session_id)
    assert persisted.writable_roots == ["tests"]
    assert persisted.cli_session_id is None
    config_path = store.session_dir(session_id) / "config.json"
    config_path.write_text("{", encoding="utf-8")
    recovered = ProjectStore(project).load_session(session_id)
    assert recovered.writable_roots == ["tests"]
    assert recovered.cli_session_id is None


def test_redundant_agent_writable_root_preserves_native_effective_session(
    tmp_path: Path,
) -> None:
    client, project, store = seeded_client(tmp_path, local=True)
    (store.project_path / "src" / "api").mkdir(parents=True)
    store.set_writable_roots(["src"])
    with client:
        created = create_session(client, project.id)
        session_id = created_session_id(created)
        store = ProjectStore(project)
        config = store.load_session(session_id)
        config.cli_session_id = "native-id"
        store.save_session(config)
        edited = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/edit",
            data={"writable_roots": "src/api"},
            follow_redirects=False,
        )

    persisted = store.load_session(session_id)
    assert edited.status_code == 303
    assert persisted.writable_roots == ["src/api"]
    assert persisted.cli_session_id == "native-id"


def test_omitted_writable_roots_preserve_and_submitted_blank_clears(
    tmp_path: Path,
) -> None:
    client, project, store = seeded_client(tmp_path, local=True)
    (store.project_path / "src").mkdir()
    with client:
        created = create_session(client, project.id, writable_roots="src")
        session_id = created_session_id(created)
        config = store.load_session(session_id)
        config.cli_session_id = "native-id"
        store.save_session(config)
        route = (
            f"/projects/{quote(project.name, safe='')}/sessions/{session_id}/edit"
        )
        omitted = client.post(
            route,
            data={"model": "opus", "effort": "medium"},
            follow_redirects=False,
        )
        after_omitted = store.load_session(session_id)
        blank = client.post(
            route,
            data={"writable_roots": ""},
            follow_redirects=False,
        )

    assert omitted.status_code == 303
    assert after_omitted.writable_roots == ["src"]
    assert after_omitted.cli_session_id == "native-id"
    assert blank.status_code == 303
    cleared = store.load_session(session_id)
    assert cleared.writable_roots == []
    assert cleared.cli_session_id is None


def test_project_writable_root_revocation_clears_only_changed_native_sessions(
    tmp_path: Path,
) -> None:
    client, project, store = seeded_client(tmp_path, local=True)
    (store.project_path / "shared").mkdir()
    store.set_writable_roots(["shared"])
    with client:
        first_id = created_session_id(
            create_session(client, project.id, name="First")
        )
        second_id = created_session_id(
            create_session(
                client,
                project.id,
                name="Second",
                writable_roots="shared",
            )
        )
        store = ProjectStore(project)
        for session_id in (first_id, second_id):
            config = store.load_session(session_id)
            config.cli_session_id = f"native-{session_id[0]}"
            store.save_session(config)
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/writable-roots",
            data={"writable_roots": ""},
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert store.load_session(first_id).cli_session_id is None
    assert store.load_session(second_id).cli_session_id == f"native-{second_id[0]}"
    first_path = store.session_dir(first_id) / "config.json"
    first_path.write_text("{", encoding="utf-8")
    recovered = ProjectStore(project).load_session(first_id)
    assert recovered.cli_session_id is None
    assert recovered.writable_roots == []


def test_agent_writable_roots_tick_creates_missing_on_create_and_edit(
    tmp_path: Path,
) -> None:
    client, project, store = seeded_client(tmp_path, local=True)
    url = f"/projects/{quote(project.name, safe='')}"

    with client:
        refused = create_session(client, project.id, writable_roots="new/dir")
        assert refused.status_code == 422
        assert not (store.project_path / "new").exists()

        created = create_session(
            client,
            project.id,
            writable_roots="new/dir",
            create_missing_writable_roots="true",
        )
        session_id = created_session_id(created)
        assert (store.project_path / "new" / "dir").is_dir()
        assert store.load_session(session_id).create_missing_writable_roots is True

        settings_page = client.get(f"{url}/settings/agents")
        chat_page = client.get(f"{url}/chat")

        # An edit that does not submit the roots leaves the tick alone.
        client.post(
            f"{url}/sessions/{session_id}/edit",
            data={"model": "opus"},
            follow_redirects=False,
        )
        assert store.load_session(session_id).create_missing_writable_roots is True

        # Submitting the roots without the tick clears it.
        cleared = client.post(
            f"{url}/sessions/{session_id}/edit",
            data={"writable_roots": "new/dir"},
            follow_redirects=False,
        )
        assert cleared.status_code == 303
        assert store.load_session(session_id).create_missing_writable_roots is False

        edited = client.post(
            f"{url}/sessions/{session_id}/edit",
            data={"writable_roots": "other", "create_missing_writable_roots": "true"},
            follow_redirects=False,
        )

    assert edited.status_code == 303
    assert (store.project_path / "other").is_dir()
    config = store.load_session(session_id)
    assert config.writable_roots == ["other"]
    assert config.create_missing_writable_roots is True
    checked = 'name="create_missing_writable_roots" value="true" checked'
    assert checked in settings_page.text
    assert checked in chat_page.text


def test_an_empty_model_means_the_cli_default_and_shows_so(tmp_path) -> None:
    client, project, store = seeded_client(tmp_path)
    with client:
        created = create_session(client, project.id, agent="codex", model="", effort="high")
        refused = create_session(client, project.id, name="Other", model="-x")
        page = client.get(f"/projects/{project.id}/settings/agents").text
    assert created.status_code == 303
    assert [s.model for s in store.list_sessions()] == [""]
    assert refused.status_code == 422 and "Model must not start with" in refused.text
    assert "codex · CLI default · high" in page


def test_create_forms_start_from_the_default_of_the_selected_agent_type(tmp_path) -> None:
    from app.agent_defaults import AgentDefault, save_agent_defaults

    client, project, _store = seeded_client(tmp_path)
    save_agent_defaults(tmp_path / "home", {"claude": AgentDefault("opus", "high"), "codex": AgentDefault("", "xhigh")})
    with client:
        pages = [client.get(f"/projects/{project.id}/settings/agents").text, client.get(f"/projects/{project.id}/chat").text]
    for page in pages:
        form = page[page.index('name="name"') - 2000:]
        form = form[: form.index("</form>")]
        assert 'name="model" maxlength="200" value="opus" placeholder="CLI default"' in form
        assert "required" not in form[form.index('name="model"'):form.index('name="model"') + 120]
        assert 'data-agent-defaults="' in form and "&#34;codex&#34;: {&#34;model&#34;: &#34;&#34;, &#34;effort&#34;: &#34;xhigh&#34;}" in form


def test_clearing_the_model_in_the_edit_form_means_the_cli_default(tmp_path) -> None:
    from app.agents.claude import ClaudeAdapter
    from app.agents.base import RunContext

    client, project, store = seeded_client(tmp_path)
    with client:
        session_id = created_session_id(create_session(client, project.id))
        edited = client.post(f"/projects/{project.id}/sessions/{session_id}/edit", data={
            "model": "", "effort": "max", "role_instructions": "Be rigorous.",
        }, follow_redirects=False)
    assert edited.status_code == 303
    config = store.load_session(session_id)
    assert config.model == ""
    context = RunContext(user_prompt="Hi", resume_id=None, resume_strategy="native", staged_history=[],
                         staged_source=None, workspace=tmp_path)
    assert "--model" not in ClaudeAdapter(executable="claude").build_command(config, context).argv


def test_a_refused_create_keeps_the_typed_model_as_the_users_choice(tmp_path) -> None:
    client, project, _store = seeded_client(tmp_path, local=True)
    with client:
        refused = client.post(f"/projects/{project.id}/sessions", data={
            "name": "Bad", "agent": "claude", "model": "-x", "effort": "high", "return_to": "settings"})
    form = refused.text[refused.text.index('data-agent-defaults="'):]
    model_input = form[form.index('name="model"') - 10: form.index('name="model"') + 160]
    assert 'value="-x"' in model_input and 'data-edited="true"' in model_input


# --- Code execution flag (P1a Task 8) ---------------------------------------

CODE_ONLY_HERE = "Only this machine can run agents with code execution."


def _code_agent(store: ProjectStore, client: TestClient, project_id: str) -> str:
    with client:
        session_id = created_session_id(create_session(client, project_id))
    config = store.load_session(session_id)
    config.cli_session_id = "native-x"
    store.save_session(config)
    return session_id


def test_toggling_code_execution_clears_the_native_session(tmp_path: Path) -> None:
    client, project, store = seeded_client(tmp_path, local=True)
    session_id = _code_agent(store, client, project.id)
    edit = f"/projects/{project.id}/sessions/{session_id}/edit"

    with client:
        on = client.post(edit, data={"writable_roots": "", "code_execution": "true"}, follow_redirects=False)
    config = store.load_session(session_id)
    assert on.status_code == 303
    assert config.code_execution is True and config.cli_session_id is None

    config.cli_session_id = "native-y"
    store.save_session(config)
    with client:
        same = client.post(edit, data={"writable_roots": "", "code_execution": "true"}, follow_redirects=False)
        model_only = client.post(edit, data={"model": "opus"}, follow_redirects=False)
    config = store.load_session(session_id)
    assert same.status_code == model_only.status_code == 303
    assert config.code_execution is True and config.cli_session_id == "native-y"

    with client:
        client.post(edit, data={"writable_roots": ""}, follow_redirects=False)
    config = store.load_session(session_id)
    assert config.code_execution is False and config.cli_session_id is None


def test_creating_an_agent_with_code_execution_is_for_this_machine(tmp_path: Path) -> None:
    client, project, store = seeded_client(tmp_path, local=True)
    with client:
        session_id = created_session_id(create_session(client, project.id, code_execution="true"))
    assert store.load_session(session_id).code_execution is True

    (tmp_path / "lan").mkdir()
    lan, lan_project, lan_store = seeded_client(tmp_path / "lan")
    with lan:
        refused = create_session(lan, lan_project.id, code_execution="true")
    assert refused.status_code == 403
    assert refused.json()["detail"] == CODE_ONLY_HERE
    assert lan_store.list_sessions() == []


def test_a_network_client_cannot_change_code_execution_but_can_edit_the_rest(tmp_path: Path) -> None:
    local, project, store = seeded_client(tmp_path, local=True)
    session_id = _code_agent(store, local, project.id)
    with local:
        local.post(f"/projects/{project.id}/sessions/{session_id}/edit",
                   data={"writable_roots": "", "code_execution": "true"})
    lan = TestClient(local.app, base_url="http://localhost")
    edit = f"/projects/{project.id}/sessions/{session_id}/edit"

    with lan:
        refused = lan.post(edit, data={"code_execution": "true", "writable_roots": ""})
        kept = lan.post(edit, data={"model": "opus", "writable_roots": ""}, follow_redirects=False)

    assert refused.status_code == 403 and refused.json()["detail"] == CODE_ONLY_HERE
    assert kept.status_code == 303
    config = store.load_session(session_id)
    assert config.code_execution is True and config.model == "opus"


def test_a_refused_agents_tab_form_keeps_the_code_execution_tick(tmp_path: Path) -> None:
    client, project, store = seeded_client(tmp_path, local=True)
    session_id = _code_agent(store, client, project.id)
    with client:
        created = client.post(f"/projects/{project.id}/sessions", data={
            "name": "New", "agent": "claude", "model": "sonnet", "effort": "max", "return_to": "settings",
            "writable_roots": "missing-dir", "code_execution": "true",
        })
        edited = client.post(f"/projects/{project.id}/sessions/{session_id}/edit", data={
            "return_to": "settings", "writable_roots": "missing-dir", "code_execution": "true",
        })

    # R1-U6: the refusal re-renders the Agents tab with what was typed.
    for response in (created, edited):
        assert response.status_code == 422
        assert 'name="code_execution" value="true" checked' in response.text


# --- Ubuntu U1: an agent's code execution where the OS cannot run it ----------


def test_on_linux_creating_an_agent_with_code_execution_is_refused_with_the_pop_up(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    client, project, store = seeded_client(tmp_path, local=True)
    with client:
        refused = create_session(client, project.id, code_execution="true", return_to="settings")
        plain = create_session(client, project.id, name="Plain")
    assert refused.status_code == 422
    assert "Code execution is not available on Linux yet" in refused.text
    assert "Be rigorous." in refused.text  # the typed form comes back
    assert [config.name for config in store.list_sessions()] == ["Plain"]
    assert plain.status_code == 303


def test_on_linux_an_agent_edit_cannot_turn_code_execution_on_and_keeps_a_copied_flag(
    tmp_path: Path, monkeypatch
) -> None:
    client, project, store = seeded_client(tmp_path, local=True)
    off_id = _code_agent(store, client, project.id)
    with client:
        on_id = created_session_id(create_session(client, project.id, name="Copied", code_execution="true"))
    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    with client:
        refused = client.post(f"/projects/{project.id}/sessions/{off_id}/edit",
                              data={"writable_roots": "", "code_execution": "true"})
        # The Linux form has no checkbox: saving the roots leaves a copied flag alone.
        kept = client.post(f"/projects/{project.id}/sessions/{on_id}/edit",
                           data={"writable_roots": ""}, follow_redirects=False)
    assert refused.status_code == 422 and "Code execution is not available on Linux yet" in refused.text
    assert store.load_session(off_id).code_execution is False
    assert kept.status_code == 303 and ProjectStore(project).load_session(on_id).code_execution is True
