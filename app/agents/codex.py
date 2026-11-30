"""Codex CLI JSONL adapter pinned to the M0-proven isolated command."""

from __future__ import annotations

import json
from typing import Any

from app.agents.base import (
    AgentEvent,
    CodingContext,
    Command,
    NESTED_PRIVATE,
    build_command_environment,
    shell_only_environment,
    build_system_instructions,
    RunContext,
    system_instructions,
    model_option,
)
from app.agents.errors import (
    ProviderErrorInfo,
    classify_status_code,
    classify_text,
)
from app.models import ContextReading, SessionConfig, TurnUsage


def _tokens(container: Any, key: str) -> int | None:
    """Read one non-negative token count, degrading anything else to unknown."""

    if not isinstance(container, dict):
        return None
    value = container.get(key)
    # ``type(...) is not int`` and not ``isinstance``: ``True`` is an ``int``.
    if type(value) is not int or value < 0:
        return None
    return value


def _usage_events(usage: Any) -> list[AgentEvent]:
    """Report what the turn cost and how full the window now is, from stdout.

    On codex-cli 0.153.4, `turn.completed.usage` was `last_token_usage`
    without its total. On 0.162.1 that holds only on a fresh thread: a
    resumed turn reports the thread's running total. The runner therefore
    replaces both readings with the rollout segment's figures after the
    round (`CodexRolloutState.turn_usage`, `.last_tokens`); these stay as
    the fallback. The denominator (`info.model_context_window`) has no
    stdout equivalent and stays unknown until the rollout is read.
    """

    billing = TurnUsage(
        input_tokens=_tokens(usage, "input_tokens"),
        output_tokens=_tokens(usage, "output_tokens"),
        cache_read_tokens=_tokens(usage, "cached_input_tokens"),
        cache_creation_tokens=_tokens(usage, "cache_write_input_tokens"),
        reasoning_tokens=_tokens(usage, "reasoning_output_tokens"),
    )
    events = [AgentEvent("turn_usage", usage=billing)] if billing.reported else []

    # A partial sum is not occupancy, so both components must be present.
    used = (
        billing.input_tokens + billing.output_tokens
        if billing.input_tokens is not None and billing.output_tokens is not None
        else None
    )
    if used is not None:
        events.append(
            AgentEvent(
                "context_usage",
                context=ContextReading(
                    used_tokens=used,
                    context_window=None,
                    numerator_source="codex_last_token_usage",
                ),
            )
        )
    return events


def _toml_string(value: str) -> str:
    """Encode a TOML basic string.

    JSON and TOML basic strings share the escapes emitted for quotes,
    backslashes and C0 controls. Python leaves DEL raw under
    ensure_ascii=False and TOML forbids it, so escape that one code point.
    Other Unicode stays literal: JSON surrogate-pair escapes are not valid
    TOML Unicode scalar escapes.
    """

    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _developer_instructions_config(value: str) -> str:
    """Encode additive instructions without replacing the model base."""

    return f"developer_instructions={_toml_string(value)}"


BUILD_PROFILE = "delibra_build"
# Enabled by default in codex-cli 0.162.1 (`codex features list`).
# system_proxy_fallback could route command traffic around the domain proxy;
# computer_use drives the desktop outside every sandbox with no approval. The
# browser features are off by user decision after spike S2: under `exec` no
# local browser tool appeared (page opens went through hosted search), and a
# local browser could reach Delibra's own port, which no probe can rule out.
# Hosted search (`--search`) stays for research; plugins stay off through the
# shared `--disable plugins`.
BUILD_DISABLED_FEATURES = (
    "system_proxy_fallback",
    "computer_use",
    "browser_use",
    "browser_use_external",
    "browser_use_full_cdp_access",
    "browser_annotation_api",
    "in_app_browser",
)


def _codex_network(coding: CodingContext) -> tuple[str, bool]:
    """The profile's network table, and whether it runs through the domain proxy."""

    sockets = (
        ", unix_sockets={" + _toml_string(coding.docker.socket.as_posix()) + '="allow"}'
        if coding.docker is not None
        else ""
    )
    # Codex honours unix_sockets only through its network proxy (S4 and a
    # `codex sandbox` probe, 2026-10-21). With Docker on and no hosts listed,
    # the proxy runs with no domains and refuses every host (403).
    proxied = bool(coding.network_allowlist) or coding.docker is not None
    network = (
        "network={enabled=true, domains={"
        + ", ".join(f"{_toml_string(host)}=\"allow\"" for host in coding.network_allowlist)
        + "}" + sockets + "}"
        if proxied
        else "network={enabled=false}"
    )
    return network, proxied


def _codex_environment(coding: CodingContext) -> str:
    return (
        "shell_environment_policy={inherit=\"core\", set={"
        + ", ".join(
            f"{_toml_string(key)}={_toml_string(value)}"
            for key, value in {**build_command_environment(coding), **shell_only_environment(coding)}.items()
        )
        + "}}"
    )


def _codex_read_roots(coding: CodingContext) -> tuple:
    return (
        *coding.read_roots,
        *(coding.docker.cli_read_roots if coding.docker is not None else ()),
    )


PROXY_FEATURE = (
    "features.network_proxy={enabled=true, allow_local_binding=false, allow_upstream_proxy=false}"
)


def codex_build_overrides(coding: CodingContext) -> list[str]:
    """`-c` overrides for a build turn's permission profile.

    `--ignore-user-config` means no config.toml applies, so the whole profile
    travels as inline tables. Profiles do not compose with `--sandbox` or
    `sandbox_workspace_write.*`, which build turns therefore omit.
    """

    temp = _toml_string(coding.temp_dir.as_posix())
    network, proxied = _codex_network(coding)
    profile = (
        f"permissions={{{BUILD_PROFILE}={{extends=\":workspace\", "
        "filesystem={\":root\"=\"deny\", \":minimal\"=\"read\", "
        + "".join(f"{_toml_string(root.as_posix())}=\"read\", " for root in _codex_read_roots(coding))
        + f"{temp}=\"write\", "
        "\":workspace_roots\"={\".\"=\"write\", \".delibra\"=\"read\", \".git\"=\"read\"}}, "
        f"{network}}}}}"
    )
    overrides = [f'default_permissions="{BUILD_PROFILE}"', profile, _codex_environment(coding)]
    if proxied:
        overrides.append(PROXY_FEATURE)
    return overrides


def codex_code_overrides(coding: CodingContext, workspace: Path) -> list[str]:
    """Code-execution turns: cwd is the workspace; writes are the workspace, the temp
    dir and the roots; the project is readable, so .delibra and .git stay read-only.
    `/tmp` and `/var/tmp` are read-only (TMPDIR is the turn's temp dir)."""

    network, proxied = _codex_network(coding)
    reads = "".join(
        f"{_toml_string(path.as_posix())}=\"read\", "
        for path in (coding.project_root, *_codex_read_roots(coding))
    )
    writes = "".join(
        f"{_toml_string(path.as_posix())}=\"write\", "
        for path in (coding.temp_dir, *coding.write_dirs, *coding.write_files)
    )
    # No nested repository or Delibra folder anywhere the turn writes (R1-S5,
    # R2-S2-1, R2-S2-4): staged in the temp dir or workspace and moved into a root,
    # a hook or a project manifest would act later. Codex accepts glob paths only
    # as `deny`; both forms are needed for every depth (proven under `codex sandbox`).
    nested_git = "".join(
        f"{_toml_string(path.as_posix() + suffix)}=\"deny\", "
        for path in (*coding.write_dirs, coding.temp_dir, workspace) for suffix in NESTED_PRIVATE
    )
    profile = (
        f"permissions={{{BUILD_PROFILE}={{extends=\":workspace\", "
        "filesystem={\":root\"=\"deny\", \":minimal\"=\"read\", \":slash_tmp\"=\"read\", "
        # /var/tmp is world-writable like /tmp: a second staging place (R3-S2-4).
        "\"/private/var/tmp\"=\"read\", \"/var/tmp\"=\"read\", "
        + reads + writes + nested_git
        + "\":workspace_roots\"={\".\"=\"write\"}}, " + f"{network}}}}}"
    )
    overrides = [f'default_permissions="{BUILD_PROFILE}"', profile, _codex_environment(coding)]
    if proxied:
        overrides.append(PROXY_FEATURE)
    return overrides


COMMON_EXEC = (
    "--json",
    "--skip-git-repo-check",
    "--ignore-user-config",
    "--ignore-rules",
    "--strict-config",
)


def _disabled_shell_features() -> list[str]:
    """The features chat turns disable, plus the build-only ones."""

    return [
        token
        for feature in ("hooks", "plugins", "apps", "memories", "goals", "multi_agent", *BUILD_DISABLED_FEATURES)
        for token in ("--disable", feature)
    ]


class CodexAdapter:
    EFFORT_LEVELS = ["minimal", "low", "medium", "high", "xhigh"]
    RESUME_AFTER_CONFIG_CHANGE = True

    def __init__(self, executable: str = "codex") -> None:
        self.executable = executable
        self._pending_message: str | None = None
        self._streamed_cumulative = ""
        self._final = ""

    def build_command(self, config: SessionConfig, context: RunContext) -> Command:
        if config.effort not in self.EFFORT_LEVELS:
            raise ValueError(f"unsupported Codex effort: {config.effort}")
        if context.coding is not None and context.coding.scope == "project":
            return Command(
                argv=self._build_turn_argv(
                    config, context.coding, build_system_instructions(config, context)
                ),
                stdin=context.user_prompt,
            )
        prompt = (
            self._stateless_prompt(context)
            if context.resume_strategy == "stateless"
            else context.user_prompt
        )
        if context.coding is not None:
            return Command(argv=self._code_turn_argv(config, context), stdin=prompt)
        global_options = [
            self.executable,
            *model_option(config.model),
            "--sandbox",
            "workspace-write",
            "--ask-for-approval",
            "never",
            "--search",
            "--cd",
            str(context.workspace),
            "--config",
            f'model_reasoning_effort="{config.effort}"',
            "--config",
            "project_root_markers=[]",
            "--config",
            "project_doc_max_bytes=0",
            "--config",
            "sandbox_workspace_write.exclude_slash_tmp=true",
            "--config",
            "sandbox_workspace_write.exclude_tmpdir_env_var=false",
            "--config",
            "sandbox_workspace_write.network_access=false",
            "--config",
            'shell_environment_policy.inherit="all"',
            "--config",
            _developer_instructions_config(system_instructions(config, context)),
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
        ]
        for root in sorted(context.writable_roots, key=lambda path: path.as_posix()):
            global_options.extend(["--add-dir", root.as_posix()])
        common_exec = [
            "--json",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--ignore-rules",
            "--strict-config",
        ]
        if context.resume_strategy == "native" and context.resume_id:
            argv = [
                *global_options,
                "exec",
                "resume",
                *common_exec,
                context.resume_id,
                "-",
            ]
        else:
            argv = [*global_options, "exec", *common_exec, "-"]
        return Command(argv=argv, stdin=prompt)

    def _build_turn_argv(
        self, config: SessionConfig, coding: CodingContext, instructions: str
    ) -> list[str]:
        """Build-turn argv: a permission profile instead of the legacy sandbox.

        Profiles do not compose with `--sandbox` or `sandbox_workspace_write.*`,
        so neither appears here. Build turns are stateless Auto turns, so this
        is always a fresh `exec`, never `exec resume`.
        """

        argv = [
            self.executable,
            *model_option(config.model),
            "--ask-for-approval",
            "never",
            # Research stays available by user decision; hosted search runs
            # outside the command proxy.
            "--search",
            "--cd",
            str(coding.project_root),
            "--config",
            f'model_reasoning_effort="{config.effort}"',
            "--config",
            "project_root_markers=[]",
            "--config",
            "project_doc_max_bytes=0",
            "--config",
            _developer_instructions_config(instructions),
        ]
        for override in codex_build_overrides(coding):
            argv.extend(["--config", override])
        argv.extend(_disabled_shell_features())
        argv.extend(["exec", *COMMON_EXEC, "-"])
        return argv

    def _code_turn_argv(self, config: SessionConfig, context: RunContext) -> list[str]:
        """Code execution: the build profile re-anchored on the workspace (the
        chat cwd), with the chat's system instructions and native resume."""

        coding = context.coding
        assert coding is not None and coding.scope == "workspace"
        argv = [
            self.executable,
            *model_option(config.model),
            "--ask-for-approval",
            "never",
            "--search",
            "--cd",
            str(context.workspace),
            "--config",
            f'model_reasoning_effort="{config.effort}"',
            "--config",
            "project_root_markers=[]",
            "--config",
            "project_doc_max_bytes=0",
            "--config",
            _developer_instructions_config(system_instructions(config, context)),
        ]
        for override in codex_code_overrides(coding, context.workspace):
            argv.extend(["--config", override])
        argv.extend(_disabled_shell_features())
        if context.resume_strategy == "native" and context.resume_id:
            return [*argv, "exec", "resume", *COMMON_EXEC, context.resume_id, "-"]
        return [*argv, "exec", *COMMON_EXEC, "-"]

    @staticmethod
    def _stateless_prompt(context: RunContext) -> str:
        history = "\n".join(f"- {path.as_posix()}" for path in context.staged_history)
        source = (
            f"\nStaged source document: {context.staged_source.as_posix()}\n"
            if context.staged_source is not None
            else ""
        )
        return context.prompts.render(
            "stateless_codex", history=history or "- none", source=source, user_prompt=context.user_prompt
        )

    def parse_line(self, line: str) -> list[AgentEvent]:
        if not line.strip():
            return []
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return [AgentEvent("error", "Codex emitted malformed JSONL")]
        if not isinstance(event, dict):
            return [AgentEvent("error", "Codex emitted malformed JSONL")]

        event_type = event.get("type")
        if event_type == "thread.started":
            thread_id = event.get("thread_id")
            return [
                AgentEvent(
                    "init",
                    cli_session_id=thread_id if isinstance(thread_id, str) else None,
                )
            ]
        if event_type == "item.updated":
            return self._parse_cumulative(event.get("item"))
        if event_type in {"item.started", "item.completed"}:
            return self._parse_item(event_type, event.get("item"))
        if event_type == "turn.completed":
            usage = _usage_events(event.get("usage"))
            if not self._pending_message:
                return [AgentEvent("error", "Codex returned an empty result"), *usage]
            self._final = self._pending_message
            self._pending_message = None
            return [AgentEvent("result", self._final), *usage]
        if event_type == "error":
            return [self._error_event(event.get("message"), code=event.get("code"))]
        if event_type == "turn.failed":
            error = event.get("error")
            structured = error if isinstance(error, dict) else {}
            return [
                self._error_event(
                    structured.get("message"),
                    code=structured.get("code"),
                )
            ]
        if event_type == "turn.started":
            return []
        return [AgentEvent("warning", "Codex emitted an unknown event type")]

    def _parse_item(self, event_type: str, item: Any) -> list[AgentEvent]:
        if not isinstance(item, dict):
            return []
        item_type = item.get("type")
        if item_type in {"reasoning", "analysis"}:
            return []
        if item_type == "agent_message" and event_type == "item.completed":
            text = item.get("text")
            if not isinstance(text, str) or not text:
                return []
            events: list[AgentEvent] = []
            if self._pending_message is not None:
                events.append(AgentEvent("progress", "Codex is working"))
            self._pending_message = text
            return events

        events = self._flush_interim_message()
        if event_type == "item.started" and item_type == "command_execution":
            events.append(AgentEvent("progress", "Running a command"))
        elif event_type == "item.started" and item_type == "web_search":
            events.append(AgentEvent("progress", "Searching the web"))
        elif event_type == "item.completed" and item_type == "error":
            events.append(self._error_event(item.get("message"), code=item.get("code")))
        return events

    def _flush_interim_message(self) -> list[AgentEvent]:
        if self._pending_message is None:
            return []
        self._pending_message = None
        return [AgentEvent("progress", "Codex is working")]

    def _parse_cumulative(self, item: Any) -> list[AgentEvent]:
        if not isinstance(item, dict) or item.get("type") != "agent_message":
            return []
        text = item.get("text")
        if not isinstance(text, str) or not text:
            return []
        if not text.startswith(self._streamed_cumulative):
            return [AgentEvent("error", "Codex emitted non-append-only text")]
        delta = text[len(self._streamed_cumulative) :]
        self._streamed_cumulative = text
        return [AgentEvent("text_delta", delta)] if delta else []

    @staticmethod
    def _error_event(value: Any, *, code: Any = None) -> AgentEvent:
        """Sanitize a Codex error and classify it for the runner's fold."""

        message = CodexAdapter._safe_error(value)
        status = code if isinstance(code, int) and not isinstance(code, bool) else None
        category = classify_status_code(status)
        if category == "unknown":
            category = classify_text(message)
        return AgentEvent(
            "error",
            message,
            error_info=ProviderErrorInfo(category=category, status_code=status),
        )

    @staticmethod
    def _safe_error(value: Any) -> str:
        if not isinstance(value, str) or not value:
            return "Codex reported an error"
        return "".join(
            character
            for character in value[:2_000]
            if character >= " " or character == "\n"
        )

    def final_text(self) -> str:
        return self._final
