"""Async subprocess lifecycle, durable round capture, and replayable run events."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager, nullcontext, suppress
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import time
from typing import TYPE_CHECKING, Any, Callable, Protocol, Sequence
from uuid import uuid4

from app.agents.base import (
    AgentAdapter,
    AgentEvent,
    CodingContext,
    Command,
    DockerAccess,
    McpLaunch,
    RunContext,
    build_command_environment,
    global_text,
    system_instructions,
    shell_only_environment,
)
from app.security import CODE_EXECUTION_HERE
from app.agents.codex import chat_instructions
from app.agents.pi import turn_note as pi_turn_note
from app.web_pages import Web
from app.web_tools import WebTurn
from app.agents.errors import CODEX_AUTH_MARKERS, classify_text, fold_categories
from app.auto import docker_note
from app.auto_agreement import parse_auto_verdict
from app.coding_env import checked_grants, developer_tools_dir
from app.nested_private import PrivateWatch
from app.docker_backend import DockerUnavailable, TurnLease, setup_owner, shown_reason, write_cli_config
from app.global_instruction import read_global_instruction
from app.config import Settings
from app.pass_prompts import PassPromptTemplateError, render_pass_prompt
from app.prompts import CODE_TOOLS_RESUMED, MARKING_WITHOUT_TOOL, PromptError, Prompts, load_prompts
from app.coding import CodingPolicyError, build_capable, docker_capable, read_guidance_files
from app.access_requests import (
    AccessRequest,
    CLEARED_CONTEXT,
    AccessTurn,
    clear_turn_spools,
    RequestStore,
    prepare_turn_spools,
    private_host_warnings,
    turn_spool_dirs,
    turn_spool_paths,
)
from app.change_report import Snapshot, diff, snapshot
from app.code_tools import CodeTools
from app.commit_requests import CommitTurn
from app.commit_requests import Scope as CommitScope
from app.download_store import project_download_excludes
from app.download_manager import DownloadManager, DownloadTurn, stray_file_warnings, turn_spool_notes
from app.download_tools import DownloadTools
from app import pi_sessions, request_channels
from app.live_questions import watch_spool
from app.download_rules import CONVERT_DIR, CONVERT_SPOOL, DOWNLOAD_SPOOL, DOWNLOADS_DIR
from app.questions import QUESTIONS_DIR, SPOOL_NAME, discard_entry, discard_spool
from app.models import (
    AutoQuotaOverride,
    AutoRunRecord,
    ContextReading,
    ContextSummaryArtifact,
    Project,
    RateLimitReading,
    RateLimitObservation,
    RoundRecord,
    RunKey,
    SessionConfig,
    SourceDescriptor,
    TimeoutExtensionRecord,
    TimeoutRecord,
    TurnUsage,
)
from app.note_tool import NoteTool
from app.notices import Notices, REPLY_SECONDS, never_raises, short
from app.notes import CHAT_NOTES_RUN, CHAT_MARKS_NAME, MARKS_NAME, chat_note_store, notes_prompt
from app.skill_folders import chat_skills_note, refresh_skill_folder, skill_folder, skill_index_path
from app.project_git import git_reserved
from app.code_execution import (
    CODEX_RESUME_WITH_PROFILE,
    CodeExecutionLocalOnly,
    GUIDANCE_DIR,
    CodeScope,
    code_execution_in_effect,
    code_scope,
    effective_hosts,
    files_supported,
    global_code_roots,
    guidance_entries,
    guidance_note,
    render_code_execution_note,
)
from app.health import kill_leftovers, probe_build_version
from app.model_servers import ModelServerError
from app.pi_launch import guard
from app.pi_sandbox import Launch, PiUnavailable, in_thread
from app.pi_turns import LISTENER_LOST, NO_LISTENER, PiTurns, ServerTurn, Unwanted, agreed, approve
from app.providers import traits
from app.platform_support import (
    admission_needed, current_system, docker_refusal, private_folders_unguarded, research_admission,
    turn_download_policy,
)
from app.storage import (
    CodexRolloutState,
    ConflictError,
    LockCoordinator,
    NotFoundError,
    OwnershipError,
    ProjectStore,
    RegistryStore,
    StorageError,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    ensure_owned_directory,
    first_unsafe_writable_root_character,
    merge_writable_roots,
    read_codex_rollout_state,
    read_latest_codex_rollout_state,
    safe_copy_file,
    utc_now,
    validate_id,
)
from app.turn_setup import (
    ChatTools, RoundFiles, SessionChoice, StagedInputs, TurnPlan, WriteWatch, choose_session, new_round,
)
from app.codex_quota import read_codex_account_rate_limits
from app.usage import UsageMonitor, quota_verdict
from app.workflow_requests import TurnRequests

if TYPE_CHECKING:
    from app.events import EventHub
    from app.mcp_endpoint import McpService, McpTurn


def _utc_now() -> datetime:
    return datetime.now(UTC)


LOGGER = logging.getLogger(__name__)
TERMINATE_GRACE_SECONDS = 5.0  # SIGTERM, then SIGKILL to the group
DEVELOPER_TOOLS_TTL_SECONDS = 300.0
# MCP step 2 (R11): a Claude turn without --safe-mode whose start-up check did not pass.
ISOLATION_REFUSED = "file requests were not processed: Claude's startup was refused"
# Review round 1: a Cancel or timeout before Claude's start-up report leaves isolation unknown.
ISOLATION_UNCHECKED = "file requests were not processed: the turn ended before Claude's startup check"
MCP_NO_INIT = (
    "Claude ended before its start-up report, so Delibra could not check what Claude loaded in a "
    "turn that uses Delibra tools; its output was not used."
)
# MCP step 2 (R16 round 2, F8): a Claude MCP chat whose setting is files again.
CLAUDE_CHANNEL_FILES = (
    "Claude's request channel is files now; this turn started a new native session from the saved history"
)
# The only variables a provider subprocess inherits from Delibra's environment;
# credentials such as ANTHROPIC_API_KEY never reach an agent (shared with the
# spikes and scripts/validate_clis.py so they run the CLIs the same way).
INHERITED_ENVIRONMENT = ("PATH", "HOME", "USER", "SHELL", "LANG", "LC_ALL", "TERM")


def inherited_environment() -> dict[str, str]:
    return {name: os.environ[name] for name in INHERITED_ENVIRONMENT if name in os.environ}


class SessionBusy(ConflictError):
    """A second run was requested for a session that is already running."""


class AdapterFactory(Protocol):
    def __call__(self, config: SessionConfig) -> AgentAdapter: ...


@dataclass(frozen=True)
class StreamEvent:
    event_id: int
    kind: str
    data: str = ""


@dataclass
class ActiveRun:
    key: RunKey
    project: Project
    store: ProjectStore
    config: SessionConfig
    record: RoundRecord
    adapter: AgentAdapter
    process: asyncio.subprocess.Process | None
    partial_path: Path
    output_path: Path
    completion: asyncio.Future[RoundRecord]
    started_monotonic: float
    deadline_monotonic: float
    hard_deadline_monotonic: float
    deadline_changed: asyncio.Event
    auto_request: AutoRunRequest | None = None
    compact: bool = False
    # A chat reply's turn-start notes view; None for Auto and compaction turns.
    chat_notes_seen: tuple[str, ...] | None = None
    # A chat turn on Delibra tools: the notes its calls marked read (step 3).
    note_tool: NoteTool | None = None
    resumed: bool = False
    # The effective writable roots (project-relative) this turn started with.
    # Roots may be saved mid-turn (design 2026-11-15), which resets the native
    # session on disk; finalize must not write the old id back.
    start_roots: tuple[str, ...] | None = None
    # A chat reply's Delibra downloads turn; None when downloads are off.
    download_turn: DownloadTurn | None = None
    download_ended: bool = False
    # A code-execution turn's access requests (P2), and their spool watch.
    access_turn: AccessTurn | None = None
    access_watch: tuple[asyncio.Event, asyncio.Task[None]] | None = None
    # The change report (P2): the scope snapshotted at turn start, and the result.
    change_scope: tuple[tuple[Path, ...], tuple[Path, ...], tuple[Path, ...]] | None = None
    changes_before: Snapshot | None = None
    changes: dict[str, Any] | None = None
    # Its commit requests (P2), executed by Delibra as they land.
    commit_turn: CommitTurn | None = None
    commit_watch: tuple[asyncio.Event, asyncio.Task[None]] | None = None
    # On Delibra's tools (MCP step 4): the same two turns, reached by calls instead of files.
    code_tools: CodeTools | None = None
    # A turn with a shell (code execution or build): its process group is
    # killed when the turn ends, so nothing it started outlives it (R1-S4).
    shell: bool = False
    # The nested .git/.delibra entries below the turn's writable places before it
    # started; new ones are renamed aside when it ends (R3-S2-4).
    private_watch: PrivateWatch | None = None
    # P4: the Docker lease this turn releases when it ends.
    docker_lease: TurnLease | None = None
    task: asyncio.Task[None] | None = None
    captured: bytearray = field(default_factory=bytearray)
    stderr_tail: bytearray = field(default_factory=bytearray)
    errors: list[str] = field(default_factory=list)
    error_categories: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    cli_session_id: str | None = None
    # Captured unconditionally and never adopted for native resume: Codex quota
    # lives in the thread's own rollout, and every Auto turn -- exactly where
    # pause decisions matter -- discards the resumable session id.
    provider_thread_id: str | None = None
    # MCP step 1: the CLI's init check refused the turn, and the stop that follows.
    refused: bool = False
    # MCP: the turn's registered Delibra tools (Auto's from its request, a chat's own); None: files.
    mcp_turn: McpTurn | None = None
    # The request channel this turn used ("files" | "mcp"), recorded with a new native session (R16).
    request_channel: str = "files"
    # Claude MCP turns (no --safe-mode): "pending" until the init check, then "clean" (file
    # requests are processed) or "refused" (none are, R11). "none": no check applies.
    isolation: str = "none"
    isolation_settled: bool = False
    stopping: asyncio.Task[None] | None = None
    usage: TurnUsage | None = None
    context_reading: ContextReading | None = None
    cancel_requested: bool = False
    # Pi: it waits for a place on its model server, or gets ready to start there; `unwanted` ends that.
    waiting: bool = False
    own_limit: bool = False  # its server has a time limit of its own, which later turns of a run get too
    unwanted: asyncio.Event = field(default_factory=asyncio.Event)
    timeout_claimed: bool = False
    finalized: bool = False
    next_event_id: int = 1
    replay: deque[StreamEvent] = field(default_factory=deque)
    replay_bytes: int = 0
    subscribers: set[asyncio.Queue[StreamEvent | None]] = field(default_factory=set)


@dataclass(frozen=True)
class CompletedRun:
    record: RoundRecord
    events: tuple[StreamEvent, ...]
    snapshot: str


@dataclass(frozen=True)
class TimeoutExtensionResult:
    timeout: TimeoutRecord
    max_addition_seconds: int
    auto_id: str | None = None


@dataclass(frozen=True)
class WorkflowTurn:
    """One turn of a workflow task. It runs as a chat reply does (skills, downloads, code
    execution, access and commit requests), with the workflow's material staged for it."""

    run_id: str
    phase: str
    # The prompt, given the staged material's path; ignored without material.
    prompt: Callable[[str], str]
    # The saved material and its digest; None when a chat goes on in its own session.
    context: Path | None
    context_sha256: str | None
    # Called under the launch locks, after the last wait and before the round exists: raises when
    # what the agent or the run may do has changed since the turn got its slot.
    check: Callable[[ProjectStore, SessionConfig], None]
    # Its questions, forms and plan changes; None when the turn has none to send.
    requests: TurnRequests | None = None
    # The files its material names for reading, relative to the project folder.
    files: tuple[str, ...] = ()
    # Pi: the address the role's work may go to, read when it is needed, since another task may have changed it; and
    # what saves a new one with the run, before anything is sent there.
    address: Callable[[], str] | None = None
    moved: Callable[[str], None] | None = None

    def shown_files(self, project: Path) -> tuple[Path, ...]:
        """For an agent that may open only what it is told of."""

        view = self.requests.view if self.requests is not None else None
        return tuple(project / file for file in self.files) + ((view,) if view is not None else ())


@dataclass(frozen=True)
class RunRequest:
    prompt: str
    source: SourceDescriptor | None = None
    retry_of: int | None = None
    force_stateless: bool = False
    # A chat access continuation: the round whose work it continues. Refused once
    # Clear context retired that round (checked under the session lock).
    continues_round: int | None = None
    expected_source_sha256: str | None = None
    auto: AutoRunRequest | None = None
    compact: bool = False
    # P4: a chat reply's Docker lease (taken before the locks), or why it has none.
    docker_lease: TurnLease | None = None
    docker_warning: str | None = None
    # False when a network client asked: checked again under the session lock
    # against the agent's current flag (R1-R7; the route's check may be stale).
    local: bool = True
    workflow: WorkflowTurn | None = None

    @property
    def has_workflow_material(self) -> bool:
        return self.workflow is not None and self.workflow.context is not None

    @property
    def requests(self) -> TurnRequests | None:
        return None if self.workflow is None else self.workflow.requests


@dataclass(frozen=True)
class AutoRunRequest:
    auto_id: str
    phase: str
    cycle: int | None
    position: int
    context_source: Path
    context_root: Path
    context_sha256: str
    execution_prompt: str
    initial_timeout_seconds: int
    preserve_native_session: bool
    ignore_returned_session: bool
    # P4: the turn's Docker lease, taken by AutoManager before the locks.
    docker_lease: TurnLease | None = None
    # Discussion turns of a participant whose code execution is in effect; the
    # scope is the one the turn's Code execution note names.
    code_execution: bool = False
    code_scope: CodeScope | None = None
    # MCP step 1: the turn's registered Delibra tools; None when it uses files.
    mcp_turn: McpTurn | None = None
    # MCP step 4: its access and commit tools, opened by the runner; None when they use files.
    code_tools: CodeTools | None = None
    # The turn's fixed rules, for the system prompt (AP1).
    system_rules: str = ""


# Linux: one argument, its ending NUL included (MAX_ARG_STRLEN).
LINUX_ARGUMENT_BYTES = 128 * 1024


def check_arguments(argv: Sequence[str]) -> None:
    """Refuse a system text the CLI could not be started with, as it is finally encoded."""

    if current_system().startswith("linux") and any(
        len(os.fsencode(item)) + 1 > LINUX_ARGUMENT_BYTES for item in argv
    ):
        raise StorageError(
            "The agent's instructions are too long to start its CLI on Linux (128 KiB); "
            "shorten the global instruction, the role instructions or the changed prompts")


def system_record(config: SessionConfig, context: RunContext) -> str:
    """An Auto turn's system text, for its round. The global instruction is this machine's
    alone, and rounds are shown to LAN clients: only its size and digest are kept."""

    text = global_text(context).encode("utf-8")
    first = (
        f"Global instruction: {len(text)} bytes, sha256 {sha256(text).hexdigest()} (its text is not kept here)"
        if text else "Global instruction: none"
    )
    # The adapter's own text, without the global instruction.
    build = chat_instructions if config.agent == "codex" and context.coding is None else system_instructions
    rest = build(config, replace(context, global_instruction=""))
    return "\n\n".join(part for part in (first, rest) if part) + "\n"


def _files_allowed(active: ActiveRun) -> bool:
    """Whether this turn's file requests (access, commit, note marks) may be processed (R11)."""

    return active.isolation in ("none", "clean")


class RunManager:
    def __init__(
        self,
        *,
        registry: RegistryStore,
        locks: LockCoordinator,
        settings: Settings,
        adapter_factory: AdapterFactory,
        final_writer: Callable[[Path, str], None] = atomic_write_text,
        usage_monitor: UsageMonitor | None = None,
        quota_clock: Callable[[], datetime] = _utc_now,
        codex_executable: str = "codex",
        provider_commands: dict[str, str] | None = None,
    ) -> None:
        self.registry = registry
        self.locks = locks
        self.settings = settings
        self.adapter_factory = adapter_factory
        self.final_writer = final_writer
        self.usage = usage_monitor or UsageMonitor(settings=settings)
        self._quota_clock = quota_clock
        self._codex_executable = codex_executable
        # The CLIs code-execution replies check against CODE_EXECUTION_VERIFIED_VERSIONS.
        self._provider_commands = provider_commands or {
            "claude": "claude", "codex": codex_executable,
        }
        # The last *attempt* to read Codex quota, and the task doing so.
        self._codex_quota_read_at: datetime | None = None
        self._codex_quota_task: asyncio.Task[None] | None = None
        self._active: dict[RunKey, ActiveRun] = {}
        self._completed: dict[RunKey, CompletedRun] = {}
        self._discard_tasks: set[asyncio.Task[None]] = set()
        self._developer_tools_cache: tuple[Path | None, float] | None = None
        # Set by the app; chat replies get Delibra downloads only when present.
        self.downloads: DownloadManager | None = None
        # Set by the app (MCP step 2): chat replies may request downloads through its tools.
        self.mcp: McpService | None = None
        self.web: Web | None = None  # web search and pages for Pi agents, set by the app
        self.events: EventHub | None = None  # the page channel, set by the app
        self.notices: Notices | None = None  # what the user is told about, set by the app
        # Set by the app (P4): code-execution chat replies lease the project's
        # Docker VM through it, and every turn holding a lease releases it here.
        self.docker: Any | None = None
        # Set by the app: the turns of Pi agents on the user's model servers.
        self.pi: PiTurns | None = None
        # One commit at a time per project (P2 commit requests).
        self._commit_locks: dict[str, asyncio.Lock] = {}

    def has_active_project(self, project_id: str) -> bool:
        validate_id(project_id, "project id")
        return any(key.project_id == project_id for key in self._active)

    @staticmethod
    def _display_deadline_after(seconds: int) -> str:
        return (
            datetime.now(UTC) + timedelta(seconds=seconds)
        ).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _extend_display_deadline(value: str, seconds: int) -> str:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (parsed + timedelta(seconds=seconds)).isoformat().replace(
            "+00:00",
            "Z",
        )

    async def start(
        self,
        project_id: str,
        session_id: str,
        prompt: str,
        *,
        source: SourceDescriptor | None = None,
        local: bool = True,
        force_stateless: bool = False,
        continues_round: int | None = None,
    ) -> RunKey:
        session_ids = [session_id]
        if source is not None:
            if (
                source.type != "pass"
                or not isinstance(source.from_session, str)
                or not isinstance(source.from_round, int)
                or source.from_round < 1
            ):
                raise StorageError("pass source descriptor is invalid")
            session_ids.append(source.from_session)
        lease, warning = await self._chat_docker_lease(project_id, session_id, local=local)
        try:
            async with self.locks.registry_project_sessions(project_id, session_ids):
                return await self._start_locked(
                    project_id,
                    session_id,
                    RunRequest(prompt=prompt, source=source, local=local, force_stateless=force_stateless,
                               continues_round=continues_round, docker_lease=lease, docker_warning=warning),
                )
        finally:
            await self.release_setup_lease(lease)

    async def start_workflow_turn(
        self, project_id: str, session_id: str, turn: WorkflowTurn, *, local: bool
    ) -> RunKey:
        """Start one turn of the executing workflow. The workflow manager has already waited for
        a free slot, so the project's other workflow turns may be running."""

        lease, warning = await self._chat_docker_lease(project_id, session_id, local=local, workflow=turn.run_id)
        try:
            async with self.locks.registry_project_sessions(project_id, [session_id]):
                return await self._start_locked(
                    project_id, session_id,
                    RunRequest(prompt=turn.prompt(""), workflow=turn, local=local,
                               docker_lease=lease, docker_warning=warning),
                )
        finally:
            await self.release_setup_lease(lease)

    async def release_setup_lease(self, lease: TurnLease | None) -> None:
        """The turn setup's release: only while no registered turn owns the lease."""

        if lease is not None and not lease.transferred:
            await lease.release()

    async def _chat_docker_lease(
        self, project_id: str, session_id: str, *, local: bool, workflow: str | None = None
    ) -> tuple[TurnLease | None, str | None]:
        """Docker for a code-execution chat reply, leased before the locks (a cold
        start may take minutes). A failure runs the reply without Docker."""

        if self.docker is None:
            return None, None
        store = ProjectStore(self.registry.get(project_id))
        config = store.load_session(session_id)
        policy = store.coding_policy().docker
        if not (local and config.code_execution and policy.enabled and code_execution_in_effect(store, config)):
            return None, None
        version = await self.cli_version(config.agent)
        if not docker_capable(config.agent, version):
            found = version if version is not None else "(version probe failed)"
            return None, f"Docker unavailable: {config.agent} CLI {found} is not verified for Docker"
        refusal = docker_refusal() or await self.docker.backend_refusal(policy)
        if refusal is not None:
            return None, f"Docker unavailable: {refusal}"
        # A send that will be refused under the locks must not wait on a
        # cold start first (review round 1, LM2); the locked checks repeat these.
        self._require_chat_turn_possible(store, project_id, session_id, config, workflow)
        owner = setup_owner(project_id, session_id)
        try:
            access, state = await self.docker.lease(project_id, store.project_path, policy, owner=owner)
        except DockerUnavailable as exc:
            return None, f"Docker unavailable: {shown_reason(exc)}"
        except Exception as exc:  # the reply still runs, without Docker
            LOGGER.exception("Docker lease failed for %s/%s", project_id, session_id)
            return None, f"Docker unavailable: {type(exc).__name__}"
        return TurnLease(owner, access, state, controller=self.docker, project_root=store.project_path), None

    def _require_chat_turn_possible(
        self, store: ProjectStore, project_id: str, session_id: str, config: SessionConfig,
        workflow: str | None = None,
    ) -> None:
        """Lock-free: the refusals `_start_locked` would give a manual turn."""

        self._require_turn_owner(store, config, workflow)
        if config.status == "running" or any(
            key.project_id == project_id and key.session_id == session_id for key in self._active
        ):
            raise SessionBusy("session already has a running agent")

    @staticmethod
    def _require_turn_owner(store: ProjectStore, config: SessionConfig, workflow: str | None) -> None:
        """A workflow's turns need its reservation and its own sessions; every other turn needs a
        project without Auto or a workflow, and one of the project's agents."""

        if workflow is None:
            store.require_auto_inactive()
            if config.workflow is not None:
                raise ConflictError("This conversation belongs to a workflow; use the workflow page")
            return
        store.require_workflow_owner(workflow)
        if config.workflow is None or config.workflow.run_id != workflow:
            raise ConflictError("The agent does not belong to this workflow run")

    async def clear_context(self, project_id: str, session_id: str) -> SessionConfig:
        """Retire every round and the native session in one write.

        Synchronous and provider-free. It commits under the same locks a turn
        would take, so no prompt can start in the gap and no in-flight
        finalization can overwrite the boundary with a stale config.
        """

        async with self.locks.registry_project_sessions(project_id, [session_id]):
            store = ProjectStore(self.registry.get(project_id))
            store.require_auto_inactive()
            config = self._require_quiescent(store, project_id, session_id)
            self._retire_context(store, config)
            return config

    def require_all_quiescent_locked(
        self, store: ProjectStore, project_id: str
    ) -> list[SessionConfig]:
        """Every agent's config, or SessionBusy if any is running. Writes nothing.

        The caller holds registry_project_sessions over the project and
        every one of its sessions.
        """

        store.require_auto_inactive()
        return [
            self._require_quiescent(store, project_id, session.id)
            for session in store.list_sessions()
        ]

    def clear_contexts_locked(self, store: ProjectStore, project_id: str) -> int:
        """Clear context for every agent, or none: all are checked first."""

        configs = self.require_all_quiescent_locked(store, project_id)
        for config in configs:
            self._retire_context(store, config)
        return len(configs)

    def _retire_context(self, store: ProjectStore, config: SessionConfig) -> None:
        config.context_baseline_round = store.allocate_round(config.id) - 1
        config.context_summary = None
        # The native session is what would otherwise re-supply the context
        # just retired, and the observation describes a window that is gone.
        config.cli_session_id = None
        config.context_observation = None
        store.save_session(config)
        self._forget_pi_chat(store, config)

    def _forget_pi_chat(self, store: ProjectStore, config: SessionConfig) -> None:
        """Pi's own chat file still holds what was just cleared or replaced by a summary."""

        if traits(config.agent).model_server:
            pi_sessions.forget(self.settings.home, project=store.project.id, agent=config.id)

    async def compact(self, project_id: str, session_id: str) -> RunKey:
        """Replace this session's unretired rounds with one summary of them."""

        async with self.locks.registry_project_sessions(project_id, [session_id]):
            return await self._start_locked(
                project_id,
                session_id,
                # Neither CLI compacts non-interactively, so the summarization
                # request is Delibra's own `compact` prompt, rendered per turn in
                # _start_locked; the staged snapshot arrives through the same
                # untrusted-history framing every stateless turn uses.
                RunRequest(prompt="", compact=True),
            )

    def _require_quiescent(
        self,
        store: ProjectStore,
        project_id: str,
        session_id: str,
    ) -> SessionConfig:
        config = store.load_session(session_id)
        if config.workflow is not None:
            raise ConflictError("This conversation belongs to a workflow; use the workflow page")
        if config.status == "running" or any(
            key.project_id == project_id and key.session_id == session_id
            for key in self._active
        ):
            raise SessionBusy("session already has a running agent")
        return config

    async def start_auto_locked(
        self,
        project_id: str,
        session_id: str,
        request: AutoRunRequest,
    ) -> RunKey:
        """Start one reservation-owned Auto turn while the caller holds its locks."""

        return await self._start_locked(
            project_id,
            session_id,
            RunRequest(prompt=request.execution_prompt, auto=request),
        )

    def _validate_auto_request(
        self,
        store: ProjectStore,
        config: SessionConfig,
        request: AutoRunRequest,
    ) -> AutoRunRecord:
        validate_id(request.auto_id, "Auto run id")
        record = store.require_auto_owner(request.auto_id)
        if request.phase not in {"preparation", "discussion", "compaction"}:
            raise StorageError("Auto phase is invalid")
        # Build runs' compaction turns stay ordinary: the summarizer needs no shell.
        code_on = (
            record.kind == "discussion"
            and request.phase == "discussion"
            and code_execution_in_effect(store, config)
        )
        if request.code_execution != code_on:
            raise StorageError("Auto code execution flag does not match the participant")
        expected_status = (
            "preparing" if request.phase == "preparation" else "discussing"
        )
        if (
            record.status != expected_status
            or record.stop_requested
            # A parked graceful stop lets the live turn finish but must never
            # let a new one start, whichever path reaches this validator.
            or record.stop_after_turn
        ):
            raise ConflictError("Auto run is not ready for this phase")
        if (
            record.active_key is not None
            or record.active_timeout is not None
        ):
            raise ConflictError("Auto run already has an active turn")
        if type(request.position) is not int or not (
            0 <= request.position < len(record.participants)
        ):
            raise ConflictError("Auto next participant changed")
        if (
            request.phase != "compaction"
            and request.position != record.next_participant
        ):
            # A compaction may be spoken by any participant: the summarizer is
            # named in the run's policy and need not be the next speaker.
            raise ConflictError("Auto next participant changed")
        participant = record.participants[request.position]
        if (
            participant.session_id,
            participant.name,
            participant.agent,
            participant.model,
            participant.effort,
            participant.server,
        ) != (
            config.id,
            config.name,
            config.agent,
            config.model,
            config.effort,
            config.server,
        ):
            raise ConflictError("Auto participant configuration changed")
        if (
            type(request.preserve_native_session) is not bool
            or type(request.ignore_returned_session) is not bool
        ):
            raise StorageError("Auto native-session policy is invalid")
        if request.phase == "preparation":
            if request.cycle is not None:
                raise StorageError("Auto preparation request is invalid")
        elif (
            type(request.cycle) is not int
            or request.cycle < 1
            or request.cycle != record.current_cycle
        ):
            raise StorageError("Auto discussion request is invalid")
        if (
            type(request.initial_timeout_seconds) is not int
            or not 1 <= request.initial_timeout_seconds <= self.settings.max_run_timeout
        ):
            raise StorageError("Auto timeout budget is invalid")
        if re.fullmatch(r"[0-9a-f]{64}", request.context_sha256) is None:
            raise StorageError("Auto context digest is invalid")
        run_dir = store.auto_run_dir(request.auto_id).resolve(strict=True)
        if request.context_root.resolve(strict=True) != run_dir:
            raise OwnershipError("Auto context root is invalid")
        try:
            request.context_source.resolve(strict=True).relative_to(run_dir)
        except (OSError, ValueError) as exc:
            raise OwnershipError("Auto context source is invalid") from exc
        return record

    async def retry(
        self,
        project_id: str,
        session_id: str,
        round_n: int,
        *,
        local: bool = True,
    ) -> RunKey:
        async with self.locks.registry_project_sessions(project_id, [session_id]):
            project = self.registry.get(project_id)
            store = ProjectStore(project)
            record = self._retry_record(
                store.load_session(session_id),
                round_n,
            )
            discovered_source = (
                record.source.type,
                record.source.from_session,
            )
            source_session_id = (
                record.source.from_session
                if record.source.type == "pass"
                else None
            )

        session_ids = [session_id]
        if source_session_id is not None:
            session_ids.append(source_session_id)
        lease, warning = await self._chat_docker_lease(project_id, session_id, local=local)
        try:
            async with self.locks.registry_project_sessions(project_id, session_ids):
                project = self.registry.get(project_id)
                store = ProjectStore(project)
                record = self._retry_record(
                    store.load_session(session_id),
                    round_n,
                )
                current_source = (record.source.type, record.source.from_session)
                if current_source != discovered_source:
                    raise ConflictError("retry source changed during validation")
                if record.source.type == "pass":
                    retry_source = record.source
                    expected_source_sha256 = record.source.source_sha256
                else:
                    retry_source = None
                    expected_source_sha256 = None
                prompt = self._retry_prompt(store, session_id, round_n)
                return await self._start_locked(
                    project_id,
                    session_id,
                    RunRequest(
                        prompt=prompt,
                        source=retry_source,
                        retry_of=round_n,
                        force_stateless=True,
                        expected_source_sha256=expected_source_sha256,
                        local=local,
                        docker_lease=lease,
                        docker_warning=warning,
                    ),
                )
        finally:
            await self.release_setup_lease(lease)

    @staticmethod
    def _retry_record(config: SessionConfig, round_n: int) -> RoundRecord:
        record = next((item for item in config.rounds if item.n == round_n), None)
        if record is None:
            raise StorageError("retry round does not exist")
        if record.status != "error":
            raise ConflictError("only an error round can be retried")
        if record.source.type not in {"user", "pass"}:
            raise ConflictError("retry source type is unsupported")
        if record.source.type == "pass" and (
            not isinstance(record.source.from_session, str)
            or not isinstance(record.source.from_round, int)
            or record.source.from_round < 1
            or not isinstance(record.source.staged_file, str)
            or not record.source.staged_file
            or not isinstance(record.source.source_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", record.source.source_sha256)
        ):
            raise StorageError("retry source provenance is incomplete")
        return record

    @staticmethod
    def _retry_prompt(
        store: ProjectStore,
        session_id: str,
        round_n: int,
    ) -> str:
        prompt_path = store.rounds_dir(session_id) / f"round-{round_n:02d}.prompt.md"
        try:
            return prompt_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise StorageError("retry prompt is unavailable") from exc

    def replying(self, project_id: str, session_id: str) -> bool:
        """Whether the agent is mid-way through a chat reply (not Auto, not compaction)."""

        return any(
            key.project_id == project_id
            and key.session_id == session_id
            and active.auto_request is None
            and not active.compact
            and not active.finalized
            for key, active in self._active.items()
        )

    async def _chat_skills_note(
        self, store: ProjectStore, project_id: str, session_id: str, prompts: Prompts
    ) -> str:
        """Check the chat skills list on every send and name its index (design A).

        The folder is not rewritten while another turn of the project runs: that
        turn may be reading it. The caller holds the project lock, so no turn
        starts meanwhile.
        """

        others = any(
            key.project_id == project_id and key.session_id != session_id
            for key in self._active
        )
        snapshot = await asyncio.to_thread(
            refresh_skill_folder,
            store.root,
            "chat",
            store.chat_skills(),
            rewrite=not others,
        )
        return (
            chat_skills_note(skill_index_path(store.root, "chat"), prompts=prompts)
            if snapshot is not None
            else ""
        )

    async def cli_version(self, agent: str) -> str | None:
        """A fresh `--version` of the CLI this turn launches (never the health cache)."""

        executable = self._provider_commands.get(agent)
        return None if executable is None else await probe_build_version(agent, executable)

    async def _code_execution_scope(
        self, store: ProjectStore, config: SessionConfig
    ) -> CodeScope | None:
        """This agent's write scope when its code execution is in effect; None when the
        project or environment does not allow it (the agent card says why)."""

        if not code_execution_in_effect(store, config):
            return None
        version = await self.cli_version(config.agent)
        if not build_capable(config.agent, version):
            found = version if version is not None else "(version probe failed)"
            raise StorageError(
                f"{config.name}: code execution is not in effect "
                f"({config.agent} CLI {found} is not verified for code execution)."
            )
        roots = await asyncio.to_thread(global_code_roots, self.settings.home)
        reserved = await asyncio.to_thread(git_reserved, store.project_path)
        return code_scope(store, config, roots, reserved=reserved)

    async def _code_skills_note(
        self, store: ProjectStore, project_id: str, session_id: str, prompts: Prompts
    ) -> str:
        """The code-execution skills and guidance files, refreshed like chat's (design A)."""

        policy = store.coding_policy()
        try:
            guidance = await asyncio.to_thread(read_guidance_files, policy.guidance_files)
        except CodingPolicyError as exc:
            raise StorageError(f"Guidance file changed or is unavailable: {exc}") from exc
        others = any(
            key.project_id == project_id and key.session_id != session_id
            for key in self._active
        )
        snapshot = await asyncio.to_thread(
            refresh_skill_folder, store.root, "code", policy.guidance_skills,
            rewrite=not others, extra=guidance_entries(guidance),
        )
        parts = []
        if snapshot is not None and snapshot.index:
            parts.append(chat_skills_note(skill_index_path(store.root, "code"), prompts=prompts))
        folder = skill_folder(store.root, "code") / GUIDANCE_DIR
        # Named only when the copies are there: a refresh skipped while another
        # turn reads the folder leaves it as it was (R1-R10).
        if guidance and folder.is_dir():
            parts.append(guidance_note(folder))
        return " ".join(parts)

    async def _chat_channel(
        self, store: ProjectStore, config: SessionConfig, request: RunRequest, code_paths: CodeScope | None,
    ) -> tuple[request_channels.ChannelChoice, bool]:
        """A chat turn's request channel (MCP step 2, R15/R16), and whether its native session
        must start again because the channel it started with is gone.

        A resumed native chat keeps the channel its session started with (sticky); a Claude
        session never resumes on MCP once its setting is files (F8). The setting is read again
        after the version probe, the last await before the decision (round 3, F15)."""

        home = self.settings.home
        resuming = (bool(config.cli_session_id) and not request.force_stateless and not request.has_workflow_material
                    and not self._replays_code_chat(config, code_paths))
        sticky = (config.cli_session_channel or "files") if resuming else None
        wanted = request_channels.wanted_channel(home, config.agent, sticky=sticky)
        version = await self.cli_version(config.agent) if wanted == "mcp" else None
        wanted = request_channels.wanted_channel(home, config.agent, sticky=sticky)  # F15: after the await
        channel = request_channels.turn_channel(
            home, config.agent, version, listener_up=self.mcp is not None and self.mcp.available,
            wanted=wanted)
        fresh_native = sticky == "mcp" and channel.channel == "files"  # R16: its tools are gone
        if fresh_native and wanted == "files":
            channel = request_channels.ChannelChoice("files", CLAUDE_CHANNEL_FILES)
        return channel, fresh_native

    async def _start_locked(
        self,
        project_id: str,
        session_id: str,
        request: RunRequest,
    ) -> RunKey:
        registered: list[McpTurn] = []
        try:
            return await self._start_turn_locked(project_id, session_id, request, registered)
        except BaseException:
            # A chat's tools registered before its turn existed: the URL answers 404 from here.
            # Once the turn exists, its finalize forgets them (forget is idempotent).
            if self.mcp is not None:
                for turn in registered:
                    self.mcp.forget(turn)
            raise

    async def _start_turn_locked(
        self,
        project_id: str,
        session_id: str,
        request: RunRequest,
        registered: list[McpTurn],
    ) -> RunKey:
        """Admit, prepare, choose the session, register tools, stage, watch, record, launch."""

        project = self.registry.get(project_id)
        store = ProjectStore(project)
        config = store.load_session(session_id)
        auto_record = await self._admit_turn(store, project_id, session_id, config, request)
        if request.workflow is not None:
            # Before anything is created: the agent's access may have changed while the turn waited.
            request.workflow.check(store, config)
        # Re-creates flagged missing roots first (design 2026-11-09).
        writable_roots = store.prepare_session_writable_roots(session_id)
        start_roots = self._effective_roots(store, config)
        global_instruction, prompts = await self._turn_texts(store)
        if request.auto is None and traits(config.agent).usage_from_home:
            # One quota check per manual prompt, on the provider about to be
            # spent. Awaited, not scheduled: this is the moment a stale figure
            # would be acted on. Auto keeps its own pre-dispatch check.
            await self.refresh_codex_quota()
        plan = await self._prepare_code(store, session_id, config, request)
        if traits(config.agent).model_server:
            await self._prepare_server(store, session_id, config, plan, request.workflow, auto_record)
            if request.compact or request.auto is not None and request.auto.phase == "compaction":
                plan.server = replace(plan.server, web=False, no_web="")  # a summary needs no web
        if request.auto is None and not request.compact:
            await self._prepare_chat(store, project_id, session_id, config, request, prompts, plan)
        if request.workflow is not None:
            request.workflow.check(store, config)
        # Nothing may suspend from here to the registration: the listener state and the
        # setting that chose the channel are the ones registered (R15).
        workspace = store.workspace_dir(session_id)
        if plan.spools is not None:
            # Before the round exists, so a failure here orphans nothing.
            on_tools = request.auto.code_tools is not None if request.auto is not None else plan.channel.channel == "mcp"
            (clear_turn_spools if on_tools else prepare_turn_spools)(workspace)
        if request.requests is not None:
            request.requests.prepare(store.project_path, workspace, plan.channel.channel)
        round_n = store.allocate_round(session_id)
        if request.requests is not None:
            request.requests.begin(round_n)
        key = RunKey(project_id, session_id, round_n)
        session = choose_session(
            config, request, round_n, replay_code_chat=self._replays_code_chat(config, plan.code_paths),
            fresh_native=plan.fresh_native,
        )
        keep_session = not request.compact and (request.auto is None or not request.auto.ignore_returned_session)
        if session.forget_native:
            config.cli_session_id = None
        tools = self._register_chat_tools(store, project_id, session_id, config, round_n, plan, request.requests)
        if tools.turn is not None:
            registered.append(tools.turn)  # forgotten by _start_locked if setup fails
        mcp_turn = request.auto.mcp_turn if request.auto is not None else tools.turn
        staged = self._stage_inputs(store, session_id, config, request, round_n, session.strategy, prompts)
        coding_context = None
        if plan.code_paths is not None:
            coding_context = await self._build_coding_context(
                store, session_id,
                plan.docker_lease.access if plan.docker_lease is not None else None,
                scope_paths=plan.code_paths, config=config,
            )
        watch = await self._watch_writes(store, config, coding_context, writable_roots, workspace)
        if request.workflow is not None:
            # Again: nothing below waits before the CLI starts, so what is allowed now holds then.
            try:
                request.workflow.check(store, config)
            except Exception:
                self._cleanup_input_root(staged.root)
                raise
        context = RunContext(
            # Only the CLI gets the marking sentence: the saved prompt stays the user's own.
            user_prompt=(staged.prompt + self._marking_note(store, session_id, config, plan, session, tools)
                         + (CODE_TOOLS_RESUMED if tools.code is not None and session.strategy == "native"
                            and session.resume_id else "")),
            resume_id=session.resume_id,
            resume_strategy=session.strategy,
            staged_history=staged.history,
            staged_source=staged.source,
            workspace=workspace,
            writable_roots=writable_roots,
            project_root=(
                store.project_path
                if first_unsafe_writable_root_character(str(store.project_path)) is None
                else None
            ),
            coding=coding_context,
            system_note="\n\n".join(part for part in (
                plan.system_note if request.auto is None else request.auto.system_rules,
                pi_turn_note(plan.server.server.context, plan.server.web) if plan.server is not None else "") if part),
            system_once=request.auto is not None,
            global_instruction=global_instruction,
            prompts=prompts,
            mcp=McpLaunch(mcp_turn.url, tuple(mcp_turn.tools)) if mcp_turn is not None else None,
            keep_session=keep_session,
            web=plan.server is not None and plan.server.web,
        )
        try:
            adapter = self.adapter_factory(config)
            command = adapter.build_command(config, context)
            if plan.server is None:
                command = self._resolved(command)  # Pi's holds options only; its programs are known already
            check_arguments(command.argv)
        except Exception:
            self._cleanup_input_root(staged.root)
            raise
        # Looked up once, before the save: a lookup checks the folders and may fail, and a
        # saved round without an active turn would leave its agent busy.
        files = RoundFiles.of(store.rounds_dir(session_id), round_n)
        timeout = self._turn_timeout(store, request, plan)  # before the start time, which it may delay
        record = new_round(
            config, request, round_n, started_at=utc_now(), strategy=session.strategy, plan=plan, staged=staged,
            coding_warnings=coding_context.warnings if coding_context is not None else (),
            timeout=timeout,
        )
        self._save_new_round(
            store, config, record, key, files, staged, auto_record,
            system=system_record(config, context) if request.auto is not None else None)

        loop = asyncio.get_running_loop()
        started_monotonic = loop.time()
        active = ActiveRun(
            key=key,
            project=project,
            store=store,
            config=config,
            record=record,
            adapter=adapter,
            process=None,
            partial_path=files.partial,
            output_path=files.output,
            completion=loop.create_future(),
            started_monotonic=started_monotonic,
            deadline_monotonic=started_monotonic + record.timeout.initial_seconds,
            hard_deadline_monotonic=started_monotonic + self.settings.max_run_timeout,
            deadline_changed=asyncio.Event(),
            auto_request=request.auto,
            compact=request.compact,
            chat_notes_seen=plan.notes_seen,
            note_tool=tools.notes,
            code_tools=request.auto.code_tools if request.auto is not None else tools.code,
            resumed=session.resume_id is not None,
            warnings=list(record.warnings),
            start_roots=start_roots,
            shell=coding_context is not None,
            private_watch=watch.private,
            change_scope=watch.scope,
            changes_before=watch.before,
            download_turn=tools.downloads,
            mcp_turn=mcp_turn,
            request_channel="mcp" if mcp_turn is not None else "files",
            isolation="pending" if mcp_turn is not None and not mcp_turn.verified.is_set() else "none",
            waiting=plan.server is not None,
            own_limit=plan.server is not None and plan.server.server.timeout > 0,
        )
        self._active[key] = active
        if plan.docker_lease is not None:
            # From here the turn's finalize releases the lease (P4, Codex #4).
            active.docker_lease = plan.docker_lease
            plan.docker_lease.transferred = True
        try:
            if plan.server is not None:
                if active.download_turn is not None and self.downloads is not None:
                    self.downloads.begin_turn(active.download_turn)
                active.task = asyncio.create_task(
                    self._run_on_server(active, plan.server, command, context, request.workflow),
                    name=f"delibra-run-{session_id}-{round_n}")
            else:
                await self._spawn_and_supervise(
                    active, command, config, workspace, context,
                    spools=plan.spools, code_paths=plan.code_paths, auto_record=auto_record,
                )
        except BaseException:
            # The setup owns the turn until its supervisor task exists: no
            # process, watch or lease may outlive a failure or a cancel here.
            await self._abort_setup(active)
            raise
        return key

    async def _admit_turn(
        self, store: ProjectStore, project_id: str, session_id: str, config: SessionConfig, request: RunRequest,
    ) -> AutoRunRecord | None:
        """Refuse a turn that may not start now; an Auto turn's run record otherwise."""

        if not request.local and config.code_execution:
            raise CodeExecutionLocalOnly(CODE_EXECUTION_HERE)
        auto_record = None
        if request.auto is not None:
            auto_record = self._validate_auto_request(store, config, request.auto)
        else:
            self._require_turn_owner(store, config, request.workflow.run_id if request.workflow is not None else None)
        if config.status == "running" or any(
            key.project_id == project_id and key.session_id == session_id
            for key in self._active
        ):
            raise SessionBusy("session already has a running agent")
        if request.continues_round is not None and request.continues_round <= config.context_baseline_round:
            raise ConflictError(CLEARED_CONTEXT)
        # Ubuntu U1: on Linux only evidence-qualified providers run, checked before a round exists.
        if admission_needed():
            refusal = await research_admission(config.agent, await self.cli_version(config.agent))
            if refusal is not None:
                raise StorageError(f"{config.name}: {refusal}")
        return auto_record

    async def _turn_texts(self, store: ProjectStore) -> tuple[str, Prompts]:
        """The global instruction and the prompt templates, read per turn, so a Settings edit
        reaches the next turn, running Auto runs included (design 2026-11-03). An unreadable
        file refuses the turn without leaving a round behind."""

        global_instruction = (
            await asyncio.to_thread(read_global_instruction, self.settings.home)
            if store.use_global_instruction()
            else ""
        )
        try:
            prompts = await asyncio.to_thread(load_prompts, self.settings.home, store)
        except PromptError as exc:
            raise StorageError(str(exc)) from exc
        return global_instruction, prompts

    async def _prepare_code(
        self, store: ProjectStore, session_id: str, config: SessionConfig, request: RunRequest,
    ) -> TurnPlan:
        """The code-execution scope of a chat reply or an Auto discussion turn, and its Docker lease."""

        plan = TurnPlan()
        auto = request.auto
        if auto is not None:
            if auto.code_execution:
                # AutoManager checked the CLI before the turn.
                plan.code_paths = auto.code_scope if auto.code_scope is not None else code_scope(
                    store, config, global_code_roots(self.settings.home),
                    reserved=await asyncio.to_thread(git_reserved, store.project_path),
                )
        elif config.code_execution and not request.compact:
            # An unverified CLI refuses here, before a round exists.
            plan.code_paths = await self._code_execution_scope(store, config)
        if plan.code_paths is None:
            return plan
        plan.spools = turn_spool_paths(store.workspace_dir(session_id))
        # P4: the lease the setup took; used only by a turn whose code execution
        # is still in effect under the lock (otherwise the setup releases it).
        plan.docker_lease = auto.docker_lease if auto is not None else request.docker_lease
        if request.docker_warning:
            plan.docker_warnings.append(request.docker_warning)
        if plan.docker_lease is not None and plan.docker_lease.project_root != store.project_path:
            # Rebound during the setup: that VM shares the old path. The
            # setup releases the lease; the next turn's lease re-shares.
            plan.docker_lease = None
            plan.docker_warnings.append("Docker unavailable: the project moved while its Docker VM was starting")
        return plan

    async def _prepare_server(
        self, store: ProjectStore, session_id: str, config: SessionConfig, plan: TurnPlan, workflow: WorkflowTurn | None,
        run: AutoRunRecord | None,
    ) -> None:
        """Pi: its model server, the address its chat may go to, and whether its own session can go on."""

        plan.server = await self._server_turn(config, workflow, run)  # the run is saved with the round
        if config.cli_session_id and not await asyncio.to_thread(
                self.pi.session_kept, config, store.project.id, store.workspace_dir(session_id)):
            plan.fresh_native = True  # Pi would start an empty chat with that id, without an error

    async def _server_turn(
        self, config: SessionConfig, workflow: WorkflowTurn | None = None, run: AutoRunRecord | None = None,
        prepared: ServerTurn | None = None,
    ) -> ServerTurn:
        """`run`: the Auto run this is for. It keeps the address itself, and the caller saves it. `prepared`: what a turn
        that waited was made for."""

        if self.pi is None:
            raise StorageError("Pi agents are not available here")
        turn = await asyncio.to_thread(self.pi.ready, config)
        if prepared is not None:  # before the address: a turn that ends here approves none
            for name, one, other in (("model", prepared.model, turn.model),
                                     ("context size", prepared.server.context, turn.server.context)):  # its instructions name it
                if one != other:
                    raise StorageError(
                        f"{config.name}: the {name} of its server was changed while the turn waited; send it again")
            turn = replace(turn, web=prepared.web and turn.web, no_web=turn.no_web or prepared.no_web)
        if workflow is not None and workflow.address is not None:
            config.server_url = workflow.address()
        place = None
        if run is not None:
            place = next((n for n, item in enumerate(run.participants) if item.session_id == config.id), None)
        url = approve(config, turn.server, run.participants[place].server_url if place is not None else "")
        if workflow is not None and workflow.moved is not None and url != config.server_url:
            workflow.moved(url)
        if place is not None:
            run.participants[place] = replace(run.participants[place], server_url=url)
        config.server_url = url
        return turn

    async def approve_servers(
        self, store: ProjectStore, configs: Sequence[SessionConfig], run: AutoRunRecord | None = None,
    ) -> None:
        """Before a run: every Pi agent in it can work, and its material may go to its server. The caller holds the
        agents' locks; when one can't, none is changed. `run`: the Auto run that goes on, which has addresses of its own."""

        configs = [config for config in configs if traits(config.agent).model_server]
        before = [config.server_url for config in configs]
        for config in configs:
            await self._server_turn(config, run=run)
        for config, url in zip(configs, before, strict=True):
            if config.server_url != url:
                store.save_session(config)

    async def continue_on_server(self, project_id: str, session_id: str, shown: str) -> None:
        """The user agreed that this agent's chat goes to its server's new address."""

        async with self.locks.registry_project_sessions(project_id, [session_id]):
            store = ProjectStore(self.registry.get(project_id))
            config = self._require_quiescent(store, project_id, session_id)
            config.server_url = agreed(self.settings.home, config.server, config.server_url, shown)
            store.save_session(config)

    async def _prepare_chat(
        self, store: ProjectStore, project_id: str, session_id: str, config: SessionConfig, request: RunRequest,
        prompts: Prompts, plan: TurnPlan,
    ) -> None:
        """What a chat reply is told: skills or code execution, its notes, and downloads.
        The channel decision is the last thing awaited (R15)."""

        if plan.code_paths is None:
            skills_note = await self._chat_skills_note(store, project_id, session_id, prompts)
        else:
            skills_note = await self._code_skills_note(store, project_id, session_id, prompts)
        notes = chat_note_store(store, session_id)
        # Settles an earlier reply's credit before building this view.
        plan.notes_seen = notes.turn_start(
            session_id, {item.n: item.status for item in config.rounds}.get
        ).seen
        spool_notes: tuple[str, ...] = ()
        # MCP step 2: one channel decision per chat turn (R15), before anything reads it.
        turn_policy = turn_download_policy(store.coding_policy().downloads)
        transfers = self.downloads is not None and (turn_policy.enabled or turn_policy.convert)
        if transfers or request.requests is not None or plan.code_paths is not None:
            plan.channel, tools_gone = await self._chat_channel(store, config, request, plan.code_paths)
            plan.fresh_native = plan.fresh_native or tools_gone
        if plan.code_paths is not None:
            assert plan.spools is not None
            policy = store.coding_policy()
            skills_note = " ".join(part for part in (skills_note, render_code_execution_note(
                prompts, project=store.project_path,
                env=store.project_path / policy.env.dir, scope=plan.code_paths,
                hosts=effective_hosts(policy, config),
                request_spool=plan.spools.requests, requests_view=RequestStore(store).view_path,
                commit_spool=plan.spools.commits, commit_results=plan.spools.commit_results,
                tool=plan.channel.channel == "mcp",
            ) + (docker_note(plan.docker_lease.state.backend, prompts=prompts) if plan.docker_lease else "")) if part)
        if transfers:
            plan.download_policy = turn_policy
            spool_notes = turn_spool_notes(
                store.workspace_dir(session_id), turn_policy, agent=config.agent,
                code_execution=plan.code_paths is not None, prompts=prompts, channel=plan.channel.channel,
            )
        notes_note = notes_prompt(
            notes.view_path,
            live=True,
            marks_path=notes.marks_path,
            sent="to you in this conversation",
            overrides="the message",
            prompts=prompts,
            tool=plan.channel.channel == "mcp",
        ).strip()
        plan.system_note = "\n\n".join(
            part.strip() for part in (skills_note, notes_note, *spool_notes) if part.strip()
        )

    @staticmethod
    def _replays_code_chat(config: SessionConfig, code_paths: CodeScope | None) -> bool:
        """Spike gate: where Codex refuses `exec resume` with the profile, its
        code-execution replies always run from staged history."""

        return code_paths is not None and config.agent == "codex" and not CODEX_RESUME_WITH_PROFILE

    def _register_chat_tools(
        self, store: ProjectStore, project_id: str, session_id: str, config: SessionConfig, round_n: int,
        plan: TurnPlan, requests: TurnRequests | None,
    ) -> ChatTools:
        """Not async on purpose: nothing may run between the channel decision and this (R15)."""

        downloads = None if plan.download_policy is None else DownloadTurn(
            project_id=project_id, project_root=store.project_path, store_root=store.root,
            temp_dir=store.workspace_dir(session_id), auto_run=0, cycle=None, round_n=round_n,
            agent=session_id, agent_name=config.name, session_id=session_id,
            policy=plan.download_policy, convert=plan.download_policy.convert, channel=plan.channel.channel,
            prompts_loader=partial(load_prompts, self.settings.home, store),
        )
        if plan.channel.channel != "mcp":
            return ChatTools(downloads)
        assert self.mcp is not None
        notes = NoteTool(chat_note_store(store, session_id).store, CHAT_NOTES_RUN, session_id)
        tools = {"mark_notes_read": notes.tool(after=partial(self._publish_notes, project_id))}
        if downloads is not None:
            assert self.downloads is not None
            tools = {**DownloadTools(self.downloads, downloads).tools(), **tools}
        if requests is not None:
            tools.update(requests.tools())
        code = self.code_tools(project_id) if plan.code_paths is not None else None
        if code is not None:
            tools.update(code.tools())
        turn = self.mcp.register(
            project_name=store.project.name, agent_name=config.name, project_id=project_id,
            session_id=session_id, round_n=round_n, tools=tools,
            lock=partial(self.locks.project_sessions, project_id, [session_id]),
            verify_init=traits(config.agent).checks_tools_start,
        )
        if requests is not None:
            requests.mcp_turn = turn
        return ChatTools(downloads, turn, notes, code)

    def code_tools(self, project_id: str) -> CodeTools:
        """The access and commit tools of one code-execution turn, chat or Auto (MCP step 4)."""

        def publish() -> None:
            if self.downloads is not None:
                self.downloads.publish(project_id)  # the page channel carries access too

        return CodeTools(lambda: self._commit_locks.setdefault(project_id, asyncio.Lock()), publish)

    def _stage_inputs(
        self, store: ProjectStore, session_id: str, config: SessionConfig, request: RunRequest, round_n: int,
        strategy: str, prompts: Prompts,
    ) -> StagedInputs:
        """Copy what the turn reads into its own folder; a failure removes the folder again."""

        staged = StagedInputs(
            prompt=prompts.render("compact") if request.compact else request.prompt,
            record_source=SourceDescriptor(type="compact" if request.compact else "user"),
        )
        passes = request.auto is None and request.source is not None and request.expected_source_sha256 is None
        # The pass prompt is checked before any content is copied.
        source = self._render_pass(store, request, round_n, staged) if passes else None
        try:
            if request.auto is not None:
                self._stage_auto_context(store, session_id, round_n, request.auto, staged)
            elif request.has_workflow_material:
                assert request.workflow is not None
                self._stage_workflow_context(store, session_id, round_n, request.workflow, staged)
            elif request.compact:
                staged.root, staged.history = self._stage_compaction_input(store, config, round_n)
            elif strategy == "stateless":
                staged.root, staged.history = self._stage_history(store, config, round_n)
            if request.requests is not None:
                staged.prompt += request.requests.note(prompts)
            if request.auto is None and request.expected_source_sha256 is not None:
                self._stage_retry_source(store, session_id, round_n, request, staged)
            elif source is not None:
                self._stage_pass_source(store, session_id, round_n, source, staged)
        except Exception:
            self._cleanup_input_root(staged.root)
            raise
        return staged

    def _render_pass(
        self, store: ProjectStore, request: RunRequest, round_n: int, staged: StagedInputs,
    ) -> tuple[SessionConfig, int, Path]:
        assert request.source is not None
        source_config, source_path = self._pass_source(store, request.source)
        staged.source = Path("inputs") / f"round-{round_n:02d}" / "source.md"
        try:
            staged.prompt = render_pass_prompt(
                request.prompt,
                source_path=staged.source.as_posix(),
                source_session=source_config.name,
                source_round=request.source.from_round,
            )
        except PassPromptTemplateError as exc:
            raise StorageError(str(exc)) from exc
        return source_config, request.source.from_round, source_path

    def _stage_auto_context(
        self, store: ProjectStore, session_id: str, round_n: int, auto: AutoRunRequest, staged: StagedInputs,
    ) -> None:
        staged.root = self._create_input_root(store, session_id, round_n)
        staged.source = Path("inputs") / f"round-{round_n:02d}" / "auto-context.md"
        digest = safe_copy_file(
            auto.context_source, auto.context_root, store.workspace_dir(session_id) / staged.source, staged.root)
        if digest != auto.context_sha256:
            raise ConflictError("Auto context digest changed")
        staged.record_source = SourceDescriptor(
            type="auto", staged_file=staged.source.as_posix(), source_sha256=digest)
        staged.prompt = auto.execution_prompt

    def _stage_workflow_context(
        self, store: ProjectStore, session_id: str, round_n: int, workflow: WorkflowTurn, staged: StagedInputs,
    ) -> None:
        """Material for this turn only: the session's own history is not staged beside it."""

        assert workflow.context is not None and workflow.context_sha256 is not None
        staged.root = self._create_input_root(store, session_id, round_n)
        staged.source = Path("inputs") / f"round-{round_n:02d}" / "workflow-context.md"
        digest = safe_copy_file(
            workflow.context, store.root / "workflow-runs", store.workspace_dir(session_id) / staged.source, staged.root)
        if digest != workflow.context_sha256:
            raise ConflictError("The workflow material changed")
        staged.record_source = SourceDescriptor(
            type="workflow", staged_file=staged.source.as_posix(), source_sha256=digest)
        staged.prompt = workflow.prompt(staged.source.as_posix())

    def _stage_pass_source(
        self, store: ProjectStore, session_id: str, round_n: int, source: tuple[SessionConfig, int, Path],
        staged: StagedInputs,
    ) -> None:
        source_config, from_round, source_path = source
        assert staged.source is not None
        if staged.root is None:
            staged.root = self._create_input_root(store, session_id, round_n)
        digest = safe_copy_file(
            source_path, store.rounds_dir(source_config.id),
            store.workspace_dir(session_id) / staged.source, staged.root,
        )
        staged.record_source = SourceDescriptor(
            type="pass", from_session=source_config.id, from_round=from_round,
            staged_file=staged.source.as_posix(), source_sha256=digest,
        )

    def _stage_retry_source(
        self, store: ProjectStore, session_id: str, round_n: int, request: RunRequest, staged: StagedInputs,
    ) -> None:
        """A retried pass reads the same bytes: from the source round, or from the copy the
        failed round staged when the source agent is gone."""

        source = request.source
        if (
            source is None
            or source.type != "pass"
            or source.source_sha256 != request.expected_source_sha256
            or not source.staged_file
        ):
            raise StorageError("retry source provenance is incomplete")
        workspace = store.workspace_dir(session_id)
        try:
            source_config, source_path = self._pass_source(store, source, retry=True)
        except NotFoundError:
            source_path, source_root = workspace / source.staged_file, workspace
        else:
            source_root = store.rounds_dir(source_config.id)
        if staged.prompt.count(source.staged_file) != 1:
            raise ConflictError("retry source prompt has ambiguous staging provenance")
        if staged.root is None:
            staged.root = self._create_input_root(store, session_id, round_n)
        staged.source = Path("inputs") / f"round-{round_n:02d}" / "source.md"
        try:
            digest = safe_copy_file(source_path, source_root, workspace / staged.source, staged.root)
        except OwnershipError as exc:
            raise StorageError("retry source is unavailable") from exc
        if digest != request.expected_source_sha256:
            raise ConflictError("retry source no longer matches its recorded digest")
        staged.prompt = staged.prompt.replace(source.staged_file, staged.source.as_posix(), 1)
        staged.record_source = SourceDescriptor(
            type="pass", from_session=source.from_session, from_round=source.from_round,
            staged_file=staged.source.as_posix(), source_sha256=digest,
        )

    @staticmethod
    async def _watch_writes(
        store: ProjectStore, config: SessionConfig, coding: CodingContext | None, writable_roots, workspace: Path,
    ) -> WriteWatch:
        if coding is None:
            if not private_folders_unguarded(config.agent):
                return WriteWatch()
            return WriteWatch(await asyncio.to_thread(
                PrivateWatch.for_research, writable_roots, workspace, store.project_path))
        private = await asyncio.to_thread(PrivateWatch.start, coding, workspace)
        # The change report's "before" (P2); the environment folder is left out:
        # an install there is not the turn's work and would flood the report.
        scope = (coding.write_dirs, coding.write_files, (coding.env_dir,))
        return WriteWatch(private, scope, await asyncio.to_thread(snapshot, scope[0], scope[1], skip=scope[2]))

    @staticmethod
    def _marking_note(
        store: ProjectStore, session_id: str, config: SessionConfig, plan: TurnPlan, session: SessionChoice,
        tools: ChatTools,
    ) -> str:
        """A resumed chat whose session started on Delibra's tools, without them now, is told the
        marks file: its system instructions are a snapshot that names the tool."""

        if (
            plan.notes_seen is None or session.strategy != "native" or not session.resume_id
            or config.cli_session_channel != "mcp" or tools.notes is not None
        ):
            return ""
        return MARKING_WITHOUT_TOOL.format(marks=chat_note_store(store, session_id).marks_path.as_posix())

    def _turn_timeout(self, store: ProjectStore, request: RunRequest, plan: TurnPlan) -> TimeoutRecord:
        own = plan.server.server.timeout if plan.server is not None else 0
        seconds = (
            min(own, self.settings.max_run_timeout) if own
            else request.auto.initial_timeout_seconds
            if request.auto is not None
            else store.effective_turn_timeout_seconds(
                self.settings.run_timeout,
                maximum=self.settings.max_run_timeout,
            )
        )
        return TimeoutRecord(
            initial_seconds=seconds,
            effective_seconds=seconds,
            hard_cap_seconds=self.settings.max_run_timeout,
            deadline_at=self._display_deadline_after(seconds),
        )

    def _save_new_round(
        self, store: ProjectStore, config: SessionConfig, record: RoundRecord, key: RunKey, files: RoundFiles,
        staged: StagedInputs, auto_record: AutoRunRecord | None, *, system: str | None = None,
    ) -> None:
        """Save the round, and the Auto run that waits for it; a failure takes both back."""

        auto_state_persisted = False
        try:
            atomic_write_text(files.prompt, staged.prompt)
            if system is not None:
                atomic_write_text(files.system, system)
            atomic_write_text(files.partial, "")
            if auto_record is not None:
                auto_record.active_key = key
                auto_record.active_timeout = deepcopy(record.timeout)
                store.save_auto_run(auto_record)
                auto_state_persisted = True
            config.rounds.append(record)
            config.status = "running"
            store.save_session(config)
        except Exception:
            if auto_state_persisted and auto_record is not None:
                auto_record.active_key = None
                auto_record.active_timeout = None
                auto_record.status = "error"
                auto_record.terminal_reason = "failed to persist Auto round"
                try:
                    store.save_auto_run(auto_record)
                except Exception:
                    LOGGER.exception("Failed to roll back Auto state for %s", key)
            files.prompt.unlink(missing_ok=True)
            files.system.unlink(missing_ok=True)
            files.partial.unlink(missing_ok=True)
            self._cleanup_input_root(staged.root)
            raise

    async def _spawn_and_supervise(
        self,
        active: ActiveRun,
        command: Command,
        config: SessionConfig,
        workspace: Path,
        context: RunContext,
        *,
        spools,
        code_paths: CodeScope | None,
        auto_record: AutoRunRecord | None,
    ) -> None:
        """Spawn the CLI and hand the turn to its supervisor task (`_run_active`)."""

        key, store, auto_request = active.key, active.store, active.auto_request
        project_id, session_id, round_n = key.project_id, key.session_id, key.round_n
        if active.download_turn is not None and self.downloads is not None:
            # R9/R14: before the CLI starts, so no tool call arrives before its turn is begun.
            self.downloads.begin_turn(active.download_turn)
        try:
            environment = self._subprocess_environment(
                config, workspace, coding=context.coding, mcp=context.mcp is not None)
            active.process = await asyncio.create_subprocess_exec(
                *command.argv,
                cwd=workspace,
                env=environment,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=self.settings.stdout_line_limit + 1,
            )
        except (OSError, ValueError, StorageError) as exc:
            message = self._normalize_error(
                config.agent,
                f"failed to spawn agent: {exc}",
            )
            active.errors.append(message)
            await self._finalize_safely_locked(active, None)
            return

        if active.mcp_turn is not None:
            spawned = active.process
            # Calls are admitted only while the CLI itself runs (R3 B3): McpTurn.admits() reads
            # this at the HTTP entry and again under the lock, so there is no polling window.
            active.mcp_turn.alive = lambda: spawned.returncode is None

        if spools is not None:
            active.access_turn = AccessTurn(
                store, spools.requests, session_id=session_id,
                auto_run=auto_record.number if auto_record is not None else None,
                cycle=auto_request.cycle if auto_request is not None else None,
                round_n=round_n, global_roots=await asyncio.to_thread(global_code_roots, self.settings.home),
                on_saved=partial(self._access_asked, active, store),
            )
            if active.code_tools is None:
                active.access_watch = self._start_access_watch(project_id, active.access_turn)
            excluded = project_download_excludes(store)
            active.commit_turn = CommitTurn(
                store.project_path, spools.commits, spools.commit_results,
                scope=(
                    CommitScope(code_paths.dirs, code_paths.files, env_dir=store.coding_policy().env.dir,
                                excluded=excluded)
                    if excluded is not None and code_paths is not None
                    else None
                ),
                agent=config.name, auto_id=auto_request.auto_id if auto_request is not None else None,
                lock=self._commit_locks.setdefault(project_id, asyncio.Lock()),
            )
            if active.code_tools is None:
                active.commit_watch = self._start_commit_watch(active.commit_turn)
            else:
                active.code_tools.open(active.access_turn, active.commit_turn)
        active.task = asyncio.create_task(
            self._run_active(active, command.stdin),
            name=f"delibra-run-{session_id}-{round_n}",
        )

    async def _run_on_server(
        self, active: ActiveRun, turn: ServerTurn, command: Command, context: RunContext, workflow: WorkflowTurn | None,
    ) -> None:
        """The supervisor task of a Pi turn: wait for a place, check again, run Pi in its sandbox."""

        returncode = None
        waited = False

        def waits(before: int) -> None:
            nonlocal waited
            waited = True
            self._publish(active, "progress", f"Waiting for the model server: {before} before this turn")

        try:
            while active.waiting:
                url = turn.server.url
                async with self.pi.places.place(url, active.unwanted, waits):
                    turn, writable = await self._admit_again(active, workflow, turn, context.writable_roots)
                    if turn.server.url != url:
                        continue  # the address was changed meanwhile: its places are counted apart
                    while active.waiting and turn.server.url == url:  # again when something changed meanwhile
                        if turn.web and not self._web_up():
                            turn = replace(turn, web=False, no_web=NO_LISTENER)
                        if context.web and not turn.web:
                            command, context = self._without_web(active, turn, context)
                        made = turn
                        async with self._web_tools(active, turn) as tools:
                            launch = await self.pi.launch(
                                turn, active.store, active.config, command.argv, workspace=context.workspace, writable=writable,
                                keep_session=context.keep_session, resume_id=context.resume_id,
                                shown=workflow.shown_files(active.store.project_path) if workflow is not None else (),
                                tools_url=tools.url if tools is not None else "")
                            try:
                                if waited:
                                    await self._start_clock(active)
                                    waited = False
                                # Making any launch takes time, so it is decided here whether it may still start; nothing waits after it.
                                turn, _ = await self._admit_again(active, workflow, turn, context.writable_roots)
                                if tools is not None and turn.web and not self._web_up(tools):
                                    turn = replace(turn, web=False, no_web=LISTENER_LOST)
                                if (turn.server, turn.tools, turn.web) == (made.server, made.tools, made.web):
                                    returncode = await self._run_pi(active, turn, launch, command.stdin, context.workspace, tools)
                            finally:
                                await in_thread(None, launch.remove)
        except Unwanted:
            pass
        except asyncio.CancelledError:
            active.cancel_requested = True
        except (StorageError, PiUnavailable, ModelServerError, OSError) as exc:
            active.errors.append(str(exc))
        except Exception as exc:
            LOGGER.exception("The Pi turn %s failed", active.key)
            active.errors.append(f"agent runner failed: {exc}")
        active.waiting = False
        await self._finalize(active, returncode)

    def _web_up(self, tools: McpTurn | None = None) -> bool:
        """Whether web tools can be offered, and those of a turn still are."""

        return (self.web is not None and self.mcp is not None and self.mcp.available
                and (tools is None or self.mcp.turn(tools.path) is tools))

    @asynccontextmanager
    async def _web_tools(self, active: ActiveRun, turn: ServerTurn) -> AsyncIterator[McpTurn | None]:
        """Delibra's web tools for one Pi turn, in Chat, Auto and workflows alike. Its other requests stay on files."""

        if not turn.web:
            yield None
            return
        assert self.web is not None and self.mcp is not None  # checked just before, and nothing waited since
        web = WebTurn(self.web)
        tools = self.mcp.register(
            project_name=active.project.name, agent_name=active.config.name, project_id=active.key.project_id,
            session_id=active.key.session_id, round_n=active.key.round_n, tools=web.tools(), lock=nullcontext)
        try:
            yield tools
            if active.process is not None and not (active.cancel_requested or active.timeout_claimed):  # else Pi never ran
                active.warnings.extend(tools.warnings())
        finally:
            self.mcp.forget(tools)  # the address answers 404 from here
            await web.end()

    def _without_web(self, active: ActiveRun, turn: ServerTurn, context: RunContext) -> tuple[Command, RunContext]:
        """The turn was made with the web tools, which it can't have any more: it goes on without them, and is told so."""

        size = turn.server.context  # as it was: a turn whose server has another one by now has ended
        context = replace(context, web=False, system_note=(
            context.system_note.removesuffix(pi_turn_note(size, True)) + pi_turn_note(size)))
        active.warnings.append(
            turn.no_web or "No web access in this turn: it was switched off for this agent while the turn waited")
        if active.auto_request is not None:
            files = RoundFiles.of(active.store.rounds_dir(active.key.session_id), active.key.round_n)
            atomic_write_text(files.system, system_record(active.config, context))
        command = active.adapter.build_command(active.config, context)
        check_arguments(command.argv)
        return command, context

    async def _admit_again(
        self, active: ActiveRun, workflow: WorkflowTurn | None, turn: ServerTurn, prepared: Sequence[Path],
    ) -> tuple[ServerTurn, tuple[Path, ...]]:
        """The wait may have been long: what the turn may use is decided now. The address comes last, so that a turn
        refused by what was checked before approves none. One accepted here stays approved, also if the turn then ends unsent.
        `prepared`: the writable folders the turn was made for."""

        store, config = active.store, active.config

        def check() -> None:
            if workflow is not None:
                try:
                    workflow.check(store, config)
                except Exception as exc:  # its own signals; there is a round now, so they end it
                    raise StorageError(str(exc) or f"What this agent may use was changed while {config.name} waited for the "
                                       "model server") from exc

        async with self.locks.project_sessions(active.key.project_id, [config.id]):
            if active.unwanted.is_set():
                raise Unwanted
            writable = store.prepare_session_writable_roots(config.id)
            check()
            if writable != tuple(prepared):
                raise StorageError(
                    f"{config.name}: the folders it may write were changed while the turn waited; send it again")
            run = store.require_auto_owner(active.auto_request.auto_id) if active.auto_request is not None else None
            approved, now = config.server_url, await self._server_turn(config, workflow, run, turn)
            try:
                if now.web:  # a workflow's agent may have lost it while the test result was read
                    check()
                    now = replace(now, web=config.web_access)
                if config.server_url != approved:
                    store.save_session(config)
                    if run is not None:
                        store.save_auto_run(run)
            except BaseException:
                config.server_url = approved  # saved again when the turn ends
                raise
            return now, writable

    async def _start_clock(self, active: ActiveRun) -> None:
        """After a wait: the time limit counts from here."""

        async with self.locks.project_sessions(active.key.project_id, [active.key.session_id]):
            if active.unwanted.is_set():
                raise Unwanted
            timeout = active.record.timeout
            now = asyncio.get_running_loop().time()
            active.deadline_monotonic = now + timeout.effective_seconds
            active.hard_deadline_monotonic = now + timeout.hard_cap_seconds
            timeout.deadline_at = self._display_deadline_after(timeout.effective_seconds)
            if active.auto_request is not None:
                auto_record = active.store.require_auto_owner(active.auto_request.auto_id)
                auto_record.active_timeout = deepcopy(timeout)
                active.store.save_auto_run(auto_record)
            active.store.save_session(active.config)

    async def _run_pi(
        self, active: ActiveRun, turn: ServerTurn, launch: Launch, prompt: str, workspace: Path, tools: McpTurn | None = None,
    ) -> int | None:
        active.process = await asyncio.create_subprocess_exec(
            *launch.argv, cwd=workspace, env=launch.env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=self.settings.stdout_line_limit + 1)
        active.waiting = False
        if tools is not None:
            process = active.process
            tools.alive = lambda: process.returncode is None
        self._publish(active, "timeout_extended", str(active.record.timeout.version))  # the page shows the time left now
        if active.unwanted.is_set():  # asked for while the process was being made
            await self._terminate(active)

        async def stop(reason: str) -> None:
            active.errors.append(reason)
            await self._terminate(active)

        guarding = asyncio.create_task(guard(active.process, stop))
        returncode = await self._supervise(active, prompt)
        await guarding
        ended = active.cancel_requested or active.timeout_claimed
        outcome = active.adapter.finished(None if ended else returncode, active.stderr_tail.decode("utf-8", "replace"))
        if outcome.error and not ended and not active.errors:
            active.errors.append(outcome.error)
        active.usage = outcome.usage
        if outcome.context_used is not None:
            active.context_reading = ContextReading(outcome.context_used, turn.server.context, "pi_last_answer")
        return returncode

    async def _abort_setup(self, active: ActiveRun) -> None:
        """Under the caller's locks: end a turn whose setup failed after it was
        registered, as its supervisor would (kill, stop watches, finalize)."""

        if active.task is not None or active.finalized:
            return
        process = active.process
        try:
            if process is not None:
                await self._terminate(active)
                if active.shell:
                    kill_leftovers(process.pid)
            for watch in (active.access_watch, active.commit_watch):
                if watch is not None:
                    # Cancelled, not drained: a harvest waits for the project
                    # lock this setup holds.
                    stop, task = watch
                    stop.set()
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            active.access_watch = active.commit_watch = None
            active.errors.append("the turn could not be started")
        finally:
            await self._finalize_safely_locked(active, process.returncode if process is not None else None)

    def _publish_notes(self, project_id: str) -> None:
        if self.events is not None:
            self.events.publish("notes", project_id)

    @staticmethod
    def _pass_source(
        store: ProjectStore,
        source: SourceDescriptor,
        *,
        retry: bool = False,
    ) -> tuple[SessionConfig, Path]:
        if source.from_session is None or source.from_round is None:
            raise StorageError("pass source descriptor is invalid")
        source_config = store.load_session(source.from_session)
        record = next(
            (item for item in source_config.rounds if item.n == source.from_round),
            None,
        )
        if record is None:
            if retry and source.from_round <= source_config.round_floor:
                raise ConflictError("retry source no longer matches its recorded digest")
            raise StorageError("source round does not exist")
        if record.status != "complete":
            raise ConflictError("only a complete round can be passed")
        source_path = (
            store.rounds_dir(source_config.id) / f"round-{source.from_round:02d}.md"
        )
        return source_config, source_path

    @staticmethod
    def _create_input_root(
        store: ProjectStore,
        session_id: str,
        round_n: int,
    ) -> Path:
        input_root = (
            store.workspace_dir(session_id) / "inputs" / f"round-{round_n:02d}"
        )
        ensure_owned_directory(input_root.parent, store.workspace_dir(session_id))
        try:
            input_root.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise ConflictError("round input staging path already exists") from exc
        except OSError as exc:
            raise StorageError("round input staging path is unavailable") from exc
        return input_root

    @staticmethod
    def _cleanup_input_root(input_root: Path | None) -> None:
        if input_root is not None:
            shutil.rmtree(input_root, ignore_errors=True)

    def _stage_history(
        self,
        store: ProjectStore,
        config: SessionConfig,
        round_n: int,
    ) -> tuple[Path, list[Path]]:
        completed = sorted(
            (
                record
                for record in config.rounds
                if record.status == "complete"
                # Retired by Clear or Compact: the summary, if any, stands in
                # for these, and re-staging them would undo the operation.
                and record.n > config.context_baseline_round
                and not (
                    record.auto is not None
                    and record.auto.phase in {"preparation", "compaction"}
                )
            ),
            key=lambda record: record.n,
            reverse=True,
        )
        selected: list[tuple[int, Path, Path, int]] = []
        omitted: list[int] = []
        total = 0
        rounds_dir = store.rounds_dir(config.id)
        # The summary is charged first and is mandatory: it is the only
        # remaining record of everything below the baseline, so a budget that
        # cannot hold it fails the turn rather than dropping it.
        summary = config.context_summary
        summary_bytes = b""
        if summary is not None:
            summary_bytes = store.load_context_summary(
                config.id,
                summary,
                self.settings.stateless_history_limit,
            )
            total = len(summary_bytes)
            if total > self.settings.stateless_history_limit:
                raise StorageError(
                    "context summary exceeds the stateless byte limit "
                    f"({total} > {self.settings.stateless_history_limit})"
                )
        for index, record in enumerate(completed):
            prompt = rounds_dir / f"round-{record.n:02d}.prompt.md"
            output = rounds_dir / f"round-{record.n:02d}.md"
            try:
                pair_size = prompt.stat().st_size + output.stat().st_size
            except OSError as exc:
                raise StorageError(f"history files unavailable for round {record.n}") from exc
            if index == 0 and total + pair_size > self.settings.stateless_history_limit:
                # The newest round is never omitted either, so a budget that
                # cannot hold both it and the summary is a failure, not a
                # silent choice between them.
                if summary is not None:
                    raise StorageError(
                        "context summary and the newest history round exceed the "
                        f"stateless byte limit ({total} + {pair_size} > "
                        f"{self.settings.stateless_history_limit})"
                    )
                raise StorageError("newest history round exceeds the stateless byte limit")
            if (
                len(selected) >= self.settings.stateless_round_limit
                or total + pair_size > self.settings.stateless_history_limit
            ):
                omitted.append(record.n)
                continue
            selected.append((record.n, prompt, output, pair_size))
            total += pair_size

        input_root: Path | None = None
        try:
            input_root = self._create_input_root(store, config.id, round_n)
            history_root = input_root / "history"
            history_root.mkdir(mode=0o700)
            staged: list[Path] = []
            if summary is not None:
                # First in the list, which is also chronologically honest: it
                # stands for everything older than the surviving rounds.
                destination = history_root / "summary.md"
                atomic_write_bytes(destination, summary_bytes)
                staged.append(
                    destination.relative_to(store.workspace_dir(config.id))
                )
            for number, prompt, output, _ in sorted(selected, key=lambda item: item[0]):
                for source in (prompt, output):
                    destination = history_root / source.name
                    safe_copy_file(source, rounds_dir, destination, history_root)
                    staged.append(destination.relative_to(store.workspace_dir(config.id)))
            manifest = {
                "format": "delibra-history/1",
                "round_limit": self.settings.stateless_round_limit,
                "byte_limit": self.settings.stateless_history_limit,
                "included_rounds": [item[0] for item in sorted(selected)],
                "omitted_rounds": sorted(omitted),
                "omission_reason": "round or byte budget" if omitted else None,
                "staged_bytes": total,
                # Recorded so an omission stays auditable against the boundary
                # that caused it, not just against the byte budget.
                "context_baseline_round": config.context_baseline_round,
                "summary_bytes": len(summary_bytes) if summary is not None else None,
                "summary_source_round": (
                    summary.source_round if summary is not None else None
                ),
            }
            atomic_write_json(history_root / "manifest.json", manifest)
            return input_root, staged
        except Exception:
            self._cleanup_input_root(input_root)
            raise

    def _compaction_snapshot(self, config: SessionConfig) -> list[RoundRecord]:
        """Every round a compaction must read, in order.

        Not the ordinary history builder: that one silently drops rounds once
        its budgets are hit, and advancing the baseline past a round nothing
        summarized would discard it permanently.
        """

        return sorted(
            (
                record
                for record in config.rounds
                if record.status == "complete"
                and record.n > config.context_baseline_round
                and not (
                    record.auto is not None
                    and record.auto.phase in {"preparation", "compaction"}
                )
            ),
            key=lambda record: record.n,
        )

    def _stage_compaction_input(
        self,
        store: ProjectStore,
        config: SessionConfig,
        round_n: int,
    ) -> tuple[Path, list[Path]]:
        rounds_dir = store.rounds_dir(config.id)
        summary = config.context_summary
        summary_bytes = b""
        if summary is not None:
            summary_bytes = store.load_context_summary(
                config.id,
                summary,
                self.settings.compact_input_limit,
            )
        total = len(summary_bytes)
        selected: list[tuple[int, Path, Path]] = []
        for record in self._compaction_snapshot(config):
            prompt = rounds_dir / f"round-{record.n:02d}.prompt.md"
            output = rounds_dir / f"round-{record.n:02d}.md"
            try:
                total += prompt.stat().st_size + output.stat().st_size
            except OSError as exc:
                raise StorageError(
                    f"history files unavailable for round {record.n}"
                ) from exc
            selected.append((record.n, prompt, output))
        if total > self.settings.compact_input_limit:
            # Rejected rather than reduced across several calls: multi-pass
            # costs extra provider calls and invents partial-failure states,
            # and Clear already exists as the escape hatch. What is not
            # acceptable is silently skipping rounds.
            raise StorageError(
                "compaction input exceeds its byte limit "
                f"({total} > {self.settings.compact_input_limit}); "
                "clear the context instead"
            )
        input_root: Path | None = None
        try:
            input_root = self._create_input_root(store, config.id, round_n)
            history_root = input_root / "history"
            history_root.mkdir(mode=0o700)
            staged: list[Path] = []
            workspace = store.workspace_dir(config.id)
            if summary is not None:
                destination = history_root / "summary.md"
                atomic_write_bytes(destination, summary_bytes)
                staged.append(destination.relative_to(workspace))
            for _, prompt, output in selected:
                for source in (prompt, output):
                    destination = history_root / source.name
                    safe_copy_file(source, rounds_dir, destination, history_root)
                    staged.append(destination.relative_to(workspace))
            atomic_write_json(
                history_root / "manifest.json",
                {
                    "format": "delibra-compaction/1",
                    "byte_limit": self.settings.compact_input_limit,
                    "included_rounds": [item[0] for item in selected],
                    "context_baseline_round": config.context_baseline_round,
                    "summary_bytes": len(summary_bytes) if summary else None,
                    "staged_bytes": total,
                },
            )
            return input_root, staged
        except Exception:
            self._cleanup_input_root(input_root)
            raise

    def _commit_compaction(self, active: ActiveRun) -> None:
        """Turn a completed compaction into the session's new context boundary.

        Runs inside ``_finalize_locked`` so the artifact, the new boundary and
        the round's own status all reach disk in the single existing
        ``save_session`` -- there is never a moment where the session is idle
        with a summary that nothing points at, or a boundary with no summary.
        """

        summary_text = active.adapter.final_text()
        body = summary_text.encode("utf-8")
        limit = self.settings.effective_compact_output_limit
        if len(body) > limit:
            raise StorageError(
                f"context summary exceeds its byte limit ({len(body)} > {limit})"
            )
        round_n = active.record.n
        store = active.store
        config = active.config
        context_dir = store.context_dir(config.id)
        ensure_owned_directory(context_dir, store.session_dir(config.id))
        relative = f"context/summary-{round_n:02d}.md"
        atomic_write_bytes(store.session_dir(config.id) / relative, body)
        config.context_summary = ContextSummaryArtifact(
            path=relative,
            sha256=sha256(body).hexdigest(),
            source_round=round_n,
            created_at=active.record.finished_at or utc_now(),
            model=active.record.model,
        )
        # The compaction round's own number retires the rounds it read and the
        # summarization exchange itself in one comparison.
        config.context_baseline_round = round_n
        # The next turn would otherwise resume natively and never stage the
        # summary at all, silently ignoring the compaction.
        config.cli_session_id = None
        config.context_observation = None

    async def _build_coding_context(
        self,
        store: ProjectStore,
        session_id: str,
        docker: DockerAccess | None = None,
        *,
        scope_paths: CodeScope,
        config: SessionConfig,
    ) -> CodingContext:
        """Recreate the turn's private temp dir and describe its capabilities.

        Runs under the session lock. The old temp dir is renamed aside and
        deleted off the event loop; AutoManager primes the developer-tools
        cache before acquiring this lock.
        """

        policy = store.coding_policy()
        root = self.settings.code_tmp_root
        ensure_owned_directory(root, self.settings.home)
        temp_dir = root / session_id
        if temp_dir.parent != root:
            raise StorageError("build temp directory escaped its root")
        if temp_dir.is_symlink():
            temp_dir.unlink()
        elif temp_dir.exists():
            discarded = root / f".discard-{uuid4().hex}"
            os.replace(temp_dir, discarded)
            self._discard_tree(discarded)
        temp_dir.mkdir(mode=0o700)
        if docker is not None:
            write_cli_config(temp_dir / "docker", docker.plugin_dirs)
        tools = await self.developer_tools()
        env_dir = store.project_path / policy.env.dir
        base_reads, uv_dir, grant_warnings = checked_grants(
            policy.env, store.project_path,
            (self.settings.home, *(
                Path(item.path) for item in self.registry.list_projects() if item.id != store.project.id
            )),
        )
        return CodingContext(
            project_root=store.project_path,
            temp_dir=temp_dir,
            env_dir=env_dir,
            # An adopted env may be conda; conda-meta/ is what marks one.
            env_tool=(
                "conda"
                if (env_dir / "conda-meta").is_dir()
                else policy.env.tool or "existing"
            ),
            network_allowlist=tuple(effective_hosts(policy, config)),
            # Amendment A2: /usr/bin/git shims into the developer tools. The
            # base interpreter and uv are read-only (Task 2b).
            read_roots=(
                *((tools,) if tools is not None else ()),
                *base_reads,
                *((uv_dir,) if uv_dir is not None else ()),
            ),
            docker=docker,
            uv_dir=uv_dir,
            warnings=grant_warnings,
            base_path=inherited_environment().get("PATH", ""),
            write_dirs=scope_paths.dirs,
            # A CLI whose spike failed the file-root gate gets directories only.
            write_files=(
                scope_paths.files
                if files_supported(config.agent)
                else ()
            ),
        )

    def _discard_tree(self, path: Path) -> None:
        task = asyncio.create_task(asyncio.to_thread(shutil.rmtree, path, ignore_errors=True))
        self._discard_tasks.add(task)
        task.add_done_callback(self._discard_tasks.discard)

    async def developer_tools(self) -> Path | None:
        """`xcode-select -p`, re-read at most every 5 minutes.

        Cached because it runs once per build turn; re-read because
        `xcode-select -s` can change it while the server runs.
        """

        now = time.monotonic()
        cached = self._developer_tools_cache
        if cached is not None and now - cached[1] < DEVELOPER_TOOLS_TTL_SECONDS:
            return cached[0]
        tools = await asyncio.to_thread(
            developer_tools_dir, {"PATH": os.environ.get("PATH", "")}
        )
        self._developer_tools_cache = (tools, now)
        return tools

    def _subprocess_environment(
        self,
        config: SessionConfig,
        workspace: Path,
        *,
        coding: CodingContext | None = None,
        mcp: bool = False,
    ) -> dict[str, str]:
        environment = inherited_environment()
        tmpdir = workspace / ".tmp"
        ensure_owned_directory(tmpdir, workspace)
        environment["TMPDIR"] = str(tmpdir)
        provider = traits(config.agent)
        if provider.own_home:
            self._prepare_codex_home()
            environment["CODEX_HOME"] = str(self.settings.codex_home)
        if coding is not None:
            # Overrides the workspace TMPDIR set above, and adds the git/pip
            # variables spike S1 showed are needed (amendment A1). PATH stays
            # the server's (R1-S1); shell commands get the environment's bin.
            environment.update(build_command_environment(coding))
            if provider.shell_env_file:
                environment["CLAUDE_ENV_FILE"] = str(self._write_claude_env_file(config.id, coding))
        if mcp:
            environment.update(provider.tools_environment)
        return environment

    @staticmethod
    def _resolved(command: Command) -> Command:
        """The CLI by absolute path, looked up on the server's own PATH (never the
        child's, which shell turns extend); refused when it is not there."""

        executable = command.argv[0]
        if os.path.isabs(executable):
            return command
        found = shutil.which(executable, path=os.environ.get("PATH", ""))
        if found is None:
            raise StorageError(f"{executable} was not found on this machine's PATH")
        return Command([os.path.abspath(found), *command.argv[1:]], command.stdin)

    def _write_claude_env_file(self, session_id: str, coding: CodingContext) -> Path:
        """Claude sources this before each Bash command. It lives in Delibra's
        home, which no sandbox may write, and is rewritten every turn."""

        folder = self.settings.home / "code-env"
        ensure_owned_directory(folder, self.settings.home)
        os.chmod(folder, 0o700)
        path = folder / f"{session_id}.sh"
        script = "".join(
            f"export {key}={shlex.quote(value)}\n"
            for key, value in shell_only_environment(coding).items()
        )
        atomic_write_bytes(path, script.encode("utf-8"))
        os.chmod(path, 0o600)
        return path

    def _prepare_codex_home(self) -> None:
        codex_home = self.settings.codex_home
        ensure_owned_directory(codex_home, self.settings.home)
        os.chmod(codex_home, 0o700)
        target = codex_home / "auth.json"
        if target.is_symlink():
            raise StorageError("Codex auth path must not be a symlink")
        if target.is_file():
            os.chmod(target, 0o600)
            return
        if target.exists():
            raise StorageError("Codex auth path is not a regular file")
        raise StorageError("Codex isolated login is missing")

    @staticmethod
    def _fold_error_category(
        active: ActiveRun,
        error: str | None,
        raw_stderr: str,
    ) -> str:
        """Fold every piece of failure evidence into one category.

        Adapters only see stdout JSONL, so stderr, runner-created failures, and
        the normalized Codex auth message would otherwise never acquire a
        category and a quota or auth marker present only there would go terminal
        instead of pausing. Unclassified text folds to ``unknown`` and is
        dropped, so incidental noise cannot outrank a proven retryable event.
        """

        if traits(active.config.agent).model_server:
            return "permanent"  # Pi repeated what can be repeated, and its text may quote anything
        if active.refused:
            # A refused MCP turn is final: quota or auth text on stderr must not turn it into
            # a resumable pause (fold_categories ranks quota above permanent).
            return "permanent"
        evidence = [*active.error_categories]
        evidence.append(classify_text(raw_stderr))
        evidence.append(classify_text(error or ""))
        return fold_categories(evidence)

    def _normalize_error(self, agent: str, value: str) -> str:
        lowered = value.casefold()
        if not traits(agent).own_home or not any(
            marker in lowered for marker in CODEX_AUTH_MARKERS
        ):
            return value
        home = shlex.quote(str(self.settings.codex_home))
        return (
            "Codex authentication for Delibra needs renewal. Run: "
            f"env CODEX_HOME={home} codex login --device-auth, then Retry."
        )

    async def _run_active(self, active: ActiveRun, stdin_payload: str) -> None:
        returncode = await self._supervise(active, stdin_payload)
        if active.shell:
            kill_leftovers(active.process.pid)
        if active.mcp_turn is not None:
            # No call after the CLI exits; a started one finishes and is recorded first. No
            # lock is held here, so a started call that holds the project lock can finish.
            await active.mcp_turn.close()
        await self._finalize(active, returncode)

    async def _supervise(self, active: ActiveRun, stdin_payload: str) -> int | None:
        """Feed the process and read it until it ends or its time is up."""

        process = active.process
        assert process is not None
        try:
            if process.stdin is not None:
                process.stdin.write(stdin_payload.encode("utf-8"))
                try:
                    await process.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    active.warnings.append("agent closed stdin before reading the prompt")
                process.stdin.close()

            stdout_task = asyncio.create_task(self._consume_stdout(active))
            stderr_task = asyncio.create_task(self._consume_stderr(active))
            wait_task = asyncio.create_task(process.wait())
            await self._wait_for_process_or_deadline(active, wait_task)
            results = await asyncio.gather(
                stdout_task,
                stderr_task,
                wait_task,
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    exception = result
                else:
                    exception = None
                if exception is not None:
                    active.errors.append(f"agent stream failed: {exception}")
                    await self._terminate(active)
            if active.stopping is not None:
                await active.stopping
            returncode = process.returncode
        except asyncio.CancelledError:
            active.cancel_requested = True
            await self._terminate(active)
            returncode = process.returncode
        except Exception as exc:
            active.errors.append(f"agent runner failed: {exc}")
            await self._terminate(active)
            returncode = process.returncode
        if active.stopping is not None and not active.stopping.done():
            active.stopping.cancel()  # a refusal's stop; _terminate above already ended the CLI
        if active.stopping is not None:
            await asyncio.gather(active.stopping, return_exceptions=True)
        return returncode

    async def _wait_for_process_or_deadline(
        self,
        active: ActiveRun,
        wait_task: asyncio.Task[int],
    ) -> None:
        loop = asyncio.get_running_loop()
        while not wait_task.done():
            remaining = max(0.0, active.deadline_monotonic - loop.time())
            changed = asyncio.create_task(active.deadline_changed.wait())
            done, _ = await asyncio.wait(
                {wait_task, changed},
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if wait_task in done:
                changed.cancel()
                await asyncio.gather(changed, return_exceptions=True)
                return
            if changed in done:
                active.deadline_changed.clear()
                continue
            changed.cancel()
            await asyncio.gather(changed, return_exceptions=True)
            async with self.locks.sessions(
                active.key.project_id,
                [active.key.session_id],
            ):
                if wait_task.done() or active.process is None:
                    return
                if active.process.returncode is not None:
                    return
                if loop.time() < active.deadline_monotonic:
                    continue
                if active.deadline_changed.is_set():
                    active.deadline_changed.clear()
                    continue
                if active.cancel_requested or active.finalized:
                    return
                active.timeout_claimed = True
                timeout = active.record.timeout
                effective = timeout.effective_seconds if timeout is not None else 0
                active.errors.append(f"agent timed out after {effective} seconds")
            await self._terminate(active)
            await asyncio.shield(wait_task)
            return

    async def _consume_stdout(self, active: ActiveRun) -> None:
        process = active.process
        assert process is not None and process.stdout is not None
        while True:
            try:
                line = await process.stdout.readline()
            except (ValueError, asyncio.LimitOverrunError):
                active.errors.append("agent stdout line limit exceeded")
                await self._signal_process(active, signal.SIGTERM)
                await self._drain_stdout(process.stdout)
                return
            if not line:
                return
            if len(line) > self.settings.stdout_line_limit:
                active.errors.append("agent stdout line limit exceeded")
                await self._signal_process(active, signal.SIGTERM)
                await self._drain_stdout(process.stdout)
                return
            try:
                decoded = line.decode("utf-8")
            except UnicodeDecodeError:
                active.errors.append("agent stdout was not valid UTF-8")
                await self._signal_process(active, signal.SIGTERM)
                await self._drain_stdout(process.stdout)
                return
            for event in active.adapter.parse_line(decoded.rstrip("\r\n")):
                if not await self._handle_agent_event(active, event):
                    await self._drain_stdout(process.stdout)
                    return

    @staticmethod
    async def _drain_stdout(stream: asyncio.StreamReader) -> None:
        while True:
            try:
                block = await stream.read(4_096)
            except (ValueError, asyncio.LimitOverrunError):
                continue
            if not block:
                return

    async def _handle_agent_event(self, active: ActiveRun, event: AgentEvent) -> bool:
        turn = active.mcp_turn
        if event.kind == "verified":
            if active.isolation == "pending":
                # A clean init: file requests may be processed, even when Claude reports
                # Delibra's server as not connected (that is the "unavailable" warning, R11).
                active.isolation = "clean"
            if turn is not None:
                turn.cli_unavailable = not event.ok
                if event.ok:  # Claude says Delibra's server is not connected: the gate stays shut (R2 B2)
                    turn.verified.set()
            return True
        if event.kind == "mcp_call":
            if turn is not None:
                turn.note_cli_call(event.text, bool(event.ok))
            return True
        if event.kind == "refuse":
            # A turn whose CLI loaded something outside Delibra's control (R1 B2): revoke the
            # turn's writes now, record a final permanent failure, and stop the CLI with the
            # bounded TERM-then-KILL while the stream keeps draining.
            if turn is not None:
                turn.state = "closing"
            if active.isolation != "none":
                active.isolation = "refused"  # R11: no file request of this turn is processed
            active.refused = True
            active.errors.append(event.text)
            active.error_categories.append("permanent")
            self._publish(active, "error", event.text)
            active.stopping = asyncio.create_task(self._terminate(active))
            return False
        if event.kind == "init":
            if event.cli_session_id:
                active.provider_thread_id = event.cli_session_id
            if event.cli_session_id and not (
                active.auto_request is not None
                and active.auto_request.ignore_returned_session
            ):
                active.cli_session_id = event.cli_session_id
            return True
        if event.kind == "text_delta":
            encoded = event.text.encode("utf-8")
            remaining = self.settings.captured_output_limit - len(active.captured)
            if remaining <= 0:
                active.errors.append("captured output limit exceeded")
                await self._signal_process(active, signal.SIGTERM)
                return False
            accepted = encoded[:remaining]
            while accepted:
                try:
                    text = accepted.decode("utf-8")
                    break
                except UnicodeDecodeError:
                    accepted = accepted[:-1]
            else:
                text = ""
            if accepted:
                active.captured.extend(accepted)
                with active.partial_path.open("ab") as partial:
                    partial.write(accepted)
                    partial.flush()
                self._publish(active, "text_delta", text)
            if len(encoded) > remaining:
                active.errors.append("captured output limit exceeded")
                await self._signal_process(active, signal.SIGTERM)
                return False
            return True
        if event.kind == "turn_usage":
            # Latest wins: an adapter reports once per turn, and a second
            # report would describe the same round more completely.
            active.usage = event.usage
            return True
        if event.kind == "context_usage":
            active.context_reading = event.context
            return True
        if event.kind == "rate_limit":
            self._record_rate_limit(active, event.rate_limit)
            return True
        if event.kind == "progress":
            self._publish(active, "progress", event.text)
        elif event.kind == "warning":
            active.warnings.append(event.text)
            self._publish(active, "warning", event.text)
        elif event.kind == "error":
            message = self._normalize_error(active.config.agent, event.text)
            active.errors.append(message)
            # Classify the raw text, never the normalized one: normalization
            # rewrites the Codex auth message into user-facing instructions that
            # no longer carry the markers that identify it.
            active.error_categories.append(
                event.error_info.category
                if event.error_info is not None
                else classify_text(event.text)
            )
            self._publish(active, "error", message)
        return True

    def _record_rate_limit(self, active: ActiveRun, reading: RateLimitReading) -> None:
        """Stamp a provider's quota report with the account it was speaking for.

        ``account_key`` is ``"default"`` for both providers today -- Delibra owns
        one login per provider -- but it is carried explicitly so a future
        multi-account setup cannot silently merge two accounts.
        """

        warning = self.usage.record(
            reading.observed(
                provider=active.config.agent,
                account_key="default",
                observed_at=datetime.now(UTC),
            )
        )
        if warning is not None:
            active.warnings.append(warning)

    def _seed_codex_rollout_state(self, active: ActiveRun) -> None:
        """Read what Codex wrote to Delibra's own CODEX_HOME after a round.

        Codex puts neither `token_count` nor the context window on
        `exec --json` stdout, so this one bounded read is the only place its
        percentages and its occupancy denominator exist -- and it costs no
        provider call, because the rollout is app-owned state.
        """

        if not traits(active.config.agent).usage_from_home:
            return
        state = (
            read_codex_rollout_state(
                self.settings.codex_home,
                active.provider_thread_id,
                scan_limit=self.settings.codex_rollout_scan_limit,
                read_limit=self.settings.codex_rollout_read_limit,
                # Taken before the process spawned: only rollout records
                # written since then belong to this round.
                turn_since=datetime.fromisoformat(
                    active.record.started_at.replace("Z", "+00:00")
                ),
            )
            if active.provider_thread_id is not None
            else CodexRolloutState([])
        )
        for reading in state.rate_limits:
            self._record_rate_limit(active, reading)
        if state.turn_usage is not None and state.turn_usage.reported:
            active.usage = state.turn_usage
        elif active.resumed:
            # codex-cli 0.162.1 reports a resumed thread's running total on
            # `turn.completed`. Without the segment's start in the rollout
            # this round's cost is unknown, which beats a wrong figure.
            active.usage = None
        if state.last_tokens is not None:
            active.context_reading = ContextReading(
                used_tokens=state.last_tokens,
                context_window=(
                    active.context_reading.context_window
                    if active.context_reading is not None
                    else None
                ),
                numerator_source="codex_last_token_usage",
            )
        elif active.resumed:
            active.context_reading = None
        if (
            state.context_window is not None
            and active.context_reading is not None
            and active.context_reading.context_window is None
        ):
            # The numerator came from stdout (fresh thread) or the rollout
            # segment; only the rollout knows what to divide it by.
            active.context_reading = replace(
                active.context_reading,
                context_window=state.context_window,
            )

    def schedule_codex_quota_refresh(self) -> None:
        """Start a refresh without making the caller wait for it.

        Phase 8 measured the account read at 1.2-1.9 s, which is far too long
        to sit in a page render. Every render path uses this instead: the page
        ships whatever the monitor already holds, and the badge's next poll
        shows the fresh figure. Only the two paths that are about to *act* on
        the answer await it.
        """

        if not self._codex_quota_due():
            return
        if self._codex_quota_task is not None and not self._codex_quota_task.done():
            return
        try:
            self._codex_quota_task = asyncio.get_running_loop().create_task(
                self.refresh_codex_quota()
            )
        except RuntimeError:
            # Rendered outside an event loop; the monitor's existing state is
            # still correct, and quota state is advisory either way.
            return

    async def drain_codex_quota_refresh(self) -> None:
        """Await any scheduled refresh, for shutdown and for tests."""

        task = self._codex_quota_task
        if task is not None and not task.done():
            await asyncio.shield(task)

    def _codex_quota_due(self) -> bool:
        """Whether enough time has passed to spend another subprocess.

        Keyed on the last *attempt*, not the last success: a Codex that is
        down or logged out would otherwise become one spawned process per
        badge poll, forever.
        """

        last = self._codex_quota_read_at
        if last is None:
            return True
        elapsed = (self._quota_clock() - last).total_seconds()
        return elapsed >= self.settings.codex_quota_refresh_seconds

    async def refresh_codex_quota(self) -> None:
        """Re-read Codex quota, costing no provider call.

        The account read comes first because it is the only one that sees the
        whole account: Delibra isolates Codex into its own `CODEX_HOME`, so a
        `codex` run in the operator's own terminal spends the same
        subscription and never appears in the rollouts read here. Phase 8
        measured that gap at 19 points on the weekly window.

        The rollout stays as the fallback -- it needs no subprocess, so it is
        still the cheapest floor when the account read is unavailable.
        """

        if not self._codex_quota_due():
            return
        self._codex_quota_read_at = self._quota_clock()
        readings = await read_codex_account_rate_limits(
            self.settings.codex_home,
            executable=self._codex_executable,
            timeout_seconds=self.settings.codex_app_server_timeout_seconds,
        )
        if not readings:
            readings = read_latest_codex_rollout_state(
                self.settings.codex_home,
                scan_limit=self.settings.codex_rollout_scan_limit,
                read_limit=self.settings.codex_rollout_read_limit,
            ).rate_limits
        observed_at = datetime.now(UTC)
        for reading in readings:
            self.usage.record(
                reading.observed(
                    provider="codex",
                    account_key="default",
                    observed_at=observed_at,
                )
            )

    async def quota_pause_observation(
        self,
        provider: str,
        quota_override: AutoQuotaOverride | None = None,
    ) -> RateLimitObservation | None:
        """Return the first live provider window whose policy requires pause.

        This is a decision point, not a render, so it waits for the account
        read rather than acting on whatever the monitor happens to hold.
        """

        if traits(provider).usage_from_home:
            await self.refresh_codex_quota()
        for window in ("five_hour", "seven_day"):
            observation = self.usage.report(provider, window)
            if (
                observation is not None
                and quota_verdict(observation, settings=self.settings) == "pause"
                and (
                    quota_override is None
                    or not quota_override.is_live_for(
                        observation,
                        now=datetime.now(UTC),
                        staleness_seconds=self.settings.usage_staleness_seconds,
                    )
                )
            ):
                return observation
        return None

    async def _consume_stderr(self, active: ActiveRun) -> None:
        process = active.process
        assert process is not None and process.stderr is not None
        while True:
            block = await process.stderr.read(4_096)
            if not block:
                return
            active.stderr_tail.extend(block)
            excess = len(active.stderr_tail) - self.settings.stderr_tail_limit
            if excess > 0:
                del active.stderr_tail[:excess]

    async def _terminate(self, active: ActiveRun) -> None:
        active.unwanted.set()
        process = active.process
        if process is None or process.returncode is not None:
            return
        await self._signal_process(active, signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), timeout=TERMINATE_GRACE_SECONDS)
        except TimeoutError:
            await self._signal_group(process, signal.SIGKILL)
            await process.wait()

    @staticmethod
    async def _signal_process(active: ActiveRun, requested_signal: signal.Signals) -> None:
        process = active.process
        if process is None or process.returncode is not None:
            return
        await RunManager._signal_group(process, requested_signal)

    @staticmethod
    async def _signal_group(process: asyncio.subprocess.Process, requested_signal: signal.Signals) -> None:
        try:
            os.killpg(process.pid, requested_signal)
        except ProcessLookupError:
            return
        except PermissionError as denied:
            # macOS can report EPERM even for signal 0 until the child is
            # reaped. A surviving group still needs to surface the denial.
            try:
                await asyncio.wait_for(process.wait(), timeout=1)
            except TimeoutError:
                raise denied from None
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return
            raise

    def _start_access_watch(
        self, project_id: str, turn: AccessTurn,
    ) -> tuple[asyncio.Event, asyncio.Task[None]]:
        stop = asyncio.Event()

        async def harvest() -> None:
            # Git is read off the event loop and outside the lock, once per harvest.
            reserved = await asyncio.to_thread(git_reserved, turn.store.project_path)
            async with self.locks.project_lock(project_id):
                added = turn.harvest(final=False, reserved=reserved)
            if added:
                await self._note_host_warnings(project_id, turn.store, added)
            if added and self.downloads is not None:
                self.downloads.publish(project_id)  # the page channel (`GET /events`) carries access too

        return stop, asyncio.create_task(watch_spool(
            turn.spool_dir, harvest, stop,
            on_failure=lambda: turn.warn("live access requests unavailable; requests arrive at turn end"),
        ))

    @staticmethod
    def _start_commit_watch(
        turn: CommitTurn,
    ) -> tuple[asyncio.Event, asyncio.Task[None]]:
        stop = asyncio.Event()

        async def harvest() -> None:
            await turn.harvest(final=False)

        return stop, asyncio.create_task(watch_spool(
            turn.spool_dir, harvest, stop,
            on_failure=lambda: turn.warn("live commit requests unavailable; commits run at turn end"),
        ))

    async def _finish_commit_turn(self, active: ActiveRun) -> None:
        turn = active.commit_turn
        if turn is None:
            return
        if active.commit_watch is not None:
            stop, task = active.commit_watch
            stop.set()
            await asyncio.gather(task, return_exceptions=True)
            active.commit_watch = None
        if not _files_allowed(active):
            return  # the refusal discarded the spool (R11)
        if active.code_tools is None:
            await turn.harvest(final=True)
        active.warnings.extend(turn.warnings)

    async def _note_host_warnings(self, project_id: str, store: ProjectStore, added: list) -> None:
        """Where each newly requested host resolves (warn, never reject), looked up
        outside the locks with a bounded wait, then recorded on its waiting item."""

        warnings = await private_host_warnings(added)
        if warnings:
            async with self.locks.project_lock(project_id):
                RequestStore(store).note_host_warnings(warnings)

    @never_raises
    def _access_asked(self, active: ActiveRun, store: ProjectStore, request: AccessRequest) -> None:
        # A stopped turn's last request is collected too: kept, but the user has just turned away from it.
        if self.notices is None or not request.pending or active.cancel_requested:
            return
        request_id = request.id  # the notice keeps no more of it: its items can be long
        self.notices.send(
            "input", store.project.id, f"Auto {request.auto_run}" if request.auto_run is not None else "",
            f"{short(request.agent_name)} asks for access",
            current=lambda: any(item.id == request_id and item.pending for item in RequestStore(store).load().requests))

    @never_raises
    def _reply_ended(self, active: ActiveRun) -> None:
        """A chat reply the user waited for. Auto, workflow and compaction turns have their own notices."""

        seconds = asyncio.get_running_loop().time() - active.started_monotonic
        if (self.notices is None or active.auto_request is not None or active.compact
                or active.config.workflow is not None or active.cancel_requested
                or active.record.status not in ("complete", "error")
                or seconds < REPLY_SECONDS):
            return
        ended = "replied" if active.record.status == "complete" else "could not reply"
        self.notices.send(
            "reply", active.key.project_id, "", f"{short(active.config.name)} {ended}",
            path=f"/chat?agent={active.key.session_id}", view=f"chat:{active.key.project_id}:{active.key.session_id}")

    def known_quota_stop(self, provider: str) -> RateLimitObservation | None:
        """After a provider refused for quota: the window that explains it, when one is known. It is
        only for a notice, so it never raises into the stop itself."""

        try:
            reports = [self.usage.report(provider, window) for window in ("five_hour", "seven_day")]
            return next((item for item in reports
                         if item is not None and quota_verdict(item, settings=self.settings) == "pause"), None)
        except Exception:
            LOGGER.warning("the quota window of %s could not be looked up", provider, exc_info=True)
            return None

    async def _finish_access_turn(self, active: ActiveRun) -> None:
        """Stop the request watch and take what is left, before the session lock
        (the project lock is always taken first)."""

        turn = active.access_turn
        if turn is None:
            return
        if active.access_watch is not None:
            stop, task = active.access_watch
            stop.set()
            await asyncio.gather(task, return_exceptions=True)
            active.access_watch = None
        if not _files_allowed(active):
            return  # the refusal discarded the spool (R11)
        if active.code_tools is not None:
            # Saved as they arrived; files written anyway are named, never read (S2-2).
            active.warnings.extend(turn.warnings)
            active.warnings.extend(stray_file_warnings(
                turn_spool_dirs(turn.store.workspace_dir(active.key.session_id))))
            return
        reserved = await asyncio.to_thread(git_reserved, turn.store.project_path)
        async with self.locks.project_lock(active.key.project_id):
            added = turn.harvest(final=True, reserved=reserved)
        if added:
            await self._note_host_warnings(active.key.project_id, turn.store, added)
        if added and self.downloads is not None:
            self.downloads.publish(active.key.project_id)
        active.warnings.extend(turn.warnings)

    def _settle_isolation(self, active: ActiveRun) -> None:
        """Decide once, first, on every finalize path (R11/R12, round 3 F1): a Claude MCP turn
        that ended without a clean init is refused. A refusal clears both native ids in memory
        before any fallible step, discards the turn's request files and warns once. Never raises."""

        if active.isolation_settled:
            return
        active.isolation_settled = True
        warning = ISOLATION_REFUSED
        if active.isolation == "pending":
            if active.process is None:
                active.isolation = "none"  # the CLI never ran: nothing to check, nothing written
                return
            active.isolation = "refused"
            if active.cancel_requested or active.timeout_claimed:
                warning = ISOLATION_UNCHECKED  # unknown, so handled as refused, but not called one
            else:
                active.refused = True  # _fold_error_category: permanent, never a quota or auth pause
                active.errors.append(MCP_NO_INIT)
                active.error_categories.append("permanent")
        if active.isolation != "refused":
            return
        active.cli_session_id = None
        active.config.cli_session_id = None
        active.config.cli_session_channel = None
        active.warnings.append(warning)
        for turn in (active.access_turn, active.commit_turn):
            if turn is not None:
                discard_spool(turn.spool_dir)
        try:  # the workspace can be gone or replaced by now (review round 1): never raise here
            workspace = active.store.workspace_dir(active.key.session_id)
        except Exception:
            LOGGER.warning("refused turn %s: workspace unavailable; note marks not discarded", active.key,
                           exc_info=True)
            return
        if active.auto_request is None:
            discard_entry(workspace, CHAT_MARKS_NAME)
        else:
            discard_entry(workspace / QUESTIONS_DIR, MARKS_NAME)

    async def _finalize(self, active: ActiveRun, returncode: int | None) -> None:
        self._settle_isolation(active)
        try:
            await self._finish_access_turn(active)
        except Exception:
            LOGGER.exception("Access request harvest failed for %s", active.key)
            active.warnings.append("access requests could not be read at turn end")
        try:
            await self._finish_commit_turn(active)
        except Exception:
            LOGGER.exception("Commit request harvest failed for %s", active.key)
            active.warnings.append("commit requests could not be read at turn end")
        if active.change_scope is not None and active.changes_before is not None:
            dirs, files, skip = active.change_scope
            try:
                after = await asyncio.to_thread(snapshot, dirs, files, skip=skip)
                active.changes = diff(active.changes_before, after, root=active.store.project_path).to_dict()
            except Exception:
                LOGGER.exception("Change report failed for %s", active.key)
                active.warnings.append("the change report could not be made")
        async with self.locks.sessions(
            active.key.project_id,
            [active.key.session_id],
        ):
            await self._finalize_safely_locked(active, returncode)
        await self._publish_reply_ended(active)

    async def _publish_reply_ended(self, active: ActiveRun) -> None:
        """A chat request's Continue waits for the agent's reply to end, which changes
        no request: wake the page's stream so it shows Continue available."""

        if self.downloads is None:
            return
        session_id = active.key.session_id

        def has_chat_requests() -> bool:
            return any(request.agent == session_id and request.auto_run is None
                       for request in RequestStore(active.store).load().requests)

        try:
            if await asyncio.to_thread(has_chat_requests):
                self.downloads.publish(active.key.project_id)
        except StorageError:
            LOGGER.warning("access requests unreadable after %s", active.key, exc_info=True)

    async def _finalize_safely_locked(self, active: ActiveRun, returncode: int | None) -> None:
        """Finalize, and if that fails unexpectedly, still end the round.

        A raise inside finalization would otherwise leave the round active
        forever: `wait` never returns and the session stays busy.
        """

        try:
            self._settle_isolation(active)  # _abort_setup and spawn failures skip _finalize
            await self._finalize_locked(active, returncode)
        except Exception as exc:
            LOGGER.exception("Finalizing %s failed", active.key)
            active.record.status = "error"
            active.record.error = f"failed to finalize round: {exc}"
            active.record.error_category = "permanent"
            active.config.status = "error"
            try:
                active.store.save_session(active.config, replace_recovery=active.isolation == "refused")
            except Exception:
                LOGGER.exception("Could not record the failed round %s", active.key)
            self._active.pop(active.key, None)
            if not active.completion.done():
                active.completion.set_exception(exc)
        finally:
            self._reply_ended(active)  # here, so that a round ended by the fallback is told too
            if active.mcp_turn is not None and active.auto_request is None and self.mcp is not None:
                self.mcp.forget(active.mcp_turn)  # chat: the URL answers 404 from here, on every path
            if active.download_turn is not None and self.downloads is not None and not active.download_ended:
                await self._end_download_turn(active)  # the fallback path ends it too (review round 1)
            await self._release_docker(active)

    async def _end_download_turn(self, active: ActiveRun) -> None:
        """The fallback finalize path: keep what the agent requested, then end the turn."""

        active.download_ended = True
        try:
            await self.downloads.stop_watch(active.download_turn)
            if _files_allowed(active):
                self.downloads.harvest(active.download_turn, final=True)  # review round 2: requests kept
        except Exception:
            LOGGER.exception("Could not finish the download turn of %s", active.key)
        self.downloads.end_turn(active.download_turn)

    async def _release_docker(self, active: ActiveRun) -> None:
        """P4: the turn has ended; its Docker lease starts the VM's idle time."""

        lease, active.docker_lease = active.docker_lease, None
        if lease is None:
            return
        try:
            await lease.release()
        except Exception:
            LOGGER.exception("Could not release the Docker lease of %s", active.key)

    @staticmethod
    def _effective_roots(store: ProjectStore, config: SessionConfig) -> tuple[str, ...] | None:
        """Project plus agent roots; None when they cannot be read (treated as changed)."""

        try:
            return tuple(merge_writable_roots(store.effective_writable_roots(), config.writable_roots))
        except (StorageError, OSError):
            return None

    async def _finalize_locked(
        self,
        active: ActiveRun,
        returncode: int | None,
    ) -> None:
        if active.finalized:
            return
        active.finalized = True
        record = active.record
        raw_stderr = active.stderr_tail.decode("utf-8", errors="replace").strip()
        stderr = (
            self._normalize_error(active.config.agent, raw_stderr)
            if raw_stderr
            else ""
        )
        if active.cancel_requested:
            status = "cancelled"
            error = "cancelled by user"
        elif active.errors:
            status = "error"
            error = "; ".join(dict.fromkeys(active.errors))
        elif returncode not in (0, None):
            status = "error"
            error = f"agent exited with code {returncode}"
        elif not active.adapter.final_text():
            status = "error"
            error = "agent returned empty final result"
        else:
            status = "complete"
            error = None
        if (
            status == "error"
            and stderr
            and stderr not in active.errors
            and stderr not in (error or "")
        ):
            error = f"{error}; stderr: {stderr}"
        suppress_native_warning = active.compact or (
            active.auto_request is not None
            and active.auto_request.ignore_returned_session
        ) or (active.process is None and traits(active.config.agent).model_server)  # it never got its place
        if not active.cli_session_id and not suppress_native_warning and active.isolation != "refused":
            active.warnings.append("provider did not return a native session id")

        auto_discussion = (
            active.auto_request is not None
            and active.auto_request.phase == "discussion"
        )
        parsed_verdict: str | None = None
        if status == "complete":
            output = active.adapter.final_text()
            if auto_discussion:
                parsed_verdict = parse_auto_verdict(output)
        else:
            output = active.captured.decode("utf-8", errors="replace")
        output_persisted = False
        metadata_persisted = False
        try:
            self.final_writer(active.output_path, output)
            output_persisted = True
        except Exception as exc:
            status = "error"
            error = f"failed to persist final output: {exc}"
            LOGGER.exception("Failed to persist final output for %s", active.key)

        if status == "complete" and parsed_verdict is not None:
            assert record.auto is not None
            record.auto = replace(record.auto, verdict=parsed_verdict)
        record.status = status
        record.error = error
        record.error_category = (
            self._fold_error_category(active, error, raw_stderr)
            if status == "error"
            else None
        )
        try:
            self._seed_codex_rollout_state(active)
        except Exception:
            # Usage is advisory: a failed read must never strand the round.
            LOGGER.exception("Could not read the Codex rollout for %s", active.key)
            active.warnings.append("Codex usage could not be read from its rollout")
            if active.resumed:
                active.usage = None
                active.context_reading = None

        chat_credit = False
        if status == "complete" and active.chat_notes_seen is not None and _files_allowed(active):
            try:
                notes = chat_note_store(active.store, active.key.session_id)
                marked, note_warnings = notes.read_credit()
                if active.note_tool is not None:
                    marked = active.note_tool.with_file(marked)
                # Written before the round is saved; credited once it is, or
                # by the next turn start if the process stops in between.
                notes.record_intent(record.n, active.chat_notes_seen, marked)
                active.warnings.extend(note_warnings)
                chat_credit = True
            except Exception:
                LOGGER.exception("Could not read chat note marks for %s", active.key)
                active.warnings.append("Notes could not be credited to this reply")
        if active.download_turn is not None and self.downloads is not None:
            turn = active.download_turn
            try:
                await self.downloads.stop_watch(turn)
                # Every outcome keeps what the agent requested, as Auto does. No
                # settle: a chat reply never pauses; model checks finish in the background.
                self.downloads.harvest(turn, final=True)
            finally:
                active.download_ended = True
                self.downloads.end_turn(turn)
            active.warnings.extend(turn.warnings)
        if active.private_watch is not None:
            try:
                active.warnings.extend(await asyncio.to_thread(active.private_watch.finish))
            except Exception:
                LOGGER.exception("Nested .git/.delibra check failed for %s", active.key)
                active.warnings.append("Nested .git/.delibra check failed; look for new ones in the roots")
        if active.mcp_turn is not None and active.auto_request is None:
            active.warnings.extend(active.mcp_turn.warnings())  # Auto adds its own on a completed turn
        record.warnings = list(dict.fromkeys(active.warnings))
        if active.commit_turn is not None and active.commit_turn.commits:
            record.commits = list(active.commit_turn.commits)
        record.changes = active.changes
        record.finished_at = utc_now()
        record.usage = active.usage
        if active.context_reading is not None:
            # Only the runner knows which round the reading belongs to. A turn
            # that reported nothing leaves the last known observation alone: a
            # silent turn is not evidence that the window emptied.
            active.config.context_observation = active.context_reading.observed(
                round_n=record.n,
                observed_at=record.finished_at,
            )
        active.config.status = "idle" if status in {"complete", "cancelled"} else "error"
        if active.cli_session_id and not suppress_native_warning:
            # A compaction's session id is never adopted: it belongs to a
            # throwaway provider session whose whole context is the
            # summarization request, so a failed compaction that adopted it
            # would silently rebind the conversation to that request.
            active.config.cli_session_id = active.cli_session_id
            if not active.resumed:
                # R16: a new native session (fresh, stateless, after Clear or Compact) records
                # the channel its snapshot names; a resumed one keeps the stored channel, even
                # on a turn that offered no tools (round 2, F7).
                active.config.cli_session_channel = active.request_channel
        current_roots = self._effective_roots(active.store, active.config)
        if current_roots is None or current_roots != active.start_roots:
            # The provider session (old or just returned) was made with other
            # roots; the next turn starts a fresh one, as a save between turns does.
            active.config.cli_session_id = None
        if active.compact and status == "complete":
            # Before the save, so the artifact and the new boundary commit
            # together or not at all.
            try:
                self._commit_compaction(active)
            except Exception as exc:
                status = "error"
                record.status = "error"
                record.error = f"failed to commit context summary: {exc}"
                record.error_category = "permanent"
                active.config.status = "error"
                LOGGER.exception("Failed to commit compaction for %s", active.key)
        refused = active.isolation == "refused"
        try:
            try:
                # A refusal replaces both recovery copies: an ordinary save would rotate the
                # old native id into .bak, from which recovery could restore it (R12).
                active.store.save_session(active.config, replace_recovery=refused)
            except Exception:
                if not refused:
                    raise
                # Round 3, F2: the pair writes .bak first; retry once so a transient failure of
                # the primary write cannot leave the refused session resumable.
                LOGGER.warning("Retrying the refused turn's save for %s", active.key, exc_info=True)
                active.store.save_session(active.config, replace_recovery=True)
            metadata_persisted = True
            if active.compact and record.status == "complete":
                self._forget_pi_chat(active.store, active.config)
        except Exception as exc:
            status = "error"
            record.status = "error"
            record.error = f"failed to persist terminal metadata: {exc}"
            active.config.status = "error"
            if record.auto is not None:
                record.auto = replace(record.auto, verdict=None)
            LOGGER.exception("Failed to persist terminal metadata for %s", active.key)

        if chat_credit and metadata_persisted and record.status == "complete":
            try:
                chat_note_store(active.store, active.key.session_id).apply_intent(
                    active.key.session_id
                )
            except Exception:
                # The intent stays; the next turn start credits it.
                LOGGER.exception("Could not credit chat notes for %s", active.key)
        if output_persisted and metadata_persisted:
            active.partial_path.unlink(missing_ok=True)
        if record.status == "error":
            # The category, never record.error: that text can quote agent output.
            LOGGER.warning(
                "Turn failed: project %s, agent %s, round %s, category %s",
                active.key.project_id, active.key.session_id, record.n, record.error_category,
            )
            self._publish(active, "error", record.error or "agent run failed")
        self._publish(active, "done", record.status)

        completed = CompletedRun(
            record=record,
            events=tuple(active.replay),
            snapshot=active.captured.decode("utf-8", errors="replace"),
        )
        self._completed[active.key] = completed
        self._active.pop(active.key, None)
        if not active.completion.done():
            active.completion.set_result(record)

    def _publish(self, active: ActiveRun, kind: str, data: str = "") -> StreamEvent:
        event = StreamEvent(active.next_event_id, kind, data)
        active.next_event_id += 1
        size = len(data.encode("utf-8")) + len(kind) + 16
        active.replay.append(event)
        active.replay_bytes += size
        while len(active.replay) > 1 and active.replay_bytes > self.settings.replay_limit:
            removed = active.replay.popleft()
            active.replay_bytes -= (
                len(removed.data.encode("utf-8")) + len(removed.kind) + 16
            )
        dropped: list[asyncio.Queue[StreamEvent | None]] = []
        for queue in active.subscribers:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                dropped.append(queue)
        for queue in dropped:
            active.subscribers.discard(queue)
            while True:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            queue.put_nowait(None)
        return event

    async def subscribe(
        self,
        key: RunKey,
        last_event_id: int | str | None = None,
    ):
        active = self._active.get(key)
        completed = self._completed.get(key)
        if active is None and completed is None:
            completed = self._completed_from_disk(key)

        if active is not None:
            events = tuple(active.replay)
            snapshot = active.captured.decode("utf-8", errors="replace")
        else:
            assert completed is not None
            events = completed.events
            snapshot = completed.snapshot

        latest = events[-1].event_id if events else 0
        parsed_last, invalid = self._parse_last_event_id(last_event_id, latest)
        initial: list[StreamEvent] = []
        if active is None and last_event_id is None:
            done = next((event for event in reversed(events) if event.kind == "done"), None)
            initial = [done or StreamEvent(1, "done", completed.record.status)]
        elif invalid or (
            parsed_last is not None
            and events
            and parsed_last < events[0].event_id - 1
        ):
            done_event = (
                next((event for event in reversed(events) if event.kind == "done"), None)
                if active is None
                else None
            )
            snapshot_id = max(0, done_event.event_id - 1) if done_event else latest
            initial = [
                StreamEvent(max(0, snapshot_id - 1), "reset", ""),
                StreamEvent(snapshot_id, "snapshot", snapshot),
            ]
            initial.extend(event for event in events if event.event_id > snapshot_id)
        else:
            threshold = parsed_last or 0
            initial = [event for event in events if event.event_id > threshold]

        queue: asyncio.Queue[StreamEvent | None] | None = None
        if active is not None and not any(event.kind == "done" for event in initial):
            queue = asyncio.Queue(maxsize=1_000)
            active.subscribers.add(queue)
        try:
            for event in initial:
                yield event
                if event.kind == "done":
                    return
            while queue is not None:
                event = await queue.get()
                if event is None:
                    return
                yield event
                if event.kind == "done":
                    return
        finally:
            if active is not None and queue is not None:
                active.subscribers.discard(queue)

    @staticmethod
    def _parse_last_event_id(
        value: int | str | None,
        latest: int,
    ) -> tuple[int | None, bool]:
        if value is None:
            return None, False
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return None, True
        if parsed < 0 or parsed > latest:
            return parsed, True
        return parsed, False

    def _completed_from_disk(self, key: RunKey) -> CompletedRun:
        project = self.registry.get(key.project_id)
        store = ProjectStore(project)
        config = store.load_session(key.session_id)
        record = next((item for item in config.rounds if item.n == key.round_n), None)
        if record is None or record.status == "running":
            raise StorageError("run is not available")
        output = store.rounds_dir(key.session_id) / f"round-{key.round_n:02d}.md"
        snapshot = output.read_text(encoding="utf-8") if output.exists() else ""
        completed = CompletedRun(record, (StreamEvent(1, "done", record.status),), snapshot)
        self._completed[key] = completed
        return completed

    async def wait(self, key: RunKey) -> RoundRecord:
        active = self._active.get(key)
        if active is not None:
            return await asyncio.shield(active.completion)
        completed = self._completed.get(key)
        if completed is not None:
            return completed.record
        return self._completed_from_disk(key).record

    def timeout_snapshot(self, key: RunKey) -> TimeoutRecord:
        active = self._active.get(key)
        if active is not None and active.record.timeout is not None:
            return deepcopy(active.record.timeout)
        completed = self._completed.get(key)
        record = completed.record if completed is not None else self._completed_from_disk(key).record
        if record.timeout is None:
            raise ConflictError("round has no timeout metadata")
        return deepcopy(record.timeout)

    async def extend_timeout(
        self,
        key: RunKey,
        minutes: int,
        scope: str,
        expected_version: int,
    ) -> TimeoutExtensionResult:
        if type(minutes) is not int or not 1 <= minutes <= 240:
            raise StorageError("timeout extension minutes must be from 1 through 240")
        if scope not in {"current", "current_and_future_auto"}:
            raise StorageError("timeout extension scope is invalid")
        if type(expected_version) is not int or expected_version < 0:
            raise StorageError("timeout extension version is invalid")
        async with self.locks.project_sessions(key.project_id, [key.session_id]):
            active = self._active.get(key)
            if active is None or active.record.timeout is None:
                raise ConflictError("round is not active")
            process = active.process
            if (
                active.finalized
                or active.cancel_requested
                or active.timeout_claimed
                or process is None
                or process.returncode is not None
            ):
                raise ConflictError("round can no longer be extended")
            current = active.record.timeout
            descriptor = active.record.auto
            auto_id = descriptor.auto_id if descriptor is not None else None
            if scope == "current_and_future_auto" and auto_id is None:
                raise ConflictError("timeout extension scope is not available")
            if scope == "current_and_future_auto" and active.own_limit:
                raise ConflictError("Later turns of this agent get its model server's own time limit; change it in Settings → Agents")
            if current.version != expected_version:
                raise ConflictError("timeout version changed")
            added_seconds = minutes * 60
            effective = current.effective_seconds + added_seconds
            if effective > current.hard_cap_seconds:
                raise ConflictError("timeout extension exceeds the maximum")
            updated = TimeoutRecord(
                initial_seconds=current.initial_seconds,
                effective_seconds=effective,
                hard_cap_seconds=current.hard_cap_seconds,
                deadline_at=self._extend_display_deadline(
                    current.deadline_at,
                    added_seconds,
                ),
                version=current.version + 1,
                extensions=[
                    *current.extensions,
                    TimeoutExtensionRecord(
                        added_seconds=added_seconds,
                        scope=scope,
                        extended_at=utc_now(),
                    ),
                ],
            )
            if auto_id is not None:
                auto_record = active.store.require_auto_owner(auto_id)
                if (
                    auto_record.stop_requested
                    or auto_record.active_key != key
                    or auto_record.active_timeout != current
                ):
                    raise ConflictError("Auto active timeout changed")
                future_timeout = auto_record.future_turn_timeout_seconds
                if scope == "current_and_future_auto":
                    future_timeout += added_seconds
                    if future_timeout > current.hard_cap_seconds:
                        raise ConflictError("future Auto timeout exceeds the maximum")
                auto_record.active_timeout = deepcopy(updated)
                auto_record.future_turn_timeout_seconds = future_timeout
                active.store.save_auto_run(auto_record)
                active.record.timeout = deepcopy(updated)
                persisted_record = next(
                    item
                    for item in active.config.rounds
                    if item.n == key.round_n
                )
                persisted_record.timeout = deepcopy(updated)
            else:
                persisted_config = active.store.load_session(key.session_id)
                persisted_record = next(
                    item for item in persisted_config.rounds if item.n == key.round_n
                )
                persisted_record.timeout = deepcopy(updated)
                active.store.save_session(persisted_config)
                active.config = persisted_config
                active.record = persisted_record
            active.deadline_monotonic += added_seconds
            active.deadline_changed.set()
            self._publish(active, "timeout_extended", str(updated.version))
            return TimeoutExtensionResult(
                timeout=deepcopy(updated),
                max_addition_seconds=updated.hard_cap_seconds - updated.effective_seconds,
                auto_id=auto_id,
            )

    def waiting(self, key: RunKey) -> bool:
        """Whether the turn has not started because its model server has no place yet."""

        active = self._active.get(key)
        return active is not None and active.waiting

    def own_limit(self, key: RunKey) -> bool:
        """Whether the turn has the time limit of its model server, and later ones of its run will too."""

        active = self._active.get(key)
        return active is not None and active.own_limit

    def server_in_use(self, server_id: str) -> bool:
        return any(active.config.server == server_id for active in self._active.values())

    def active_key(self, project_id: str, session_id: str) -> RunKey | None:
        """Return the single active run for a session, if one exists."""
        return next(
            (
                key
                for key in self._active
                if key.project_id == project_id and key.session_id == session_id
            ),
            None,
        )

    async def cancel(self, key: RunKey, *, workflow: str | None = None) -> None:
        active = self._active.get(key)
        if active is None:
            return
        async with self.locks.project_sessions(key.project_id, [key.session_id]):
            store = ProjectStore(self.registry.get(key.project_id))
            self._require_turn_owner(store, store.load_session(key.session_id), workflow)
            active.cancel_requested = True
        await self._terminate(active)
        await asyncio.shield(active.completion)

    def claim_auto_cancel_locked(self, key: RunKey, auto_id: str) -> bool:
        """Claim cancellation for the exact Auto-owned active run under its locks."""

        active = self._active.get(key)
        if active is None:
            return False
        descriptor = active.record.auto
        if descriptor is None or descriptor.auto_id != auto_id:
            raise ConflictError("active run is not owned by this Auto run")
        process = active.process
        if (
            active.finalized
            or active.timeout_claimed
            or (process is None and not active.waiting)
            or (process is not None and process.returncode is not None)
        ):
            return False
        active.cancel_requested = True
        return True

    def stopped_by_user(self, store: ProjectStore, session_id: str, round_n: int | None) -> bool:
        """Whether the user cancelled this chat reply. Also asked from a thread, hence the copy."""

        asked = (store.project.id, session_id, round_n)
        active = next((run for key, run in list(self._active.items())
                       if (key.project_id, key.session_id, key.round_n) == asked), None)
        if active is not None:
            return active.cancel_requested
        rounds = store.load_session(session_id).rounds
        return any(item.n == round_n and item.status == "cancelled" for item in rounds)

    async def finish_auto_cancel(self, key: RunKey) -> None:
        active = self._active.get(key)
        if active is None:
            await self.wait(key)
            return
        await self._terminate(active)
        await asyncio.shield(active.completion)

    async def shutdown(self) -> None:
        # A scheduled quota read owns a subprocess; leaving it detached would
        # outlive the loop that is about to close.
        with suppress(Exception):
            await self.drain_codex_quota_refresh()
        active = list(self._active.values())
        for run in active:
            run.cancel_requested = True
        await asyncio.gather(*(self._terminate(run) for run in active))
        if active:
            await asyncio.gather(
                *(asyncio.shield(run.completion) for run in active),
                return_exceptions=True,
            )
        await asyncio.gather(*self._discard_tasks, return_exceptions=True)
