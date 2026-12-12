from __future__ import annotations

import asyncio
import html
from dataclasses import replace
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import sys
import time
import types
from urllib.parse import quote

import httpx
from markupsafe import escape
import pytest
from fastapi.testclient import TestClient

from app.agents.base import AgentEvent, Command, RunContext
from app.coding import DEFAULT_NETWORK_ALLOWLIST, CodingEnvState, DockerPolicy, DownloadPolicy
from app.config import GuidancePreset, Settings
from app.main import create_app
from app.docker_backend import VmState, instance_name
from app.models import DockerBackendState, RoundRecord, SessionConfig, SourceDescriptor
from app.routes.projects import record_docker_backend
from app.notes import NoteStore
from app.pass_prompts import BUILT_IN_PASS_PROMPT_TEMPLATE
from app.security import CODING_ONLY_HERE
from app.questions import ProposedQuestion, QuestionStore
from app.storage import (
    ConflictError,
    LockCoordinator,
    NotFoundError,
    ProjectStore,
    RegistryStore,
    StorageError,
)
from tests.platform_marks import LINUX, MAC, converter_not_qualified


FAKE_CLI = Path(__file__).with_name("fake_cli.py")


class SleepingAdapter:
    def build_command(self, config: SessionConfig, context: RunContext) -> Command:
        return Command(
            [sys.executable, str(FAKE_CLI), "--mode", "sleep"],
            context.user_prompt,
        )

    def parse_line(self, line: str) -> list[AgentEvent]:
        return []

    def final_text(self) -> str:
        return ""


def project_app(tmp_path: Path, docker_controller=None, guidance_presets=()):
    settings = Settings(
        home=tmp_path / "home", run_timeout=2, guidance_presets=guidance_presets
    )
    return create_app(
        settings_override=settings,
        provider_commands={"claude": "/missing/claude", "codex": "/missing/codex"},
        docker_controller_override=docker_controller,
    ), settings


def timeout_input(contents: str) -> str:
    for match in re.finditer(r"<input\b[^>]*>", contents):
        if 'name="turn_timeout_seconds"' in match.group(0):
            return match.group(0)
    raise AssertionError("turn_timeout_seconds input not found")


def test_project_turn_timeout_setting_renders_and_saves(tmp_path: Path) -> None:
    app, settings = project_app(tmp_path)
    project_dir = tmp_path / "project-timeout"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("Timeout", project_dir)
    prefix = f"/projects/{quote(project.name, safe='')}"

    with TestClient(app, base_url="http://localhost") as client:
        inherited = client.get(f"{prefix}/settings")
        saved = client.post(
            f"{prefix}/turn-timeout",
            data={"turn_timeout_seconds": "7"},
            follow_redirects=False,
        )
        explicit = client.get(f"{prefix}/settings")

    assert 'value="2"' in timeout_input(inherited.text)
    assert "Inherited application default" in inherited.text
    assert saved.status_code == 303
    assert ProjectStore(project).configured_turn_timeout_seconds() == 7
    assert 'value="7"' in timeout_input(explicit.text)
    assert "Saved project default" in explicit.text

    with TestClient(app, base_url="http://localhost") as client:
        for invalid_data in (
            {"turn_timeout_seconds": "0"},
            {"turn_timeout_seconds": str(settings.max_run_timeout + 1)},
            {"turn_timeout_seconds": "seven"},
            {},
        ):
            response = client.post(
                f"{prefix}/turn-timeout",
                data=invalid_data,
            )
            assert response.status_code == 422

    assert ProjectStore(project).configured_turn_timeout_seconds() == 7


def test_settings_page_discloses_a_saved_timeout_above_the_lowered_cap(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    project_dir = tmp_path / "project-lowered-cap"
    project_dir.mkdir()
    settings = Settings(
        home=home,
        run_timeout=900,
        max_run_timeout=1_800,
    )
    project = RegistryStore(home).register("Lowered Cap", project_dir)
    store = ProjectStore(project)
    store.set_turn_timeout_seconds(3_600, maximum=14_400)
    app = create_app(
        settings_override=settings,
        provider_commands={
            "claude": "/missing/claude",
            "codex": "/missing/codex",
        },
    )

    with TestClient(app, base_url="http://localhost") as client:
        response = client.get(
            f"/projects/{quote(project.name, safe='')}/settings"
        )

    assert response.status_code == 200
    field = timeout_input(response.text)
    assert 'max="1800"' in field
    assert 'value="1800"' in field
    assert "Saved project default: 3600 seconds" in response.text
    assert (
        "current application cap limits new turns to 1800 seconds"
        in response.text
    )


def project_with_corrupt_active_auto(
    settings: Settings,
    tmp_path: Path,
    reserve_auto_run,
):
    project_path = tmp_path / "corrupt-active"
    project_path.mkdir()
    project = RegistryStore(settings.home).register(
        "Corrupt Active",
        project_path,
    )
    store = ProjectStore(project)
    for index, name in enumerate(("Alpha", "Beta"), start=1):
        store.create_session(
            SessionConfig(
                id=str(index) * 32,
                name=name,
                agent="fake",
                model="success",
                effort="low",
                role_instructions="",
                cli_session_id=None,
                status="idle",
                created_at="2026-01-01T00:00:00Z",
                rounds=[],
            )
        )
    older = reserve_auto_run(store, auto_id="a" * 32)
    older.status = "converged"
    older.finished_at = "2026-01-01T00:01:00Z"
    older.terminal_reason = "all agents agreed"
    store.save_auto_run(older)
    store.clear_auto_reservation(older.id)

    corrupt_id = "f" * 32
    corrupt_dir = store.auto_runs_root / corrupt_id
    corrupt_dir.mkdir()
    (corrupt_dir / "config.json").write_text("{", encoding="utf-8")
    manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
    manifest["active_auto_run_id"] = corrupt_id
    store.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return project


def test_unreadable_active_auto_owner_is_actionable_409(
    tmp_path: Path,
    reserve_auto_run,
) -> None:
    app, settings = project_app(tmp_path)
    project = project_with_corrupt_active_auto(
        settings,
        tmp_path,
        reserve_auto_run,
    )

    with TestClient(app, base_url="http://localhost") as client:
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions",
            data={
                "name": "Gamma",
                "agent": "claude",
                "model": "sonnet",
                "effort": "low",
                "role_instructions": "",
            },
        )
        chat = client.get(
            f"/projects/{quote(project.name, safe='')}/chat?auto_setup=true"
        )

    assert response.status_code == 409
    assert "Retry Auto migration in project settings" in response.json()["detail"]
    assert "Auto migration is blocked" in chat.text
    assert "data-auto-setup-dialog" not in chat.text
    assert "Auto 1 · converged" not in chat.text


def test_auto_migration_issue_is_visible_retryable_and_escaped(
    tmp_path: Path,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "blocked-auto"
    project_path.mkdir()
    project = RegistryStore(settings.home).register(
        "Blocked Auto",
        project_path,
    )
    broken = ProjectStore(project).auto_runs_root / "<broken>"
    broken.mkdir()
    (broken / "config.json").write_text("{", encoding="utf-8")

    with TestClient(app, base_url="http://localhost") as client:
        settings_page = client.get(
            f"/projects/{quote(project.name, safe='')}/settings"
        )
        retry = client.post(
            f"/projects/{quote(project.name, safe='')}/auto-migration/retry",
            follow_redirects=False,
        )

    assert "&lt;broken&gt;" in settings_page.text
    assert "Retry Auto migration" in settings_page.text
    assert retry.status_code == 303
    assert retry.headers["location"].endswith("/settings")


@pytest.mark.parametrize("manager_name", ["manager", "auto_manager"])
def test_auto_migration_retry_rejects_in_memory_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manager_name: str,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / manager_name
    project_path.mkdir()
    project = RegistryStore(settings.home).register("Retry Guard", project_path)

    with TestClient(app, base_url="http://localhost") as client:
        manager = getattr(app.state, manager_name)
        monkeypatch.setattr(manager, "has_active_project", lambda _: True)
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/auto-migration/retry",
            follow_redirects=False,
        )

    assert response.status_code == 409


def test_unregister_degraded_storage_checks_in_memory_only(
    tmp_path: Path,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "missing-after-register"
    project_path.mkdir()
    project = RegistryStore(settings.home).register("Escape Hatch", project_path)
    project_path.rename(tmp_path / "moved")

    with TestClient(app, base_url="http://localhost") as client:
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/unregister",
            follow_redirects=False,
        )

    assert response.status_code == 303
    with pytest.raises(NotFoundError):
        RegistryStore(settings.home).get(project.id)


def test_project_crud_path_validation_canonicalization_import_and_invalid_metadata(
    tmp_path: Path,
) -> None:
    app, settings = project_app(tmp_path)
    real = tmp_path / "real-project"
    real.mkdir()
    linked = tmp_path / "linked-project"
    linked.symlink_to(real, target_is_directory=True)
    missing = tmp_path / "missing"
    regular_file = tmp_path / "file.txt"
    regular_file.write_text("not a directory", encoding="utf-8")
    with TestClient(app, base_url="http://localhost") as client:
        assert client.post(
            "/projects", data={"name": "Relative", "path": "relative/path"}
        ).status_code == 422
        assert client.post(
            "/projects", data={"name": "Missing", "path": str(missing)}
        ).status_code == 422
        assert client.post(
            "/projects", data={"name": "File", "path": str(regular_file)}
        ).status_code == 422

        registered = client.post(
            "/projects",
            data={"name": "Canonical", "path": str(linked)},
            follow_redirects=False,
        )
        assert registered.status_code == 303
        registry = RegistryStore(settings.home)
        project = registry.resolve("Canonical")
        project_id = project.id
        assert registered.headers["location"] == "/projects/Canonical/chat"
        assert registry.get(project_id).path == str(real.resolve())
        assert client.post(
            "/projects", data={"name": "Duplicate", "path": str(real)}
        ).status_code == 409

        renamed = client.post(
            f"/projects/{project_id}/rename",
            data={"name": "Renamed"},
            follow_redirects=False,
        )
        assert renamed.status_code == 404
        assert registry.get(project_id).name == "Canonical"

        index = client.get("/")
        assert "Register project" in index.text
        assert "Canonical" in index.text
        unregistered = client.post(
            f"/projects/{project_id}/unregister", follow_redirects=False
        )
        assert unregistered.status_code == 303
        assert not registry.list_projects()
        assert (real / ".delibra").is_dir()

        imported = client.post(
            "/projects",
            data={"name": "Imported", "path": str(real)},
            follow_redirects=False,
        )
        assert imported.status_code == 303
        assert imported.headers["location"] == "/projects/Canonical/chat"

        invalid = tmp_path / "invalid-project"
        (invalid / ".delibra").mkdir(parents=True)
        (invalid / ".delibra" / "manifest.json").write_text(
            json.dumps({"format": "not-delibra", "id": "x"}), encoding="utf-8"
        )
        rejected = client.post(
            "/projects", data={"name": "Invalid", "path": str(invalid)}
        )
        assert rejected.status_code == 422
    assert [item.id for item in RegistryStore(settings.home).list_projects()] == [
        project_id
    ]


@pytest.mark.parametrize("name", [".hidden", "a/b", "CON", "a" * 32])
def test_project_registration_rejects_unsafe_name(
    tmp_path: Path,
    name: str,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "unsafe-name"
    project_path.mkdir()

    with TestClient(app, base_url="http://localhost") as client:
        response = client.post(
            "/projects",
            data={"name": name, "path": str(project_path)},
        )

    assert response.status_code == 422
    assert RegistryStore(settings.home).list_projects() == []


def test_project_name_urls_encode_reserved_characters_and_uuid_get_redirects(
    tmp_path: Path,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = RegistryStore(settings.home).register(
        "50% #?&+ off",
        project_path,
    )
    legacy_project_prefix = "/projects/" + project.id

    with TestClient(app, base_url="http://localhost") as client:
        index = client.get("/")
        legacy = client.get(
            f"{legacy_project_prefix}/chat?agent={'a' * 32}",
            follow_redirects=False,
        )
        canonical = client.get(
            "/projects/50%25%20%23%3F%26%2B%20off/chat"
        )

    assert "/projects/50%25%20%23%3F%26%2B%20off" in index.text
    assert legacy.status_code == 302
    assert legacy.headers["location"] == (
        "/projects/50%25%20%23%3F%26%2B%20off/chat"
        f"?agent={'a' * 32}"
    )
    assert canonical.status_code == 200


@pytest.mark.asyncio
async def test_name_and_uuid_mutations_share_the_project_uuid_lock(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = registry.register("Shared Lock", project_path)
    locks = LockCoordinator()
    entered: list[str] = []
    active = 0
    maximum_active = 0

    async def hold(reference: str) -> None:
        nonlocal active, maximum_active
        resolved = registry.resolve(reference)
        async with locks.project_lock(resolved.id):
            active += 1
            maximum_active = max(maximum_active, active)
            entered.append(reference)
            await asyncio.sleep(0.01)
            active -= 1

    await asyncio.gather(
        hold(project.name),
        hold(project.id),
    )

    assert set(entered) == {project.name, project.id}
    assert maximum_active == 1


def test_legacy_uuid_pass_prompt_redirects_to_canonical_project_name(
    tmp_path: Path,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = RegistryStore(settings.home).register("Route Matrix", project_path)
    legacy_project_prefix = "/projects/" + project.id

    with TestClient(app, base_url="http://localhost") as client:
        response = client.post(
            f"{legacy_project_prefix}/prompts/pass",
            data={"template": "Review {source_path}", "action": "save"},
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert response.headers["location"] == "/projects/Route%20Matrix/settings/prompts#prompt-pass"


def test_canonical_project_request_resolves_registry_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "once"
    project_path.mkdir()
    RegistryStore(settings.home).register("Resolve Once", project_path)

    with TestClient(app, base_url="http://localhost") as client:
        calls = 0
        original = app.state.registry.resolve

        def counted(reference: str):
            nonlocal calls
            calls += 1
            return original(reference)

        monkeypatch.setattr(app.state.registry, "resolve", counted)
        response = client.get("/projects/Resolve%20Once/chat")

    assert response.status_code == 200
    assert calls == 1


def test_canonicalizer_defers_registry_storage_error_to_422_handler(
    tmp_path: Path,
) -> None:
    app, settings = project_app(tmp_path)
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    RegistryStore(settings.home).register("Duplicate", first)

    with TestClient(app, base_url="http://localhost") as client:
        registry_path = app.state.registry.path
        data = json.loads(registry_path.read_text(encoding="utf-8"))
        duplicate = dict(data["projects"][0])
        duplicate["id"] = "f" * 32
        duplicate["path"] = str(second)
        data["projects"].append(duplicate)
        registry_path.write_text(json.dumps(data), encoding="utf-8")
        response = client.get("/projects/Duplicate/chat")

    assert response.status_code == 422
    assert response.json() == {
        "detail": "project name is registered more than once"
    }


def test_startup_synchronizes_manifest_name_from_registry(tmp_path: Path) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = RegistryStore(settings.home).register("Registry Name", project_path)
    manifest_path = project_path / ".delibra" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["name"] = "Stale Name"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with TestClient(app, base_url="http://localhost"):
        pass

    synchronized = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert synchronized["name"] == project.name


def test_startup_reconciles_project_after_manifest_name_sync_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = RegistryStore(settings.home).register("Read Only Carrier", project_path)
    sync_calls: list[tuple[str, str]] = []
    reconciliation_calls: list[str] = []
    original_migrate = ProjectStore.migrate_session_directories

    def fail_sync(store: ProjectStore, name: str) -> None:
        sync_calls.append((store.project.id, name))
        raise StorageError("carrier is read-only")

    def record_reconciliation(store: ProjectStore):
        reconciliation_calls.append(store.project.id)
        return original_migrate(store)

    monkeypatch.setattr(ProjectStore, "sync_manifest_name", fail_sync)
    monkeypatch.setattr(
        ProjectStore,
        "migrate_session_directories",
        record_reconciliation,
    )

    with TestClient(app, base_url="http://localhost"):
        pass

    assert sync_calls == [(project.id, project.name)]
    assert reconciliation_calls == [project.id]


def test_registered_project_name_is_immutable_and_rebind_keeps_it(
    tmp_path: Path,
) -> None:
    app, settings = project_app(tmp_path)
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    registry = RegistryStore(settings.home)
    project = registry.register("Immutable", source)
    shutil.copytree(source, target)
    source.rename(tmp_path / "moved-away")

    with TestClient(app, base_url="http://localhost") as client:
        assert client.post(
            f"/projects/{quote(project.name, safe='')}/rename",
            data={"name": "Changed"},
        ).status_code == 404
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/rebind",
            data={"path": str(target)},
            follow_redirects=False,
        )
        index = client.get("/")

    assert response.status_code == 303
    assert RegistryStore(settings.home).get(project.id).name == "Immutable"
    assert "200 UTF-8 bytes" in index.text
    assert "Rename" not in index.text


def test_active_auto_reservation_blocks_project_unregister(
    tmp_path: Path,
    reserve_auto_run,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "reserved-project"
    project_path.mkdir()
    project = RegistryStore(settings.home).register("Reserved", project_path)
    store = ProjectStore(project)

    with TestClient(app, base_url="http://localhost") as client:
        for index, name in enumerate(("Alpha", "Beta")):
            store.create_session(
                SessionConfig(
                    id=str(index + 1) * 32,
                    name=name,
                    agent="fake",
                    model="success",
                    effort="low",
                    role_instructions="",
                    cli_session_id=None,
                    status="idle",
                    created_at="2026-07-19T00:00:00Z",
                    rounds=[],
                )
            )
        reserve_auto_run(store)
        removed = client.post(
            f"/projects/{quote(project.name, safe='')}/unregister",
            follow_redirects=False,
        )

    assert removed.status_code == 409
    assert RegistryStore(settings.home).get(project.id).name == "Reserved"


@pytest.mark.asyncio
async def test_unregister_and_run_start_are_serialized_without_stranding(
    tmp_path: Path,
) -> None:
    settings = Settings(home=tmp_path / "home", run_timeout=2)
    project_path = tmp_path / "project"
    project_path.mkdir()
    registry = RegistryStore(settings.home)
    project = registry.register("Race", project_path)
    store = ProjectStore(project)
    session = SessionConfig(
        id="a" * 32,
        name="Runner",
        agent="fake",
        model="sleep",
        effort="low",
        role_instructions="Test",
        cli_session_id=None,
        status="idle",
        created_at="2026-07-17T00:00:00Z",
        rounds=[],
    )
    store.create_session(session)
    app = create_app(
        settings_override=settings,
        provider_commands={"claude": "/missing/claude", "codex": "/missing/codex"},
        adapter_factory_override=lambda config: SleepingAdapter(),
    )
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost"
        ) as client:
            start_result, unregistered = await asyncio.wait_for(
                asyncio.gather(
                    app.state.manager.start(project.id, session.id, "Race unregister"),
                    client.post(
                        f"/projects/{quote(project.name, safe='')}/unregister",
                        follow_redirects=False,
                    ),
                    return_exceptions=True,
                ),
                timeout=3,
            )
            assert not isinstance(unregistered, BaseException)
            assert unregistered.status_code in {303, 409}
            if unregistered.status_code == 303:
                assert isinstance(start_result, NotFoundError)
                assert app.state.manager.active_key(project.id, session.id) is None
            else:
                assert not isinstance(start_result, BaseException)
                await app.state.manager.cancel(start_result)
                removed = await client.post(
                    f"/projects/{quote(project.name, safe='')}/unregister", follow_redirects=False
                )
                assert removed.status_code == 303
    assert not RegistryStore(settings.home).list_projects()
    assert (project_path / ".delibra").is_dir()


def test_project_chat_is_primary_and_settings_remains_available(tmp_path: Path) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "primary-project"
    project_path.mkdir()
    project = RegistryStore(settings.home).register("Primary", project_path)

    with TestClient(app, base_url="http://localhost") as client:
        primary = client.get(f"/projects/{quote(project.name, safe='')}", follow_redirects=False)
        chat = client.get(f"/projects/{quote(project.name, safe='')}/chat")
        management = client.get(f"/projects/{quote(project.name, safe='')}/settings/agents")
        created = client.post(
            f"/projects/{quote(project.name, safe='')}/sessions",
            data={
                "name": "Claude",
                "agent": "claude",
                "model": "sonnet",
                "effort": "low",
                "role_instructions": "",
            },
            follow_redirects=False,
        )

    session = ProjectStore(project).list_sessions()[0]
    assert primary.status_code == 303
    assert primary.headers["location"] == f"/projects/{quote(project.name, safe='')}/chat"
    assert chat.status_code == 200
    assert f'href="/projects/{quote(project.name, safe='')}/settings"' in chat.text
    assert "Manage" in chat.text
    assert management.status_code == 200
    assert "Sessions" in management.text
    assert created.headers["location"] == (
        f"/projects/{quote(project.name, safe='')}/chat?agent={session.id}"
    )


def test_project_settings_saves_escapes_and_resets_default_pass_prompt(
    tmp_path: Path,
    reserve_auto_run,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "pass-settings"
    project_path.mkdir()
    project = RegistryStore(settings.home).register("Pass settings", project_path)
    store = ProjectStore(project)
    for index, name in enumerate(("Alpha", "Beta")):
        store.create_session(
            SessionConfig(
                id=str(index + 1) * 32,
                name=name,
                agent="fake",
                model="success",
                effort="low",
                role_instructions="",
                cli_session_id=None,
                status="idle",
                created_at="2026-07-19T00:00:00Z",
                rounds=[],
            )
        )
    custom = "Review </textarea><script>alert(1)</script> at {source_path}"

    with TestClient(app, base_url="http://localhost") as client:
        reserve_auto_run(store, auto_id="f" * 32)
        initial = client.get(f"/projects/{quote(project.name, safe='')}/settings/prompts")
        saved = client.post(
            f"/projects/{quote(project.name, safe='')}/prompts/pass",
            data={"template": custom, "action": "save"},
            follow_redirects=False,
        )
        rendered = client.get(f"/projects/{quote(project.name, safe='')}/settings/prompts")
        reset = client.post(
            f"/projects/{quote(project.name, safe='')}/prompts/pass",
            data={"action": "use_global"},
            follow_redirects=False,
        )

    assert "Assess the main claim against the evidence." in initial.text
    assert "{source_path}" in initial.text
    assert saved.status_code == 303
    assert saved.headers["location"] == f"/projects/{quote(project.name, safe='')}/settings/prompts#prompt-pass"
    assert "&lt;/textarea&gt;&lt;script&gt;alert(1)&lt;/script&gt;" in rendered.text
    assert "</textarea><script>" not in rendered.text
    assert store.active_auto_run_id() == "f" * 32
    assert reset.status_code == 303
    assert store.prompt_overrides().get("pass", BUILT_IN_PASS_PROMPT_TEMPLATE) == BUILT_IN_PASS_PROMPT_TEMPLATE

    with TestClient(app, base_url="http://localhost") as client:
        after_reset = client.get(f"/projects/{quote(project.name, safe='')}/settings/prompts")
    assert "Assess the main claim against the evidence." in after_reset.text


@pytest.mark.parametrize(
    "template",
    ["", "missing path", "{source_path} {source_path}", "x" * 10_001],
)
def test_project_pass_prompt_rejects_invalid_update_without_mutation(
    tmp_path: Path,
    template: str,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "invalid-pass-settings"
    project_path.mkdir()
    project = RegistryStore(settings.home).register("Pass settings", project_path)
    store = ProjectStore(project)
    original = "Keep {source_path}"
    store.set_prompt_override("pass", original)
    with TestClient(app, base_url="http://localhost") as client:
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/prompts/pass",
            data={"template": template, "action": "save"},
        )
    assert response.status_code == 422
    assert store.prompt_overrides().get("pass", BUILT_IN_PASS_PROMPT_TEMPLATE) == original


def test_index_renders_a_stale_project_and_rebinds_its_moved_directory(
    tmp_path: Path,
) -> None:
    app, settings = project_app(tmp_path)
    original = tmp_path / "original"
    original.mkdir()
    registry = RegistryStore(settings.home)
    project = registry.register("Movable", original)
    store = ProjectStore(project)
    session = SessionConfig(
        id="a" * 32,
        name="Researcher",
        agent="claude",
        model="sonnet",
        effort="high",
        role_instructions="",
        cli_session_id="old-location-native-id",
        status="idle",
        created_at="2026-07-29T00:00:00Z",
        rounds=[
            RoundRecord(
                n=1,
                status="complete",
                error=None,
                warnings=[],
                agent="claude",
                model="sonnet",
                effort="high",
                started_at="2026-07-29T00:00:00Z",
                finished_at="2026-07-29T00:00:01Z",
                source=SourceDescriptor(type="user"),
            )
        ],
    )
    store.create_session(session)
    (store.rounds_dir(session.id) / "round-01.prompt.md").write_text(
        "Initial prompt",
        encoding="utf-8",
    )
    (store.rounds_dir(session.id) / "round-01.md").write_text(
        "Initial output",
        encoding="utf-8",
    )
    moved = tmp_path / "moved"
    original.rename(moved)

    with TestClient(app, base_url="http://localhost") as client:
        index = client.get("/")
        rebound = client.post(
            f"/projects/{quote(project.name, safe='')}/rebind",
            data={"path": str(moved)},
            follow_redirects=False,
        )
        chat = client.get(f"/projects/{quote(project.name, safe='')}/chat")

    assert index.status_code == 200
    assert "Registered path unavailable" in index.text
    assert f'action="/projects/{quote(project.name, safe='')}/rebind"' in index.text
    assert rebound.status_code == 303
    assert rebound.headers["location"] == f"/projects/{quote(project.name, safe='')}/chat"
    assert registry.get(project.id).path == str(moved.resolve())
    rebound_store = ProjectStore(registry.get(project.id))
    assert rebound_store.load_session(session.id).cli_session_id is None
    assert rebound_store.load_round_artifact(
        session.id,
        1,
        "output",
        1_024,
    ) == b"Initial output"
    assert chat.status_code == 200
    assert "Researcher" in chat.text


def test_index_renders_every_stale_project_card(tmp_path: Path) -> None:
    app, settings = project_app(tmp_path)
    registry = RegistryStore(settings.home)
    names = ("First stale", "Second stale")
    for index, name in enumerate(names):
        original = tmp_path / f"original-{index}"
        original.mkdir()
        registry.register(name, original)
        original.rename(tmp_path / f"moved-{index}")

    with TestClient(app, base_url="http://localhost") as client:
        response = client.get("/")

    assert response.status_code == 200
    assert response.text.count("Registered path unavailable") == 2
    for name in names:
        assert name in response.text


def test_copy_then_rebind_leaves_the_old_directory_untouched(
    tmp_path: Path,
) -> None:
    app, settings = project_app(tmp_path)
    registry = RegistryStore(settings.home)
    original = tmp_path / "original"
    original.mkdir()
    project = registry.register("Copied move", original)
    original_store = ProjectStore(project)
    session = SessionConfig(
        id="a" * 32,
        name="Researcher",
        agent="claude",
        model="sonnet",
        effort="high",
        role_instructions="",
        cli_session_id="old-location-native-id",
        status="idle",
        created_at="2026-07-29T00:00:00Z",
        rounds=[],
    )
    original_store.create_session(session)
    copied = tmp_path / "copied"
    shutil.copytree(original, copied)

    with TestClient(app, base_url="http://localhost") as client:
        old_paths = sorted(
            path.relative_to(original).as_posix() for path in original.rglob("*")
        )
        old_files = {
            path.relative_to(original).as_posix(): path.read_bytes()
            for path in original.rglob("*")
            if path.is_file()
        }
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/rebind",
            data={"path": str(copied)},
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert registry.get(project.id).path == str(copied.resolve())
    assert original.is_dir()
    assert sorted(
        path.relative_to(original).as_posix() for path in original.rglob("*")
    ) == old_paths
    assert {
        path.relative_to(original).as_posix(): path.read_bytes()
        for path in original.rglob("*")
        if path.is_file()
    } == old_files
    rebound = ProjectStore(registry.get(project.id))
    assert rebound.load_session(session.id).cli_session_id is None


def test_failed_rebind_keeps_the_stale_registry_path(tmp_path: Path) -> None:
    app, settings = project_app(tmp_path)
    original = tmp_path / "original"
    wrong = tmp_path / "wrong"
    original.mkdir()
    wrong.mkdir()
    registry = RegistryStore(settings.home)
    project = registry.register("Movable", original)
    registry.register("Wrong", wrong)
    original.rename(tmp_path / "moved")
    before = registry.get(project.id).path

    with TestClient(app, base_url="http://localhost") as client:
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/rebind",
            data={"path": str(wrong)},
        )

    assert response.status_code == 409
    assert registry.get(project.id).path == before


def test_index_does_not_parse_every_session_for_migration_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = RegistryStore(settings.home).register("Index", project_path)
    ProjectStore(project).create_session(
        SessionConfig(
            id="a" * 32,
            name="Researcher",
            agent="claude",
            model="sonnet",
            effort="high",
            role_instructions="",
            cli_session_id=None,
            status="idle",
            created_at="2026-07-29T00:00:00Z",
            rounds=[],
        )
    )

    with TestClient(app, base_url="http://localhost") as client:
        def forbidden_full_scan(_store: ProjectStore):
            raise AssertionError("index parsed full session configs")

        monkeypatch.setattr(
            ProjectStore,
            "session_migration_status",
            forbidden_full_scan,
        )
        response = client.get("/")

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_rebind_is_serialized_against_a_running_session(
    tmp_path: Path,
) -> None:
    settings = Settings(home=tmp_path / "home", run_timeout=2)
    original = tmp_path / "original"
    original.mkdir()
    registry = RegistryStore(settings.home)
    project = registry.register("Busy", original)
    store = ProjectStore(project)
    session = SessionConfig(
        id="a" * 32,
        name="Researcher",
        agent="fake",
        model="sleep",
        effort="low",
        role_instructions="",
        cli_session_id=None,
        status="idle",
        created_at="2026-07-29T00:00:00Z",
        rounds=[],
    )
    store.create_session(session)
    # Rebind to a copy so the same-path guard cannot mask the active-work guard.
    moved = tmp_path / "moved"
    shutil.copytree(original, moved)
    app = create_app(
        settings_override=settings,
        adapter_factory_override=lambda config: SleepingAdapter(),
    )
    async with app.router.lifespan_context(app):
        key = await app.state.manager.start(project.id, session.id, "Wait")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
        ) as client:
            response = await client.post(
                f"/projects/{quote(project.name, safe='')}/rebind",
                data={"path": str(moved)},
            )
        assert response.status_code == 409
        assert response.json() == {"detail": "project has active agent work"}
        assert registry.get(project.id).path == str(original.resolve())
        await app.state.manager.cancel(key)


def test_same_path_rebind_rejects_without_clearing_native_resume(
    tmp_path: Path,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "project"
    project_path.mkdir()
    registry = RegistryStore(settings.home)
    project = registry.register("Already bound", project_path)
    store = ProjectStore(project)
    session = SessionConfig(
        id="a" * 32,
        name="Researcher",
        agent="claude",
        model="sonnet",
        effort="high",
        role_instructions="",
        cli_session_id="live-native",
        status="idle",
        created_at="2026-07-30T00:00:00Z",
        rounds=[],
    )
    store.create_session(session)
    config_path = store.session_dir(session.id) / "config.json"
    backup_path = config_path.with_name("config.json.bak")
    before_config = config_path.read_bytes()
    before_backup = backup_path.read_bytes() if backup_path.exists() else None

    with TestClient(app, base_url="http://localhost") as client:
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/rebind",
            data={"path": str(project_path)},
            follow_redirects=False,
        )

    assert response.status_code == 409
    assert response.json() == {"detail": "project is already bound to this path"}
    assert registry.get(project.id) == project
    assert config_path.read_bytes() == before_config
    assert (
        backup_path.read_bytes() if backup_path.exists() else None
    ) == before_backup
    assert ProjectStore(project).load_session(session.id).cli_session_id == (
        "live-native"
    )


@pytest.mark.parametrize(
    "case",
    ["traversal", "delibra", "git", "missing", "symlink", "unsafe", "too-many"],
)
def test_project_writable_roots_reject_invalid_candidates_atomically(
    tmp_path: Path,
    case: str,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "writable-project"
    project_path.mkdir()
    project = RegistryStore(settings.home).register("Writable", project_path)
    store = ProjectStore(project)
    if case == "traversal":
        submitted = "src/../outside"
    elif case == "delibra":
        submitted = ".DELIBRA"
    elif case == "git":
        submitted = ".Git"
    elif case == "missing":
        submitted = "missing"
    elif case == "symlink":
        outside = tmp_path / "outside"
        outside.mkdir()
        (project_path / "linked").symlink_to(outside, target_is_directory=True)
        submitted = "linked"
    elif case == "unsafe":
        submitted = "src,unsafe"
    else:
        roots = [f"root-{index:02d}" for index in range(65)]
        for root in roots:
            (project_path / root).mkdir()
        submitted = "\n".join(roots)
    before = store.manifest_path.read_bytes()

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/writable-roots",
            data={"writable_roots": submitted},
            follow_redirects=False,
        )

    assert response.status_code == 422
    assert store.manifest_path.read_bytes() == before


@pytest.mark.parametrize("candidate_kind", ["missing", "symlink"])
def test_project_writable_root_candidate_hidden_by_agent_ancestor_is_rejected(
    tmp_path: Path,
    candidate_kind: str,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "writable-project"
    (project_path / "src").mkdir(parents=True)
    project = RegistryStore(settings.home).register("Writable", project_path)
    store = ProjectStore(project)
    config = SessionConfig(
        id="a" * 32,
        name="Agent",
        agent="claude",
        model="sonnet",
        effort="low",
        role_instructions="",
        cli_session_id="native-id",
        status="idle",
        created_at="2026-09-10T00:00:00Z",
        rounds=[],
        writable_roots=["src"],
    )
    store.create_session(config)
    candidate = "src/new"
    if candidate_kind == "symlink":
        outside = tmp_path / "outside"
        outside.mkdir()
        (project_path / candidate).symlink_to(outside, target_is_directory=True)
    manifest_before = store.manifest_path.read_bytes()
    config_path = store.session_dir(config.id) / "config.json"
    config_before = config_path.read_bytes()

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/writable-roots",
            data={"writable_roots": candidate},
            follow_redirects=False,
        )

    assert response.status_code == 422
    assert store.manifest_path.read_bytes() == manifest_before
    assert config_path.read_bytes() == config_before


def test_project_writable_roots_union_cap_is_atomic_for_existing_agent(
    tmp_path: Path,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "writable-project"
    roots = [f"root-{index:02d}" for index in range(65)]
    for root in roots:
        (project_path / root).mkdir(parents=True)
    project = RegistryStore(settings.home).register("Writable", project_path)
    store = ProjectStore(project)
    config = SessionConfig(
        id="a" * 32,
        name="Agent",
        agent="claude",
        model="sonnet",
        effort="low",
        role_instructions="",
        cli_session_id="native-id",
        status="idle",
        created_at="2026-09-10T00:00:00Z",
        rounds=[],
        writable_roots=roots[:64],
    )
    store.create_session(config)
    manifest_before = store.manifest_path.read_bytes()
    config_path = store.session_dir(config.id) / "config.json"
    config_before = config_path.read_bytes()

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/writable-roots",
            data={"writable_roots": roots[64]},
            follow_redirects=False,
        )

    assert response.status_code == 422
    assert store.manifest_path.read_bytes() == manifest_before
    assert config_path.read_bytes() == config_before


@pytest.mark.parametrize("manager_name", ["manager", "auto_manager"])
def test_project_writable_roots_save_during_in_memory_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manager_name: str,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "writable-project"
    (project_path / "src").mkdir(parents=True)
    project = RegistryStore(settings.home).register("Writable", project_path)
    store = ProjectStore(project)

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        manager = getattr(app.state, manager_name)
        monkeypatch.setattr(manager, "has_active_project", lambda _: True)
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/writable-roots",
            data={"writable_roots": "src"},
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert store.effective_writable_roots() == ["src"]


def test_project_writable_roots_update_and_clear_around_stale_agent_addition(
    tmp_path: Path,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "writable-project"
    stale = project_path / "stale"
    stale.mkdir(parents=True)
    (project_path / "valid").mkdir()
    project = RegistryStore(settings.home).register("Writable", project_path)
    store = ProjectStore(project)
    config = SessionConfig(
        id="a" * 32,
        name="Agent",
        agent="claude",
        model="sonnet",
        effort="low",
        role_instructions="",
        cli_session_id=None,
        status="idle",
        created_at="2026-09-10T00:00:00Z",
        rounds=[],
        writable_roots=["stale"],
    )
    store.create_session(config)
    stale.rmdir()
    route = f"/projects/{quote(project.name, safe='')}/writable-roots"

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        updated = client.post(
            route,
            data={"writable_roots": " valid \n\n"},
            follow_redirects=False,
        )
        page = client.get(f"/projects/{quote(project.name, safe='')}/settings")
        cleared = client.post(
            route,
            data={"writable_roots": ""},
            follow_redirects=False,
        )

    assert updated.status_code == 303
    assert 'id="project-writable-roots"' in page.text
    assert ">valid</textarea>" in page.text
    assert cleared.status_code == 303
    assert store.effective_writable_roots() == []
    with pytest.raises(StorageError, match="stale"):
        store.resolve_session_writable_roots(config.id)


LOCAL = ("127.0.0.1", 5000)
LAN = ("192.168.1.20", 5000)
VENV_STUB = (
    "#!/bin/sh\n"
    'mkdir -p "$3/bin"\n'
    "printf '#!/bin/sh\\necho Python 3.12.4\\n' > \"$3/bin/python\"\n"
    'chmod +x "$3/bin/python"\n'
)


def coding_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_controller=None,
    guidance_presets=(),
):
    app, settings = project_app(
        tmp_path, docker_controller=docker_controller, guidance_presets=guidance_presets
    )
    project_dir = tmp_path / "coded"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("Coded", project_dir)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").write_text(VENV_STUB)
    (bin_dir / "python3").chmod(0o755)
    # The stub must win, and no real conda/python3.12 may be found.
    monkeypatch.setenv("PATH", f"{bin_dir}:/bin:/usr/bin")
    monkeypatch.delenv("CONDA_EXE", raising=False)
    # Never resolve real DNS in tests.
    monkeypatch.setattr("app.routes.projects.private_resolution_warnings", lambda hosts: [])
    return app, project, project_dir, f"/projects/{quote(project.name, safe='')}"


def wait_env(project, status: str, timeout: float = 15.0) -> CodingEnvState:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = ProjectStore(project).coding_policy().env
        if state.status == status:
            return state
        time.sleep(0.05)
    raise AssertionError(f"coding env never reached {status}: {ProjectStore(project).coding_policy().env}")


@MAC
def test_enabling_coding_creates_env_and_persists_allowlist(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post(f"{prefix}/coding", data={"enabled": "true"}, follow_redirects=False)
        network = client.post(
            f"{prefix}/coding/network",
            data={"network_allowlist": "pypi.org\nfiles.pythonhosted.org"},
            follow_redirects=False,
        )
        state = wait_env(project, "ready")
        page = client.get(f"{prefix}/settings/coding")

    assert saved.status_code == 303 and network.status_code == 303
    policy = ProjectStore(project).coding_policy()
    assert policy.enabled is True
    assert policy.network_allowlist == ["pypi.org", "files.pythonhosted.org"]
    assert (state.tool, state.python, state.created_by_delibra) == ("venv", "3.12.4", True)
    assert 'id="coding-heading"' in page.text
    assert "Environment: ready · .venv · venv · Python 3.12.4" in page.text


@LINUX
def test_enabling_code_execution_without_sandbox_exec_fails_closed(tmp_path, monkeypatch) -> None:
    # Code execution is macOS-only for now (Ubuntu design, U2): the env never becomes ready.
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post(f"{prefix}/coding", data={"enabled": "true"}, follow_redirects=False)
        state = wait_env(project, "error")
        page = client.get(f"{prefix}/settings/coding")

    assert saved.status_code == 303
    assert "does not answer --version" in (state.error or "")
    assert "Environment: error · .venv" in page.text


@pytest.mark.parametrize("allowlist", ["https://pypi.org", "pypi.org\n\nfiles.pythonhosted.org"])
def test_invalid_allowlist_is_rejected_and_nothing_is_stored(tmp_path, monkeypatch, allowlist) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/coding/network", data={"network_allowlist": allowlist})

    assert response.status_code == 422
    assert ProjectStore(project).coding_policy().network_allowlist == list(DEFAULT_NETWORK_ALLOWLIST)


def test_lan_client_cannot_change_coding(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        saved = client.post(f"{prefix}/coding", data={"enabled": "true"})
        retry = client.post(f"{prefix}/coding/env/retry")
        page = client.get(f"{prefix}/settings/coding")

    assert saved.status_code == 403
    assert saved.json()["detail"] == CODING_ONLY_HERE
    assert retry.status_code == 403
    assert ProjectStore(project).coding_policy().enabled is False
    assert "Only this machine can change code execution settings" in page.text


def test_coding_save_requires_inactive_auto(tmp_path, monkeypatch) -> None:
    app, _project, _dir, prefix = coding_project(tmp_path, monkeypatch)

    def active(_self) -> None:
        raise ConflictError("an Auto run is active")

    monkeypatch.setattr(ProjectStore, "require_auto_inactive", active)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/coding", data={"enabled": "true"})

    assert response.status_code == 409


def test_private_resolution_warning_is_stored_and_shown(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    warning = "intranet.example.com resolves to a private address (10.1.2.3)"
    monkeypatch.setattr(
        "app.routes.projects.private_resolution_warnings", lambda hosts: [warning]
    )
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post(
            f"{prefix}/coding/network",
            data={"network_allowlist": "intranet.example.com"},
            follow_redirects=False,
        )
        page = client.get(f"{prefix}/settings/coding")

    assert saved.status_code == 303
    assert ProjectStore(project).coding_policy().network_warnings == [warning]
    assert warning in page.text


def test_startup_turns_interrupted_creation_into_retryable_error(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    store.set_coding_enabled(True)
    store.set_coding_env(CodingEnvState(status="creating", updated_at="2026-10-15T00:00:00Z"))

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get(f"{prefix}/settings/coding")

    state = ProjectStore(project).coding_policy().env
    assert state.status == "error"
    assert "interrupted" in (state.error or "")
    # Ownership of a leftover ./envs is unknowable after a crash.
    assert state.created_by_delibra is False
    assert "Retry environment" in page.text


@MAC
def test_retry_removes_only_a_partial_env_delibra_created(tmp_path, monkeypatch) -> None:
    app, project, project_dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    store.set_coding_enabled(True)
    (project_dir / "envs").mkdir()
    (project_dir / "envs" / "partial").write_text("half-built\n")
    store.set_coding_env(
        CodingEnvState(status="error", error="boom", created_by_delibra=True, updated_at="t0")
    )

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        retry = client.post(f"{prefix}/coding/env/retry", follow_redirects=False)
        state = wait_env(project, "ready")

    assert retry.status_code == 303
    assert state.tool == "venv"
    assert not (project_dir / "envs" / "partial").exists()


def test_retry_never_deletes_an_env_delibra_did_not_create(tmp_path, monkeypatch) -> None:
    app, project, project_dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    store.set_coding_enabled(True)
    (project_dir / "envs").mkdir()
    (project_dir / "envs" / "mine").write_text("user data\n")
    store.set_coding_env(
        CodingEnvState(status="error", error="boom", created_by_delibra=False, updated_at="t0")
    )

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        retry = client.post(f"{prefix}/coding/env/retry")

    assert retry.status_code == 422
    assert (project_dir / "envs" / "mine").read_text() == "user data\n"


@MAC
def test_enabling_coding_creates_the_env_with_the_chosen_tool(tmp_path, monkeypatch) -> None:
    app, project, project_dir, prefix = coding_project(tmp_path, monkeypatch)
    uv_stub = tmp_path / "bin" / "uv"
    # uv venv --seed --python 3.12 <dir>: python3 -m venv's stub reads its target from $3.
    uv_stub.write_text(f'#!/bin/sh\nexec "{tmp_path / "bin" / "python3"}" -m venv "$5"\n')
    uv_stub.chmod(0o755)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post(f"{prefix}/coding", data={"enabled": "true", "env_tool": "pip"})
        saved = client.post(
            f"{prefix}/coding", data={"enabled": "true", "env_tool": "venv"}, follow_redirects=False
        )
        state = wait_env(project, "ready")

    assert refused.status_code == 422
    assert saved.status_code == 303
    assert (state.tool, state.dir) == ("venv", ".venv")
    assert (project_dir / ".venv" / "bin" / "python").exists()


@MAC
def test_retry_removes_a_partial_dot_venv_delibra_created(tmp_path, monkeypatch) -> None:
    app, project, project_dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    store.set_coding_enabled(True)
    (project_dir / ".venv").mkdir()
    (project_dir / ".venv" / "partial").write_text("half-built\n")
    store.set_coding_env(CodingEnvState(
        status="error", error="boom", created_by_delibra=True, updated_at="t0", dir=".venv",
    ))

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        retry = client.post(f"{prefix}/coding/env/retry", follow_redirects=False)
        state = wait_env(project, "ready")

    assert retry.status_code == 303
    assert (state.tool, state.dir) == ("venv", ".venv")
    assert not (project_dir / ".venv" / "partial").exists()


def test_guidance_files_are_saved_from_the_textarea(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    guide = tmp_path / "guide.md"
    guide.write_text("# Guide\n")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post(
            f"{prefix}/coding/guidance",
            data={"guidance_files": str(guide)},
            follow_redirects=False,
        )
        page = client.get(f"{prefix}/settings/coding")

    assert saved.status_code == 303
    assert ProjectStore(project).coding_policy().guidance_files == [str(guide)]
    assert str(guide) in page.text


def test_guidance_preset_saves_its_files_without_reading_folders(tmp_path, monkeypatch) -> None:
    skills = tmp_path / "skills"
    skills.mkdir()
    (skills / "a.md").write_text("# A\n")
    (skills / "b.md").write_text("# B\n")
    (skills / "new.md").write_text("# added after the preset was saved\n")
    app, project, _dir, prefix = coding_project(
        tmp_path,
        monkeypatch,
        guidance_presets=(GuidancePreset("suite", (str(skills / "b.md"), str(skills / "a.md"))),),
    )

    def no_scan(*_args, **_kwargs):
        raise AssertionError("the Coding button must not read a folder")

    monkeypatch.setattr("app.coding._scan", no_scan)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post(
            f"{prefix}/coding/guidance",
            data={"guidance_preset": "suite"},
            follow_redirects=False,
        )

    assert saved.status_code == 303
    assert ProjectStore(project).coding_policy().guidance_files == [
        str(skills / "b.md"), str(skills / "a.md"),
    ]


def test_guidance_preset_with_a_missing_file_is_refused_and_keeps_guidance(
    tmp_path, monkeypatch
) -> None:
    guide = tmp_path / "guide.md"
    guide.write_text("# Guide\n")
    absent = tmp_path / "absent.md"
    app, project, _dir, prefix = coding_project(
        tmp_path,
        monkeypatch,
        guidance_presets=(GuidancePreset("suite", (str(guide), str(absent))),),
    )
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(
            f"{prefix}/coding/guidance",
            data={"guidance_files": str(guide)},
            follow_redirects=False,
        )
        response = client.post(
            f"{prefix}/coding/guidance",
            data={"guidance_preset": "suite"},
        )

    assert response.status_code == 422
    sentence = (
        f"Guidance preset 'suite': {str(absent)!r} must be an existing regular file reached "
        "without symlinks; guidance was not changed"
    )
    assert f"<div hidden data-page-alert>Nothing was saved: {escape(sentence)}</div>" in response.text
    policy = ProjectStore(project).coding_policy()
    assert policy.guidance_files == [str(guide)]
    assert policy.network_allowlist == list(DEFAULT_NETWORK_ALLOWLIST)


def _skill_files(root: Path) -> list[str]:
    (root / "tdd" / "references").mkdir(parents=True)
    (root / "tdd" / "SKILL.md").write_text("# TDD\n")
    (root / "tdd" / "references" / "r.md").write_text("ref\n")
    return [str(root / "tdd" / "SKILL.md"), str(root / "tdd" / "references" / "r.md")]


def test_skills_are_saved_from_the_coding_form_and_kept_without_it(tmp_path, monkeypatch) -> None:
    skills = _skill_files(tmp_path / "skills")
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post(
            f"{prefix}/coding/guidance",
            data={"guidance_skills": "\n".join(skills) + "\n\n"},
            follow_redirects=False,
        )
        # A guidance form without the skills box keeps the saved skills.
        kept = client.post(
            f"{prefix}/coding/guidance",
            data={"guidance_files": ""},
            follow_redirects=False,
        )

    assert saved.status_code == 303 and kept.status_code == 303
    policy = ProjectStore(project).coding_policy()
    assert policy.guidance_skills == skills


def test_the_coding_page_shows_the_skills_box(tmp_path, monkeypatch) -> None:
    skills = _skill_files(tmp_path / "skills")
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    ProjectStore(project).set_build_skills(skills)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get(f"{prefix}/settings/coding").text

    assert (
        '<textarea id="coding-guidance-skills" name="guidance_skills" maxlength="262144">'
        + "\n".join(skills)
        + "</textarea>"
    ) in page
    assert "Delibra keeps one copy in <code>.delibra/skills/code/</code>" in page


def test_an_invalid_skill_list_is_refused_and_keeps_settings(tmp_path, monkeypatch) -> None:
    skills = _skill_files(tmp_path / "skills")
    clash = tmp_path / "other" / "tdd" / "SKILL.md"
    clash.parent.mkdir(parents=True)
    clash.write_text("# other\n")
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(
            f"{prefix}/coding/guidance",
            data={"guidance_skills": skills[0]},
            follow_redirects=False,
        )
        response = client.post(
            f"{prefix}/coding/guidance",
            data={"guidance_skills": f"{skills[0]}\n{clash}"},
        )

    assert response.status_code == 422
    sentence = (
        f"Skill files {skills[0]!r} and {str(clash)!r} would both be copied as 'tdd/SKILL.md'"
    )
    assert f"<div hidden data-page-alert>Nothing was saved: {escape(sentence)}</div>" in response.text
    policy = ProjectStore(project).coding_policy()
    assert policy.guidance_skills == [skills[0]]


def test_guidance_preset_sets_both_lists(tmp_path, monkeypatch) -> None:
    skills = _skill_files(tmp_path / "skills")
    router = tmp_path / "router.md"
    router.write_text("# Router\n")
    app, project, _dir, prefix = coding_project(
        tmp_path,
        monkeypatch,
        guidance_presets=(GuidancePreset("suite", (str(router),), tuple(skills)),),
    )

    def no_scan(*_args, **_kwargs):
        raise AssertionError("the Coding button must not read a folder")

    monkeypatch.setattr("app.coding._scan", no_scan)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post(
            f"{prefix}/coding/guidance",
            data={"guidance_preset": "suite", "guidance_skills": ""},
            follow_redirects=False,
        )

    assert saved.status_code == 303
    policy = ProjectStore(project).coding_policy()
    assert policy.guidance_files == [str(router)]
    assert policy.guidance_skills == skills


def test_unknown_guidance_preset_is_refused(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(
        tmp_path, monkeypatch, guidance_presets=(GuidancePreset("suite", ("/opt/a.md",)),)
    )
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(
            f"{prefix}/coding/guidance",
            data={"guidance_preset": "code-craft"},
        )

    assert response.status_code == 422
    sentence = "Unknown guidance preset 'code-craft'; guidance was not changed"
    assert f"<div hidden data-page-alert>Nothing was saved: {escape(sentence)}</div>" in response.text
    assert ProjectStore(project).coding_policy().network_allowlist == list(
        DEFAULT_NETWORK_ALLOWLIST
    )


def test_invalid_guidance_path_is_rejected(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(
            f"{prefix}/coding/guidance",
            data={"guidance_files": "relative.md"},
        )

    assert response.status_code == 422
    assert ProjectStore(project).coding_policy().guidance_files == []
    policy = ProjectStore(project).coding_policy()
    assert policy.network_allowlist == list(DEFAULT_NETWORK_ALLOWLIST)
    assert policy.enabled is False


def test_each_guidance_preset_gets_a_button_in_config_order(tmp_path, monkeypatch) -> None:
    app, _project, _dir, prefix = coding_project(
        tmp_path,
        monkeypatch,
        guidance_presets=(
            GuidancePreset("zeta", ("/opt/z.md",)),
            GuidancePreset("a<b", ("/opt/a.md",)),
        ),
    )
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get(f"{prefix}/settings/coding").text

    zeta = page.index('name="guidance_preset" value="zeta"')
    escaped = page.index('name="guidance_preset" value="a&lt;b"')
    assert zeta < escaped
    assert ">Use zeta guidance</button>" in page
    assert "Add guidance presets in" not in page
    assert "code-craft" not in page


def test_no_guidance_presets_links_to_global_settings(tmp_path, monkeypatch) -> None:
    app, _project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        local = client.get(f"{prefix}/settings/coding").text
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        lan = client.get(f"{prefix}/settings/coding").text

    assert 'name="guidance_preset"' not in local
    assert 'Add guidance presets in <a href="/settings/instruction">Settings</a>.' in local
    assert 'href="/settings"' not in lan
    assert "Guidance presets are set on this machine's Settings page." in lan


@MAC
def test_enabling_coding_in_a_git_project_adds_local_excludes(tmp_path, monkeypatch) -> None:
    app, project, project_dir, prefix = coding_project(tmp_path, monkeypatch)
    subprocess.run(["git", "init", "-q", "-b", "main", str(project_dir)], check=True)
    exclude = project_dir / ".git" / "info" / "exclude"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/coding", data={}, follow_redirects=False)
        assert "/envs/" not in exclude.read_text()
        client.post(
            f"{prefix}/coding",
            data={"enabled": "true"},
            follow_redirects=False,
        )
        wait_env(project, "ready")
        page = client.get(f"{prefix}/settings/coding").text

    text = exclude.read_text()
    # R1-R5: refreshed once the environment is ready, so it names the recorded folder.
    assert "/.delibra/\n" in text and "/.venv/\n" in text and "/envs/\n" not in text
    assert not (project_dir / ".gitignore").exists()
    assert ".git/info/exclude" in page


def test_git_ignore_list_is_configurable_per_project(tmp_path, monkeypatch) -> None:
    app, project, project_dir, prefix = coding_project(tmp_path, monkeypatch)
    subprocess.run(["git", "init", "-q", "-b", "main", str(project_dir)], check=True)
    exclude = project_dir / ".git" / "info" / "exclude"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/coding", data={"enabled": "true"}, follow_redirects=False)
        client.post(
            f"{prefix}/coding/git-exclude", data={"git_exclude": "custom-out/\r\n*.tmp\r\n"},
            follow_redirects=False,
        )
        custom, custom_text = ProjectStore(project).coding_policy().git_exclude, exclude.read_text()
        # The coding mode form never touches the list.
        client.post(f"{prefix}/coding", data={"enabled": "true"}, follow_redirects=False)
        kept = ProjectStore(project).coding_policy().git_exclude
        page = client.get(f"{prefix}/settings/coding").text
        client.post(
            f"{prefix}/coding/git-exclude", data={"git_exclude_preset": "default"},
            follow_redirects=False,
        )
        reset, default_text = ProjectStore(project).coding_policy().git_exclude, exclude.read_text()

    assert custom == kept == ["custom-out/", "*.tmp"]
    assert "/envs/\n" in custom_text and "custom-out/\n" in custom_text
    assert "__pycache__/" not in custom_text
    assert "custom-out/\n*.tmp</textarea>" in page and "(custom)" in page
    assert reset is None
    assert "__pycache__/" in default_text and "custom-out/" not in default_text


def test_submitting_the_default_ignore_list_keeps_following_it(tmp_path, monkeypatch) -> None:
    from app.project_git import default_git_exclude

    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(
            f"{prefix}/coding/git-exclude",
            data={"git_exclude": "\r\n".join(default_git_exclude())},
            follow_redirects=False,
        )
        page = client.get(f"{prefix}/settings/coding").text

    assert ProjectStore(project).coding_policy().git_exclude is None
    assert "(Delibra&#39;s default)" in page


def test_an_invalid_git_ignore_list_changes_nothing(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(
            f"{prefix}/coding/git-exclude",
            data={"git_exclude": "ok/\n# >>> Delibra coding mode"},
        )

    assert response.status_code == 422
    policy = ProjectStore(project).coding_policy()
    assert policy.git_exclude is None
    assert policy.network_allowlist == list(DEFAULT_NETWORK_ALLOWLIST)


class FakeDockerController:
    def __init__(self) -> None:
        self.stopped = 0
        self.lima_available = True
        self.prepared: list[Path] = []
        self.deleted: list[str] = []
        self.local_error: str | None = None
        self.prepare_result: DockerPolicy | None = None
        self.on_adopt = None  # sync callable run inside adopt_local
        self.on_delete = None  # async callable run inside delete
        self.prepare_gate: asyncio.Event | None = None
        self.instance: str | None = None
        self.vm_state = VmState("stopped")
        self.disk_bytes = 0
        self.leases = 0
        self.stopped_now: list[str] = []
        self.delete_error: str | None = None
        self.starting = False  # a cold start holds the instance lock (review M1)
        self.delete_in_use = False  # a lease arrived after the route's check
        self.idle_set: list[tuple[str, int]] = []

    async def stop_all(self, *, include_held: bool = False) -> None:
        self.stopped += 1

    async def lima_status(self):
        from app.docker_backend import LimaStatus
        return LimaStatus("/usr/local/bin/limactl", (2, 2, 1), None if self.lima_available else "limactl is not on PATH")

    async def prepare_lima(self, project_id: str, project_root: Path) -> DockerPolicy:
        self.prepared.append(project_root)
        if self.prepare_gate is not None:
            await self.prepare_gate.wait()
        return self.prepare_result or DockerPolicy(
            enabled=True, backend="lima", status="ready", lima_instance="delibra-0123456789",
            lima_version="2.2.1", host_loopback_closed=False, docker_version="29.0.0", updated_at="t",
        )

    async def adopt_local(self) -> DockerPolicy:
        from app.docker_backend import DockerUnavailable
        if self.local_error is not None:
            raise DockerUnavailable(self.local_error)
        if self.on_adopt is not None:
            self.on_adopt()
        return DockerPolicy(
            enabled=True, backend="local", status="ready",
            local_endpoint="/Users/me/.docker/run/docker.sock", local_acknowledged_at="t",
            docker_version="29.0.0", updated_at="t",
        )

    async def delete(self, instance: str) -> None:
        from app.docker_backend import DockerUnavailable
        if self.on_delete is not None:
            await self.on_delete()
        if self.delete_in_use:
            from app.docker_backend import DockerInUse
            raise DockerInUse("the VM is in use by an agent")
        if self.delete_error is not None:
            raise DockerUnavailable(self.delete_error)
        self.deleted.append(instance)

    def existing_instance(self, project_id: str) -> str | None:
        return self.instance

    def state(self, instance: str) -> VmState:
        return self.vm_state

    def disk_usage(self, instance: str) -> int:
        return self.disk_bytes

    def leased(self, instance: str) -> int:
        return self.leases

    def busy(self, instance: str) -> bool:
        return bool(self.leases) or self.starting

    def set_idle_minutes(self, instance: str, minutes: int) -> None:
        self.idle_set.append((instance, minutes))

    async def stop_now(self, instance: str) -> None:
        from app.docker_backend import DockerUnavailable
        if self.leases:
            raise DockerUnavailable("the VM is in use by an agent")
        self.stopped_now.append(instance)


def test_startup_marks_interrupted_docker_preparation_and_stops_stale_vms(tmp_path) -> None:
    controller = FakeDockerController()
    app, settings = project_app(tmp_path, docker_controller=controller)
    project_dir = tmp_path / "p"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("P", project_dir)
    ProjectStore(project).set_coding_docker(DockerPolicy(enabled=True, status="preparing", updated_at="t"))

    with TestClient(app, base_url="http://localhost"):
        pass

    docker = ProjectStore(project).coding_policy().docker
    assert (docker.status, docker.error) == ("error", "Docker preparation was interrupted; retry to continue")
    assert controller.stopped >= 1


def docker_project(tmp_path, monkeypatch, controller: FakeDockerController):
    return coding_project(tmp_path, monkeypatch, docker_controller=controller)


def wait_docker(project, status: str, timeout: float = 5.0) -> DockerPolicy:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = ProjectStore(project).coding_policy().docker
        if state.status == status:
            return state
        time.sleep(0.05)
    raise AssertionError(f"docker never reached {status}")


def enable_coding(client, prefix, project) -> None:
    client.post(f"{prefix}/coding", data={"enabled": "true"})
    wait_env(project, "ready")


@MAC
def test_enabling_docker_prepares_the_lima_vm(tmp_path, monkeypatch) -> None:
    controller = FakeDockerController()
    app, project, project_dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        enable_coding(client, prefix, project)
        saved = client.post(f"{prefix}/coding/docker", data={"enabled": "true"}, follow_redirects=False)
        state = wait_docker(project, "ready")
        page = client.get(f"{prefix}/settings/coding")

    assert saved.status_code == 303
    assert controller.prepared == [project_dir.resolve()]
    assert (state.backend, state.lima_instance) == ("lima", "delibra-0123456789")
    assert "Docker: ready · Lima VM 2.2.1 · Not isolated" in page.text


def test_docker_needs_coding_enabled(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, FakeDockerController())
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/coding/docker", data={"enabled": "true"})
    assert response.status_code == 422
    assert ProjectStore(project).coding_policy().docker.enabled is False


@pytest.mark.parametrize("route", ["", "/retry", "/local", "/lima", "/delete", "/idle", "/stop"])
def test_lan_client_cannot_change_docker(tmp_path, monkeypatch, route) -> None:
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, FakeDockerController())
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        response = client.post(f"{prefix}/coding/docker{route}", data={"enabled": "true", "acknowledge": "true"})
    assert response.status_code == 403


@MAC
def test_local_docker_needs_lima_unavailable_and_an_acknowledgement(tmp_path, monkeypatch) -> None:
    controller = FakeDockerController()
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        enable_coding(client, prefix, project)
        client.post(f"{prefix}/coding/docker", data={"enabled": "true"})
        wait_docker(project, "ready")
        while_lima_works = client.post(f"{prefix}/coding/docker/local", data={"acknowledge": "true"})
        controller.lima_available = False
        unacknowledged = client.post(f"{prefix}/coding/docker/local", data={})
        adopted = client.post(f"{prefix}/coding/docker/local", data={"acknowledge": "true"}, follow_redirects=False)

    assert while_lima_works.status_code == 409
    assert unacknowledged.status_code == 422
    assert adopted.status_code == 303
    docker = ProjectStore(project).coding_policy().docker
    assert (docker.backend, docker.status, docker.lima_instance) == ("local", "ready", "delibra-0123456789")


@MAC
def test_saving_coding_settings_keeps_docker_state(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, FakeDockerController())
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        enable_coding(client, prefix, project)
        client.post(f"{prefix}/coding/docker", data={"enabled": "true"})
        before = wait_docker(project, "ready")
        client.post(f"{prefix}/coding", data={"enabled": "true"})

    assert ProjectStore(project).coding_policy().docker == before


@MAC
def test_deleting_the_vm_turns_docker_off(tmp_path, monkeypatch) -> None:
    controller = FakeDockerController()
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        enable_coding(client, prefix, project)
        client.post(f"{prefix}/coding/docker", data={"enabled": "true"})
        wait_docker(project, "ready")
        deleted = client.post(f"{prefix}/coding/docker/delete", follow_redirects=False)

    assert deleted.status_code == 303
    assert controller.deleted == [instance_name(project.id)]  # its own VM, never the stored name
    docker = ProjectStore(project).coding_policy().docker
    assert (docker.enabled, docker.status, docker.lima_instance) == (False, "absent", None)


@MAC
def test_local_adoption_refuses_once_lima_becomes_available(tmp_path, monkeypatch) -> None:
    controller = FakeDockerController()
    controller.lima_available = False
    controller.on_adopt = lambda: setattr(controller, "lima_available", True)
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        enable_coding(client, prefix, project)
        response = client.post(f"{prefix}/coding/docker/local", data={"acknowledge": "true"})

    assert response.status_code == 409
    assert ProjectStore(project).coding_policy().docker.backend is None


@MAC
def test_deleting_a_leftover_vm_keeps_local_docker(tmp_path, monkeypatch) -> None:
    controller = FakeDockerController()
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        enable_coding(client, prefix, project)
        client.post(f"{prefix}/coding/docker", data={"enabled": "true"})
        wait_docker(project, "ready")
        controller.lima_available = False
        client.post(f"{prefix}/coding/docker/local", data={"acknowledge": "true"})
        deleted = client.post(f"{prefix}/coding/docker/delete", follow_redirects=False)

    assert deleted.status_code == 303
    assert controller.deleted == [instance_name(project.id)]  # its own VM, never the stored name
    docker = ProjectStore(project).coding_policy().docker
    assert (docker.enabled, docker.backend, docker.status, docker.lima_instance) == (True, "local", "ready", None)


@MAC
def test_a_failed_leftover_vm_deletion_keeps_local_docker_throughout(tmp_path, monkeypatch) -> None:
    # Codex plan review P2: "deleting" must not drop the local backend.
    from app.docker_backend import DockerUnavailable

    controller = FakeDockerController()
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    seen: dict[str, DockerPolicy] = {}

    async def failing_delete() -> None:
        seen["during"] = ProjectStore(project).coding_policy().docker
        raise DockerUnavailable("limactl delete failed: busy")

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        enable_coding(client, prefix, project)
        client.post(f"{prefix}/coding/docker", data={"enabled": "true"})
        wait_docker(project, "ready")
        controller.lima_available = False
        client.post(f"{prefix}/coding/docker/local", data={"acknowledge": "true"})
        controller.on_delete = failing_delete
        client.post(f"{prefix}/coding/docker/delete")

    assert (seen["during"].status, seen["during"].backend) == ("deleting", "local")
    docker = ProjectStore(project).coding_policy().docker
    assert (docker.backend, docker.status, docker.lima_instance) == ("local", "ready", "delibra-0123456789")


def test_startup_restores_local_docker_after_an_interrupted_vm_deletion(tmp_path) -> None:
    controller = FakeDockerController()
    app, settings = project_app(tmp_path, docker_controller=controller)
    project_dir = tmp_path / "p"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("P", project_dir)
    ProjectStore(project).set_coding_docker(DockerPolicy(
        enabled=True, backend="local", status="deleting", lima_instance="delibra-0123456789",
        local_endpoint="/Users/me/.docker/run/docker.sock", local_acknowledged_at="t", updated_at="t",
    ))

    with TestClient(app, base_url="http://localhost"):
        pass

    docker = ProjectStore(project).coding_policy().docker
    assert (docker.enabled, docker.backend, docker.status, docker.lima_instance) == (
        True, "local", "ready", "delibra-0123456789",
    )


@MAC
def test_settings_never_call_lima_isolated_and_disclose_every_risk(tmp_path, monkeypatch) -> None:
    controller = FakeDockerController()
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        enable_coding(client, prefix, project)
        client.post(f"{prefix}/coding/docker", data={"enabled": "true"})
        wait_docker(project, "ready")
        controller.lima_available = False
        client.post(f"{prefix}/coding/docker/local", data={"acknowledge": "true"})
        controller.lima_available = True
        page = client.get(f"{prefix}/settings/coding").text

    assert "Switch to a Lima VM</button>" in page
    assert "(isolated)" not in page
    assert ".env" in page and "your LAN" in page


@MAC
def test_vm_deletion_runs_outside_the_project_lock(tmp_path, monkeypatch) -> None:
    controller = FakeDockerController()
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    seen: dict[str, object] = {}

    async def during_delete() -> None:
        seen["status"] = ProjectStore(project).coding_policy().docker.status
        # Deadlocks (and times out) if the route still held the project lock.
        async with asyncio.timeout(2):
            async with app.state.locks.registry_project_sessions(project.id):
                seen["lock"] = True

    controller.on_delete = during_delete
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        enable_coding(client, prefix, project)
        client.post(f"{prefix}/coding/docker", data={"enabled": "true"})
        wait_docker(project, "ready")
        deleted = client.post(f"{prefix}/coding/docker/delete", follow_redirects=False)

    assert deleted.status_code == 303
    assert seen == {"status": "deleting", "lock": True}


@MAC
def test_local_adoption_loses_to_a_change_made_while_it_was_checked(tmp_path, monkeypatch) -> None:
    controller = FakeDockerController()
    controller.lima_available = False
    controller.prepare_result = DockerPolicy(
        enabled=True, status="error", error="boom", lima_instance="delibra-0123456789", updated_at="t"
    )
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    lima_ready = DockerPolicy(
        enabled=True, backend="lima", status="ready", lima_instance="delibra-0123456789",
        lima_version="2.2.1", host_loopback_closed=False, updated_at="later",
    )
    # Stands in for a Retry that finished while adoption awaited docker version.
    controller.on_adopt = lambda: ProjectStore(project).set_coding_docker(lima_ready)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        enable_coding(client, prefix, project)
        client.post(f"{prefix}/coding/docker", data={"enabled": "true"})
        wait_docker(project, "error")
        response = client.post(f"{prefix}/coding/docker/local", data={"acknowledge": "true"})

    assert response.status_code == 409
    assert ProjectStore(project).coding_policy().docker == lima_ready


@MAC
def test_cancelled_preparation_keeps_the_vm_deletable(tmp_path, monkeypatch) -> None:
    controller = FakeDockerController()
    controller.prepare_gate = asyncio.Event()  # never set: preparation hangs
    controller.instance = "delibra-0123456789"  # limactl create already ran
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        enable_coding(client, prefix, project)
        client.post(f"{prefix}/coding/docker", data={"enabled": "true"})
        wait_docker(project, "preparing")
    # Leaving the client shuts the app down, which cancels the preparation.

    docker = ProjectStore(project).coding_policy().docker
    assert (docker.status, docker.lima_instance) == ("error", "delibra-0123456789")
    assert "cancelled" in (docker.error or "")


@MAC
def test_docker_routes_require_inactive_auto(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, FakeDockerController())
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        enable_coding(client, prefix, project)

        def active(_self) -> None:
            raise ConflictError("an Auto run is active")

        monkeypatch.setattr(ProjectStore, "require_auto_inactive", active)
        response = client.post(f"{prefix}/coding/docker", data={"enabled": "true"})
    assert response.status_code == 409


@MAC
def test_settings_offer_local_docker_only_with_its_risks_when_lima_failed(tmp_path, monkeypatch) -> None:
    controller = FakeDockerController()
    controller.lima_available = False
    controller.prepare_result = DockerPolicy(enabled=True, status="error",
                                             error="Lima is unavailable: limactl is not on PATH", updated_at="t")
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        enable_coding(client, prefix, project)
        client.post(f"{prefix}/coding/docker", data={"enabled": "true"})
        wait_docker(project, "error")
        page = client.get(f"{prefix}/settings/coding").text

    assert "Lima is unavailable: limactl is not on PATH" in page
    assert "coding/docker/local" in page
    assert "~/.ssh" in page and "127.0.0.1" in page
    assert 'name="acknowledge"' in page


def _reset_project(tmp_path: Path, settings):
    project_dir = tmp_path / "reset"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("Reset", project_dir)
    store = ProjectStore(project)
    for index, name in enumerate(("Alpha", "Beta")):
        store.create_session(
            SessionConfig(
                id=str(index + 1) * 32,
                name=name,
                agent="fake",
                model="success",
                effort="low",
                role_instructions="",
                cli_session_id=f"native-{index}",
                status="idle",
                created_at="2026-07-19T00:00:00Z",
                rounds=[],
            )
        )
    questions = QuestionStore(store.root, settings.auto_questions_view_limit)
    questions.add(
        [ProposedQuestion("Old?", "", False)],
        asked_by="1" * 32, asked_by_name="Alpha", auto_run=1, cycle=1, round_n=1,
    )
    NoteStore(store.root).add("Old note", auto_run=1)
    return project, store, questions


@pytest.mark.parametrize(
    ("scope", "dismissed", "notes_left", "cleared"),
    [
        ("questions", True, 1, False),
        ("notes", False, 0, False),
        ("context", False, 1, True),
        ("all", True, 0, True),
    ],
)
def test_reset_clears_exactly_its_scope(
    tmp_path: Path, scope: str, dismissed: bool, notes_left: int, cleared: bool
) -> None:
    app, settings = project_app(tmp_path)
    project, store, questions = _reset_project(tmp_path, settings)
    prefix = f"/projects/{quote(project.name, safe='')}"

    with TestClient(app, base_url="http://localhost") as client:
        page = client.get(f"{prefix}/settings/reset")
        response = client.post(f"{prefix}/reset", data={"scope": scope}, follow_redirects=False)

    assert "Start new phase" in page.text
    assert response.status_code == 303
    assert response.headers["location"].endswith("/settings/reset")
    assert (questions.load().find("Q1").status == "dismissed") is dismissed
    assert len(NoteStore(store.root).load().notes) == notes_left
    for session in store.list_sessions():
        assert (session.cli_session_id is None) is cleared


@pytest.mark.parametrize(
    ("scope", "prefix_text"),
    [
        ("all", "Could not clear"),
        ("history", "Nothing was cleared"),
        ("agents", "Nothing was cleared"),
        ("full", "Nothing was cleared"),
    ],
)
def test_reset_is_refused_whole_while_auto_is_active(
    tmp_path: Path, reserve_auto_run, scope: str, prefix_text: str
) -> None:
    app, settings = project_app(tmp_path)
    project, store, questions = _reset_project(tmp_path, settings)
    prefix = f"/projects/{quote(project.name, safe='')}"

    with TestClient(app, base_url="http://localhost") as client:
        reserve_auto_run(store, auto_id="f" * 32)
        page = client.get(f"{prefix}/settings/reset")
        response = client.post(f"{prefix}/reset", data={"scope": scope})

    assert response.status_code == 409
    assert f"data-page-alert>{prefix_text}: " in response.text
    assert not (store.root / "archive").exists()
    assert questions.load().find("Q1").status == "open"
    assert len(NoteStore(store.root).load().notes) == 1
    assert all(session.cli_session_id for session in store.list_sessions())
    for label in ("Start new phase", "Full reset"):
        assert re.search(rf"<button[^>]*disabled[^>]*>{label}</button>", page.text)


@pytest.mark.parametrize(
    ("scope", "agents_left", "global_instruction"),
    [("history", 2, False), ("agents", 0, False), ("full", 0, True)],
)
def test_clear_levels_archive_then_clear_their_scope(
    tmp_path: Path, scope: str, agents_left: int, global_instruction: bool
) -> None:
    app, settings = project_app(tmp_path)
    project, store, questions = _reset_project(tmp_path, settings)
    store.set_use_global_instruction(False)
    prefix = f"/projects/{quote(project.name, safe='')}"

    with TestClient(app, base_url="http://localhost") as client:
        response = client.post(f"{prefix}/reset", data={"scope": scope}, follow_redirects=False)
        page = client.get(f"{prefix}/settings")

    assert response.status_code == 303
    assert response.headers["location"].endswith("/settings/reset")
    assert page.status_code == 200
    assert len(list((store.root / "archive").glob(f"*-{scope}-*.zip"))) == 1
    assert questions.load().questions == []
    assert NoteStore(store.root).load().notes == []
    fresh = ProjectStore(project)
    assert len(fresh.list_sessions()) == agents_left
    assert all(session.cli_session_id is None for session in fresh.list_sessions())
    assert fresh.use_global_instruction() is global_instruction


def test_reset_area_shows_refresh_then_clear_and_reset(tmp_path: Path) -> None:
    app, settings = project_app(tmp_path)
    project, _, _ = _reset_project(tmp_path, settings)

    with TestClient(app, base_url="http://localhost") as client:
        page = client.get(f"/projects/{quote(project.name, safe='')}/settings/reset").text

    section = page[page.index('id="reset-heading"') : page.index("</section>", page.index('id="reset-heading"'))]
    assert ">Reset</h2>" in section
    order = [
        "Refresh (new phase)", "Start new phase", "Clear and reset",
        "Clear discussion history", "Clear history and agents", "Full reset",
    ]
    assert [section.index(text) for text in order] == sorted(section.index(text) for text in order)
    for scope in ("questions", "notes", "context", "all", "history", "agents", "full"):
        assert f'name="scope" value="{scope}"' in section
    assert "New phase</h2>" not in page


def test_a_busy_agent_refuses_a_clear_level_with_a_page_alert(tmp_path: Path) -> None:
    app, settings = project_app(tmp_path)
    project, store, questions = _reset_project(tmp_path, settings)
    prefix = f"/projects/{quote(project.name, safe='')}"

    with TestClient(app, base_url="http://localhost") as client:
        config = store.load_session("1" * 32)
        config.status = "running"
        store.save_session(config)
        response = client.post(f"{prefix}/reset", data={"scope": "history"})

    assert response.status_code == 409
    assert "data-page-alert>Nothing was cleared: Session already has a running agent<" in response.text
    assert not (store.root / "archive").exists()
    assert len(questions.load().questions) == 1


def test_reset_rejects_an_unknown_scope(tmp_path: Path) -> None:
    app, settings = project_app(tmp_path)
    project, _, _ = _reset_project(tmp_path, settings)

    with TestClient(app, base_url="http://localhost") as client:
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/reset", data={"scope": "everything"}
        )

    assert response.status_code == 422


def test_an_emptied_skills_or_git_exclude_box_clears_the_saved_list(tmp_path, monkeypatch) -> None:
    # FastAPI turns an empty form field into its default, so "kept by an older
    # form" must be judged by whether the field was sent, not by its value.
    skills = _skill_files(tmp_path / "skills")
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/coding/guidance", data={"guidance_skills": skills[0]}, follow_redirects=False)
        client.post(f"{prefix}/coding/git-exclude", data={"git_exclude": "out/"}, follow_redirects=False)
        cleared_skills = client.post(
            f"{prefix}/coding/guidance", data={"guidance_skills": ""}, follow_redirects=False
        )
        cleared_exclude = client.post(
            f"{prefix}/coding/git-exclude", data={"git_exclude": ""}, follow_redirects=False
        )

    assert cleared_skills.status_code == 303 and cleared_exclude.status_code == 303
    policy = ProjectStore(project).coding_policy()
    assert policy.guidance_skills == []
    assert policy.git_exclude == []


def register_many(settings, tmp_path: Path, count: int) -> None:
    registry = RegistryStore(settings.home)
    for index in range(count):
        path = tmp_path / f"many-{index:02}"
        path.mkdir()
        registry.register(f"Many {index:02}", path)


def test_home_page_searches_sorts_and_pages(tmp_path) -> None:
    app, settings = project_app(tmp_path)
    register_many(settings, tmp_path, 21)
    with TestClient(app, base_url="http://localhost") as client:
        first = client.get("/", params={"sort": "name-asc"}).text
        second = client.get("/", params={"sort": "name-asc", "page": "2"}).text
        found = client.get("/", params={"q": "many 07"}).text
        missing = client.get("/", params={"q": "zzz"}).text

    assert "Many 00" in first and "Many 19" in first and "Many 20" not in first
    assert '<span aria-current="page">1</span>' in first
    assert re.search(r'<a href="/\?sort=name-asc&amp;page=2"[^>]*>2</a>', first)
    assert re.search(r'<a href="/\?sort=name-asc&amp;page=2"[^>]*>Next</a>', first)
    assert re.search(r'<a href="/\?sort=name-asc"[^>]*>1</a>', second)
    assert "Many 20" in second and "Many 00" not in second
    assert "Many 07" in found and "Many 08" not in found
    assert 'No projects match "zzz".' in missing
    assert '<option value="name-asc" selected>' in client_page_sort(first)


def client_page_sort(page: str) -> str:
    return page[page.index('<select name="sort"') :]


def test_home_page_serves_only_the_list_to_htmx(tmp_path) -> None:
    app, settings = project_app(tmp_path)
    register_many(settings, tmp_path, 1)
    with TestClient(app, base_url="http://localhost") as client:
        partial = client.get("/", headers={"HX-Request": "true"})
        restore = client.get(
            "/", headers={"HX-Request": "true", "HX-History-Restore-Request": "true"}
        )

    assert partial.headers["vary"] == "HX-Request"
    assert "<html" not in partial.text and "Many 00" in partial.text
    assert "<html" in restore.text


def test_home_page_shows_registered_and_activity_times(tmp_path) -> None:
    app, settings = project_app(tmp_path)
    register_many(settings, tmp_path, 1)
    with TestClient(app, base_url="http://localhost") as client:
        page = client.get("/").text

    assert re.search(r'Registered <time datetime="[^"]+">\d{4}-\d\d-\d\d \d\d:\d\d UTC</time>', page)
    assert "Last activity <time" in page


def test_chat_skills_save_from_this_machine_only(tmp_path, monkeypatch) -> None:
    skills = _skill_files(tmp_path / "skills")
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post(
            f"{prefix}/chat-skills",
            data={"chat_skills": "\n".join(skills) + "\n\n"},
            follow_redirects=False,
        )
        page = client.get(f"{prefix}/settings").text
    with TestClient(app, base_url="http://localhost", client=LAN) as remote:
        refused = remote.post(f"{prefix}/chat-skills", data={"chat_skills": ""})

    store = ProjectStore(project)
    assert saved.status_code == 303
    assert store.chat_skills() == skills
    assert store.coding_policy().guidance_skills == []
    assert (
        '<textarea id="chat-skills" name="chat_skills" maxlength="262144">'
        + "\n".join(skills)
        + "</textarea>"
    ) in page
    assert "Delibra keeps one copy in <code>.delibra/skills/chat/</code>" in page
    assert refused.status_code == 403
    assert store.chat_skills() == skills


def test_a_refused_chat_skills_save_pops_up_and_keeps_the_text(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    typed = "/no/such/skill/SKILL.md"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/chat-skills", data={"chat_skills": typed})

    assert response.status_code == 422
    assert "data-page-alert" in response.text
    assert "Nothing was saved: " in response.text
    assert f">{typed}</textarea>" in response.text
    assert ProjectStore(project).chat_skills() == []


def test_a_preset_button_copies_its_skills_into_the_chat_list(tmp_path, monkeypatch) -> None:
    skills = _skill_files(tmp_path / "skills")
    router = tmp_path / "router.md"
    router.write_text("# Router\n")
    app, project, _dir, prefix = coding_project(
        tmp_path,
        monkeypatch,
        guidance_presets=(
            GuidancePreset("files-only", (str(router),)),
            GuidancePreset("zeta", (), tuple(skills)),
            GuidancePreset("a<b", (str(router),), (skills[0],)),
        ),
    )

    def no_scan(*_args, **_kwargs):
        raise AssertionError("the chat skills button must not read a folder")

    monkeypatch.setattr("app.coding._scan", no_scan)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get(f"{prefix}/settings").text
        saved = client.post(
            f"{prefix}/chat-skills",
            data={"chat_skills": "", "chat_preset": "zeta"},
            follow_redirects=False,
        )

    zeta = page.index('name="chat_preset" value="zeta"')
    escaped = page.index('name="chat_preset" value="a&lt;b"')
    assert zeta < escaped
    assert ">Use zeta skills</button>" in page
    assert 'name="chat_preset" value="files-only"' not in page
    assert saved.status_code == 303
    store = ProjectStore(project)
    assert store.chat_skills() == skills
    assert store.coding_policy().guidance_skills == []
    assert store.coding_policy().guidance_files == []


def test_a_bad_chat_skills_preset_is_refused_and_keeps_the_text(tmp_path, monkeypatch) -> None:
    skills = _skill_files(tmp_path / "skills")
    app, project, _dir, prefix = coding_project(
        tmp_path, monkeypatch, guidance_presets=(GuidancePreset("zeta", (), tuple(skills)),)
    )
    ProjectStore(project).set_chat_skills(skills[:1])
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        unknown = client.post(
            f"{prefix}/chat-skills", data={"chat_skills": "typed", "chat_preset": "code-craft"}
        )
        Path(skills[1]).unlink()
        missing = client.post(
            f"{prefix}/chat-skills", data={"chat_skills": "typed", "chat_preset": "zeta"}
        )

    assert unknown.status_code == 422
    assert (
        "Nothing was saved: Unknown guidance preset &#39;code-craft&#39;; "
        "the chat skills were not changed"
    ) in unknown.text
    assert ">typed</textarea>" in unknown.text
    assert missing.status_code == 422
    assert "Nothing was saved: Guidance preset &#39;zeta&#39;: " in missing.text
    assert ProjectStore(project).chat_skills() == skills[:1]


def test_no_preset_with_skills_links_to_global_settings_from_the_chat_section(
    tmp_path, monkeypatch
) -> None:
    app, _project, _dir, prefix = coding_project(
        tmp_path, monkeypatch, guidance_presets=(GuidancePreset("files-only", ("/opt/a.md",)),)
    )
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get(f"{prefix}/settings").text

    section = page.split('id="chat-skills-heading"', 1)[1].split("</section>", 1)[0]
    assert 'name="chat_preset"' not in section
    assert 'Add presets with skills in <a href="/settings/instruction">Settings</a>.' in section


def test_the_project_global_instruction_switch_renders_and_saves(tmp_path: Path) -> None:
    app, settings = project_app(tmp_path)
    project_dir = tmp_path / "project-global"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("Global", project_dir)
    prefix = f"/projects/{quote(project.name, safe='')}"

    with TestClient(app, base_url="http://localhost") as client:
        before = client.get(f"{prefix}/settings").text
        off = client.post(f"{prefix}/global-instruction", data={}, follow_redirects=False)
        after_off = client.get(f"{prefix}/settings").text
        assert ProjectStore(project).use_global_instruction() is False
        on = client.post(
            f"{prefix}/global-instruction",
            data={"use_global_instruction": "true"},
            follow_redirects=False,
        )

    assert 'name="use_global_instruction" value="true" checked' in before
    assert "The global instruction is empty, so nothing is added." in before
    assert off.status_code == 303 and on.status_code == 303
    assert 'name="use_global_instruction" value="true">' in after_off
    assert ProjectStore(project).use_global_instruction() is True


def test_the_project_page_says_when_the_global_instruction_is_set_or_unreadable(tmp_path: Path) -> None:
    app, settings = project_app(tmp_path)
    project_dir = tmp_path / "project-global"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("Global", project_dir)
    prefix = f"/projects/{quote(project.name, safe='')}"
    path = settings.home / "instructions.md"

    with TestClient(app, base_url="http://localhost") as client:
        path.write_text("Be concise.\n")
        set_page = client.get(f"{prefix}/settings").text
        path.write_bytes(b"\xff")
        bad_page = client.get(f"{prefix}/settings").text

    assert "Added before each agent's role instructions" in set_page
    assert "The global instruction is not valid UTF-8; turns are refused" in bad_page


@pytest.mark.parametrize("value", ["tru", "maybe"])
def test_an_unknown_global_instruction_switch_value_is_refused(tmp_path: Path, value: str) -> None:
    app, settings = project_app(tmp_path)
    project_dir = tmp_path / "project-global"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("Global", project_dir)

    with TestClient(app, base_url="http://localhost") as client:
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/global-instruction",
            data={"use_global_instruction": value},
            follow_redirects=False,
        )

    # Same rule as the other checkbox routes: a value that is not a boolean is
    # refused instead of being read as "off".
    assert response.status_code == 422
    assert ProjectStore(project).use_global_instruction() is True


def create_missing_inputs(contents: str) -> list[str]:
    return [
        match.group(0)
        for match in re.finditer(r"<input\b[^>]*>", contents)
        if 'name="create_missing_writable_roots"' in match.group(0)
    ]


def test_project_writable_roots_tick_creates_missing_and_renders_checked(
    tmp_path: Path,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "writable-project"
    project_path.mkdir()
    project = RegistryStore(settings.home).register("Writable", project_path)
    store = ProjectStore(project)
    url = f"/projects/{quote(project.name, safe='')}"

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        before = client.get(f"{url}/settings")
        saved = client.post(
            f"{url}/writable-roots",
            data={"writable_roots": "out/logs", "create_missing_writable_roots": "true"},
            follow_redirects=False,
        )
        after = client.get(f"{url}/settings")

    assert "Create directories that don't exist" in before.text
    assert "checked" not in create_missing_inputs(before.text)[0]
    assert saved.status_code == 303
    assert (project_path / "out" / "logs").is_dir()
    assert store.effective_writable_roots() == ["out/logs"]
    assert store.create_missing_writable_roots() is True
    assert "checked" in create_missing_inputs(after.text)[0]


def test_project_writable_roots_refusal_pops_up_and_keeps_input(
    tmp_path: Path,
) -> None:
    app, settings = project_app(tmp_path)
    project_path = tmp_path / "writable-project"
    project_path.mkdir()
    project = RegistryStore(settings.home).register("Writable", project_path)
    store = ProjectStore(project)
    before = store.manifest_path.read_bytes()

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/writable-roots",
            data={"writable_roots": "typed/missing"},
            follow_redirects=False,
        )

    assert response.status_code == 422
    assert "data-page-alert>Nothing was saved: Writable root" in response.text
    assert ">typed/missing</textarea>" in response.text
    assert "checked" not in create_missing_inputs(response.text)[0]
    assert store.manifest_path.read_bytes() == before
    assert not (project_path / "typed").exists()


def test_saving_download_settings(tmp_path: Path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/download-settings", data={
            "downloads_enabled": "true", "downloads_folder": "raw/src",
            "downloads_approval": "automatic", "downloads_model_check": "true",
            "downloads_check_provider": "codex", "downloads_check_model": "gpt-5.5-mini",
        }, follow_redirects=False)
    assert response.status_code == 303
    downloads = ProjectStore(project).coding_policy().downloads
    assert (downloads.enabled, downloads.folder, downloads.approval) == (True, "raw/src", "automatic")
    assert (downloads.check_provider, downloads.check_model) == ("codex", "gpt-5.5-mini")


def test_a_deliberate_sonnet_model_check_is_saved_as_chosen(tmp_path: Path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/download-settings", data={
            "downloads_folder": "raw", "downloads_check_provider": "claude",
            "downloads_check_model": "sonnet",
        }, follow_redirects=False)
    assert response.status_code == 303
    assert ProjectStore(project).coding_policy().downloads.check_model == "sonnet"


@MAC
def test_the_coding_mode_form_keeps_download_settings(tmp_path: Path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, folder="raw")
    store.replace_coding_policy(policy)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(
            f"{prefix}/coding", data={"enabled": "true"},
            follow_redirects=False,
        )
        wait_env(project, "ready")
    assert response.status_code == 303
    assert store.coding_policy().downloads == DownloadPolicy(enabled=True, folder="raw")


def test_an_unsafe_download_folder_is_refused(tmp_path: Path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/download-settings", data={
            "downloads_enabled": "true", "downloads_folder": "../out",
        })
    assert response.status_code == 422
    assert "<div hidden data-page-alert>Nothing was saved: Download folder" in response.text
    assert 'name="downloads_folder" value="../out"' in response.text
    assert ProjectStore(project).coding_policy().downloads.enabled is False


def test_the_settings_page_shows_download_settings(tmp_path: Path, monkeypatch) -> None:
    app, _project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get(f"{prefix}/settings").text
    assert 'name="downloads_folder" value="docs/source/raw"' in page
    assert 'name="downloads_check_model" value="haiku"' in page


SETTINGS_TABS = {
    "general": ("Default message turn time limit", "Writable project directories",
                "Use the global instruction in this project", "Skills for chat and discussion"),
    "prompts": ('id="prompts-heading"', 'id="prompt-pass"'),
    "coding": ('id="coding-heading"', "Docker for code execution"),
    "agents": ("Create session",),
    "reset": ('id="reset-heading"',),
}


def test_each_settings_tab_is_its_own_page(tmp_path: Path) -> None:
    app, settings = project_app(tmp_path)
    project_dir = tmp_path / "tabs"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("Tabs", project_dir)
    prefix = f"/projects/{quote(project.name, safe='')}"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        pages = {tab: client.get(f"{prefix}/settings/{tab}") for tab in SETTINGS_TABS}
        root = client.get(f"{prefix}/settings").text
        unknown = client.get(f"{prefix}/settings/everything")

    for tab, markers in SETTINGS_TABS.items():
        assert pages[tab].status_code == 200
        for marker in markers:
            assert marker in pages[tab].text, (tab, marker)
        for other, other_markers in SETTINGS_TABS.items():
            if other != tab:
                assert other_markers[0] not in pages[tab].text, (tab, other)
        assert f'href="{prefix}/settings{"" if tab == "general" else "/" + tab}" aria-current="page"' in pages[tab].text
    assert root == pages["general"].text
    assert unknown.status_code == 404
    assert unknown.json()["detail"] == "Unknown settings tab"


def test_the_agents_tab_says_creating_is_open_and_editing_is_locked(tmp_path: Path) -> None:
    # User decision 2026-11-18: creating an agent is allowed during Auto.
    app, settings = project_app(tmp_path)
    project_dir = tmp_path / "agents-lines"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("Lines", project_dir)
    prefix = f"/projects/{quote(project.name, safe='')}"
    form = {"name": "Alpha", "agent": "claude", "model": "haiku", "effort": "high"}
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/sessions", data=form, follow_redirects=False)
        page = client.get(f"{prefix}/settings/agents").text

    create_line = page.index(
        "Allowed during Auto; a running Auto run keeps its participants."
    )
    locked_line = page.index("Locked while an Auto run is active.")
    assert create_line < page.index("<summary>Create session</summary>") < locked_line
    assert locked_line < page.index('class="session-card"')


def test_general_tab_orders_its_sections(tmp_path: Path) -> None:
    app, settings = project_app(tmp_path)
    project_dir = tmp_path / "order"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("Order", project_dir)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get(f"/projects/{quote(project.name, safe='')}/settings").text

    positions = [
        page.index('id="turn-timeout-heading"'),
        page.index('id="writable-roots-heading"'),
        page.index('id="global-instruction-heading"'),
        page.index('id="chat-skills-heading"'),
    ]
    assert positions == sorted(positions)


def test_each_coding_form_saves_only_its_own_fields(tmp_path, monkeypatch) -> None:
    skills = _skill_files(tmp_path / "skills")
    guide = tmp_path / "guide.md"
    guide.write_text("# Guide\n")
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        guidance = client.post(
            f"{prefix}/coding/guidance",
            data={"guidance_files": str(guide), "guidance_skills": skills[0]},
            follow_redirects=False,
        )
        network = client.post(
            f"{prefix}/coding/network", data={"network_allowlist": "example.org"},
            follow_redirects=False,
        )
        downloads = client.post(
            f"{prefix}/download-settings",
            data={"downloads_enabled": "true", "downloads_folder": "raw",
                  "downloads_approval": "automatic", "downloads_check_provider": "claude",
                  "downloads_check_model": "sonnet"},
            follow_redirects=False,
        )
        mode = client.post(
            f"{prefix}/coding/git-exclude", data={"git_exclude": "out/"}, follow_redirects=False
        )

    assert [r.status_code for r in (guidance, network, downloads, mode)] == [303] * 4
    assert {r.headers["location"] for r in (guidance, network, mode)} == {f"{prefix}/settings/coding"}
    assert downloads.headers["location"] == f"{prefix}/settings"  # moved to General (2026-11-18)
    policy = ProjectStore(project).coding_policy()
    assert policy.guidance_files == [str(guide)]
    assert policy.guidance_skills == [skills[0]]
    assert policy.network_allowlist == ["example.org"]
    assert (policy.downloads.enabled, policy.downloads.folder, policy.downloads.approval) == (
        True, "raw", "automatic",
    )
    assert policy.git_exclude == ["out/"]
    assert policy.enabled is False


def test_a_refused_coding_form_pops_up_and_keeps_the_typed_text(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(
            f"{prefix}/coding/network", data={"network_allowlist": "https://pypi.org"}
        )

    assert response.status_code == 422
    assert "<div hidden data-page-alert>Nothing was saved: " in response.text
    assert ">https://pypi.org</textarea>" in response.text
    assert 'aria-current="page">Code execution</a>' in response.text
    assert ProjectStore(project).coding_policy().network_allowlist == list(DEFAULT_NETWORK_ALLOWLIST)


@pytest.mark.parametrize(
    "path, field, value, saved",
    [
        ("/writable-roots", "writable_roots", "out", lambda s, t: s.effective_writable_roots() == ["out"]),
        ("/coding/network", "network_allowlist", "example.org",
         lambda s, t: s.coding_policy().network_allowlist == ["example.org"]),
        ("/download-settings", "downloads_folder", "other/raw",
         lambda s, t: (s.coding_policy().downloads.folder, s.coding_policy().downloads.enabled) == ("other/raw", True)),
        ("/coding/guidance", "guidance_files", "{guide}",
         lambda s, t: s.coding_policy().guidance_files == [str(t / "guide.md")]),
        ("/chat-skills", "chat_skills", "{guide}", lambda s, t: s.chat_skills() == [str(t / "guide.md")]),
        ("/coding/git-exclude", "git_exclude", "out/", lambda s, t: s.coding_policy().git_exclude == ["out/"]),
    ],
)
def test_next_turn_settings_save_while_auto_and_agents_run(
    tmp_path, monkeypatch, path, field, value, saved
) -> None:
    app, project, project_dir, prefix = coding_project(tmp_path, monkeypatch)
    (project_dir / "out").mkdir()
    (tmp_path / "guide.md").write_text("# Guide\n")
    data = {field: value.format(guide=tmp_path / "guide.md")}
    if field == "downloads_folder":
        data["downloads_enabled"] = "true"

    def active(_self) -> None:
        raise ConflictError("an Auto run is active")

    monkeypatch.setattr(ProjectStore, "require_auto_inactive", active)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        # The lifespan creates the managers, so patch them once the client is up.
        monkeypatch.setattr(type(app.state.manager), "has_active_project", lambda _self, _pid: True)
        response = client.post(f"{prefix}{path}", data=data, follow_redirects=False)

    assert response.status_code == 303
    assert saved(ProjectStore(project), tmp_path)


@pytest.mark.parametrize(
    "path, data",
    [
        ("/coding", {"enabled": "true"}),
        ("/coding/docker", {"enabled": "true"}),
    ],
)
def test_locked_settings_refuse_while_auto_runs(tmp_path, monkeypatch, path, data) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    if path == "/coding/docker":
        store.set_coding_enabled(True)  # so only the lock can refuse it
    before = store.manifest_path.read_bytes()

    def active(_self) -> None:
        raise ConflictError("an Auto run is active")

    monkeypatch.setattr(ProjectStore, "require_auto_inactive", active)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}{path}", data=data, follow_redirects=False)

    assert response.status_code == 409
    assert store.manifest_path.read_bytes() == before  # nothing written (AC 3)


def test_a_download_policy_saved_mid_run_reaches_the_next_turn(tmp_path, monkeypatch) -> None:
    from app.auto import AutoManager

    _app, project, _dir, _prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, folder="raw", approval="manual")
    store.replace_coding_policy(policy)
    manager = types.SimpleNamespace(downloads=object())
    first = AutoManager._download_policy(manager, store)
    policy.downloads = DownloadPolicy(enabled=True, folder="other", approval="automatic")
    store.replace_coding_policy(policy)
    second = AutoManager._download_policy(manager, store)

    assert (first.folder, first.approval) == ("raw", "manual")
    assert (second.folder, second.approval) == ("other", "automatic")


def test_the_lock_line_names_what_is_locked_on_each_tab(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    monkeypatch.setattr(ProjectStore, "active_auto_run_id", lambda _self: "a" * 32)
    monkeypatch.setattr(
        ProjectStore, "load_auto_run", lambda _self, _id: types.SimpleNamespace(number=7)
    )
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        coding = client.get(f"{prefix}/settings/coding").text
        prompts = client.get(f"{prefix}/settings/prompts").text
        fragment = client.get(f"{prefix}/settings-lock", params={"tab": "agents"}).text

    assert (
        "Auto run #7 is active: coding on/off and Docker are locked "
        "until it ends."
    ) in coding
    assert 'id="settings-lock" data-auto-active="true"' in coding
    assert "is active:" not in prompts
    assert "Git ignore" not in coding.split('id="settings-lock"', 1)[1].split("</", 1)[0]
    assert "Auto run #7 is active: editing and deleting agents are locked until it ends." in fragment
    assert "hx-trigger=\"every 5s [document.visibilityState === 'visible']\"" in fragment


def test_the_lock_fragment_is_inactive_without_auto(tmp_path, monkeypatch) -> None:
    app, _project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        fragment = client.get(f"{prefix}/settings-lock", params={"tab": "coding"})
        bad = client.get(f"{prefix}/settings-lock", params={"tab": "nope"})

    assert 'data-auto-active="false"' in fragment.text
    assert "is active:" not in fragment.text
    assert bad.status_code == 404


@pytest.mark.parametrize(
    "path, data, tab",
    [
        ("/prompts/pass", {"template": "Read {source_path}", "action": "save"}, "prompts"),
        ("/prompts/pass", {"action": "use_global"}, "prompts"),
        ("/turn-timeout", {"turn_timeout_seconds": "5"}, "general"),
        ("/global-instruction", {}, "general"),
        ("/writable-roots", {"writable_roots": ""}, "general"),
        ("/chat-skills", {"chat_skills": ""}, "general"),
        ("/reset", {"scope": "notes"}, "reset"),
        ("/coding/docker", {"enabled": ""}, "coding"),
    ],
)
def test_every_settings_save_returns_to_its_tab(tmp_path, monkeypatch, path, data, tab) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    ProjectStore(project).set_coding_enabled(True)  # the Docker form needs coding on
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}{path}", data=data, follow_redirects=False)

    expected = f"{prefix}/settings" if tab == "general" else f"{prefix}/settings/{tab}"
    assert response.status_code == 303
    assert response.headers["location"].split("#")[0] == expected


def test_agent_forms_on_the_settings_page_return_to_agents(tmp_path: Path) -> None:
    app, settings = project_app(tmp_path)
    project_dir = tmp_path / "agents"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("Agents", project_dir)
    prefix = f"/projects/{quote(project.name, safe='')}"
    form = {"name": "Alpha", "agent": "claude", "model": "sonnet", "effort": "high"}
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        created = client.post(f"{prefix}/sessions", data={**form, "return_to": "settings"},
                              follow_redirects=False)
        plain = client.post(f"{prefix}/sessions", data={**form, "name": "Beta"},
                            follow_redirects=False)
        other = client.post(f"{prefix}/sessions", data={**form, "name": "Gamma", "return_to": "https://evil.example"},
                            follow_redirects=False)
        session_id = ProjectStore(project).list_sessions()[0].id
        edited = client.post(f"{prefix}/sessions/{session_id}/edit",
                             data={"model": "opus", "return_to": "settings"}, follow_redirects=False)
        deleted = client.post(f"{prefix}/sessions/{session_id}/delete",
                              data={"return_to": "settings"}, follow_redirects=False)

    assert created.headers["location"] == f"{prefix}/settings/agents"
    assert edited.headers["location"] == f"{prefix}/settings/agents"
    assert deleted.headers["location"] == f"{prefix}/settings/agents"
    assert plain.headers["location"].startswith(f"{prefix}/chat?agent=")
    assert other.headers["location"].startswith(f"{prefix}/chat?agent=")


@pytest.mark.parametrize(
    "path, data",
    [
        ("/coding/git-exclude", {"git_exclude": "out/"}),
        ("/download-settings", {"downloads_folder": "raw", "downloads_enabled": "true"}),
        ("/coding", {"enabled": "true"}),
    ],
)
def test_the_exclude_refresh_runs_under_the_project_lock(tmp_path, monkeypatch, path, data) -> None:
    # Build commits read .git/info/exclude under the same lock, and these saves
    # are allowed during Auto, so the refresh must not run after the lock is released.
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    ProjectStore(project).set_coding_enabled(True)
    held: list[bool] = []

    async def record(root, patterns=None, trailing=(), *, env_dir="envs"):
        held.append(app.state.locks.project_lock(project.id).locked())
        return []

    monkeypatch.setattr("app.routes.projects.ensure_local_excludes", record)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}{path}", data=data, follow_redirects=False)

    assert response.status_code == 303
    assert held == [True]


@pytest.mark.parametrize(
    "path, data, tab, kept, sentence",
    [
        ("/prompts/pass", {"template": "No placeholder <here>", "action": "save"}, "Prompts",
         ">No placeholder &lt;here&gt;</textarea>", "must contain {source_path} exactly once"),
        ("/prompts/pass", {"template": "", "action": "save"}, "Prompts", "</textarea>", "Pass prompt must not be empty"),
        ("/turn-timeout", {"turn_timeout_seconds": "0"}, "General", 'value="0"', "Project turn time limit must be"),
        ("/turn-timeout", {"turn_timeout_seconds": "seven"}, "General", 'value="seven"', "Project turn time limit must be"),
        # Over Python's int-parsing digit limit: still the normal refusal, never a 500.
        ("/turn-timeout", {"turn_timeout_seconds": "9" * 5000}, "General", 'value="999', "Project turn time limit must be"),
    ],
)
def test_a_refused_prompt_or_time_limit_save_pops_up_on_its_tab(
    tmp_path, monkeypatch, path, data, tab, kept, sentence
) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    store.set_prompt_override("pass", "Keep {source_path}")
    before = store.manifest_path.read_bytes()
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}{path}", data=data)

    assert response.status_code == 422
    alert = response.text.split("<div hidden data-page-alert>Nothing was saved: ", 1)[1].split("</div>", 1)[0]
    assert alert[:1].isupper() and sentence.split("{")[0] in alert, alert
    assert f'aria-current="page">{tab}</a>' in response.text
    assert kept in response.text
    assert store.manifest_path.read_bytes() == before

def _agents_refusal(response, status: int) -> str:
    assert response.status_code == status, response.text[:300]
    assert 'aria-current="page">Agents</a>' in response.text
    alert = response.text.split("<div hidden data-page-alert>Nothing was saved: ", 1)[1].split("</div>", 1)[0]
    assert alert[:1].isupper(), alert
    return alert


def test_refused_agent_forms_on_the_agents_tab_pop_up_and_keep_the_input(tmp_path, monkeypatch) -> None:
    app, settings = project_app(tmp_path)
    project_dir = tmp_path / "agents"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("Agents", project_dir)
    store = ProjectStore(project)
    prefix = f"/projects/{quote(project.name, safe='')}"
    form = {"agent": "claude", "model": "sonnet", "effort": "high", "return_to": "settings"}
    (project_dir / "src").mkdir()
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(
            f"{prefix}/sessions",
            data={**form, "name": "Alpha", "writable_roots": "src", "role_instructions": "Old role"},
            follow_redirects=False,
        )
        alpha = store.list_sessions()[0].id
        # Emptied boxes reach FastAPI as None; the page must still show them empty.
        emptied_edit = client.post(
            f"{prefix}/sessions/{alpha}/edit",
            data={"model": "m" * 201, "role_instructions": "", "writable_roots": "", "return_to": "settings"},
        )
        bad_name = client.post(
            f"{prefix}/sessions",
            data={**form, "name": "bad/name", "model": "my-model", "role_instructions": "Typed role"},
        )
        bad_edit = client.post(
            f"{prefix}/sessions/{alpha}/edit",
            data={"model": "m" * 201, "role_instructions": "Edited role", "return_to": "settings"},
        )
        chat_page = client.post(f"{prefix}/sessions", data={**form, "name": "bad/name", "return_to": ""})

        def active(_self) -> None:
            raise ConflictError("an Auto run is active")

        monkeypatch.setattr(ProjectStore, "require_auto_inactive", active)
        # Creating is allowed during Auto (user decision 2026-11-18).
        allowed_create = client.post(
            f"{prefix}/sessions", data={**form, "name": "Beta"}, follow_redirects=False
        )
        locked_delete = client.post(f"{prefix}/sessions/{alpha}/delete", data={"return_to": "settings"})

    _agents_refusal(bad_name, 422)
    assert 'name="name" maxlength="200" value="bad/name"' in bad_name.text
    assert 'name="model" maxlength="200" value="my-model"' in bad_name.text
    assert ">Typed role</textarea>" in bad_name.text
    assert _agents_refusal(bad_edit, 422).startswith("Model")
    assert ">Edited role</textarea>" in bad_edit.text
    _agents_refusal(emptied_edit, 422)
    assert f'id="session-writable-roots-{alpha}" name="writable_roots" maxlength="65536"></textarea>' in emptied_edit.text
    assert 'name="role_instructions" maxlength="20000"></textarea>' in emptied_edit.text.split(f'/sessions/{alpha}/edit', 1)[1]
    assert store.load_session(alpha).writable_roots == ["src"]
    assert allowed_create.status_code == 303
    assert "Auto run is active" in _agents_refusal(locked_delete, 409)
    # Without return_to (the chat page) the answer is unchanged.
    assert chat_page.status_code == 422 and "detail" in chat_page.json()
    assert sorted(s.name for s in store.list_sessions()) == ["Alpha", "Beta"]
    assert store.load_session(alpha).model == "sonnet"


def test_a_refused_permanent_name_pops_up_on_the_agents_tab(tmp_path, monkeypatch) -> None:
    app, settings = project_app(tmp_path)
    project_dir = tmp_path / "named"
    project_dir.mkdir()
    project = RegistryStore(settings.home).register("Named", project_dir)
    prefix = f"/projects/{quote(project.name, safe='')}"

    def active(_self) -> None:
        raise ConflictError("an Auto run is active")

    monkeypatch.setattr(ProjectStore, "require_auto_inactive", active)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(
            f"{prefix}/sessions/{'a' * 32}/permanent-name",
            data={"name": "Kept name", "return_to": "settings"},
        )

    assert "Auto run is active" in _agents_refusal(response, 409)


def test_a_coding_form_without_a_text_field_keeps_its_saved_value(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    policy = store.coding_policy()
    policy.network_allowlist = ["example.org"]
    policy.downloads = DownloadPolicy(
        enabled=True, folder="raw", approval="automatic", model_check=True,
        check_provider="codex", check_model="gpt-5.5-mini",
    )
    store.replace_coding_policy(policy)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        network = client.post(f"{prefix}/coding/network", data={}, follow_redirects=False)
        downloads = client.post(
            f"{prefix}/download-settings", data={"downloads_folder": "other"}, follow_redirects=False
        )
        emptied = client.post(
            f"{prefix}/coding/network", data={"network_allowlist": ""}, follow_redirects=False
        )

    assert [r.status_code for r in (network, downloads, emptied)] == [303] * 3
    saved = store.coding_policy()
    assert saved.network_allowlist == []  # an emptied box is sent, and means no network
    kept = saved.downloads
    assert (kept.folder, kept.approval, kept.check_provider, kept.check_model) == (
        "other", "automatic", "codex", "gpt-5.5-mini",
    )
    # Checkboxes are read as sent: an unticked box sends nothing.
    assert (kept.enabled, kept.model_check) == (False, False)


def test_a_network_form_without_its_field_keeps_the_allowlist(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    store.set_network_allowlist(["example.org"])
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/coding/network", data={}, follow_redirects=False)

    assert response.status_code == 303
    assert store.coding_policy().network_allowlist == ["example.org"]


def test_a_refused_downloads_save_keeps_every_field(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/download-settings", data={
            "downloads_enabled": "true", "downloads_folder": "../out", "downloads_approval": "automatic",
            "downloads_model_check": "true", "downloads_check_provider": "codex",
            "downloads_check_model": "typed-model",
        })

    page = response.text
    assert response.status_code == 422
    assert 'name="downloads_enabled" value="true" checked' in page
    assert 'name="downloads_model_check" value="true" checked' in page
    assert '<option value="automatic" selected>' in page
    assert '<option value="codex" selected>' in page
    assert 'name="downloads_check_model" value="typed-model"' in page
    assert 'name="downloads_folder" value="../out"' in page
    assert ProjectStore(project).coding_policy().downloads.enabled is False


@pytest.mark.parametrize("auto_active", [False, True])
def test_every_docker_action_button_locks_live_with_auto(tmp_path, monkeypatch, auto_active) -> None:
    def buttons(page: str) -> dict[str, str]:
        found = {}
        for label in ("Retry Docker", "Use local Docker (not isolated)", "Switch to a Lima VM", "Delete Docker VM"):
            match = re.search(rf"<button[^>]*>{re.escape(label)}</button>", page)
            if match:
                found[label] = match.group(0)
        return found

    if auto_active:
        monkeypatch.setattr(ProjectStore, "active_auto_run_id", lambda _self: "a" * 32)
        monkeypatch.setattr(
            ProjectStore, "load_auto_run", lambda _self, _id: types.SimpleNamespace(number=3)
        )
    controller = FakeDockerController()
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    store = ProjectStore(project)
    store.set_coding_enabled(True)
    pages = []
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        store.set_coding_docker(DockerPolicy(
            enabled=True, backend="lima", status="error", error="boom", lima_instance="delibra-0123456789",
        ))
        controller.lima_available = False
        pages.append(client.get(f"{prefix}/settings/coding").text)
        store.set_coding_docker(DockerPolicy(
            enabled=True, backend="local", status="ready", local_endpoint="/var/run/docker.sock",
            local_acknowledged_at="t", docker_version="29.0.0", updated_at="t",
        ))
        controller.lima_available = True
        pages.append(client.get(f"{prefix}/settings/coding").text)

    found = {**buttons(pages[0]), **buttons(pages[1])}
    assert sorted(found) == sorted(
        ["Retry Docker", "Use local Docker (not isolated)", "Switch to a Lima VM", "Delete Docker VM"]
    )
    for label, button in found.items():
        assert "data-disable-during-auto" in button, label
        assert ("disabled" in button.replace("data-disable-during-auto", "")) is auto_active, label
        assert ('data-auto-disabled="true"' in button) is auto_active, label


def test_the_coding_tab_orders_its_sections(tmp_path, monkeypatch) -> None:
    # User decision 2026-11-18: mode and its environment, Docker, guidance and
    # skills, Git ignore list, network access (downloads moved to General).
    app, _project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get(f"{prefix}/settings/coding").text

    markers = [
        'id="coding-mode-heading"', 'class="coding-env-status"', 'id="docker-heading"',
        'id="coding-guidance-heading"', 'id="coding-git-exclude-heading"', 'id="coding-network-heading"',
    ]
    positions = [page.index(marker) for marker in markers]
    assert positions == sorted(positions), list(zip(markers, positions))
    assert "downloads_folder" not in page
    mode_form_end = page.index("</form>", positions[0])
    # The environment line sits right under the coding mode form.
    assert page[mode_form_end + len("</form>"):positions[1]].strip().startswith("<p")


def test_project_writable_roots_save_from_this_machine_only(tmp_path, monkeypatch) -> None:
    app, project, project_dir, prefix = coding_project(tmp_path, monkeypatch)
    (project_dir / "out").mkdir()
    store = ProjectStore(project)
    before = store.manifest_path.read_bytes()
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        refused = client.post(f"{prefix}/writable-roots", data={"writable_roots": "out"},
                              follow_redirects=False)
        lan_page = client.get(f"{prefix}/settings").text
    assert refused.status_code == 403
    assert store.manifest_path.read_bytes() == before

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post(f"{prefix}/writable-roots", data={"writable_roots": "out"},
                            follow_redirects=False)
        local_page = client.get(f"{prefix}/settings").text
    assert saved.status_code == 303
    assert store.effective_writable_roots() == ["out"]

    def section(page: str) -> str:
        return page.split('id="writable-roots-heading"', 1)[1].split("</section>", 1)[0]

    # A LAN viewer sees the list, why it cannot change it, and no live controls.
    assert "Only this machine can change this list." in section(lan_page)
    assert 'data-picker-target="project-writable-roots"' not in section(lan_page)
    assert re.search(r'<textarea id="project-writable-roots"[^>]*readonly', section(lan_page))
    assert '<button type="submit" disabled>Save writable roots</button>' in section(lan_page)
    assert "Only this machine can change this list." not in section(local_page)
    assert '<button type="submit">Save writable roots</button>' in section(local_page)


def _agent_roots_app(tmp_path: Path):
    app, settings = project_app(tmp_path)
    project_dir = tmp_path / "roots"
    (project_dir / "src").mkdir(parents=True)
    (project_dir / "out").mkdir()
    project = RegistryStore(settings.home).register("Roots", project_dir)
    return app, project, ProjectStore(project), f"/projects/{quote(project.name, safe='')}"


def test_agent_writable_roots_change_from_this_machine_only(tmp_path) -> None:
    app, project, store, prefix = _agent_roots_app(tmp_path)
    form = {"agent": "claude", "model": "sonnet", "effort": "high"}
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        local_create = client.post(
            f"{prefix}/sessions", data={**form, "name": "Alpha", "writable_roots": "src"},
            follow_redirects=False,
        )
    alpha = store.list_sessions()[0]
    before = store.load_session(alpha.id)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        lan_create_roots = client.post(
            f"{prefix}/sessions", data={**form, "name": "Beta", "writable_roots": "out"},
            follow_redirects=False,
        )
        lan_create_tick = client.post(
            f"{prefix}/sessions",
            data={**form, "name": "Gamma", "create_missing_writable_roots": "true", "return_to": "settings"},
            follow_redirects=False,
        )
        lan_edit_roots = client.post(
            f"{prefix}/sessions/{alpha.id}/edit",
            data={"model": "opus", "writable_roots": "out"}, follow_redirects=False,
        )
        lan_edit_emptied = client.post(
            f"{prefix}/sessions/{alpha.id}/edit",
            data={"model": "opus", "writable_roots": ""}, follow_redirects=False,
        )
        lan_edit_tick = client.post(
            f"{prefix}/sessions/{alpha.id}/edit",
            data={"model": "opus", "writable_roots": "src", "create_missing_writable_roots": "true"},
            follow_redirects=False,
        )
        after_refusals = store.load_session(alpha.id)
        lan_edit_same = client.post(
            f"{prefix}/sessions/{alpha.id}/edit",
            data={"model": "opus", "role_instructions": "New role", "writable_roots": " src \n"},
            follow_redirects=False,
        )
        lan_edit_without = client.post(
            f"{prefix}/sessions/{alpha.id}/edit", data={"effort": "low"}, follow_redirects=False,
        )
        lan_create_plain = client.post(
            f"{prefix}/sessions", data={**form, "name": "Delta", "writable_roots": ""},
            follow_redirects=False,
        )

    assert local_create.status_code == 303 and alpha.writable_roots == ["src"]
    refused = (lan_create_roots, lan_create_tick, lan_edit_roots, lan_edit_emptied, lan_edit_tick)
    assert [r.status_code for r in refused] == [403] * 5
    assert lan_create_roots.json()["detail"] == "Only this machine can change an agent's writable roots"
    assert after_refusals == before  # nothing written
    assert [r.status_code for r in (lan_edit_same, lan_edit_without, lan_create_plain)] == [303] * 3
    saved = store.load_session(alpha.id)
    assert (saved.model, saved.role_instructions, saved.effort) == ("opus", "New role", "low")
    assert saved.writable_roots == ["src"] and saved.create_missing_writable_roots is False
    assert sorted(s.name for s in store.list_sessions()) == ["Alpha", "Delta"]


def test_a_lan_edit_keeps_the_agent_create_missing_tick(tmp_path) -> None:
    app, project, store, prefix = _agent_roots_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/sessions", data={
            "name": "Alpha", "agent": "claude", "model": "sonnet", "effort": "high",
            "writable_roots": "src", "create_missing_writable_roots": "true",
        }, follow_redirects=False)
    alpha = store.list_sessions()[0].id
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        # The LAN form has no checkbox, so the tick is absent but must not be cleared.
        saved = client.post(
            f"{prefix}/sessions/{alpha}/edit", data={"model": "opus", "writable_roots": "src"},
            follow_redirects=False,
        )
    assert saved.status_code == 303
    config = store.load_session(alpha)
    assert (config.model, config.create_missing_writable_roots) == ("opus", True)


def test_network_viewers_see_agent_roots_read_only(tmp_path) -> None:
    app, project, store, prefix = _agent_roots_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/sessions", data={
            "name": "Alpha", "agent": "claude", "model": "sonnet", "effort": "high", "writable_roots": "src",
        }, follow_redirects=False)
        local_pages = [client.get(f"{prefix}/settings/agents").text, client.get(f"{prefix}/chat").text]
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        lan_pages = [client.get(f"{prefix}/settings/agents").text, client.get(f"{prefix}/chat").text]

    hint = "Only this machine can change this list."
    for page in lan_pages:
        assert page.count(hint) == 2  # the create form and the agent's card
        assert 'name="create_missing_writable_roots"' not in page
        roots = re.findall(r'<textarea[^>]*name="writable_roots"[^>]*>', page)
        assert len(roots) == 2 and all("readonly" in tag for tag in roots), roots
        assert 'data-picker-target="new-session-writable-roots"' not in page
        assert 'data-picker-target="session-writable-roots-' not in page
    for page in local_pages:
        assert hint not in page
        assert page.count('name="create_missing_writable_roots"') == 2
        assert all("readonly" not in tag for tag in re.findall(r'<textarea[^>]*name="writable_roots"[^>]*>', page))
    assert 'data-picker-target="new-session-writable-roots"' in local_pages[0]


def test_a_lan_agents_tab_roots_refusal_pops_up_and_keeps_the_input(tmp_path) -> None:
    app, project, store, prefix = _agent_roots_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/sessions", data={
            "name": "Alpha", "agent": "claude", "model": "sonnet", "effort": "high", "writable_roots": "src",
        }, follow_redirects=False)
    alpha = store.list_sessions()[0].id
    before = store.load_session(alpha)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        # A stale tab still shows "out" after the roots changed here to "src".
        stale_edit = client.post(
            f"{prefix}/sessions/{alpha}/edit",
            data={"model": "typed-model", "writable_roots": "out", "return_to": "settings"},
        )
        create = client.post(f"{prefix}/sessions", data={
            "name": "Beta", "agent": "claude", "model": "sonnet", "effort": "high",
            "writable_roots": "out", "return_to": "settings",
        })
        chat_page = client.post(
            f"{prefix}/sessions/{alpha}/edit", data={"model": "x", "writable_roots": "out"}
        )
        unchanged = store.load_session(alpha)
        # The re-rendered (read-only) box shows the saved roots, so resending the
        # page as it now stands saves the typed model.
        shown_roots = re.search(
            rf'id="session-writable-roots-{alpha}"[^>]*>([^<]*)</textarea>', stale_edit.text
        ).group(1)
        retry = client.post(
            f"{prefix}/sessions/{alpha}/edit",
            data={"model": "typed-model", "writable_roots": shown_roots, "return_to": "settings"},
            follow_redirects=False,
        )

    assert shown_roots == "src"
    assert re.search(r'id="new-session-writable-roots"[^>]*></textarea>', create.text)
    assert retry.status_code == 303
    assert store.load_session(alpha).model == "typed-model"
    for response in (stale_edit, create):
        assert response.status_code == 403
        assert "<div hidden data-page-alert>Nothing was saved: Only this machine can change an agent&#39;s writable roots</div>" in response.text
        assert 'aria-current="page">Agents</a>' in response.text
    assert 'value="typed-model"' in stale_edit.text
    assert 'value="Beta"' in create.text
    assert chat_page.status_code == 403
    assert chat_page.json()["detail"] == "Only this machine can change an agent's writable roots"
    assert unchanged == before
    assert [s.name for s in store.list_sessions()] == ["Alpha"]


def test_download_settings_live_on_general_and_save_there(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        general = client.get(f"{prefix}/settings").text
        coding = client.get(f"{prefix}/settings/coding").text
        saved = client.post(f"{prefix}/download-settings", data={
            "downloads_folder": "raw", "downloads_enabled": "true", "downloads_approval": "manual",
            "downloads_check_provider": "claude", "downloads_check_model": "sonnet",
        }, follow_redirects=False)
        old = client.post(f"{prefix}/coding/downloads", data={"downloads_folder": "raw"})

    assert 'id="downloads-heading"' in general
    assert 'name="downloads_convert"' in general
    assert 'name="downloads_folder"' not in coding
    assert (saved.status_code, saved.headers["location"]) == (303, f"{prefix}/settings")
    policy = ProjectStore(project).coding_policy().downloads
    # Conversion has its own form: the Downloads form leaves it as saved (on by default).
    assert (policy.enabled, policy.folder, policy.convert, policy.check_model) == (True, "raw", True, "sonnet")
    assert old.status_code in (404, 405)


def test_the_conversion_form_changes_only_conversion(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, folder="raw", approval="automatic", model_check=True)
    store.replace_coding_policy(policy)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        off = client.post(f"{prefix}/conversion-settings", data={}, follow_redirects=False)
        saved_off = store.coding_policy().downloads
        on = client.post(f"{prefix}/conversion-settings", data={"downloads_convert": "true"},
                         follow_redirects=False)
    assert (off.status_code, off.headers["location"]) == (303, f"{prefix}/settings")
    assert saved_off == DownloadPolicy(enabled=True, folder="raw", approval="automatic", model_check=True,
                                       convert=False)
    assert on.status_code == 303 and store.coding_policy().downloads.convert is True


def test_the_download_form_keeps_a_switched_off_conversion(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(convert=False)
    store.replace_coding_policy(policy)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/download-settings", data={
            "downloads_folder": "raw", "downloads_enabled": "true",
        }, follow_redirects=False)
    downloads = store.coding_policy().downloads
    assert (downloads.enabled, downloads.convert) == (True, False)


def test_conversion_settings_save_from_this_machine_only(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        response = client.post(f"{prefix}/conversion-settings", data={})
    assert response.status_code == 403
    assert ProjectStore(project).coding_policy().downloads.convert is True


def test_a_refused_download_save_stays_on_general_with_the_alert(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/download-settings", data={
            "downloads_enabled": "true", "downloads_folder": "../out", "downloads_convert": "true",
        })
    assert response.status_code == 422
    assert "<div hidden data-page-alert>Nothing was saved: Download folder" in response.text
    assert 'name="downloads_folder" value="../out"' in response.text
    assert 'id="downloads-heading"' in response.text and 'id="turn-timeout-heading"' in response.text
    assert ProjectStore(project).coding_policy().downloads.enabled is False


def test_download_settings_save_from_this_machine_only(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        response = client.post(f"{prefix}/download-settings", data={
            "downloads_enabled": "true", "downloads_folder": "raw",
        })
    assert response.status_code == 403
    assert ProjectStore(project).coding_policy().downloads.enabled is False


def test_general_shows_a_one_line_models_status_linking_to_settings(tmp_path, monkeypatch) -> None:
    app, _project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        general = client.get(f"{prefix}/settings").text
        old = client.post(f"{prefix}/converter-models", follow_redirects=False)
    section = general[general.index('id="downloads-heading"'):]
    assert 'name="downloads_convert"' in section
    assert 'Converter models: Not downloaded · <a href="/settings/converter">Settings → Converter</a>' in section
    assert "Download models" not in section
    assert old.status_code in (404, 405)


def test_lan_clients_get_no_link_to_the_converter_tab(tmp_path, monkeypatch) -> None:
    app, _project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        general = client.get(f"{prefix}/settings").text
    assert "Converter models: Not downloaded" in general
    assert 'href="/settings/converter"' not in general


@MAC
def test_saving_the_conversion_form_keeps_the_exclude_file_in_step(tmp_path, monkeypatch) -> None:
    app, project, project_dir, prefix = coding_project(tmp_path, monkeypatch)
    subprocess.run(["git", "init", "-q", "-b", "main", str(project_dir)], check=True)
    exclude = project_dir / ".git" / "info" / "exclude"
    store = ProjectStore(project)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/coding", data={"enabled": "true"}, follow_redirects=False)
        wait_env(project, "ready")
        client.post(f"{prefix}/conversion-settings", data={}, follow_redirects=False)
        off = exclude.read_text()
        client.post(f"{prefix}/conversion-settings", data={"downloads_convert": "true"}, follow_redirects=False)
        on = exclude.read_text()
    folder = store.coding_policy().downloads.folder
    assert f"/{folder}/converted/\n" not in off
    assert f"/{folder}/converted/\n" in on


def test_project_code_roots_follow_the_global_list_until_saved_and_reset(tmp_path, monkeypatch) -> None:
    from app.code_execution import BUILT_IN_DEFAULT_ROOTS

    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    built_in = "\n".join(sorted(BUILT_IN_DEFAULT_ROOTS))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get(f"{prefix}/settings/coding").text
        same = client.post(f"{prefix}/code-roots", data={"code_roots": built_in}, follow_redirects=False)
        after_same = ProjectStore(project).code_roots_override()
        listed = client.post(f"{prefix}/code-roots", data={"code_roots": "figures\ndata"}, follow_redirects=False)
        stored = ProjectStore(project).code_roots_override()
        own_page = client.get(f"{prefix}/settings/coding").text
        refused = client.post(f"{prefix}/code-roots", data={"code_roots": "CLAUDE.md"})
        kept = ProjectStore(project).code_roots_override()
        reset = client.post(f"{prefix}/code-roots", data={"action": "reset", "code_roots": "ignored"},
                            follow_redirects=False)

    # The box shows the effective list: the global one while the project follows it.
    assert f">{built_in}</textarea>" in page and "Following the global list" in page
    # Saving the global list unchanged keeps following it (later global edits apply).
    assert same.status_code == 303 and after_same is None
    assert listed.status_code == 303 and stored == ["data", "figures"]
    assert ">data\nfigures</textarea>" in own_page and "This project's own list" in own_page
    assert refused.status_code == 422
    assert "needs an agent request; it cannot be a default root" in refused.text
    assert ">CLAUDE.md</textarea>" in refused.text
    assert kept == stored
    assert reset.status_code == 303
    assert ProjectStore(project).code_roots_override() is None


def test_a_network_client_cannot_change_project_code_roots(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        refused = client.post(f"{prefix}/code-roots", data={"code_roots": "figures"})

    assert refused.status_code == 403
    assert ProjectStore(project).code_roots_override() is None


# --- Environment folder (UI review 2026-11-24, A13) --------------------------


@MAC
def test_enabling_with_an_environment_folder_creates_it_there(tmp_path, monkeypatch) -> None:
    app, project, project_dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post(f"{prefix}/coding", data={
            "enabled": "true", "env_tool": "venv", "env_folder": " pyenv/py312 ",
        }, follow_redirects=False)
        state = wait_env(project, "ready")
        page = client.get(f"{prefix}/settings/coding").text

    assert saved.status_code == 303
    assert (state.dir, state.tool) == ("pyenv/py312", "venv")
    assert (project_dir / "pyenv" / "py312" / "bin" / "python").exists()
    assert 'name="env_folder" value="pyenv/py312"' in page


@pytest.mark.parametrize("folder", [".github/env", "../outside", "/abs/env", ".delibra/env", "docs/source/raw/env"])
def test_a_refused_environment_folder_pops_up_and_keeps_the_input(tmp_path, monkeypatch, folder) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post(f"{prefix}/coding", data={"enabled": "true", "env_folder": folder})

    assert refused.status_code == 422
    assert "<div hidden data-page-alert>Nothing was saved: " in refused.text
    assert f'name="env_folder" value="{folder}"' in refused.text
    assert 'name="enabled" value="true" checked' in refused.text  # the tick is kept too
    policy = ProjectStore(project).coding_policy()
    assert policy.enabled is False and policy.env.status == "absent"


@MAC
def test_editing_the_environment_folder_prepares_it_and_clearing_detects_again(tmp_path, monkeypatch) -> None:
    app, project, project_dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    store.set_coding_enabled(True)
    store.set_coding_env(CodingEnvState(status="ready", tool="venv", dir=".venv", updated_at="t0"))
    write = project_dir / "envs" / "bin" / "python"
    write.parent.mkdir(parents=True)
    write.write_text("#!/bin/sh\necho Python 3.12.6\n")
    write.chmod(0o755)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        moved = client.post(f"{prefix}/coding/env", data={"env_folder": "tools/py", "env_tool": "venv"},
                            follow_redirects=False)
        state = wait_env(project, "ready")
        cleared = client.post(f"{prefix}/coding/env", data={"env_folder": "", "env_tool": "auto"},
                              follow_redirects=False)
        for _ in range(100):
            detected = ProjectStore(project).coding_policy().env
            if detected.status == "ready" and detected.dir != "tools/py":
                break
            time.sleep(0.05)

    assert moved.status_code == cleared.status_code == 303
    assert (state.dir, state.tool) == ("tools/py", "venv")
    assert (detected.dir, detected.tool, detected.python) == ("envs", "existing", "3.12.6")


def test_a_download_folder_inside_the_environment_folder_is_refused(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    store.set_coding_env(CodingEnvState(status="ready", tool="venv", dir="pyenv/py312"))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post(f"{prefix}/download-settings", data={
            "downloads_enabled": "true", "downloads_folder": "pyenv/py312/raw",
        })

    assert refused.status_code == 422
    assert "must not overlap" in refused.text
    assert ProjectStore(project).coding_policy().downloads.folder != "pyenv/py312/raw"


def test_env_preparation_never_grants_delibras_home_or_other_projects(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    seen: dict = {}

    async def fake_prepare(root, *, environ, tool, folder, forbidden_reads, previous_dir):
        seen["forbidden"] = list(forbidden_reads)
        return CodingEnvState(status="ready", tool="existing", dir=".venv", updated_at="t1")

    monkeypatch.setattr("app.routes.projects.prepare_env", fake_prepare)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        RegistryStore(app.state.settings.home).register("Other", other_dir)
        client.post(f"{prefix}/coding", data={"enabled": "true"}, follow_redirects=False)
        wait_env(project, "ready")
        home = app.state.settings.home

    assert home in seen["forbidden"] and other_dir.resolve() in seen["forbidden"]
    assert ProjectStore(project).project_path not in seen["forbidden"]


# --- Review round 1 (2026-11-25) ---------------------------------------------


def test_an_invalid_global_roots_list_pops_up_on_the_project_roots_form(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    home = app.state.settings.home
    (home / "config.json").write_text(json.dumps({"code_execution_roots": [".env"]}))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post(f"{prefix}/code-roots", data={"code_roots": "figures"})

    assert refused.status_code == 422  # R1-U4: the pop-up, not a bare JSON error
    assert "<div hidden data-page-alert>Nothing was saved: " in refused.text
    assert ">figures</textarea>" in refused.text


def test_a_refused_switch_save_keeps_the_recorded_environment_folder(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    store.set_coding_enabled(True)
    store.set_coding_env(CodingEnvState(status="ready", tool="venv", dir="pyenv/py312"))

    def active(_self) -> None:
        raise ConflictError("an Auto run is active")

    monkeypatch.setattr(ProjectStore, "require_auto_inactive", active)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post(f"{prefix}/coding", data={"enabled": "true"})

    assert refused.status_code == 409
    assert 'name="env_folder" value="pyenv/py312"' in refused.text  # R1-U3


def test_a_refused_environment_form_keeps_the_folder_and_tool(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    store.set_coding_enabled(True)
    store.set_coding_env(CodingEnvState(status="ready", tool="venv", dir=".venv"))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post(f"{prefix}/coding/env", data={"env_folder": ".claude/env", "env_tool": "uv"})
        bad_tool = client.post(f"{prefix}/coding/env", data={"env_folder": "", "env_tool": "pip"})

    assert refused.status_code == 422  # R1-U6
    assert 'name="env_folder" value=".claude/env"' in refused.text
    assert '<option value="uv" selected>' in refused.text
    assert "choose conda, uv or venv" in bad_tool.text


def test_interrupted_creation_keeps_the_folder_it_was_preparing(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    store.set_coding_enabled(True)
    store.set_coding_env(CodingEnvState(status="creating", updated_at="t0", dir="pyenv/py312"))
    with TestClient(app, base_url="http://localhost", client=LOCAL):
        state = ProjectStore(project).coding_policy().env

    assert (state.status, state.dir) == ("error", "pyenv/py312")  # R1-C3


# --- Ubuntu U1: every platform-bound entry point refuses where the OS cannot run it ---


def on_system(monkeypatch, system: str) -> None:
    monkeypatch.setattr("app.platform_support.current_system", lambda: system)
    converter_not_qualified(monkeypatch)  # "linux" here means a Linux without the converter


def copied_code_project(tmp_path, monkeypatch, controller=None, *, docker: DockerPolicy | None = None):
    """A project as copied from macOS: switch on, environment in `error` (retryable)."""

    app, project, project_dir, prefix = coding_project(tmp_path, monkeypatch, docker_controller=controller)
    store = ProjectStore(project)
    store.set_coding_enabled(True)
    store.set_coding_env(CodingEnvState(status="error", tool="venv", dir=".venv", error="x"))
    if docker is not None:
        store.set_coding_docker(docker)
    return app, project, prefix, store


NOT_ON_LINUX = "is not available on Linux yet"


def test_on_linux_enabling_code_execution_is_refused_with_the_pop_up(tmp_path, monkeypatch) -> None:
    on_system(monkeypatch, "linux")
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post(f"{prefix}/coding", data={"enabled": "true", "env_folder": "pyenv"})
        tasks = dict(app.state.coding_env_tasks)
        disabled = client.post(f"{prefix}/coding", data={}, follow_redirects=False)
    policy = ProjectStore(project).coding_policy()
    assert refused.status_code == 422 and "Code execution is not available on Linux yet" in refused.text
    assert 'name="env_folder"' not in refused.text  # Task 4: no switch form to refill on Linux
    assert (policy.enabled, policy.env.status, tasks) == (False, "absent", {})
    assert disabled.status_code == 303  # switching off stays possible


@pytest.mark.parametrize("route", ["/coding/env", "/coding/env/retry"])
def test_on_linux_preparing_the_environment_is_refused(tmp_path, monkeypatch, route) -> None:
    on_system(monkeypatch, "linux")
    app, _project, prefix, store = copied_code_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post(f"{prefix}{route}", data={"env_folder": ""})
        tasks = dict(app.state.coding_env_tasks)
    assert refused.status_code == 422 and "Code execution is not available on Linux yet" in refused.text
    assert (store.coding_policy().env.status, tasks) == ("error", {})


def test_on_macos_preparing_the_environment_is_not_refused_by_the_platform(tmp_path, monkeypatch) -> None:
    on_system(monkeypatch, "darwin")
    app, _project, prefix, store = copied_code_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/coding/env/retry", data={"env_folder": ""}, follow_redirects=False)
    assert response.status_code == 303 and store.coding_policy().env.status in ("creating", "ready", "error")


DOCKER_ROUTES = [
    ("/coding/docker", {"enabled": "true"}, DockerPolicy()),
    ("/coding/docker/retry", {}, DockerPolicy(enabled=True, status="error", error="x")),
    ("/coding/docker/lima", {}, DockerPolicy(
        enabled=True, backend="local", status="ready", local_endpoint="/Users/me/.docker/run/docker.sock",
        local_acknowledged_at="t", docker_version="29.0.0")),
    ("/coding/docker/local", {"acknowledge": "true"}, DockerPolicy(enabled=True, status="error", error="x")),
]


@pytest.mark.parametrize("route, data, docker", DOCKER_ROUTES)
def test_on_linux_enabling_or_preparing_docker_is_refused(tmp_path, monkeypatch, route, data, docker) -> None:
    on_system(monkeypatch, "linux")
    controller = FakeDockerController()
    adopted: list[bool] = []
    controller.on_adopt = lambda: adopted.append(True)
    app, _project, prefix, store = copied_code_project(tmp_path, monkeypatch, controller, docker=docker)
    before = store.coding_policy().docker.to_dict()
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post(f"{prefix}{route}", data=data)
        tasks = dict(app.state.coding_docker_tasks)
    assert refused.status_code == 422 and "Docker is not available on Linux yet" in refused.text
    assert store.coding_policy().docker.to_dict() == before
    assert (tasks, controller.prepared, adopted) == ({}, [], [])


@pytest.mark.parametrize("route, data, docker", DOCKER_ROUTES)
def test_on_macos_docker_routes_are_not_refused_by_the_platform(tmp_path, monkeypatch, route, data, docker) -> None:
    on_system(monkeypatch, "darwin")
    controller = FakeDockerController()
    controller.lima_available = route != "/coding/docker/local"
    app, _project, prefix, _store = copied_code_project(tmp_path, monkeypatch, controller, docker=docker)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}{route}", data=data, follow_redirects=False)
    assert response.status_code == 303 and NOT_ON_LINUX not in response.text


def test_on_linux_switching_docker_off_and_deleting_the_vm_stay_allowed(tmp_path, monkeypatch) -> None:
    on_system(monkeypatch, "linux")
    controller = FakeDockerController()
    ready = DockerPolicy(enabled=True, backend="lima", status="ready", lima_instance="delibra-0123456789",
                         lima_version="2.2.1", host_loopback_closed=False, docker_version="29.0.0")
    app, _project, prefix, store = copied_code_project(tmp_path, monkeypatch, controller, docker=ready)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        off = client.post(f"{prefix}/coding/docker", data={}, follow_redirects=False)
        deleted = client.post(f"{prefix}/coding/docker/delete", data={}, follow_redirects=False)
    assert off.status_code == 303 and store.coding_policy().docker.enabled is False
    assert NOT_ON_LINUX not in deleted.text and deleted.status_code in (202, 303)


@pytest.mark.parametrize("system, refused", [("linux", True), ("darwin", False)])
def test_turning_conversion_on_is_refused_only_where_the_converter_cannot_run(
    tmp_path, monkeypatch, system, refused
) -> None:
    on_system(monkeypatch, system)
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, folder="raw", convert=False)
    store.replace_coding_policy(policy)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/conversion-settings", data={"downloads_convert": "true"},
                               follow_redirects=False)
        off = client.post(f"{prefix}/conversion-settings", data={}, follow_redirects=False)
    if refused:
        assert response.status_code == 422
        assert "The document converter is not available on Linux yet" in response.text
    else:
        assert response.status_code == 303
    assert off.status_code == 303 and store.coding_policy().downloads.convert is False


@pytest.mark.parametrize("system", ["linux", "darwin"])
def test_platform_bound_controls_show_only_where_the_os_can_run_them(tmp_path, monkeypatch, system) -> None:
    on_system(monkeypatch, system)
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch, docker_controller=FakeDockerController())
    ProjectStore(project).create_session(SessionConfig(
        id="a" * 32, name="Alpha", agent="claude", model="sonnet", effort="low", role_instructions="",
        cli_session_id=None, status="idle", created_at="2026-12-09T00:00:00Z", rounds=[]))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        coding = client.get(f"{prefix}/settings/coding").text
        agents = client.get(f"{prefix}/settings/agents").text
        general = client.get(f"{prefix}/settings/general").text
        chat = client.get(f"{prefix}/chat?agent={'a' * 32}").text
    linux = system == "linux"
    assert ('name="enabled"' in coding) is not linux  # the project switch and the Docker form
    assert ("/coding/docker\"" in coding) is not linux
    assert ('name="code_execution"' in agents) is not linux
    assert ('name="code_execution"' in chat) is not linux
    assert ('name="downloads_convert"' in general) is not linux
    assert ("The document converter is not available on Linux yet" in general) is linux
    for page, feature in ((coding, "Code execution"), (coding, "Docker"), (agents, "Code execution")):
        assert (f"{feature}: not available on Linux yet." in page) is linux


@pytest.mark.parametrize("route, data", [
    ("/conversion-settings", {}),
    ("/code-roots", {"code_roots": ""}),
    ("/coding/network", {"network_allowlist": ""}),
])
def test_on_linux_no_coding_form_starts_environment_creation(tmp_path, monkeypatch, route, data) -> None:
    # Review U1 B-F1: a manifest with the switch on and no environment (hand-edited or legacy).
    on_system(monkeypatch, "linux")
    app, project, _dir, prefix = coding_project(tmp_path, monkeypatch)
    store = ProjectStore(project)
    store.set_coding_enabled(True)
    assert store.coding_policy().env.status == "absent"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}{route}", data=data, follow_redirects=False)
        tasks = dict(app.state.coding_env_tasks)
    assert (tasks, store.coding_policy().env.status) == ({}, "absent")


async def _record_after_startup(app, project_id: str, state: DockerBackendState) -> None:
    await record_docker_backend(app, project_id, state)


def test_the_stored_docker_policy_follows_the_lima_that_started_the_vm(tmp_path, monkeypatch) -> None:
    app, project, _dir, _prefix = docker_project(tmp_path, monkeypatch, FakeDockerController())
    instance = instance_name(project.id)
    ProjectStore(project).set_coding_docker(DockerPolicy(
        enabled=True, backend="lima", status="ready", lima_instance=instance,
        lima_version="2.2.1", host_loopback_closed=False, docker_version="29.0.0", updated_at="t",
    ))
    state = DockerBackendState(
        backend="lima", instance=instance, lima_version="2.3.0", host_loopback_closed=True, local_endpoint=None,
    )
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.portal.call(_record_after_startup, app, project.id, state)

    stored = ProjectStore(project).coding_policy().docker
    assert (stored.lima_version, stored.host_loopback_closed, stored.status) == ("2.3.0", True, "ready")
    assert stored.updated_at != "t"
    assert app.state.docker_controller.on_cold_start is not None  # main.py wires the report


@pytest.mark.parametrize("case", ["another_instance", "error_policy", "local_backend"])
def test_a_report_for_another_instance_or_a_non_ready_policy_changes_nothing(tmp_path, monkeypatch, case) -> None:
    app, project, _dir, _prefix = docker_project(tmp_path, monkeypatch, FakeDockerController())
    instance = instance_name(project.id)
    policy = {
        "another_instance": DockerPolicy(
            enabled=True, backend="lima", status="ready", lima_instance="delibra-0123456789",
            lima_version="2.2.1", host_loopback_closed=False, updated_at="t",
        ),
        "error_policy": DockerPolicy.failed("boot failed", instance=instance, updated_at="t"),
        "local_backend": DockerPolicy(
            enabled=True, backend="local", status="ready", local_endpoint="/x/docker.sock", updated_at="t",
        ),
    }[case]
    ProjectStore(project).set_coding_docker(policy)
    state = DockerBackendState(
        backend="lima", instance=instance, lima_version="2.3.0", host_loopback_closed=True, local_endpoint=None,
    )
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.portal.call(_record_after_startup, app, project.id, state)

    assert ProjectStore(project).coding_policy().docker == policy


def ready_lima(project, *, version: str = "2.3.1", closed: bool = True, idle: int = 10) -> str:
    instance = instance_name(project.id)
    store = ProjectStore(project)
    store.set_coding_enabled(True)
    store.set_coding_docker(DockerPolicy(
        enabled=True, backend="lima", status="ready", lima_instance=instance,
        lima_version=version, host_loopback_closed=closed, docker_version="29.10.1", updated_at="t",
    ))
    store.set_docker_idle_minutes(idle)
    return instance


def test_the_docker_idle_time_is_saved_from_this_machine(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, FakeDockerController())
    ready_lima(project)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post(f"{prefix}/coding/docker/idle", data={"idle_minutes": "60"}, follow_redirects=False)
        page = client.get(f"{prefix}/settings/coding").text

    assert saved.status_code == 303
    assert ProjectStore(project).coding_policy().docker.idle_minutes == 60
    assert re.search(r'name="idle_minutes"[^>]*value="60"', page)


@pytest.mark.parametrize("typed", ["4", "61", "ten"])
def test_an_idle_time_out_of_range_is_refused_with_the_pop_up(tmp_path, monkeypatch, typed) -> None:
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, FakeDockerController())
    ready_lima(project, idle=15)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post(f"{prefix}/coding/docker/idle", data={"idle_minutes": typed})

    assert refused.status_code == 422
    assert "Nothing was saved: Idle minutes must be from 5 to 60" in refused.text
    assert "data-page-alert" in refused.text
    assert re.search(rf'name="idle_minutes"[^>]*value="{typed}"', refused.text)  # the input is kept
    assert ProjectStore(project).coding_policy().docker.idle_minutes == 15


def test_stop_now_stops_an_unused_vm_and_refuses_a_leased_one(tmp_path, monkeypatch) -> None:
    controller = FakeDockerController()
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    instance = ready_lima(project)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        stopped = client.post(f"{prefix}/coding/docker/stop", follow_redirects=False)
        controller.leases = 1
        refused = client.post(f"{prefix}/coding/docker/stop")

    assert stopped.status_code == 303
    assert controller.stopped_now == [instance]
    assert refused.status_code == 409
    assert "in use by an agent" in refused.text and "data-page-alert" in refused.text


@pytest.mark.parametrize(
    ("vm_state", "line"),
    [
        (VmState("running", leases=2), "Docker VM: running (used by 2 turns)"),
        (VmState("running", leases=1), "Docker VM: running (used by 1 turn)"),
        (VmState("running", seconds_left=400), "Docker VM: running, stops in 7 min"),
        (VmState("stopping"), "Docker VM: stopping"),
        (VmState("stopped"), "Docker VM: stopped"),
    ],
)
def test_the_coding_tab_shows_the_vm_state_and_disk_use(tmp_path, monkeypatch, vm_state, line) -> None:
    controller = FakeDockerController()
    controller.vm_state = vm_state
    controller.disk_bytes = 6_200_000_000
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    ready_lima(project)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get(f"{prefix}/settings/coding").text

    assert line in page
    assert "Disk used: 6.2 GB" in page
    assert ("coding/docker/stop" in page) is (vm_state.status == "running" and not vm_state.leases)


@pytest.mark.parametrize(("client_address", "shows_command"), [(LOCAL, True), (LAN, False)])
def test_a_failed_stop_shows_its_command_on_this_machine_only(tmp_path, monkeypatch, client_address, shows_command) -> None:
    controller = FakeDockerController()
    controller.vm_state = VmState("stop_failed", command="LIMA_HOME=/h/lima limactl stop --force delibra-0123456789")
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    ready_lima(project)
    with TestClient(app, base_url="http://localhost", client=client_address) as client:
        page = client.get(f"{prefix}/settings/coding").text

    assert "Docker VM: stop failed" in page
    assert ("limactl stop --force delibra-0123456789" in page) is shows_command


@pytest.mark.parametrize(
    ("version", "client_address", "hint", "command"),
    [("2.2.1", LOCAL, True, True), ("2.3.0", LOCAL, False, False), ("2.2.1", LAN, True, False)],
)
def test_lima_before_2_3_shows_the_upgrade_hint(tmp_path, monkeypatch, version, client_address, hint, command) -> None:
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, FakeDockerController())
    ready_lima(project, version=version, closed=version != "2.2.1")
    with TestClient(app, base_url="http://localhost", client=client_address) as client:
        page = client.get(f"{prefix}/settings/coding").text

    assert (f"Lima {version} cannot close this machine's loopback to the VM." in page) is hint
    assert ("brew upgrade lima" in page) is command


# P4 Task 4: the VM goes with the project.


def vm_project(tmp_path, monkeypatch, *, status: str = "ready", stored: str | None = None):
    """A Lima project whose canonical VM folder exists (the fake reports it)."""

    controller = FakeDockerController()
    app, project, project_dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    instance = instance_name(project.id)
    controller.instance = instance
    store = ProjectStore(project)
    store.set_coding_enabled(True)
    policy = DockerPolicy(
        enabled=True, backend="lima", status=status, lima_instance=stored or instance,
        lima_version="2.3.1", host_loopback_closed=True, docker_version="29.10.1", updated_at="t",
    )
    if status == "preparing":
        policy = DockerPolicy(enabled=True, status="preparing", updated_at="t")
    store.set_coding_docker(policy)
    return app, controller, project, project_dir, prefix, instance


def orphans(settings_home: Path) -> list[dict]:
    return json.loads((settings_home / "registry.json").read_text()).get("orphaned_vms", [])


def registered(app, project_id: str) -> bool:
    return any(item.id == project_id for item in app.state.registry.list_projects())


def test_a_lan_client_cannot_unregister_a_project_with_a_vm(tmp_path, monkeypatch) -> None:
    app, controller, project, _dir, prefix, _instance = vm_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        refused = client.post(f"{prefix}/unregister", follow_redirects=False)

        assert refused.status_code == 403
        assert registered(app, project.id) and controller.deleted == []


def test_a_lan_client_still_unregisters_a_project_without_a_vm(tmp_path, monkeypatch) -> None:
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, FakeDockerController())
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        response = client.post(f"{prefix}/unregister", follow_redirects=False)

        assert response.status_code == 303 and not registered(app, project.id)


def test_unregister_deletes_the_vm_and_records_docker_absent(tmp_path, monkeypatch) -> None:
    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/unregister", follow_redirects=False)

        assert response.status_code == 303 and not registered(app, project.id)
    assert controller.deleted == [instance]
    assert ProjectStore(project).coding_policy().docker.status == "absent"
    assert orphans(tmp_path / "home") == []


def test_a_failed_delete_still_unregisters_and_lists_the_orphan(tmp_path, monkeypatch) -> None:
    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    controller.delete_error = "limactl delete failed: busy"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/unregister", follow_redirects=False)
        page = client.get("/settings/agents").text

    assert response.status_code == 303 and not registered(app, project.id)
    assert orphans(tmp_path / "home") == [{"instance": instance, "state": "orphaned", "project_name": project.name}]
    assert ProjectStore(project).coding_policy().docker.status == "ready"  # the manifest is unchanged
    assert instance in page and "/settings/docker-orphans/delete" in page


@pytest.mark.parametrize("client_address", [LAN, LOCAL])
def test_an_unreadable_project_with_a_vm_is_guarded_by_the_canonical_disk(tmp_path, monkeypatch, client_address) -> None:
    app, controller, project, project_dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    project_dir.rename(tmp_path / "moved-away")  # the manifest cannot be read
    with TestClient(app, base_url="http://localhost", client=client_address) as client:
        response = client.post(f"/projects/{project.id}/unregister", follow_redirects=False)

        if client_address == LAN:
            assert response.status_code == 403
            assert registered(app, project.id) and controller.deleted == []
        else:
            assert response.status_code == 303 and not registered(app, project.id)
            assert controller.deleted == [instance]


def test_unregister_and_full_reset_wait_for_docker_preparation(tmp_path, monkeypatch) -> None:
    app, controller, project, _dir, prefix, _instance = vm_project(tmp_path, monkeypatch, status="preparing")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        # Startup recovery marked it interrupted: preparing again, as by a task.
        ProjectStore(project).set_coding_docker(DockerPolicy(enabled=True, status="preparing", updated_at="t"))
        unregister = client.post(f"{prefix}/unregister", follow_redirects=False)
        reset = client.post(f"{prefix}/reset", data={"scope": "full"}, follow_redirects=False)

        assert unregister.status_code == 409 and reset.status_code == 409
        assert "Docker is preparing; wait for it to finish" in unregister.text
        assert registered(app, project.id) and controller.deleted == []


def test_a_running_preparation_task_blocks_destructive_actions_without_readable_state(tmp_path, monkeypatch) -> None:
    app, controller, project, project_dir, prefix, _instance = vm_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        never = client.portal.call(_pending_task)
        app.state.coding_docker_tasks[project.id] = never
        project_dir.rename(tmp_path / "moved-away")
        try:
            response = client.post(f"/projects/{project.id}/unregister", follow_redirects=False)
            delete = client.post(f"/projects/{project.id}/coding/docker/delete", follow_redirects=False)
        finally:
            client.portal.call(_cancel, never)

        assert response.status_code == 409 and "Docker is preparing" in response.text
        assert delete.status_code == 409
        assert registered(app, project.id) and controller.deleted == []


async def _pending_task():
    return asyncio.get_running_loop().create_task(asyncio.Event().wait())


async def _cancel(task) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def test_only_the_canonical_vm_is_deleted_whatever_the_manifest_names(tmp_path, monkeypatch, caplog) -> None:
    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch, stored="delibra-0123456789")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        deleted = client.post(f"{prefix}/coding/docker/delete", follow_redirects=False)
        assert deleted.status_code == 303
        assert controller.deleted == [instance]
        ProjectStore(project).set_coding_docker(replace(
            ProjectStore(project).coding_policy().docker, enabled=True, backend="lima", status="ready",
            lima_instance="delibra-0123456789",
        ))
        client.post(f"{prefix}/unregister", follow_redirects=False)

    assert controller.deleted == [instance, instance]
    assert "delibra-0123456789" in caplog.text  # the other name is logged, never deleted


def test_delete_docker_vm_follows_leases_not_running_chats(tmp_path, monkeypatch) -> None:
    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        monkeypatch.setattr(app.state.manager, "has_active_project", lambda project_id: True)
        controller.leases = 1
        refused = client.post(f"{prefix}/coding/docker/delete")
        controller.leases = 0
        deleted = client.post(f"{prefix}/coding/docker/delete", follow_redirects=False)

    assert refused.status_code == 409 and "Docker VM is busy" in refused.text
    assert deleted.status_code == 303 and controller.deleted == [instance]


@pytest.mark.parametrize("fails", [False, True])
def test_full_reset_deletes_the_vm_and_the_docker_record(tmp_path, monkeypatch, fails) -> None:
    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    if fails:
        controller.delete_error = "limactl delete failed: busy"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/reset", data={"scope": "full"}, follow_redirects=False)

    docker = ProjectStore(project).coding_policy().docker
    if fails:
        assert (docker.status, docker.lima_instance) == ("error", instance)
        assert docker.error == "Docker VM deletion failed: limactl delete failed: busy"
    else:
        assert controller.deleted == [instance]
        assert docker == DockerPolicy(updated_at=docker.updated_at)


@pytest.mark.parametrize("scope", ["history", "agents"])
def test_lighter_resets_keep_the_vm(tmp_path, monkeypatch, scope) -> None:
    app, controller, project, _dir, prefix, _instance = vm_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        response = client.post(f"{prefix}/reset", data={"scope": scope}, follow_redirects=False)

    assert response.status_code == 303 and controller.deleted == []
    assert ProjectStore(project).coding_policy().docker.status == "ready"


def test_a_lan_client_cannot_fully_reset_a_project_with_a_vm(tmp_path, monkeypatch) -> None:
    app, controller, project, _dir, prefix, _instance = vm_project(tmp_path, monkeypatch)
    ProjectStore(project).set_turn_timeout_seconds(77, maximum=3600)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        response = client.post(f"{prefix}/reset", data={"scope": "full"}, follow_redirects=False)

    assert response.status_code == 403 and controller.deleted == []
    assert ProjectStore(project).configured_turn_timeout_seconds() == 77


def _register(client, name: str, path: Path):
    return client.post("/projects", data={"name": name, "path": str(path)}, follow_redirects=False)


@pytest.mark.parametrize(
    ("backend", "expected"),
    [("lima", ("absent", None, None)), ("local", ("ready", "local", None))],
)
def test_registration_matches_the_docker_record_to_the_disk(tmp_path, monkeypatch, backend, expected) -> None:
    app, controller, project, project_dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    if backend == "local":
        ProjectStore(project).set_coding_docker(DockerPolicy(
            enabled=True, backend="local", status="ready", local_endpoint="/x/docker.sock",
            lima_instance=instance, updated_at="t",
        ))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        controller.delete_error = "limactl delete failed: busy"
        client.post(f"{prefix}/unregister", follow_redirects=False)  # the manifest stays as it was
        controller.instance = None  # the disk went later (an orphan Delete)
        assert _register(client, "Again", project_dir).status_code == 303

    docker = ProjectStore(project).coding_policy().docker
    assert (docker.status, docker.backend, docker.lima_instance) == expected


def test_registration_keeps_a_record_whose_disk_exists_and_drops_its_orphan(tmp_path, monkeypatch) -> None:
    app, controller, project, project_dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    controller.delete_error = "limactl delete failed: busy"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/unregister", follow_redirects=False)
        assert [item["instance"] for item in orphans(tmp_path / "home")] == [instance]
        assert _register(client, "Again", project_dir).status_code == 303
        # A Delete rendered before the re-registration is now stale.
        stale = client.post("/settings/docker-orphans/delete", data={"instance": instance})

    assert orphans(tmp_path / "home") == []
    assert ProjectStore(project).coding_policy().docker.status == "ready"
    # The manifest's name is adopted, not the typed one.
    owner = app.state.registry.get(project.id).name
    assert stale.status_code == 409 and f"This VM belongs to project {owner}" in stale.text
    assert controller.deleted == []


def test_a_lan_client_cannot_delete_an_orphan(tmp_path, monkeypatch) -> None:
    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    controller.delete_error = "limactl delete failed: busy"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/unregister", follow_redirects=False)
    controller.delete_error = None
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        refused = client.post("/settings/docker-orphans/delete", data={"instance": instance})

    assert refused.status_code == 403
    assert [item["instance"] for item in orphans(tmp_path / "home")] == [instance]
    assert controller.deleted == []


@pytest.mark.parametrize("outcome", ["deleted", "failed"])
def test_orphan_delete_end_states_with_a_duplicate_delete_and_a_registration(tmp_path, monkeypatch, outcome) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    app, controller, project, project_dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    home = tmp_path / "home"
    controller.delete_error = "limactl delete failed: busy"
    entered, resume = threading.Event(), threading.Event()
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/unregister", follow_redirects=False)
        controller.delete_error = None if outcome == "deleted" else "limactl delete failed: still busy"

        async def paused() -> None:
            entered.set()
            await asyncio.to_thread(resume.wait)

        controller.on_delete = paused
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(client.post, "/settings/docker-orphans/delete", data={"instance": instance})
            assert entered.wait(5)
            # 1 paused: deleting, claimed by 1; the disk is still there.
            [entry] = orphans(home)
            assert entry["state"] == "deleting" and entry.get("claim")
            second = client.post("/settings/docker-orphans/delete", data={"instance": instance})
            assert second.status_code == 409 and "This VM is already being deleted" in second.text
            assert orphans(home) == [entry]
            blocked = _register(client, "Again", project_dir)
            assert blocked.status_code == 409 and "Its old Docker VM is being deleted; try again in a minute" in blocked.text
            assert orphans(home) == [entry]
            controller.on_delete = None
            resume.set()
            first.result(10)
        if outcome == "deleted":
            assert orphans(home) == [] and controller.deleted == [instance]
            controller.instance = None
            assert _register(client, "Again", project_dir).status_code == 303
            assert ProjectStore(project).coding_policy().docker.status == "absent"
        else:
            assert [(item["instance"], item["state"]) for item in orphans(home)] == [(instance, "orphaned")]
            assert _register(client, "Again", project_dir).status_code == 303
            assert orphans(home) == []
            assert ProjectStore(project).coding_policy().docker.status == "ready"


def test_startup_turns_an_interrupted_orphan_delete_back_into_an_orphan(tmp_path, monkeypatch) -> None:
    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    registry = tmp_path / "home" / "registry.json"
    data = json.loads(registry.read_text())
    data["orphaned_vms"] = [{"instance": instance, "state": "deleting", "project_name": "Old", "claim": "0123456789abcdef"}]
    registry.write_text(json.dumps(data))
    with TestClient(app, base_url="http://localhost", client=LOCAL):
        pass

    assert orphans(tmp_path / "home") == [{"instance": instance, "state": "orphaned", "project_name": "Old"}]


def test_the_project_list_confirms_unregister_with_the_vms_disk_use(tmp_path, monkeypatch) -> None:
    app, controller, project, _dir, prefix, _instance = vm_project(tmp_path, monkeypatch)
    controller.disk_bytes = 6_200_000_000
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get("/").text

    assert "its Docker VM (6.2 GB) is deleted with it" in page


def test_unregister_inside_the_idle_window_deletes_the_vm(tmp_path, monkeypatch) -> None:
    from tests.test_docker_backend import controller_for

    lima_home = Path(tempfile.mkdtemp(prefix="dlb-", dir="/tmp")).resolve()
    try:
        controller, fake, root = controller_for(lima_home)
        app, project, project_dir, prefix = docker_project(tmp_path, monkeypatch, controller)
        with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
            fake.findmnt = f"{project_dir.resolve()} virtiofs ro,relatime\n"
            policy = client.portal.call(controller.prepare_lima, project.id, project_dir.resolve())
            assert policy.status == "ready", policy.error
            ProjectStore(project).set_coding_enabled(True)
            ProjectStore(project).set_coding_docker(policy)
            client.portal.call(_lease_and_release, controller, project.id, project_dir.resolve(), policy)
            assert controller.state(instance_name(project.id)).status == "running"  # idle window
            response = client.post(f"{prefix}/unregister", follow_redirects=False)

        assert response.status_code == 303
        assert not (lima_home / "lima" / instance_name(project.id)).exists()
    finally:
        shutil.rmtree(lima_home, ignore_errors=True)


async def _lease_and_release(controller, project_id, root, policy) -> None:
    await controller.lease(project_id, root, policy, owner="p:s1:setup-x")
    await controller.release("p:s1:setup-x")


def test_the_code_tab_shows_a_failed_start_beside_stopped(tmp_path, monkeypatch) -> None:
    app, controller, project, _dir, prefix, _instance = vm_project(tmp_path, monkeypatch)
    controller.vm_state = VmState("stopped", start_error="limactl start failed: no space left on device")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get(f"{prefix}/settings/coding").text

    assert "stopped · last start failed: limactl start failed: no space left on device" in page
    assert ProjectStore(project).coding_policy().docker.status == "ready"  # a failure never disables Docker


# P4 review round 1.


def _alert(page: str) -> str:
    match = re.search(r"<div hidden data-page-alert>(.*?)</div>", page, re.S)
    assert match, "no pop-up on the page"
    return html.unescape(match.group(1)).strip()


def test_a_vm_being_cold_started_refuses_delete_reset_and_unregister(tmp_path, monkeypatch) -> None:
    # M1: no lease yet, but the cold start holds the VM; nothing is written.
    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    controller.starting = True
    before = ProjectStore(project).coding_policy().docker
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        delete = client.post(f"{prefix}/coding/docker/delete")
        reset = client.post(f"{prefix}/reset", data={"scope": "full"})
        unregister = client.post(f"{prefix}/unregister")

    assert (delete.status_code, reset.status_code, unregister.status_code) == (409, 409, 409)
    busy = "The Docker VM is busy: a turn is using it, or it is starting or stopping; try again shortly"
    assert _alert(delete.text) == f"Could not delete the Docker VM: {busy}"
    assert _alert(reset.text) == f"Nothing was cleared: {busy}"
    assert _alert(unregister.text) == f"Could not unregister: {busy}"
    assert "<h1>Projects</h1>" in unregister.text
    assert registered(app, project.id) and controller.deleted == []
    assert ProjectStore(project).coding_policy().docker == before
    assert not list(ProjectStore(project).root.rglob("*.zip"))  # nothing was cleared


@pytest.mark.parametrize("route", ["delete", "reset"])
def test_a_lease_taken_during_the_deletion_restores_the_docker_record(tmp_path, monkeypatch, route) -> None:
    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    controller.delete_in_use = True
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        if route == "delete":
            response = client.post(f"{prefix}/coding/docker/delete")
        else:
            response = client.post(f"{prefix}/reset", data={"scope": "full"})

    docker = ProjectStore(project).coding_policy().docker
    assert (docker.status, docker.lima_instance, docker.backend) == ("ready", instance, "lima")
    assert response.status_code == 409
    assert "The VM is in use by an agent" in _alert(response.text)


def test_a_refused_unregister_pops_up_over_the_project_list(tmp_path, monkeypatch) -> None:
    # M2: an active Auto run refuses it; the list comes back with the reason.
    app, controller, project, _dir, prefix, _instance = vm_project(tmp_path, monkeypatch)
    monkeypatch.setattr(ProjectStore, "active_auto_run_id", lambda self: "1" * 32)
    monkeypatch.setattr(ProjectStore, "load_auto_run", lambda self, run_id: None)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post(f"{prefix}/unregister")

    assert refused.status_code == 409
    assert _alert(refused.text) == "Could not unregister: Project has an active Auto run"
    assert registered(app, project.id)


def test_registration_waits_while_unregister_deletes_the_old_vm(tmp_path, monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    # M3: the reservation written with the unregister keeps registration out.
    app, controller, project, project_dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        holding, release = client.portal.call(_gate_pair)
        controller.on_delete = _waiter(holding, release)
        with ThreadPoolExecutor(max_workers=1) as pool:
            unregister = pool.submit(client.post, f"{prefix}/unregister", follow_redirects=False)
            client.portal.call(holding.wait)
            refused = _register(client, "Again", project_dir)
            client.portal.call(release.set)
            done = unregister.result(timeout=5)

    assert refused.status_code == 409
    assert "Its old Docker VM is being deleted; try again in a minute" in refused.text
    assert done.status_code == 303 and controller.deleted == [instance]
    assert orphans(tmp_path / "home") == []


async def _gate_pair():
    return asyncio.Event(), asyncio.Event()


def _waiter(holding, release):
    async def wait() -> None:
        holding.set()
        await release.wait()
    return wait


@pytest.mark.parametrize("vm", [False, True])
def test_full_reset_sets_the_idle_time_back_to_ten_minutes(tmp_path, monkeypatch, vm) -> None:
    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    ProjectStore(project).set_docker_idle_minutes(25)
    if not vm:
        controller.instance = None
        ProjectStore(project).set_coding_docker(DockerPolicy(
            enabled=True, backend="local", status="ready", local_endpoint="/x/docker.sock",
            idle_minutes=25, updated_at="t",
        ))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/reset", data={"scope": "full"}, follow_redirects=False)

    assert response.status_code == 303
    assert ProjectStore(project).coding_policy().docker.idle_minutes == 10


def test_full_reset_keeps_local_docker_when_it_deletes_a_leftover_vm(tmp_path, monkeypatch) -> None:
    # L7: as Delete Docker VM does.
    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    ProjectStore(project).set_coding_docker(DockerPolicy(
        enabled=True, backend="local", status="ready", local_endpoint="/x/docker.sock",
        lima_instance=instance, idle_minutes=25, updated_at="t",
    ))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/reset", data={"scope": "full"}, follow_redirects=False)

    docker = ProjectStore(project).coding_policy().docker
    assert response.status_code == 303 and controller.deleted == [instance]
    assert (docker.backend, docker.status, docker.lima_instance, docker.idle_minutes) == ("local", "ready", None, 10)


def test_a_saved_idle_time_reaches_the_controller(tmp_path, monkeypatch) -> None:
    # L5: a turn already holding the VM ends with the new time.
    controller = FakeDockerController()
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    instance = ready_lima(project)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/coding/docker/idle", data={"idle_minutes": "20"}, follow_redirects=False)
        client.post(f"{prefix}/coding/docker/idle", data={"idle_minutes": "2"})

    assert controller.idle_set == [(instance, 20)]


def test_recording_the_backend_of_an_unregistered_project_is_quiet(tmp_path, monkeypatch, caplog) -> None:
    # L8: a cold-start report may land after the project went.
    from app.models import DockerBackendState
    from app.routes.projects import record_docker_backend

    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        app.state.registry.unregister(project.id)
        client.portal.call(record_docker_backend, app, project.id, DockerBackendState(
            backend="lima", instance=instance, lima_version="2.3.1", host_loopback_closed=True, local_endpoint=None,
        ))

    assert "Traceback" not in caplog.text


def test_the_coding_tab_shows_a_canonical_vm_the_record_does_not_name(tmp_path, monkeypatch) -> None:
    # L4: the disk exists, the record says absent: disk use and Delete stay visible.
    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch)
    ProjectStore(project).set_coding_docker(DockerPolicy(updated_at="t"))
    controller.disk_bytes = 3_340_000_000
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get(f"{prefix}/settings/coding").text

    assert "Disk used: 3.34 GB" in page and "coding/docker/delete" in page


def test_the_coding_tab_ignores_a_vm_name_that_is_not_the_projects(tmp_path, monkeypatch) -> None:
    # S-L1: an edited manifest names another project's VM; no disk of our own.
    app, controller, project, _dir, prefix, _instance = vm_project(tmp_path, monkeypatch, stored="delibra-0123456789")
    controller.instance = None
    controller.disk_bytes = 3_340_000_000
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get(f"{prefix}/settings/coding").text

    assert "Docker VM:" not in page and "Disk used" not in page


def test_registration_drops_a_vm_name_that_is_not_the_projects(tmp_path, monkeypatch) -> None:
    app, controller, project, project_dir, prefix, instance = vm_project(tmp_path, monkeypatch, stored="delibra-0123456789")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        app.state.registry.unregister(project.id)
        assert _register(client, "Again", project_dir).status_code == 303

    assert ProjectStore(project).coding_policy().docker.lima_instance is None


@pytest.mark.parametrize(("client_address", "shows_reason"), [(LOCAL, True), (LAN, False)])
def test_a_failed_start_shows_its_reason_on_this_machine_only(tmp_path, monkeypatch, client_address, shows_reason) -> None:
    # S-L2.
    controller = FakeDockerController()
    controller.vm_state = VmState("stopped", start_error="limactl start failed: boot failed at /Users/me/x")
    app, project, _dir, prefix = docker_project(tmp_path, monkeypatch, controller)
    ready_lima(project)
    controller.instance = instance_name(project.id)
    with TestClient(app, base_url="http://localhost", client=client_address) as client:
        page = client.get(f"{prefix}/settings/coding").text

    assert "last start failed" in page
    assert ("boot failed at /Users/me/x" in page) is shows_reason


def test_rebind_is_refused_while_the_vm_is_busy(tmp_path, monkeypatch) -> None:
    # LL5: a chat lease taken before the locks shares the old path.
    app, controller, project, project_dir, prefix, _instance = vm_project(tmp_path, monkeypatch)
    moved = tmp_path / "moved"
    shutil.copytree(project_dir, moved)
    controller.starting = True
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post(f"{prefix}/rebind", data={"path": str(moved)})

    assert refused.status_code == 409 and "Docker VM is busy" in refused.text
    assert app.state.registry.get(project.id).path == str(project_dir.resolve())


def test_an_unexpected_delete_failure_never_leaves_the_orphan_deleting(tmp_path, monkeypatch) -> None:
    # L2.
    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch)

    async def broken() -> None:
        raise RuntimeError("limactl crashed")

    controller.on_delete = broken
    with TestClient(app, base_url="http://localhost", client=LOCAL, raise_server_exceptions=False) as client:
        client.post(f"{prefix}/unregister", follow_redirects=False)

    assert orphans(tmp_path / "home") == [{"instance": instance, "state": "orphaned", "project_name": project.name}]


def test_a_failed_vm_deletion_stores_no_stop_command(tmp_path, monkeypatch) -> None:
    # Review round 2: the stored error is shown to LAN viewers too.
    from app.docker_backend import DockerStopFailed

    app, controller, project, _dir, prefix, instance = vm_project(tmp_path, monkeypatch)

    async def stuck() -> None:
        raise DockerStopFailed(
            f"the Docker VM {instance} did not stop; stop it with `LIMA_HOME=/h/lima limactl stop --force {instance}`",
            "the VM did not stop, so it was not deleted",
        )

    controller.on_delete = stuck
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(f"{prefix}/coding/docker/delete")

    docker = ProjectStore(project).coding_policy().docker
    assert response.status_code == 500 and "LIMA_HOME" in _alert(response.text)  # the requester is this machine
    assert docker.error == "Docker VM deletion failed: the VM did not stop, so it was not deleted"


def test_general_lists_only_enabled_formats(tmp_path, monkeypatch):
    from app import converter_env as ce
    app, _, _, prefix = coding_project(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        state = ce.PackState(ce.Selected("test", None, "home", ("excel",)), None)
        monkeypatch.setattr(ce, "current_state", lambda: state)
        section = client.get(f"{prefix}/settings").text.split('id="conversion-heading"')[1].split("</section>")[0]
        assert "Excel" in section and "without OCR" in section
        assert not any(name in section for name in ("Magika", "Word", "PDF", "Converter models"))
