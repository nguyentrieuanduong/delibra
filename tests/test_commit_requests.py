"""Commit requests (P2 Task 6), against real throwaway Git repositories."""

from __future__ import annotations

import json
import os
import random
import subprocess
from pathlib import Path

import pytest

from app import commit_requests as cr


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Only this repository's own config: the machine's global identity and hooks never leak in.
    # By HOME, not GIT_CONFIG_*: Delibra drops inherited GIT_* variables when it runs git.
    home = tmp_path / "git-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Tester")
    git(root, "config", "user.email", "tester@example.com")
    (root / "README.md").write_text("readme\n")
    git(root, "add", "README.md")
    git(root, "commit", "-qm", "init")
    (root / "scripts").mkdir()
    return root


def scripts_scope(repo: Path) -> cr.Scope:
    return cr.Scope(dirs=(repo / "scripts",), files=())


async def run(repo: Path, raw: bytes, scope: cr.Scope | None = None, auto_id: str | None = None) -> cr.CommitResult:
    return await cr.handle(repo, raw, scope=scope or scripts_scope(repo), agent="Alpha", auto_id=auto_id)


@pytest.mark.asyncio
async def test_commits_exactly_the_listed_paths_and_leaves_user_staging(repo: Path) -> None:
    (repo / "scripts/a.py").write_text("a")
    (repo / "scripts/b.py").write_text("b")
    (repo / "notes.txt").write_text("user")
    git(repo, "add", "notes.txt")
    result = await cr.execute(repo, cr.parse(b'{"message":"Add a\\n\\nBody","paths":["scripts/a.py"]}'),
                              scope=scripts_scope(repo), agent="Alpha", auto_id="f" * 32)
    assert (result.status, result.subject, result.files) == ("committed", "Add a", 1)
    assert result.commit == git(repo, "rev-parse", "HEAD").strip()
    assert git(repo, "show", "--name-only", "--format=", "HEAD").split() == ["scripts/a.py"]
    assert "notes.txt" in git(repo, "diff", "--cached", "--name-only")
    assert "scripts/b.py" in git(repo, "status", "--porcelain")
    body = git(repo, "log", "-1", "--format=%B")
    assert "Delibra-Agent: Alpha" in body and f"Delibra-Auto-Run: {'f' * 32}" in body and "Body" in body


@pytest.mark.asyncio
async def test_hooks_never_run(repo: Path) -> None:
    for name in ("pre-commit", "commit-msg", "post-commit", "prepare-commit-msg"):
        hook = repo / ".git/hooks" / name
        hook.write_text(f"#!/bin/sh\ntouch {repo}/HOOK_{name}\nexit 1\n")
        hook.chmod(0o755)
    git(repo, "config", "core.hooksPath", ".git/hooks")
    (repo / "scripts/a.py").write_text("a")
    result = await run(repo, b'{"message":"Add a","paths":["scripts/a.py"]}')
    assert result.status == "committed", result.reason
    assert not list(repo.glob("HOOK_*"))


@pytest.mark.parametrize("raw,reason", [
    (b'{"message":"x","paths":["README.md"]}', "outside your write scope"),
    (b'{"message":"x","paths":[".git/config"]}', "can never be committed"),
    (b'{"message":"x","paths":["scripts/sub/.git/config"]}', "can never be committed"),
    (b'{"message":"x","paths":[".delibra/x"]}', "can never be committed"),
    (b'{"message":"","paths":["scripts/a.py"]}', "message"),
    (b'{"message":"x","paths":["../outside"]}', "path"),
    (b'{"message":"x","paths":["/etc/passwd"]}', "path"),
    (b'{"message":"x","paths":[]}', "paths"),
    (b'not json', "JSON"),
    (b'{"message":"x","paths":["scripts"]}', "list files, not directories"),
    (b'{"message":"x","paths":["scripts/*.py"]}', "did not match"),
])
@pytest.mark.asyncio
async def test_refusals(repo: Path, raw: bytes, reason: str) -> None:
    (repo / "scripts/a.py").write_text("a")
    head = git(repo, "rev-parse", "HEAD")
    result = await run(repo, raw)
    assert result.status == "refused" and reason in (result.reason or ""), result.reason
    assert git(repo, "rev-parse", "HEAD") == head


@pytest.mark.asyncio
async def test_deletion_in_scope_commits(repo: Path) -> None:
    (repo / "scripts/a.py").write_text("a")
    git(repo, "add", "scripts/a.py")
    git(repo, "commit", "-qm", "track")
    (repo / "scripts/a.py").unlink()
    result = await run(repo, b'{"message":"Remove a","paths":["scripts/a.py"]}')
    assert result.status == "committed", result.reason
    assert "scripts/a.py" not in git(repo, "ls-files")


@pytest.mark.parametrize("env_dir", [".venv", "venv", "envs"])
@pytest.mark.asyncio
async def test_the_recorded_environment_is_never_committed(repo: Path, env_dir: str) -> None:
    # a tracked file inside the environment, which the agent's scope covers (P1a always grants it)
    (repo / env_dir / "bin").mkdir(parents=True)
    (repo / env_dir / "bin/tool").write_text("1")
    git(repo, "add", "-f", f"{env_dir}/bin/tool")
    git(repo, "commit", "-qm", "track")
    (repo / env_dir / "bin/tool").write_text("2")
    scope = cr.Scope(dirs=(repo / env_dir,), files=(), env_dir=env_dir)
    for deleting in (False, True):
        if deleting:
            (repo / env_dir / "bin/tool").unlink()
        result = await cr.execute(repo, cr.parse(json.dumps({"message": "x", "paths": [f"{env_dir}/bin/tool"]}).encode()),
                                  scope=scope, agent="Alpha", auto_id=None)
        assert result.status == "refused" and "environment" in (result.reason or "")


@pytest.mark.asyncio
async def test_the_download_folder_is_never_committed(repo: Path) -> None:
    (repo / "scripts/raw").mkdir()
    (repo / "scripts/raw/page.html").write_text("x")
    result = await run(repo, b'{"message":"x","paths":["scripts/raw/page.html"]}',
                       cr.Scope(dirs=(repo / "scripts",), files=(), excluded=("Scripts/raw",)))
    assert result.status == "refused" and "download" in (result.reason or "")


@pytest.mark.asyncio
async def test_a_file_root_is_committable_but_not_its_sibling(repo: Path) -> None:
    (repo / "pyproject.toml").write_text("[x]\n")
    (repo / "pyproject.lock").write_text("x\n")
    scope = cr.Scope(dirs=(), files=(repo / "pyproject.toml",))
    assert (await run(repo, b'{"message":"x","paths":["pyproject.lock"]}', scope)).status == "refused"
    assert (await run(repo, b'{"message":"x","paths":["pyproject.toml"]}', scope)).status == "committed"


@pytest.mark.asyncio
async def test_detached_head_refuses(repo: Path) -> None:
    git(repo, "checkout", "-q", "--detach")
    (repo / "scripts/a.py").write_text("a")
    result = await run(repo, b'{"message":"x","paths":["scripts/a.py"]}')
    assert result.status == "refused" and "detached" in (result.reason or "")


@pytest.mark.parametrize("state", ["MERGE_HEAD", "rebase-merge"])
@pytest.mark.asyncio
async def test_a_busy_repository_refuses(repo: Path, state: str) -> None:
    target = repo / ".git" / state
    target.mkdir() if state == "rebase-merge" else target.write_text(git(repo, "rev-parse", "HEAD"))
    (repo / "scripts/a.py").write_text("a")
    result = await run(repo, b'{"message":"x","paths":["scripts/a.py"]}')
    assert result.status == "refused" and "in progress" in (result.reason or "")


@pytest.mark.asyncio
async def test_a_configured_filter_refuses(repo: Path) -> None:
    git(repo, "config", "filter.lfs.clean", "touch FILTER_RAN")
    (repo / "scripts/a.py").write_text("a")
    result = await run(repo, b'{"message":"x","paths":["scripts/a.py"]}')
    assert result.status == "refused" and "filter" in (result.reason or "")
    assert not (repo / "FILTER_RAN").exists()


@pytest.mark.asyncio
async def test_missing_identity_refuses(repo: Path) -> None:
    git(repo, "config", "--unset", "user.email")
    (repo / "scripts/a.py").write_text("a")
    result = await run(repo, b'{"message":"x","paths":["scripts/a.py"]}')
    assert result.status == "refused" and "user.email" in (result.reason or "")


@pytest.mark.asyncio
async def test_a_project_below_the_worktree_root_refuses(repo: Path) -> None:
    sub = repo / "scripts"
    (sub / "a.py").write_text("a")
    result = await cr.execute(sub, cr.parse(b'{"message":"x","paths":["a.py"]}'),
                              scope=cr.Scope(dirs=(sub,), files=()), agent="Alpha", auto_id=None)
    assert result.status == "refused" and "worktree root" in (result.reason or "")


@pytest.mark.asyncio
async def test_nothing_to_commit_refuses(repo: Path) -> None:
    (repo / "scripts/a.py").write_text("a")
    assert (await run(repo, b'{"message":"x","paths":["scripts/a.py"]}')).status == "committed"
    result = await run(repo, b'{"message":"again","paths":["scripts/a.py"]}')
    assert result.status == "refused"


@pytest.mark.asyncio
async def test_the_budget_refuses_and_says_to_check_status(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cr, "COMMIT_BUDGET_SECONDS", 0.001)
    (repo / "scripts/a.py").write_text("a")
    result = await run(repo, b'{"message":"x","paths":["scripts/a.py"]}')
    assert result.status == "refused" and "git status" in (result.reason or "")


@pytest.mark.asyncio
async def test_git_is_never_taken_from_inside_the_project(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    planted = repo / "scripts" / "git"
    planted.write_text(f"#!/bin/sh\ntouch {repo}/PLANTED_RAN\nexit 0\n")
    planted.chmod(0o755)
    monkeypatch.setenv("PATH", f"{repo / 'scripts'}{os.pathsep}{os.environ['PATH']}")
    (repo / "scripts/a.py").write_text("a")
    result = await run(repo, b'{"message":"x","paths":["scripts/a.py"]}')
    assert result.status == "refused" and "inside the project" in (result.reason or "")
    assert not (repo / "PLANTED_RAN").exists()


@pytest.mark.parametrize("raw", [
    b'{"message":"' + b"x" * 201 + b'","paths":["a"]}',
    b'{"message":"' + b"x" * 5001 + b'","paths":["a"]}',
    b'{"message":"x","paths":' + json.dumps([f"f{i}" for i in range(1001)]).encode() + b"}",
    b'{"message":"x","paths":["a"],"amend":true}',
    b'{"message":"x\\u0000y","paths":["a"]}',
    b'{"message":"x","paths":[7]}',
    b'{"message":"x","paths":[""]}',
])
def test_parse_refuses_bad_files(raw: bytes) -> None:
    with pytest.raises(cr.CommitFileError):
        cr.parse(raw)


def test_parse_holds_its_contract_on_generated_input() -> None:
    generator = random.Random(20261202)
    values: list[object] = ["x", "", "a\nb", "scripts/a.py", "../a", "/a", ".git/x", 3, None, [], {}, "é", "x" * 300]
    for _ in range(3000):
        document: object = {
            generator.choice(["message", "paths", "other"]): generator.choice(values + [[generator.choice(values)]])
            for _ in range(generator.randint(0, 3))
        }
        if generator.random() < 0.1:
            document = generator.choice(values)
        raw = json.dumps(document).encode()
        if generator.random() < 0.05:
            raw = raw[: generator.randint(0, len(raw))]
        try:
            request = cr.parse(raw)
        except cr.CommitFileError:
            continue
        assert 1 <= len(request.message) <= cr.MESSAGE_MAX and 1 <= len(request.subject) <= cr.SUBJECT_MAX
        assert 1 <= len(request.paths) <= cr.PATHS_MAX
        assert all(path and not path.startswith("/") and ".." not in path.split("/") for path in request.paths)


def test_a_result_is_written_exclusively_and_never_through_a_symlink(tmp_path: Path) -> None:
    results = tmp_path / "ws" / "commits" / "results"
    results.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    (results / "planted.json").symlink_to(outside)
    result = cr.CommitResult("refused", reason="nope")
    assert cr.write_result(results, "c1.json", result) is True
    assert json.loads((results / "c1.json").read_text()) == {"status": "refused", "reason": "nope"}
    assert cr.write_result(results, "planted.json", result) is False and not outside.exists()
    assert cr.write_result(results, "c1.json", result) is False  # never replaced


@pytest.mark.asyncio
async def test_inherited_git_variables_never_redirect_a_commit(repo: Path, tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    git(elsewhere, "init", "-q", "-b", "main")
    # A server started from inside another repository's hook or shell.
    monkeypatch.setenv("GIT_DIR", str(elsewhere / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(elsewhere / ".git" / "index"))
    (repo / "scripts/a.py").write_text("a")
    result = await run(repo, b'{"message":"Add a","paths":["scripts/a.py"]}')
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_INDEX_FILE")
    assert result.status == "committed", result.reason
    assert git(repo, "show", "--name-only", "--format=", "HEAD").split() == ["scripts/a.py"]
    assert subprocess.run(["git", "-C", str(elsewhere), "rev-parse", "HEAD"], capture_output=True).returncode != 0


@pytest.mark.asyncio
async def test_both_trailers_share_the_last_paragraph(repo: Path) -> None:
    (repo / "scripts/a.py").write_text("a")
    result = await cr.execute(repo, cr.parse(b'{"message":"Add a\\n\\nBody","paths":["scripts/a.py"]}'),
                              scope=scripts_scope(repo), agent="Alpha", auto_id="f" * 32)
    assert result.status == "committed", result.reason
    trailers = git(repo, "log", "-1", "--format=%(trailers:only,unfold)").strip().splitlines()
    assert trailers == ["Delibra-Agent: Alpha", f"Delibra-Auto-Run: {'f' * 32}"]
    assert git(repo, "log", "-1", "--format=%B").startswith("Add a\n\nBody\n\n")


@pytest.mark.asyncio
async def test_a_commit_file_with_an_invalid_name_warns_and_is_removed(repo: Path, tmp_path: Path) -> None:
    import asyncio

    from app.questions import prepare_spool

    workspace = tmp_path / "ws"
    workspace.mkdir()
    spool = prepare_spool(workspace, "commits", "outbox")
    results = prepare_spool(workspace, "commits", "results")
    (spool / "my commit.json").write_text('{"message":"x","paths":["scripts/a.py"]}')
    turn = cr.CommitTurn(repo, spool, results, scope=scripts_scope(repo), agent="Alpha", auto_id=None,
                         lock=asyncio.Lock())
    await turn.harvest(final=False)
    assert (spool / "my commit.json").exists() and turn.warnings == []
    await turn.harvest(final=True)
    assert not (spool / "my commit.json").exists() and turn.commits == []
    assert turn.warnings == ["commit request my commit.json: ignored; name a commit file with letters, digits, "
                             "_ or - (at most 64) and .json"]
