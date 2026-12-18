from __future__ import annotations

import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import random
import re
import shutil
import stat
import unicodedata

import pytest

from app.coding import CodingEnvState, CodingPolicy, DockerPolicy
from app.models import (
    ContextObservation,
    ContextSummaryArtifact,
    Project,
    RoundRecord,
    SessionConfig,
    SourceDescriptor,
    TurnUsage,
    total_turn_usage,
)
from app.pass_prompts import BUILT_IN_PASS_PROMPT_TEMPLATE
from app.storage import (
    ConflictError,
    LockCoordinator,
    OwnershipError,
    ProjectStore,
    RegistryStore,
    StorageError,
    _agent_directory_name_matches,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_json_recovery_pair,
    load_json_recover,
    merge_writable_roots,
    normalize_agent_name,
    normalize_project_name,
    normalize_writable_roots,
    ensure_project_subdirectory,
    resolve_project_entry,
    resolve_project_subdirectory,
    safe_copy_file,
    sanitize_name,
    writable_root_parts,
)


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


def make_session(session_id: str = "a" * 32) -> SessionConfig:
    return SessionConfig(
        id=session_id,
        name="researcher",
        agent="claude",
        model="sonnet",
        effort="high",
        role_instructions="Be rigorous.",
        cli_session_id=None,
        status="idle",
        created_at="2026-07-17T00:00:00Z",
        rounds=[],
    )


@pytest.mark.parametrize(
    "bad",
    [
        ".hidden",
        "trailing.",
        "a/b",
        "a\\b",
        "CON",
        "a" * 32,
        "line\u2028break",
        "bidi\u202ename",
        "control\u0085name",
    ],
)
def test_project_name_rejects_unsafe_url_components(bad: str) -> None:
    with pytest.raises(ValueError):
        normalize_project_name(bad)


def test_project_names_are_nfc_casefold_unique(tmp_path: Path) -> None:
    registry = RegistryStore(tmp_path / "home")
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    registry.register("Café", first)
    with pytest.raises(ConflictError, match="project name is already in use"):
        registry.register("CAFE\u0301", second)


def test_project_name_generated_inputs_only_return_safe_components() -> None:
    generator = random.Random(20260731)
    alphabet = (
        "ABCxyz09 .-_/"
        "\\\x00\x1f\x7f\x85"
        "\u0301\u2028\u2029\u202e"
        "é中"
    )
    for _ in range(500):
        value = "".join(
            generator.choice(alphabet)
            for _ in range(generator.randrange(0, 230))
        )
        try:
            normalized = normalize_project_name(value)
        except ValueError:
            continue
        assert normalized == unicodedata.normalize("NFC", normalized)
        assert normalized == normalized.strip()
        assert normalized not in {".", ".."}
        assert not normalized.startswith(".")
        assert not normalized.endswith(".")
        assert "/" not in normalized
        assert "\\" not in normalized
        assert len(normalized.encode("utf-8")) <= 200
        assert not any(
            ord(character) < 32
            or 127 <= ord(character) <= 159
            or character in {"\u2028", "\u2029"}
            or unicodedata.category(character) == "Cf"
            for character in normalized
        )


def test_legacy_registry_names_migrate_once_in_created_id_order(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    path = home / "registry.json"
    path.write_text(
        json.dumps(
            {
                "projects": [
                    {
                        "id": "b" * 32,
                        "name": "bad/name",
                        "path": str(tmp_path / "b"),
                        "created_at": "2026-01-02T00:00:00Z",
                    },
                    {
                        "id": "a" * 32,
                        "name": "bad\\name",
                        "path": str(tmp_path / "a"),
                        "created_at": "2026-01-01T00:00:00Z",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    registry = RegistryStore(home)
    assert [(item.id, item.name) for item in registry.list_projects()] == [
        ("b" * 32, "bad-name-2"),
        ("a" * 32, "bad-name"),
    ]
    before = path.read_bytes()
    assert registry.migrate_project_names() is False
    assert path.read_bytes() == before


def test_reregister_prefers_manifest_name_and_suffixes_collision(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    original_path = tmp_path / "original"
    claimant_path = tmp_path / "claimant"
    original_path.mkdir()
    claimant_path.mkdir()
    original = registry.register("Research", original_path)
    registry.unregister(original.id)
    registry.register("Research", claimant_path)

    restored = registry.register("Ignored form value", original_path)

    assert restored.id == original.id
    assert restored.name == "Research-2"
    manifest = json.loads(
        (original_path / ".delibra/manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["name"] == "Research-2"


def test_registry_crud_manifest_import_and_resolved_path_uniqueness(tmp_path: Path) -> None:
    home = tmp_path / "home"
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    registry = RegistryStore(home)

    project = registry.register("Alpha", project_dir)
    assert project.path == str(project_dir.resolve())
    assert registry.get(project.id) == project
    assert stat.S_IMODE(home.stat().st_mode) == 0o700

    manifest = json.loads((project_dir / ".delibra" / "manifest.json").read_text())
    assert manifest["format"] == "delibra/1"
    assert manifest["id"] == project.id
    assert manifest["name"] == "Alpha"

    with pytest.raises(ConflictError):
        registry.register("Duplicate", project_dir / ".")

    registry.unregister(project.id)
    assert not registry.list_projects()
    assert (project_dir / ".delibra").is_dir()

    imported = registry.register("Imported", project_dir)
    assert imported.id == project.id
    assert imported.name == "Alpha"


def test_invalid_existing_manifest_is_rejected(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    metadata = project_dir / ".delibra"
    metadata.mkdir(parents=True)
    (metadata / "manifest.json").write_text('{"format":"other"}', encoding="utf-8")

    with pytest.raises(OwnershipError):
        RegistryStore(tmp_path / "home").register("Bad", project_dir)


def test_project_turn_timeout_inherits_round_trips_and_enforces_cap(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)

    assert store.configured_turn_timeout_seconds() is None
    assert store.effective_turn_timeout_seconds(900, maximum=14_400) == 900
    assert store.set_turn_timeout_seconds(1_200, maximum=14_400) == 1_200
    assert ProjectStore(project).configured_turn_timeout_seconds() == 1_200
    assert (
        ProjectStore(project).effective_turn_timeout_seconds(
            900,
            maximum=14_400,
        )
        == 1_200
    )

    for invalid in (True, 0, -1, 14_401, "1200", None):
        with pytest.raises(StorageError, match="turn time limit"):
            store.set_turn_timeout_seconds(invalid, maximum=14_400)


def test_project_turn_timeout_reads_clamp_to_a_lowered_maximum(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    store.set_turn_timeout_seconds(3_600, maximum=14_400)

    # The operator later lowers DELIBRA_MAX_RUN_TIMEOUT below the saved value.
    assert store.configured_turn_timeout_seconds() == 3_600
    assert store.effective_turn_timeout_seconds(900, maximum=1_800) == 1_800
    assert ProjectStore(project).configured_turn_timeout_seconds() == 3_600


@pytest.mark.parametrize("invalid", [True, 0, "900", None])
def test_project_store_rejects_invalid_persisted_turn_timeout(
    tmp_path: Path,
    invalid: object,
) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
    manifest["turn_timeout_seconds"] = invalid
    atomic_write_json(store.manifest_path, manifest)

    with pytest.raises(OwnershipError, match="turn time limit"):
        ProjectStore(project)


def test_a_legacy_shared_markdown_selection_is_ignored_and_dropped(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Legacy", project_dir)
    store = ProjectStore(project)
    manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
    manifest["shared_markdown_path"] = 42  # even an invalid value must not block loading
    store.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    reopened = ProjectStore(project)
    reopened.set_use_global_instruction(False)

    saved = json.loads(store.manifest_path.read_text(encoding="utf-8"))
    assert "shared_markdown_path" not in saved
    assert not hasattr(reopened, "selected_shared_markdown_path")


def test_round_record_ignores_a_legacy_shared_context_and_keeps_retry_fields() -> None:
    legacy_data = {
        "n": 1,
        "status": "error",
        "error": "failed",
        "warnings": [],
        "agent": "codex",
        "model": "gpt-5.4",
        "effort": "high",
        "started_at": "2026-07-19T00:00:00Z",
        "finished_at": "2026-07-19T00:00:01Z",
        "source": {"type": "user"},
        "shared_context": {
            "path": "brief.md",
            "staged_file": "inputs/round-01/shared-context.md",
            "sha256": "a" * 64,
        },
    }

    legacy = RoundRecord.from_dict(legacy_data)
    assert not hasattr(legacy, "shared_context")
    assert "shared_context" not in legacy.to_dict()
    assert legacy.retry_of is None
    legacy.retry_of = 1
    assert RoundRecord.from_dict(legacy.to_dict()).retry_of == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"input_tokens": True},
        {"input_tokens": -1},
        {"output_tokens": 1.0},
        {"cache_read_tokens": -5},
        {"max_output_tokens": False},
        {"total_cost_usd": float("nan")},
        {"total_cost_usd": float("inf")},
        {"total_cost_usd": -0.5},
        {"total_cost_usd": True},
    ],
)
def test_turn_usage_rejects_booleans_negatives_and_non_finite_costs(
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        TurnUsage(**kwargs)


def test_turn_usage_leaves_unreported_fields_none_rather_than_zero() -> None:
    usage = TurnUsage(input_tokens=12, output_tokens=3)

    assert usage.total_cost_usd is None
    assert usage.to_dict() == {"input_tokens": 12, "output_tokens": 3}
    assert TurnUsage.from_dict(usage.to_dict()) == usage
    assert not TurnUsage().reported


def test_round_record_usage_is_backward_compatible() -> None:
    legacy_data = {
        "n": 1,
        "status": "complete",
        "error": None,
        "warnings": [],
        "agent": "codex",
        "model": "gpt-5.6-sol",
        "effort": "high",
        "started_at": "2026-09-07T00:00:00Z",
        "finished_at": "2026-09-07T00:00:01Z",
        "source": {"type": "user"},
    }

    legacy = RoundRecord.from_dict(legacy_data)
    assert legacy.usage is None
    assert "usage" not in legacy.to_dict()

    legacy.usage = TurnUsage(
        input_tokens=32018,
        output_tokens=5,
        cache_read_tokens=31872,
        cache_creation_tokens=0,
        reasoning_tokens=0,
        total_cost_usd=0.0130533,
        max_output_tokens=64000,
    )
    assert RoundRecord.from_dict(legacy.to_dict()).usage == legacy.usage


def test_session_config_context_observation_is_backward_compatible() -> None:
    legacy_data = {
        "id": "b" * 32,
        "name": "researcher",
        "agent": "claude",
        "model": "sonnet",
        "effort": "high",
        "role_instructions": "",
        "cli_session_id": None,
        "status": "idle",
        "created_at": "2026-09-07T00:00:00Z",
    }

    legacy = SessionConfig.from_dict(legacy_data)
    assert legacy.context_observation is None

    legacy.context_observation = ContextObservation(
        used_tokens=42970,
        context_window=1_000_000,
        numerator_source="claude_final_assistant",
        resolved_model="claude-sonnet-5",
        round_n=3,
        observed_at="2026-09-07T00:00:02Z",
    )
    restored = SessionConfig.from_dict(legacy.to_dict())
    assert restored.context_observation == legacy.context_observation


def test_session_config_context_boundary_is_backward_compatible() -> None:
    legacy_data = {
        "id": "b" * 32,
        "name": "researcher",
        "agent": "claude",
        "model": "sonnet",
        "effort": "high",
        "role_instructions": "",
        "cli_session_id": None,
        "status": "idle",
        "created_at": "2026-09-07T00:00:00Z",
    }

    legacy = SessionConfig.from_dict(legacy_data)
    assert legacy.context_baseline_round == 0
    assert legacy.context_summary is None

    legacy.context_baseline_round = 4
    legacy.context_summary = ContextSummaryArtifact(
        path="context/summary-04.md",
        sha256="a" * 64,
        source_round=4,
        created_at="2026-09-07T00:00:02Z",
        model="claude-sonnet-5",
    )
    restored = SessionConfig.from_dict(legacy.to_dict())
    assert restored.context_baseline_round == 4
    assert restored.context_summary == legacy.context_summary


@pytest.mark.parametrize("block", [
    {"root": "figures", "reason": "stopped after 1000000 entries", "at": "2026-12-03T00:00:00Z", "others": 1},
    "not even a dict",
])
def test_session_config_ignores_the_removed_check_block(block) -> None:
    # The fail-closed block was removed (user decision 2026-12-03);
    # configs written while it existed keep loading and drop the key on save.
    data = {
        "id": "b" * 32, "name": "researcher", "agent": "claude", "model": "sonnet",
        "effort": "high", "role_instructions": "", "cli_session_id": None,
        "status": "idle", "created_at": "2026-12-03T00:00:00Z", "check_block": block,
    }

    config = SessionConfig.from_dict(data)

    assert not hasattr(config, "check_block")
    assert "check_block" not in config.to_dict()


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "../other/summary.md",
        "context/../../escape.md",
        "",
    ],
)
def test_context_summary_refuses_a_path_it_does_not_own(path: str) -> None:
    # The summary is read back and fed to a provider as context, so a path that
    # leaves the session's own directory must fail on construction -- which is
    # also what refuses it on load.
    with pytest.raises(ValueError):
        ContextSummaryArtifact(
            path=path,
            sha256="a" * 64,
            source_round=1,
            created_at="2026-09-07T00:00:02Z",
            model=None,
        )


def test_context_summary_refuses_a_malformed_digest_or_round() -> None:
    with pytest.raises(ValueError):
        ContextSummaryArtifact(
            path="context/summary-01.md",
            sha256="not-a-digest",
            source_round=1,
            created_at="2026-09-07T00:00:02Z",
            model=None,
        )
    with pytest.raises(ValueError):
        ContextSummaryArtifact(
            path="context/summary-01.md",
            sha256="a" * 64,
            source_round=0,
            created_at="2026-09-07T00:00:02Z",
            model=None,
        )


def test_context_baseline_round_refuses_a_negative_boundary() -> None:
    with pytest.raises(ValueError):
        SessionConfig.from_dict(
            {
                "id": "b" * 32,
                "name": "researcher",
                "agent": "claude",
                "model": "sonnet",
                "effort": "high",
                "role_instructions": "",
                "cli_session_id": None,
                "status": "idle",
                "created_at": "2026-09-07T00:00:00Z",
                "context_baseline_round": -1,
            }
        )


def test_totals_never_claim_a_figure_no_round_reported() -> None:
    total = total_turn_usage(
        [
            None,
            TurnUsage(input_tokens=10, total_cost_usd=0.25, max_output_tokens=64000),
            TurnUsage(input_tokens=5, output_tokens=2),
        ]
    )

    assert total.input_tokens == 15
    assert total.output_tokens == 2
    assert total.total_cost_usd == pytest.approx(0.25)
    # Nothing reported these, so they stay unknown rather than becoming 0.
    assert total.cache_read_tokens is None
    assert total.reasoning_tokens is None
    # A per-turn cap is not a quantity, so it is never summed.
    assert total.max_output_tokens is None
    assert not total_turn_usage([None, TurnUsage()]).reported


def test_context_observation_rejects_an_unattributable_numerator() -> None:
    with pytest.raises(ValueError):
        ContextObservation(
            used_tokens=1,
            context_window=2,
            numerator_source="claude_result",
            resolved_model="claude-sonnet-5",
            round_n=1,
            observed_at="2026-09-07T00:00:00Z",
        )


@pytest.mark.parametrize(
    "value",
    [
        "",
        ".",
        ".DELIBRA/cache",
        ".Git/objects",
        "/absolute",
        "../outside",
        "src/../outside",
        "src\x00other",
        "src\rother",
        "src\nother",
        "src\tother",
        "src\x7fother",
        "src\u00a0other",
        " src",
        "src ",
    ],
)
def test_writable_root_parts_rejects_unsafe_paths(value: str) -> None:
    with pytest.raises(StorageError):
        writable_root_parts(value)


@pytest.mark.parametrize("character", [",", "*", "?", "[", "]", "!", "#", "\\"])
def test_writable_root_parts_names_unsafe_rule_characters(character: str) -> None:
    with pytest.raises(StorageError, match=rf"{re.escape(character)}"):
        writable_root_parts(f"src{character}name")


@pytest.mark.parametrize(
    "kind",
    ["intermediate-symlink", "leaf-symlink", "file", "missing"],
)
def test_resolve_writable_root_rejects_unavailable_directory(
    tmp_path: Path,
    kind: str,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    relative = "src/api"

    if kind == "intermediate-symlink":
        (project / "src").symlink_to(outside, target_is_directory=True)
    else:
        (project / "src").mkdir()
        if kind == "leaf-symlink":
            (project / relative).symlink_to(outside, target_is_directory=True)
        elif kind == "file":
            (project / relative).write_text("not a directory", encoding="utf-8")

    with pytest.raises(StorageError, match=relative):
        resolve_project_subdirectory(project, relative)


def test_resolve_writable_root_rejects_unsafe_registered_project_ancestor(
    tmp_path: Path,
) -> None:
    project = tmp_path / "parent,unsafe" / "project"
    (project / "src").mkdir(parents=True)

    with pytest.raises(StorageError, match="src"):
        resolve_project_subdirectory(project, "src")


@pytest.mark.parametrize(
    "values, expected",
    [
        (["src", "src/api", "src"], ["src"]),
        (["src/api", "src"], ["src"]),
        (["src", "src2"], ["src", "src2"]),
    ],
)
def test_normalize_writable_roots_deduplicates_and_drops_descendants(
    values: list[str],
    expected: list[str],
) -> None:
    assert normalize_writable_roots(values) == expected


def test_merge_writable_roots_normalizes_the_effective_union() -> None:
    assert merge_writable_roots(
        ["src", "shared/api"],
        ["src/generated", "tests", "shared"],
    ) == ["shared", "src", "tests"]


def test_writable_roots_allow_64(tmp_path: Path) -> None:
    assert len(normalize_writable_roots([f"r{n}" for n in range(64)])) == 64
    with pytest.raises(StorageError, match="at most 64"):
        normalize_writable_roots([f"r{n}" for n in range(65)])


def test_code_execution_defaults_to_false_and_round_trips() -> None:
    data = make_session().to_dict()
    data.pop("code_execution", None)
    assert SessionConfig.from_dict(data).code_execution is False
    data["code_execution"] = True
    assert SessionConfig.from_dict(data).to_dict()["code_execution"] is True
    data["code_execution"] = "yes"
    with pytest.raises(TypeError, match="code_execution"):
        SessionConfig.from_dict(data)


def test_resolve_project_entry_accepts_files_and_dirs_refuses_links(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    (tmp_path / "f.toml").write_text("x")
    (tmp_path / "l").symlink_to(tmp_path / "d")
    (tmp_path / "d" / "inner").mkdir()
    assert resolve_project_entry(tmp_path, "d") == (tmp_path / "d", "dir")
    assert resolve_project_entry(tmp_path, "f.toml") == (tmp_path / "f.toml", "file")
    assert resolve_project_entry(tmp_path, "missing") is None
    assert resolve_project_entry(tmp_path, "missing/deeper") is None
    with pytest.raises(StorageError):
        resolve_project_entry(tmp_path, "l")
    with pytest.raises(StorageError):
        resolve_project_entry(tmp_path, "l/inner")
    with pytest.raises(StorageError):
        resolve_project_entry(tmp_path, ".git")


def test_session_writable_roots_are_backward_compatible_strict_and_round_trip() -> None:
    legacy_data = make_session().to_dict()
    legacy_data.pop("writable_roots", None)
    legacy = SessionConfig.from_dict(legacy_data)
    assert legacy.writable_roots == []

    legacy.writable_roots = ["src"]
    assert SessionConfig.from_dict(legacy.to_dict()).writable_roots == ["src"]

    for invalid in (None, "src", [1], ["src", None]):
        invalid_data = legacy.to_dict()
        invalid_data["writable_roots"] = invalid
        with pytest.raises(TypeError, match="writable_roots"):
            SessionConfig.from_dict(invalid_data)


def test_project_store_rejects_corrupt_session_writable_roots(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    config = make_session()
    store.create_session(config)
    config_path = store.session_dir(config.id) / "config.json"
    invalid = config.to_dict()
    invalid["writable_roots"] = "src"
    atomic_write_json(config_path, invalid)

    with pytest.raises(OwnershipError, match="session writable roots"):
        ProjectStore(project).load_session(config.id)


def test_writable_root_union_deduplicates_across_project_and_session(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "project"
    (project_dir / "src" / "api").mkdir(parents=True)
    (project_dir / "tests").mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    store.set_writable_roots(["src"])
    config = make_session()
    config.writable_roots = ["src/api", "tests"]
    store.create_session(config)

    assert store.session_writable_roots(config.id) == ["src", "tests"]


@pytest.mark.parametrize("invalid", [[".git"], "src"])
def test_project_store_rejects_invalid_manifest_writable_roots(
    tmp_path: Path,
    invalid: object,
) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    manifest_path = project_dir / ".delibra" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["writable_roots"] = invalid
    atomic_write_json(manifest_path, manifest)

    with pytest.raises(OwnershipError, match="project writable roots"):
        ProjectStore(project)


@pytest.mark.parametrize(
    "stored_roots",
    [None, ["src/api", "src"]],
)
def test_unrelated_manifest_write_preserves_writable_roots_representation(
    tmp_path: Path,
    stored_roots: list[str] | None,
) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
    if stored_roots is None:
        manifest.pop("writable_roots", None)
    else:
        manifest["writable_roots"] = stored_roots
    atomic_write_json(store.manifest_path, manifest)

    ProjectStore(project).set_prompt_override("pass", BUILT_IN_PASS_PROMPT_TEMPLATE)

    persisted = json.loads(store.manifest_path.read_text(encoding="utf-8"))
    if stored_roots is None:
        assert "writable_roots" not in persisted
    else:
        assert persisted["writable_roots"] == stored_roots


def test_idempotent_project_writable_roots_save_does_not_scan_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_dir = tmp_path / "project"
    (project_dir / "shared").mkdir(parents=True)
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    store.set_writable_roots(["shared"])

    def forbidden_scan() -> dict[str, object]:
        raise AssertionError("idempotent save scanned sessions")

    monkeypatch.setattr(store, "_scan_session_directories", forbidden_scan)
    assert store.set_writable_roots(["shared", "shared"]) == ["shared"]


@pytest.mark.parametrize("candidate_kind", ["missing", "symlink"])
def test_invalid_writable_root_default_hidden_by_session_ancestor_is_rejected_atomically(
    tmp_path: Path,
    candidate_kind: str,
) -> None:
    project_dir = tmp_path / "project"
    (project_dir / "src").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    config = make_session()
    config.writable_roots = ["src"]
    config.cli_session_id = "native-id"
    store.create_session(config)
    candidate = "src/new"
    if candidate_kind == "symlink":
        (project_dir / candidate).symlink_to(outside, target_is_directory=True)
    manifest_before = store.manifest_path.read_bytes()
    config_path = store.session_dir(config.id) / "config.json"
    config_before = config_path.read_bytes()

    with pytest.raises(StorageError, match=candidate):
        store.set_writable_roots([candidate])

    assert store.manifest_path.read_bytes() == manifest_before
    assert config_path.read_bytes() == config_before


def test_stale_session_writable_root_does_not_block_default_update_or_clear(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "project"
    stale = project_dir / "stale"
    stale.mkdir(parents=True)
    (project_dir / "valid").mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    config = make_session()
    config.writable_roots = ["stale"]
    store.create_session(config)
    stale.rmdir()

    assert store.set_writable_roots(["valid"]) == ["valid"]
    assert store.set_writable_roots([]) == []
    with pytest.raises(StorageError, match="stale"):
        store.resolve_session_writable_roots(config.id)


def test_resolve_session_writable_roots_returns_deterministic_absolute_paths(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "project"
    for name in ("alpha", "zeta"):
        (project_dir / name).mkdir(parents=True)
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    store.set_writable_roots(["zeta"])
    config = make_session()
    config.writable_roots = ["alpha"]
    store.create_session(config)

    assert store.resolve_session_writable_roots(config.id) == (
        project_dir / "alpha",
        project_dir / "zeta",
    )


def test_validate_session_writable_roots_caps_the_effective_union(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "project"
    defaults = [f"root-{index:02d}" for index in range(64)]
    for name in [*defaults, "extra"]:
        (project_dir / name).mkdir(parents=True)
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    store.set_writable_roots(defaults)

    with pytest.raises(StorageError, match="64"):
        store.validate_session_writable_roots(["extra"])


def test_create_and_save_session_normalize_writable_roots(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    config = make_session()
    config.writable_roots = ["src/api", "src", "src"]

    store.create_session(config)
    assert store.load_session(config.id).writable_roots == ["src"]
    config.writable_roots = ["tests/unit", "tests"]
    store.save_session(config)
    assert store.load_session(config.id).writable_roots == ["tests"]


def test_per_agent_writable_root_revocation_replaces_recovery_pair(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "project"
    (project_dir / "shared").mkdir(parents=True)
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    config = make_session()
    config.writable_roots = ["shared"]
    config.cli_session_id = "native-id"
    store.create_session(config)
    config.writable_roots = []
    config.cli_session_id = None
    store.save_session(config, replace_recovery=True)

    config_path = store.session_dir(config.id) / "config.json"
    config_path.write_text("{", encoding="utf-8")
    recovered = ProjectStore(project).load_session(config.id)
    assert recovered.writable_roots == []
    assert recovered.cli_session_id is None


def test_project_writable_root_revocation_replaces_every_recovery_pair(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "project"
    (project_dir / "shared").mkdir(parents=True)
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    store.set_writable_roots(["shared"])
    config = make_session()
    config.cli_session_id = "native-id"
    store.create_session(config)

    store.set_writable_roots([])
    store.manifest_path.write_text("{", encoding="utf-8")
    recovered_store = ProjectStore(project)
    recovered = recovered_store.load_session(config.id)
    assert recovered_store.effective_writable_roots() == []
    assert recovered.cli_session_id is None


def test_failed_second_session_clear_keeps_old_writable_root_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_dir = tmp_path / "project"
    (project_dir / "shared").mkdir(parents=True)
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    store.set_writable_roots(["shared"])
    for session_id, name in (("a" * 32, "Alpha"), ("b" * 32, "Beta")):
        config = session_config(session_id, name)
        config.cli_session_id = f"native-{name}"
        store.create_session(config)
    real_writer = atomic_write_json_recovery_pair
    config_writes = 0

    def fail_second_config(path: Path, data: object) -> None:
        nonlocal config_writes
        if path.name == "config.json":
            config_writes += 1
            if config_writes == 2:
                raise StorageError("injected second config failure")
        real_writer(path, data)

    monkeypatch.setattr("app.storage.atomic_write_json_recovery_pair", fail_second_config)

    with pytest.raises(StorageError, match="injected second config failure"):
        store.set_writable_roots([])

    assert store.effective_writable_roots() == ["shared"]


def test_writable_root_manifest_failure_keeps_defaults_and_clears_native_pairs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_dir = tmp_path / "project"
    (project_dir / "shared").mkdir(parents=True)
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    store.set_writable_roots(["shared"])
    configs: list[SessionConfig] = []
    for session_id, name in (("a" * 32, "Alpha"), ("b" * 32, "Beta")):
        config = session_config(session_id, name)
        config.cli_session_id = f"native-{name}"
        store.create_session(config)
        configs.append(config)
    real_writer = atomic_write_json_recovery_pair

    def fail_manifest(path: Path, data: object) -> None:
        if path == store.manifest_path:
            raise StorageError("injected manifest failure")
        real_writer(path, data)

    monkeypatch.setattr("app.storage.atomic_write_json_recovery_pair", fail_manifest)

    with pytest.raises(StorageError, match="injected manifest failure"):
        store.set_writable_roots([])

    assert store.effective_writable_roots() == ["shared"]
    for config in configs:
        config_path = store.session_dir(config.id) / "config.json"
        for candidate in (config_path, config_path.with_name("config.json.bak")):
            persisted = json.loads(candidate.read_text(encoding="utf-8"))
            assert persisted["cli_session_id"] is None


def test_project_store_round_trip_allocation_exact_scans_and_orphans(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    session = make_session()

    store.create_session(session)
    assert store.load_session(session.id) == session
    assert store.allocate_round(session.id) == 1

    rounds = store.rounds_dir(session.id)
    for number in (1, 2, 99, 100):
        (rounds / f"round-{number:02d}.md").write_text(str(number), encoding="utf-8")
    (rounds / "round-03.prompt.md").write_text("prompt", encoding="utf-8")
    (rounds / "round-04.partial.md").write_text("partial", encoding="utf-8")
    (rounds / "round-5.md").write_text("wrong width", encoding="utf-8")
    (rounds / "round-06.md.tmp").write_text("tmp", encoding="utf-8")

    scanned = store.scan_round_files(session.id)
    assert [item.n for item in scanned.outputs] == [1, 2, 99, 100]
    assert [item.n for item in scanned.prompts] == [3]
    assert [item.n for item in scanned.partials] == [4]
    assert store.allocate_round(session.id) == 101
    assert {item.n for item in scanned.orphans} == {1, 2, 3, 4, 99, 100}


def test_config_backup_rotation_recovery_and_corrupt_current_preserves_backup(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.json"
    atomic_write_json(path, {"version": 1})
    atomic_write_json(path, {"version": 2})
    assert json.loads(path.read_text()) == {"version": 2}
    assert json.loads(path.with_name("config.json.bak").read_text()) == {"version": 1}

    path.write_text("not json", encoding="utf-8")
    assert load_json_recover(path) == {"version": 1}
    atomic_write_json(path, {"version": 3})
    assert load_json_recover(path) == {"version": 3}
    assert json.loads(path.with_name("config.json.bak").read_text()) == {"version": 1}

    path.write_text("bad current", encoding="utf-8")
    path.with_name("config.json.bak").write_text("bad backup", encoding="utf-8")
    with pytest.raises(StorageError):
        load_json_recover(path)


def test_containment_symlink_rejection_safe_copy_hash_and_exclusive_destination(
    tmp_path: Path,
) -> None:
    allowed = tmp_path / "allowed"
    destination_root = tmp_path / "destination"
    allowed.mkdir()
    destination_root.mkdir()
    source = allowed / "source.md"
    source.write_bytes(b"trusted bytes\n")
    destination = destination_root / "copy.md"

    digest = safe_copy_file(source, allowed, destination, destination_root)
    assert destination.read_bytes() == b"trusted bytes\n"
    assert digest == "aab1d48d935f08af8cf75ba624a976de862f162e0aa2ec66dbe56b7d96bf61bf"
    with pytest.raises(ConflictError):
        safe_copy_file(source, allowed, destination, destination_root)

    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    symlink = allowed / "link.md"
    symlink.symlink_to(outside)
    with pytest.raises(OwnershipError):
        safe_copy_file(symlink, allowed, destination_root / "link-copy.md", destination_root)

    linked_dir = destination_root / "linked"
    linked_dir.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(OwnershipError):
        safe_copy_file(source, allowed, linked_dir / "escape.md", destination_root)


def test_safe_copy_fails_cleanly_when_source_vanishes(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    destination_root = tmp_path / "destination"
    allowed.mkdir()
    destination_root.mkdir()
    source = allowed / "source.md"
    source.write_text("contents", encoding="utf-8")
    source.unlink()
    destination = destination_root / "copy.md"

    with pytest.raises(StorageError):
        safe_copy_file(source, allowed, destination, destination_root)
    assert not destination.exists()


def test_safe_copy_removes_destination_when_source_is_replaced_during_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed = tmp_path / "allowed"
    destination_root = tmp_path / "destination"
    allowed.mkdir()
    destination_root.mkdir()
    source = allowed / "source.md"
    source.write_bytes(b"original bytes")
    destination = destination_root / "copy.md"
    original_read = os.read
    replaced = False

    def replacing_read(descriptor: int, size: int) -> bytes:
        nonlocal replaced
        block = original_read(descriptor, size)
        if block and not replaced:
            replaced = True
            source.rename(allowed / "original-unlinked.md")
            source.write_bytes(b"replacement bytes")
        return block

    monkeypatch.setattr(os, "read", replacing_read)
    with pytest.raises(StorageError, match="replaced"):
        safe_copy_file(source, allowed, destination, destination_root)
    assert not destination.exists()


def test_reconcile_interrupted_round_promotes_partial_and_session_remains_runnable(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    session = make_session()
    session.status = "running"
    session.rounds.append(
        RoundRecord(
            n=1,
            status="running",
            error=None,
            warnings=[],
            agent="claude",
            model="sonnet",
            effort="high",
            started_at="2026-07-17T00:01:00Z",
            finished_at=None,
            source=SourceDescriptor(type="user"),
        )
    )
    store.create_session(session)
    rounds = store.rounds_dir(session.id)
    (rounds / "round-01.prompt.md").write_text("question", encoding="utf-8")
    (rounds / "round-01.partial.md").write_text("partial answer", encoding="utf-8")

    reconciled = store.reconcile_session(session.id)
    assert reconciled.status == "error"
    assert reconciled.rounds[0].status == "error"
    assert "interrupted by restart" in (reconciled.rounds[0].error or "")
    assert (rounds / "round-01.md").read_text() == "partial answer"
    assert not (rounds / "round-01.partial.md").exists()


@pytest.mark.parametrize("agent, channel, kept", [
    ("claude", "mcp", False), ("claude", "files", True), ("codex", "mcp", True),
])
def test_reconcile_drops_an_unchecked_claude_tools_session(tmp_path: Path, agent, channel, kept) -> None:
    # MCP step 2, review round 1: Delibra died during a resumed Claude turn on Delibra tools, so
    # its start-up check may never have passed; the next turn must not resume that native session.
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    store = ProjectStore(RegistryStore(tmp_path / "home").register("Alpha", project_dir))
    session = make_session()
    session.agent, session.status = agent, "running"
    session.cli_session_id, session.cli_session_channel = "native-1", channel
    session.rounds.append(RoundRecord(
        n=1, status="running", error=None, warnings=[], agent=agent, model="sonnet", effort="high",
        started_at="2026-07-17T00:01:00Z", finished_at=None, source=SourceDescriptor(type="user")))
    store.create_session(session)
    store.save_session(store.load_session(session.id))  # a .bak holding the id too

    store.reconcile_session(session.id)
    folder = store.session_dir(session.id)
    ids = [json.loads((folder / name).read_text())["cli_session_id"] for name in ("config.json", "config.json.bak")]
    assert ids == (["native-1", "native-1"] if kept else [None, None])


def test_reconcile_keeps_existing_final_output_and_discards_stale_partial(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    session = make_session()
    session.status = "running"
    session.rounds.append(
        RoundRecord(
            n=1,
            status="running",
            error=None,
            warnings=[],
            agent="claude",
            model="sonnet",
            effort="high",
            started_at="2026-07-17T00:01:00Z",
            finished_at=None,
            source=SourceDescriptor(type="user"),
        )
    )
    store.create_session(session)
    rounds = store.rounds_dir(session.id)
    (rounds / "round-01.md").write_text("authoritative final", encoding="utf-8")
    partial = rounds / "round-01.partial.md"
    partial.write_text("stale partial", encoding="utf-8")

    reconciled = store.reconcile_session(session.id)

    assert reconciled.rounds[0].status == "error"
    assert reconciled.rounds[0].error == "interrupted by restart"
    assert (rounds / "round-01.md").read_text() == "authoritative final"
    assert not partial.exists()


def test_delete_requires_matching_owned_identity(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    session = make_session()
    store.create_session(session)
    config_path = store.session_dir(session.id) / "config.json"
    data = json.loads(config_path.read_text())
    data["id"] = "b" * 32
    atomic_write_json(config_path, data)

    with pytest.raises(OwnershipError):
        store.delete_session(session.id)
    assert store.session_dir(session.id).exists()


def test_delete_refuses_symlinked_session_directory(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    session = make_session()
    store.create_session(session)
    original = store.sessions_root / "original-session"
    store.session_dir(session.id).rename(original)
    store.session_dir(session.id).symlink_to(original, target_is_directory=True)

    with pytest.raises(OwnershipError, match="symlink"):
        store.delete_session(session.id)
    assert original.is_dir()


def test_project_store_rejects_symlinked_sessions_root(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    store.sessions_root.rmdir()
    outside = tmp_path / "outside-sessions"
    outside.mkdir()
    store.sessions_root.symlink_to(outside, target_is_directory=True)

    with pytest.raises(OwnershipError, match="symlink"):
        ProjectStore(project)
    assert not list(outside.iterdir())


@pytest.mark.parametrize("bad", ["line\nbreak", "control\x00char", "\t"])
def test_name_sanitization_rejects_controls(bad: str) -> None:
    with pytest.raises(ValueError):
        sanitize_name(bad)


def test_name_sanitization_trims_and_never_drives_paths() -> None:
    assert sanitize_name("  Research / Critic  ") == "Research / Critic"


@pytest.mark.asyncio
async def test_lock_coordinator_order_is_stable_and_mixed_contention_has_no_deadlock() -> None:
    locks = LockCoordinator()
    project_id = "p" * 32
    session_a = "a" * 32
    session_b = "b" * 32
    order: list[str] = []

    async def registry_project(label: str) -> None:
        async with locks.registry_project_sessions(project_id, [session_b, session_a]):
            order.append(label)
            await asyncio.sleep(0)

    async def project_session(label: str) -> None:
        async with locks.project_sessions(project_id, [session_a]):
            order.append(label)
            await asyncio.sleep(0)

    async def sessions_only(label: str) -> None:
        async with locks.sessions(project_id, [session_b]):
            order.append(label)
            await asyncio.sleep(0)

    await asyncio.wait_for(
        asyncio.gather(
            *(registry_project(f"r{i}") for i in range(10)),
            *(project_session(f"p{i}") for i in range(10)),
            *(sessions_only(f"s{i}") for i in range(10)),
        ),
        timeout=2,
    )
    assert len(order) == 30
    assert locks.project_lock(project_id) is locks.project_lock(project_id)
    assert locks.session_lock(project_id, session_a) is locks.session_lock(
        project_id, session_a
    )


def test_prompt_overrides_are_backward_compatible_persistent_and_removable(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    registry = RegistryStore(tmp_path / "home")
    project = registry.register("Alpha", project_dir)
    store = ProjectStore(project)
    manifest_path = project_dir / ".delibra" / "manifest.json"
    legacy_bytes = manifest_path.read_bytes()

    assert store.prompt_overrides() == {}
    assert manifest_path.read_bytes() == legacy_bytes

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["shared_markdown_path"] = "brief.md"
    manifest["future_key"] = {"keep": True}
    atomic_write_json(manifest_path, manifest)
    custom = "Use {source_path}; session={source_session}; round={source_round}"
    store.set_prompt_override("pass", custom)
    registry.unregister(project.id)
    imported = registry.register("Imported", project_dir)
    imported_store = ProjectStore(imported)
    assert imported_store.prompt_overrides() == {"pass": custom}

    imported_store.set_prompt_override("pass", None)
    reset = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert imported_store.prompt_overrides() == {}
    assert "pass_prompt_template" not in reset
    assert "shared_markdown_path" not in reset  # removed feature: dropped on write
    assert reset["future_key"] == {"keep": True}


@pytest.mark.parametrize("invalid", [None, 42, "missing token"])
def test_project_store_rejects_invalid_manifest_pass_prompt_template(
    tmp_path: Path,
    invalid: object,
) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    manifest_path = project_dir / ".delibra" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["pass_prompt_template"] = invalid
    atomic_write_json(manifest_path, manifest)
    with pytest.raises(OwnershipError, match="Pass prompt template"):
        ProjectStore(project)


@pytest.mark.parametrize(
    ("name", "message"),
    [
        (".hidden", "must not be hidden"),
        ("../escape", "one directory component"),
        ("nested/name", "one directory component"),
        ("nested\\name", "one directory component"),
        ("Researcher.", "must not end with a dot"),
        ("CON.txt", "reserved filesystem name"),
        ("a" * 32, "must not look like a session UUID"),
        ("A" * 32, "must not look like a session UUID"),
        ("x" * 201, "at most 200 UTF-8 bytes"),
    ],
)
def test_agent_directory_name_validation_rejects_unsafe_names(
    name: str,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        normalize_agent_name(name)


def test_agent_name_is_normalized_and_used_as_the_session_directory(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = registry.register("Named sessions", project_path)
    store = ProjectStore(project)
    config = session_config("a" * 32, "  Résearcher  ")

    store.create_session(config)

    assert config.name == "Résearcher"
    assert store.session_dir(config.id) == store.sessions_root / "Résearcher"
    assert store.load_session(config.id).id == config.id
    assert not (store.sessions_root / config.id).exists()


def test_agent_names_are_unique_after_unicode_and_case_normalization(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = registry.register("Unique sessions", project_path)
    store = ProjectStore(project)
    name = "R\u00e9searcher"
    store.create_session(session_config("a" * 32, name))

    with pytest.raises(ConflictError, match="agent name is already in use"):
        store.create_session(session_config("b" * 32, "RÉSEARCHER"))

    assert [child.name for child in store.sessions_root.iterdir()] == [name]


def test_session_scan_ignores_dotfiles_and_non_directory_artifacts(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = registry.register("Artifact tolerance", project_path)
    store = ProjectStore(project)
    config = session_config("a" * 32, "Researcher")
    store.create_session(config)
    (store.sessions_root / ".DS_Store").write_bytes(b"finder")
    (store.sessions_root / "README.txt").write_text("notes", encoding="utf-8")
    (store.sessions_root / ".ignored").mkdir()
    reopened = ProjectStore(project)

    assert [item.id for item in reopened.list_sessions()] == [config.id]


def test_non_ascii_agent_directory_uses_canonical_name_equivalence(
    tmp_path: Path,
) -> None:
    composed = "Résearcher"
    decomposed = unicodedata.normalize("NFD", composed)
    assert _agent_directory_name_matches(decomposed, composed)

    registry = RegistryStore(tmp_path / "home")
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = registry.register("Unicode restart", project_path)
    store = ProjectStore(project)
    config = session_config("a" * 32, composed)
    store.create_session(config)

    reopened = ProjectStore(project)

    assert reopened.load_session(config.id).name == composed


def test_structural_session_cache_does_not_return_stale_configs(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = registry.register("Fresh configs", project_path)
    store = ProjectStore(project)
    config = session_config("a" * 32, "Researcher")
    store.create_session(config)
    assert store.session_dir(config.id).name == "Researcher"
    assert store._session_directory_cache is not None
    assert all(
        not hasattr(location, "config")
        for location in store._session_directory_cache.values()
    )

    writer = ProjectStore(project)
    changed = writer.load_session(config.id)
    changed.model = "opus"
    writer.save_session(changed)

    assert store.load_session(config.id).model == "opus"
    assert store.list_sessions()[0].model == "opus"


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


def test_legacy_session_directories_migrate_and_keep_uuid_lookup(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = registry.register("Migration", project_path)
    store = ProjectStore(project)
    alpha = session_config("a" * 32, "Alpha")
    beta = session_config("b" * 32, "Beta")
    alpha.cli_session_id = "legacy-alpha-resume"
    beta.cli_session_id = "legacy-beta-resume"
    create_legacy_session(store, alpha)
    create_legacy_session(store, beta)

    result = store.migrate_session_directories()

    assert result.issues == ()
    assert result.legacy_session_ids == ()
    assert store.session_dir(alpha.id) == store.sessions_root / "Alpha"
    assert store.session_dir(beta.id) == store.sessions_root / "Beta"
    assert store.load_session(alpha.id).id == alpha.id
    assert store.load_session(alpha.id).cli_session_id is None
    assert store.load_session(beta.id).cli_session_id is None


def test_migration_resumes_a_mixed_layout_after_interruption(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = registry.register("Resume migration", project_path)
    store = ProjectStore(project)
    alpha = session_config("a" * 32, "Alpha")
    beta = session_config("b" * 32, "Beta")
    first = create_legacy_session(store, alpha)
    create_legacy_session(store, beta)
    first.rename(store.sessions_root / "Alpha")
    store._invalidate_session_directory_cache()

    result = store.migrate_session_directories()

    assert result.complete
    assert store.session_dir(alpha.id).name == "Alpha"
    assert store.session_dir(beta.id).name == "Beta"


def test_invalid_or_duplicate_legacy_names_block_renames_but_stay_loadable(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = registry.register("Blocked migration", project_path)
    store = ProjectStore(project)
    alpha = session_config("a" * 32, "bad/name")
    beta = session_config("b" * 32, "bad\\name")
    beta.cli_session_id = "legacy-beta-resume"
    create_legacy_session(store, alpha)
    create_legacy_session(store, beta)

    blocked = store.migrate_session_directories()

    assert {issue.session_id for issue in blocked.issues} == {alpha.id, beta.id}
    assert store.load_session(alpha.id).name == "bad/name"
    assert store.load_session(beta.id).name == "bad\\name"
    assert (store.sessions_root / alpha.id).is_dir()
    assert (store.sessions_root / beta.id).is_dir()

    resolved = store.set_legacy_session_name(beta.id, "Beta")

    assert not resolved.complete
    assert resolved.legacy_session_ids == (alpha.id,)
    assert {issue.session_id for issue in resolved.issues} == {alpha.id}
    assert store.session_dir(alpha.id).name == alpha.id
    assert store.session_dir(beta.id).name == "Beta"
    assert store.load_session(beta.id).name == "Beta"
    assert store.load_session(beta.id).cli_session_id is None

    completed = store.set_legacy_session_name(alpha.id, "Alpha")

    assert completed.complete
    assert store.session_dir(alpha.id).name == "Alpha"


def test_registry_rebinds_the_same_project_identity_at_a_new_path(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    original = tmp_path / "original"
    original.mkdir()
    project = registry.register("Movable", original)
    moved = tmp_path / "moved"
    original.rename(moved)

    preview = registry.preview_rebind(project.id, moved)
    rebound = registry.rebind(project.id, moved)

    assert preview.path == str(moved.resolve())
    assert rebound.id == project.id
    assert rebound.name == project.name
    assert rebound.created_at == project.created_at
    assert registry.get(project.id).path == str(moved.resolve())


def test_rebind_rejects_wrong_identity_duplicate_and_symlinked_metadata(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    first_path = tmp_path / "first"
    second_path = tmp_path / "second"
    first_path.mkdir()
    second_path.mkdir()
    first = registry.register("First", first_path)
    second = registry.register("Second", second_path)
    before = registry.get(first.id)

    wrong = tmp_path / "wrong"
    shutil.copytree(second_path, wrong)
    with pytest.raises(ConflictError, match="different project identity"):
        registry.rebind(first.id, wrong)
    with pytest.raises(ConflictError, match="already registered"):
        registry.rebind(first.id, second_path)

    copied = tmp_path / "copied"
    shutil.copytree(first_path, copied)
    metadata = copied / ".delibra"
    real_metadata = copied / "real-metadata"
    metadata.rename(real_metadata)
    metadata.symlink_to(real_metadata, target_is_directory=True)
    with pytest.raises(OwnershipError, match="not an owned directory"):
        registry.rebind(first.id, copied)

    assert registry.get(first.id) == before
    assert registry.get(second.id).path == str(second_path.resolve())


def test_rebind_keeps_relative_round_artifacts_readable(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    original = tmp_path / "original"
    original.mkdir()
    project = registry.register("Portable metadata", original)
    store = ProjectStore(project)
    config = session_config("a" * 32, "Researcher")
    store.create_session(config)
    config = store.load_session(config.id)
    config.rounds.append(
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
            source=SourceDescriptor(
                type="pass",
                from_session="b" * 32,
                from_round=1,
                staged_file="inputs/round-01/source.md",
                source_sha256="f" * 64,
            ),
        )
    )
    store.save_session(config)
    rounds = store.rounds_dir(config.id)
    (rounds / "round-01.prompt.md").write_text(
        "Portable prompt",
        encoding="utf-8",
    )
    (rounds / "round-01.md").write_text(
        "Portable output",
        encoding="utf-8",
    )
    moved = tmp_path / "moved"
    original.rename(moved)

    rebound = registry.rebind(project.id, moved)
    rebound_store = ProjectStore(rebound)
    loaded = rebound_store.load_session(config.id)
    staged = loaded.rounds[0].source.staged_file

    assert staged == "inputs/round-01/source.md"
    assert not Path(staged).is_absolute()
    assert rebound_store.load_round_artifact(
        config.id,
        1,
        "prompt",
        1_024,
    ) == b"Portable prompt"
    assert rebound_store.load_round_artifact(
        config.id,
        1,
        "output",
        1_024,
    ) == b"Portable output"


def test_registry_rebind_rejects_the_current_canonical_path(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = registry.register("Already bound", project_path)
    before = registry.get(project.id)

    with pytest.raises(ConflictError, match="already bound to this path"):
        registry.preview_rebind(project.id, project_path / ".")

    assert registry.get(project.id) == before


def test_relocation_clear_cannot_recover_a_stale_native_id(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = registry.register("Relocation recovery", project_path)
    store = ProjectStore(project)
    config = session_config("a" * 32, "Researcher")
    config.cli_session_id = "stale-native"
    store.create_session(config)

    assert store.clear_native_session_ids_for_relocation() == 1

    config_path = store.session_dir(config.id) / "config.json"
    backup = json.loads(
        config_path.with_name("config.json.bak").read_text(encoding="utf-8")
    )
    assert backup["cli_session_id"] is None
    config_path.write_text("{", encoding="utf-8")
    recovered = ProjectStore(project).load_session(config.id)
    assert recovered.cli_session_id is None


def test_legacy_migration_cannot_recover_a_stale_native_id(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = registry.register("Migration recovery", project_path)
    store = ProjectStore(project)
    config = session_config("a" * 32, "Researcher")
    config.cli_session_id = "stale-native"
    create_legacy_session(store, config)

    assert store.migrate_session_directories().complete

    config_path = store.session_dir(config.id) / "config.json"
    config_path.write_text("{", encoding="utf-8")
    recovered = ProjectStore(project).load_session(config.id)
    assert recovered.name == "Researcher"
    assert recovered.cli_session_id is None


def test_permanent_name_backup_keeps_the_whole_project_loadable(
    tmp_path: Path,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = registry.register("Permanent-name recovery", project_path)
    store = ProjectStore(project)
    healthy = session_config("b" * 32, "Healthy")
    store.create_session(healthy)
    legacy = session_config("a" * 32, "bad/name")
    legacy.cli_session_id = "stale-native"
    create_legacy_session(store, legacy)

    store.set_legacy_session_name(legacy.id, "Archivist")

    config_path = store.session_dir(legacy.id) / "config.json"
    config_path.write_text("{", encoding="utf-8")
    reopened = ProjectStore(project)
    sessions = reopened.list_sessions()
    assert [session.name for session in sessions] == ["Archivist", "Healthy"]
    assert reopened.load_session(legacy.id).cli_session_id is None


def test_recovery_pair_replaces_backup_before_current(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = RegistryStore(tmp_path / "home")
    project_path = tmp_path / "project"
    project_path.mkdir()
    project = registry.register("Write order", project_path)
    store = ProjectStore(project)
    config = session_config("a" * 32, "Researcher")
    config.cli_session_id = "stale-native"
    store.create_session(config)
    observed: list[str] = []
    real_atomic_write_bytes = atomic_write_bytes

    def recording_write(path: Path, contents: bytes, *, mode: int = 0o600) -> None:
        if path.name in {"config.json", "config.json.bak"}:
            observed.append(path.name)
        real_atomic_write_bytes(path, contents, mode=mode)

    monkeypatch.setattr("app.storage.atomic_write_bytes", recording_write)

    store.clear_native_session_ids_for_relocation()

    assert observed[-2:] == ["config.json.bak", "config.json"]


def test_coding_policy_defaults_and_persists(tmp_path: Path) -> None:
    registry = RegistryStore(tmp_path / "home")
    (tmp_path / "p").mkdir()
    store = ProjectStore(registry.register("P", tmp_path / "p"))
    assert store.coding_policy().enabled is False
    store.set_coding_enabled(True)
    store.set_network_allowlist(["pypi.org"])
    reloaded = ProjectStore(registry.get(store.project.id)).coding_policy()
    assert reloaded.enabled is True
    assert reloaded.network_allowlist == ["pypi.org"]


def test_tampered_coding_settings_fail_closed(tmp_path: Path) -> None:
    registry = RegistryStore(tmp_path / "home")
    (tmp_path / "p").mkdir()
    store = ProjectStore(registry.register("P", tmp_path / "p"))
    manifest = json.loads(store.manifest_path.read_text())
    manifest["coding"] = {"enabled": "yes"}
    store.manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(OwnershipError):
        store.coding_policy()


def test_chat_skills_are_saved_apart_from_build_skills(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    store = ProjectStore(RegistryStore(tmp_path / "home").register("Alpha", project_dir))
    skill = tmp_path / "s" / "vi-humanize" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# vi\n")

    assert store.chat_skills() == []
    assert store.set_chat_skills([str(skill)]) == [str(skill)]
    assert store.chat_skills() == [str(skill)]
    assert store.coding_policy().guidance_skills == []
    with pytest.raises(StorageError, match="must be an absolute path to a .md file"):
        store.set_chat_skills(["relative.md"])
    assert store.set_chat_skills([]) == []


def test_chat_skills_are_refused_where_claude_rules_cannot_reach_the_project(tmp_path: Path) -> None:
    project_dir = tmp_path / "a,b" / "project"
    project_dir.mkdir(parents=True)
    store = ProjectStore(RegistryStore(tmp_path / "home").register("Alpha", project_dir))
    skill = tmp_path / "s" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# vi\n")

    with pytest.raises(StorageError, match="^This project's path has characters Claude's read rules"):
        store.set_chat_skills([str(skill)])
    assert store.set_chat_skills([]) == []


def test_the_global_instruction_is_on_unless_a_project_switches_it_off(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    store = ProjectStore(RegistryStore(tmp_path / "home").register("Global", project_dir))

    assert store.use_global_instruction() is True
    assert store.set_use_global_instruction(False) is False
    assert store.use_global_instruction() is False
    assert json.loads(store.manifest_path.read_text())["use_global_instruction"] is False
    store.set_use_global_instruction(True)
    assert store.use_global_instruction() is True


def test_a_non_boolean_global_instruction_switch_is_refused(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    store = ProjectStore(RegistryStore(tmp_path / "home").register("Global", project_dir))

    with pytest.raises(StorageError, match="must be true or false"):
        store.set_use_global_instruction("yes")  # type: ignore[arg-type]
    manifest = json.loads(store.manifest_path.read_text())
    manifest["use_global_instruction"] = "no"
    store.manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(OwnershipError, match="global instruction setting is invalid"):
        store.use_global_instruction()


def test_ensure_project_subdirectory_creates_nested_missing_directories(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)

    created = ensure_project_subdirectory(project, "src/api/v1")

    assert created == project / "src" / "api" / "v1"
    assert created.is_dir()
    # Idempotent on an existing directory.
    assert ensure_project_subdirectory(project, "src/api/v1") == created


@pytest.mark.parametrize("kind", ["intermediate-symlink", "leaf-symlink", "file"])
def test_ensure_project_subdirectory_refuses_symlink_or_file_in_the_path(
    tmp_path: Path,
    kind: str,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    if kind == "intermediate-symlink":
        (project / "src").symlink_to(outside, target_is_directory=True)
    elif kind == "leaf-symlink":
        (project / "src").mkdir()
        (project / "src" / "api").symlink_to(outside, target_is_directory=True)
    else:
        (project / "src").write_text("not a directory", encoding="utf-8")

    with pytest.raises(StorageError, match="src/api"):
        ensure_project_subdirectory(project, "src/api")

    assert list(outside.iterdir()) == []


def test_ensure_project_subdirectory_creates_nothing_under_unsafe_project_path(
    tmp_path: Path,
) -> None:
    project = tmp_path / "pro,ject"
    project.mkdir()

    with pytest.raises(StorageError, match="unsafe"):
        ensure_project_subdirectory(project, "src")

    assert not (project / "src").exists()


@pytest.mark.parametrize("relative", [".delibra/x", ".git", "src/../up"])
def test_ensure_project_subdirectory_keeps_reserved_and_traversal_refusals(
    tmp_path: Path,
    relative: str,
) -> None:
    project = tmp_path / "project"
    project.mkdir()

    with pytest.raises(StorageError):
        ensure_project_subdirectory(project, relative)

    assert list(project.iterdir()) == []


def test_session_create_missing_flag_is_backward_compatible_and_strict() -> None:
    legacy_data = make_session().to_dict()
    legacy_data.pop("create_missing_writable_roots", None)
    legacy = SessionConfig.from_dict(legacy_data)
    assert legacy.create_missing_writable_roots is False

    legacy.create_missing_writable_roots = True
    assert SessionConfig.from_dict(legacy.to_dict()).create_missing_writable_roots is True

    for invalid in (None, "true", 1):
        invalid_data = legacy.to_dict()
        invalid_data["create_missing_writable_roots"] = invalid
        with pytest.raises(TypeError, match="create_missing_writable_roots"):
            SessionConfig.from_dict(invalid_data)


def test_project_create_missing_flag_is_strict_in_the_manifest(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    assert store.create_missing_writable_roots() is False

    manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
    manifest["create_missing_writable_roots"] = "yes"
    atomic_write_json(store.manifest_path, manifest)

    with pytest.raises(OwnershipError, match="project writable roots"):
        store.create_missing_writable_roots()


def test_set_writable_roots_creates_missing_only_when_asked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)

    with pytest.raises(StorageError, match="out/logs"):
        store.set_writable_roots(["out/logs"])
    assert not (project_dir / "out").exists()
    assert store.effective_writable_roots() == []

    assert store.set_writable_roots(["out/logs"], create_missing=True) == ["out/logs"]
    assert (project_dir / "out" / "logs").is_dir()
    assert store.create_missing_writable_roots() is True

    # Changing only the flag persists it without rescanning agents.
    def no_scan(*_args, **_kwargs):
        raise AssertionError("flag-only change must not scan sessions")

    monkeypatch.setattr(ProjectStore, "_scan_session_directories", no_scan)
    store.set_writable_roots(["out/logs"], create_missing=False)
    assert store.create_missing_writable_roots() is False


def test_prepare_session_writable_roots_recreates_only_flagged_lists(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = RegistryStore(tmp_path / "home").register("Alpha", project_dir)
    store = ProjectStore(project)
    store.set_writable_roots(["shared"], create_missing=True)
    config = make_session()
    config.writable_roots = store.validate_session_writable_roots(
        ["mine"], create_missing=True
    )
    config.create_missing_writable_roots = True
    store.create_session(config)
    (project_dir / "shared").rmdir()
    (project_dir / "mine").rmdir()

    assert store.prepare_session_writable_roots(config.id) == (
        project_dir / "mine",
        project_dir / "shared",
    )

    # The agent's flag does not create project roots, nor the reverse.
    (project_dir / "shared").rmdir()
    store.set_writable_roots(["shared"], create_missing=True)
    (project_dir / "shared").rmdir()
    manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
    manifest["create_missing_writable_roots"] = False
    atomic_write_json(store.manifest_path, manifest)
    with pytest.raises(StorageError, match="shared"):
        store.prepare_session_writable_roots(config.id)
    assert not (project_dir / "shared").exists()

    config = store.load_session(config.id)
    config.create_missing_writable_roots = False
    store.save_session(config)
    (project_dir / "mine").rmdir()
    store.set_writable_roots([], create_missing=True)
    with pytest.raises(StorageError, match="mine"):
        store.prepare_session_writable_roots(config.id)
    assert not (project_dir / "mine").exists()


def test_resolve_writable_root_names_a_missing_directory_and_the_tick(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)

    with pytest.raises(StorageError) as raised:
        resolve_project_subdirectory(project, "src/api")

    assert str(raised.value) == (
        "writable root 'src/api' does not exist; tick "
        "\"Create directories that don't exist\" to have Delibra create it"
    )


def _reset_store(tmp_path: Path) -> ProjectStore:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    return ProjectStore(RegistryStore(tmp_path / "home").register("Reset", project_dir))


def test_allocate_round_continues_after_the_context_baseline(tmp_path: Path) -> None:
    store = _reset_store(tmp_path)
    config = store.create_session(make_session())
    config.context_baseline_round = 7
    store.save_session(config)

    assert store.allocate_round(config.id) == 8


def test_clear_session_history_empties_rounds_workspace_and_context(tmp_path: Path) -> None:
    store = _reset_store(tmp_path)
    config = make_session()
    config.cli_session_id = "native"
    store.create_session(config)
    rounds = store.rounds_dir(config.id)
    (rounds / "round-03.md").write_text("Old", encoding="utf-8")
    workspace = store.workspace_dir(config.id)
    (workspace / "inputs" / "round-03").mkdir()
    (workspace / "inputs" / "round-03" / "a.txt").write_text("A", encoding="utf-8")
    (workspace / "scratch.md").write_text("S", encoding="utf-8")
    store.context_dir(config.id).mkdir()
    (store.context_dir(config.id) / "summary.md").write_text("Sum", encoding="utf-8")
    chat_history = store.session_dir(config.id) / "notes-history.json"
    chat_history.write_text("{}", encoding="utf-8")

    cleared = store.clear_session_history(config.id)

    assert list(rounds.iterdir()) == []
    assert sorted(item.name for item in workspace.iterdir()) == [".tmp", "inputs"]
    assert list((workspace / "inputs").iterdir()) == []
    assert not store.context_dir(config.id).exists()
    assert chat_history.exists()  # chat notes are ChatNoteStore.clear's job
    saved = store.load_session(config.id)
    assert saved == cleared
    assert saved.rounds == []
    assert saved.cli_session_id is None
    assert saved.context_summary is None
    assert saved.context_observation is None
    assert saved.context_baseline_round == 3
    assert store.allocate_round(config.id) == 4


def test_clear_session_history_refuses_a_running_agent(tmp_path: Path) -> None:
    store = _reset_store(tmp_path)
    config = store.create_session(make_session())
    (store.rounds_dir(config.id) / "round-01.md").write_text("Keep", encoding="utf-8")
    config.status = "running"
    store.save_session(config)

    with pytest.raises(ConflictError):
        store.clear_session_history(config.id)

    assert (store.rounds_dir(config.id) / "round-01.md").exists()


def test_reset_settings_keeps_identity_and_resource_records_only(tmp_path: Path) -> None:
    store = _reset_store(tmp_path)
    (store.project_path / "docs").mkdir()
    store.set_writable_roots(["docs"])
    store.set_use_global_instruction(False)
    store.set_coding_env(
        CodingEnvState(
            status="ready", tool="venv", python="3.12.13",
            created_by_delibra=True, updated_at="t",
        )
    )
    before = load_json_recover(store.manifest_path)

    store.reset_settings()

    after = load_json_recover(store.manifest_path)
    assert set(after) == {"format", "id", "created_at", "name", "coding"}
    assert {key: after[key] for key in ("format", "id", "created_at", "name")} == {
        key: before[key] for key in ("format", "id", "created_at", "name")
    }
    policy = store.coding_policy()
    assert policy.enabled is False
    assert policy.env == CodingPolicy.from_manifest(before).env
    assert policy.docker == CodingPolicy.from_manifest(before).docker
    assert store.use_global_instruction() is True
    assert store.effective_writable_roots() == []
    backup = store.manifest_path.with_name("manifest.json.bak")
    assert json.loads(backup.read_text(encoding="utf-8")) == after


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (lambda store: store.set_coding_env(CodingEnvState(status="creating", updated_at="t")),
         "Python environment is being created"),
        (lambda store: store.set_coding_docker(DockerPolicy(enabled=True, status="preparing", updated_at="t")),
         "Docker is preparing"),
    ],
)
def test_reset_settings_waits_for_env_and_docker_work(tmp_path: Path, setup, message: str) -> None:
    store = _reset_store(tmp_path)
    store.set_use_global_instruction(False)
    setup(store)

    with pytest.raises(ConflictError, match=message):
        store.reset_settings()

    assert store.use_global_instruction() is False


# P4 review round 1, M3/L1: the registry's orphaned VMs.


def _orphan_registry(tmp_path: Path, orphans: list[object]) -> RegistryStore:
    registry = RegistryStore(tmp_path / "home")
    document = json.loads(registry.path.read_text())
    document["orphaned_vms"] = orphans
    registry.path.write_text(json.dumps(document))
    return registry


def test_a_stale_orphan_claim_changes_nothing(tmp_path: Path) -> None:
    from app.coding import lima_instance_name

    instance = lima_instance_name("a" * 32)
    registry = _orphan_registry(tmp_path, [{"instance": instance, "state": "orphaned", "project_name": "A"}])
    claim = registry.claim_orphan(instance)

    registry.finish_orphan(instance, "0" * 16, deleted=True)  # not the claimant

    assert registry.orphaned_vms() == [
        {"instance": instance, "state": "deleting", "project_name": "A", "claim": claim}
    ]
    registry.finish_orphan(instance, claim, deleted=False)
    assert registry.orphaned_vms() == [{"instance": instance, "state": "orphaned", "project_name": "A"}]


def test_unregister_with_a_vm_claim_replaces_the_projects_orphan_entry(tmp_path: Path) -> None:
    from app.coding import lima_instance_name

    project_dir = tmp_path / "alpha"
    project_dir.mkdir()
    registry = RegistryStore(tmp_path / "home")
    project = registry.register("Alpha", project_dir)
    instance = lima_instance_name(project.id)
    document = json.loads(registry.path.read_text())
    document["orphaned_vms"] = [{"instance": instance, "state": "orphaned", "project_name": "Old"}]
    registry.path.write_text(json.dumps(document))

    registry.unregister(project.id, vm_claim="1" * 16)

    assert registry.orphaned_vms() == [
        {"instance": instance, "state": "deleting", "project_name": "Alpha", "claim": "1" * 16}
    ]


def test_an_invalid_orphan_entry_is_skipped_and_never_blocks_the_registry(tmp_path: Path, caplog) -> None:
    from app.coding import lima_instance_name

    good = {"instance": lima_instance_name("b" * 32), "state": "orphaned", "project_name": "B"}
    registry = _orphan_registry(tmp_path, [{"instance": "not-a-vm", "state": "orphaned"}, good])
    project_dir = tmp_path / "alpha"
    project_dir.mkdir()

    assert registry.orphaned_vms() == [good]
    project = registry.register("Alpha", project_dir)  # a registry write still works
    registry.unregister(project.id)
    assert registry.orphaned_vms() == [good]
    assert "invalid orphaned VM entry" in caplog.text


@pytest.mark.parametrize("stored, read", [("files", "files"), ("mcp", "mcp"), ("other", None), (3, None), (None, None)])
def test_the_native_session_channel_reads_strictly(stored, read) -> None:
    # MCP step 2 (R16): the channel a native session started with; anything else reads as unknown.
    data = {"id": "b" * 32, "name": "r", "agent": "codex", "model": "m", "effort": "high",
            "role_instructions": "", "cli_session_id": "x", "status": "idle",
            "created_at": "2026-12-18T00:00:00Z", "cli_session_channel": stored}
    config = SessionConfig.from_dict(data)
    assert config.cli_session_channel == read
    assert SessionConfig.from_dict(config.to_dict()).cli_session_channel == read
