"""Claude Code stream-JSON adapter pinned to the M0-proven command."""

from __future__ import annotations

import json
import math
from typing import Any

from app.agents.base import (
    COMMIT_CALL_SECONDS,
    AgentEvent,
    Command,
    McpLaunch,
    NESTED_PRIVATE,
    RunContext,
    system_instructions,
    model_option,
)
from app.agents.errors import (
    ProviderErrorInfo,
    classify_status_code,
    classify_text,
)
from app.models import ContextReading, RateLimitReading, SessionConfig, TurnUsage
from app.download_rules import CONVERT_DIR, CONVERT_SPOOL, DOWNLOAD_SPOOL, DOWNLOADS_DIR
from app.questions import QUESTIONS_DIR, outbox_rule_expressible
from app.storage import epoch_instant
from app.usage import STATUS_STRENGTH

# Never visible to a sandboxed shell command (build and code-execution turns).
CREDENTIAL_VARS = (
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN", "GH_TOKEN", "NPM_TOKEN",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
)


# An unrecognised label proves neither window, so nothing is attributed to
# either. The per-model weekly limits *are* the weekly window: mapping only the
# plain `seven_day` left a `rejected` on the Sonnet or Opus window producing no
# observation at all, so nothing could pause on it (8a). `overage` stays absent
# on purpose -- it reports whether pay-as-you-go is available, not whether the
# subscription window is exhausted. The same table names `unifiedWindows` keys.
_RATE_LIMIT_WINDOWS = {
    "five_hour": "five_hour",
    "seven_day": "seven_day",
    "seven_day_opus": "seven_day",
    "seven_day_sonnet": "seven_day",
}

_RATE_LIMIT_STATUSES = {
    "allowed": "healthy",
    "allowed_warning": "warning",
    "rejected": "rejected",
}

_TOOL_PROGRESS = {
    "WebSearch": "Searching the web",
    "WebFetch": "Fetching a web page",
    "Read": "Reading a file",
    "Glob": "Finding files",
    "Grep": "Searching files",
    "Write": "Updating workspace files",
    "Edit": "Updating workspace files",
    "Bash": "Running a command",
}


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _tokens(container: Any, key: str) -> int | None:
    """Read one non-negative token count, degrading anything else to unknown."""

    if not isinstance(container, dict):
        return None
    value = container.get(key)
    # ``type(...) is not int`` and not ``isinstance``: ``True`` is an ``int``.
    if type(value) is not int or value < 0:
        return None
    return value


def _positive_tokens(container: Any, key: str) -> int | None:
    value = _tokens(container, key)
    return value if value else None


def _cost(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        # A huge JSON integer overflows; JSON's NaN and Infinity literals parse.
        converted = float(value)
    except OverflowError:
        return None
    if not math.isfinite(converted) or converted < 0:
        return None
    return converted


def _prompt_tokens(usage: Any) -> int | None:
    """Sum the three counters that together trace one conversation.

    Claude splits a conversation's context across `input`, `cache_read` and
    `cache_creation`: a resumed turn reads back as `cache_read_input_tokens`
    what the previous turn wrote as `cache_creation_input_tokens`, so no single
    counter traces occupancy. The sum was verified over the Phase 0 experiment
    (8118 -> 42952 -> 42970 -> 8118). A partial sum is not occupancy, so every
    component must be present.
    """

    parts = [
        _tokens(usage, "input_tokens"),
        _tokens(usage, "cache_read_input_tokens"),
        _tokens(usage, "cache_creation_input_tokens"),
    ]
    if any(part is None for part in parts):
        return None
    return sum(parts)  # type: ignore[arg-type]


def _utilization_percent(value: Any) -> float | None:
    """Claude's `utilization` as percent used, or None when it is not a fraction.

    A fraction of the limit used: 0.93 beside `allowed_warning` past
    `surpassedThreshold: 0.9` (CLI 2.1.339, 2026-12-09), and 0.15 -> 0.17
    over successive healthy turns (spike/fixtures/m5, CLI 2.1.296). A value
    outside [0, 1] is not one Delibra can read, so the status decides alone.
    """

    # ``type(...) not in`` and not ``isinstance``: ``True`` is an ``int``. The
    # range test rejects NaN and infinities too, and unlike ``math.isfinite``
    # it compares a huge JSON integer exactly instead of overflowing a float.
    if type(value) not in (int, float) or not 0 <= value <= 1:
        return None
    return round(float(value) * 100, 2)


def _window_reading(
    window: str, status: Any, resets_at: Any, utilization: Any
) -> RateLimitReading:
    return RateLimitReading(
        window=window,
        used_percent=_utilization_percent(utilization),
        status=_RATE_LIMIT_STATUSES.get(_optional_str(status), "unknown"),
        resets_at=epoch_instant(resets_at),
        source="claude_rate_limit_event",
    )


def _severity(reading: RateLimitReading) -> tuple[int, float]:
    percent = reading.used_percent
    # The merge's own order, so the adapter never hides what the monitor keeps.
    return (STATUS_STRENGTH[reading.status], -1.0 if percent is None else percent)


def _rate_limit_events(info: Any) -> list[AgentEvent]:
    """Report each quota window Claude names, at most one reading per window.

    `unifiedWindows` carries both windows on every turn, each with a
    `utilization` fraction; in a healthy event its entries name no status,
    so the top-level `status` belongs only to the window `rateLimitType`
    names. The top-level reading stays a candidate because a per-model weekly
    refusal may not be repeated there. `overageStatus` never decides: it read
    `rejected` on all five successful Phase 0 turns -- it means the account
    declined pay-as-you-go overage.
    """

    if not isinstance(info, dict):
        return []
    named = _optional_str(info.get("rateLimitType"))
    candidates: list[RateLimitReading] = []
    window = _RATE_LIMIT_WINDOWS.get(named)
    if window is not None:
        candidates.append(
            _window_reading(
                window, info.get("status"), info.get("resetsAt"), info.get("utilization")
            )
        )
    unified = info.get("unifiedWindows")
    if isinstance(unified, dict):
        for key, entry in unified.items():
            window = _RATE_LIMIT_WINDOWS.get(_optional_str(key))
            if window is None or not isinstance(entry, dict):
                continue
            # A null or empty status names none, like an absent one.
            if _optional_str(entry.get("status")) is not None:
                status = entry.get("status")
            elif key == named:
                status = info.get("status")
            else:
                status = None
            candidates.append(
                _window_reading(
                    window, status, entry.get("resetsAt"), entry.get("utilization")
                )
            )
    chosen: dict[str, RateLimitReading] = {}
    for reading in candidates:
        held = chosen.get(reading.window)
        if held is None or _severity(reading) > _severity(held):
            chosen[reading.window] = reading
    return [
        AgentEvent("rate_limit", rate_limit=chosen[window])
        for window in ("five_hour", "seven_day")
        if window in chosen
    ]


def _classify_result(event: dict[str, Any], message: str) -> ProviderErrorInfo:
    """Prefer Claude's structured error fields, then fall back to the message.

    Structured first because a status code carries no ambiguity; the text
    fallback exists because no structured field is yet proven to classify the
    reported connection-closed failure.
    """

    raw_status = event.get("api_error_status")
    status = raw_status if isinstance(raw_status, int) and not isinstance(raw_status, bool) else None
    stop_reason = _optional_str(event.get("stop_reason"))
    terminal_reason = _optional_str(event.get("terminal_reason"))

    category = classify_status_code(status)
    if category == "unknown":
        for candidate in (terminal_reason, stop_reason, message):
            if candidate is None:
                continue
            category = classify_text(candidate)
            if category != "unknown":
                break
    return ProviderErrorInfo(
        category=category,
        status_code=status,
        stop_reason=stop_reason,
        terminal_reason=terminal_reason,
    )


# The workspace is the CLI's cwd, where a single leading `/` anchors a rule
# (spike 2026-11: `Edit(/**)` reaches the workspace, not the project). Never the
# workspace's absolute path: a comma in it would split the --disallowedTools list.
WORKSPACE_NESTED_DENY = ("Edit(/**/.git/**)", "Edit(/**/.delibra/**)")


MCP_REFUSED = ("Claude loaded {items} outside Delibra's control in a turn that uses Delibra tools, so the "
               "turn was stopped. Remove them from Claude's configuration, or set Claude's request "
               "channel to Files in Settings, Agents.")


def isolation_problems(init: dict[str, Any]) -> list[str]:
    """What a Claude turn without --safe-mode loaded beyond Delibra's server (amendment M2).
    Measured clean on 2.1.339 and the Task 0 version: only `delibra`, no memory paths,
    skills or slash commands, the default output style, built-in plugins. Categories
    only: server names and paths may be personal."""

    problems: list[str] = []
    servers = init.get("mcp_servers") or []
    if any(not isinstance(item, dict) or item.get("name") != "delibra" for item in servers):
        problems.append("other MCP servers")
    if init.get("memory_paths") is not None:  # init_shape_ok admits only absent/None or a populated object
        problems.append("auto memory")
    if init.get("skills"):
        problems.append("skills")
    if init.get("slash_commands"):
        problems.append("custom commands")
    if init.get("output_style") not in (None, "default"):
        problems.append("an output style")
    if any(not isinstance(item, dict) or item.get("path") != "builtin" for item in init.get("plugins") or []):
        problems.append("plugins")
    return problems


# The init fields the isolation check reads, with the types measured in Task 0.7 (R2 B2):
# a report without them cannot be checked, so the turn is refused (fail closed).
_INIT_SHAPE: dict[str, type] = {"mcp_servers": list, "skills": list, "slash_commands": list,
                                "plugins": list, "output_style": str}


def init_shape_ok(init: dict[str, Any]) -> bool:
    memory = init.get("memory_paths")
    # Measured on 2.1.337-2.1.348 (Task 0.7): the key is absent when auto memory is off and a
    # non-empty object when it loads (refused by name in isolation_problems). An explicit null
    # also counts as off (user 2026-12-17); False, 0, "", [] and {} are not forms Claude
    # reports, so the turn is refused (R3 B2).
    if memory is not None and not (isinstance(memory, dict) and memory):
        return False
    if any(not isinstance(init.get(key), kind) for key, kind in _INIT_SHAPE.items()):
        return False
    return all(isinstance(item, dict) for key in ("mcp_servers", "plugins") for item in init[key])


MCP_UNCHECKABLE = ("Claude's start-up report did not have the expected form, so Delibra could not check "
                   "what Claude loaded in a turn that uses Delibra tools; the turn was stopped. Set "
                   "Claude's request channel to Files in Settings, Agents, until Delibra supports this "
                   "Claude version.")


def _delibra_connected(init: dict[str, Any]) -> bool:
    """Claude's own view of Delibra's server at startup (R1 B7: a CLI-side startup failure)."""

    return any(isinstance(item, dict) and item.get("name") == "delibra" and item.get("status") == "connected"
               for item in init.get("mcp_servers") or [])


MCP_TOOL_PREFIX = "mcp__delibra__"
# Unmatched Delibra tool_use ids kept per turn (R2 B10: bounded state).
MCP_PENDING_MAX = 256
MCP_UNTRACKED = "Delibra stopped tracking this turn's tool calls (too many without results)"


def with_mcp(argv: list[str], mcp: McpLaunch | None) -> list[str]:
    if mcp is None:
        return argv
    out = list(argv)
    server: dict[str, Any] = {"type": "http", "url": mcp.url}
    if "request_commit" in mcp.tools:
        server["timeout"] = COMMIT_CALL_SECONDS * 1000  # else no answer within 60 s fails the call
    out[out.index("--mcp-config") + 1] = json.dumps({"mcpServers": {"delibra": server}}, separators=(",", ":"))
    if "--strict-mcp-config" not in out:
        raise ValueError("Delibra's Claude argv lost --strict-mcp-config")
    allowed = out.index("--allowedTools") + 1
    out[allowed] += "".join(f",{MCP_TOOL_PREFIX}{name}" for name in mcp.tools)
    out.remove("--safe-mode")  # spike S1: --safe-mode drops even an explicit --mcp-config
    return out


class ClaudeAdapter:
    EFFORT_LEVELS = ["low", "medium", "high", "xhigh", "max"]
    RESUME_AFTER_CONFIG_CHANGE = True

    def __init__(self, executable: str = "claude") -> None:
        self.executable = executable
        self._deltas: list[str] = []
        self._final = ""
        self._resolved_model: str | None = None
        self._final_assistant_usage: dict[str, Any] | None = None
        # MCP step 1: set per turn by build_command.
        self._isolation_check = False
        # The turn's offered Delibra tools (R3 B13: never unset), and tool_use ids awaiting results.
        self._mcp_tools: frozenset[str] = frozenset()
        self._mcp_uses: dict[str, str] = {}
        self._mcp_overflowed = False

    def build_command(self, config: SessionConfig, context: RunContext) -> Command:
        if config.effort not in self.EFFORT_LEVELS:
            raise ValueError(f"unsupported Claude effort: {config.effort}")
        # Without --safe-mode (an MCP turn) the init report is checked (amendment M2).
        self._isolation_check = context.mcp is not None
        self._mcp_tools = frozenset(context.mcp.tools) if context.mcp is not None else frozenset()
        if context.coding is not None:
            argv = with_mcp(self._code_turn_argv(config, context), context.mcp)
            if context.resume_strategy == "native" and context.resume_id:
                argv.extend(["--resume", context.resume_id])
            prompt = (
                self._stateless_prompt(config, context)
                if context.resume_strategy == "stateless"
                else context.user_prompt
            )
            return Command(argv=argv, stdin=prompt)
        writable_roots = tuple(
            sorted(context.writable_roots, key=lambda path: path.as_posix())
        )
        add_directories = [
            token
            for root in writable_roots
            for token in ("--add-dir", root.as_posix())
        ]
        # A single leading `/` in a rule is relative to the cwd (the workspace),
        # so reaching the project needs the absolute `//` form. Read rules also
        # govern Glob and Grep.
        project_read = (
            f",Read(/{context.project_root.as_posix()}/**)"
            if context.project_root is not None
            else ""
        )
        allowed_tools = (
            "Read(/**),Edit(/**),WebSearch,WebFetch"
            + project_read
            + "".join(f",Edit(/{root.as_posix()}/**)" for root in writable_roots)
        )
        argv = [
            self.executable,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            *model_option(config.model),
            "--effort",
            config.effort,
            *add_directories,
            "--append-system-prompt",
            system_instructions(config, context),
            "--permission-mode",
            "dontAsk",
            "--tools",
            "Read,Write,Edit,Glob,Grep,WebSearch,WebFetch",
            "--allowedTools",
            allowed_tools,
            # Write/Edit reach the roots and the workspace: no nested repository
            # or Delibra folder there either (final review, item 6). A trailing
            # `/**` also covers the name itself (Claude's rule normalisation).
            "--disallowedTools",
            ",".join(
                [f"Edit(/{root.as_posix()}/**/{name}/**)" for root in writable_roots for name in (".git", ".delibra")]
                + list(WORKSPACE_NESTED_DENY)
            ),
            "--safe-mode",
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--disable-slash-commands",
            "--no-chrome",
        ]
        argv = with_mcp(argv, context.mcp)
        if context.resume_strategy == "native" and context.resume_id:
            argv.extend(["--resume", context.resume_id])

        prompt = context.user_prompt
        if context.resume_strategy == "stateless":
            prompt = self._stateless_prompt(config, context)
        return Command(argv=argv, stdin=prompt)

    def _code_turn_argv(self, config: SessionConfig, context: RunContext) -> list[str]:
        """Code execution: the chat argv's cwd (the workspace) plus Bash in the
        sandbox, writing only the workspace, the temp dir and the roots."""

        coding = context.coding
        assert coding is not None
        project = coding.project_root.as_posix()
        temp = coding.temp_dir.as_posix()
        dirs = [path.as_posix() for path in coding.write_dirs]
        files = [path.as_posix() for path in coding.write_files]
        private_bases = [*dirs, temp, context.workspace.as_posix()]
        network: dict[str, object] = {
            "allowedDomains": list(coding.network_allowlist),
            "strictAllowlist": True,
        }
        allow_read = [project, temp, *(path.as_posix() for path in coding.read_roots)]
        if coding.docker is not None:
            # Exactly one socket, as build turns (design §6).
            network["allowUnixSockets"] = [coding.docker.socket.as_posix()]
            allow_read.extend(path.as_posix() for path in coding.docker.cli_read_roots)
        settings = {"sandbox": {
            "enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
            "autoAllowBashIfSandboxed": True,
            "network": network,
            "filesystem": {
                "denyRead": ["~/"],
                "allowRead": allow_read,
                # The cwd (the workspace) is writable by default; these add the roots.
                "allowWrite": [temp, *dirs, *files],
                # No nested repository or Delibra folder anywhere the turn writes
                # (R1-S5, R2-S2-1, R2-S2-4; glob support proven by the spike).
                # /var/tmp is a second world-writable staging place (R3-S2-4).
                "denyWrite": [f"{project}/.git", "/private/var/tmp", "/var/tmp", *(
                    f"{path}{suffix}" for path in private_bases for suffix in NESTED_PRIVATE
                ), *(
                    # A file grant never needs children: a folder put in its
                    # place could otherwise hold a nested repository. Not
                    # `<file>/**`: Claude reads a trailing `/**` as the path
                    # itself, which would refuse the file too (probed, 2.1.322).
                    rule for path in files
                    for rule in (f"{path}/*", *(f"{path}{suffix}" for suffix in NESTED_PRIVATE))
                )],
            },
            "credentials": {"envVars": [{"name": name, "mode": "deny"} for name in CREDENTIAL_VARS]},
        }}
        # `//` makes a rule absolute; a single `/` is relative to the cwd.
        rules = (
            f"Read(/**),Edit(/**),Bash,WebSearch,WebFetch,Read(/{project}/**)"
            + "".join(f",Edit(/{path}/**)" for path in dirs)
            + "".join(f",Edit(/{path})" for path in files)
        )
        return [
            self.executable, "-p", "--output-format", "stream-json", "--verbose",
            "--include-partial-messages", *model_option(config.model), "--effort", config.effort,
            *[token for path in dirs for token in ("--add-dir", path)], "--add-dir", temp,
            "--append-system-prompt", system_instructions(config, context),
            "--permission-mode", "dontAsk",
            "--tools", "Read,Write,Edit,Glob,Grep,Bash,WebSearch,WebFetch",
            "--allowedTools", rules,
            # The file tools follow permission rules, not the sandbox (R2-S2-4).
            "--disallowedTools", ",".join(
                [f"Edit(/{base}/**/{name}/**)" for base in (*dirs, temp) for name in (".git", ".delibra")]
                + list(WORKSPACE_NESTED_DENY)
                # Not `<file>/**`: Claude reads a trailing `/**` as the path itself.
                + [rule for path in files for rule in (f"Edit(/{path}/*)", f"Edit(/{path}/**/*)")]
            ),
            "--settings", json.dumps(settings, separators=(",", ":")),
            "--safe-mode", "--setting-sources", "", "--strict-mcp-config",
            "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands", "--no-chrome",
        ]

    @staticmethod
    def _stateless_prompt(config: SessionConfig, context: RunContext) -> str:
        history = "\n".join(f"- {path.as_posix()}" for path in context.staged_history)
        source = (
            f"\nStaged source document: {context.staged_source.as_posix()}\n"
            if context.staged_source is not None
            else ""
        )
        return context.prompts.render(
            "stateless_claude",
            role_instructions=(
                "They are in your system prompt." if context.system_once else system_instructions(config, context)
            ),
            history=history or "- none",
            source=source,
            user_prompt=context.user_prompt,
        )

    def parse_line(self, line: str) -> list[AgentEvent]:
        if not line.strip():
            return []
        try:
            event = json.loads(line)
        except ValueError:
            # JSONDecodeError, and the plain ValueError an integer past
            # Python's 4300-digit limit raises.
            return [AgentEvent("error", "Claude emitted malformed JSONL")]
        if not isinstance(event, dict):
            return [AgentEvent("error", "Claude emitted malformed JSONL")]

        event_type = event.get("type")
        if event_type == "system" and event.get("subtype") == "init":
            session_id = event.get("session_id")
            self._resolved_model = _optional_str(event.get("model"))
            events = [AgentEvent("init", cli_session_id=session_id if isinstance(session_id, str) else None)]
            if self._isolation_check:
                if not init_shape_ok(event):
                    events.append(AgentEvent("refuse", MCP_UNCHECKABLE))
                    return events
                problems = isolation_problems(event)
                if problems:
                    events.append(AgentEvent("refuse", MCP_REFUSED.format(items=", ".join(problems))))
                else:
                    # R1 B2: the runner opens the turn's writes only on this event.
                    events.append(AgentEvent("verified", ok=_delibra_connected(event)))
            return events
        if event_type == "stream_event":
            return self._parse_stream_event(event.get("event"))
        if event_type == "result":
            result = event.get("result")
            text = result if isinstance(result, str) else ""
            if event.get("is_error"):
                message = text or "Claude reported an error"
                return [
                    AgentEvent(
                        "error",
                        message,
                        error_info=_classify_result(event, message),
                    ),
                    *self._usage_events(event),
                ]
            if not text:
                return [AgentEvent("error", "Claude returned an empty result")]
            self._final = text
            return [AgentEvent("result", text), *self._usage_events(event)]
        if event_type == "rate_limit_event":
            return _rate_limit_events(event.get("rate_limit_info"))
        if event_type == "assistant":
            self._observe_assistant(event.get("message"))
            return self._mcp_calls_started(event.get("message"))
        if event_type == "user":
            return self._mcp_results(event.get("message"))
        if event_type in ("system", "tool_progress"):  # the second: a heartbeat every 30 s of a tool call
            return []
        return [AgentEvent("warning", "Claude emitted an unknown event type")]

    def _mcp_calls_started(self, message: Any) -> list[AgentEvent]:
        """Remember each offered Delibra tool's tool_use id until its result arrives (bounded)."""

        content = message.get("content") if isinstance(message, dict) else None
        events: list[AgentEvent] = []
        for block in content if isinstance(content, list) else []:
            if not (isinstance(block, dict) and block.get("type") == "tool_use"):
                continue
            name = block.get("name")
            tool = name.removeprefix(MCP_TOOL_PREFIX) if isinstance(name, str) and name.startswith(MCP_TOOL_PREFIX) else None
            if tool is None or tool not in self._mcp_tools:
                continue
            if len(self._mcp_uses) < MCP_PENDING_MAX:
                self._mcp_uses[str(block.get("id"))] = tool
            elif not self._mcp_overflowed:
                self._mcp_overflowed = True
                events.append(AgentEvent("warning", MCP_UNTRACKED))
        return events

    def _mcp_results(self, message: Any) -> list[AgentEvent]:
        content = message.get("content") if isinstance(message, dict) else None
        events = []
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                name = self._mcp_uses.pop(str(block.get("tool_use_id")), None)
                if name is not None:
                    events.append(AgentEvent("mcp_call", name, ok=not block.get("is_error", False)))
        return events

    def _observe_assistant(self, message: Any) -> None:
        """Keep the newest usage the primary model reported.

        Sub-agents answer on their own model, and the induced-error run answers
        as `<synthetic>`; neither describes the conversation Delibra is
        measuring, so only a message from the resolved model counts.
        """

        if not isinstance(message, dict) or self._resolved_model is None:
            return
        if _optional_str(message.get("model")) != self._resolved_model:
            return
        usage = message.get("usage")
        if isinstance(usage, dict):
            self._final_assistant_usage = usage

    def _usage_events(self, event: dict[str, Any]) -> list[AgentEvent]:
        """Report what the round cost and how full the window now is.

        The two answers come from different lines on purpose: the result-level
        usage may aggregate a whole agent loop (`num_turns` > 1), so it bills
        the round correctly but would overstate occupancy.
        """

        model_usage = event.get("modelUsage")
        resolved = (
            model_usage.get(self._resolved_model)
            if isinstance(model_usage, dict) and self._resolved_model is not None
            else None
        )
        result_usage = event.get("usage")
        usage = TurnUsage(
            input_tokens=_tokens(result_usage, "input_tokens"),
            output_tokens=_tokens(result_usage, "output_tokens"),
            cache_read_tokens=_tokens(result_usage, "cache_read_input_tokens"),
            cache_creation_tokens=_tokens(result_usage, "cache_creation_input_tokens"),
            total_cost_usd=_cost(event.get("total_cost_usd")),
            max_output_tokens=_positive_tokens(resolved, "maxOutputTokens"),
        )
        events = [AgentEvent("turn_usage", usage=usage)] if usage.reported else []

        reading = ContextReading(
            used_tokens=_prompt_tokens(self._final_assistant_usage),
            context_window=_positive_tokens(resolved, "contextWindow"),
            numerator_source="claude_final_assistant",
            resolved_model=self._resolved_model,
        )
        if reading.used_tokens is not None or reading.context_window is not None:
            events.append(AgentEvent("context_usage", context=reading))
        return events

    def _parse_stream_event(self, stream_event: Any) -> list[AgentEvent]:
        if not isinstance(stream_event, dict):
            return []
        delta = stream_event.get("delta")
        if isinstance(delta, dict) and delta.get("type") == "text_delta":
            text = delta.get("text")
            if isinstance(text, str) and text:
                self._deltas.append(text)
                return [AgentEvent("text_delta", text)]
        block = stream_event.get("content_block")
        if isinstance(block, dict) and block.get("type") == "tool_use":
            name = block.get("name")
            label = _TOOL_PROGRESS.get(name, "Running a tool")
            return [AgentEvent("progress", label)]
        return []

    def final_text(self) -> str:
        return self._final
