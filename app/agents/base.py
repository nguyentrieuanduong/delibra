"""Provider-neutral command and normalized event contracts."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from app.agents.errors import ProviderErrorInfo
from app.models import ContextReading, RateLimitReading, SessionConfig, TurnUsage
from app.prompts import BUILT_IN, Prompts

# Glob suffixes for a nested repository or Delibra folder at any depth below a
# writable place: denied to both CLIs (R1-S5, R2-S2-1, R2-S2-4).
NESTED_PRIVATE = ("/**/.git", "/**/.git/**", "/**/.delibra", "/**/.delibra/**")

EventKind = Literal[
    "init",
    "text_delta",
    "progress",
    "result",
    "warning",
    "error",
    "turn_usage",
    "context_usage",
    "rate_limit",
    # MCP step 1: a turn refused by the CLI's init check, the check's outcome, and a
    # Delibra tool call the CLI reported.
    "refuse",
    "verified",
    "mcp_call",
]


@dataclass(frozen=True)
class AgentEvent:
    """Allowlisted normalized data only; provider payloads never enter runtime events."""

    kind: EventKind
    text: str = ""
    cli_session_id: str | None = None
    # Set by adapters on "error" events so the runner can classify a failure from
    # provider structure rather than from prose. ProviderErrorInfo carries only
    # normalized scalars, preserving this class's contract.
    error_info: ProviderErrorInfo | None = None
    # Set on "turn_usage", "context_usage" and "rate_limit" events. All three
    # are typed records of allowlisted scalars, so none reintroduces a provider
    # payload.
    usage: TurnUsage | None = None
    context: ContextReading | None = None
    rate_limit: RateLimitReading | None = None
    # "verified": Delibra's server connected; "mcp_call": the call succeeded.
    ok: bool | None = None


@dataclass(frozen=True)
class DockerAccess:
    """Build-turn Docker: the one socket the sandbox allows, and the CLI's files."""

    socket: Path
    # Real directories of the docker binary and its plugins, granted read-only.
    cli_read_roots: tuple[Path, ...] = ()
    # Real directories holding docker-compose/docker-buildx (cliPluginsExtraDirs).
    plugin_dirs: tuple[Path, ...] = ()
    # Real directory of the docker binary, appended to PATH: Codex cannot read
    # /usr/local/bin, where Docker Desktop links it (spike S4, 2026-10-21).
    bin_dir: Path | None = None


@dataclass(frozen=True)
class CodingContext:
    """Shell capabilities for code-execution turns in chat and Auto."""

    project_root: Path
    temp_dir: Path
    env_dir: Path
    env_tool: Literal["conda", "venv", "uv", "existing"]
    network_allowlist: tuple[str, ...]
    # System directories commands must read, granted read-only. Codex denies
    # `:root` reads, which hides the macOS developer tools that /usr/bin/git
    # shims to; Claude's sandbox already reads outside HOME.
    read_roots: tuple[Path, ...] = ()
    # A discussion with a Docker lease (design §6).
    docker: DockerAccess | None = None
    # Real directory of the server's `uv`, after the environment's bin on PATH.
    uv_dir: Path | None = None
    write_dirs: tuple[Path, ...] = ()
    write_files: tuple[Path, ...] = ()
    # Delibra's own notes about this turn's grants (not sent to the CLI).
    warnings: tuple[str, ...] = ()
    # The server's own PATH. The CLI process keeps it unchanged; only shell
    # commands get the environment's bin in front (R1-S1: an agent can write
    # the environment, so the CLI itself must never resolve anything there).
    base_path: str = ""


def model_option(model: str) -> list[str]:
    """`--model <model>`, or nothing: an empty model leaves the choice to the CLI."""

    return ["--model", model] if model else []


def build_command_environment(coding: CodingContext) -> dict[str, str]:
    """Variables the CLI process and its shell commands get, for both providers.

    Nothing here points into an agent-writable folder the CLI process would run
    from: the environment's PATH and prefix are `shell_only_environment`.
    The git and pip entries come from spike S1: with HOME unreadable, git
    aborts on ``~/.gitconfig`` (EPERM rather than EACCES) and pip's macOS
    trust-store lookup fails, while pip's bundled CA list works.
    """

    temp = coding.temp_dir.as_posix()
    environment = {
        "TMPDIR": temp,
        "PIP_CACHE_DIR": f"{temp}/pip-cache",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "XDG_CONFIG_HOME": f"{temp}/xdg",
        "PIP_USE_DEPRECATED": "legacy-certs",
    }
    if coding.uv_dir is not None:
        # HOME is unreadable, so uv's cache lives in the turn's temp dir, and a
        # missing interpreter must fail rather than download outside the list.
        environment["UV_CACHE_DIR"] = f"{temp}/uv-cache"
        environment["UV_PYTHON_DOWNLOADS"] = "never"
    if coding.docker is not None:
        # HOME is unreadable in the sandbox, so the CLI's config lives in the
        # turn's temp dir, written by the runner.
        environment["DOCKER_HOST"] = f"unix://{coding.docker.socket.as_posix()}"
        environment["DOCKER_CONFIG"] = f"{temp}/docker"
        environment["DOCKER_CLI_HINTS"] = "false"
    return environment


def shell_only_environment(coding: CodingContext) -> dict[str, str]:
    """Variables for shell commands only, never the CLI process (R1-S1).

    The environment's bin first, then uv's real directory, the server's PATH,
    and Docker's directory last (it shadows nothing; Codex cannot read
    /usr/local/bin, spike S4). Codex gets these through
    `shell_environment_policy.set`, Claude through a Delibra-owned
    `CLAUDE_ENV_FILE` it sources before each Bash command.
    """

    parts = [
        (coding.env_dir / "bin").as_posix(),
        *((coding.uv_dir.as_posix(),) if coding.uv_dir is not None else ()),
        *((coding.base_path,) if coding.base_path else ()),
        *(
            (coding.docker.bin_dir.as_posix(),)
            if coding.docker is not None and coding.docker.bin_dir is not None
            else ()
        ),
    ]
    prefix = "CONDA_PREFIX" if coding.env_tool == "conda" else "VIRTUAL_ENV"
    environment = {"PATH": ":".join(parts), prefix: coding.env_dir.as_posix()}
    if coding.uv_dir is not None:
        environment["UV_PROJECT_ENVIRONMENT"] = coding.env_dir.as_posix()
    return environment


# What the CLIs give a call when the turn may commit; app/code_tools.py adds up the longest one.
COMMIT_CALL_SECONDS = 180


@dataclass(frozen=True)
class McpLaunch:
    """Delibra's MCP server for one turn: its URL and the exact tool names offered."""

    url: str
    tools: tuple[str, ...]


@dataclass(frozen=True)
class RunContext:
    user_prompt: str
    resume_id: str | None
    resume_strategy: Literal["native", "stateless"]
    staged_history: list[Path]
    staged_source: Path | None
    workspace: Path = Path(".")
    writable_roots: tuple[Path, ...] = ()
    # Registered project directory, when it is safe to express in a provider
    # permission rule. None keeps reads confined to the workspace.
    project_root: Path | None = None
    # Present when this agent has code execution for the turn.
    coding: CodingContext | None = None
    # Delibra's per-turn instructions for chat turns (skills, notes). Sent on
    # the system channel, so the recorded user prompt stays what was typed.
    system_note: str = ""
    # Auto turns: a stateless prompt does not repeat the system text (AP1).
    system_once: bool = False
    # The user's global instruction (Settings), read for this turn; "" when
    # unset or the project switched it off. Sent on the system channel.
    global_instruction: str = ""
    # The turn's resolved prompt templates (project override, global, built-in).
    prompts: Prompts = BUILT_IN
    # Delibra's MCP server for this turn (MCP step 1); None: the turn uses files.
    mcp: McpLaunch | None = None
    # Whether the chat may go on in the session this turn makes. Only Pi is told: the other CLIs always make one.
    keep_session: bool = True
    # Pi only: Delibra's web tools are offered in this turn (PW).
    web: bool = False


def global_text(context: RunContext) -> str:
    """The global instruction as it is sent."""

    return context.global_instruction.rstrip()


def _global_section(context: RunContext) -> str:
    text = global_text(context)
    return f"{context.prompts.render('global_header')}\n{text}" if text else ""


def system_instructions(config: SessionConfig, context: RunContext) -> str:
    """Global instruction, role instructions, then the turn's system note; empty parts dropped."""

    return "\n\n".join(
        part
        for part in (_global_section(context), config.role_instructions, context.system_note)
        if part
    )


def stateless_prompt(config: SessionConfig, context: RunContext) -> str:
    """The request with the names of its staged files, for a turn without an earlier session."""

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


@dataclass(frozen=True)
class Command:
    argv: list[str]
    stdin: str


class AgentAdapter(Protocol):
    EFFORT_LEVELS: list[str]
    RESUME_AFTER_CONFIG_CHANGE: bool

    def build_command(self, config: SessionConfig, context: RunContext) -> Command: ...

    def parse_line(self, line: str) -> list[AgentEvent]: ...

    def final_text(self) -> str: ...
