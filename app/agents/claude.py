"""Claude Code stream-JSON adapter pinned to the M0-proven command."""

from __future__ import annotations

import json
from typing import Any

from app.agents.base import (
    AgentEvent,
    Command,
    NESTED_PRIVATE,
    RunContext,
    build_system_instructions,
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
# subscription window is exhausted.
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
    if type(value) not in (int, float) or value < 0:
        return None
    return float(value)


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


def _rate_limit_events(info: Any) -> list[AgentEvent]:
    """Report the quota window Claude named, and only what Phase 0 proved.

    Two traps live in this payload. `overageStatus` read `rejected` on all five
    successful Phase 0 turns -- it means the account declined pay-as-you-go
    overage -- so only `status` decides. And `utilization` is either a fraction
    or a percentage; nothing established which, so no percentage is reported
    for Claude at all.
    """

    if not isinstance(info, dict):
        return []
    window = _RATE_LIMIT_WINDOWS.get(_optional_str(info.get("rateLimitType")))
    if window is None:
        return []
    reading = RateLimitReading(
        window=window,
        used_percent=None,
        status=_RATE_LIMIT_STATUSES.get(_optional_str(info.get("status")), "unknown"),
        resets_at=epoch_instant(info.get("resetsAt")),
        source="claude_rate_limit_event",
    )
    return [AgentEvent("rate_limit", rate_limit=reading)]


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


class ClaudeAdapter:
    EFFORT_LEVELS = ["low", "medium", "high", "xhigh", "max"]
    RESUME_AFTER_CONFIG_CHANGE = True

    def __init__(self, executable: str = "claude") -> None:
        self.executable = executable
        self._deltas: list[str] = []
        self._final = ""
        self._resolved_model: str | None = None
        self._final_assistant_usage: dict[str, Any] | None = None

    def build_command(self, config: SessionConfig, context: RunContext) -> Command:
        if config.effort not in self.EFFORT_LEVELS:
            raise ValueError(f"unsupported Claude effort: {config.effort}")
        if context.coding is not None and context.coding.scope == "project":
            return Command(
                argv=self._build_turn_argv(config, context),
                stdin=context.user_prompt,
            )
        if context.coding is not None:
            argv = self._code_turn_argv(config, context)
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
            "--safe-mode",
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--disable-slash-commands",
            "--no-chrome",
        ]
        if context.resume_strategy == "native" and context.resume_id:
            argv.extend(["--resume", context.resume_id])

        prompt = context.user_prompt
        if context.resume_strategy == "stateless":
            prompt = self._stateless_prompt(config, context)
        return Command(argv=argv, stdin=prompt)

    def _build_turn_argv(self, config: SessionConfig, context: RunContext) -> list[str]:
        coding = context.coding
        assert coding is not None
        root = coding.project_root.as_posix()
        temp = coding.temp_dir.as_posix()
        # The cwd is the project root on build turns, so `/` rules anchor
        # there. Built-in file tools follow these rules; Bash follows the
        # sandbox below, which the OS enforces for every child process.
        network: dict[str, object] = {
            "allowedDomains": list(coding.network_allowlist),
            "strictAllowlist": True,
        }
        allow_read = [root, temp]
        if coding.docker is not None:
            # Exactly one socket, never allowAllUnixSockets: the sandbox docs
            # warn a Docker socket is host access, so only the project's
            # backend socket is offered (design §6).
            network["allowUnixSockets"] = [coding.docker.socket.as_posix()]
            allow_read.extend(path.as_posix() for path in coding.docker.cli_read_roots)
        settings = {
            "sandbox": {
                "enabled": True,
                "failIfUnavailable": True,
                "allowUnsandboxedCommands": False,
                "autoAllowBashIfSandboxed": True,
                "network": network,
                "filesystem": {
                    "denyRead": ["~/"],
                    "allowRead": allow_read,
                    "denyWrite": [f"{root}/.delibra", f"{root}/.git"],
                },
                "credentials": {"envVars": [
                    {"name": name, "mode": "deny"} for name in CREDENTIAL_VARS
                ]},
            }
        }
        # Build turns cannot write their workspace (it is under .delibra, and an
        # allow rule cannot carve an exception out of the .delibra deny), so the
        # questions outbox lives in the turn's temp dir (Auto questions spike).
        # AutoManager checks the same predicate before promising an outbox.
        questions_dir = coding.temp_dir / QUESTIONS_DIR
        questions_rule = (
            f",Edit(/{questions_dir.as_posix()}/**)"
            if outbox_rule_expressible(questions_dir)
            else ""
        )
        # Only the request spool: status.json beside it is Delibra's to write.
        downloads_dir = coding.temp_dir / DOWNLOADS_DIR / DOWNLOAD_SPOOL
        downloads_rule = (
            f",Edit(/{downloads_dir.as_posix()}/**)"
            if coding.downloads and outbox_rule_expressible(downloads_dir)
            else ""
        )
        convert_dir = coding.temp_dir / CONVERT_DIR / CONVERT_SPOOL
        convert_rule = (
            f",Edit(/{convert_dir.as_posix()}/**)"
            if coding.convert and outbox_rule_expressible(convert_dir)
            else ""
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
            "--add-dir",
            temp,
            "--append-system-prompt",
            build_system_instructions(config, context),
            "--permission-mode",
            "dontAsk",
            "--tools",
            # Research tools stay by user decision (D, Research tools); they
            # are in-process and not covered by the sandbox allowlist.
            "Read,Write,Edit,Glob,Grep,Bash,WebSearch,WebFetch",
            "--allowedTools",
            "Read(/**),Edit(/**),Bash,WebSearch,WebFetch" + questions_rule + downloads_rule + convert_rule,
            "--disallowedTools",
            "Edit(/.delibra/**),Edit(/.git/**)",
            "--settings",
            json.dumps(settings, separators=(",", ":")),
            "--safe-mode",
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--disable-slash-commands",
            "--no-chrome",
        ]
        return argv

    def _code_turn_argv(self, config: SessionConfig, context: RunContext) -> list[str]:
        """Code execution: the chat argv's cwd (the workspace) plus Bash in the
        sandbox, writing only the workspace, the temp dir and the roots."""

        coding = context.coding
        assert coding is not None and coding.scope == "workspace"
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
                f"Edit(/{base}/**/{name}/**)" for base in private_bases for name in (".git", ".delibra")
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
            role_instructions=system_instructions(config, context),
            history=history or "- none",
            source=source,
            user_prompt=context.user_prompt,
        )

    def parse_line(self, line: str) -> list[AgentEvent]:
        if not line.strip():
            return []
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return [AgentEvent("error", "Claude emitted malformed JSONL")]
        if not isinstance(event, dict):
            return [AgentEvent("error", "Claude emitted malformed JSONL")]

        event_type = event.get("type")
        if event_type == "system" and event.get("subtype") == "init":
            session_id = event.get("session_id")
            self._resolved_model = _optional_str(event.get("model"))
            return [
                AgentEvent(
                    "init",
                    cli_session_id=session_id if isinstance(session_id, str) else None,
                )
            ]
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
            return []
        if event_type in {"user", "system"}:
            return []
        return [AgentEvent("warning", "Claude emitted an unknown event type")]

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
