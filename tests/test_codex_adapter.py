from __future__ import annotations

from dataclasses import replace
import json
import tomllib
from pathlib import Path

import pytest

from app.agents.base import (
    CodingContext, DockerAccess, McpLaunch, RunContext, build_command_environment, shell_only_environment,
)
from app.agents.codex import BUILD_DISABLED_FEATURES, CodexAdapter, codex_code_overrides
from app.models import SessionConfig


FIXTURES = Path(__file__).resolve().parents[1] / "spike" / "fixtures"


def config() -> SessionConfig:
    return SessionConfig(
        id="b" * 32,
        name="critic",
        agent="codex",
        model="gpt-5.4",
        effort="high",
        role_instructions="Begin with ROLE-CODEX-OK.",
        cli_session_id=None,
        status="idle",
        created_at="2026-07-17T00:00:00Z",
        rounds=[],
    )


def developer_instructions(command) -> str:
    values = [
        command.argv[index + 1]
        for index, token in enumerate(command.argv[:-1])
        if token == "--config"
        and command.argv[index + 1].startswith("developer_instructions=")
    ]
    assert len(values) == 1
    return tomllib.loads(values[0])["developer_instructions"]


def parse_fixture(name: str) -> tuple[CodexAdapter, list]:
    adapter = CodexAdapter(executable="/opt/homebrew/bin/codex")
    events = []
    for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines():
        events.extend(adapter.parse_line(line))
    return adapter, events


def context(
    prompt: str,
    *,
    resume_id: str | None = None,
    strategy: str = "native",
    writable_roots: tuple[Path, ...] = (),
) -> RunContext:
    return RunContext(
        user_prompt=prompt,
        resume_id=resume_id,
        resume_strategy=strategy,
        staged_history=[],
        staged_source=None,
        workspace=Path("/session/workspace"),
        writable_roots=writable_roots,
    )


@pytest.mark.parametrize(
    "strategy,resume_id",
    [("native", None), ("native", "thread"), ("stateless", None)],
)
def test_no_codex_prompt_mode_mentions_shared_context(
    strategy: str,
    resume_id: str | None,
) -> None:
    run_context = context("Investigate.", strategy=strategy, resume_id=resume_id)
    command = CodexAdapter().build_command(config(), run_context)
    assert "shared-context" not in command.stdin
    assert "standing requirements" not in command.stdin
    assert command.stdin.endswith("Investigate.")


def test_fixture_extracts_thread_fixed_progress_and_final_message() -> None:
    adapter, events = parse_fixture("codex_first.jsonl")
    init = [event for event in events if event.kind == "init"]
    assert len(init) == 1
    assert init[0].cli_session_id == "00000000-0000-4000-8000-000000000002"

    assert not [event for event in events if event.kind == "text_delta"]
    progress = [event.text for event in events if event.kind == "progress"]
    assert "Running a command" in progress
    assert "Searching the web" in progress
    assert "Codex is working" in progress
    assert all("curl" not in label and "/" not in label for label in progress)

    results = [event for event in events if event.kind == "result"]
    assert len(results) == 1
    assert results[0].text == adapter.final_text()
    assert adapter.final_text().startswith("ROLE-CODEX-OK")


def test_error_and_turn_failed_fixture_are_terminal_errors() -> None:
    _, events = parse_fixture("codex_error.jsonl")
    errors = [event.text for event in events if event.kind == "error"]
    assert errors
    assert any("not supported" in message for message in errors)
    assert not [event for event in events if event.kind == "result"]


def test_non_json_reasoning_and_unknown_provider_payloads_are_safe() -> None:
    adapter = CodexAdapter()
    assert adapter.parse_line("  ") == []
    assert [(event.kind, event.text) for event in adapter.parse_line("bad-json")] == [
        ("error", "Codex emitted malformed JSONL")
    ]

    canary = "PRIVATE-CODEX-REASONING-DO-NOT-LEAK"
    assert adapter.parse_line(
        json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": canary}})
    ) == []
    assert canary not in repr(adapter)


def test_cumulative_agent_text_is_converted_to_append_only_deltas() -> None:
    adapter = CodexAdapter()
    first = adapter.parse_line(
        json.dumps(
            {"type": "item.updated", "item": {"type": "agent_message", "text": "Hello"}}
        )
    )
    second = adapter.parse_line(
        json.dumps(
            {
                "type": "item.updated",
                "item": {"type": "agent_message", "text": "Hello world"},
            }
        )
    )
    assert [event.text for event in [*first, *second]] == ["Hello", " world"]


def test_build_command_first_turn_matches_proven_spike_and_prepends_role() -> None:
    command = CodexAdapter(executable="codex").build_command(
        config(), context("Investigate this.")
    )
    assert command.argv == [
        "codex",
        "--model",
        "gpt-5.4",
        "--config",
        'approval_policy="never"',
        "--search",
        "--cd",
        "/session/workspace",
        "--config",
        'model_reasoning_effort="high"',
        "--config",
        "project_root_markers=[]",
        "--config",
        "project_doc_max_bytes=0",
        # The spike's `--sandbox workspace-write` as a profile that can deny
        # nested `.git`/`.delibra` (final review, item 6).
        "--config",
        'default_permissions="delibra_chat"',
        "--config",
        'permissions={delibra_chat={extends=":workspace", filesystem={":slash_tmp"="read", '
        '"/private/var/tmp"="read", "/var/tmp"="read", '
        '"/session/workspace/**/.git"="deny", "/session/workspace/**/.git/**"="deny", '
        '"/session/workspace/**/.delibra"="deny", "/session/workspace/**/.delibra/**"="deny", '
        '":workspace_roots"={"."="write"}}, network={enabled=false}}}',
        "--config",
        'shell_environment_policy.inherit="all"',
        "--config",
        'developer_instructions="Begin with ROLE-CODEX-OK."',
        "--disable",
        "hooks",
        "--disable",
        "plugins",
        "--disable",
        "apps",
        "--disable",
        "memories",
        "--disable",
        "goals",
        "--disable",
        "multi_agent",
        "exec",
        "--json",
        "--skip-git-repo-check",
        "--ignore-user-config",
        "--ignore-rules",
        "--strict-config",
        "-",
    ]
    assert command.stdin == "Investigate this."


def test_build_command_native_resume_retains_policy() -> None:
    command = CodexAdapter(executable="codex").build_command(
        config(), context("Continue.", resume_id="thread-id")
    )
    exec_index = command.argv.index("exec")
    assert command.argv[exec_index:] == [
        "exec",
        "resume",
        "--json",
        "--skip-git-repo-check",
        "--ignore-user-config",
        "--ignore-rules",
        "--strict-config",
        "thread-id",
        "-",
    ]
    assert command.stdin == "Continue."
    assert 'default_permissions="delibra_chat"' in command.argv[:exec_index]
    assert "--search" in command.argv[:exec_index]


@pytest.mark.parametrize("resume_id", [None, "thread-id"])
def test_codex_writable_roots_are_writes_in_the_chat_profile(
    resume_id: str | None,
) -> None:
    command = CodexAdapter(executable="codex").build_command(
        config(),
        context(
            "Investigate.",
            resume_id=resume_id,
            writable_roots=(Path("/project/zeta"), Path("/project/alpha")),
        ),
    )
    exec_index = command.argv.index("exec")

    assert "--add-dir" not in command.argv
    filesystem = _chat_profile(command.argv[:exec_index])["filesystem"]
    assert [path for path, access in filesystem.items() if access == "write"] == [
        "/project/alpha", "/project/zeta"]


@pytest.mark.parametrize(
    "strategy,resume_id",
    [("native", None), ("native", "thread-id"), ("stateless", None)],
)
def test_every_codex_strategy_carries_developer_role_once(
    strategy: str,
    resume_id: str | None,
) -> None:
    """The role is developer-authority argv, not a user-message duplicate.

    This deliberately overturns the old
    ``..._without_repeating_role`` contract. spike/FINDINGS.md:98 measured the
    role block *persisting* across a native resume on Codex 0.144.5, so the
    role was never lost -- this is about authority and recency, not repair.
    """

    adapter = CodexAdapter(executable="codex")
    command = adapter.build_command(
        config(),
        context("Go.", strategy=strategy, resume_id=resume_id),
    )

    assert developer_instructions(command) == "Begin with ROLE-CODEX-OK."
    assert "ROLE-CODEX-OK" not in command.stdin
    assert "<role_instructions>" not in command.stdin


def test_codex_role_override_is_toml_safe_and_one_argv_element() -> None:
    session = config()
    session.role_instructions = 'Quote "one", newline\nbackslash\\, DEL \x7f and ü.'

    command = CodexAdapter(executable="codex").build_command(session, context("Go."))

    assert developer_instructions(command) == session.role_instructions


def test_build_command_stateless_reapplies_role_history_and_source() -> None:
    run_context = context("Continue with evidence.", strategy="stateless")
    run_context = RunContext(
        user_prompt=run_context.user_prompt,
        resume_id=None,
        resume_strategy="stateless",
        staged_history=[
            Path("inputs/round-03/history/round-01.prompt.md"),
            Path("inputs/round-03/history/round-01.md"),
        ],
        staged_source=Path("inputs/round-03/source.md"),
        workspace=run_context.workspace,
    )
    command = CodexAdapter(executable="codex").build_command(config(), run_context)
    assert developer_instructions(command) == "Begin with ROLE-CODEX-OK."
    assert "<role_instructions>" not in command.stdin
    assert "round-01.prompt.md" in command.stdin
    assert "round-01.md" in command.stdin
    assert "inputs/round-03/source.md" in command.stdin
    assert command.stdin.endswith("Continue with evidence.")


def test_effort_levels_match_installed_codex() -> None:
    assert CodexAdapter.EFFORT_LEVELS == ["minimal", "low", "medium", "high", "xhigh"]


def test_native_resume_after_config_change_matches_real_m4_gate() -> None:
    assert CodexAdapter.RESUME_AFTER_CONFIG_CHANGE is True


def usage_events(name: str) -> tuple[list, list]:
    """Split one m5 fixture's events into billing and occupancy reports.

    The m5 fixtures append the app-owned rollout records after stdout, so the
    adapter sees lines it will never see in production too; parsing them must
    not manufacture a second reading.
    """

    _, events = parse_fixture(f"m5/{name}")
    return (
        [event for event in events if event.kind == "turn_usage"],
        [event for event in events if event.kind == "context_usage"],
    )


def test_codex_bills_a_round_from_turn_completed() -> None:
    billing, _ = usage_events("codex_d_small_fresh.jsonl")

    assert len(billing) == 1
    usage = billing[0].usage
    # Measured, spike/fixtures/m5/codex_d_small_fresh.jsonl (0.162.1). A fresh
    # thread: there, stdout's turn.completed is still exactly one round.
    assert usage.input_tokens == 12260
    assert usage.output_tokens == 5
    assert usage.cache_read_tokens == 10496
    assert usage.cache_creation_tokens == 0
    assert usage.reasoning_tokens == 0
    assert usage.total_cost_usd is None


@pytest.mark.parametrize(
    "name",
    [
        "codex_a_small_fresh.jsonl",
        "codex_d_small_fresh.jsonl",
        "codex_e_model_change.jsonl",
    ],
)
def test_codex_stdout_occupancy_equals_last_token_usage_on_a_fresh_thread(name: str) -> None:
    """On a fresh thread, the stdout sum Delibra reads equals the rollout's proven `last_token_usage`."""

    _, occupancy = usage_events(name)
    rollout_total = None
    for line in (FIXTURES / "m5" / name).read_text(encoding="utf-8").splitlines():
        payload = json.loads(line)
        if payload.get("type") == "token_count":
            rollout_total = payload["info"]["last_token_usage"]["total_tokens"]

    assert rollout_total is not None
    assert occupancy[0].context.used_tokens == rollout_total
    assert occupancy[0].context.numerator_source == "codex_last_token_usage"


@pytest.mark.parametrize("name", ["codex_b_large_resume.jsonl", "codex_c_small_resume.jsonl"])
def test_codex_stdout_reports_the_thread_total_on_a_resumed_turn(name: str) -> None:
    """codex-cli 0.162.1: a resumed turn's stdout is `total_token_usage`, which
    is why the runner bills and sizes Codex rounds from the rollout segment
    (tests/test_codex_rollout.py)."""

    _, occupancy = usage_events(name)
    thread_total = None
    for line in (FIXTURES / "m5" / name).read_text(encoding="utf-8").splitlines():
        payload = json.loads(line)
        if payload.get("type") == "token_count":
            thread_total = payload["info"]["total_token_usage"]["total_tokens"]

    assert thread_total is not None
    assert occupancy[0].context.used_tokens == thread_total


def test_codex_denominator_is_unknown_until_the_rollout_is_read() -> None:
    """`model_context_window` is absent from `exec --json` stdout; Phase 5b's
    rollout reader supplies it. Reporting `unknown` beats guessing."""

    _, occupancy = usage_events("codex_c_small_resume.jsonl")

    assert occupancy[0].context.context_window is None
    assert occupancy[0].context.resolved_model is None


def mutate_turn_completed(name: str, mutate) -> tuple[list, list]:
    adapter = CodexAdapter()
    events = []
    for line in (FIXTURES / "m5" / name).read_text(encoding="utf-8").splitlines():
        payload = json.loads(line)
        if payload.get("type") == "turn.completed":
            mutate(payload)
            line = json.dumps(payload)
        events.extend(adapter.parse_line(line))
    return (
        [event for event in events if event.kind == "turn_usage"],
        [event for event in events if event.kind == "context_usage"],
    )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda payload: payload.pop("usage"),
        lambda payload: payload.update({"usage": {"input_tokens": "many"}}),
        lambda payload: payload.update({"usage": {"input_tokens": -3}}),
        lambda payload: payload.update({"usage": {"output_tokens": 5}}),
    ],
)
def test_codex_occupancy_degrades_to_unknown_rather_than_guessing(mutate) -> None:
    """A partial sum is not occupancy: both components must be numeric."""

    _, occupancy = mutate_turn_completed("codex_c_small_resume.jsonl", mutate)

    for event in occupancy:
        assert event.context.used_tokens is None


def test_codex_reports_no_usage_when_the_provider_reported_none() -> None:
    billing, occupancy = mutate_turn_completed(
        "codex_c_small_resume.jsonl",
        lambda payload: payload.pop("usage"),
    )

    assert billing == []


def coding(allowlist: tuple[str, ...] = ("pypi.org",)) -> CodingContext:
    return CodingContext(
        project_root=Path("/project"),
        temp_dir=Path("/example/.delibra/code-tmp/" + "b" * 32),
        env_dir=Path("/project/envs"),
        env_tool="venv",
        network_allowlist=allowlist,
        base_path="/usr/bin:/bin",
    )


def workspace_overrides(context: CodingContext) -> list[str]:
    return codex_code_overrides(context, Path("/project/workspace"))


def code_context(allowlist: tuple[str, ...] = ("pypi.org",)) -> RunContext:
    return RunContext(
        user_prompt="Build it.",
        resume_id=None,
        resume_strategy="native",
        staged_history=[],
        staged_source=None,
        workspace=Path("/project/.delibra/sessions/Codex/workspace"),
        coding=coding(allowlist),
    )


def test_build_turn_uses_profile_not_legacy_sandbox() -> None:
    argv = CodexAdapter(executable="codex").build_command(config(), code_context()).argv
    assert "--sandbox" not in argv
    assert "--search" in argv  # research stays (D, Research tools)
    assert argv[argv.index('approval_policy="never"') - 1] == "--config"
    assert "--ask-for-approval" not in argv
    assert "plugins" in {argv[i + 1] for i, item in enumerate(argv) if item == "--disable"}
    assert not any("sandbox_workspace_write" in item for item in argv)
    assert argv[argv.index("--cd") + 1] == str(code_context().workspace)
    assert "--strict-config" in argv
    disabled = {argv[index + 1] for index, item in enumerate(argv) if item == "--disable"}
    assert set(BUILD_DISABLED_FEATURES) <= disabled
    assert BUILD_DISABLED_FEATURES == (
        "system_proxy_fallback",
        "computer_use",
        "browser_use",
        "browser_use_external",
        "browser_use_full_cdp_access",
        "browser_annotation_api",
        "in_app_browser",
    )
    # Hosted search stays for research; it cannot reach this machine.
    assert "--search" in argv
    for override in codex_code_overrides(coding(), code_context().workspace):
        assert override in argv


def test_build_overrides_allow_only_listed_hosts_through_the_proxy() -> None:
    overrides = workspace_overrides(coding(("pypi.org", "github.com")))
    assert 'default_permissions="delibra_build"' in overrides
    assert not any(item.startswith("web_search") for item in overrides)
    assert (
        "features.network_proxy={enabled=true, allow_local_binding=false, "
        "allow_upstream_proxy=false}"
    ) in overrides
    profile = next(item for item in overrides if item.startswith("permissions="))
    assert 'network={enabled=true, domains={"pypi.org"="allow", "github.com"="allow"}}' in profile
    assert '":root"="deny"' in profile
    assert '"/project"="read"' in profile
    command_env = next(item for item in overrides if item.startswith("shell_environment_policy="))
    assert '"PIP_CACHE_DIR"="/example/.delibra/code-tmp/' in command_env
    assert '"VIRTUAL_ENV"="/project/envs"' in command_env
    # R1-S1: the environment's bin reaches shell commands only, never the CLI process.
    assert '"PATH"="/project/envs/bin:/usr/bin:/bin"' in command_env


def test_empty_allowlist_disables_command_network() -> None:
    overrides = workspace_overrides(coding(()))
    profile = next(item for item in overrides if item.startswith("permissions="))
    assert "network={enabled=false}" in profile
    assert not any(item.startswith("features.network_proxy") for item in overrides)


SOCKET = "/home/.delibra/lima/delibra-0123456789/sock/docker.sock"


def docker_coding(allowlist: tuple[str, ...] = ("pypi.org",)) -> CodingContext:
    return replace(coding(allowlist), docker=DockerAccess(
        socket=Path(SOCKET),
        cli_read_roots=(Path("/Applications/Docker.app/Contents/Resources/bin"),),
    ))


def test_docker_profile_allows_exactly_the_project_socket() -> None:
    profile = next(
        item for item in workspace_overrides(docker_coding()) if item.startswith("permissions=")
    )
    assert (
        'network={enabled=true, domains={"pypi.org"="allow"}, '
        f'unix_sockets={{"{SOCKET}"="allow"}}}}'
    ) in profile
    assert '"/Applications/Docker.app/Contents/Resources/bin"="read"' in profile
    assert "dangerously_allow_all_unix_sockets" not in profile


def test_docker_profile_with_an_empty_allowlist_proxies_only_the_socket() -> None:
    # Codex honours unix_sockets only through its network proxy (S4 and a
    # `codex sandbox` probe, 2026-10-21); with no domains the proxy refuses
    # every host (403), so command network stays off.
    overrides = workspace_overrides(docker_coding(()))
    profile = next(item for item in overrides if item.startswith("permissions="))
    assert f'network={{enabled=true, domains={{}}, unix_sockets={{"{SOCKET}"="allow"}}}}' in profile
    assert (
        "features.network_proxy={enabled=true, allow_local_binding=false, "
        "allow_upstream_proxy=false}"
    ) in overrides
    without_docker = workspace_overrides(coding(()))
    assert not any(item.startswith("features.network_proxy") for item in without_docker)


def test_docker_command_environment_points_the_cli_at_the_socket() -> None:
    environment = build_command_environment(docker_coding())
    assert environment["DOCKER_HOST"] == f"unix://{SOCKET}"
    assert environment["DOCKER_CONFIG"] == "/example/.delibra/code-tmp/" + "b" * 32 + "/docker"
    assert environment["DOCKER_CLI_HINTS"] == "false"
    assert not any(key.startswith("DOCKER") for key in build_command_environment(coding()))


def test_build_command_environment_fixes_git_and_pip_under_the_sandbox() -> None:
    # S1 (2026-10-15): with HOME unreadable, git dies on ~/.gitconfig (EPERM)
    # and pip's macOS trust-store lookup fails (OSStatus -26276); these keep
    # both working without widening the sandbox.
    environment = build_command_environment(coding())
    assert environment == {
        "TMPDIR": "/example/.delibra/code-tmp/" + "b" * 32,
        "PIP_CACHE_DIR": "/example/.delibra/code-tmp/" + "b" * 32 + "/pip-cache",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "XDG_CONFIG_HOME": "/example/.delibra/code-tmp/" + "b" * 32 + "/xdg",
        "PIP_USE_DEPRECATED": "legacy-certs",
    }
    command_env = next(
        item for item in workspace_overrides(coding())
        if item.startswith("shell_environment_policy=")
    )
    for key, value in environment.items():
        assert f'"{key}"="{value}"' in command_env


def test_build_profile_grants_read_only_system_roots() -> None:
    # S2 (2026-10-15): /usr/bin/git is an xcrun shim; with `:root` denied it
    # cannot find the developer tools unless their directory is readable.
    tools = Path("/Library/Developer/CommandLineTools")
    context = CodingContext(
        project_root=Path("/project"),
        temp_dir=Path("/example/.delibra/code-tmp/" + "b" * 32),
        env_dir=Path("/project/envs"),
        env_tool="venv",
        network_allowlist=("pypi.org",),
        read_roots=(tools,),
    )
    profile = next(item for item in workspace_overrides(context) if item.startswith("permissions="))
    assert '"/Library/Developer/CommandLineTools"="read"' in profile
    assert '"/Library/Developer/CommandLineTools"="write"' not in profile


def test_a_codex_system_note_follows_the_developer_instructions() -> None:
    run_context = replace(
        context("Investigate."), system_note="Notes the user sent to you are in /w/delibra-notes.json."
    )
    command = CodexAdapter().build_command(config(), run_context)
    assert developer_instructions(command) == (
        "Begin with ROLE-CODEX-OK.\n\nNotes the user sent to you are in /w/delibra-notes.json."
    )
    assert "delibra-notes.json" not in command.stdin


GLOBAL = "Global instructions from the user:\nBe concise."


def test_a_codex_chat_turn_puts_the_global_instruction_first() -> None:
    run_context = replace(context("Investigate."), system_note="NOTE", global_instruction="Be concise.\n")
    command = CodexAdapter().build_command(config(), run_context)
    assert developer_instructions(command) == f"{GLOBAL}\n\nBegin with ROLE-CODEX-OK.\n\nNOTE"
    assert "Be concise." not in command.stdin


def test_a_codex_build_turn_carries_the_global_instruction_before_the_role() -> None:
    command = CodexAdapter(executable="codex").build_command(
        config(), replace(code_context(), global_instruction="Be concise.")
    )
    assert developer_instructions(command) == f"{GLOBAL}\n\nBegin with ROLE-CODEX-OK."


def test_a_codex_build_turn_without_a_global_instruction_keeps_the_role_exactly() -> None:
    command = CodexAdapter(executable="codex").build_command(config(), code_context())
    assert developer_instructions(command) == "Begin with ROLE-CODEX-OK."


def test_an_empty_model_leaves_the_choice_to_the_cli() -> None:
    for run_context in (context("Hi."), code_context()):
        argv = CodexAdapter(executable="codex").build_command(replace(config(), model=""), run_context).argv
        assert "--model" not in argv and "-m" not in argv


def test_command_environment_points_uv_at_the_turn_temp_and_the_environment() -> None:
    base = coding()
    assert not any(key.startswith("UV_") for key in build_command_environment(base))
    with_uv = replace(base, env_dir=Path("/project/.venv"), env_tool="uv", uv_dir=Path("/opt/uv/bin"))
    environment = build_command_environment(with_uv)
    assert environment["UV_CACHE_DIR"] == "/example/.delibra/code-tmp/" + "b" * 32 + "/uv-cache"
    assert environment["UV_PYTHON_DOWNLOADS"] == "never"
    shell = shell_only_environment(with_uv)
    assert shell["UV_PROJECT_ENVIRONMENT"] == "/project/.venv"
    assert shell["VIRTUAL_ENV"] == "/project/.venv"
    assert shell["PATH"] == "/project/.venv/bin:/opt/uv/bin:/usr/bin:/bin"
    assert not {"PATH", "VIRTUAL_ENV", "CONDA_PREFIX", "UV_PROJECT_ENVIRONMENT"} & set(environment)


def test_docker_bin_is_last_on_the_shell_path_only() -> None:
    base = docker_coding()
    with_bin = replace(base, docker=replace(base.docker, bin_dir=Path("/Applications/Docker.app/Contents/Resources/bin")))
    shell = shell_only_environment(with_bin)
    assert shell["PATH"].endswith(":/Applications/Docker.app/Contents/Resources/bin")


def _code_context(tmp_path: Path, *, resume: str | None = None, docker: DockerAccess | None = None) -> RunContext:
    project = tmp_path / "project"
    workspace = project / ".delibra/sessions/A/workspace"
    return RunContext(
        user_prompt="Hi", resume_id=resume, resume_strategy="native", staged_history=[],
        staged_source=None, workspace=workspace, writable_roots=(project / "figures",),
        project_root=project, system_note="NOTE",
        coding=CodingContext(
            project_root=project, temp_dir=tmp_path / "tmp", env_dir=project / "envs",
            env_tool="venv", network_allowlist=("pypi.org",),
            read_roots=(tmp_path / "base-python",),
            write_dirs=(project / "figures",), write_files=(project / "pyproject.toml",),
            docker=docker,
        ),
    )


def test_codex_code_execution_profile_and_resume(tmp_path: Path) -> None:
    argv = CodexAdapter("codex").build_command(config(), _code_context(tmp_path, resume="t1")).argv
    joined = " ".join(argv)
    project = (tmp_path / "project").as_posix()
    assert f'"{project}"="read"' in joined
    assert f'"{(tmp_path / "base-python").as_posix()}"="read"' in joined
    assert f'"{project}/figures"="write"' in joined and f'"{project}/pyproject.toml"="write"' in joined
    assert f'"{(tmp_path / "tmp").as_posix()}"="write"' in joined
    assert '":workspace_roots"={"."="write"}' in joined
    assert '":root"="deny"' in joined
    assert argv[argv.index("--cd") + 1] == (tmp_path / "project/.delibra/sessions/A/workspace").as_posix()
    assert argv[-9:] == ["exec", "resume", "--json", "--skip-git-repo-check", "--ignore-user-config",
                         "--ignore-rules", "--strict-config", "t1", "-"]
    assert "--sandbox" not in argv and "--add-dir" not in argv
    assert "NOTE" in joined
    for feature in BUILD_DISABLED_FEATURES:
        assert ["--disable", feature] == argv[argv.index(feature) - 1: argv.index(feature) + 1]


def test_codex_code_execution_fresh_turn_and_docker_socket(tmp_path: Path) -> None:
    docker = DockerAccess(socket=tmp_path / "docker.sock", cli_read_roots=(tmp_path / "docker-bin",))
    argv = CodexAdapter("codex").build_command(config(), _code_context(tmp_path, docker=docker)).argv
    joined = " ".join(argv)
    assert "resume" not in argv and argv[-1] == "-"
    assert argv[argv.index("--cd") + 1] == (tmp_path / "project/.delibra/sessions/A/workspace").as_posix()
    assert f'unix_sockets={{"{(tmp_path / "docker.sock").as_posix()}"="allow"}}' in joined
    assert f'"{(tmp_path / "docker-bin").as_posix()}"="read"' in joined


def test_codex_code_execution_stateless_prompt_lists_history(tmp_path: Path) -> None:
    context = replace(_code_context(tmp_path), resume_strategy="stateless",
                      staged_history=[Path("inputs/round-02/history-01.md")])
    command = CodexAdapter("codex").build_command(config(), context)
    assert "resume" not in command.argv
    assert "inputs/round-02/history-01.md" in command.stdin


def test_codex_code_execution_denies_nested_git_folders(tmp_path: Path) -> None:
    joined = " ".join(CodexAdapter("codex").build_command(config(), _code_context(tmp_path)).argv)
    figures = (tmp_path / "project" / "figures").as_posix()
    assert f'"{figures}/**/.git"="deny"' in joined and f'"{figures}/**/.git/**"="deny"' in joined


def test_codex_code_execution_keeps_nested_git_and_delibra_read_only_everywhere_it_writes(tmp_path: Path) -> None:
    joined = " ".join(CodexAdapter("codex").build_command(config(), _code_context(tmp_path)).argv)
    project = (tmp_path / "project").as_posix()
    bases = (f"{project}/figures", (tmp_path / "tmp").as_posix(), f"{project}/.delibra/sessions/A/workspace")
    # R2-S2-1 / R2-S2-4: no nested repository or Delibra folder can be staged in
    # the temp dir or the workspace and moved into a root.
    for base in bases:
        for suffix in ("/**/.git", "/**/.git/**", "/**/.delibra", "/**/.delibra/**"):
            assert f'"{base}{suffix}"="deny"' in joined, (base, suffix)
    assert '":slash_tmp"="read"' in joined


def test_codex_code_execution_keeps_var_tmp_read_only(tmp_path: Path) -> None:
    joined = " ".join(CodexAdapter("codex").build_command(config(), _code_context(tmp_path)).argv)
    # R3-S2-4: /var/tmp was a second staging place for a nested .git or .delibra.
    assert '"/private/var/tmp"="read"' in joined and '"/var/tmp"="read"' in joined


def test_codex_code_execution_denies_everything_beneath_a_file_root(tmp_path: Path) -> None:
    joined = " ".join(CodexAdapter("codex").build_command(config(), _code_context(tmp_path)).argv)
    pyproject = (tmp_path / "project" / "pyproject.toml").as_posix()
    # A file grant never needs children: replaced by a folder, it must not hold a
    # nested repository whose hooks or config git would honour (proven under
    # `codex sandbox`, Codex 0.172.0: `<file>/**` deny refuses every child).
    assert f'"{pyproject}"="write"' in joined
    assert f'"{pyproject}/**"="deny"' in joined


# --- Final review, item 6: agents without code execution get the nested deny rules ---------


def _chat_profile(argv: list[str]) -> dict:
    [profile] = [argv[index + 1] for index, item in enumerate(argv[:-1])
                 if item == "--config" and argv[index + 1].startswith("permissions=")]
    return tomllib.loads(profile)["permissions"]["delibra_chat"]


@pytest.mark.parametrize("resume_id", [None, "thread-id"])
def test_a_chat_turn_runs_a_profile_that_denies_nested_git_and_delibra(resume_id) -> None:
    argv = CodexAdapter(executable="codex").build_command(
        config(),
        context("Investigate.", resume_id=resume_id,
                writable_roots=(Path("/project/zeta"), Path("/project/alpha"))),
    ).argv
    exec_index = argv.index("exec")
    assert "--sandbox" not in argv and "--add-dir" not in argv
    assert not any("sandbox_workspace_write" in item for item in argv)
    assert 'default_permissions="delibra_chat"' in argv[:exec_index]
    profile = _chat_profile(argv)
    assert profile["extends"] == ":workspace"
    assert profile["network"] == {"enabled": False}
    filesystem = profile["filesystem"]
    assert filesystem[":workspace_roots"] == {".": "write"}
    assert filesystem[":slash_tmp"] == filesystem["/var/tmp"] == filesystem["/private/var/tmp"] == "read"
    assert filesystem["/project/alpha"] == filesystem["/project/zeta"] == "write"
    for base in ("/project/alpha", "/project/zeta", "/session/workspace"):
        for suffix in ("/**/.git", "/**/.git/**", "/**/.delibra", "/**/.delibra/**"):
            assert filesystem[base + suffix] == "deny", base + suffix
    assert argv[argv.index("--cd") + 1] == "/session/workspace"
    assert "--search" in argv[:exec_index]
    assert 'shell_environment_policy.inherit="all"' in argv[:exec_index]


def test_on_linux_a_codex_chat_turn_asks_not_to_write_private_folders(monkeypatch) -> None:
    """Ubuntu U1 (user decision 2026-12-09): Codex's Linux sandbox cannot refuse a new
    nested `.git` or `.delibra`, so the turn is asked not to write one (a soft layer)."""

    import app.agents.codex as codex_module

    run_context = replace(context("Investigate."), system_note="NOTE")
    on_mac = developer_instructions(CodexAdapter().build_command(config(), run_context))
    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    on_linux = developer_instructions(CodexAdapter().build_command(config(), run_context))
    assert on_mac == "Begin with ROLE-CODEX-OK.\n\nNOTE"
    assert on_linux == f"{on_mac}\n\n{codex_module.LINUX_PRIVATE_FOLDERS_NOTE}"
    assert "`.git`" in codex_module.LINUX_PRIVATE_FOLDERS_NOTE
    assert "`.delibra`" in codex_module.LINUX_PRIVATE_FOLDERS_NOTE
    resumed = CodexAdapter().build_command(config(), replace(run_context, resume_id="t-1"))
    assert developer_instructions(resumed) == on_linux


def test_on_linux_the_chat_profile_caps_its_glob_scan_and_macos_is_unchanged(monkeypatch) -> None:
    """Ubuntu U1: without a cap, Codex reports every `**` deny as an `error` item on Linux,
    which failed every chat turn; 64 keeps the existing-file masking of an unbounded scan."""

    from app.agents.codex import codex_chat_overrides

    def profile() -> str:
        return next(item for item in codex_chat_overrides([Path("/r")], Path("/w")) if item.startswith("permissions="))

    on_mac = profile()
    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    on_linux = profile()
    assert "glob_scan_max_depth" not in on_mac
    assert on_linux == on_mac.replace("filesystem={", "filesystem={glob_scan_max_depth=64, ", 1)


def test_an_integer_past_pythons_digit_limit_is_malformed_jsonl_not_a_crash() -> None:
    # json.loads raises a plain ValueError (not JSONDecodeError) past 4300 digits.
    line = '{"type": "turn.completed", "usage": {"input_tokens": ' + "9" * 5000 + "}}"

    events = CodexAdapter().parse_line(line)

    assert [event.kind for event in events] == ["error"]


@pytest.mark.parametrize("resume", [None, "thread"])
@pytest.mark.parametrize("system,enabled", [("linux", True), ("linux", False), ("darwin", True)])
def test_chat_uses_full_access_only_with_a_linux_opt_out(monkeypatch, resume, system, enabled) -> None:
    from app import platform_support as ps

    monkeypatch.setattr(ps, "current_system", lambda: system)
    ps.configure_sandbox_off(("codex",) if enabled else (), False)
    argv = CodexAdapter().build_command(config(), context("Research", resume_id=resume)).argv
    assert ("resume" in argv) == bool(resume)
    # `codex exec` 0.180.0 ignores --ask-for-approval before `exec`; the config value holds.
    assert argv[argv.index('approval_policy="never"') - 1] == "--config"
    assert "--ask-for-approval" not in argv
    assert "--ignore-user-config" in argv and "--strict-config" in argv
    if system == "linux" and enabled:
        assert argv[argv.index("--sandbox") + 1] == "danger-full-access"
        assert not any(arg.startswith(("default_permissions=", "permissions=")) for arg in argv)
        assert any(".delibra" in arg for arg in argv)
    else:
        assert "--sandbox" not in argv and any(arg.startswith("default_permissions=") for arg in argv)


MCP_URL = "http://127.0.0.1:40123/mcp/P/A/round-2-abcdefgh"


def test_codex_mcp_turn_adds_the_server_and_approves_each_tool() -> None:
    turn = replace(context("Hi."), mcp=McpLaunch(MCP_URL, ("ask_user",)))
    argv = CodexAdapter(executable="codex").build_command(config(), turn).argv
    assert argv[1:5] == ["--config", f'mcp_servers.delibra.url="{MCP_URL}"',
                         "--config", 'mcp_servers.delibra.tools.ask_user.approval_mode="approve"']
    assert "--ignore-user-config" in argv and argv.index("exec") > 4


def test_codex_resume_and_code_turns_get_the_same_options() -> None:
    mcp = McpLaunch(MCP_URL, ("ask_user",))
    for turn in (replace(context("Hi.", resume_id="t1"), mcp=mcp), replace(code_context(), mcp=mcp)):
        argv = CodexAdapter(executable="codex").build_command(config(), turn).argv
        assert argv[1:5] == ["--config", f'mcp_servers.delibra.url="{MCP_URL}"',
                             "--config", 'mcp_servers.delibra.tools.ask_user.approval_mode="approve"']


def test_codex_waits_long_enough_for_a_commit_call() -> None:
    mcp = McpLaunch(MCP_URL, ("request_access", "request_commit"))
    argv = CodexAdapter(executable="codex").build_command(config(), replace(code_context(), mcp=mcp)).argv
    assert "mcp_servers.delibra.tool_timeout_sec=180" in argv


def test_codex_without_mcp_is_unchanged() -> None:
    for turn in (context("Hi."), code_context()):
        argv = CodexAdapter(executable="codex").build_command(config(), turn).argv
        assert not any("mcp_servers" in token for token in argv)


def test_codex_reports_delibra_mcp_call_outcomes() -> None:
    adapter = CodexAdapter(executable="codex")
    failed = {"type": "item.completed", "item": {"id": "i1", "type": "mcp_tool_call", "server": "delibra",
              "tool": "ask_user", "result": None, "status": "failed",
              "error": {"message": "MCP tool call cancelled: interactive approval is unavailable in exec mode"}}}
    ok = {"type": "item.completed", "item": {"id": "i2", "type": "mcp_tool_call", "server": "delibra",
          "tool": "ask_user", "result": {"content": []}, "error": None, "status": "completed"}}
    other = {"type": "item.completed", "item": {"id": "i3", "type": "mcp_tool_call", "server": "x",
             "tool": "t", "status": "failed"}}
    calls = [e for line in (failed, ok, other) for e in adapter.parse_line(json.dumps(line)) if e.kind == "mcp_call"]
    assert [(e.text, e.ok) for e in calls] == [("ask_user", False), ("ask_user", True)]

