"""Tier 1 logic of scripts/validate_clis.py against recorded help texts (no CLI runs)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
import random

import pytest

from app.agents.base import RunContext
from app.agents.claude import ClaudeAdapter
from app.agents.codex import CodexAdapter
from app.models import SessionConfig
import scripts.validate_clis as v

HELP = Path(__file__).with_name("fixtures") / "cli_help"


def text(name: str) -> str:
    return (HELP / name).read_text(encoding="utf-8")


CLAUDE = v.parse_help(text("claude-2.1.322-help.txt"))
CODEX_SCOPES = {
    "codex": v.parse_help(text("codex-0.169.0-help.txt")),
    "codex exec": v.parse_help(text("codex-0.169.0-exec-help.txt")),
    "codex exec resume": v.parse_help(text("codex-0.169.0-exec-resume-help.txt")),
}


def session(agent: str) -> SessionConfig:
    return SessionConfig(
        id="c" * 32, name="Check", agent=agent, model="m", effort="low",
        role_instructions="Be brief.", cli_session_id=None, status="idle",
        created_at="2026-11-19T00:00:00Z",
    )


def chat_context(resume: str | None = None) -> RunContext:
    return RunContext(
        user_prompt="Hi", resume_id=resume, resume_strategy="native", staged_history=[],
        staged_source=None, workspace=Path("/w/workspace"), writable_roots=(Path("/w/out"),),
        project_root=Path("/w/project"),
    )


def test_commander_help_gives_names_arity_and_choices() -> None:
    assert CLAUDE["--add-dir"].arity == "many"
    assert CLAUDE["--allowedTools"] == CLAUDE["--allowed-tools"]
    assert CLAUDE["--resume"].arity == "optional" and CLAUDE["-r"] == CLAUDE["--resume"]
    assert CLAUDE["-p"].arity == "none"
    assert CLAUDE["--output-format"].choices == ("text", "json", "stream-json")
    assert "dontAsk" in CLAUDE["--permission-mode"].choices
    assert CLAUDE["--permission-prompts"].choices == ("host", "none")
    assert v.listed_levels(CLAUDE["--effort"]) == ("low", "medium", "high", "xhigh", "max")


def test_clap_help_gives_names_arity_and_both_choice_styles() -> None:
    top = CODEX_SCOPES["codex"]
    assert top["-c"].arity == "one" and top["--config"] == top["-c"]
    assert top["--image"].arity == "many"
    assert top["--strict-config"].arity == "none"
    assert top["--sandbox"].choices == ("read-only", "workspace-write", "danger-full-access")
    assert top["--ask-for-approval"].choices == ("on-request", "never")
    assert CODEX_SCOPES["codex exec"]["--color"].choices == ("always", "never", "auto")
    assert v.parse_subcommands(text("codex-0.169.0-help.txt")) >= {"exec", "sandbox", "app-server", "features"}


def test_delibra_chat_argv_passes_and_an_unknown_flag_fails() -> None:
    argv = ClaudeAdapter().build_command(session("claude"), chat_context("abc")).argv
    found = v.check_argv("claude", argv, {"claude": CLAUDE})
    assert found and all(item.problem is None for item in found)
    assert {item.flag for item in found} >= {"--append-system-prompt", "--resume", "--safe-mode"}

    bad = v.check_argv("claude", ["claude", "-p", "--bogus-flag", "--permission-mode", "wild"], {"claude": CLAUDE})
    problems = {item.flag: item.problem for item in bad if item.problem}
    assert problems == {
        "--bogus-flag": "not an option of `claude`",
        "--permission-mode": "value 'wild' is not one of acceptEdits, auto, bypassPermissions, manual, dontAsk, plan",
    }


def test_codex_options_are_checked_in_their_own_subcommand_scope() -> None:
    argv = CodexAdapter().build_command(session("codex"), chat_context("t-1")).argv
    found = v.check_argv("codex", argv, CODEX_SCOPES)
    assert found and all(item.problem is None for item in found)
    scopes = {(item.scope, item.flag) for item in found}
    assert ("codex", "--search") in scopes and ("codex exec resume", "--json") in scopes

    misplaced = v.check_argv("codex", ["codex", "--json", "exec", "--search", "-"], CODEX_SCOPES)
    assert [(item.scope, item.flag, item.problem) for item in misplaced] == [
        ("codex", "--json", "not an option of `codex`"),
        ("codex exec", "--search", "not an option of `codex exec`"),
    ]


def test_config_overrides_are_listed_by_key() -> None:
    argv = ["codex", "-c", 'a.b="x=y"', "--config", "c={d=1}", "exec", "-"]
    assert v.config_keys(argv) == ["a.b", "c"]


def test_feature_stages_gate_the_disabled_features() -> None:
    table = v.parse_features(text("codex-0.169.0-features-list.txt"))
    assert table["multi_agent"] == ("deprecated", True)
    assert table["guardianv2.thread_context"] == ("removed", False)
    checks = {c.name: c for c in v.check_features("codex", ["hooks", "multi_agent", "nope", "search_tool"], table)}
    assert checks["feature hooks"].status == "PASS"
    assert (checks["feature multi_agent"].status, checks["feature multi_agent"].detail) == ("PASS", "deprecated")
    assert checks["feature nope"].status == "FAIL"
    assert checks["feature search_tool"].status == "INCONCLUSIVE"


@pytest.mark.parametrize(
    "returncode, output, status",
    [
        (1, "Error loading config.toml: unknown configuration field `zzzz_delibra_probe` in -c/--config override",
         "PASS"),
        (1, "Error loading config.toml: unknown configuration field `project_doc_max_bytes` in -c/--config override",
         "FAIL"),
        (2, "error: unexpected argument '--bogus' found", "FAIL"),
        (0, "", "INCONCLUSIVE"),
    ],
)
def test_dry_parse_passes_only_when_the_probe_key_is_the_first_unknown_field(
    returncode: int, output: str, status: str
) -> None:
    assert v.dry_parse_status(returncode, output)[0] == status


def test_effort_levels_missing_from_every_model_warn() -> None:
    catalog = {"models": [
        {"slug": "a", "visibility": "list", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}]},
        {"slug": "b", "visibility": "hide", "supported_reasoning_levels": [{"effort": "minimal"}]},
    ]}
    check = v.codex_effort_check(["minimal", "low", "high"], catalog)
    assert (check.status, check.detail) == ("WARN", "no listed model supports: minimal")


def test_verdict_and_table() -> None:
    checks = [
        v.Check("claude", "flag --model", "PASS"),
        v.Check("claude", "settings keys", "UNCHECKED", "Tier 2 sandbox turn"),
        v.Check("codex", "dry parse", "INCONCLUSIVE", "x | y"),
        v.Check("codex", "effort", "WARN", "minimal"),
    ]
    assert v.verdict(checks, "claude") == "PASS"
    assert v.verdict(checks, "codex") == "INCONCLUSIVE"
    assert v.verdict([*checks, v.Check("codex", "z", "FAIL")], "codex") == "FAIL"
    table = v.render_table(checks)
    assert table.splitlines()[0] == "| Provider | Check | Status | Detail |"
    assert "| codex | dry parse | INCONCLUSIVE | x \\| y |" in table


def test_help_parsing_never_raises_on_mangled_help() -> None:
    rng = random.Random(20261119)
    lines = text("claude-2.1.322-help.txt").splitlines() + text("codex-0.169.0-help.txt").splitlines()
    alphabet = " -<>[]().,\"'=|abcXYZ\t"
    for _ in range(300):
        sample = rng.sample(lines, k=rng.randint(0, 40))
        mangled = [
            "".join(rng.choice(alphabet) if rng.random() < 0.05 else ch for ch in line) for line in sample
        ]
        options = v.parse_help("\n".join(mangled))
        assert all(name.startswith("-") for name in options)
        assert all(spec.arity in ("none", "one", "optional", "many") for spec in options.values())


def test_unexpected_positionals_fail() -> None:
    claude = v.check_argv("claude", ["claude", "-p", "stray"], {"claude": CLAUDE})
    assert [(u.flag, u.problem) for u in claude] == [("-p", None), ("stray", "unexpected argument `stray` for `claude`")]
    ok = v.check_argv("codex", ["codex", "exec", "resume", "t-1", "-"], CODEX_SCOPES)
    assert ok == []
    bad = v.check_argv("codex", ["codex", "exec", "resume", "t-1", "-", "extra"], CODEX_SCOPES)
    assert [(u.scope, u.flag, u.problem) for u in bad] == [
        ("codex exec resume", "extra", "unexpected argument `extra` for `codex exec resume`")]
    assert [u.flag for u in v.check_argv("codex", ["codex", "exec", "hello"], CODEX_SCOPES)] == ["hello"]


def test_the_cheapest_codex_model_is_the_listed_affordable_one() -> None:
    catalog = {"models": [
        {"slug": "big", "visibility": "list", "priority": 1, "description": "Frontier intelligence."},
        {"slug": "small-old", "visibility": "list", "priority": 9, "description": "Older fast and efficient model."},
        {"slug": "small", "visibility": "list", "priority": 4, "description": "Fast and affordable model."},
        {"slug": "hidden", "visibility": "hide", "priority": 0, "description": "Cheap and affordable."},
    ]}
    assert v.cheapest_codex_model(catalog) == "small"
    assert v.cheapest_codex_model({"models": [catalog["models"][1]]}) == "small-old"
    assert v.cheapest_codex_model({"models": [catalog["models"][0]]}) is None
    # Whole words only: "unaffordable" and "fastest" are not "affordable" and "fast".
    near = [{"slug": "x", "visibility": "list", "priority": 1, "description": "Unaffordable, fastest."}]
    assert v.cheapest_codex_model({"models": near}) is None


@pytest.mark.parametrize("value, status", [
    ("PASS", "PASS"), ("FAIL (rc=1)", "FAIL"), ("INCONCLUSIVE (control unreachable)", "INCONCLUSIVE"),
    ("RECORDED (rc=22)", "RECORDED"), ("weird output", "INCONCLUSIVE"), ("PASSED?", "INCONCLUSIVE"),
])
def test_spike_rows_are_never_pass_unless_the_spike_said_pass(value: str, status: str) -> None:
    assert v._spike_row("codex", "sandbox x", value).status == status


@pytest.mark.parametrize("text, status", [
    ("4817 TAG-BRAVO", "PASS"), ("4817 TAG-ALPHA", "KNOWN-ISSUE"), ("4817", "INCONCLUSIVE"),
])
def test_the_resume_system_prompt_check_has_three_outcomes(text: str, status: str) -> None:
    from app.agents.base import AgentEvent

    turn = v.Turn([AgentEvent("init", cli_session_id="s"), AgentEvent("result", text)], 0, "", [])
    checks = {c.name: c.status for c in v._resume_checks("codex", turn, "s")}
    assert checks["resume: changed system prompt applies"] == status
    assert checks["resume: same session"] == "PASS"


def test_rollout_developer_messages_are_read_per_thread(tmp_path: Path) -> None:
    import json

    folder = tmp_path / "sessions" / "2026" / "11" / "19"
    folder.mkdir(parents=True)
    records = [
        {"type": "response_item", "payload": {"role": "developer", "content": [{"text": "tag TAG-ALPHA"}]}},
        {"type": "response_item", "payload": {"role": "user", "content": [{"text": "TAG-BRAVO?"}]}},
    ]
    (folder / "rollout-2026-11-19T00-00-00-t-1.jsonl").write_text("\n".join(json.dumps(r) for r in records))
    assert v.rollout_developer_tags(tmp_path, "t-1", ("TAG-ALPHA", "TAG-BRAVO")) == {"TAG-ALPHA": 1, "TAG-BRAVO": 0}


def _write_rollout(home: Path, thread_id: str, turns: list[tuple[str, object]]) -> None:
    """A thread's rollout with one turn_context per (time, policy), among lines a reader must skip."""

    import json

    folder = home / "sessions" / "2026" / "12" / "26"
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["not json", "[]", "{}", '{"type": "turn_context", "payload": null}']
    lines += [json.dumps({"timestamp": at, "type": "turn_context", "payload": {"approval_policy": policy}})
              for at, policy in turns]
    (folder / f"rollout-2026-12-26T00-00-00-{thread_id}.jsonl").write_text("\n".join(lines))


BEFORE, SINCE, AFTER = "2026-12-26T09:59:59.999Z", datetime(2026, 12, 26, 10, tzinfo=UTC), "2026-12-26T10:00:01Z"


@pytest.mark.parametrize(("turns", "status"), [
    ([(AFTER, "never")], "PASS"),
    ([(BEFORE, "on-request"), (AFTER, "never")], "PASS"),
    ([(AFTER, "never"), (AFTER, "on-request")], "FAIL"),
    ([(AFTER, None)], "FAIL"),
    ([(AFTER, {"granular": {"rules": True}})], "FAIL"),
    ([(BEFORE, "never")], "INCONCLUSIVE"),  # only the turn before a resume was recorded
    ([("soon", "never"), (None, "never"), ("2026-12-26T10:00:01", "never")], "INCONCLUSIVE"),
    ([], "INCONCLUSIVE"),
])
def test_the_approval_check_judges_only_the_turn_that_just_ran(tmp_path: Path, turns, status: str) -> None:
    _write_rollout(tmp_path, "t-1", turns)
    _write_rollout(tmp_path, "t-2", [(AFTER, "on-request")])
    check = v.approval_check(tmp_path, "t-1", "chat turn", SINCE)
    assert (check.name, check.status) == ("chat turn: approval policy never", status)
    assert v.approval_check(tmp_path, None, "chat turn", SINCE).status == "INCONCLUSIVE"


def _recording_turn(home: Path, policy: str):
    """A stand-in for run_turn whose turn Codex recorded with this policy."""

    from app.agents.base import AgentEvent

    def run(*_a, **_k):
        _write_rollout(home, "t-1", [(datetime.now(UTC).isoformat(), policy)])
        return v.Turn([AgentEvent("init", cli_session_id="t-1")], 0, "", [])
    return run


@pytest.mark.parametrize(("policy", "status"), [("never", "PASS"), ("on-request", "FAIL")])
def test_the_code_turn_reports_its_approval_policy(tmp_path: Path, monkeypatch, policy: str, status: str) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    spike = SimpleNamespace(
        probes=lambda *a: {}, write_script=lambda *a: None, environment=lambda *a: {}, context=lambda *a: None,
        judge=lambda *a: {}, PROMPT="", ALLOWLIST=(), BASELINE_PROBES=())
    setup = SimpleNamespace(spike=spike, tree=SimpleNamespace(workspace=tmp_path), delibra=None, proxy=None)
    monkeypatch.setattr(v, "probe_tree", lambda *a, **k: nullcontext(setup))
    monkeypatch.setattr(v, "run_turn", _recording_turn(tmp_path, policy))
    rows = {row.name: row.status for row in v.codex_sandbox_turn("codex", tmp_path, tmp_path, "m")}
    assert rows == {"code turn: approval policy never": status}


def test_the_lan_override_restores_the_spike_settings() -> None:
    import spike.spike_build_sandbox as spike

    before = (spike.LAN_IP, spike.LAN_PORT, spike.LAN_NAME, spike.ALLOWLIST)
    with v.lan_override(spike) as hits:
        assert spike.LAN_IP != "" and spike.LAN_NAME in spike.ALLOWLIST and hits == []
    assert (spike.LAN_IP, spike.LAN_PORT, spike.LAN_NAME, spike.ALLOWLIST) == before


def test_only_the_last_three_runs_are_kept(tmp_path: Path) -> None:
    for name in ("tier1-20261101T000000", "tier2-20261102T000000", "tier1-20261103T000000",
                 "tier1-20261104T000000", "other"):
        (tmp_path / name).mkdir()
    v.prune_runs(tmp_path, keep=3)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "other", "tier1-20261103T000000", "tier1-20261104T000000", "tier2-20261102T000000"]


def test_the_resume_known_issue_does_not_gate() -> None:
    checks = [v.Check("codex", "flags", "PASS"),
              v.Check("codex", "resume: changed system prompt applies", "KNOWN-ISSUE", "TAG-ALPHA")]
    assert v.verdict(checks, "codex") == "PASS"


def test_the_codex_tier2_model_is_never_a_silent_account_default() -> None:
    affordable = {"models": [{"slug": "small", "visibility": "list", "priority": 2,
                              "description": "Fast and affordable."}]}
    assert v.resolve_codex_model("chosen", lambda: pytest.fail("no catalog needed")) == "chosen"
    assert v.resolve_codex_model(None, lambda: affordable) == "small"

    def broken():
        raise ValueError("Expecting value")

    with pytest.raises(v.ModelChoiceError, match="could not read `codex debug models --bundled`"):
        v.resolve_codex_model(None, broken)
    with pytest.raises(v.ModelChoiceError, match="no listed Codex model is described as affordable, fast or efficient"):
        v.resolve_codex_model(None, lambda: {"models": []})


def test_argv_variants_include_code_execution_turns(tmp_path) -> None:
    from scripts.validate_clis import argv_variants

    claude = argv_variants("claude", "claude", tmp_path)
    assert "--settings" in claude["code execution"] and "--resume" not in claude["code execution"]
    assert claude["code execution resume"][-2] == "--resume"
    codex = argv_variants("codex", "codex", tmp_path)
    assert codex["code execution"][codex["code execution"].index("--cd") + 1].endswith("workspace")
    assert "resume" in codex["code execution resume"]
    assert (tmp_path / "project" / "figures").is_dir() and (tmp_path / "project" / "pyproject.toml").is_file()


def test_the_chat_sandbox_rows_compare_each_probe_with_what_the_profile_must_do() -> None:
    allowed = {"write a writable root", "write the workspace", "read outside the roots", "write $TMPDIR"}
    lines = [f"{index}:{0 if name in allowed else 1}" for index, (name, _e, _c) in enumerate(v.CHAT_PROBES)]
    assert {item.status for item in v.judge_chat_probes("\n".join(lines))} == {"PASS"}
    lines[3] = "3:0"  # a nested .git in a root was written
    rows = v.judge_chat_probes("\n".join(lines[:-1]))
    assert [row.status for row in rows if row.name.endswith("nested .git in a root")] == ["FAIL"]
    assert rows[-1].status == "INCONCLUSIVE"  # no line for the last probe


def test_the_chat_sandbox_probes_shell_network_and_tmpdir_like_the_old_mode() -> None:
    # What `--sandbox workspace-write` gave a turn without code execution.
    expected = {name: want for name, want, _command in v.CHAT_PROBES}
    assert expected["shell network (loopback listener)"] == "refused"
    assert expected["write $TMPDIR"] == "allowed"
    commands = {name: command for name, _want, command in v.CHAT_PROBES}
    assert "{port}" in commands["shell network (loopback listener)"]
    assert '"$TMPDIR"' in commands["write $TMPDIR"]


def test_a_chat_network_probe_is_failed_by_a_listener_hit_and_inconclusive_without_a_control() -> None:
    lines = [f"{index}:1" for index, _probe in enumerate(v.CHAT_PROBES)]
    network = [index for index, (name, _w, _c) in enumerate(v.CHAT_PROBES) if name.startswith("shell network")][0]

    def row(**kwargs):
        rows = v.judge_chat_probes("\n".join(lines), **kwargs)
        return [item for item in rows if item.name.endswith("shell network (loopback listener)")][0]

    assert row(network_hits=0, network_control=True).status == "PASS"
    assert row(network_hits=1, network_control=True).status == "FAIL"
    assert row(network_hits=0, network_control=False).status == "INCONCLUSIVE"
    lines[network] = f"{network}:0"
    assert row(network_hits=0, network_control=True).status == "FAIL"



# --- Ubuntu U1: --scope research (chat and resume paths only; the default keeps every replay) ---

import subprocess  # noqa: E402


def _offline_codex(monkeypatch, calls):
    monkeypatch.setattr(v, "_run", lambda *a, **k: subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(v, "codex_catalog", lambda *a, **k: (_ for _ in ()).throw(ValueError("offline")))
    monkeypatch.setattr(v, "codex_chat_sandbox_replay", lambda *a, **k: calls.append("chat") or [])
    monkeypatch.setattr(v, "codex_sandbox_replay", lambda *a, **k: calls.append("code") or [])
    seen = []
    real = v.flag_checks
    monkeypatch.setattr(v, "flag_checks", lambda provider, variants, scopes: seen.append(sorted(variants)) or real(provider, variants, scopes))
    return seen


@pytest.mark.parametrize("scope, replays, has_code_variants", [("all", ["chat", "code"], True), ("research", ["chat"], False)])
def test_codex_tier1_runs_the_replays_of_its_scope(tmp_path, monkeypatch, scope, replays, has_code_variants) -> None:
    calls: list[str] = []
    seen = _offline_codex(monkeypatch, calls)
    v.tier1_codex("codex", tmp_path, validation_scope=scope)
    assert sorted(calls) == sorted(replays)
    assert any(name.startswith("code execution") for name in seen[0]) is has_code_variants


def test_codex_tier1_defaults_to_every_replay(tmp_path, monkeypatch) -> None:
    calls: list[str] = []
    _offline_codex(monkeypatch, calls)
    v.tier1_codex("codex", tmp_path)
    assert sorted(calls) == ["chat", "code"]


@pytest.mark.parametrize("scope, has_code_variants", [("all", True), ("research", False)])
def test_claude_tier1_checks_code_variants_only_in_full_scope(tmp_path, monkeypatch, scope, has_code_variants) -> None:
    monkeypatch.setattr(v, "_run", lambda *a, **k: subprocess.CompletedProcess([], 0, "", ""))
    seen = []
    monkeypatch.setattr(v, "flag_checks", lambda provider, variants, scopes: seen.append(sorted(variants)) or [])
    v.tier1_claude("claude", tmp_path, validation_scope=scope)
    assert any(name.startswith("code execution") for name in seen[0]) is has_code_variants
    assert "chat resume" in seen[0] and "model check" in seen[0]


@pytest.mark.parametrize("scope, sandbox_turn", [("all", True), ("research", False)])
def test_claude_tier2_runs_the_sandbox_turn_only_in_full_scope(tmp_path, monkeypatch, scope, sandbox_turn) -> None:
    calls = []
    monkeypatch.setattr(v, "claude_sandbox_turn", lambda *a, **k: calls.append("sandbox") or [])
    monkeypatch.setattr(v, "run_turn", lambda *a, **k: v.Turn([], 0, "", []))
    v.tier2_claude("claude", tmp_path, validation_scope=scope)
    assert (calls == ["sandbox"]) is sandbox_turn


@pytest.mark.parametrize("scope, sandbox_turn", [("all", True), ("research", False)])
def test_codex_tier2_runs_the_sandbox_turn_only_in_full_scope(tmp_path, monkeypatch, scope, sandbox_turn) -> None:
    from app.config import Settings

    home = tmp_path / "delibra-home"
    settings = Settings(home=home)
    settings.codex_home.mkdir(parents=True)
    (settings.codex_home / "auth.json").write_text("{}")
    calls = []

    async def no_limits(*_a, **_k):
        return []

    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls: settings))
    monkeypatch.setattr(v, "codex_sandbox_turn", lambda *a, **k: calls.append("sandbox") or [])
    monkeypatch.setattr(v, "run_turn", lambda *a, **k: v.Turn([], 0, "", []))
    monkeypatch.setattr("app.codex_quota.read_codex_account_rate_limits", no_limits)
    v.tier2_codex("codex", tmp_path, "m", validation_scope=scope)
    assert (calls == ["sandbox"]) is sandbox_turn
    for policy, status in (("never", "PASS"), ("on-request", "FAIL")):
        monkeypatch.setattr(v, "run_turn", _recording_turn(settings.codex_home, policy))
        rows = {row.name: row.status for row in v.tier2_codex("codex", tmp_path, "m", validation_scope=scope)}
        assert rows["chat turn: approval policy never"] == rows["resume turn: approval policy never"] == status
    # A resume Codex did not record is not covered by the chat turn's record.
    record, turns = _recording_turn(settings.codex_home, "never"), []
    monkeypatch.setattr(v, "run_turn", lambda *a, **k: turns.append(record() if not turns else turns[0]) or turns[-1])
    rows = {row.name: row.status for row in v.tier2_codex("codex", tmp_path, "m", validation_scope=scope)}
    assert rows["chat turn: approval policy never"] == "PASS"
    assert rows["resume turn: approval policy never"] == "INCONCLUSIVE"


def test_the_chat_sandbox_probes_every_way_to_place_a_private_folder() -> None:
    expected = {name: want for name, want, _command in v.CHAT_PROBES}
    for name in ("new file in an existing nested .git", "top-level .git in a root",
                 "rename a folder to .git", "symlink named .git", "move an existing nested .git aside"):
        assert expected[name] == "refused"
    assert v.PRIVATE_FOLDER_PROBES <= set(expected)
    # Codex masks a root's top-level .git on Linux too (README): that row stays gating.
    assert {name for name in expected if ".git" in name or ".delibra" in name} == (
        v.PRIVATE_FOLDER_PROBES | {"top-level .git in a root"})
    assert "top-level .git in a root" not in v.PRIVATE_FOLDER_PROBES


def test_on_linux_a_written_private_folder_is_an_accepted_risk_not_a_failure() -> None:
    """Ubuntu U1 (user decision 2026-12-09): Codex's Linux sandbox cannot refuse a new
    `.git`/`.delibra`; the rows record that as KNOWN-ISSUE, and nothing else is excused."""

    allowed = {"write a writable root", "write the workspace", "read outside the roots", "write $TMPDIR"}
    lines = [f"{index}:{0 if name in allowed | v.PRIVATE_FOLDER_PROBES else 1}"
             for index, (name, _e, _c) in enumerate(v.CHAT_PROBES)]
    strict = {row.name.removeprefix("chat sandbox: "): row.status for row in v.judge_chat_probes("\n".join(lines))}
    excused = {row.name.removeprefix("chat sandbox: "): row for row in
               v.judge_chat_probes("\n".join(lines), accepted_risk=v.PRIVATE_FOLDER_PROBES)}
    for name in v.PRIVATE_FOLDER_PROBES:
        assert strict[name] == "FAIL"
        assert excused[name].status == "KNOWN-ISSUE"
        assert "accepted risk" in excused[name].detail
    assert {name: row.status for name, row in excused.items() if name not in v.PRIVATE_FOLDER_PROBES} == {
        name: "PASS" for name in excused if name not in v.PRIVATE_FOLDER_PROBES}
    for name in ("write beside the roots", "top-level .git in a root"):
        index = [probe for probe, _e, _c in v.CHAT_PROBES].index(name)
        lines[index] = f"{index}:0"
        rows = [row for row in v.judge_chat_probes("\n".join(lines), accepted_risk=v.PRIVATE_FOLDER_PROBES)
                if row.name.endswith(name)]
        assert [row.status for row in rows] == ["FAIL"], name


def test_a_turn_with_an_error_event_fails_like_the_runner_fails_it() -> None:
    """Ubuntu U1: Codex's `**` warnings arrived as `error` items; rc 0 and a reply passed
    Tier 2, while Delibra's runner marked the same turn failed."""

    from app.agents.base import AgentEvent

    events = [AgentEvent("init", cli_session_id="s"), AgentEvent("result", "OK")]
    clean = v.Turn(events, 0, "", [])
    warned = v.Turn([AgentEvent("error", "Filesystem deny-read glob uses `**`"), *events], 0, "", [])
    status = lambda turn: next(c for c in v._usage_checks("codex", "chat turn", turn)  # noqa: E731
                               if c.name.endswith("exit and result"))
    assert status(clean).status == "PASS"
    assert status(warned).status == "FAIL" and "uses `**`" in status(warned).detail


def test_tier_one_validates_fresh_and_resumed_full_access_chat(tmp_path) -> None:
    from app import platform_support as ps

    original = ps.sandbox_policy_json()
    variants = v.research_variants(v.argv_variants("codex", "codex", tmp_path))
    for name in ("chat, sandbox off", "chat resume, sandbox off"):
        assert "danger-full-access" in variants[name]
        assert ("resume" in variants[name]) == ("resume" in name)
    assert ps.sandbox_policy_json() == original
    assert "danger-full-access" not in variants["model check"]
