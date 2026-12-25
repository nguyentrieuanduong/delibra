"""Commit requests (P2 Task 6), against real throwaway Git repositories."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random
import shutil
import subprocess
from pathlib import Path

import pytest

from app import commit_requests as cr
from tests.platform_marks import MAC


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def isolated_repository(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`root` as a repository with only its own config: the machine's identity, hooks and signing never
    leak in. By HOME, not GIT_CONFIG_*: Delibra drops inherited GIT_* variables when it runs git."""

    home = root.parent / "git-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Tester")
    git(root, "config", "user.email", "tester@example.com")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    isolated_repository(root, monkeypatch)
    (root / "README.md").write_text("readme\n")
    git(root, "add", "README.md")
    git(root, "commit", "-qm", "init")
    (root / "scripts").mkdir()
    return root


def isolated_commit(folder: Path) -> None:
    """A repository of its own in `folder`, with one commit."""

    git(folder, "init", "-q")
    git(folder, "-c", "user.name=x", "-c", "user.email=x@example.com", "commit", "-q", "--allow-empty", "-m", "nested")


def user_commit(repo: Path, message: str = "The user's") -> str:
    """The branch moves by plumbing, which does not wait for the index lock that Delibra holds."""

    sha = git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", message).strip()
    git(repo, "update-ref", "-m", f"commit: {message}", "HEAD", sha)
    return sha


def state_of(repo: Path) -> tuple[str, str, str]:
    return git(repo, "rev-parse", "HEAD"), git(repo, "ls-files", "-s"), git(repo, "status", "--porcelain")


def listing(paths: list[str]) -> bytes:
    return json.dumps({"message": "m", "paths": paths}).encode()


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


# The outcome of a commit whose Git was slow (MCP design, migration step 4, "Commit outcome").


async def add_a(repo: Path) -> cr.CommitResult:
    return await cr.execute(repo, cr.checked({"message": "Add a\n\nWhy", "paths": ["scripts/a.py"]}),
                            scope=scripts_scope(repo), agent="Alpha", auto_id=None)


def around_move(monkeypatch, *, before=lambda: None, after=lambda answer: None, moves: bool = True) -> None:
    """The last step, where Git moves the branch: `before()` runs once Git holds its locks, then Git moves
    it (unless not `moves`), then `after(answer)`; what that returns, if anything, is Git's answer."""

    real = cr.locked_head

    @contextlib.asynccontextmanager
    async def fake(*args, **kwargs):
        async with real(*args, **kwargs) as move:
            async def moved():
                before()
                answer = await move() if moves else None
                return after(answer) or answer
            yield moved

    monkeypatch.setattr(cr, "locked_head", fake)


def stall(monkeypatch, *, after: bool) -> None:
    """Git hangs on the last step: before it moves the branch, or after it."""

    real = cr.locked_head

    @contextlib.asynccontextmanager
    async def fake(*args, **kwargs):
        async with real(*args, **kwargs) as move:
            async def moved():
                if after:
                    await move()
                await asyncio.sleep(60)
            yield moved

    monkeypatch.setattr(cr, "locked_head", fake)
    monkeypatch.setattr(cr, "COMMIT_BUDGET_SECONDS", 1)


def before_locks(monkeypatch, action) -> None:
    """`action` runs once, after Delibra's last check of the branch and before Git locks it."""

    real, left = cr.locked_head, [action]

    @contextlib.asynccontextmanager
    async def fake(*args, **kwargs):
        if left:
            left.pop()()
        async with real(*args, **kwargs) as move:
            yield move

    monkeypatch.setattr(cr, "locked_head", fake)


@pytest.mark.asyncio
async def test_a_commit_that_happened_is_never_called_refused(repo, monkeypatch) -> None:
    (repo / "scripts/a.py").write_text("one")
    stall(monkeypatch, after=True)
    result = await add_a(repo)
    assert result.status == "committed" and result.commit == git(repo, "rev-parse", "HEAD").strip()


@pytest.mark.asyncio
async def test_a_commit_that_did_not_happen_is_refused(repo, monkeypatch) -> None:
    (repo / "scripts/a.py").write_text("one")
    stall(monkeypatch, after=False)
    result = await add_a(repo)
    assert result.status == "refused" and "no new commit" in result.reason


@pytest.mark.asyncio
async def test_someone_elses_commit_is_not_claimed_and_leaves_the_outcome_open(repo, monkeypatch) -> None:
    (repo / "scripts/a.py").write_text("one")
    lost_move(monkeypatch, lambda: user_commit(repo, "Add a"))  # the same subject
    result = await add_a(repo)
    assert result.status == "unknown" and result.commit is None


@pytest.mark.asyncio
async def test_two_scans_at_once_run_a_commit_file_once(repo, tmp_path) -> None:
    from app.questions import prepare_spool

    workspace = tmp_path / "ws"
    workspace.mkdir()
    spool, results = (prepare_spool(workspace, "commits", name) for name in ("outbox", "results"))
    (repo / "scripts/a.py").write_text("one")
    (spool / "c1.json").write_text('{"message":"Add a","paths":["scripts/a.py"]}')
    turn = cr.CommitTurn(repo, spool, results, scope=scripts_scope(repo), agent="Alpha", auto_id=None,
                         lock=asyncio.Lock())
    await asyncio.gather(turn.harvest(final=False), turn.harvest(final=True))
    assert len(turn.commits) == 1 and "sha" in turn.commits[0]


def after_commit(monkeypatch, action) -> None:
    """Git commits for real; then `action(answer)` runs, and what it returns, if anything, is Git's answer."""

    around_move(monkeypatch, after=action)


LOST_ANSWER = (124, "git command timed out")


def lost_move(monkeypatch, action=lambda: None, answer: tuple[int, str] = LOST_ANSWER) -> None:
    """Git lets go of its locks without moving the branch, `action` runs, and `answer` is all Delibra gets."""

    real = cr.locked_head

    @contextlib.asynccontextmanager
    async def fake(*args, **kwargs):
        async with real(*args, **kwargs):
            pass

        async def moved():
            action()
            return answer

        yield moved

    monkeypatch.setattr(cr, "locked_head", fake)


def failing(monkeypatch, command: str | None, answer: tuple[int, str]) -> None:
    """Every Git call with `command` (None: every call) fails with `answer`."""

    real = cr._git

    async def fake(root, *args, **kwargs):
        if command is None or command in args:
            return answer
        return await real(root, *args, **kwargs)

    monkeypatch.setattr(cr, "_git", fake)


@pytest.mark.asyncio
async def test_a_successful_commit_needs_no_further_answer_from_git(repo, monkeypatch) -> None:
    (repo / "scripts/a.py").write_text("one")
    after_commit(monkeypatch, lambda answer: failing(monkeypatch, None, LOST_ANSWER))
    result = await add_a(repo)
    assert (result.status, result.commit, result.files) == ("committed", git(repo, "rev-parse", "HEAD").strip(), 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", [False, True])
async def test_the_revision_is_found_below_a_commit_the_user_made_meanwhile(repo, monkeypatch, slow) -> None:
    (repo / "scripts/a.py").write_text("one")

    def user_commits(answer):
        user_commit(repo)
        return LOST_ANSWER if slow else None

    after_commit(monkeypatch, user_commits)
    result = await add_a(repo)
    assert (result.status, result.commit) == ("committed", git(repo, "rev-parse", "HEAD^").strip())


@pytest.mark.asyncio
async def test_a_commit_git_reports_as_failed_after_making_it_is_found(repo, monkeypatch) -> None:
    (repo / "scripts/a.py").write_text("one")
    after_commit(monkeypatch, lambda answer: (128, "fatal: unable to write"))
    assert (await add_a(repo)).commit == git(repo, "rev-parse", "HEAD").strip()


@pytest.mark.asyncio
async def test_a_failed_commit_is_refused_with_gits_own_words(repo, monkeypatch) -> None:
    (repo / "scripts/a.py").write_text("one")
    lost_move(monkeypatch, answer=(128, "fatal: index.lock exists"))
    result = await add_a(repo)
    assert (result.status, result.reason) == ("refused", "fatal: index.lock exists")


@pytest.mark.asyncio
async def test_an_outcome_nobody_can_tell_is_reported_as_open(repo, tmp_path, monkeypatch) -> None:
    from app.models import _round_commits
    from app.views import commits_view

    (repo / "scripts/a.py").write_text("one")
    lost_move(monkeypatch, lambda: git(repo, "symbolic-ref", "HEAD", "refs/heads/x"))
    turn = cr.CommitTurn(repo, tmp_path, tmp_path, scope=scripts_scope(repo), agent="Alpha", auto_id=None,
                         lock=asyncio.Lock())
    result = await turn.accept("c1", cr.checked({"message": "Add a", "paths": ["scripts/a.py"]}))
    # The user is on another branch now: that the first one did not move proves nothing.
    assert result.for_agent() == {"status": "unknown", "reason": result.reason} and "git log" in result.reason
    [row] = commits_view(_round_commits(turn.commits))
    assert row["refused"] and row["text"].startswith("Commit c1 not confirmed: ")


def file_turn(repo: Path, tmp_path: Path) -> cr.CommitTurn:
    from app.questions import prepare_spool

    workspace = tmp_path / "ws"
    workspace.mkdir()
    spool, results = (prepare_spool(workspace, "commits", name) for name in ("outbox", "results"))
    return cr.CommitTurn(repo, spool, results, scope=scripts_scope(repo), agent="Alpha", auto_id=None,
                         lock=asyncio.Lock())


@pytest.mark.asyncio
@pytest.mark.parametrize("edited", [False, True])
async def test_the_turns_end_lets_a_started_rescan_finish_its_commit(repo, tmp_path, monkeypatch, edited) -> None:
    from app import live_questions

    monkeypatch.setattr(live_questions, "REGISTRATION_RESCAN_SECONDS", 0.3)
    turn = file_turn(repo, tmp_path)
    committed, release, real, stop = asyncio.Event(), asyncio.Event(), cr.locked_head, asyncio.Event()

    @contextlib.asynccontextmanager
    async def held(*args, **kwargs):
        async with real(*args, **kwargs) as move:
            async def moved():
                answer = await move()
                if not committed.is_set():
                    committed.set()  # Git has committed; the request is not recorded yet
                    await release.wait()
                return answer
            yield moved

    async def no_changes(*args, stop_event, **kwargs):  # only the late rescan sees the file
        await stop_event.wait()
        for change in ():
            yield change

    monkeypatch.setattr(cr, "locked_head", held)
    monkeypatch.setattr(live_questions, "awatch", no_changes)
    watching = asyncio.create_task(live_questions.watch_spool(
        turn.spool_dir, lambda: turn.harvest(final=False), stop, on_failure=lambda: None))
    await asyncio.sleep(0.05)
    (repo / "scripts/a.py").write_text("one")
    (turn.spool_dir / "c1.json").write_text('{"message":"Add a","paths":["scripts/a.py"]}')
    await asyncio.wait_for(committed.wait(), 10)
    if edited:
        (repo / "scripts/a.py").write_text("two")
    stop.set()
    asyncio.get_running_loop().call_later(0.2, release.set)
    await watching
    await turn.harvest(final=True)
    head = git(repo, "rev-parse", "HEAD").strip()
    assert git(repo, "rev-list", "--count", "HEAD").strip() == "2" and [row["sha"] for row in turn.commits] == [head]
    assert json.loads((turn.results_dir / "c1.json").read_text())["commit"] == head


@pytest.mark.asyncio
async def test_files_past_the_cap_get_a_result_but_no_row(repo, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cr, "REQUESTS_PER_TURN", 1)
    turn = file_turn(repo, tmp_path)
    for number in range(4):
        (turn.spool_dir / f"c{number}.json").write_text('{"message":"No","paths":["README.md"]}')
    await turn.harvest(final=True)
    assert len(turn.commits) == len(turn._consumed) == 1 and turn.warnings == [cr.OVER_CAP]
    assert json.loads((turn.results_dir / "c3.json").read_text()) == {"status": "refused", "reason": cr.OVER_CAP}
    (turn.spool_dir / "c3.json").write_text('{"message":"No","paths":["README.md"]}')
    await turn.harvest(final=True)  # written again: its result is still there
    assert not list(turn.spool_dir.iterdir()) and turn.warnings == [cr.OVER_CAP]


async def by_file(repo: Path, tmp_path: Path, message: str) -> tuple[dict, dict]:
    """(the agent's result, the row under its message) of one commit file."""

    turn = file_turn(repo, tmp_path)
    (turn.spool_dir / "c1.json").write_text(json.dumps({"message": message, "paths": ["scripts/a.py"]}))
    await turn.harvest(final=True)
    [row] = turn.commits
    return json.loads((turn.results_dir / "c1.json").read_text()), row


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["old", "main"])
async def test_a_commit_is_found_after_the_user_switched_branches(repo, tmp_path, monkeypatch, target) -> None:
    """Git committed on main, its answer was lost, and the user moved to a branch at the revision before."""

    git(repo, "branch", "old")
    (repo / "scripts/a.py").write_text("one")

    def user_switches(answer):
        git(repo, "symbolic-ref", "HEAD", f"refs/heads/{target}")
        return LOST_ANSWER

    after_commit(monkeypatch, user_switches)
    result, row = await by_file(repo, tmp_path, "Add a")
    assert (result["status"], result["commit"]) == ("committed", git(repo, "rev-parse", "main").strip())
    assert row["sha"] == result["commit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [False, True])
async def test_the_users_git_settings_never_hide_the_agents_commit(repo, tmp_path, monkeypatch, lost) -> None:
    git(repo, "config", "commit.cleanup", "strip")
    git(repo, "config", "i18n.commitEncoding", "ISO-8859-1")
    (repo / "scripts/a.py").write_text("one")
    after_commit(monkeypatch, lambda answer: LOST_ANSWER if lost else None)
    result, row = await by_file(repo, tmp_path, "#123: café\n\nWhy")
    assert result["status"] == "committed" and row["sha"] == git(repo, "rev-parse", "HEAD").strip()
    assert git(repo, "log", "-1", "--encoding=UTF-8", "--format=%s").strip() == "#123: café"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    (127, "Git executable is unavailable"), (1, "warning: ignoring broken ref"), (0, "?")])
async def test_an_unreadable_revision_stops_before_the_commit(repo, monkeypatch, answer) -> None:
    (repo / "scripts/a.py").write_text("one")
    first = await add_a(repo)
    (repo / "scripts/a.py").write_text("two")
    failing(monkeypatch, "--verify", answer)
    result = await add_a(repo)
    assert first.status == "committed" and result.status == "refused" and "current revision" in result.reason
    assert git(repo, "rev-list", "--count", "HEAD").strip() == "2"


@pytest.mark.asyncio
async def test_an_earlier_commit_with_the_same_message_is_not_claimed(repo, monkeypatch) -> None:
    """The user switches to a branch where this agent just made a commit with the same message."""

    git(repo, "checkout", "-q", "-b", "other")
    git(repo, "commit", "-q", "--allow-empty", "-m", "Add a", "-m", "Delibra-Agent: Alpha")
    git(repo, "checkout", "-q", "main")
    (repo / "scripts/a.py").write_text("one")
    lost_move(monkeypatch, lambda: git(repo, "symbolic-ref", "HEAD", "refs/heads/other"))
    assert (await add_a(repo)).status == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [False, True])
async def test_the_first_commit_of_a_repository_is_found(tmp_path, monkeypatch, lost) -> None:
    root = tmp_path / "empty"
    (root / "scripts").mkdir(parents=True)
    isolated_repository(root, monkeypatch)
    (root / "scripts/a.py").write_text("one")
    after_commit(monkeypatch, lambda answer: LOST_ANSWER if lost else None)
    result = await add_a(root)
    assert (result.status, result.commit) == ("committed", git(root, "rev-parse", "HEAD").strip())


@pytest.mark.asyncio
async def test_a_commit_the_user_took_back_is_never_called_refused(repo, tmp_path, monkeypatch) -> None:
    """Git committed, its answer was lost, and a soft reset put the branch where it was."""

    (repo / "scripts/a.py").write_text("one")

    def user_resets(answer):
        git(repo, "reset", "-q", "--soft", "HEAD^")
        return LOST_ANSWER

    after_commit(monkeypatch, user_resets)
    result, row = await by_file(repo, tmp_path, "Add a")
    made = git(repo, "rev-parse", "HEAD@{1}").strip()
    assert (result["status"], result["commit"], row["sha"]) == ("committed", made, made)


@pytest.mark.asyncio
async def test_a_branch_that_moved_and_came_back_leaves_the_outcome_open(repo, monkeypatch) -> None:
    (repo / "scripts/a.py").write_text("one")

    def back_and_forth():
        user_commit(repo)
        git(repo, "reset", "-q", "--soft", "HEAD^")

    lost_move(monkeypatch, back_and_forth)
    assert (await add_a(repo)).status == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, status", [(None, "committed"), (LOST_ANSWER, "unknown")])
async def test_a_deleted_reflog_proves_nothing(repo, monkeypatch, answer, status) -> None:
    (repo / "scripts/a.py").write_text("one")

    def user_resets(given):
        git(repo, "reset", "-q", "--soft", "HEAD^")
        shutil.rmtree(repo / ".git/logs")
        return answer

    after_commit(monkeypatch, user_resets)
    result = await add_a(repo)
    assert result.status == status and (result.commit is None) == (status == "unknown")


@pytest.mark.asyncio
async def test_a_reflog_line_without_the_branch_moving_is_not_a_commit(repo, monkeypatch) -> None:
    """Git writes the log just before it moves the branch: it can be killed between the two."""

    (repo / "scripts/a.py").write_text("one")
    before = git(repo, "rev-parse", "HEAD").strip()

    def killed(answer):
        (repo / ".git/refs/heads/main").write_text(before + "\n")
        return LOST_ANSWER

    after_commit(monkeypatch, killed)
    result = await add_a(repo)
    assert (result.status, result.commit) == ("unknown", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [False, True])
async def test_a_repository_without_reflogs_still_shows_the_commit(repo, monkeypatch, lost) -> None:
    git(repo, "config", "core.logAllRefUpdates", "false")
    shutil.rmtree(repo / ".git/logs")
    (repo / "scripts/a.py").write_text("one")
    nothing = await run(repo, b'{"message":"x","paths":["README.md"]}', cr.Scope(dirs=(repo,), files=()))
    after_commit(monkeypatch, lambda answer: LOST_ANSWER if lost else None)
    result = await add_a(repo)
    assert nothing.status == "refused"
    assert (result.status, result.commit) == ("committed", git(repo, "rev-parse", "HEAD").strip())


# Only listed files may change: git pathspecs also select what lies below a path.


async def through(channel: str, repo: Path, tmp_path: Path, scope: cr.Scope, paths: list[str],
                  turns: list[cr.CommitTurn] | None = None) -> dict:
    turn = file_turn(repo, tmp_path)
    if turns is not None:
        turns.append(turn)
    turn.scope = scope
    data = {"message": "x", "paths": paths}
    if channel == "tool":
        return (await turn.accept("c1", cr.checked(data))).for_agent()
    (turn.spool_dir / "c1.json").write_text(json.dumps(data))
    await turn.harvest(final=True)
    return json.loads((turn.results_dir / "c1.json").read_text())


def tracked_group(repo: Path) -> cr.Scope:
    (repo / "scripts/group/downloads").mkdir(parents=True)
    (repo / "scripts/group/a").write_text("a")
    (repo / "scripts/group/downloads/b").write_text("b")
    git(repo, "add", "scripts")
    git(repo, "commit", "-qm", "track")
    return cr.Scope(dirs=(repo / "scripts",), files=(), excluded=("scripts/group/downloads",))


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["file", "tool"])
@pytest.mark.parametrize("left", ["nothing", "a file"])
async def test_a_deleted_folder_never_takes_the_files_below_it(repo, tmp_path, channel, left) -> None:
    scope = tracked_group(repo)
    shutil.rmtree(repo / "scripts/group")
    if left == "a file":
        (repo / "scripts/group").write_text("now a file")
    before = git(repo, "rev-parse", "HEAD"), git(repo, "ls-files", "-s"), git(repo, "status", "--porcelain")
    result = await through(channel, repo, tmp_path, scope, ["scripts/group"])
    assert result["status"] == "refused" and "scripts/group" in result["reason"]
    assert before == (git(repo, "rev-parse", "HEAD"), git(repo, "ls-files", "-s"), git(repo, "status", "--porcelain"))


@pytest.mark.asyncio
async def test_a_file_that_replaces_a_folder_commits_when_every_file_is_listed(repo, tmp_path) -> None:
    scope = tracked_group(repo)
    scope = cr.Scope(dirs=scope.dirs, files=())
    shutil.rmtree(repo / "scripts/group")
    (repo / "scripts/group").write_text("now a file")
    listed = ["scripts/group", "scripts/group/a", "scripts/group/downloads/b"]
    assert (await through("tool", repo, tmp_path, scope, listed))["status"] == "committed"
    assert git(repo, "ls-files", "scripts").split() == ["scripts/group"]


@pytest.mark.asyncio
async def test_a_folder_that_replaces_a_file_never_deletes_it_unlisted(repo, tmp_path) -> None:
    (repo / "scripts/a").write_text("file")
    git(repo, "add", "scripts")
    git(repo, "commit", "-qm", "track")
    (repo / "scripts/a").unlink()
    (repo / "scripts/a/new").mkdir(parents=True)
    (repo / "scripts/a/new/f").write_text("f")
    scope = cr.Scope(dirs=(repo / "scripts/a/new",), files=())
    before = git(repo, "rev-parse", "HEAD"), git(repo, "ls-files", "-s")
    result = await through("tool", repo, tmp_path, scope, ["scripts/a/new/f"])
    assert result["status"] == "refused" and "scripts/a" in result["reason"]
    assert before == (git(repo, "rev-parse", "HEAD"), git(repo, "ls-files", "-s"))


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["file", "tool"])
async def test_deletions_the_user_staged_are_never_committed_with_a_listed_file(repo, tmp_path, channel) -> None:
    scope = tracked_group(repo)
    git(repo, "rm", "-rq", "scripts/group")
    (repo / "scripts").mkdir(exist_ok=True)  # git rm removes the empty folder too
    (repo / "scripts/group").write_text("now a file")
    before = state_of(repo)
    result = await through(channel, repo, tmp_path, scope, ["scripts/group"])
    assert result["status"] == "refused" and "which is not listed" in result["reason"]
    assert state_of(repo) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["file", "tool"])
@pytest.mark.parametrize("command", ["read-tree", "add"])
@pytest.mark.parametrize("nested", [False, True])
async def test_a_file_swapped_for_a_folder_while_git_prepares_is_refused(
    repo, tmp_path, monkeypatch, channel, command, nested,
) -> None:
    (repo / "scripts/a.py").write_text("one")
    before, real = state_of(repo), cr._git

    async def swapping(root, *args, **kwargs):
        if command in args:
            (repo / "scripts/a.py").unlink()
            (repo / "scripts/a.py").mkdir()
            (repo / "scripts/a.py/secret").write_text("not listed")
            if nested:  # Git would record it as one entry with the listed name
                isolated_commit(repo / "scripts/a.py")
        return await real(root, *args, **kwargs)

    monkeypatch.setattr(cr, "_git", swapping)
    result = await through(channel, repo, tmp_path, scripts_scope(repo), ["scripts/a.py"])
    assert result["status"] == "refused" and "scripts/a.py" in result["reason"]
    assert before[:2] == state_of(repo)[:2]


@pytest.mark.asyncio
async def test_what_the_user_staged_elsewhere_stays_staged_and_the_listed_file_is_clean(repo) -> None:
    for name in ("kept", "gone"):
        (repo / name).write_text("1")
    git(repo, "add", "kept", "gone")
    git(repo, "commit", "-qm", "track")
    (repo / "kept").write_text("2")
    git(repo, "add", "kept")
    git(repo, "rm", "-q", "gone")
    (repo / "scripts/a.py").write_text("one")
    git(repo, "add", "scripts/a.py")  # the version that is committed
    result = await add_a(repo)
    assert (result.status, result.files) == ("committed", 1)
    assert git(repo, "show", "HEAD:scripts/a.py") == "one"
    assert git(repo, "status", "--porcelain").splitlines() == ["D  gone", "M  kept"]
    assert not list((repo / ".git").glob("*.lock")) + list((repo / ".git").glob("delibra-*"))


@pytest.mark.asyncio
async def test_a_staged_file_that_would_be_lost_from_the_index_refuses(repo) -> None:
    (repo / "scripts/a.py").mkdir()
    (repo / "scripts/a.py/theirs").write_text("staged by the user, in no commit yet")
    git(repo, "add", "scripts")
    shutil.rmtree(repo / "scripts/a.py")
    (repo / "scripts/a.py").write_text("one")
    before = state_of(repo)
    result = await add_a(repo)
    assert result.status == "refused" and "staged" in result.reason and state_of(repo) == before


@pytest.mark.asyncio
async def test_a_branch_that_moves_while_git_prepares_is_not_overwritten(repo, monkeypatch) -> None:
    (repo / "scripts/a.py").write_text("one")
    real, moved = cr._git, []

    async def fake(root, *args, **kwargs):
        if "commit-tree" in args and not moved:
            moved.append(user_commit(repo))
        return await real(root, *args, **kwargs)

    monkeypatch.setattr(cr, "_git", fake)
    result = await add_a(repo)
    assert result.status == "refused" and "changed meanwhile" in result.reason
    assert git(repo, "rev-parse", "HEAD").strip() == moved[0]


@pytest.mark.asyncio
async def test_a_branch_that_moves_at_the_last_moment_is_not_overwritten(repo, monkeypatch) -> None:
    (repo / "scripts/a.py").write_text("one")
    moved = []
    before_locks(monkeypatch, lambda: moved.append(user_commit(repo)))
    result = await add_a(repo)
    assert result.status == "refused" and "but expected" in result.reason
    assert git(repo, "rev-parse", "HEAD").strip() == moved[0]


@pytest.mark.asyncio
async def test_another_git_command_holding_the_index_refuses(repo) -> None:
    (repo / "scripts/a.py").write_text("one")
    lock = repo / ".git/index.lock"
    lock.write_text("theirs")
    result = await add_a(repo)
    assert result.status == "refused" and "index.lock" in result.reason and lock.read_text() == "theirs"


@pytest.mark.asyncio
async def test_a_refusal_reads_only_the_start_of_a_long_list_of_changes(repo, monkeypatch) -> None:
    """A listed file in the place of a large folder: the first unlisted file settles it."""

    (repo / "scripts/group").mkdir()
    for number in range(3_000):
        (repo / f"scripts/group/{number:04}-{'x' * 100}").touch()
    git(repo, "add", "scripts")
    git(repo, "commit", "-qm", "track")
    shutil.rmtree(repo / "scripts/group")
    (repo / "scripts/group").write_text("now a file")
    read, real = [], cr.git_fields

    async def counted(*args, **kwargs):
        async with contextlib.aclosing(real(*args, **kwargs)) as fields:
            async for item in fields:
                read.append(item)
                yield item

    monkeypatch.setattr(cr, "git_fields", counted)
    result = await run(repo, b'{"message":"x","paths":["scripts/group"]}')
    assert result.status == "refused" and "which is not listed" in result.reason and len(read) <= 4


# --- the proof when a repository keeps no reflog


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["file", "tool"])
async def test_no_reflog_before_and_after_proves_no_refusal(repo, tmp_path, monkeypatch, channel) -> None:
    git(repo, "config", "core.logAllRefUpdates", "false")
    shutil.rmtree(repo / ".git/logs")
    (repo / "scripts/a.py").write_text("one")

    def taken_back(answer):
        git(repo, "reset", "-q", "--soft", "HEAD^")
        shutil.rmtree(repo / ".git/logs")
        return LOST_ANSWER

    after_commit(monkeypatch, taken_back)
    result = await through(channel, repo, tmp_path, scripts_scope(repo), ["scripts/a.py"])
    assert result["status"] == "unknown" and "git log" in result["reason"]


@pytest.mark.asyncio
async def test_without_a_reflog_gits_own_failure_is_still_a_refusal(repo, monkeypatch) -> None:
    git(repo, "config", "core.logAllRefUpdates", "false")
    shutil.rmtree(repo / ".git/logs")
    (repo / "scripts/a.py").write_text("one")
    lost_move(monkeypatch, answer=(128, "fatal: disk full"))
    assert (await add_a(repo)).reason == "fatal: disk full"


@pytest.mark.asyncio
async def test_a_git_command_that_takes_the_index_right_after_keeps_its_lock(repo, monkeypatch) -> None:
    (repo / "scripts/a.py").write_text("one")
    lock, real = repo / ".git/index.lock", cr.os.replace

    def replaced(source, target):
        real(source, target)
        if Path(source) == lock:
            lock.write_text("theirs")

    monkeypatch.setattr(cr.os, "replace", replaced)
    assert (await add_a(repo)).status == "committed" and lock.read_text() == "theirs"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["split", "sparse"])
async def test_a_split_or_sparse_index_takes_a_new_file(repo, kind) -> None:
    for folder in ("docs", "scripts"):
        (repo / folder).mkdir(exist_ok=True)
        for number in range(5):
            (repo / folder / f"{number}").write_text("x")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "track")
    if kind == "split":
        git(repo, "config", "core.splitIndex", "true")
        git(repo, "update-index", "--split-index")
        assert list((repo / ".git").glob("sharedindex.*"))
    else:
        git(repo, "sparse-checkout", "init", "--cone", "--sparse-index")
        git(repo, "sparse-checkout", "set", "scripts")
        assert not (repo / "docs").exists()
    (repo / "README.md").write_text("staged")
    git(repo, "add", "README.md")
    (repo / "scripts/a.py").write_text("one")
    result = await add_a(repo)
    assert result.status == "committed", result.reason
    assert git(repo, "status", "--porcelain").splitlines() == ["M  README.md"]


# --- what Git can hide or redirect


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["file", "tool"])
async def test_a_replaced_parent_never_hides_what_the_commit_changes(repo, tmp_path, channel) -> None:
    """A local replacement shows the branch's commit with an empty tree; what is stored has README.md."""

    empty = git(repo, "hash-object", "-t", "tree", "-w", "--stdin").strip()
    parent = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "replace", parent, git(repo, "commit-tree", empty, "-m", "init").strip())
    (repo / "scripts/a.py").write_text("one")
    result = await through(channel, repo, tmp_path, scripts_scope(repo), ["scripts/a.py"])
    assert (result["status"], result["files"]) == ("committed", 1)
    assert git(repo, "--no-replace-objects", "diff", "--name-status", parent, result["commit"]).split() == ["A", "scripts/a.py"]


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["file", "tool"])
async def test_a_switch_at_the_last_moment_never_moves_another_branch(repo, tmp_path, monkeypatch, channel) -> None:
    """Both branches are at one revision, so the revision alone does not tell them apart."""

    git(repo, "branch", "other")
    (repo / "scripts/a.py").write_text("one")
    before_locks(monkeypatch, lambda: git(repo, "symbolic-ref", "HEAD", "refs/heads/other"))
    before = git(repo, "rev-parse", "main", "other"), git(repo, "ls-files", "-s")
    result = await through(channel, repo, tmp_path, scripts_scope(repo), ["scripts/a.py"])
    assert result["status"] == "refused" and "changed meanwhile" in result["reason"]
    assert before == (git(repo, "rev-parse", "main", "other"), git(repo, "ls-files", "-s"))
    assert locks(repo) == []


@pytest.mark.asyncio
async def test_nobody_can_switch_or_move_the_branch_once_git_holds_it(repo, monkeypatch) -> None:
    git(repo, "branch", "other")
    (repo / "scripts/a.py").write_text("one")
    codes = []

    def user_tries():
        for args in (("symbolic-ref", "HEAD", "refs/heads/other"), ("update-ref", "-d", "refs/heads/main")):
            codes.append(subprocess.run(["git", "-C", str(repo), *args], capture_output=True).returncode)

    around_move(monkeypatch, before=user_tries)
    result = await add_a(repo)
    assert result.status == "committed" and all(codes) and len(codes) == 2
    assert git(repo, "rev-parse", "main").strip() == result.commit


def locks(repo: Path) -> list[Path]:
    return [*(repo / ".git").rglob("*.lock"), *(repo / ".git").glob("delibra-*")]


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [False, True])
async def test_a_timeout_while_git_holds_its_locks_leaves_none(repo, monkeypatch, after) -> None:
    (repo / "scripts/a.py").write_text("one")
    stall(monkeypatch, after=after)
    assert (await add_a(repo)).status == ("committed" if after else "refused") and locks(repo) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["file", "tool"])
@pytest.mark.parametrize("staged", ["another version", "a deletion", "a conflict"])
@pytest.mark.parametrize("on_disk", ["the agent's", "first"])  # "first": as committed, so only b.py changes
async def test_a_listed_file_with_something_else_staged_refuses(repo, tmp_path, channel, staged, on_disk) -> None:
    file = repo / "scripts/a.py"
    file.write_text("first")
    git(repo, "add", "scripts")
    git(repo, "commit", "-qm", "track")
    if staged == "another version":
        file.write_text("the user's")
        git(repo, "add", "scripts")
    elif staged == "a deletion":
        git(repo, "rm", "-q", "--cached", "scripts/a.py")
    else:  # as after `git stash pop`: no operation is in progress
        blob = git(repo, "rev-parse", "HEAD:scripts/a.py").strip()
        entries = "".join(f"100644 {blob} {stage}\tscripts/a.py\n" for stage in (1, 2, 3))
        subprocess.run(["git", "-C", str(repo), "update-index", "--index-info"], check=True, text=True,
                       input=f"0 {'0' * 40}\tscripts/a.py\n{entries}")
    file.write_text(on_disk)
    (repo / "scripts/b.py").write_text("the agent's")
    before = state_of(repo)
    result = await through(channel, repo, tmp_path, scripts_scope(repo), ["scripts/a.py", "scripts/b.py"])
    assert result["status"] == "refused" and "scripts/a.py" in result["reason"] and "staged" in result["reason"]
    assert state_of(repo) == before


@pytest.mark.asyncio
async def test_a_file_only_announced_to_git_is_not_a_staged_version(repo) -> None:
    (repo / "scripts/a.py").write_text("one")
    git(repo, "add", "-N", "scripts/a.py")
    assert (await add_a(repo)).status == "committed" and git(repo, "status", "--porcelain") == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["file", "tool"])
@pytest.mark.parametrize("later", ["nothing", "a commit of the user"])
async def test_a_reflog_line_alone_is_no_commit_when_git_cannot_show_the_branch(
    repo, tmp_path, monkeypatch, channel, later,
) -> None:
    """Git was stopped between the log and the branch; HEAD cannot be read, or the user committed since."""

    (repo / "scripts/a.py").write_text("one")
    before = git(repo, "rev-parse", "HEAD").strip()

    def killed(answer):
        (repo / ".git/refs/heads/main").write_text(before + "\n")
        if later == "nothing":
            failing(monkeypatch, "symbolic-ref", LOST_ANSWER)
        else:
            user_commit(repo)
        return LOST_ANSWER

    after_commit(monkeypatch, killed)
    index = git(repo, "ls-files", "-s")
    result = await through(channel, repo, tmp_path, scripts_scope(repo), ["scripts/a.py"])
    assert result["status"] == "unknown" and git(repo, "ls-files", "-s") == index


def index_fails(repo: Path, monkeypatch, *, stuck: bool) -> None:
    """The last rename onto Git's index fails; `stuck`: its lock cannot be removed either (a read-only disk)."""

    replace, unlink = cr.os.replace, Path.unlink

    def broken_replace(source, target):
        if Path(target) == repo / ".git/index":
            raise OSError(30, "Read-only file system")
        replace(source, target)

    def broken_unlink(self, *args, **kwargs):
        if stuck and self == repo / ".git/index.lock":
            raise OSError(30, "Read-only file system")
        unlink(self, *args, **kwargs)

    monkeypatch.setattr(cr.os, "replace", broken_replace)
    monkeypatch.setattr(Path, "unlink", broken_unlink)


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["file", "tool"])
@pytest.mark.parametrize("stuck", [False, True])
async def test_an_index_that_could_not_be_updated_is_told(repo, tmp_path, monkeypatch, channel, stuck) -> None:
    from app.models import _round_commits
    from app.views import commits_view

    (repo / "scripts/a.py").write_text("one")
    index_fails(repo, monkeypatch, stuck=stuck)
    turns = []
    result = await through(channel, repo, tmp_path, scripts_scope(repo), ["scripts/a.py"], turns)
    assert result["status"] == "committed" and "git diff --cached" in result["warning"]
    [row] = commits_view(_round_commits(turns[0].commits))
    assert not row["refused"] and row["text"].endswith(result["warning"])
    assert locks(repo) == ([repo / ".git/index.lock"] if stuck else [])
    assert ("index.lock" in result["warning"]) is stuck and git(repo, "rev-list", "--count", "HEAD").strip() == "2"


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["file", "tool"])
async def test_a_refusal_that_leaves_the_index_lock_says_so(repo, tmp_path, monkeypatch, channel) -> None:
    (repo / "scripts/a.py").write_text("the user's")
    git(repo, "add", "scripts")
    (repo / "scripts/a.py").write_text("the agent's")
    index_fails(repo, monkeypatch, stuck=True)
    turns = []
    result = await through(channel, repo, tmp_path, scripts_scope(repo), ["scripts/a.py"], turns)
    assert result["status"] == "refused" and "staged" in result["reason"] and "index.lock" in result["reason"]
    assert [row["refused"] for row in turns[0].commits] == [result["reason"]]


@pytest.mark.asyncio
async def test_a_commit_whose_result_file_could_not_be_written_keeps_its_row(repo, tmp_path, monkeypatch) -> None:
    real = cr.os.write

    def full(descriptor, data):
        if bytes(data).startswith(b'{"status"'):
            raise OSError(28, "No space left on device")
        return real(descriptor, data)

    monkeypatch.setattr(cr.os, "write", full)
    turn = file_turn(repo, tmp_path)
    (repo / "scripts/a.py").write_text("one")
    (turn.spool_dir / "c1.json").write_text('{"message":"Add a","paths":["scripts/a.py"]}')
    for final in (False, True):
        await turn.harvest(final=final)
    assert [row["sha"] for row in turn.commits] == [git(repo, "rev-parse", "HEAD").strip()]
    assert git(repo, "rev-list", "--count", "HEAD").strip() == "2" and not list(turn.spool_dir.iterdir())
    assert turn.warnings == ["commit request c1.json: its result could not be written"]


@pytest.mark.asyncio
async def test_a_half_written_commit_file_that_goes_away_leaves_nothing_behind(repo, tmp_path) -> None:
    turn = file_turn(repo, tmp_path)
    for number in range(5):
        (turn.spool_dir / f"c{number}.json").write_text("{")
        await turn.harvest(final=False)
        assert list(turn._unparsed) == [f"c{number}.json"]
        (turn.spool_dir / f"c{number}.json").unlink()
    await turn.harvest(final=False)
    assert turn._unparsed == {} and turn.commits == []


@pytest.mark.asyncio
@pytest.mark.parametrize("on_disk", [True, False])
async def test_a_file_the_user_keeps_out_of_commits_is_refused(repo, on_disk) -> None:
    """`git update-index --skip-worktree`: usually a local configuration."""

    for name in ("a.py", "b.py"):
        (repo / "scripts" / name).write_text("1")
    git(repo, "add", "scripts")
    git(repo, "commit", "-qm", "files")
    git(repo, "update-index", "--skip-worktree", "scripts/a.py")
    (repo / "scripts/b.py").write_text("2")
    if on_disk:
        (repo / "scripts/a.py").write_text("local")
    else:
        (repo / "scripts/a.py").unlink()
    before = state_of(repo), git(repo, "ls-files", "-v")
    result = await run(repo, listing(["scripts/a.py", "scripts/b.py"]))
    assert result.status == "refused" and "scripts/a.py" in result.reason and "skip-worktree" in result.reason
    assert (state_of(repo), git(repo, "ls-files", "-v")) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("others", [["scripts/a.py"], []])
async def test_a_listed_file_that_git_leaves_out_refuses_the_request(repo, monkeypatch, others) -> None:
    """Git may know a file under another name (letter case, or another form of an accented letter)."""

    for name in ("a.py", "B.py"):
        (repo / "scripts" / name).write_text("1")
    real = cr._ask

    async def add_forgets(root, git, *args, stdin=None, **kwargs):
        if "add" in args:
            stdin = stdin.replace(b"scripts/B.py\0", b"") or b"README.md\0"
        return await real(root, git, *args, stdin=stdin, **kwargs)

    monkeypatch.setattr(cr, "_ask", add_forgets)
    before = state_of(repo)
    result = await run(repo, listing([*others, "scripts/B.py"]))
    assert result.status == "refused" and "scripts/B.py: Git did not add it under exactly this name" in result.reason
    assert state_of(repo) == before


@pytest.mark.asyncio
@MAC
async def test_a_case_only_rename_is_refused_and_not_left_out(repo) -> None:
    for name in ("a.py", "b.py"):
        (repo / "scripts" / name).write_text("1")
    git(repo, "add", "scripts")
    git(repo, "commit", "-qm", "files")
    (repo / "scripts/a.py").write_text("2")
    (repo / "scripts/b.py").rename(repo / "scripts/B.py")
    result = await run(repo, listing(["scripts/a.py", "scripts/B.py", "scripts/b.py"]))
    assert result.status == "refused" and "scripts/B.py" in result.reason


@pytest.mark.asyncio
async def test_a_listed_file_without_changes_does_not_stop_the_others(repo) -> None:
    for name in ("a.py", "b.py"):
        (repo / "scripts" / name).write_text("1")
    git(repo, "add", "scripts")
    git(repo, "commit", "-qm", "files")
    (repo / "scripts/a.py").write_text("2")
    result = await run(repo, listing(["scripts/a.py", "scripts/b.py"]))
    assert (result.status, result.files) == ("committed", 1)


def test_an_excluded_folder_is_recognised_in_either_unicode_form(repo) -> None:
    import unicodedata

    composed, split = (unicodedata.normalize(form, "scripts/Tài liệu") for form in ("NFC", "NFD"))
    for folder, listed in ((composed, split), (split, composed)):
        for scope in (cr.Scope((repo / "scripts",), (), excluded=(folder,)), cr.Scope((repo / "scripts",), (), env_dir=folder)):
            assert "never committed" in cr.scope_refusal(repo, f"{listed}/a.pdf", scope)


@pytest.mark.parametrize("raw", [rb'{"message": "bad \ud800", "paths": ["scripts/a.py"]}',
                                 rb'{"message": "m", "paths": ["scripts/\ud800.py"]}'])
def test_text_that_is_not_unicode_is_a_bad_request(raw) -> None:
    with pytest.raises(cr.CommitFileError, match="valid Unicode"):
        cr.parse(raw)


@pytest.mark.asyncio
async def test_a_git_folder_that_cannot_be_read_while_cleaning_up_does_not_hide_the_commit(repo, monkeypatch) -> None:
    (repo / "scripts/a.py").write_text("1")
    monkeypatch.setattr(cr.shutil, "rmtree", lambda *args, **kwargs: (repo / ".git").chmod(0))
    try:
        result = await run(repo, listing(["scripts/a.py"]))
    finally:
        (repo / ".git").chmod(0o755)
    assert result.status == "committed" and git(repo, "rev-parse", "HEAD").strip() == result.commit
