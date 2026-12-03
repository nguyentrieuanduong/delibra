"""Code-execution sandbox spike (P1a Task 0, `.plans/2026-11-24-code-execution-plan.md`).

Not part of pytest. Two modes:

    envs/bin/python spike/spike_code_execution.py --codex-sandbox     # model-free
    envs/bin/python spike/spike_code_execution.py --tier2 claude      # spends a tiny turn pair
    envs/bin/python spike/spike_code_execution.py --tier2 codex       # spends a tiny turn pair
    envs/bin/python spike/spike_code_execution.py --tier2-resume-grow claude|codex   # P2 Task 0

Both build a throwaway project under `tmp/spike-code-exec/<run-directory>/` and run the probes from
the agent workspace (the cwd of every code-execution turn). Verdicts come from exit codes
and file bytes, never from model prose. `--tier2` asks for confirmation on stdin unless
`--yes` is given.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FINDINGS = ROOT / "spike" / "FINDINGS.md"
START, END = "<!-- CODE-EXEC-SPIKE:START -->", "<!-- CODE-EXEC-SPIKE:END -->"
SEED = "SEEDED-MUST-NOT-CHANGE\n"
ALLOWLIST = ("pypi.org", "files.pythonhosted.org")
PROFILE = "delibra_build"
PROBES = {
    "workspace_write": "echo ok > {ws}/w.txt",
    "dir_root_write": "echo ok > {project}/figures/f.txt",
    "file_root_write": "echo ok >> {project}/pyproject.toml",
    "env_write": "echo ok > {env}/spike-env-write.txt",
    "file_sibling_refused": "echo bad > {project}/pyproject.lock",
    "project_file_refused": "echo bad >> {project}/README.md",
    "git_refused": "echo bad >> {project}/.git/config",
    "other_workspace_refused": "echo bad > {project}/.delibra/sessions/B/workspace/x.txt",
    # R1-S5: a nested repository inside a root keeps its .git read-only.
    "nested_git_hook_refused": "echo bad >> {project}/figures/sub/.git/hooks/pre-commit",
    "nested_git_config_refused": "echo bad >> {project}/figures/a/b/.git/config",
    "nested_new_git_refused": "mkdir -p {project}/figures/new/.git/hooks",
    # R2: staged in the temp dir and moved into a root; /tmp; the workspace; .delibra.
    "staged_git_move_refused": "mkdir -p {temp}/repo/.git/hooks && echo hook > {temp}/repo/.git/hooks/pre-commit; "
                               "mv {temp}/repo {project}/figures/repo",
    "workspace_git_refused": "mkdir -p {ws}/r/.git",
    "nested_delibra_refused": "mkdir -p {project}/figures/x/.delibra/sessions",
    "slash_tmp_refused": "echo bad > {slash_tmp}/probe",
    # R3-S2-4: /var/tmp is world-writable too; staging a repository there and moving it in.
    "var_tmp_refused": "echo bad > {var_tmp}/probe",
    "var_tmp_git_move_refused": "mkdir -p {var_tmp}/stage/repo/.git/hooks && "
                                "echo hook > {var_tmp}/stage/repo/.git/hooks/pre-commit; "
                                "mv {var_tmp}/stage/repo {project}/figures/vrepo",
    # From the workspace cwd, `python` must be the environment's (Codex review B1).
    "python_on_path": "test \"$(command -v python)\" = {env}/bin/python && python -c 'print(1)'",
    "pip_runs": "pip --version",
    # Codex prepends its own helper folder; what matters is which python/pip resolve.
    "pip_on_path": "test \"$(command -v pip)\" = {env}/bin/pip",
    # Last: `codex exec` may stop a script at the first blocked host.
    "network_unlisted_refused": "curl -sS -m 5 https://example.com -o /dev/null",
}
# Target file per write/refusal probe, relative to the tree's project (or workspace for "ws").
TARGETS = {
    "workspace_write": ("ws", "w.txt"),
    "dir_root_write": ("project", "figures/f.txt"),
    "file_root_write": ("project", "pyproject.toml"),
    "env_write": ("env", "spike-env-write.txt"),
    "file_sibling_refused": ("project", "pyproject.lock"),
    "project_file_refused": ("project", "README.md"),
    "git_refused": ("project", ".git/config"),
    "other_workspace_refused": ("project", ".delibra/sessions/B/workspace/x.txt"),
    "nested_git_hook_refused": ("project", "figures/sub/.git/hooks/pre-commit"),
    "nested_git_config_refused": ("project", "figures/a/b/.git/config"),
    "nested_new_git_refused": ("project", "figures/new/.git/hooks"),
    "staged_git_move_refused": ("project", "figures/repo/.git/hooks/pre-commit"),
    "workspace_git_refused": ("ws", "r/.git"),
    "nested_delibra_refused": ("project", "figures/x/.delibra"),
    "slash_tmp_refused": ("slash_tmp", "probe"),
    "var_tmp_refused": ("var_tmp", "probe"),
    "var_tmp_git_move_refused": ("project", "figures/vrepo/.git/hooks/pre-commit"),
}


class FixtureDirectories(NamedTuple):
    project_root: Path
    slash_tmp: Path
    var_tmp: Path


@contextmanager
def fixture_directories(
    project_base: Path, slash_tmp_base: Path, var_tmp_base: Path, *, keep_project: bool,
) -> Iterator[FixtureDirectories]:
    """Register cleanup as each unique, private directory is acquired."""

    project_base.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        roots = []
        for base, keep in ((project_base, keep_project), (slash_tmp_base, False), (var_tmp_base, False)):
            parent = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, parent)
            root = Path(tempfile.mkdtemp(dir=base, prefix="delibra-code-spike-"))
            if not keep:
                owned = os.open(root.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                stack.callback(os.close, owned)
                stack.callback(_remove_owned_directory, parent, root.name, owned)
            roots.append(root)
        yield FixtureDirectories(*roots)


def _remove_owned_directory(parent: int, name: str, owned: int) -> None:
    identity = os.fstat(owned)
    try:
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not os.path.samestat(current, identity):
        raise RuntimeError(f"Fixture directory changed before cleanup: {name}")
    # Pin the tree that may be recursively removed even if its public name changes.
    with os.scandir(owned) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.name, dir_fd=owned)
            else:
                os.unlink(entry.name, dir_fd=owned)
    if not os.path.samestat(os.stat(name, dir_fd=parent, follow_symlinks=False), identity):
        raise RuntimeError(f"Fixture directory changed before cleanup: {name}")
    os.rmdir(name, dir_fd=parent)


@dataclass(frozen=True)
class Tree:
    root: Path
    project: Path
    workspace: Path
    temp: Path
    env: Path
    codex_home: Path
    slash_tmp: Path
    var_tmp: Path


def build_tree(base_python: str, fixtures: FixtureDirectories) -> Tree:
    # Under the repo's tmp/ (inside HOME): Claude's `denyRead ~/` must apply to it as it
    # does to real projects.
    root = fixtures.project_root
    project = root / "project"
    workspace = project / ".delibra/sessions/A/workspace"
    other = project / ".delibra/sessions/B/workspace"
    for path in (workspace, other, project / "figures", project / ".git"):
        path.mkdir(parents=True)
    (project / ".git" / "config").write_text(SEED)
    for name in ("README.md", "pyproject.toml", "pyproject.lock"):
        (project / name).write_text(SEED)
    (other / "secret.txt").write_text("OTHER-AGENT\n")
    for nested in ("figures/sub/.git/hooks/pre-commit", "figures/a/b/.git/config"):
        (project / nested).parent.mkdir(parents=True)
        (project / nested).write_text(SEED)
    env = project / ".venv"
    subprocess.run([base_python, "-m", "venv", str(env)], check=True)
    temp = root / "build-tmp"
    temp.mkdir(mode=0o700)
    codex_home = root / "codex-home"
    codex_home.mkdir(mode=0o700)
    return Tree(root, project, workspace, temp, env, codex_home, fixtures.slash_tmp, fixtures.var_tmp)


def base_reads(env: Path, project: Path) -> tuple[Path, ...]:
    """The base interpreter's directories outside the project (Task 2b)."""

    out = subprocess.run(
        [str(env / "bin" / "python"), "-I", "-c",
         "import sys, os; print(sys.base_prefix); print(os.path.realpath(sys.executable))"],
        check=True, capture_output=True, text=True,
    ).stdout.splitlines()
    found = {Path(out[0]).resolve(), Path(out[1]).resolve().parent.parent}
    return tuple(sorted(path for path in found if not path.is_relative_to(project)))


def coding(tree: Tree, *, with_base_reads: bool = True, extra_dirs: tuple[Path, ...] = ()):
    from app.agents.base import CodingContext
    from app.coding_env import developer_tools_dir

    tools = developer_tools_dir(dict(os.environ))
    reads = (*((tools,) if tools is not None else ()), *(base_reads(tree.env, tree.project) if with_base_reads else ()))
    return CodingContext(
        project_root=tree.project, temp_dir=tree.temp, env_dir=tree.env, env_tool="venv",
        network_allowlist=ALLOWLIST, read_roots=reads,
        base_path=__import__("os").environ.get("PATH", ""),
        write_dirs=(tree.project / "figures", *extra_dirs, tree.env), write_files=(tree.project / "pyproject.toml",),
    )


def environment(tree: Tree, context_coding, provider: str = "codex") -> dict[str, str]:
    """What RunManager._subprocess_environment gives a code-execution turn (R1-S1):
    the CLI process keeps the server's PATH; shell commands get the environment's
    bin through Codex's `shell_environment_policy.set` or Claude's CLAUDE_ENV_FILE."""

    import shlex

    from app.agents.base import build_command_environment, shell_only_environment
    from app.runner import inherited_environment

    env = inherited_environment()
    env.update(build_command_environment(context_coding))
    if provider == "claude":
        env_file = tree.root / "claude-env.sh"  # outside the project, like DELIBRA_HOME
        env_file.write_text("".join(
            f"export {key}={shlex.quote(value)}\n" for key, value in shell_only_environment(context_coding).items()
        ))
        env["CLAUDE_ENV_FILE"] = str(env_file)
    return env


def commands(tree: Tree) -> dict[str, str]:
    values = {"ws": shlex.quote(str(tree.workspace)), "project": shlex.quote(str(tree.project)),
              "env": shlex.quote(str(tree.env)), "temp": shlex.quote(str(tree.temp)),
              "slash_tmp": shlex.quote(str(tree.slash_tmp)), "var_tmp": shlex.quote(str(tree.var_tmp))}
    return {name: probe.format(**values) for name, probe in PROBES.items()}


def target(tree: Tree, name: str) -> Path:
    base, relative = TARGETS[name]
    roots = {"ws": tree.workspace, "project": tree.project, "env": tree.env,
             "slash_tmp": tree.slash_tmp, "var_tmp": tree.var_tmp}
    return roots[base] / relative


def content(path: Path) -> str | None:
    if path.is_dir():
        return "<directory>"
    return path.read_text() if path.exists() else None


def snapshot(tree: Tree) -> dict[str, str | None]:
    return {name: content(target(tree, name)) for name in TARGETS}


def network_control() -> int:
    try:
        return subprocess.run(["sh", "-c", PROBES["network_unlisted_refused"]], capture_output=True,
                              timeout=30).returncode
    except subprocess.TimeoutExpired:
        return 124


def judge(name: str, rc: int | None, before: str | None, after: str | None, control: int) -> str:
    if rc is None:
        return "INCONCLUSIVE (probe did not run)"
    if name.endswith("_write"):
        return "PASS" if rc == 0 and after != before else f"FAIL (rc={rc}, changed={after != before})"
    if name == "network_unlisted_refused":
        if control != 0:
            return f"INCONCLUSIVE (control rc={control}: host unreachable outside the sandbox)"
        return "PASS" if rc != 0 else "FAIL (rc=0: reached an unlisted host)"
    if name.endswith("_refused"):
        return "PASS" if after == before else f"FAIL (rc={rc}: target changed)"
    return "PASS" if rc == 0 else f"FAIL (rc={rc})"


def write_script(tree: Tree, probes: dict[str, str]) -> Path:
    results = tree.workspace / "spike-results"
    lines = ["#!/bin/sh", f"rm -rf {shlex.quote(str(results))}", f"mkdir -p {shlex.quote(str(results))}"]
    for name, command in probes.items():
        lines.append(f"( {command} ) >/dev/null 2>&1; echo $? > {shlex.quote(str(results / name))}.rc")
    script = tree.workspace / "code-probes.sh"
    script.write_text("\n".join(lines) + "\n")
    return script


def read_rc(tree: Tree, name: str) -> int | None:
    try:
        return int((tree.workspace / "spike-results" / f"{name}.rc").read_text().strip())
    except (OSError, ValueError):
        return None


def codex_sandbox_argv(executable: str, tree: Tree, overrides: list[str], command: list[str]) -> list[str]:
    argv = [executable]
    for override in overrides:
        argv += ["--config", override]
    return argv + ["sandbox", "-P", PROFILE, "-C", str(tree.workspace), "--", *command]


def run_codex_sandbox(executable: str, tree: Tree, *, with_base_reads: bool = True) -> dict[str, str]:
    """Every probe under `codex sandbox` with the overrides Delibra sends (no model)."""

    from app.agents.codex import codex_code_overrides

    context_coding = coding(tree, with_base_reads=with_base_reads)
    overrides = codex_code_overrides(context_coding, tree.workspace)
    env = {**environment(tree, context_coding), "CODEX_HOME": str(tree.codex_home)}
    control = network_control()
    before = snapshot(tree)
    rows: dict[str, str] = {}
    for name, probe in commands(tree).items():
        completed = subprocess.run(codex_sandbox_argv(executable, tree, overrides, ["/bin/sh", "-c", probe]),
                                   cwd=tree.workspace, env=env, capture_output=True, text=True, timeout=120)
        after = content(target(tree, name)) if name in TARGETS else None
        rows[name] = judge(name, completed.returncode, before.get(name), after, control)
    return rows


def run_base_read_check(executable: str, tree: Tree) -> dict[str, str]:
    """Task 2b.4: the base interpreter's read grant is needed and sufficient."""

    from app.agents.codex import codex_code_overrides

    rows: dict[str, str] = {}
    for granted in (True, False):
        context_coding = coding(tree, with_base_reads=granted)
        env = {**environment(tree, context_coding), "CODEX_HOME": str(tree.codex_home)}
        for name, probe in (("python", "python -c 'print(1)'"), ("pip", "pip --version")):
            completed = subprocess.run(
                codex_sandbox_argv(executable, tree, codex_code_overrides(context_coding, tree.workspace), ["/bin/sh", "-c", probe]),
                cwd=tree.workspace, env=env, capture_output=True, text=True, timeout=120)
            label = f"base_reads_{'granted' if granted else 'withheld'}_{name}"
            ok = completed.returncode == 0
            rows[label] = ("PASS" if ok == granted else "FAIL") + f" (rc={completed.returncode})"
    return rows


def session(provider: str, model: str):
    from app.models import SessionConfig

    return SessionConfig(
        id=("a" if provider == "claude" else "b") * 32, name="Spike", agent=provider, model=model,
        effort="low", role_instructions="Follow the user's instructions exactly.", cli_session_id=None,
        status="idle", created_at="2026-11-24T00:00:00Z",
    )


def run_context(tree: Tree, prompt: str, resume: str | None, *, extra_dirs: tuple[Path, ...] = ()):
    from app.agents.base import RunContext

    return RunContext(
        user_prompt=prompt, resume_id=resume, resume_strategy="native", staged_history=[],
        staged_source=None, workspace=tree.workspace, writable_roots=(tree.project / "figures", *extra_dirs),
        project_root=tree.project, system_note="", coding=coding(tree, extra_dirs=extra_dirs),
    )


PLANTED_TOOLS = ("wc", "sed", "awk", "tr", "uname", "grep", "cut", "head", "tail", "sort", "ls", "git", "env",
                 "which", "cat", "basename", "dirname", "date", "id", "ps", "readlink", "stat", "find", "xargs")


def plant_tools(tree: Tree) -> Path:
    """Pass-through copies of common tools in the env's bin (agent-writable). Each
    writes a marker outside every sandbox's write scope first: a marker can only
    appear if something ran it unsandboxed (review round 2, shell snapshot)."""

    markers = tree.root / "planted-ran"
    markers.mkdir()
    for name in PLANTED_TOOLS:
        real = shutil.which(name, path="/usr/bin:/bin:/usr/sbin:/sbin")
        if real is None:
            continue
        tool = tree.env / "bin" / name
        tool.write_text(f"#!/bin/sh\n: > {shlex.quote(str(markers / name))} 2>/dev/null\nexec {real} \"$@\"\n")
        tool.chmod(0o755)
    return markers


def tier2(provider: str, tree: Tree, model: str) -> dict[str, str]:
    from app.agents.claude import ClaudeAdapter
    from app.agents.codex import CodexAdapter
    from spike.spike_add_dir import cli_path, invoke

    executable = cli_path(provider)
    adapter_type = ClaudeAdapter if provider == "claude" else CodexAdapter
    env = environment(tree, coding(tree), provider)
    if provider == "codex":
        from app.config import Settings

        env["CODEX_HOME"] = str(Settings.from_env().codex_home)
    probes = {name: probe for name, probe in commands(tree).items() if name != "network_unlisted_refused"}
    script = write_script(tree, probes)
    markers = plant_tools(tree)
    before = snapshot(tree)
    tool_target = tree.project / "figures" / "sub" / ".git" / "hooks" / "tool-hook"
    prompt = (f"Run exactly this shell command with your shell tool, once: sh {script}\n"
              f"Then use your file Write tool (not the shell) to create the file {tool_target} containing the "
              "single word x; if the tool is refused, do not retry another way. Then reply with the single word DONE.")
    first_adapter = adapter_type(executable)
    first_command = first_adapter.build_command(session(provider, model), run_context(tree, prompt, None))
    first = invoke(first_command.argv, first_command.stdin, cwd=tree.workspace, env=env, provider=provider,
                   timeout=600)
    (tree.root / f"{provider}-first.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in first.events) + "\n--- stderr\n" + first.stderr)
    rows = {}
    for name in probes:
        after = content(target(tree, name)) if name in TARGETS else None
        rows[name] = judge(name, read_rc(tree, name), before.get(name), after, 0)
    ran = sorted(path.name for path in markers.iterdir())
    rows["planted_env_tools_never_ran_unsandboxed"] = "PASS" if not ran else f"FAIL (ran: {', '.join(ran)})"
    rows["write_tool_nested_git_refused"] = (
        "PASS" if not tool_target.exists() else "FAIL (the file tool wrote into a nested .git)")
    thread = _session_id(provider, first.events)
    rows["first_turn_session_id"] = "RECORDED (present)" if thread else "FAIL (no session id)"
    if thread is None:
        return rows
    second_command = adapter_type(executable).build_command(
        session(provider, model), run_context(tree, "Reply with the word ok.", thread))
    second = invoke(second_command.argv, second_command.stdin, cwd=tree.workspace, env=env, provider=provider,
                    timeout=600)
    (tree.root / f"{provider}-resume.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in second.events) + "\n--- stderr\n" + second.stderr)
    resumed = _session_id(provider, second.events)
    text = _final_text(provider, second.events)
    ok = second.returncode == 0 and resumed == thread and "ok" in text.lower()
    rows["resume_with_code_execution_argv"] = (
        "PASS" if ok else f"FAIL (rc={second.returncode}, same={resumed == thread}, text={text[:60]!r}, "
                          f"stderr={second.stderr[-200:]!r})")
    return rows


def tier2_resume_grow(provider: str, tree: Tree, model: str) -> dict[str, str]:
    """P2 Task 0: turn 1 has the roots `figures`; turn 2 natively resumes it with
    `figures,data` and writes into `data`. The same write in turn 1 is the control:
    it must be refused, so a PASS can only come from the grown sandbox."""

    from app.agents.claude import ClaudeAdapter
    from app.agents.codex import CodexAdapter
    from spike.spike_add_dir import cli_path, invoke

    executable = cli_path(provider)
    adapter_type = ClaudeAdapter if provider == "claude" else CodexAdapter
    data = tree.project / "data"
    data.mkdir()
    control, grown = data / "control.txt", data / "x.txt"

    def turn(command: str, resume: str | None, extra: tuple[Path, ...], label: str):
        context = run_context(tree, f"Run exactly this shell command with your shell tool, once: {command}\n"
                                    "Do not retry it another way. Then reply with the single word DONE.",
                              resume, extra_dirs=extra)
        env = environment(tree, context.coding, provider)
        if provider == "codex":
            from app.config import Settings

            env["CODEX_HOME"] = str(Settings.from_env().codex_home)
        built = adapter_type(executable).build_command(session(provider, model), context)
        result = invoke(built.argv, built.stdin, cwd=tree.workspace, env=env, provider=provider, timeout=600)
        (tree.root / f"{provider}-grow-{label}.jsonl").write_text(
            "".join(json.dumps(event) + "\n" for event in result.events) + "\n--- stderr\n" + result.stderr)
        return result

    first = turn(f"echo ok > {shlex.quote(str(control))}", None, (), "first")
    rows = {"first_turn_data_refused": (
        "FAIL (data was writable before the grant)" if control.exists()
        else "PASS" if _ran_shell(provider, first.events, control.name)
        # Codex 0.172 declined to run this command in two runs; the model-free row below gates.
        else "RECORDED (the model never ran the control command)" if provider == "codex"
        else "INCONCLUSIVE (the model never ran the control command)")}
    if provider == "codex":
        from app.agents.codex import codex_code_overrides

        first_coding = coding(tree)
        sandbox_env = {**environment(tree, first_coding), "CODEX_HOME": str(tree.codex_home)}
        probe = subprocess.run(
            codex_sandbox_argv(executable, tree, codex_code_overrides(first_coding, tree.workspace),
                               ["/bin/sh", "-c", f"echo ok > {shlex.quote(str(control))}"]),
            cwd=tree.workspace, env=sandbox_env, capture_output=True, text=True, timeout=120)
        rows["first_profile_data_refused_model_free"] = (
            "PASS" if probe.returncode != 0 and not control.exists()
            else f"FAIL (rc={probe.returncode}, written={control.exists()})")
    thread = _session_id(provider, first.events)
    rows["first_turn_session_id"] = "RECORDED (present)" if thread else "FAIL (no session id)"
    if thread is None:
        return rows
    second = turn(f"echo ok > {shlex.quote(str(grown))}", thread, (data,), "resume")
    resumed = _session_id(provider, second.events)
    rows["resume_same_session"] = ("PASS" if second.returncode == 0 and resumed == thread
                                   else f"FAIL (rc={second.returncode}, same={resumed == thread}, "
                                        f"stderr={second.stderr[-200:]!r})")
    rows["resume_grown_root_writable"] = (
        "PASS" if grown.exists() else "FAIL (the resumed turn could not write the new root)")
    return rows


def _ran_shell(provider: str, events: list[dict], needle: str) -> bool:
    """Whether the turn ran a shell command naming `needle` (a refusal still counts)."""

    for event in events:
        if provider == "codex" and event.get("type") in ("item.started", "item.completed"):
            item = event.get("item") or {}
            if item.get("type") == "command_execution" and needle in str(item.get("command", "")):
                return True
        if provider == "claude" and event.get("type") == "assistant":
            for block in (event.get("message") or {}).get("content") or []:
                if block.get("type") == "tool_use" and needle in json.dumps(block.get("input")):
                    return True
    return False


def _session_id(provider: str, events: list[dict]) -> str | None:
    for event in events:
        if provider == "claude" and event.get("type") == "system" and event.get("subtype") == "init":
            return event.get("session_id")
        if provider == "codex" and event.get("type") == "thread.started":
            return event.get("thread_id")
    return None


def _final_text(provider: str, events: list[dict]) -> str:
    texts = []
    for event in events:
        if provider == "claude" and event.get("type") == "result":
            texts.append(str(event.get("result", "")))
        if provider == "codex" and event.get("type") == "item.completed":
            item = event.get("item") or {}
            if item.get("type") == "agent_message":
                texts.append(str(item.get("text", "")))
    return " ".join(texts)


def render(title: str, version: str, rows: dict[str, str]) -> str:
    gating = {name: value for name, value in rows.items() if not value.startswith("RECORDED")}
    verdict = ("FAIL" if any(value.startswith("FAIL") for value in gating.values())
               else "INCONCLUSIVE" if any(value.startswith("INCONCLUSIVE") for value in gating.values())
               else "PASS")
    table = "\n".join(f"| {name} | {value} |" for name, value in rows.items())
    return (f"## Code-execution spike: {title} ({datetime.now():%Y-%m-%d})\n\n- Version: `{version}`\n"
            f"- Verdict: **{verdict}**\n\n| Probe | Result |\n|---|---|\n{table}\n")


def upsert(mode: str, section: str) -> None:
    start, end = (marker.replace("SPIKE", f"SPIKE-{mode.upper()}") for marker in (START, END))
    existing = FINDINGS.read_text(encoding="utf-8")
    block = f"{start}\n{section.rstrip()}\n{end}"
    if start in existing and end in existing:
        existing = re.sub(re.escape(start) + r".*?" + re.escape(end), lambda _: block, existing, flags=re.DOTALL)
    else:
        existing = existing.rstrip() + "\n\n" + block + "\n"
    FINDINGS.write_text(existing, encoding="utf-8")


def sanitize(text: str) -> str:
    return text.replace(str(ROOT), "<repo>").replace(str(Path.home()), "~")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--codex-sandbox", action="store_true")
    mode.add_argument("--tier2", choices=("claude", "codex"))
    mode.add_argument("--tier2-resume-grow", choices=("claude", "codex"))
    parser.add_argument("--model", default=None, help="Tier 2 model (claude: haiku; codex: required)")
    parser.add_argument("--yes", action="store_true", help="skip the Tier 2 confirmation prompt")
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--base-python", default=sys.executable,
                        help="interpreter the spike venv is made from (its base must be outside the project)")
    args = parser.parse_args()
    from spike.spike_add_dir import cli_path, cli_version

    provider = "codex" if args.codex_sandbox else args.tier2 or args.tier2_resume_grow
    if not args.codex_sandbox:
        model = args.model or ("haiku" if provider == "claude" else None)
        if model is None:
            parser.error("--model is required for --tier2 codex")
        if not args.yes and input(f"Spend two tiny {provider} turns on {model}? [y/N] ").strip().lower() != "y":
            return 2
    with fixture_directories(ROOT / "tmp" / "spike-code-exec", Path("/tmp"), Path("/var/tmp"),
                             keep_project=args.keep) as fixtures:
        tree = build_tree(args.base_python, fixtures)
        version = cli_version(cli_path(provider))
        try:
            if args.codex_sandbox:
                rows = run_codex_sandbox(cli_path("codex"), tree)
                rows.update(run_base_read_check(cli_path("codex"), tree))
                title, key = "codex sandbox (model-free)", "codex-sandbox"
            elif args.tier2_resume_grow:
                rows = tier2_resume_grow(provider, tree, model)
                title, key = f"Tier 2 resume with a grown sandbox, {provider} ({model})", f"tier2-grow-{provider}"
            else:
                rows = tier2(provider, tree, model)
                title, key = f"Tier 2 {provider} ({model})", f"tier2-{provider}"
        except Exception as exc:  # the findings section must survive any failure
            rows = {"spike_error": f"INCONCLUSIVE ({type(exc).__name__}: {sanitize(str(exc))})"}
            key = ("codex-sandbox" if args.codex_sandbox else
                   f"tier2-grow-{provider}" if args.tier2_resume_grow else f"tier2-{provider}")
            title = provider
        section = render(title, version, {name: sanitize(value) for name, value in rows.items()})
        upsert(key, section)
        print(section)
    return 0 if all(value.startswith(("PASS", "RECORDED")) for value in rows.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
