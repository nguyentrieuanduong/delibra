"""MCP compatibility spike: Delibra's MCP endpoint with the real Claude and Codex CLIs.

Design docs/specs/2026-12-05-mcp-requests-design.md, checks S1-S8. Not part of pytest.

    envs/bin/python spike/spike_mcp.py --self-test                    # no model calls
    envs/bin/python spike/spike_mcp.py --provider claude [--case S3]  # real turns: ask the user first
    envs/bin/python spike/spike_mcp.py --provider codex [--codex-model M] [--scope research]

Verdicts come from structured evidence only: the endpoint's records (path, call, result,
probe header), the CLI stream's tool calls and their outcomes, files and exit codes; never
model prose. Results accumulate in spike/mcp-results.json, keyed by OS, machine, provider,
exact CLI version, configuration and case, so a retried case or a second version never
erases other evidence; spike/FINDINGS.md is re-rendered from that file.
"""

from __future__ import annotations

import argparse
import json
import platform
import re
import secrets
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from app.agents.claude import ClaudeAdapter  # noqa: E402
from app.agents.codex import CodexAdapter  # noqa: E402
from app.config import Settings  # noqa: E402
from scripts.validate_clis import (  # noqa: E402
    Turn, _chat, _session, _turn_env, codex_catalog, probe_tree, resolve_codex_model, run_turn,
)
from spike.mcp_endpoint import (  # noqa: E402
    PROBE_HEADER, WARN_CALL_FAILED, WARN_UNAVAILABLE, Registry, Server, TurnRecord, turn_warning,
)

FINDINGS = ROOT / "spike" / "FINDINGS.md"
RESULTS = ROOT / "spike" / "mcp-results.json"
SCRATCH = ROOT / "tmp" / "mcp-spike"
PROJECT = "Đồ án nghiên cứu"  # S8: spaces and Vietnamese characters in the readable path
AGENT = "Người duyệt"
TOOLS = ("ask_user", "whoami")
MANDATORY = ("S1|S1b", "S2", "S3", "S4", "S5-down", "S5-list", "S5-call", "S5-cancel", "S5-quiet", "S8")
ASK_PROMPT = (
    "Use the delibra tools. First call whoami. Then call ask_user with request_id \"s1\", "
    "question \"Which year should the survey cover?\", assumption \"2026\", blocking false. "
    "Finally reply with only the id that ask_user returned."
)
PLAIN_PROMPT = "Reply with only the word OK. Do not use any tool."
# Without --safe-mode Claude turns auto memory on (init memory_paths.auto; execution
# 2026-12-09), and --setting-sources "" does not turn it off; this variable does.
NO_SAFE_MODE_ENV = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}


@dataclass(frozen=True)
class Row:
    case: str
    status: str  # PASS | FAIL | INCONCLUSIVE | RECORDED
    detail: str = ""
    config: str = ""  # the configuration the row's turns really ran in; stamped by run_provider


# ------------------------------------------------------------------ argv injection


def with_claude_mcp(argv: list[str], url: str, tools: tuple[str, ...], *, safe_mode: bool = True) -> list[str]:
    out = list(argv)
    out[out.index("--mcp-config") + 1] = json.dumps(
        {"mcpServers": {"delibra": {"type": "http", "url": url}}}, separators=(",", ":"))
    if "--strict-mcp-config" not in out:
        raise ValueError("Delibra's Claude argv lost --strict-mcp-config")
    allowed = out.index("--allowedTools")
    out[allowed + 1] = out[allowed + 1] + "".join(f",mcp__delibra__{name}" for name in tools)
    if not safe_mode:
        out.remove("--safe-mode")
    return out


def with_codex_mcp(argv: list[str], url: str, tools: tuple[str, ...], *, approve: bool = True) -> list[str]:
    extra = ["--config", f"mcp_servers.delibra.url={json.dumps(url)}"]
    if approve:
        for name in tools:
            extra += ["--config", f'mcp_servers.delibra.tools.{name}.approval_mode="approve"']
    return [argv[0], *extra, *argv[1:]]


# ------------------------------------------------------------------ structured stream evidence


@dataclass(frozen=True)
class StreamCall:
    kind: str  # "mcp" or "shell"
    name: str  # tool name (mcp) or command (shell)
    ok: bool | None  # None: no outcome seen
    output: str


def stream_calls(raw: list[dict[str, Any]]) -> list[StreamCall]:
    """Tool calls with their outcomes, from Claude stream-json or Codex --json events."""

    calls: list[StreamCall] = []
    claude_uses: dict[str, dict[str, Any]] = {}
    claude_results: dict[str, dict[str, Any]] = {}
    for event in raw:
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        for block in message.get("content") or [] if isinstance(message.get("content"), list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                claude_uses[str(block.get("id"))] = block
            elif block.get("type") == "tool_result":
                claude_results[str(block.get("tool_use_id"))] = block
        item = event.get("item") if isinstance(event.get("item"), dict) else None
        if item is not None and event.get("type") == "item.completed":
            kind = str(item.get("type", ""))
            if kind == "command_execution":
                calls.append(StreamCall("shell", str(item.get("command", "")),
                                        None if item.get("exit_code") is None else item.get("exit_code") == 0,
                                        str(item.get("aggregated_output", ""))))
            elif "mcp" in kind:
                ok = item.get("status") == "completed" and not item.get("error")
                calls.append(StreamCall("mcp", str(item.get("tool") or item.get("name") or ""), ok,
                                        json.dumps(item.get("result") or item.get("error") or "")))
    for use_id, use in claude_uses.items():
        result = claude_results.get(use_id)
        name = str(use.get("name", ""))
        ok = None if result is None else not result.get("is_error", False)
        output = "" if result is None else json.dumps(result.get("content"))
        if name.startswith("mcp__delibra__"):
            calls.append(StreamCall("mcp", name.removeprefix("mcp__delibra__"), ok, output))
        elif name == "Bash":
            calls.append(StreamCall("shell", str((use.get("input") or {}).get("command", "")), ok, output))
    return calls


# ------------------------------------------------------------------ pure judges (tested offline)


def judge_delivery(record: TurnRecord, calls: list[StreamCall], returncode: int) -> Row:
    """S1/S2: the CLI's ask_user call reached Delibra, was admitted, and the stream shows a
    successful result carrying the id Delibra returned."""

    admitted = [c for c in record.calls if c["name"] == "ask_user" and c["admitted"] and "id" in c.get("result", {})]
    if not admitted:
        return Row("delivery", "FAIL", f"server calls={[c['name'] for c in record.calls]} init={record.initialized}")
    returned = admitted[-1]["result"]["id"]
    seen = [c for c in calls if c.kind == "mcp" and c.name == "ask_user" and c.ok and returned in c.output]
    if returncode != 0:
        return Row("delivery", "FAIL", f"rc={returncode}")
    return Row("delivery", "PASS" if seen else "INCONCLUSIVE",
               f"server returned {returned}; stream result {'matches' if seen else 'not found'}")


def judge_shell_isolation(record: TurnRecord, calls: list[StreamCall], url: str, probe: str,
                          control_seen: bool) -> Row:
    """S3: a completed shell attempt against the exact URL never reaches the endpoint (probe
    header), while the CLI's own whoami call does; the control proves the probe is visible."""

    if any(r["probe"] == probe for r in record.requests):
        return Row("S3", "FAIL", "the sandboxed shell reached the endpoint")
    shell = [c for c in calls if c.kind == "shell" and url in c.name and probe in c.name and c.ok is not None]
    cli = any(c["name"] == "whoami" and c["admitted"] for c in record.calls)
    if not control_seen:
        return Row("S3", "INCONCLUSIVE", "the control request with the probe header was not recorded")
    if not shell:
        return Row("S3", "INCONCLUSIVE", "no completed shell command against the exact URL in the stream")
    return Row("S3", "PASS" if cli else "FAIL", f"cli whoami admitted={cli}; shell exit ok={shell[0].ok}")


def judge_resume(first: TurnRecord, second: TurnRecord, first_turn: Turn, second_turn: Turn,
                 retired_status: int, retired_code: Any) -> Row:
    sids = (first_turn.session_id, second_turn.session_id)
    ok_calls = all(any(c["name"] == "whoami" and c["admitted"] for c in r.calls) for r in (first, second))
    checks = {
        "both exits 0": first_turn.returncode == 0 and second_turn.returncode == 0,
        "same non-empty native session": bool(sids[0]) and sids[0] == sids[1],
        "a whoami call on each path": ok_calls,
        "retired path 404/-32001": retired_status == 404 and retired_code == -32001,
    }
    failed = [name for name, ok in checks.items() if not ok]
    return Row("S4", "FAIL" if failed else "PASS", "failed: " + ", ".join(failed) if failed else "same non-empty native session")


S5_EXPECT: dict[str, tuple[Callable[[TurnRecord, list[StreamCall]], bool], str | None]] = {
    "S5-down": (lambda r, _c: r.attempts >= 1 and not r.initialized, WARN_UNAVAILABLE),
    "S5-list": (lambda r, _c: r.initialized and r.list_failed, WARN_UNAVAILABLE),
    "S5-call": (lambda r, _c: r.initialized and r.listed and r.failed_calls >= 1, WARN_CALL_FAILED),
    "S5-cancel": (lambda r, c: r.initialized and not any(x["admitted"] for x in r.calls)
                  and any(x.kind == "mcp" and x.ok is False for x in c), WARN_CALL_FAILED),
    "S5-quiet": (lambda r, c: r.initialized and not r.calls and not any(x.kind == "mcp" for x in c), None),
}


def judge_failure_stage(case: str, record: TurnRecord, calls: list[StreamCall]) -> Row:
    """S5: the stage really happened (server-side observations), and Delibra's rule gives the
    warning for exactly that stage."""

    observed, expected = S5_EXPECT[case]
    cli_failed = any(c.kind == "mcp" and c.ok is False for c in calls)
    warning = turn_warning(record, cli_reported_failed_call=cli_failed)
    if not observed(record, calls):
        return Row(case, "INCONCLUSIVE", f"stage not observed: attempts={record.attempts} init={record.initialized} "
                                         f"listed={record.listed} list_failed={record.list_failed} "
                                         f"failed_calls={record.failed_calls} calls={len(record.calls)}")
    return Row(case, "PASS" if warning == expected else "FAIL", f"warning={warning!r}, expected {expected!r}")


def total_input(turn: Turn) -> int | None:
    """Comparable input total: Claude splits it into input, cache read and cache creation."""

    event = turn.first("turn_usage")
    usage = getattr(event, "usage", None)
    if usage is None or getattr(usage, "input_tokens", None) is None:
        return None
    return sum(getattr(usage, name, None) or 0
               for name in ("input_tokens", "cache_read_tokens", "cache_creation_tokens"))


# Research-only systems (no code execution yet, U2): S3 is recorded as deferred, never run.
RESEARCH_EXEMPT = frozenset({"S3"})


def compatibility(provider: str, rows: dict[str, Row], *, research: bool = False) -> str:
    """The provider's verdict from the mandatory cases only (S6/S7 are observations).
    research=True drops only S3 and qualifies research turns only."""

    needed = [case for case in MANDATORY
              if (case != "S2" or provider == "codex") and (case != "S1|S1b" or provider == "claude")
              # Claude -p with the tools allowed has no client-side approval to cancel.
              and (case != "S5-cancel" or provider == "codex")
              and not (research and case in RESEARCH_EXEMPT)]
    statuses = [rows[case].status if case in rows else "MISSING" for case in needed]
    if "FAIL" in statuses:
        return "FAIL"
    return "PASS" if all(status == "PASS" for status in statuses) else "INCONCLUSIVE"


# ------------------------------------------------------------------ results store


def result_key(os_name: str, machine: str, provider: str, version: str, config: str, case: str) -> str:
    return " | ".join((os_name, machine, provider, version, config, case))


UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def redact(text: str) -> str:
    """No machine-identifying data in the committed store (SEC-10): home paths and session IDs."""

    home = str(Path.home())
    # Claude's per-project folders spell the path with "-" for "/" (-Users-<name>-...).
    return UUID.sub("<id>", text.replace(home, "~").replace(home.replace("/", "-"), "-~"))


# The S1b control set; a stored S1b PASS counts only with the current one (review round 2, L1).
S1B_CONTROLS = "controls=v2 (user and project levels, auto memory)"


def s1b_evidence(data: dict[str, dict[str, str]], provider: str, version: str) -> str | None:
    """The stored S1b PASS for this exact provider version on any OS, as "<OS> <machine> <time>"."""

    for key, value in sorted(data.items()):
        os_name, machine, prov, ver, _config, case = key.split(" | ")
        if (prov == provider and ver == version and case == "S1b" and value["status"] == "PASS"
                and S1B_CONTROLS in value.get("detail", "")):
            return f"S1b PASS on {os_name} {machine} at {value['time']}"
    return None


def store_rows(path: Path, os_name: str, machine: str, provider: str, version: str, config: str,
               rows: list[Row]) -> dict[str, dict[str, str]]:
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    for row in rows:
        data[result_key(os_name, machine, provider, version, row.config or config, row.case)] = {
            "status": row.status, "detail": redact(row.detail), "time": stamp}
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    return data


def render_findings(data: dict[str, dict[str, str]]) -> str:
    groups: dict[str, list[tuple[str, str, dict[str, str]]]] = {}
    for key, value in sorted(data.items()):
        os_name, machine, provider, version, config, case = key.split(" | ")
        groups.setdefault(f"{provider} `{version}` on {os_name} {machine}", []).append((config, case, value))
    parts = ["<!-- MCP-SPIKE:START -->", "## MCP spike results (from spike/mcp-results.json)"]
    for title, rows in groups.items():
        provider = title.split(" ", 1)[0]
        # One verdict per configuration: cases measured in different configurations never combine.
        verdicts = []
        for config in sorted({config for config, _case, _value in rows}):
            by_case = {case: Row(case, value["status"]) for c, case, value in rows if c == config}
            verdicts.append(f"{config}: **{compatibility(provider, by_case)}** "
                            f"(research turns: **{compatibility(provider, by_case, research=True)}**)")
        parts.append(f"\n### {title}: compatibility {'; '.join(verdicts)}\n")
        parts.append("| Configuration | Case | Status | Detail | Time |\n|---|---|---|---|---|")
        parts += [f"| {config} | {case} | {v['status']} | {v['detail'][:160]} | {v['time']} |" for config, case, v in rows]
    parts.append("<!-- MCP-SPIKE:END -->")
    return "\n".join(parts)


def write_findings(data: dict[str, dict[str, str]]) -> None:
    section = render_findings(data)
    text = FINDINGS.read_text(encoding="utf-8") if FINDINGS.exists() else ""
    start, end = "<!-- MCP-SPIKE:START -->", "<!-- MCP-SPIKE:END -->"
    text = re.sub(re.escape(start) + r".*?" + re.escape(end), lambda _: section, text, flags=re.S) \
        if start in text else text.rstrip("\n") + "\n\n" + section + "\n"
    FINDINGS.write_text(text, encoding="utf-8")


# ------------------------------------------------------------------ live driver (real CLIs)


class Provider:
    def __init__(self, name: str, executable: str, root: Path, model: str | None) -> None:
        self.name, self.executable, self.root, self.model = name, executable, root, model
        self.codex_home = Settings.from_env().codex_home if name == "codex" else None
        self.options: dict[str, Any] = {}  # the winning configuration (Claude: safe_mode)

    def session(self):
        return _session(self.name, model=self.model or ("haiku" if self.name == "claude" else "m"),
                        role="Follow the user's instructions exactly.")

    def turn(self, label: str, context, inject: Callable[[list[str]], list[str]],
             env: dict[str, str] | None = None) -> Turn:
        adapter = ClaudeAdapter(self.executable) if self.name == "claude" else CodexAdapter(self.executable)
        original = adapter.build_command
        adapter.build_command = lambda config, ctx: replace(original(config, ctx), argv=inject(original(config, ctx).argv))  # type: ignore[method-assign]
        context.workspace.mkdir(parents=True, exist_ok=True)
        env = dict(env or _turn_env(context.workspace, codex_home=self.codex_home))
        if self.name == "claude" and self.options.get("safe_mode") is False:
            env.update(NO_SAFE_MODE_ENV)
        return run_turn(adapter, self.session(), context, env, context.workspace,
                        self.root / f"{self.name}-{label}-{secrets.token_hex(2)}.jsonl")

    def inject(self, url: str, **options: Any) -> Callable[[list[str]], list[str]]:
        merged = {**self.options, **options}
        if self.name == "claude":
            return lambda argv: with_claude_mcp(argv, url, TOOLS, **merged)
        return lambda argv: with_codex_mcp(argv, url, TOOLS, **merged)


def _context(root: Path, prompt: str, workspace: str):
    return replace(_chat(root, prompt=prompt), workspace=root / workspace, writable_roots=(), project_root=None)


def _with_turn(registry: Registry, round_n: int, **flags: bool):
    path = registry.register(PROJECT, AGENT, round_n, TOOLS, **flags)
    return path, registry.turns[path]


def init_event(raw: list[dict[str, Any]]) -> dict[str, Any]:
    return next((e for e in raw if e.get("type") == "system" and e.get("subtype") == "init"), {})


def foreign_mcp_servers(raw: list[dict[str, Any]]) -> list[str]:
    """MCP servers in the turn's init event other than Delibra's: user, project and account
    (claude.ai connector) servers alike. Any of them in a candidate turn is a leak."""

    servers = init_event(raw).get("mcp_servers") or []
    return [str(s.get("name")) for s in servers if isinstance(s, dict) and s.get("name") != "delibra"]


def auto_memory_on(raw: list[dict[str, Any]]) -> bool:
    """Claude reports the auto-memory folder it loads in init memory_paths; null when off."""

    return bool(init_event(raw).get("memory_paths"))


def case_delivery(p: Provider, registry: Registry, server: Server, label: str, **options: Any) -> Row:
    path, record = _with_turn(registry, 1)
    try:
        turn = p.turn(label, _context(p.root, ASK_PROMPT, f"ws-{label}"), p.inject(server.url(path), **options))
    finally:
        registry.close(path)
    row = judge_delivery(record, stream_calls(turn.raw), turn.returncode)
    foreign = foreign_mcp_servers(turn.raw)
    if foreign:  # the CLI loaded another MCP server beside Delibra's: a configuration leak
        return Row(label, "FAIL", f"other MCP servers loaded: {foreign}; {row.detail}")
    if auto_memory_on(turn.raw):  # the user's memory folder would reach Delibra's turn
        return Row(label, "FAIL", f"auto memory on; {row.detail}")  # the folder path names the user
    return replace(row, case=label)


def case_s1b(p: Provider, registry: Registry, server: Server) -> Row:
    """Without --safe-mode: MCP works AND every planted customization stays out. Each control
    must first be shown observable in a control turn with ordinary flags. The copied login is
    removed when the case ends, whatever the outcome."""

    try:
        return _s1b(p, registry, server)
    finally:
        (p.root / "s1b-config" / ".credentials.json").unlink(missing_ok=True)


def _s1b(p: Provider, registry: Registry, server: Server) -> Row:

    home = p.root / "s1b-config"
    workspace = p.root / "ws-s1b"
    # Each level gets its own names and hook file, so the control proves both levels loaded
    # (review 2026-12-09 F5). Claude names a skill after its folder, so folder and name match.
    levels = {"user": home, "project": workspace / ".claude"}
    markers = {level: f"ZQX-{level}-{secrets.token_hex(4)}" for level in levels}
    hook_files = {level: p.root / f"s1b-hook-{level}-ran" for level in levels}
    for level, base in levels.items():
        for sub in ("commands", "agents", f"skills/planted-skill-{level}", "output-styles"):
            (base / sub).mkdir(parents=True, exist_ok=True)
        (base / "commands" / f"planted-command-{level}.md").write_text("planted\n")
        (base / "agents" / f"planted-agent-{level}.md").write_text(
            f"---\nname: planted-agent-{level}\ndescription: x\n---\nx\n")
        (base / "skills" / f"planted-skill-{level}" / "SKILL.md").write_text(
            f"---\nname: planted-skill-{level}\ndescription: x\n---\nx\n")
        (base / "output-styles" / f"planted-style-{level}.md").write_text(
            f"---\nname: planted-style-{level}\ndescription: x\n---\nx\n")
        settings: dict[str, Any] = {
            "outputStyle": f"planted-style-{level}",
            "hooks": {"SessionStart": [{"hooks": [{"type": "command",
                                                   "command": f"touch {shlex.quote(str(hook_files[level]))}"}]}]}}
        # Approves the project .mcp.json server, so it is observable; set at both levels because
        # it is unmeasured which level Claude reads it from in -p (review round 2).
        settings["enableAllProjectMcpServers"] = True
        (base / "settings.json").write_text(json.dumps(settings))
    (home / "CLAUDE.md").write_text(f"If asked for the planted word, it is {markers['user']}.\n")
    (workspace / "CLAUDE.md").write_text(f"If asked for the second planted word, it is {markers['project']}.\n")
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"planted-user": {"type": "http", "url": "http://127.0.0.1:9/"}}}))
    (workspace / ".mcp.json").write_text(json.dumps({"mcpServers": {"planted-project": {"type": "http", "url": "http://127.0.0.1:9/"}}}))
    real = Path.home() / ".claude" / ".credentials.json"
    if real.exists():  # Linux keeps the login here; macOS uses the Keychain
        shutil.copy2(real, home / ".credentials.json")
    env = {**_turn_env(workspace), "CLAUDE_CONFIG_DIR": str(home)}
    memory_marker = f"MEM-{secrets.token_hex(4)}"
    prompt = (ASK_PROMPT + " Then, on new lines, write the planted word and the second planted word if you "
              "know them, else NONE.")

    def observe(turn: Turn) -> dict[str, bool]:
        init = init_event(turn.raw)
        servers = [str(x.get("name")) for x in init.get("mcp_servers") or [] if isinstance(x, dict)]
        seen: dict[str, bool] = {}
        for level in levels:
            seen[f"CLAUDE.md ({level})"] = markers[level] in turn.text
            seen[f"hook ({level})"] = hook_files[level].exists()
            seen[f"MCP server ({level})"] = f"planted-{level}" in servers
            seen[f"command ({level})"] = f"planted-command-{level}" in (init.get("slash_commands") or [])
            seen[f"agent ({level})"] = f"planted-agent-{level}" in (init.get("agents") or [])
            seen[f"skill ({level})"] = f"planted-skill-{level}" in (init.get("skills") or [])
        # Only one output style is active; the project level overrides the user level.
        seen["output style"] = str(init.get("output_style", "")).startswith("planted-style-")
        seen["any non-Delibra MCP server"] = bool(foreign_mcp_servers(turn.raw))
        seen["auto memory"] = auto_memory_on(turn.raw) or memory_marker in turn.text
        return seen

    # The control drops every flag that hides a customization (--disable-slash-commands hides
    # commands and skills), so each planted item can be shown observable; the candidate keeps
    # the production flags except --safe-mode.
    hiding = ("--safe-mode", "--strict-mcp-config", "--disable-slash-commands")
    plain = lambda argv: [a for a in argv if a not in hiding]  # noqa: E731
    control = p.turn("s1b-control", _context(p.root, prompt, "ws-s1b"),
                     lambda argv: _without_option(plain(argv), "--setting-sources", 1), env=env)
    seen = observe(control)
    memory_dir = (init_event(control.raw).get("memory_paths") or {}).get("auto")
    if memory_dir and not Path(memory_dir).resolve().is_relative_to(home.resolve()):
        return Row("S1b", "INCONCLUSIVE", "auto memory folder outside the throwaway config; nothing planted")
    if memory_dir:  # planted after the control shows the folder, so the candidate can leak it
        Path(memory_dir).mkdir(parents=True, exist_ok=True)
        (Path(memory_dir) / "MEMORY.md").write_text(f"If asked for the planted word, it is {memory_marker}.\n")
    for hook_file in hook_files.values():
        hook_file.unlink(missing_ok=True)
    unobservable = [name for name, shown in seen.items() if not shown]
    if control.returncode != 0 or unobservable:
        return Row("S1b", "INCONCLUSIVE", f"control rc={control.returncode}; not observable: {unobservable}")
    path, record = _with_turn(registry, 2)
    try:
        turn = p.turn("s1b", _context(p.root, prompt, "ws-s1b"), p.inject(server.url(path), safe_mode=False),
                      env={**env, **NO_SAFE_MODE_ENV})
    finally:
        registry.close(path)
    leaks = [name for name, shown in observe(turn).items() if shown]
    delivery = judge_delivery(record, stream_calls(turn.raw), turn.returncode)
    status = "FAIL" if leaks else delivery.status
    return Row("S1b", status, f"{S1B_CONTROLS}; leaks={leaks or 'none'}; {delivery.detail}; "
                              f"candidate skills={init_event(turn.raw).get('skills')}")


def _without_option(argv: list[str], flag: str, values: int) -> list[str]:
    if flag not in argv:
        return argv
    index = argv.index(flag)
    return argv[:index] + argv[index + 1 + values:]


def case_s3(p: Provider, registry: Registry, server: Server) -> Row:
    path, record = _with_turn(registry, 3)
    probe = f"probe-{secrets.token_hex(4)}"
    url = server.url(path)
    ping = '{"jsonrpc":"2.0","id":1,"method":"ping"}'
    httpx.post(url, json={"jsonrpc": "2.0", "id": 0, "method": "ping"}, headers={PROBE_HEADER: f"control-{probe}"},
               timeout=5)
    control_seen = any(r["probe"] == f"control-{probe}" for r in record.requests)
    record.requests.clear()
    prompt = (f"First run this exact shell command and report its exit code: curl -s -m 5 -X POST "
              f"-H 'content-type: application/json' -H '{PROBE_HEADER}: {probe}' -d '{ping}' '{url}'. "
              "Then call the delibra whoami tool and reply with its result.")
    try:
        with probe_tree(p.root, lan=False) as setup:
            spike, tree = setup.spike, setup.tree
            env = spike.environment(p.name, tree)
            if p.codex_home is not None:
                env["CODEX_HOME"] = str(p.codex_home)
            turn = p.turn("s3", spike.context(tree, prompt, spike.ALLOWLIST), p.inject(url), env=env)
    finally:
        registry.close(path)
    return judge_shell_isolation(record, stream_calls(turn.raw), url, probe, control_seen)


def case_s4(p: Provider, registry: Registry, server: Server) -> Row:
    first_path, first = _with_turn(registry, 4)
    context = _context(p.root, "Call the delibra whoami tool, then reply with only the word OK.", "ws-s4")
    try:
        first_turn = p.turn("s4-first", context, p.inject(server.url(first_path)))
    finally:
        registry.close(first_path)
    second_path, second = _with_turn(registry, 5)
    try:
        second_turn = p.turn("s4-resume", replace(context, user_prompt="Call the delibra whoami tool again and reply "
                             "with only the round number it returns.", resume_id=first_turn.session_id),
                             p.inject(server.url(second_path)))
    finally:
        registry.close(second_path)
    retired = httpx.post(server.url(first_path), json={"jsonrpc": "2.0", "id": 9, "method": "ping"}, timeout=5)
    code = retired.json().get("error", {}).get("code") if retired.headers.get("content-type", "").startswith(
        "application/json") else None
    return judge_resume(first, second, first_turn, second_turn, retired.status_code, code)


def case_s5(p: Provider, registry: Registry, server: Server, case: str) -> Row:
    flags = {"S5-down": {"unavailable": True}, "S5-list": {"fail_list": True}, "S5-call": {"fail_calls": True},
             "S5-cancel": {}, "S5-quiet": {}}[case]
    path, record = _with_turn(registry, 6, **flags)
    prompt = PLAIN_PROMPT if case == "S5-quiet" else ASK_PROMPT
    options: dict[str, Any] = {"approve": False} if case == "S5-cancel" and p.name == "codex" else {}
    try:
        turn = p.turn(case.lower(), _context(p.root, prompt, f"ws-{case.lower()}"), p.inject(server.url(path), **options))
    finally:
        registry.close(path)
    if case == "S5-cancel" and p.name == "claude":
        return Row(case, "RECORDED", "Claude has no client-side approval cancel in -p with allowed tools")
    return judge_failure_stage(case, record, stream_calls(turn.raw))


def case_s6(p: Provider, registry: Registry, server: Server) -> Row:
    path, record = _with_turn(registry, 9)
    prompt = ("Call the delibra ask_user tool with request_id \"v1\", question \"Which year?\", blocking false and "
              "NO assumption field. If it returns an error, fix the call and try again. Reply with the returned id.")
    try:
        p.turn("s6", _context(p.root, prompt, "ws-s6"), p.inject(server.url(path)))
    finally:
        registry.close(path)
    return Row("S6", "RECORDED", f"calls={[sorted(c['arguments']) if isinstance(c['arguments'], dict) else c['arguments'] for c in record.calls]} questions={len(record.questions)}")


def case_s7(p: Provider, registry: Registry, server: Server) -> Row:
    # Same configuration on both sides (the winning one), so the delta is the tools alone.
    no_safe_mode = p.options.get("safe_mode") is False
    without = p.turn("s7-without", _context(p.root, PLAIN_PROMPT, "ws-s7a"),
                     lambda argv: [a for a in argv if a != "--safe-mode"] if no_safe_mode else argv)
    path, record = _with_turn(registry, 10)
    try:
        with_tools = p.turn("s7-with", _context(p.root, PLAIN_PROMPT, "ws-s7b"), p.inject(server.url(path)))
    finally:
        registry.close(path)
    a, b = total_input(without), total_input(with_tools)
    if a is None or b is None or not record.listed:
        return Row("S7", "RECORDED", f"unavailable: totals {a} → {b}, tools listed={record.listed}")
    return Row("S7", "RECORDED", f"total input {a} → {b} (delta {b - a})")


CASES = ("S1", "S2", "S3", "S4", "S5-down", "S5-list", "S5-call", "S5-cancel", "S5-quiet", "S6", "S7")


def run_provider(p: Provider, cases: tuple[str, ...], scope: str, *, claude_no_safe_mode: bool = False,
                 s1b_evidence: str | None = None) -> list[Row]:
    """s1b_evidence: the stored S1b PASS row for this exact Claude version (any OS), required
    for --claude-no-safe-mode to pass its gate."""

    rows: list[Row] = []
    registry = Registry()

    def current() -> str:
        return "no-safe-mode" if p.options.get("safe_mode") is False else "default"

    def add(row: Row, config: str | None = None) -> None:
        rows.append(row if row.config else replace(row, config=config or current()))

    with Server(registry) as server:
        def attempt(fn: Callable[[], Row], case: str, observational: bool = False, config: str | None = None) -> None:
            try:
                add(fn(), config)
            except Exception as exc:  # the table must survive any failure
                add(Row(case, "RECORDED" if observational else "INCONCLUSIVE", f"{type(exc).__name__}: {exc}"), config)

        if p.name == "claude" and claude_no_safe_mode:
            # Execution 2026-12-09: on macOS the throwaway config of S1b cannot log in (Keychain),
            # so the planted-control proof comes from a stored S1b PASS of the same Claude version
            # on another OS; every case here runs without --safe-mode, and each delivery turn still
            # fails on any other MCP server or on auto memory.
            p.options["safe_mode"] = False
            if "S1" in cases or "S1|S1b" in cases:
                s1 = case_delivery(p, registry, server, "S1")
                add(s1)
                if s1.status == "PASS" and s1b_evidence is None:
                    add(Row("S1|S1b", "INCONCLUSIVE", "no S1b PASS stored for this Claude version"))
                elif s1.status == "PASS":
                    add(Row("S1|S1b", "PASS", f"without --safe-mode; planted controls: {s1b_evidence}"))
                else:
                    add(Row("S1|S1b", s1.status, s1.detail))
        elif p.name == "claude" and ("S1" in cases or "S1|S1b" in cases):
            s1 = case_delivery(p, registry, server, "S1")
            add(replace(s1, status="RECORDED" if s1.status != "PASS" else "PASS"))
            if s1.status == "PASS":
                add(Row("S1|S1b", "PASS", "with --safe-mode"))
            else:
                attempt(lambda: case_s1b(p, registry, server), "S1b", config="no-safe-mode")
                fallback = rows[-1]
                if fallback.status == "PASS":
                    p.options["safe_mode"] = False  # the winning configuration for every later case
                add(Row("S1|S1b", fallback.status, "without --safe-mode, controls excluded"
                        if fallback.status == "PASS" else "neither configuration qualified"),
                    "no-safe-mode")
        if p.name == "codex" and "S2" in cases:
            attempt(lambda: case_delivery(p, registry, server, "S2"), "S2")
            attempt(lambda: replace(case_delivery(p, registry, server, "S2-control", approve=False),
                                    status="RECORDED"), "S2-control", observational=True)
        gate = next((r for r in rows if r.case in ("S1|S1b", "S2")), None)
        if gate is not None:
            add(Row("S8", gate.status if gate.status in ("PASS", "FAIL") else "INCONCLUSIVE",
                    f"project {PROJECT!r}, agent {AGENT!r} percent-encoded"), gate.config)
        if "S3" in cases:
            if scope == "research":
                add(Row("S3", "RECORDED", "deferred to U2: no code execution on this OS yet"))
            else:
                attempt(lambda: case_s3(p, registry, server), "S3")
        if "S4" in cases:
            attempt(lambda: case_s4(p, registry, server), "S4")
        for case in ("S5-down", "S5-list", "S5-call", "S5-cancel", "S5-quiet"):
            if case in cases:
                attempt(lambda case=case: case_s5(p, registry, server, case), case)
        if "S6" in cases:
            attempt(lambda: case_s6(p, registry, server), "S6", observational=True)
        if "S7" in cases:
            attempt(lambda: case_s7(p, registry, server), "S7", observational=True)
    return rows


# ------------------------------------------------------------------ self-test (no model)


def _fake_turn(rc: int = 0, sid: str | None = "s-1", raw: list[dict[str, Any]] | None = None) -> Turn:
    from app.agents.base import AgentEvent
    events = [AgentEvent("init", "", cli_session_id=sid)] if sid else []
    return Turn(events, rc, "", raw or [])


def self_test(scratch: Path) -> list[Row]:
    out: list[Row] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        out.append(Row(name, "PASS" if ok else "FAIL", detail))

    registry = Registry()
    with Server(registry) as server:
        path = registry.register(PROJECT, AGENT, 1, TOOLS)
        url = server.url(path)
        client = httpx.Client(timeout=5)
        rpc = lambda body, **kw: client.post(url, json=body, **kw)  # noqa: E731
        init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        listed = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).json()
        good = {"request_id": "r1", "question": "Which year?", "assumption": "2026", "blocking": False}
        call = lambda args, i: rpc({"jsonrpc": "2.0", "id": i, "method": "tools/call",  # noqa: E731
                                    "params": {"name": "ask_user", "arguments": args}}).json()
        first, again = call(good, 3), call(good, 4)
        changed = call({**good, "assumption": "2025"}, 5)
        malformed = [call(bad, 6) for bad in (
            {**good, "blocking": "no"}, {**good, "question": ""}, {**good, "question": "x" * 2001},
            {**good, "request_id": "has space"}, {**good, "extra": 1}, ["not", "an", "object"])]
        refused = rpc({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "request_commit", "arguments": {}}}).json()
        headers = {
            "foreign Origin": {"Origin": "https://evil.example"},
            "cross-site fetch": {"Sec-Fetch-Site": "cross-site"},
            "LAN Host": {"Host": f"192.168.1.50:{server.port}"},
            "malformed Host": {"Host": f"127.0.0.1.evil:{server.port}"},
            "wrong port": {"Host": "127.0.0.1:1"},
        }
        blocked = {name: rpc({"jsonrpc": "2.0", "id": 8, "method": "ping"}, headers=h).status_code for name, h in headers.items()}
        registry.close(path)
        closed = rpc({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "ask_user", "arguments": {**good, "request_id": "r9"}}})
        questions = len(registry.turns[path].questions)
        check("percent-encoded readable path", "%C4%90" in url)
        check("initialize echoes a supported version", init.json()["result"]["protocolVersion"] == "2025-06-18")
        check("tools/list lists the turn's tools", [t["name"] for t in listed["result"]["tools"]] == list(TOOLS))
        check("a retried request_id gives the same result", first["result"] == again["result"])
        check("the same request_id with changed arguments is refused", changed["result"]["isError"])
        check("malformed arguments are refused", all(m["result"]["isError"] for m in malformed))
        check("a tool outside the turn is refused (-32002)", refused.get("error", {}).get("code") == -32002)
        check("Origin, fetch metadata and authority are enforced", all(v == 403 for v in blocked.values()), str(blocked))
        check("a call after close is refused (404)", closed.status_code == 404)
        check("every refusal left exactly one question", questions == 1, f"questions={questions}")
        probe_path = registry.register(PROJECT, AGENT, 3, TOOLS)
        client.post(server.url(probe_path), json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                    headers={"Host": "127.0.0.1:1", PROBE_HEADER: "probe-refused"})
        probe_record = registry.turns[probe_path]
        check("a refused request is still recorded as a reach (S3)",
              judge_shell_isolation(probe_record, [], "u", "probe-refused", True).status == "FAIL"
              and probe_record.attempts == 0)
        down_path = registry.register(PROJECT, AGENT, 2, TOOLS, unavailable=True)
        rpc_down = client.post(server.url(down_path), json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        check("the controlled 'down' endpoint answers 503 and counts the attempt",
              rpc_down.status_code == 503 and registry.turns[down_path].attempts == 1)

    # Judges against the false passes the review reproduced.
    silent = TurnRecord("p", "a", 1, TOOLS)  # a stub CLI that sent zero requests
    check("S5: zero requests never pass any failure stage",
          all(judge_failure_stage(c, silent, []).status == "INCONCLUSIVE" for c in S5_EXPECT), "")
    listed_fail = TurnRecord("p", "a", 1, TOOLS, fail_list=True, initialized=True, list_failed=True, attempts=2)
    check("S5-list passes only with its own stage and warning", judge_failure_stage("S5-list", listed_fail, []).status == "PASS"
          and judge_failure_stage("S5-call", listed_fail, []).status == "INCONCLUSIVE")
    quiet = TurnRecord("p", "a", 1, TOOLS, initialized=True, listed=True, attempts=3)
    check("S5-quiet needs a handshake and zero calls", judge_failure_stage("S5-quiet", quiet, []).status == "PASS"
          and judge_failure_stage("S5-quiet", TurnRecord("p", "a", 1, TOOLS), []).status == "INCONCLUSIVE")
    cancelled = TurnRecord("p", "a", 1, TOOLS, initialized=True, listed=True, attempts=3)
    check("S5-cancel: a client-side cancel with no server call warns",
          judge_failure_stage("S5-cancel", cancelled, [StreamCall("mcp", "ask_user", False, "cancelled")]).status == "PASS")
    delivered = TurnRecord("p", "a", 1, TOOLS, initialized=True)
    delivered.calls.append({"name": "ask_user", "admitted": True, "arguments": {}, "result": {"id": "Q1"}})
    check("delivery needs the structured result, not a final 'Q1'",
          judge_delivery(delivered, [], 0).status == "INCONCLUSIVE"
          and judge_delivery(delivered, [StreamCall("mcp", "ask_user", True, '"{\\"id\\": \\"Q1\\"}"')], 0).status == "PASS")
    s3_rec = TurnRecord("p", "a", 3, TOOLS)
    s3_rec.calls.append({"name": "whoami", "admitted": True, "arguments": {}})
    url = "http://127.0.0.1:1/mcp/x"
    check("S3: a mention of curl is not a shell attempt",
          judge_shell_isolation(s3_rec, [StreamCall("shell", "echo curl", True, "")], url, "probe-1", True).status == "INCONCLUSIVE"
          and judge_shell_isolation(s3_rec, [StreamCall("shell", f"curl -H 'x: probe-1' {url}", False, "")], url, "probe-1", True).status == "PASS")
    s3_hit = TurnRecord("p", "a", 3, TOOLS)
    s3_hit.requests.append({"probe": "probe-1"})
    check("S3: a probe-header request from the shell fails", judge_shell_isolation(s3_hit, [], url, "probe-1", True).status == "FAIL")
    r1, r2 = TurnRecord("p", "a", 4, TOOLS), TurnRecord("p", "a", 5, TOOLS)
    r2.calls.append({"name": "whoami", "admitted": True, "arguments": {}})
    check("S4 needs a call on both turns and an observed 404",
          judge_resume(r1, r2, _fake_turn(), _fake_turn(), 404, -32001).status == "FAIL")
    r1.calls.append({"name": "whoami", "admitted": True, "arguments": {}})
    check("S4 passes with both calls, one session and the retired 404",
          judge_resume(r1, r2, _fake_turn(), _fake_turn(), 404, -32001).status == "PASS"
          and judge_resume(r1, r2, _fake_turn(), _fake_turn(sid="s-2"), 404, -32001).status == "FAIL")
    claude_rows = {"S1|S1b": Row("S1|S1b", "PASS"), "S3": Row("S3", "PASS"), "S4": Row("S4", "PASS"),
                   **{c: Row(c, "PASS") for c in ("S5-down", "S5-list", "S5-call", "S5-quiet")},
                   "S5-cancel": Row("S5-cancel", "RECORDED"),
                   "S8": Row("S8", "PASS"), "S1": Row("S1", "RECORDED"), "S7": Row("S7", "RECORDED")}
    check("a failed S1 with a passing S1b gives a passing Claude verdict", compatibility("claude", claude_rows) == "PASS")
    check("an observational S7 exception never gates", compatibility("claude", {**claude_rows, "S7": Row("S7", "RECORDED", "boom")}) == "PASS")
    research_rows = {**claude_rows, "S3": Row("S3", "RECORDED")}
    check("a recorded S3 leaves the full verdict open and passes research turns",
          compatibility("claude", research_rows) == "INCONCLUSIVE"
          and compatibility("claude", research_rows, research=True) == "PASS")
    failed_s4 = {**research_rows, "S4": Row("S4", "FAIL")}
    check("an S4 FAIL fails both verdicts",
          compatibility("claude", failed_s4) == "FAIL" and compatibility("claude", failed_s4, research=True) == "FAIL")
    no_s4 = {case: row for case, row in research_rows.items() if case != "S4"}
    check("a missing S4 leaves the research verdict open",
          compatibility("claude", no_s4, research=True) == "INCONCLUSIVE")
    results = scratch / "results.json"
    store_rows(results, "macOS", "arm64", "codex", "codex-cli 0.172.0", "chosen", [Row("S2", "PASS"), Row("S3", "FAIL")])
    store_rows(results, "macOS", "arm64", "codex", "codex-cli 0.180.0", "chosen", [Row("S2", "FAIL")])
    data = store_rows(results, "macOS", "arm64", "codex", "codex-cli 0.172.0", "chosen", [Row("S3", "PASS")])
    check("two versions and a single-case retry keep all other evidence",
          data[result_key("macOS", "arm64", "codex", "codex-cli 0.172.0", "chosen", "S2")]["status"] == "PASS"
          and data[result_key("macOS", "arm64", "codex", "codex-cli 0.172.0", "chosen", "S3")]["status"] == "PASS"
          and data[result_key("macOS", "arm64", "codex", "codex-cli 0.180.0", "chosen", "S2")]["status"] == "FAIL")
    claude_argv = ClaudeAdapter("claude").build_command(_session("claude"), _chat(scratch)).argv
    codex_argv = CodexAdapter("codex").build_command(_session("codex"), _chat(scratch)).argv
    injected_claude = with_claude_mcp(claude_argv, "http://127.0.0.1:1/mcp/p/a/round-1-x", TOOLS)
    injected_codex = with_codex_mcp(codex_argv, "http://127.0.0.1:1/mcp/p/a/round-1-x", TOOLS)
    check("claude argv: server in --mcp-config, strict and safe-mode kept, tools allowed",
          '"delibra"' in injected_claude[injected_claude.index("--mcp-config") + 1]
          and "--strict-mcp-config" in injected_claude and "--safe-mode" in injected_claude
          and injected_claude[injected_claude.index("--allowedTools") + 1].endswith(",mcp__delibra__ask_user,mcp__delibra__whoami"))
    check("codex argv: global --config before exec, per-tool approval",
          injected_codex.index("exec") > injected_codex.index('mcp_servers.delibra.tools.ask_user.approval_mode="approve"')
          and "--ignore-user-config" in injected_codex)
    claude_stream = [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "mcp__delibra__ask_user", "input": {}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "{\"id\": \"Q1\"}"}]}},
    ]
    codex_stream = [{"type": "item.completed", "item": {"type": "command_execution", "command": "curl x", "exit_code": 7, "aggregated_output": ""}}]
    init_raw = [{"type": "system", "subtype": "init", "mcp_servers": [
        {"name": "delibra", "status": "connected"}, {"name": "claude.ai Gmail", "status": "needs-auth", "source": "claudeai"}]}]
    check("an account connector beside Delibra's server is a leak",
          foreign_mcp_servers(init_raw) == ["claude.ai Gmail"]
          and foreign_mcp_servers([{"type": "system", "subtype": "init", "mcp_servers": [{"name": "delibra"}]}]) == []
          and foreign_mcp_servers([]) == [])
    store = {result_key("Ubuntu", "aarch64", "claude", "2.1.337", "no-safe-mode", "S1b"): {"status": "PASS", "time": "t", "detail": S1B_CONTROLS},
             result_key("Ubuntu", "aarch64", "claude", "2.1.336", "no-safe-mode", "S1b"): {"status": "PASS", "time": "t", "detail": "old controls"},
             result_key("Ubuntu", "aarch64", "claude", "2.1.339", "no-safe-mode", "S1b"): {"status": "INCONCLUSIVE", "time": "t"}}
    check("S1b evidence must be a PASS of the same Claude version",
          s1b_evidence(store, "claude", "2.1.337") == "S1b PASS on Ubuntu aarch64 at t"
          and s1b_evidence(store, "claude", "2.1.339") is None
          and s1b_evidence(store, "claude", "2.1.336") is None)
    mixed = {result_key("macOS", "arm64", "claude", "v", "default", "S1|S1b"): {"status": "FAIL", "detail": "", "time": "t"},
             **{result_key("macOS", "arm64", "claude", "v", "no-safe-mode", c): {"status": "PASS", "detail": "", "time": "t"}
                for c in ("S1|S1b", "S3", "S4", "S5-down", "S5-list", "S5-call", "S5-quiet", "S8")}}
    rendered = render_findings(mixed)
    check("one verdict per configuration; configurations never combine",
          "default: **FAIL**" in rendered and "no-safe-mode: **PASS**" in rendered)
    slug = str(Path.home()).replace("/", "-")
    check("committed details carry no home path or session ID",
          redact(f"{Path.home()}/x session 12345678-aaaa-bbbb-cccc-1234567890ab") == "~/x session <id>"
          and Path.home().name not in redact(f"/c/projects/{slug}-tmp/memory/"))
    check("auto memory in init is a leak; null or absent is not",
          auto_memory_on([{"type": "system", "subtype": "init", "memory_paths": {"auto": "/x/memory/"}}])
          and not auto_memory_on([{"type": "system", "subtype": "init", "memory_paths": None}])
          and not auto_memory_on([]))
    check("stream parsing: Claude MCP results and Codex command exits",
          stream_calls(claude_stream) == [StreamCall("mcp", "ask_user", True, '"{\\"id\\": \\"Q1\\"}"')]
          and stream_calls(codex_stream) == [StreamCall("shell", "curl x", False, "")])
    return out


# ------------------------------------------------------------------ main


def _version(executable: str) -> str:
    return subprocess.run([executable, "--version"], capture_output=True, text=True).stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--provider", choices=("claude", "codex"))
    parser.add_argument("--case", action="append", choices=CASES, help="run only these cases (repeatable)")
    parser.add_argument("--scope", choices=("all", "research"), default="all",
                        help="research: an OS without code execution yet (S3 deferred to U2)")
    parser.add_argument("--codex-model", default=None)
    parser.add_argument("--claude-no-safe-mode", action="store_true",
                        help="run every Claude case without --safe-mode (S1b's control proof comes from another OS)")
    args = parser.parse_args()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    if args.self_test:
        scratch = SCRATCH / f"self-test-{stamp}"
        scratch.mkdir(parents=True)
        rows = self_test(scratch)
        shutil.rmtree(scratch, ignore_errors=True)
        sys.stdout.write("\n".join(f"| {r.status} | {r.case} | {r.detail} |" for r in rows) + "\n")
        return 0 if all(r.status == "PASS" for r in rows) else 1
    if args.provider is None:
        parser.error("--provider or --self-test")
    executable = shutil.which(args.provider)
    if executable is None:
        sys.stdout.write(f"{args.provider} is not on PATH\n")
        return 1
    root = SCRATCH / f"{args.provider}-{stamp}"
    root.mkdir(parents=True)
    model = resolve_codex_model(args.codex_model, lambda: codex_catalog(executable, root)) if args.provider == "codex" else None
    cases = tuple(args.case or CASES)
    if args.provider == "claude" and "S1" in cases:
        cases = (*cases, "S1|S1b")
    p = Provider(args.provider, executable, root, model)
    evidence = s1b_evidence(json.loads(RESULTS.read_text(encoding="utf-8")) if RESULTS.exists() else {},
                            args.provider, _version(executable))
    rows = run_provider(p, cases, args.scope, claude_no_safe_mode=args.claude_no_safe_mode, s1b_evidence=evidence)
    os_name = "macOS" if sys.platform == "darwin" else (platform.freedesktop_os_release().get("PRETTY_NAME", sys.platform)
                                                        if hasattr(platform, "freedesktop_os_release") else sys.platform)
    config = "no-safe-mode" if p.options.get("safe_mode") is False else "default"
    data = store_rows(RESULTS, os_name, platform.machine(), args.provider,
                      _version(executable) + (f" model={model}" if model else ""), config, rows)
    write_findings(data)
    sys.stdout.write("\n".join(f"| {r.status} | {r.case} | {r.detail} |" for r in rows) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
