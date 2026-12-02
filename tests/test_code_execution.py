from __future__ import annotations

import random
from pathlib import Path

import pytest

from app import code_execution as ce
from app.models import SessionConfig
from app.storage import ProjectStore, RegistryStore, StorageError


@pytest.fixture
def project_store(tmp_path: Path) -> ProjectStore:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    store = ProjectStore(RegistryStore(tmp_path / "home").register("Alpha", project_dir))
    store.create_session(
        SessionConfig(
            id="a" * 32, name="Alpha", agent="claude", model="haiku", effort="low",
            role_instructions="", cli_session_id=None, status="idle",
            created_at="2026-11-24T00:00:00Z", rounds=[],
        )
    )
    return store


@pytest.mark.parametrize(
    "bad", [".env", ".env.local", ".ENVRC", ".github/workflows", ".claude", "CLAUDE.md", ".git", ".delibra/x", ""]
)
def test_request_only_and_reserved_names_are_refused(bad: str) -> None:
    with pytest.raises(StorageError):
        ce.normalize_code_roots([bad])


def test_request_only_refusal_names_the_entry() -> None:
    with pytest.raises(StorageError, match=r"'\.env' needs an agent request; it cannot be a default root"):
        ce.normalize_code_roots(["figures", ".env"])


def test_normalize_code_roots_holds_its_contract_on_generated_input() -> None:
    alphabet = ["a", "b", ".", "/", "env", ".env", ".git", "..", " ", "\n", "*", "é", "CLAUDE.md", "x-1"]
    generator = random.Random(20261124)
    for _ in range(2000):
        values = ["".join(generator.choice(alphabet) for _ in range(generator.randint(0, 5)))
                  for _ in range(generator.randint(0, 4))]
        try:
            roots = ce.normalize_code_roots(values)
        except StorageError:
            continue
        assert roots == sorted(roots)
        for root in roots:
            assert not ce.request_only(root)
            assert root.split("/")[0].casefold() not in {".git", ".delibra", ".hg", ".svn"}
            assert ".." not in root.split("/")


def test_built_in_defaults_are_valid_and_absent_config_uses_them(tmp_path: Path) -> None:
    assert ce.normalize_code_roots(list(ce.BUILT_IN_DEFAULT_ROOTS)) == sorted(ce.BUILT_IN_DEFAULT_ROOTS)
    assert ce.global_code_roots(tmp_path) == sorted(ce.BUILT_IN_DEFAULT_ROOTS)
    ce.set_global_code_roots(tmp_path, ["figures", "data"])
    assert ce.global_code_roots(tmp_path) == ["data", "figures"]


def test_project_override_round_trips_and_survives_other_policy_saves(project_store: ProjectStore) -> None:
    assert project_store.code_roots_override() is None
    project_store.set_code_roots_override(["figures", "data/raw"])
    project_store.set_coding_enabled(True)
    project_store.set_network_allowlist(["pypi.org"])
    assert project_store.code_roots_override() == ["data/raw", "figures"]
    project_store.set_code_roots_override(None)
    assert project_store.code_roots_override() is None


def test_scope_grants_only_existing_entries(project_store: ProjectStore) -> None:
    root = project_store.project_path
    (root / "figures").mkdir()
    (root / "pyproject.toml").write_text("")
    config = project_store.load_session(project_store.list_sessions()[0].id)
    scope = ce.code_scope(project_store, config, ["figures", "pyproject.toml", "data"])
    assert scope.dirs == (root / "figures",)
    assert scope.files == (root / "pyproject.toml",)
    assert scope.missing == ("data",)


def test_scope_uses_the_project_override_and_skips_entries_under_agent_roots(
    project_store: ProjectStore,
) -> None:
    root = project_store.project_path
    for name in ("src/gen", "figures", "data"):
        (root / name).mkdir(parents=True)
    config = project_store.load_session("a" * 32)
    config.writable_roots = ["src"]
    project_store.save_session(config)
    project_store.set_code_roots_override(["src/gen", "data"])
    scope = ce.code_scope(project_store, config, ["figures"])
    assert scope.dirs == (root / "data", root / "src")
    assert scope.files == ()


def test_reason_names_the_project_switch(project_store: ProjectStore) -> None:
    config = project_store.load_session("a" * 32)
    assert ce.code_execution_reason(project_store, config) == "the project does not allow code execution"
    project_store.set_coding_enabled(True)
    assert ce.code_execution_reason(project_store, config) == "the Python environment is not ready"


def test_scope_always_grants_the_environment_folder(project_store: ProjectStore) -> None:
    from app.coding import CodingEnvState

    root = project_store.project_path
    (root / ".venv" / "bin").mkdir(parents=True)
    project_store.set_coding_env(CodingEnvState(status="ready", tool="uv", dir=".venv"))
    config = project_store.load_session("a" * 32)
    assert ce.code_scope(project_store, config, []).dirs == (root / ".venv",)


def test_the_note_names_every_path_absolutely(tmp_path: Path) -> None:
    from app.prompts import BUILT_IN

    project = tmp_path / "project"
    scope = ce.CodeScope((project / "figures", project / ".venv"), (project / "pyproject.toml",), ("data",))
    spool, view = tmp_path / "ws" / "requests" / "outbox", project / ".delibra" / "requests.json"
    text = ce.render_code_execution_note(
        BUILT_IN, project=project, env=project / ".venv", scope=scope, hosts=("pypi.org",),
        request_spool=spool, requests_view=view, commit_spool=spool.parent.parent / "commits" / "outbox",
        commit_results=spool.parent.parent / "commits" / "results")
    assert f"the project is at {project}." in text
    assert f"({project / '.venv'})" in text
    assert f"{project / 'figures'}, {project / '.venv'}, {project / 'pyproject.toml'}." in text
    assert "reach only: pypi.org;" in text
    assert f"write one new JSON file in {spool}/ named like r1.json" in text
    assert f"Decisions appear in {view};" in text
    empty = ce.render_code_execution_note(
        BUILT_IN, project=project, env=project / ".venv", scope=ce.CodeScope((), (), ()), hosts=(),
        request_spool=spool, requests_view=view, commit_spool=spool.parent.parent / "commits" / "outbox",
        commit_results=spool.parent.parent / "commits" / "results")
    assert "these places: nothing else." in empty and "reach only: no hosts;" in empty


@pytest.mark.parametrize("bad", ["/abs", "../x", "a/../b", ".git/x", ".delibra/env", ".env", ".env.py",
                                 ".github/env", ".claude", "CLAUDE.md", "a*b", "a\nb"])
def test_an_environment_folder_follows_the_project_path_rules(bad: str) -> None:
    with pytest.raises(StorageError):
        ce.normalize_env_folder(bad)


def test_an_environment_folder_is_canonical_and_empty_means_detect() -> None:
    assert ce.normalize_env_folder(" pyenv/./py312/ ") == "pyenv/py312"
    assert ce.normalize_env_folder("   ") is None


@pytest.mark.parametrize(("env", "downloads", "clash"), [
    ("pyenv/py312", "pyenv/py312/raw", True),
    ("docs/raw/env", "docs/raw", True),
    ("pyenv", "pyenv", True),
    ("pyenv/py312", "docs/source/raw", False),
    ("Pyenv", "pyenv/raw", True),
])
def test_the_environment_and_download_folders_never_overlap(env: str, downloads: str, clash: bool) -> None:
    from app.coding import CodingEnvState, CodingPolicy, DownloadPolicy

    policy = CodingPolicy(env=CodingEnvState(dir=env), downloads=DownloadPolicy(folder=downloads))
    assert (ce.folder_conflict(policy) is not None) is clash


def test_scope_filters_request_only_entries_and_skips_symlinked_defaults(project_store: ProjectStore) -> None:
    from app.coding import CodingPolicy

    root = project_store.project_path
    (root / "figures").mkdir()
    (root / ".env").write_text("SECRET=1")
    outside = root.parent / "outside"
    outside.mkdir()
    (root / "data").symlink_to(outside)
    policy = project_store.coding_policy()
    # A manifest edited by hand: never through the Settings form (R1-R9).
    project_store.replace_coding_policy(CodingPolicy.from_manifest({"coding": {**policy.to_dict(),
                                                                               "code_roots": [".env", "figures", "data"]}}))
    config = project_store.load_session("a" * 32)

    scope = ce.code_scope(project_store, config, [])

    assert scope.dirs == (root / "figures",) and scope.files == ()
    assert scope.skipped == ("data: code root 'data' is a symlink",)
