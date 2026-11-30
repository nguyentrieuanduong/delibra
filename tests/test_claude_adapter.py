from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from app.agents.base import CodingContext, DockerAccess, RunContext
from app.agents.claude import ClaudeAdapter
from app.models import SessionConfig


FIXTURES = Path(__file__).resolve().parents[1] / "spike" / "fixtures"


def config() -> SessionConfig:
    return SessionConfig(
        id="a" * 32,
        name="researcher",
        agent="claude",
        model="sonnet",
        effort="high",
        role_instructions="Begin with ROLE-CLAUDE-OK.",
        cli_session_id=None,
        status="idle",
        created_at="2026-07-17T00:00:00Z",
        rounds=[],
    )


def parse_fixture(name: str) -> tuple[ClaudeAdapter, list]:
    adapter = ClaudeAdapter(executable="/opt/homebrew/bin/claude")
    events = []
    for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines():
        events.extend(adapter.parse_line(line))
    return adapter, events


@pytest.mark.parametrize(
    "strategy,resume_id",
    [("native", None), ("native", "thread"), ("stateless", None)],
)
def test_no_claude_prompt_mode_mentions_shared_context(
    strategy: str,
    resume_id: str | None,
) -> None:
    run_context = RunContext(
        user_prompt="Investigate.",
        resume_id=resume_id,
        resume_strategy=strategy,
        staged_history=[],
        staged_source=None,
        workspace=Path("/session/workspace"),
    )
    command = ClaudeAdapter().build_command(config(), run_context)
    assert "shared-context" not in command.stdin
    assert "standing requirements" not in command.stdin
    assert command.stdin.endswith("Investigate.")


def test_fixture_extracts_session_deltas_progress_and_final_without_duplication() -> None:
    adapter, events = parse_fixture("claude_first.jsonl")

    init = [event for event in events if event.kind == "init"]
    assert len(init) == 1
    assert init[0].cli_session_id == "00000000-0000-4000-8000-000000000001"

    deltas = [event.text for event in events if event.kind == "text_delta"]
    assert deltas
    assert "".join(deltas) == adapter.final_text()
    assert all(delta for delta in deltas)

    progress = {event.text for event in events if event.kind == "progress"}
    assert "Searching the web" in progress
    assert "Reading a file" in progress
    assert "Updating workspace files" in progress
    assert all("/" not in label for label in progress)

    results = [event for event in events if event.kind == "result"]
    assert len(results) == 1
    assert results[0].text == adapter.final_text()


def test_non_json_and_provider_error_are_classified_deliberately() -> None:
    adapter = ClaudeAdapter()
    assert adapter.parse_line("   ") == []
    malformed = adapter.parse_line("not-json")
    assert [(event.kind, event.text) for event in malformed] == [
        ("error", "Claude emitted malformed JSONL")
    ]

    provider_error = adapter.parse_line(
        json.dumps(
            {
                "type": "result",
                "is_error": True,
                "result": "authentication failed",
            }
        )
    )
    assert [(event.kind, event.text) for event in provider_error] == [
        ("error", "authentication failed")
    ]


def test_reasoning_fields_never_escape_normalization() -> None:
    adapter = ClaudeAdapter()
    canary = "PRIVATE-CHAIN-OF-THOUGHT-DO-NOT-LEAK"
    lines = [
        {
            "type": "stream_event",
            "event": {"delta": {"type": "thinking_delta", "thinking": canary}},
        },
        {
            "type": "assistant",
            "message": {"content": [{"type": "thinking", "thinking": canary}]},
        },
    ]
    normalized = [
        event
        for line in lines
        for event in adapter.parse_line(json.dumps(line))
    ]
    assert normalized == []
    assert canary not in repr(normalized)


def test_build_command_first_and_native_resume_match_proven_spike() -> None:
    session = config()
    first = ClaudeAdapter(executable="claude").build_command(
        session,
        RunContext(
            user_prompt="Investigate this.",
            resume_id=None,
            resume_strategy="native",
            staged_history=[],
            staged_source=None,
        ),
    )
    expected = [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--model",
        "sonnet",
        "--effort",
        "high",
        "--append-system-prompt",
        "Begin with ROLE-CLAUDE-OK.",
        "--permission-mode",
        "dontAsk",
        "--tools",
        "Read,Write,Edit,Glob,Grep,WebSearch,WebFetch",
        "--allowedTools",
        "Read(/**),Edit(/**),WebSearch,WebFetch",
        "--safe-mode",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--disable-slash-commands",
        "--no-chrome",
    ]
    assert first.argv == expected
    assert first.stdin == "Investigate this."

    resumed = ClaudeAdapter(executable="claude").build_command(
        session,
        RunContext(
            user_prompt="Continue.",
            resume_id="native-session-id",
            resume_strategy="native",
            staged_history=[],
            staged_source=None,
        ),
    )
    assert resumed.argv == [*expected, "--resume", "native-session-id"]
    assert resumed.stdin == "Continue."


@pytest.mark.parametrize("resume_id", [None, "native-session-id"])
def test_claude_writable_roots_use_repeated_flags_and_exact_edit_rules(
    resume_id: str | None,
) -> None:
    command = ClaudeAdapter(executable="claude").build_command(
        config(),
        RunContext(
            user_prompt="Investigate.",
            resume_id=resume_id,
            resume_strategy="native",
            staged_history=[],
            staged_source=None,
            writable_roots=(Path("/project/zeta"), Path("/project/alpha")),
        ),
    )

    assert [
        command.argv[index + 1]
        for index, value in enumerate(command.argv[:-1])
        if value == "--add-dir"
    ] == ["/project/alpha", "/project/zeta"]
    allowed = command.argv[command.argv.index("--allowedTools") + 1]
    assert allowed == (
        "Read(/**),Edit(/**),WebSearch,WebFetch,"
        "Edit(//project/alpha/**),Edit(//project/zeta/**)"
    )
    assert allowed.count("Edit(//project/") == 2
    system_prompt_index = command.argv.index("--append-system-prompt")
    add_dir_indexes = [
        index
        for index, value in enumerate(command.argv)
        if value == "--add-dir"
    ]
    assert add_dir_indexes
    assert all(index < system_prompt_index for index in add_dir_indexes)


def test_claude_project_root_adds_absolute_read_rule_before_edit_rules() -> None:
    command = ClaudeAdapter(executable="claude").build_command(
        config(),
        RunContext(
            user_prompt="Investigate.",
            resume_id=None,
            resume_strategy="native",
            staged_history=[],
            staged_source=None,
            project_root=Path("/project"),
            writable_roots=(Path("/project/docs"),),
        ),
    )

    allowed = command.argv[command.argv.index("--allowedTools") + 1]
    assert allowed == (
        "Read(/**),Edit(/**),WebSearch,WebFetch,"
        "Read(//project/**),Edit(//project/docs/**)"
    )


@pytest.mark.parametrize(
    ("tool", "label"),
    [("Glob", "Finding files"), ("Grep", "Searching files")],
)
def test_claude_discovery_tools_report_their_own_progress(tool: str, label: str) -> None:
    line = json.dumps(
        {
            "type": "stream_event",
            "event": {"content_block": {"type": "tool_use", "name": tool}},
        }
    )

    events = ClaudeAdapter().parse_line(line)

    assert [(event.kind, event.text) for event in events] == [("progress", label)]


def test_build_command_stateless_reapplies_role_and_lists_staged_history() -> None:
    command = ClaudeAdapter(executable="claude").build_command(
        config(),
        RunContext(
            user_prompt="Continue with the evidence.",
            resume_id=None,
            resume_strategy="stateless",
            staged_history=[
                Path("inputs/round-03/history/round-01.prompt.md"),
                Path("inputs/round-03/history/round-01.md"),
            ],
            staged_source=Path("inputs/round-03/source.md"),
        ),
    )
    assert "Role instructions (reapplied):\nBegin with ROLE-CLAUDE-OK." in command.stdin
    assert "round-01.prompt.md" in command.stdin
    assert "round-01.md" in command.stdin
    assert "inputs/round-03/source.md" in command.stdin
    assert command.stdin.endswith("Continue with the evidence.")


def test_effort_levels_match_installed_claude() -> None:
    assert ClaudeAdapter.EFFORT_LEVELS == ["low", "medium", "high", "xhigh", "max"]


def test_native_resume_after_config_change_matches_real_m4_gate() -> None:
    assert ClaudeAdapter.RESUME_AFTER_CONFIG_CHANGE is True


def usage_events(name: str) -> tuple[list, list]:
    """Split one m5 fixture's events into billing and occupancy reports."""

    _, events = parse_fixture(f"m5/{name}")
    return (
        [event for event in events if event.kind == "turn_usage"],
        [event for event in events if event.kind == "context_usage"],
    )


def test_claude_bills_a_round_from_the_result_line() -> None:
    billing, _ = usage_events("claude_c_small_resume.jsonl")

    assert len(billing) == 1
    usage = billing[0].usage
    # Measured, spike/fixtures/m5/claude_c_small_resume.jsonl.
    assert usage.input_tokens == 2
    assert usage.output_tokens == 4
    assert usage.cache_read_tokens == 40601
    assert usage.cache_creation_tokens == 67
    assert usage.total_cost_usd == pytest.approx(0.1689722)
    assert usage.max_output_tokens == 128000


def test_claude_occupancy_sums_the_three_counters_of_the_final_assistant() -> None:
    _, occupancy = usage_events("claude_c_small_resume.jsonl")

    assert len(occupancy) == 1
    reading = occupancy[0].context
    # 2 + 40601 + 67: no single Claude counter traces a conversation, because a
    # resumed turn reads back as cache_read what the previous turn wrote as
    # cache_creation.
    assert reading.used_tokens == 40670
    assert reading.context_window == 1_000_000
    assert reading.resolved_model == "claude-sonnet-5-5"
    assert reading.numerator_source == "claude_final_assistant"


@pytest.mark.parametrize(
    "name,expected",
    [
        ("claude_a_small_fresh.jsonl", 5770),
        ("claude_b_large_resume.jsonl", 40628),
        ("claude_c_small_resume.jsonl", 40670),
        ("claude_d_small_fresh.jsonl", 5770),
    ],
)
def test_claude_occupancy_traces_the_m5_experiment(
    name: str,
    expected: int,
) -> None:
    """The measured curve: +42 at C against a 34,858-token jump at B, and an
    exact return to A's value on a fresh session at D."""

    _, occupancy = usage_events(name)

    assert occupancy[0].context.used_tokens == expected


STALE_MODEL_USAGE = {"claude-sonnet-5-5": {"contextWindow": 200_000}}


@pytest.mark.parametrize(
    "inject",
    [
        lambda payload: payload.update(
            {"modelUsage": {**STALE_MODEL_USAGE, **payload["modelUsage"]}}
        ),
        lambda payload: payload.update(
            {"modelUsage": {**payload["modelUsage"], **STALE_MODEL_USAGE}}
        ),
    ],
)
def test_claude_context_window_is_keyed_by_the_model_the_turn_resolved(inject) -> None:
    """A run can carry two modelUsage entries; picking the wrong one is a 5x
    error in the denominator. Claude Code 2.1.296 reports only the new
    model's entry after a model change, so the stale one is injected, before
    and after it, so neither positional choice can pass."""

    _, occupancy = mutate_result("claude_e_model_change.jsonl", inject)

    assert occupancy[0].context.resolved_model == "claude-haiku-5-5"
    assert occupancy[0].context.context_window == 1_000_000


def test_claude_occupancy_is_unknown_when_the_assistant_model_is_unrecognized() -> None:
    """The induced-error run answers as `<synthetic>`, not as the resolved
    model, so nothing describes the real conversation."""

    _, occupancy = usage_events("claude_f_induced_error.jsonl")

    assert occupancy == [] or occupancy[0].context.used_tokens is None


def mutate_result(name: str, mutate) -> tuple[list, list]:
    adapter = ClaudeAdapter()
    events = []
    for line in (FIXTURES / "m5" / name).read_text(encoding="utf-8").splitlines():
        payload = json.loads(line)
        if payload.get("type") == "result":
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
        lambda payload: payload.update({"usage": {"input_tokens": True}}),
        lambda payload: payload.update({"total_cost_usd": "free"}),
    ],
)
def test_claude_billing_degrades_to_unknown_rather_than_failing(mutate) -> None:
    billing, _ = mutate_result("claude_c_small_resume.jsonl", mutate)

    for event in billing:
        assert event.usage.reported


@pytest.mark.parametrize(
    "mutate",
    [
        lambda payload: payload.pop("modelUsage"),
        lambda payload: payload.update({"modelUsage": {"claude-sonnet-5-5": "wide"}}),
        lambda payload: payload.update(
            {"modelUsage": {"claude-sonnet-5-5": {"contextWindow": 0}}}
        ),
    ],
)
def test_claude_never_guesses_a_denominator(mutate) -> None:
    _, occupancy = mutate_result("claude_c_small_resume.jsonl", mutate)

    assert occupancy[0].context.context_window is None
    assert occupancy[0].context.used_tokens == 40670


def rate_limit_events(name: str) -> list:
    adapter = ClaudeAdapter()
    events = []
    for line in (FIXTURES / "m5" / name).read_text(encoding="utf-8").splitlines():
        events.extend(adapter.parse_line(line))
    return [event for event in events if event.kind == "rate_limit"]


def rate_limit_from(info: dict) -> list:
    line = json.dumps({"type": "rate_limit_event", "rate_limit_info": info})
    return [
        event for event in ClaudeAdapter().parse_line(line) if event.kind == "rate_limit"
    ]


def test_claude_reports_the_window_its_rate_limit_event_names() -> None:
    events = rate_limit_events("claude_a_small_fresh.jsonl")

    assert len(events) == 1
    reading = events[0].rate_limit
    assert reading.window == "five_hour"
    assert reading.status == "healthy"
    # Measured: resetsAt is epoch seconds, spike/fixtures/m5/claude_a_small_fresh.jsonl.
    assert reading.resets_at == datetime(2026, 10, 16, 18, 10, tzinfo=timezone.utc)
    assert reading.source == "claude_rate_limit_event"


def test_claude_percentages_stay_unknown_because_their_unit_is_unproven() -> None:
    # `utilization` was null on all five Phase 0 turns, and 0.8 is either 0.8%
    # or 80%: structural presence does not establish a unit.
    events = rate_limit_from(
        {
            "rateLimitType": "five_hour",
            "status": "allowed",
            "resetsAt": 1788750000,
            "utilization": 0.8,
        }
    )

    assert events[0].rate_limit.used_percent is None


def test_claude_overage_status_never_decides_the_quota_state() -> None:
    # `overageStatus: rejected` means the account declined pay-as-you-go
    # overage, not that anything was refused: it read `rejected` on all five
    # successful Phase 0 turns, so reading it would pause every single run.
    events = rate_limit_from(
        {
            "rateLimitType": "five_hour",
            "status": "allowed",
            "overageStatus": "rejected",
            "resetsAt": 1788750000,
        }
    )

    assert events[0].rate_limit.status == "healthy"


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("allowed", "healthy"),
        ("allowed_warning", "warning"),
        ("rejected", "rejected"),
        ("throttled_soon", "unknown"),
        (None, "unknown"),
    ],
)
def test_claude_status_maps_to_the_status_only_policy(status, expected: str) -> None:
    events = rate_limit_from(
        {"rateLimitType": "five_hour", "status": status, "resetsAt": 1788750000}
    )

    assert events[0].rate_limit.status == expected


@pytest.mark.parametrize(
    "info",
    [
        {"status": "allowed", "resetsAt": 1788750000},
        {"rateLimitType": "monthly", "status": "allowed", "resetsAt": 1788750000},
        {"rateLimitType": 5, "status": "allowed"},
    ],
)
def test_an_unlabelled_window_is_attributed_to_neither(info: dict) -> None:
    assert rate_limit_from(info) == []


@pytest.mark.parametrize(
    "rate_limit_type", ["seven_day", "seven_day_opus", "seven_day_sonnet"]
)
def test_a_model_scoped_weekly_refusal_is_still_a_weekly_refusal(
    rate_limit_type: str,
) -> None:
    """Phase 8a: dropping these was a missed pause, not a display defect.

    `RateLimitType` also carries per-model weekly limits. Mapping only the
    plain `seven_day` meant a `rejected` on the Sonnet or Opus weekly window
    produced no observation at all, so nothing could pause on it.
    """

    events = rate_limit_from(
        {
            "rateLimitType": rate_limit_type,
            "status": "rejected",
            "resetsAt": 1788750000,
        }
    )

    assert [event.rate_limit.window for event in events] == ["seven_day"]
    assert events[0].rate_limit.status == "rejected"


def test_the_overage_window_is_not_a_subscription_quota() -> None:
    """Phase 0 measured `overageStatus: rejected` on five successful turns.

    `overage` describes whether pay-as-you-go is available, not whether the
    subscription window is exhausted, so it must never reach the policy.
    """

    assert rate_limit_from(
        {"rateLimitType": "overage", "status": "rejected", "resetsAt": 1788750000}
    ) == []


@pytest.mark.parametrize("resets_at", ["soon", -1, None, True])
def test_an_unusable_reset_instant_still_reports_the_status(resets_at) -> None:
    events = rate_limit_from(
        {"rateLimitType": "seven_day", "status": "rejected", "resetsAt": resets_at}
    )

    assert events[0].rate_limit.resets_at is None
    assert events[0].rate_limit.window == "seven_day"
    assert events[0].rate_limit.status == "rejected"


def test_a_rate_limit_event_is_no_longer_an_unknown_event() -> None:
    line = json.dumps({"type": "rate_limit_event", "rate_limit_info": "wrong shape"})

    assert ClaudeAdapter().parse_line(line) == []


def build_context(allowlist: tuple[str, ...] = ("pypi.org",)) -> RunContext:
    return RunContext(
        user_prompt="Build it.",
        resume_id=None,
        resume_strategy="native",
        staged_history=[],
        staged_source=None,
        workspace=Path("/project/.delibra/sessions/Claude/workspace"),
        project_root=Path("/project"),
        coding=CodingContext(
            project_root=Path("/project"),
            temp_dir=Path("/home/.delibra/build-tmp/" + "a" * 32),
            env_dir=Path("/project/envs"),
            env_tool="venv",
            network_allowlist=allowlist,
        ),
    )


def test_build_turn_grants_sandboxed_bash_and_keeps_research_tools() -> None:
    argv = ClaudeAdapter(executable="claude").build_command(config(), build_context()).argv
    assert argv[argv.index("--tools") + 1] == "Read,Write,Edit,Glob,Grep,Bash,WebSearch,WebFetch"
    assert argv[argv.index("--allowedTools") + 1] == (
        "Read(/**),Edit(/**),Bash,WebSearch,WebFetch,"
        "Edit(//home/.delibra/build-tmp/" + "a" * 32 + "/questions/**)"
    )
    # Edit rules cover every built-in file-editing tool; Claude Code has no
    # Write(path) rule form, so none is emitted (spike_add_dir.py rev. 2).
    assert argv[argv.index("--disallowedTools") + 1] == (
        "Edit(/.delibra/**),Edit(/.git/**)"
    )
    assert argv[argv.index("--add-dir") + 1] == "/home/.delibra/build-tmp/" + "a" * 32
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert {entry["name"] for entry in settings["sandbox"]["credentials"]["envVars"]} == {
        "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN", "GH_TOKEN",
        "NPM_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
    }
    assert all(entry["mode"] == "deny" for entry in settings["sandbox"]["credentials"]["envVars"])
    assert settings == {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "autoAllowBashIfSandboxed": True,
            "network": {"allowedDomains": ["pypi.org"], "strictAllowlist": True},
            "filesystem": {
                "denyRead": ["~/"],
                "allowRead": ["/project", "/home/.delibra/build-tmp/" + "a" * 32],
                "denyWrite": ["/project/.delibra", "/project/.git"],
            },
            "credentials": {"envVars": [
                {"name": name, "mode": "deny"} for name in (
                    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN",
                    "GH_TOKEN", "NPM_TOKEN", "AWS_ACCESS_KEY_ID",
                    "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
                )
            ]},
        }
    }
    assert "--safe-mode" in argv


SOCKET = "/home/.delibra/lima/delibra-0123456789/sock/docker.sock"


def docker_build_context() -> RunContext:
    context = build_context()
    assert context.coding is not None
    return replace(context, coding=replace(context.coding, docker=DockerAccess(
        socket=Path(SOCKET),
        cli_read_roots=(Path("/Applications/Docker.app/Contents/Resources/bin"),),
        plugin_dirs=(Path("/Applications/Docker.app/Contents/Resources/cli-plugins"),),
    )))


def test_docker_build_turn_allows_exactly_the_project_socket() -> None:
    argv = ClaudeAdapter(executable="claude").build_command(config(), docker_build_context()).argv
    sandbox = json.loads(argv[argv.index("--settings") + 1])["sandbox"]
    assert sandbox["network"] == {
        "allowedDomains": ["pypi.org"],
        "strictAllowlist": True,
        "allowUnixSockets": [SOCKET],
    }
    assert "allowAllUnixSockets" not in json.dumps(sandbox)
    assert "excludedCommands" not in sandbox
    assert sandbox["filesystem"]["allowRead"] == [
        "/project",
        "/home/.delibra/build-tmp/" + "a" * 32,
        "/Applications/Docker.app/Contents/Resources/bin",
    ]
    plain = ClaudeAdapter(executable="claude").build_command(config(), build_context()).argv
    settings_at = argv.index("--settings") + 1
    assert argv[:settings_at] + argv[settings_at + 1:] == plain[:settings_at] + plain[settings_at + 1:]


def test_build_turn_omits_the_questions_rule_for_an_unsafe_temp_path() -> None:
    context = build_context()
    assert context.coding is not None
    unsafe = replace(
        context,
        coding=replace(context.coding, temp_dir=Path("/home/de,libra/build-tmp/" + "a" * 32)),
    )

    argv = ClaudeAdapter(executable="claude").build_command(config(), unsafe).argv

    assert argv[argv.index("--allowedTools") + 1] == "Read(/**),Edit(/**),Bash,WebSearch,WebFetch"


def test_build_turn_with_empty_allowlist_has_no_domains() -> None:
    argv = ClaudeAdapter(executable="claude").build_command(
        config(), build_context(allowlist=())
    ).argv
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["sandbox"]["network"] == {
        "allowedDomains": [],
        "strictAllowlist": True,
    }


def test_chat_turn_argv_is_unchanged_by_coding_support() -> None:
    argv = ClaudeAdapter(executable="claude").build_command(
        config(),
        RunContext(
            user_prompt="Hi",
            resume_id=None,
            resume_strategy="native",
            staged_history=[],
            staged_source=None,
        ),
    ).argv
    assert "Bash" not in argv[argv.index("--tools") + 1]
    assert "--settings" not in argv
    assert "--disallowedTools" not in argv


@pytest.mark.parametrize("strategy,resume_id", [("native", None), ("native", "thread"), ("stateless", None)])
def test_a_system_note_follows_the_role_and_never_enters_the_prompt(strategy, resume_id) -> None:
    run_context = RunContext(
        user_prompt="Investigate.", resume_id=resume_id, resume_strategy=strategy,
        staged_history=[], staged_source=None, workspace=Path("/session/workspace"),
        system_note="Skills you may read are listed in /p/.delibra/skills/chat-index.md",
    )
    command = ClaudeAdapter().build_command(config(), run_context)
    system = command.argv[command.argv.index("--append-system-prompt") + 1]
    assert system == (
        "Begin with ROLE-CLAUDE-OK.\n\n"
        "Skills you may read are listed in /p/.delibra/skills/chat-index.md"
    )
    if strategy == "stateless":
        assert f"Role instructions (reapplied):\n{system}\n" in command.stdin
    else:
        assert "chat-index.md" not in command.stdin


def test_an_empty_system_note_keeps_the_role_exactly() -> None:
    run_context = RunContext(
        user_prompt="Investigate.", resume_id=None, resume_strategy="native",
        staged_history=[], staged_source=None,
    )
    command = ClaudeAdapter().build_command(config(), run_context)
    assert command.argv[command.argv.index("--append-system-prompt") + 1] == "Begin with ROLE-CLAUDE-OK."


GLOBAL = "Global instructions from the user:\nBe concise."


@pytest.mark.parametrize("strategy", ["native", "stateless"])
def test_the_global_instruction_comes_before_the_role_and_the_note(strategy) -> None:
    run_context = RunContext(
        user_prompt="Investigate.", resume_id=None, resume_strategy=strategy,
        staged_history=[], staged_source=None, workspace=Path("/session/workspace"),
        system_note="NOTE", global_instruction="Be concise.\n",
    )
    command = ClaudeAdapter().build_command(config(), run_context)
    system = command.argv[command.argv.index("--append-system-prompt") + 1]
    assert system == f"{GLOBAL}\n\nBegin with ROLE-CLAUDE-OK.\n\nNOTE"
    if strategy == "native":
        assert "Be concise." not in command.stdin


def test_a_build_turn_carries_the_global_instruction_before_the_role() -> None:
    run_context = replace(build_context(), global_instruction="Be concise.")
    argv = ClaudeAdapter(executable="claude").build_command(config(), run_context).argv
    assert argv[argv.index("--append-system-prompt") + 1] == f"{GLOBAL}\n\nBegin with ROLE-CLAUDE-OK."


def test_a_build_turn_without_a_global_instruction_keeps_the_role_exactly() -> None:
    argv = ClaudeAdapter(executable="claude").build_command(config(), build_context()).argv
    assert argv[argv.index("--append-system-prompt") + 1] == "Begin with ROLE-CLAUDE-OK."


def test_build_argv_grants_the_download_spool_only_when_on() -> None:
    off_context = build_context()
    on_context = replace(off_context, coding=replace(off_context.coding, downloads=True))
    off = ClaudeAdapter(executable="claude").build_command(config(), off_context).argv
    on = ClaudeAdapter(executable="claude").build_command(config(), on_context).argv
    temp = off_context.coding.temp_dir.as_posix()
    rule = f"Edit(/{temp}/downloads/requests/**)"
    allowed_off = off[off.index("--allowedTools") + 1]
    assert rule not in allowed_off
    assert on[on.index("--allowedTools") + 1] == allowed_off + "," + rule
    assert [a for a in on if a != on[on.index("--allowedTools") + 1]] == [
        a for a in off if a != allowed_off
    ]


def test_build_argv_grants_the_convert_spool_beside_the_download_spool() -> None:
    off_context = build_context()
    on_context = replace(off_context, coding=replace(off_context.coding, downloads=True, convert=True))
    on = ClaudeAdapter(executable="claude").build_command(config(), on_context).argv
    off = ClaudeAdapter(executable="claude").build_command(config(), off_context).argv
    temp = off_context.coding.temp_dir.as_posix()
    allowed_on = on[on.index("--allowedTools") + 1]
    assert allowed_on.endswith(f",Edit(/{temp}/downloads/requests/**),Edit(/{temp}/convert/requests/**)")
    assert "convert/requests" not in off[off.index("--allowedTools") + 1]


def test_an_empty_model_leaves_the_choice_to_the_cli() -> None:
    chat = RunContext(user_prompt="Hi.", resume_id=None, resume_strategy="native", staged_history=[],
                      staged_source=None, workspace=Path("/session/workspace"))
    for context in (chat, build_context()):
        argv = ClaudeAdapter(executable="claude").build_command(replace(config(), model=""), context).argv
        assert "--model" not in argv and "-m" not in argv


def _code_context(tmp_path: Path, *, resume: str | None = None, docker: DockerAccess | None = None) -> RunContext:
    project = tmp_path / "project"
    workspace = project / ".delibra/sessions/A/workspace"
    return RunContext(
        user_prompt="Hi", resume_id=resume, resume_strategy="native", staged_history=[],
        staged_source=None, workspace=workspace, writable_roots=(project / "figures",),
        project_root=project, system_note="NOTE",
        coding=CodingContext(
            project_root=project, temp_dir=tmp_path / "tmp", env_dir=project / "envs",
            env_tool="venv", network_allowlist=("pypi.org",), scope="workspace",
            read_roots=(tmp_path / "base-python",),
            write_dirs=(project / "figures",), write_files=(project / "pyproject.toml",),
            docker=docker,
        ),
    )


def test_claude_code_execution_turn_has_bash_sandbox_and_resume(tmp_path: Path) -> None:
    argv = ClaudeAdapter("claude").build_command(config(), _code_context(tmp_path, resume="r1")).argv
    assert argv[argv.index("--tools") + 1] == "Read,Write,Edit,Glob,Grep,Bash,WebSearch,WebFetch"
    settings = json.loads(argv[argv.index("--settings") + 1])["sandbox"]
    project = (tmp_path / "project").as_posix()
    temp = (tmp_path / "tmp").as_posix()
    assert settings["filesystem"]["allowWrite"] == [temp, f"{project}/figures", f"{project}/pyproject.toml"]
    assert settings["filesystem"]["allowRead"] == [project, temp, (tmp_path / "base-python").as_posix()]
    assert settings["filesystem"]["denyRead"] == ["~/"]
    deny = settings["filesystem"]["denyWrite"]
    assert deny[0] == f"{project}/.git" and f"{project}/figures/**/.git/**" in deny
    assert not any(item.startswith(f"{project}/.delibra/") and "/**/" not in item for item in deny)
    assert settings["network"] == {"allowedDomains": ["pypi.org"], "strictAllowlist": True}
    assert settings["failIfUnavailable"] is True and settings["allowUnsandboxedCommands"] is False
    allowed = argv[argv.index("--allowedTools") + 1]
    assert f"Edit(/{project}/pyproject.toml)" in allowed and f"Edit(/{project}/figures/**)" in allowed
    assert f"Read(/{project}/**)" in allowed
    assert argv[argv.index("--add-dir") + 1] == f"{project}/figures"
    assert argv[-2:] == ["--resume", "r1"]
    assert "NOTE" in argv[argv.index("--append-system-prompt") + 1]


def test_claude_code_execution_turn_without_resume_and_stateless(tmp_path: Path) -> None:
    fresh = ClaudeAdapter("claude").build_command(config(), _code_context(tmp_path)).argv
    assert "--resume" not in fresh
    stateless = replace(_code_context(tmp_path), resume_strategy="stateless",
                        staged_history=[Path("inputs/round-02/history-01.md")])
    command = ClaudeAdapter("claude").build_command(config(), stateless)
    assert "--resume" not in command.argv
    assert "inputs/round-02/history-01.md" in command.stdin


def test_claude_code_execution_turn_offers_only_the_docker_socket(tmp_path: Path) -> None:
    docker = DockerAccess(socket=tmp_path / "docker.sock", cli_read_roots=(tmp_path / "docker-bin",))
    argv = ClaudeAdapter("claude").build_command(config(), _code_context(tmp_path, docker=docker)).argv
    settings = json.loads(argv[argv.index("--settings") + 1])["sandbox"]
    assert settings["network"]["allowUnixSockets"] == [(tmp_path / "docker.sock").as_posix()]
    assert (tmp_path / "docker-bin").as_posix() in settings["filesystem"]["allowRead"]


def test_claude_chat_argv_without_code_execution_is_unchanged(tmp_path: Path) -> None:
    context = replace(_code_context(tmp_path), coding=None)
    argv = ClaudeAdapter("claude").build_command(config(), context).argv
    assert "Bash" not in argv[argv.index("--tools") + 1] and "--settings" not in argv


def test_claude_code_execution_denies_writes_into_nested_git_folders(tmp_path: Path) -> None:
    argv = ClaudeAdapter("claude").build_command(config(), _code_context(tmp_path)).argv
    deny = json.loads(argv[argv.index("--settings") + 1])["sandbox"]["filesystem"]["denyWrite"]
    figures = (tmp_path / "project" / "figures").as_posix()
    # R1-S5: a hook planted in a nested repository inside a root would run later.
    assert f"{figures}/**/.git" in deny and f"{figures}/**/.git/**" in deny


def test_claude_code_execution_keeps_nested_git_and_delibra_read_only_for_shell_and_tools(tmp_path: Path) -> None:
    argv = ClaudeAdapter("claude").build_command(config(), _code_context(tmp_path)).argv
    deny = json.loads(argv[argv.index("--settings") + 1])["sandbox"]["filesystem"]["denyWrite"]
    project = (tmp_path / "project").as_posix()
    bases = (f"{project}/figures", (tmp_path / "tmp").as_posix(), f"{project}/.delibra/sessions/A/workspace")
    for base in bases:
        for suffix in ("/**/.git", "/**/.git/**", "/**/.delibra", "/**/.delibra/**"):
            assert f"{base}{suffix}" in deny, (base, suffix)
    # The file tools follow permission rules, not the sandbox: deny them too.
    disallowed = argv[argv.index("--disallowedTools") + 1].split(",")
    for base in bases:
        assert f"Edit(/{base}/**/.git/**)" in disallowed and f"Edit(/{base}/**/.delibra/**)" in disallowed


def test_claude_code_execution_keeps_var_tmp_read_only(tmp_path: Path) -> None:
    argv = ClaudeAdapter("claude").build_command(config(), _code_context(tmp_path)).argv
    deny = json.loads(argv[argv.index("--settings") + 1])["sandbox"]["filesystem"]["denyWrite"]
    # R3-S2-4: /var/tmp was a second staging place for a nested .git or .delibra.
    assert "/private/var/tmp" in deny and "/var/tmp" in deny
