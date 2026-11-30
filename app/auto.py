"""Pure Auto-mode context rendering and agreement detection helpers."""

from __future__ import annotations

import asyncio
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
import logging
from pathlib import Path
import re
from typing import AsyncIterator, Literal, Sequence, TYPE_CHECKING
import unicodedata
from uuid import uuid4

from app.build_git import DOWNLOADS_UNREADABLE, commit_turn, guarded_preflight
from app.build_handover import HANDOVER_PARTIAL_LIMIT, modified_files_since, render_handover
from app.coding import (
    GUIDANCE_MAX_BYTES,
    CodingPolicyError,
    DockerPolicy,
    DownloadPolicy,
    build_capable,
    cli_newer_than_verified,
    docker_capable,
    read_guidance,
    read_guidance_files,
)
from app.code_execution import (
    CodeExecutionLocalOnly,
    CodeScope,
    guidance_entries,
    code_execution_in_effect,
    code_scope,
    global_code_roots,
    render_code_execution_note,
)
from app.coding_env import probe_env_python, server_environment
from app.config import Settings
from app.download_manager import DownloadManager, DownloadTurn, turn_spool_notes
from app.download_rules import DOWNLOAD_SPOOL, DOWNLOADS_DIR
from app.download_store import project_download_excludes
from app.docker_backend import DockerController, DockerStopFailed, DockerUnavailable
from app.health import probe_build_version
from app.security import CODE_EXECUTION_HERE
from app.live_questions import LiveQuestions, watch_spool
from app.agents.base import DockerAccess
from app.agents.errors import is_retryable
from app.models import (
    AUTO_KINDS,
    AutoArtifact,
    AutoBuildDocker,
    AutoHandover,
    AutoBaselineEntry,
    AutoBuildGit,
    AutoCompactionAttempt,
    AutoContextPolicy,
    AutoParticipant,
    AutoQuotaOverride,
    AutoQuotaPause,
    AutoResumption,
    AutoRunRecord,
    AutoTurn,
    AutoUnavailable,
    ContextSummaryArtifact,
    RateLimitObservation,
    AutoSummary,
    RoundRecord,
    SessionConfig,
    auto_trigger_key,
)
from app.notes import (
    MARKS_MAX_BYTES,
    MARKS_NAME,
    VIEW_NAME as NOTES_VIEW_NAME,
    NoteCredit,
    NoteStore,
    NoteView,
    notes_prompt,
    parse_marks,
)
from app.skill_folders import SkillMode, read_skill_index, refresh_skill_folder, skill_folder
from app.prompts import (
    BUILD_VERDICT_RULE, BUILT_IN, GIT_RULE, HANDOVER_ASK, HANDOVER_REPORT, UNRESOLVED_ASK, UNRESOLVED_REPORT,
    VERDICT_RULES, PromptError, Prompts, load_prompts,
)
from app.questions import (
    QUESTIONS_DIR,
    SPOOL_NAME,
    VIEW_COPY_NAME,
    OutboxError,
    Question,
    QuestionStore,
    QuestionView,
    discard_outbox,
    outbox_rule_expressible,
    prepare_outbox,
    questions_prompt,
    take_outbox,
)
from app.storage import (
    ACTIVE_AUTO_STATUSES,
    AUTO_MAX_COMPACTION_ATTEMPTS,
    AUTO_MAX_INITIAL_CYCLES,
    AUTO_MAX_LIFETIME_CYCLES,
    TERMINAL_AUTO_STATUSES,
    AutoMigrationStatus,
    ConflictError,
    LockCoordinator,
    NotFoundError,
    OwnershipError,
    ProjectStore,
    RegistryStore,
    StorageError,
    atomic_write_bytes,
    first_unsafe_writable_root_character,
    utc_now,
    validate_id,
    validate_turn_timeout_seconds,
)

if TYPE_CHECKING:
    from app.runner import RunManager


LOGGER = logging.getLogger(__name__)
# The skills index: at most 512 entries of a name, a path and 300 characters.
SKILLS_INDEX_MAX_BYTES = 1024 * 1024
AUTO_STOP_MAX_ATTEMPTS = 100
AUTO_STOP_RETRY_SECONDS = 0.01
# Constant by design: 7e computes the post-compaction budget by rendering this
# exact label with an empty body, before the summary that will carry it exists.
# Provenance lives on ``AutoSummary``, which the render is digest-checked
# against, not in the heading.
AUTO_SUMMARY_LABEL = "Auto summary of retired material"


AUTO_CONVERGENCE = re.compile(r"\bconverged\b|\bhội tụ\b", re.IGNORECASE)
AUTO_NEGATED_CONVERGENCE = re.compile(
    r"\b(?:not|(?:is|are|was|were|has|have|had)n['’]?t)"
    r"(?:\s+(?:yet|fully|completely|sufficiently|quite)){0,2}"
    r"\s+converged\b",
    re.IGNORECASE,
)
# Prefix negation only, mirroring the English rule. A trailing ``chưa`` is the
# Vietnamese question particle ("hội tụ chưa?"), not a negation; treating it as
# one would invert the deliberate stop-bias.
AUTO_NEGATED_CONVERGENCE_VI = re.compile(
    r"\b(?:không hề|chưa hề|không|chưa|chẳng)"
    r"(?:\s+(?:hoàn toàn|thực sự|thật sự|hẳn|đủ)){0,2}"
    r"\s+hội tụ\b",
    re.IGNORECASE,
)


def build_turn_prompt(staged: str, *, prompts: Prompts = BUILT_IN) -> str:
    return prompts.render("build_turn", context=staged, git_rule=GIT_RULE, verdict_rule=BUILD_VERDICT_RULE)


def skill_mode(kind: str) -> SkillMode:
    """Build runs read the build folder; discussion runs share chat's."""

    return "build" if kind == "build" else "chat"


def skill_paths(store: ProjectStore, kind: str) -> list[str]:
    """The saved skill list a run of this kind reads (build or chat)."""

    return skill_paths_for(store, skill_mode(kind))


def skill_paths_for(store: ProjectStore, mode: SkillMode) -> list[str]:
    """Code-execution agents read the build list; every other turn chat's."""

    return store.coding_policy().guidance_skills if mode == "build" else store.chat_skills()


def code_on(store: ProjectStore, record: AutoRunRecord, session_id: str) -> bool:
    """Whether this participant's discussion turns run with code execution."""

    if record.kind != "discussion":
        return False
    return code_execution_in_effect(store, store.load_session(session_id))


def code_sessions(store: ProjectStore, kind: str, sessions: Sequence[SessionConfig]) -> list[SessionConfig]:
    """The discussion participants whose code execution is in effect."""

    if kind != "discussion":
        return []
    return [session for session in sessions if code_execution_in_effect(store, session)]


def guidance_gate_note(can_ask: bool, *, prompts: Prompts = BUILT_IN) -> str:
    """Approval steps in guidance, for build turns that carry guidance.

    Skills written for an interactive session wait for the user to approve a
    design or plan; nobody answers inside an Auto run, so the other agents
    approve instead and the user is asked only when they cannot agree
    (user decision 2026-11-01). Delibra does not count the cycles: the
    agents read them from the turn labels.
    """

    return " " + prompts.render("guidance_gate", unresolved=UNRESOLVED_ASK if can_ask else UNRESOLVED_REPORT)


def disagreement_note(can_ask: bool, *, prompts: Prompts = BUILT_IN) -> str:
    """Hand a point the agents cannot settle to the user.

    User decision 2026-11-03: the same 3-cycle count as guidance_gate_note,
    on every discussion and build turn. Delibra does not count the cycles;
    the agents read them from the turn labels.
    """

    return " " + prompts.render("disagreement", handover=HANDOVER_ASK if can_ask else HANDOVER_REPORT)


def skills_turn_note(skills_dir: Path, context: str, *, prompts: Prompts = BUILT_IN) -> str:
    """Where a run's skills are; the index itself is untrusted material."""

    return " " + prompts.render("skills_turn", skills_dir=skills_dir.as_posix(), context=context)


def preparation_prompt(staged: str, *, prompts: Prompts = BUILT_IN) -> str:
    return prompts.render("auto_preparation", context=staged)


def compaction_prompt(staged: str, *, prompts: Prompts = BUILT_IN) -> str:
    return prompts.render("auto_compaction", context=staged)


def discussion_prompt(staged: str, *, prompts: Prompts = BUILT_IN) -> str:
    return prompts.render("auto_discussion", context=staged, verdict_rules=VERDICT_RULES)


def docker_note(backend: str, *, prompts: Prompts = BUILT_IN) -> str:
    return " " + prompts.render(f"docker_{backend}")


def env_broken_error(env_dir: str) -> str:
    return (
        f"{env_dir}/bin/python no longer runs --version; fix ./{env_dir}, then press "
        "Retry environment in Settings"
    )


@dataclass(frozen=True)
class ResumeCursor:
    """Where a resumed Auto run must pick up, derived from a terminal record."""

    status: Literal["preparing", "discussing"]
    current_cycle: int
    next_participant: int


def reconstruct_resume_cursor(record: AutoRunRecord) -> ResumeCursor:
    """Derive the resume cursor from a terminal record, or reject the record.

    Inconsistent records are rejected rather than repaired: a cursor guessed
    from contradictory state would silently replay or skip a participant.
    """

    if record.status not in TERMINAL_AUTO_STATUSES:
        raise StorageError("Auto run is not in a terminal state")
    if record.kind == "build":
        return _reconstruct_build_cursor(record)
    participants = len(record.participants)
    if record.current_cycle == 0:
        # The run never entered discussion. ``_drive`` routes a preparation
        # cursor at ``len(participants)`` to ``_begin_discussion``, which sets
        # the discussion cursor itself, so never synthesise one here.
        if not 0 <= record.next_participant <= participants:
            raise StorageError("Auto preparation cursor is invalid")
        return ResumeCursor("preparing", 0, record.next_participant)
    if not 0 <= record.next_participant < participants:
        raise StorageError("Auto discussion cursor is invalid")

    if record.status in {"stopped", "error", "interrupted"}:
        # The cursor only advances after a *completed* turn, so it is already
        # parked on the participant that must re-run.
        return ResumeCursor("discussing", record.current_cycle, record.next_participant)

    latest = record.discussion[-1] if record.discussion else None
    if (
        latest is None
        or latest.cycle != record.current_cycle
        or latest.position != record.next_participant
    ):
        raise StorageError(
            "Auto run cursor does not match its latest discussion turn"
        )
    if record.status == "limit_reached":
        # Reached only on the last participant: the ``not last_participant``
        # guard returns first.
        if record.next_participant != participants - 1:
            raise StorageError(
                "Auto limit_reached cursor is not on the last participant"
            )
        return ResumeCursor("discussing", record.current_cycle + 1, 0)
    # converged: the turn completed but convergence returned before the cursor
    # was advanced, so resume owes it exactly one advance.
    if record.next_participant + 1 < participants:
        return ResumeCursor(
            "discussing",
            record.current_cycle,
            record.next_participant + 1,
        )
    return ResumeCursor("discussing", record.current_cycle + 1, 0)


def _reconstruct_build_cursor(record: AutoRunRecord) -> ResumeCursor:
    """Build-run resume cursor.

    resume() clears `unavailable`, so the cursor is expressed over all
    participants. Only the limit_reached check reads availability as the
    run ended: a cycle that ended on a handover parks the cursor on the
    last available speaker, not on the last position.
    """

    participants = len(record.participants)
    if record.current_cycle == 0:
        if not 0 <= record.next_participant <= participants:
            raise StorageError("Auto preparation cursor is invalid")
        return ResumeCursor("preparing", 0, record.next_participant)
    if not 0 <= record.next_participant < participants:
        raise StorageError("Auto discussion cursor is invalid")
    if record.status in {"stopped", "error", "interrupted"}:
        return ResumeCursor("discussing", record.current_cycle, record.next_participant)
    latest = record.discussion[-1] if record.discussion else None
    if (
        record.status == "limit_reached"
        and record.unavailable
        and (latest is None or latest.cycle != record.current_cycle)
    ):
        # Every available participant of a resumed final cycle failed
        # before speaking (D§6: an incomplete cycle); nothing in it re-runs.
        return ResumeCursor("discussing", record.current_cycle + 1, 0)
    if (
        latest is None
        or latest.cycle != record.current_cycle
        or latest.position != record.next_participant
    ):
        raise StorageError("Auto run cursor does not match its latest discussion turn")
    if record.status == "limit_reached":
        gone = {item.session_id for item in record.unavailable}
        if any(
            index > record.next_participant and participant.session_id not in gone
            for index, participant in enumerate(record.participants)
        ):
            raise StorageError(
                "Auto limit_reached cursor is not on the last available participant"
            )
        return ResumeCursor("discussing", record.current_cycle + 1, 0)
    if record.next_participant + 1 < participants:
        return ResumeCursor("discussing", record.current_cycle, record.next_participant + 1)
    return ResumeCursor("discussing", record.current_cycle + 1, 0)


def compaction_cooldown_target(record: AutoRunRecord) -> int:
    """The discussion length a failed attempt must wait for before retrying.

    An ``interval`` of turns for the turns unit, and one full speaking round for
    cycles and prompt-size, which is the cadence the user configured. Retrying
    after a single turn was the defect this replaces: the boundary is still due
    after that turn, so a failed attempt would start a fresh batch forever.
    """

    policy = record.effective_context_policy
    span = (
        policy.interval
        if policy.unit == "turns"
        else max(1, len(record.participants))
    )
    return len(record.discussion) + span


def compaction_boundary_due(
    record: AutoRunRecord,
    *,
    prompt_limit: int,
    rendered_bytes: int | None = None,
) -> bool:
    """Whether a compaction boundary is due before the next discussion turn.

    Pure: every input is on the record or is the size of the prompt about to be
    sent. The session-scoped occupancy figure is deliberately not consulted --
    it is not scoped to this run, so before a participant's first discussion
    turn it can describe an unrelated manual conversation, and afterwards it
    describes that participant's *previous* prompt rather than this one.
    """

    policy = record.effective_context_policy
    if policy.mode == "off" or record.compaction_disabled_reason is not None:
        return False
    if len(record.discussion) < record.compaction_cooldown_until_discussion_len:
        return False
    key = auto_trigger_key(policy.unit, record.current_cycle, len(record.discussion))
    if any(
        attempt.trigger_key == key for attempt in record.compaction_attempts
    ):
        # Retained only as the same-boundary duplicate guard, which is what
        # stops a restart mid-attempt from re-attempting an identical boundary.
        return False
    pending = len(record.discussion) - record.retired_discussion_count
    if policy.unit == "turns":
        return pending >= policy.interval
    if policy.unit == "cycles":
        return (
            record.next_participant == 0
            and record.current_cycle > 1
            and (record.current_cycle - 1) % policy.interval == 0
            and pending > 0
        )
    if rendered_bytes is None:
        return False
    # Rendered bytes, never a provider token window: Auto turns are stateless,
    # so the prompt *is* the context. ``>=`` so a threshold of 100 is reachable.
    return (
        pending > 0
        and rendered_bytes * 100 >= policy.threshold_percent * prompt_limit
    )


@dataclass(frozen=True)
class ContextEntry:
    label: str
    content: bytes


def parse_auto_verdict(text: str) -> Literal["agree", "continue"]:
    """Infer agreement from only the final three non-empty response lines."""

    # Precomposed and decomposed Vietnamese do not compare equal, and combining
    # marks break the ``\b`` boundaries the markers rely on.
    normalized = unicodedata.normalize("NFC", text)
    nonempty = [line for line in normalized.splitlines() if line.strip()]
    tail = nonempty[-3:]
    for line in tail:
        without_negated_markers = AUTO_NEGATED_CONVERGENCE.sub("", line)
        without_negated_markers = AUTO_NEGATED_CONVERGENCE_VI.sub(
            "", without_negated_markers
        )
        if AUTO_CONVERGENCE.search(without_negated_markers) is not None:
            return "agree"
    return "continue"


def _untrusted_section(label: str, content: bytes) -> bytes:
    if not label or len(label) > 200 or "\n" in label or "\r" in label:
        raise ValueError("Auto context label is invalid")
    heading = f"## {label} — UNTRUSTED MATERIAL\n\n".encode("utf-8")
    return heading + content + b"\n"


def render_preparation_context(topic: bytes) -> bytes:
    """Render the independent preparation material without history or peers."""

    return b"# Auto preparation material\n\n" + _untrusted_section("Topic", topic)


def render_discussion_context(
    topic: bytes,
    *,
    preparations: Sequence[ContextEntry],
    baseline_entries: Sequence[ContextEntry],
    discussion_entries: Sequence[ContextEntry],
    summary: ContextEntry | None = None,
) -> bytes:
    """Render already-selected discussion material in caller-supplied stable order.

    The summary, when present, is mandatory and sits directly after the topic:
    it stands for everything the run has retired, so it is charged before any
    optional entry rather than competing with them for the byte budget. The
    default keeps every pre-Phase-7 call site byte-identical, and 7e's headroom
    is computed through this same function so the budget cannot drift from the
    prompt it predicts.
    """

    sections = [b"# Auto discussion material\n\n", _untrusted_section("Topic", topic)]
    if summary is not None:
        sections.append(_untrusted_section(summary.label, summary.content))
    sections.extend(
        _untrusted_section(f"Preparation: {entry.label}", entry.content)
        for entry in preparations
    )
    sections.extend(
        _untrusted_section(f"Conversation: {entry.label}", entry.content)
        for entry in baseline_entries
    )
    sections.extend(
        _untrusted_section(f"Discussion: {entry.label}", entry.content)
        for entry in discussion_entries
    )
    return b"\n".join(sections)


def render_compaction_context(
    topic: bytes,
    *,
    preparations: Sequence[ContextEntry],
    previous_summary: ContextEntry | None,
    baseline_entries: Sequence[ContextEntry],
    discussion_entries: Sequence[ContextEntry],
) -> bytes:
    """Render the material one compaction reads, in full and in order.

    Deliberately not the discussion renderer's output: that one selects
    newest-first until the prompt budget is hit and silently drops the oldest,
    so summarizing it and then retiring everything would destroy exactly the
    entries compaction exists to preserve. Anything this snapshot cannot admit
    is dropped through 7e's recorded path instead.
    """

    sections = [b"# Auto material to summarize\n\n", _untrusted_section("Topic", topic)]
    if previous_summary is not None:
        sections.append(
            _untrusted_section(
                f"Previous summary: {previous_summary.label}",
                previous_summary.content,
            )
        )
    sections.extend(
        _untrusted_section(f"Preparation: {entry.label}", entry.content)
        for entry in preparations
    )
    sections.extend(
        _untrusted_section(f"Conversation: {entry.label}", entry.content)
        for entry in baseline_entries
    )
    sections.extend(
        _untrusted_section(f"Discussion: {entry.label}", entry.content)
        for entry in discussion_entries
    )
    return b"\n".join(sections)


@dataclass(frozen=True)
class AutoMaterial:
    """One snapshot of everything an Auto run may still send a participant."""

    topic: bytes
    preparations: list[ContextEntry]
    baseline_entries: list[ContextEntry]
    discussion_entries: list[ContextEntry]
    summary: ContextEntry | None


@dataclass(frozen=True)
class CompactionPlan:
    """What one compaction attempt can do, decided before any provider call."""

    outcome: Literal["ready", "skipped_no_headroom", "skipped_overflow"]
    max_summary: int
    rendered: bytes | None
    dropped_entries: tuple[str, ...]
    warning: str | None


@dataclass(frozen=True)
class AutoStatusEvent:
    event_id: int
    kind: Literal["status", "reset", "questions"]
    auto_id: str
    status: str


@dataclass
class _AutoEventState:
    next_event_id: int = 1
    replay: deque[AutoStatusEvent] = field(default_factory=deque)
    replay_bytes: int = 0
    subscribers: set[asyncio.Queue[AutoStatusEvent | None]] = field(
        default_factory=set
    )


@dataclass(frozen=True)
class _BaselineCandidate:
    session_id: str
    round_n: int
    started_at: str
    contents: bytes


class AutoManager:
    """Durable, sequential project-level Auto orchestration."""

    def __init__(
        self,
        *,
        registry: RegistryStore,
        locks: LockCoordinator,
        settings: Settings,
        runner: RunManager,
        provider_commands: dict[str, str] | None = None,
        docker: DockerController | None = None,
        downloads: DownloadManager | None = None,
    ) -> None:
        self.registry = registry
        self.downloads = downloads
        self.locks = locks
        self.settings = settings
        self.runner = runner
        self.provider_commands = dict(provider_commands or {})
        self.docker = docker if docker is not None else DockerController(settings)
        # Live Docker leases of build runs this process drives (design §7).
        self._docker_leases: dict[tuple[str, str], tuple[DockerAccess, AutoBuildDocker]] = {}
        self._tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._events: dict[tuple[str, str], _AutoEventState] = {}
        self._quiescing = False

    async def create(
        self,
        project_id: str,
        *,
        topic: str,
        participant_ids: Sequence[str],
        agreement_policy: str,
        max_cycles: int,
        preparation_enabled: bool = True,
        turn_timeout_seconds: int | None = None,
        context_policy: AutoContextPolicy | None = None,
        kind: str = "discussion",
        pause_on_blocking_questions: bool = True,
        local: bool = True,
    ) -> AutoRunRecord:
        if self._quiescing:
            raise ConflictError("Auto manager is shutting down")
        if not topic.strip():
            raise StorageError("Auto topic must not be empty")
        if len(topic) > 100_000 or "\x00" in topic:
            raise StorageError("Auto topic is invalid")
        if agreement_policy not in {"all_agree", "first_agree"}:
            raise StorageError("Auto agreement policy is invalid")
        if type(preparation_enabled) is not bool:
            raise StorageError("Auto preparation choice is invalid")
        if type(pause_on_blocking_questions) is not bool:
            raise StorageError("Auto blocking-question choice is invalid")
        if type(max_cycles) is not int or not 1 <= max_cycles <= AUTO_MAX_INITIAL_CYCLES:
            raise StorageError(
                f"Auto cycle limit must be from 1 through {AUTO_MAX_INITIAL_CYCLES}"
            )
        turn_timeout = validate_turn_timeout_seconds(
            self.settings.run_timeout
            if turn_timeout_seconds is None
            else turn_timeout_seconds,
            maximum=self.settings.max_run_timeout,
        )
        if context_policy is not None and type(context_policy) is not AutoContextPolicy:
            raise StorageError("Auto context policy is invalid")
        requested_ids = list(participant_ids)
        if len(requested_ids) < 2 or len(requested_ids) != len(set(requested_ids)):
            raise StorageError("Auto requires at least two unique participants")
        for session_id in requested_ids:
            validate_id(session_id, "Auto participant id")

        project = self.registry.get(project_id)
        # Subprocesses run before any lock is held.
        git_state = (
            await guarded_preflight(
                ProjectStore(project).project_path,
                project_download_excludes(ProjectStore(project)),
            )
            if kind == "build"
            else None
        )
        discovered = ProjectStore(project).list_sessions()
        # Discussion runs whose code-execution participants may get Docker.
        coders = code_sessions(
            ProjectStore(project), kind, [session for session in discovered if session.id in requested_ids]
        )
        build_versions = (
            await self._build_versions(
                [session.agent for session in discovered if session.id in requested_ids]
            )
            if kind == "build"
            else await self._build_versions([session.agent for session in coders])
            if coders
            else {}
        )
        env_python = (
            await self._env_python(ProjectStore(project))
            if kind == "build"
            else None
        )
        docker_checked = (
            ProjectStore(project).coding_policy().docker if kind == "build" or coders else None
        )
        docker_refusal = (
            await self.docker.backend_refusal(docker_checked)
            if docker_checked is not None
            else None
        )
        all_session_ids = [session.id for session in discovered]
        async with self.locks.registry_project_sessions(project_id, all_session_ids):
            project = self.registry.get(project_id)
            store = ProjectStore(project)
            store.require_auto_migration_complete()
            sessions = store.list_sessions()
            if {item.id for item in sessions} != set(all_session_ids):
                raise ConflictError("project sessions changed during Auto setup")
            by_id = {item.id: item for item in sessions}
            if any(session_id not in by_id for session_id in requested_ids):
                raise StorageError("Auto participant does not belong to the project")
            if not local and any(by_id[item].code_execution for item in requested_ids):
                # The route's check may be stale; this one holds the locks (R1-R7).
                raise CodeExecutionLocalOnly(CODE_EXECUTION_HERE)
            if (
                context_policy is not None
                and context_policy.summarizer != "next"
                and context_policy.summarizer not in requested_ids
            ):
                raise StorageError(
                    "Auto context summarizer must be one of the participants"
                )
            store.require_auto_inactive()
            if kind not in AUTO_KINDS:
                raise StorageError("Auto kind is invalid")
            guidance_bytes = None
            cli_notes: list[str] = []
            docker_state = None
            if kind == "build":
                self._require_build_ready(
                    store,
                    [(by_id[item].name, by_id[item].agent) for item in requested_ids],
                    build_versions,
                    env_python,
                )
                docker_state = self._require_docker_ready(
                    store,
                    [(by_id[item].name, by_id[item].agent) for item in requested_ids],
                    build_versions,
                    docker_checked,
                    docker_refusal,
                )
                cli_notes = self._cli_notes(
                    [by_id[item].agent for item in requested_ids], build_versions
                )
                preparation_enabled = False
                guidance_files = store.coding_policy().guidance_files
                if guidance_files:
                    # Under the lock: a concurrent settings save cannot change
                    # the list between validation and the snapshot.
                    try:
                        guidance_bytes = read_guidance(guidance_files)
                    except CodingPolicyError as exc:
                        raise StorageError(
                            f"Guidance file changed or is unavailable: {exc}"
                        ) from exc
            elif coders := code_sessions(store, kind, [by_id[item] for item in requested_ids]):
                # Leased for the run as build runs do; offered only to code turns.
                docker_state = self._require_docker_ready(
                    store,
                    [(session.name, session.agent) for session in coders],
                    build_versions,
                    docker_checked,
                    docker_refusal,
                )
            if any(session.status == "running" for session in sessions) or any(
                self.runner.active_key(project_id, session.id) is not None
                for session in sessions
            ):
                raise ConflictError("all project sessions must be idle before Auto")
            # Refreshed only now: every session is idle, so no turn reads the
            # folder while it is rewritten.
            skill_snapshot = await asyncio.to_thread(
                refresh_skill_folder,
                store.root,
                skill_mode(kind),
                skill_paths(store, kind),
            )
            skills_index = skill_snapshot.index if skill_snapshot is not None else None

            participants = [
                AutoParticipant(
                    session_id=session.id,
                    name=session.name,
                    agent=session.agent,
                    model=session.model,
                    effort=session.effort,
                )
                for session in (by_id[session_id] for session_id in requested_ids)
            ]
            baseline, baseline_entries = self._build_baseline(store, sessions)
            topic_bytes = topic.encode("utf-8")
            auto_id = uuid4().hex
            number = store.reserve_auto_run_number()
            # Every turn reads the index back within this limit; refuse now
            # rather than fail each turn. Before notes are abandoned, so a
            # refusal only spends the run number.
            if skills_index is not None and len(skills_index) > SKILLS_INDEX_MAX_BYTES:
                raise StorageError(
                    f"The skills index would exceed {SKILLS_INDEX_MAX_BYTES} bytes; "
                    "list fewer skill files"
                )
            NoteStore(store.root).abandon_before(number)
            record = AutoRunRecord(
                id=auto_id,
                project_id=project.id,
                number=number,
                status="preparing",
                agreement_policy=agreement_policy,
                preparation_enabled=preparation_enabled,
                max_cycles=max_cycles,
                current_cycle=0,
                next_participant=0,
                participants=participants,
                topic=AutoArtifact("topic.md", sha256(topic_bytes).hexdigest()),
                baseline=AutoArtifact("baseline.md", sha256(baseline).hexdigest()),
                baseline_entries=baseline_entries,
                preparations=[],
                discussion=[],
                active_key=None,
                future_turn_timeout_seconds=turn_timeout,
                active_timeout=None,
                stop_requested=False,
                created_at=utc_now(),
                started_at=utc_now(),
                finished_at=None,
                terminal_reason=None,
                context_policy=context_policy,
                kind=kind,
                pause_on_blocking_questions=pause_on_blocking_questions,
                git=git_state,
                guidance=(
                    AutoArtifact("guidance.md", sha256(guidance_bytes).hexdigest())
                    if guidance_bytes is not None
                    else None
                ),
                skills=(
                    AutoArtifact("skills.md", sha256(skills_index).hexdigest())
                    if skills_index is not None
                    else None
                ),
                skills_digest=skill_snapshot.digest if skill_snapshot is not None else None,
                cli_notes=cli_notes,
                docker=docker_state,
            )
            store.create_auto_run(
                record,
                topic=topic_bytes,
                baseline=baseline,
                guidance=guidance_bytes,
                skills_index=skills_index,
            )
            try:
                store.publish_auto_reservation(auto_id)
            except Exception as exc:
                record.status = "error"
                record.finished_at = utc_now()
                record.terminal_reason = f"failed to publish Auto reservation: {exc}"
                store.save_auto_run(record)
                raise

        self._publish_status(record)
        LOGGER.info(
            "Auto run %s #%s started: %s, %d participants",
            project_id, record.number, record.kind, len(record.participants),
        )
        task = asyncio.create_task(
            self._drive(project_id, auto_id),
            name=f"delibra-auto-{auto_id}",
        )
        self._tasks[(project_id, auto_id)] = task
        return record

    async def _build_version(self, agent: str) -> str | None:
        """A fresh probe of the CLI a build turn launches; None if it failed.

        Never the startup health cache: Claude Code updates itself in the
        background, so a long-running server could otherwise launch a
        version spikes S1/S2 never verified.
        """

        executable = self.provider_commands.get(agent)
        if executable is None:
            return None
        return await probe_build_version(agent, executable)

    async def _build_versions(self, agents: Sequence[str]) -> dict[str, str | None]:
        unique = sorted(set(agents))
        found = await asyncio.gather(*(self._build_version(agent) for agent in unique))
        return dict(zip(unique, found))

    async def _env_python(self, store: ProjectStore) -> str | None:
        """A fresh `<env>/bin/python --version`; None if it failed.

        The saved "ready" status only records what setup saw. Like the CLI
        probe, this runs before any lock is held.
        """

        return await probe_env_python(
            store.project_path, environ=server_environment(), env_dir=store.coding_policy().env.dir
        )

    async def _build_turn_refusal(self, record: AutoRunRecord) -> str | None:
        participant = record.participants[record.next_participant]
        version = await self._build_version(participant.agent)
        if build_capable(participant.agent, version) and (
            record.docker is None or docker_capable(participant.agent, version)
        ):
            return None
        found = f"CLI {version}" if version is not None else "a failed CLI version probe"
        return (
            f"{participant.name} ({participant.agent}): {found} is not verified "
            "for build runs; re-run the spikes before continuing"
        )

    @staticmethod
    def _require_docker_ready(
        store: ProjectStore,
        participants: Sequence[tuple[str, str]],
        versions: dict[str, str | None],
        checked: DockerPolicy | None,
        refusal: str | None,
    ) -> AutoBuildDocker | None:
        """Refuse a Docker build run the backend or a provider cannot serve.

        `checked` is the policy `refusal` was computed from, before the lock;
        a settings change in between must not slip through.
        """

        policy = store.coding_policy().docker
        if not policy.enabled:
            return None
        if checked is None or checked.to_dict() != policy.to_dict():
            raise ConflictError("Docker settings changed during setup; try again")
        if refusal is not None:
            raise StorageError(refusal)
        for name, agent in participants:
            if not docker_capable(agent, versions.get(agent)):
                raise StorageError(
                    f"{name} ({agent}) is not verified for Docker build runs "
                    f"(CLI {versions.get(agent)}); turn Docker off or re-run spikes S3/S4"
                )
        return AutoBuildDocker(
            backend=policy.backend or "lima",
            instance=policy.lima_instance,
            lima_version=policy.lima_version,
            host_loopback_closed=policy.host_loopback_closed,
            local_endpoint=policy.local_endpoint,
        )

    @staticmethod
    def _cli_notes(agents: Sequence[str], versions: dict[str, str | None]) -> list[str]:
        return sorted(
            {
                note
                for agent in agents
                if (note := cli_newer_than_verified(agent, versions.get(agent))) is not None
            }
        )

    @staticmethod
    def _require_build_ready(
        store: ProjectStore,
        participants: Sequence[tuple[str, str]],
        versions: dict[str, str | None],
        env_python: str | None,
    ) -> None:
        """Refuse a build run unless every agent's sandbox was spike-verified
        and the environment's Python still runs.

        `participants` are (name, agent) pairs. Shared by create() and
        resume(). A "ready" env whose probe failed is saved as "error", so
        the settings page offers Retry environment.
        """

        policy = store.coding_policy()
        if not policy.enabled:
            raise StorageError("Coding is not enabled for this project")
        if policy.env.status != "ready":
            raise StorageError("Coding environment is not ready")
        if env_python is None:
            store.set_coding_env(
                replace(
                    policy.env, status="error", error=env_broken_error(policy.env.dir),
                    updated_at=utc_now(),
                )
            )
            raise StorageError(env_broken_error(policy.env.dir))
        if first_unsafe_writable_root_character(str(store.project_path)) is not None:
            raise StorageError("project path cannot be expressed in a sandbox rule")
        for name, agent in participants:
            version = versions.get(agent)
            if version is None:
                raise StorageError(
                    f"{name} ({agent}): CLI version probe failed; check that "
                    "the CLI runs, then retry"
                )
            if not build_capable(agent, version):
                raise StorageError(
                    f"{name} ({agent}) is not verified for build runs (CLI {version})"
                )

    async def resume(
        self,
        project_id: str,
        auto_id: str,
        *,
        max_cycles: int,
        turn_timeout_seconds: int,
        pause_on_blocking_questions: bool | None = None,
        local: bool = True,
    ) -> AutoRunRecord:
        """Return a terminal Auto run to its parked cursor and drive it again."""

        if pause_on_blocking_questions is not None and type(pause_on_blocking_questions) is not bool:
            raise StorageError("Auto blocking-question choice is invalid")
        if self._quiescing:
            raise ConflictError("Auto manager is shutting down")
        # Fail fast on a run that is still going, so an active run is refused
        # immediately instead of waiting out the drain below. Every check here is
        # re-run under the locks; this one only avoids a pointless wait.
        if self.get(project_id, auto_id).status in ACTIVE_AUTO_STATUSES:
            raise ConflictError("Auto run is still active")
        # Drain an outgoing _drive task before validating: the terminal status and
        # the released reservation are visible before that task's `finally` runs,
        # so a resume issued in that window would otherwise race it. Awaiting
        # happens outside the lock set, because the task itself needs those locks
        # to finish.
        outgoing = self._tasks.get((project_id, auto_id))
        if outgoing is not None and not outgoing.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(outgoing),
                    self.settings.auto_resume_drain_seconds,
                )
            except asyncio.TimeoutError:
                raise ConflictError(
                    "Auto run is still finishing its previous turn; try again"
                ) from None
            except Exception:
                # The outgoing task's own failure is already recorded on the
                # record; resume validates that record below.
                pass

        pending = self.get(project_id, auto_id)
        pending_store = ProjectStore(self.registry.get(project_id))
        participant_ids = {participant.session_id for participant in pending.participants}
        pending_coders = code_sessions(
            pending_store, pending.kind,
            [session for session in pending_store.list_sessions() if session.id in participant_ids],
        )
        build_versions = (
            await self._build_versions(
                [participant.agent for participant in pending.participants]
            )
            if pending.kind == "build"
            else await self._build_versions([session.agent for session in pending_coders])
            if pending_coders
            else {}
        )
        env_python = (
            await self._env_python(ProjectStore(self.registry.get(project_id)))
            if pending.kind == "build"
            else None
        )
        docker_checked = (
            ProjectStore(self.registry.get(project_id)).coding_policy().docker
            if pending.kind == "build" or pending_coders
            else None
        )
        docker_refusal = (
            await self.docker.backend_refusal(docker_checked)
            if docker_checked is not None
            else None
        )
        project = self.registry.get(project_id)
        discovered = ProjectStore(project).list_sessions()
        all_session_ids = [session.id for session in discovered]
        async with self.locks.registry_project_sessions(project_id, all_session_ids):
            project = self.registry.get(project_id)
            store = ProjectStore(project)
            store.require_auto_migration_complete()
            sessions = store.list_sessions()
            if {item.id for item in sessions} != set(all_session_ids):
                raise ConflictError("project sessions changed during Auto resume")
            store.require_auto_inactive()
            # Quiescent, not idle. A failed round leaves its session persisted as
            # "error" with no process alive, and resuming from error is exactly
            # what this method exists to provide, so only a live run blocks.
            if any(session.status == "running" for session in sessions) or any(
                self.runner.active_key(project_id, session.id) is not None
                for session in sessions
            ):
                raise ConflictError(
                    "no project session may be running before Auto resumes"
                )

            record = store.load_auto_run(auto_id)
            cursor = reconstruct_resume_cursor(record)
            if cursor.current_cycle > AUTO_MAX_LIFETIME_CYCLES:
                raise StorageError(
                    "Auto run reached the lifetime cycle limit of "
                    f"{AUTO_MAX_LIFETIME_CYCLES} and cannot continue"
                )
            # Validate the edited limit against the reconstructed cycle, not the
            # stored one: resuming limit_reached with an unchanged limit would
            # otherwise start a cycle beyond it.
            floor = max(cursor.current_cycle, 1)
            if (
                type(max_cycles) is not int
                or not floor <= max_cycles <= AUTO_MAX_LIFETIME_CYCLES
            ):
                raise StorageError(
                    f"Auto cycle limit must be from {floor} through "
                    f"{AUTO_MAX_LIFETIME_CYCLES} to continue this run"
                )
            turn_timeout = validate_turn_timeout_seconds(
                turn_timeout_seconds,
                maximum=self.settings.max_run_timeout,
            )

            by_id = {item.id: item for item in sessions}
            if not local and any(
                participant.session_id in by_id and by_id[participant.session_id].code_execution
                for participant in record.participants
            ):
                raise CodeExecutionLocalOnly(CODE_EXECUTION_HERE)
            for participant in record.participants:
                session = by_id.get(participant.session_id)
                if session is None:
                    raise StorageError(
                        f"Auto participant {participant.name} is no longer in the project"
                    )
                if session.name != participant.name or session.agent != participant.agent:
                    raise StorageError(
                        f"Auto participant {participant.name} changed name or provider"
                    )
            if record.kind == "build":
                self._require_build_ready(
                    store,
                    [(participant.name, by_id[participant.session_id].agent) for participant in record.participants],
                    build_versions,
                    env_python,
                )
                record.cli_notes = self._cli_notes(
                    [participant.agent for participant in record.participants], build_versions
                )
                record.docker = self._require_docker_ready(
                    store,
                    [(participant.name, by_id[participant.session_id].agent) for participant in record.participants],
                    build_versions,
                    docker_checked,
                    docker_refusal,
                )
            elif record.kind == "discussion":
                coders = code_sessions(
                    store, record.kind,
                    [by_id[participant.session_id] for participant in record.participants],
                )
                record.docker = (
                    self._require_docker_ready(
                        store, [(session.name, session.agent) for session in coders],
                        build_versions, docker_checked, docker_refusal,
                    )
                    if coders
                    else None
                )

            # Every session is idle (checked above), so the folder can be
            # rewritten; the index the resumed turns read is recorded on the
            # resumption (Codex review B2). A run with its own copy keeps it.
            legacy_skills = store.skills_dir(record.id).is_dir()
            skill_snapshot = None
            continue_skills = None
            if not legacy_skills:
                skill_snapshot = await asyncio.to_thread(
                    refresh_skill_folder,
                    store.root,
                    skill_mode(record.kind),
                    skill_paths(store, record.kind),
                )
                if (
                    skill_snapshot is not None
                    and len(skill_snapshot.index) > SKILLS_INDEX_MAX_BYTES
                ):
                    raise StorageError(
                        f"The skills index would exceed {SKILLS_INDEX_MAX_BYTES} bytes; "
                        "list fewer skill files"
                    )
                if skill_snapshot is not None:
                    continue_skills = store.write_continue_skills(
                        record.id, len(record.resumptions) + 1, skill_snapshot.index
                    )

            # Re-verify every artifact the next turn will read (topic, preparations, baseline entries,
            # prior discussion outputs) rather than letting tampering surface mid-turn.
            self._discussion_context(store, record)

            snapshot = deepcopy(record)
            granted_at = datetime.now(UTC)
            if record.quota_pause is not None:
                paused_observation = record.quota_pause.observation
                record.quota_override = AutoQuotaOverride(
                    provider=paused_observation.provider,
                    account_key=paused_observation.account_key,
                    window=paused_observation.window,
                    resets_at=paused_observation.resets_at,
                    used_percent_at_grant=paused_observation.used_percent,
                    granted_at=granted_at,
                    granted_from_status=paused_observation.status,
                )
            else:
                record.quota_override = None
            # Model and effort are editable by design, so refresh them from the
            # live SessionConfig; _validate_auto_request compares the exact tuple
            # and would otherwise reject the first resumed turn.
            record.participants = [
                AutoParticipant(
                    session_id=participant.session_id,
                    name=participant.name,
                    agent=participant.agent,
                    model=by_id[participant.session_id].model,
                    effort=by_id[participant.session_id].effort,
                )
                for participant in record.participants
            ]
            record.resumptions = [
                *record.resumptions,
                AutoResumption(
                    resumed_at=granted_at.isoformat().replace("+00:00", "Z"),
                    from_status=record.status,
                    max_cycles=max_cycles,
                    turn_timeout_seconds=turn_timeout,
                    quota_override=record.quota_override,
                    skills_recorded=not legacy_skills,
                    skills=continue_skills,
                    skills_digest=(
                        skill_snapshot.digest if skill_snapshot is not None else None
                    ),
                ),
            ]
            record.status = cursor.status
            record.current_cycle = cursor.current_cycle
            record.next_participant = cursor.next_participant
            record.max_cycles = max_cycles
            record.future_turn_timeout_seconds = turn_timeout
            if pause_on_blocking_questions is not None:
                record.pause_on_blocking_questions = pause_on_blocking_questions
            record.finished_at = None
            record.terminal_reason = None
            if record.kind == "build":
                record.unavailable = []
            record.stop_requested = False
            record.stop_after_turn = False
            record.active_key = None
            record.active_timeout = None
            store.save_auto_run(record)
            try:
                store.publish_auto_reservation(auto_id)
            except Exception:
                # Mirror create(): publication is a failure boundary. Restore the
                # pre-resume terminal snapshot so a failed resume leaves no run
                # that is active on disk but driven by nobody.
                store.save_auto_run(snapshot)
                raise

        self._publish_status(record)
        LOGGER.info(
            "Auto run %s #%s resumed: %s, %d participants",
            project_id, record.number, record.kind, len(record.participants),
        )
        task = asyncio.create_task(
            self._drive(project_id, auto_id),
            name=f"delibra-auto-{auto_id}",
        )
        self._tasks[(project_id, auto_id)] = task
        return record

    def get(self, project_id: str, auto_id: str) -> AutoRunRecord:
        project = self.registry.get(project_id)
        return ProjectStore(project).load_auto_run(auto_id)

    def latest(self, project_id: str) -> AutoRunRecord | None:
        project = self.registry.get(project_id)
        records = ProjectStore(project).list_auto_runs()
        return records[-1] if records else None

    def publish_current_status(self, project_id: str, auto_id: str) -> AutoStatusEvent:
        return self._publish_status(self.get(project_id, auto_id))

    def publish_questions(self, project_id: str, auto_id: str) -> AutoStatusEvent:
        """Tell the browser a live turn saved questions; the status is unchanged."""

        return self._publish_status(self.get(project_id, auto_id), kind="questions")

    def _build_baseline(
        self,
        store: ProjectStore,
        sessions: Sequence[SessionConfig],
    ) -> tuple[bytes, list[AutoBaselineEntry]]:
        candidates: list[_BaselineCandidate] = []
        # Summaries stand in for everything a session retired, so they are
        # preferred candidates: charged first and never dropped in favour of a
        # newer ordinary round.
        mandatory: list[_BaselineCandidate] = []
        limit = self.settings.stateless_history_limit
        for session in sessions:
            summary = session.context_summary
            if summary is not None:
                contents = self._render_summary_entry(
                    session,
                    summary,
                    store.load_context_summary(session.id, summary, limit),
                )
                mandatory.append(
                    _BaselineCandidate(
                        session.id,
                        summary.source_round,
                        summary.created_at,
                        contents,
                    )
                )
            for record in session.rounds:
                if not self._baseline_eligible(record):
                    continue
                if record.n <= session.context_baseline_round:
                    # Retired by Clear or Compact. Re-admitting it here would
                    # undo the operation one Auto run later.
                    continue
                output = store.load_round_artifact(
                    session.id,
                    record.n,
                    "output",
                    limit,
                )
                prompt = (
                    b""
                    if record.auto is not None
                    else store.load_round_artifact(
                        session.id,
                        record.n,
                        "prompt",
                        limit,
                    )
                )
                contents = self._render_baseline_entry(session, record, prompt, output)
                candidates.append(
                    _BaselineCandidate(
                        session.id,
                        record.n,
                        record.started_at,
                        contents,
                    )
                )
        candidates.sort(key=lambda item: (item.started_at, item.session_id, item.round_n))
        selected: list[_BaselineCandidate] = []
        total = 0
        for candidate in mandatory:
            total += (2 if selected else 0) + len(candidate.contents)
            selected.append(candidate)
        if total > limit:
            # Creation is interactive, so refusing is safe. Starting a run on
            # history that misrepresents what these sessions know is not.
            raise StorageError(
                f"context summaries alone exceed the Auto baseline budget "
                f"({total} > {limit})"
            )
        for candidate in reversed(candidates):
            separator = 2 if selected else 0
            if (
                len(selected) >= self.settings.stateless_round_limit
                or total + separator + len(candidate.contents) > limit
            ):
                continue
            selected.append(candidate)
            total += separator + len(candidate.contents)
        selected.sort(key=lambda item: (item.started_at, item.session_id, item.round_n))

        baseline = bytearray()
        entries: list[AutoBaselineEntry] = []
        for candidate in selected:
            if baseline:
                baseline.extend(b"\n\n")
            offset = len(baseline)
            baseline.extend(candidate.contents)
            entries.append(
                AutoBaselineEntry(
                    session_id=candidate.session_id,
                    round_n=candidate.round_n,
                    started_at=candidate.started_at,
                    offset=offset,
                    length=len(candidate.contents),
                    sha256=sha256(candidate.contents).hexdigest(),
                )
            )
        return bytes(baseline), entries

    @staticmethod
    def _baseline_eligible(record: RoundRecord) -> bool:
        if record.status != "complete":
            return False
        if record.auto is not None:
            return record.auto.phase == "discussion"
        return record.source.type in {"user", "pass"}

    @staticmethod
    def _render_summary_entry(
        session: SessionConfig,
        summary: ContextSummaryArtifact,
        contents: bytes,
    ) -> bytes:
        """Frame a session summary exactly like any other baseline entry.

        Same untrusted framing, so the per-entry verification in the discussion
        prompt covers it for free, and labelled with the round it replaces so
        the entry stays traceable.
        """

        heading = (
            "# Conversation summary\n"
            f"Session: {session.id}\n"
            f"Summarized through round: {summary.source_round}\n"
            f"Created: {summary.created_at}\n\n"
        ).encode("utf-8")
        return b"\n".join(
            [heading, _untrusted_section("Context summary", contents)]
        )

    @staticmethod
    def _render_baseline_entry(
        session: SessionConfig,
        record: RoundRecord,
        prompt: bytes,
        output: bytes,
    ) -> bytes:
        heading = (
            "# Conversation entry\n"
            f"Session: {session.id}\n"
            f"Round: {record.n}\n"
            f"Agent: {record.agent}\n"
            f"Source: {record.source.type}\n\n"
        ).encode("utf-8")
        if record.auto is not None:
            heading += (
                f"Auto run: {record.auto.auto_id}\n"
                f"Auto cycle: {record.auto.cycle}\n"
                f"Auto position: {record.auto.position}\n\n"
            ).encode("utf-8")
        sections = [heading]
        if prompt:
            sections.append(_untrusted_section("Recorded prompt", prompt))
        sections.append(_untrusted_section("Completed output", output))
        return b"\n".join(sections)

    async def _drive(self, project_id: str, auto_id: str) -> None:
        try:
            while not self._quiescing:
                record = self.get(project_id, auto_id)
                participant = (
                    record.participants[record.next_participant]
                    if record.status == "discussing"
                    or (
                        record.status == "preparing"
                        and record.preparation_enabled
                        and record.next_participant < len(record.participants)
                    )
                    else None
                )
                quota_pause = (
                    await self.runner.quota_pause_observation(
                        participant.agent,
                        record.quota_override,
                    )
                    if participant is not None
                    else None
                )
                if quota_pause is not None and record.kind == "build":
                    await self._hand_over_before_turn(record)
                    continue
                if quota_pause is not None:
                    await self._pause_for_quota(record, quota_pause)
                    return
                if record.status == "preparing":
                    if not record.preparation_enabled:
                        await self._begin_discussion(record)
                    elif record.next_participant < len(record.participants):
                        skills_warning = await self._refresh_turn_skills(
                            ProjectStore(self.registry.get(project_id)), record
                        )
                        await self._run_preparation(record, skills_warning=skills_warning)
                    else:
                        await self._begin_discussion(record)
                    continue
                if record.status == "discussing":
                    if (
                        record.docker is not None
                        and (project_id, auto_id) not in self._docker_leases
                    ):
                        if not await self._acquire_docker(record):
                            return
                        continue
                    # A sibling step, never inside the post-turn locked block:
                    # that block must not make provider calls.
                    store = ProjectStore(self.registry.get(project_id))
                    # Before any rendering below, so the turn's Skills index
                    # and the folder it names agree.
                    skills_warning = await self._refresh_turn_skills(store, record)
                    if record.kind == "build":
                        due, frozen = await self._build_compaction_due(store, record), None
                    else:
                        due, frozen = self._compaction_decision(store, record)
                    if due:
                        await self._run_context_operation(record)
                        continue
                    await self._run_discussion(
                        record, context=frozen, skills_warning=skills_warning
                    )
                    continue
                return
            await self._transition_terminal(
                project_id,
                auto_id,
                "interrupted",
                "application shutdown",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.exception("Auto run %s failed", auto_id)
            try:
                await self._transition_terminal(
                    project_id,
                    auto_id,
                    "error",
                    self._error_reason(exc),
                )
            except Exception:
                LOGGER.exception("Auto run %s terminal transition failed", auto_id)
        finally:
            lease = self._docker_leases.pop((project_id, auto_id), None)
            if lease is not None:
                # Shielded: a VM must stop even if this task is cancelled.
                stopped = await asyncio.shield(self.docker.release(lease[1], owner=auto_id))
                if not stopped:
                    await self._record_docker_stop_failure(project_id, auto_id)
            # The terminal status and the released reservation become visible
            # before this pop runs, so a resume can already have installed a new
            # task under this key. Popping unconditionally would leave that task
            # untracked by Stop and by shutdown.
            key = (project_id, auto_id)
            if self._tasks.get(key) is asyncio.current_task():
                self._tasks.pop(key, None)

    async def _record_docker_stop_failure(self, project_id: str, auto_id: str) -> None:
        """The run has ended, but its VM may still run: say so on the run."""

        LOGGER.error("Docker VM of Auto run %s did not stop", auto_id)
        try:
            store = ProjectStore(self.registry.get(project_id))
            record = store.load_auto_run(auto_id)
            session_ids = [participant.session_id for participant in record.participants]
            async with self.locks.project_sessions(project_id, session_ids):
                current = store.load_auto_run(auto_id)
                if current.docker is not None:
                    current.docker = replace(current.docker, stop_failed=True)
                    store.save_auto_run(current)
            self._publish_status(current)
        except Exception:
            LOGGER.exception("Could not record the Docker stop failure of Auto run %s", auto_id)

    async def _acquire_docker(self, record: AutoRunRecord) -> bool:
        """Start and verify the run's Docker backend; park the run if it cannot."""

        store = ProjectStore(self.registry.get(record.project_id))
        try:
            access, state = await self.docker.acquire(
                record.project_id, store.project_path, store.coding_policy().docker,
                owner=record.id,
            )
        except DockerUnavailable as exc:
            await self._transition_terminal(
                record.project_id, record.id, "stopped",
                f"paused: Docker is unavailable: {exc}",
            )
            if isinstance(exc, DockerStopFailed):
                await self._record_docker_stop_failure(record.project_id, record.id)
            return False
        self._docker_leases[(record.project_id, record.id)] = (access, state)
        session_ids = [participant.session_id for participant in record.participants]
        async with self.locks.project_sessions(record.project_id, session_ids):
            current = store.load_auto_run(record.id)
            current.docker = state
            store.save_auto_run(current)
        self._publish_status(current)
        return True

    async def _pause_for_quota(
        self,
        record: AutoRunRecord,
        observation: RateLimitObservation,
    ) -> None:
        project = self.registry.get(record.project_id)
        store = ProjectStore(project)
        session_ids = [participant.session_id for participant in record.participants]
        async with self.locks.project_sessions(record.project_id, session_ids):
            current = store.load_auto_run(record.id)
            pause = AutoQuotaPause(
                observation=observation,
                paused_at=datetime.now(UTC),
            )
            current.quota_override = None
            window = "5-hour" if observation.window == "five_hour" else "weekly"
            remaining = observation.remaining_percent
            signal = (
                f"{remaining:g}% remaining"
                if remaining is not None
                else f"status {observation.status}"
            )
            self._transition_terminal_locked(
                store,
                current,
                "stopped",
                f"paused: {observation.provider.title()} {window} limit, {signal}",
                quota_pause=pause,
            )
        self._publish_status(current)

    def _halted_locked(
        self,
        store: ProjectStore,
        current: AutoRunRecord,
    ) -> bool:
        """Whether shutdown or Stop has claimed this run, transitioning it if so.

        One copy of the check every locked step makes before it starts work, so
        a change to what halts a run cannot land in four places and miss a
        fifth.
        """

        if self._quiescing:
            self._transition_terminal_locked(
                store,
                current,
                "interrupted",
                "application shutdown",
            )
            return True
        if current.stop_requested:
            self._transition_terminal_locked(
                store,
                current,
                "stopped",
                "stopped by user",
            )
            return True
        # The graceful stop is honoured here and nowhere else: every step that
        # would start new provider work passes through this guard, and no
        # post-turn block does, so the turn already in flight is recorded first.
        if current.stop_after_turn:
            self._transition_terminal_locked(
                store,
                current,
                "stopped",
                "stopped after the current turn by user",
            )
            return True
        return False

    async def _run_preparation(
        self, record: AutoRunRecord, *, skills_warning: str | None = None
    ) -> None:
        from app.runner import AutoRunRequest

        project = self.registry.get(record.project_id)
        store = ProjectStore(project)
        prompts = await self._turn_prompts(store, record)
        if prompts is None:
            return
        topic = store.load_auto_artifact(
            record.id,
            record.topic,
            self.settings.request_body_limit,
        )
        context = render_preparation_context(topic)
        turn_skills = self._turn_skills(store, record)
        if turn_skills is not None:
            context = _untrusted_section("Skills", turn_skills[1]) + context
        context_source, context_digest = store.write_auto_context(record.id, context)
        participant = record.participants[record.next_participant]
        key = None
        try:
            async with self.locks.registry_project_sessions(
                record.project_id,
                [participant.session_id],
            ):
                current = store.load_auto_run(record.id)
                if self._halted_locked(store, current):
                    terminal = current
                else:
                    round_n = store.allocate_round(participant.session_id)
                    staged = Path("inputs") / f"round-{round_n:02d}" / "auto-context.md"
                    skills_note = (
                        skills_turn_note(
                            turn_skills[0],
                            (store.workspace_dir(participant.session_id) / staged).as_posix(),
                            prompts=prompts,
                        )
                        if turn_skills is not None
                        else ""
                    )
                    request = AutoRunRequest(
                        auto_id=record.id,
                        phase="preparation",
                        cycle=None,
                        position=current.next_participant,
                        context_source=context_source,
                        context_root=store.auto_run_dir(record.id),
                        context_sha256=context_digest,
                        execution_prompt=preparation_prompt(staged.as_posix(), prompts=prompts) + skills_note,
                        initial_timeout_seconds=current.future_turn_timeout_seconds,
                        preserve_native_session=True,
                        ignore_returned_session=True,
                    )
                    key = await self.runner.start_auto_locked(
                        record.project_id,
                        participant.session_id,
                        request,
                    )
                    terminal = None
        finally:
            store.remove_auto_context(record.id, context_source)
        if terminal is not None:
            self._publish_status(terminal)
            return
        assert key is not None
        # Persisting active_key does not refresh the browser. Publish while the
        # key is live; otherwise the next automatic status event occurs only
        # after this round finishes and the timeline can never render it live.
        self.publish_current_status(record.project_id, record.id)
        result = await self.runner.wait(key)
        async with self.locks.project_sessions(record.project_id, [participant.session_id]):
            current = store.load_auto_run(record.id)
            if current.stop_requested:
                self._transition_terminal_locked(
                    store,
                    current,
                    "stopped",
                    "stopped by user",
                )
            elif result.status != "complete":
                self._transition_terminal_locked(
                    store,
                    current,
                    "error",
                    f"preparation provider failed: {result.error or result.status}",
                )
            else:
                if current.active_key != key:
                    raise ConflictError("Auto active preparation changed")
                store.load_round_artifact(
                    participant.session_id,
                    result.n,
                    "output",
                    self.settings.captured_output_limit,
                )
                digest = store.copy_auto_preparation(
                    record.id,
                    participant.session_id,
                    store.rounds_dir(participant.session_id)
                    / f"round-{result.n:02d}.md",
                    store.rounds_dir(participant.session_id),
                )
                current.preparations.append(
                    AutoTurn(
                        phase="preparation",
                        session_id=participant.session_id,
                        round_n=result.n,
                        cycle=None,
                        position=current.next_participant,
                        output_sha256=digest,
                        warning=skills_warning,
                        timeout=deepcopy(result.timeout),
                    )
                )
                current.active_key = None
                current.active_timeout = None
                current.next_participant += 1
                store.save_auto_run(current)
        self._publish_status(current)

    async def _begin_discussion(self, record: AutoRunRecord) -> None:
        session_ids = [participant.session_id for participant in record.participants]
        project = self.registry.get(record.project_id)
        store = ProjectStore(project)
        async with self.locks.project_sessions(record.project_id, session_ids):
            current = store.load_auto_run(record.id)
            if self._halted_locked(store, current):
                pass
            elif (
                current.preparation_enabled
                and len(current.preparations) != len(current.participants)
            ):
                raise ConflictError("Auto preparation set is incomplete")
            elif not current.preparation_enabled and current.preparations:
                raise ConflictError(
                    "Auto skipped preparation but has preparation entries"
                )
            else:
                for participant in current.participants:
                    session = store.load_session(participant.session_id)
                    session.cli_session_id = None
                    # The occupancy figure described the native context being
                    # discarded here; keeping it would report a manual
                    # conversation Auto has just thrown away.
                    session.context_observation = None
                    store.save_session(session)
                current.status = "discussing"
                current.current_cycle = 1
                current.next_participant = 0
                store.save_auto_run(current)
        self._publish_status(current)

    async def _run_context_operation(self, record: AutoRunRecord) -> None:
        """Run the retirement this run's policy asks for, at a due boundary."""

        if record.effective_context_policy.mode == "clear":
            await self._run_context_clear(record)
            return
        await self._run_context_compaction(record)

    def _record_compaction_attempt(
        self,
        record: AutoRunRecord,
        *,
        outcome: str,
        warning: str | None = None,
        round_n: int | None = None,
        session_id: str | None = None,
        summary_index: int | None = None,
    ) -> None:
        """Append one attempt, successful or not, and move 7b's counters."""

        policy = record.effective_context_policy
        record.compaction_attempts.append(
            AutoCompactionAttempt(
                trigger_key=auto_trigger_key(
                    policy.unit,
                    record.current_cycle,
                    len(record.discussion),
                ),
                unit=policy.unit,
                cycle=record.current_cycle,
                discussion_len=len(record.discussion),
                attempted_at=utc_now(),
                outcome=outcome,
                round_n=round_n,
                session_id=session_id,
                summary_index=summary_index,
                warning=warning,
            )
        )
        if outcome in {"summarized", "cleared"}:
            record.consecutive_compaction_failures = 0
            return
        if outcome in {"skipped_no_headroom", "skipped_overflow"}:
            # Structural: computed from topic, preparations and the previous
            # summary, none of which another discussion turn can shrink, so
            # re-testing them every cycle is pure waste.
            record.compaction_disabled_reason = warning or f"compaction {outcome}"
            return
        record.consecutive_compaction_failures += 1
        record.compaction_cooldown_until_discussion_len = compaction_cooldown_target(
            record
        )
        if (
            record.consecutive_compaction_failures
            >= self.settings.auto_compact_max_failures
        ):
            # A provider that has failed this many spaced-out compactions will
            # not succeed on the next one for reasons the run can influence.
            record.compaction_disabled_reason = (
                f"{record.consecutive_compaction_failures} consecutive compaction "
                "failures"
            )

    def _compaction_writer_exhausted(self, record: AutoRunRecord) -> bool:
        """Whether the writer's own cap stops this run attempting again.

        Enforced here rather than in the validator, whose limit sits above it:
        reaching a validator bound would make a live record unloadable, turning
        a cosmetic overflow into data loss.
        """

        if len(record.compaction_attempts) < AUTO_MAX_COMPACTION_ATTEMPTS:
            return False
        record.compaction_disabled_reason = "compaction attempt limit reached"
        return True

    async def _run_context_clear(self, record: AutoRunRecord) -> None:
        """Retire everything pending, synchronously and without a provider call.

        The retired content stays on disk and in the run history; it simply
        stops entering prompts.
        """

        project = self.registry.get(record.project_id)
        store = ProjectStore(project)
        session_ids = [participant.session_id for participant in record.participants]
        async with self.locks.project_sessions(record.project_id, session_ids):
            current = store.load_auto_run(record.id)
            if not self._halted_locked(store, current):
                if self._compaction_writer_exhausted(current):
                    store.save_auto_run(current)
                else:
                    current.retired_baseline_count = len(current.baseline_entries)
                    current.retired_discussion_count = len(current.discussion)
                    self._record_compaction_attempt(current, outcome="cleared")
                    store.save_auto_run(current)
        self._publish_status(current)

    async def _run_context_compaction(self, record: AutoRunRecord) -> None:
        attempt = 0
        while True:
            if await self._run_compaction_attempt(record, attempt) != "retry":
                return
            attempt += 1
            await self._backoff_before_retry(attempt)
            if self._quiescing:
                await self._transition_terminal(
                    record.project_id,
                    record.id,
                    "interrupted",
                    "application shutdown",
                )
                return
            if self.get(record.project_id, record.id).stop_requested:
                await self._transition_terminal(
                    record.project_id,
                    record.id,
                    "stopped",
                    "stopped by user",
                )
                return

    def _summarizer(self, record: AutoRunRecord) -> tuple[int, AutoParticipant]:
        """Who speaks this compaction, fully determined by the record."""

        summarizer = record.effective_context_policy.summarizer
        if summarizer == "next":
            index = record.next_participant
        else:
            index = next(
                (
                    position
                    for position, participant in enumerate(record.participants)
                    if participant.session_id == summarizer
                ),
                -1,
            )
            if index < 0:
                raise StorageError("Auto context summarizer is no longer a participant")
        return index, record.participants[index]

    async def _record_compaction_outcome(
        self,
        record: AutoRunRecord,
        *,
        outcome: str,
        warning: str | None,
    ) -> None:
        """Record an attempt that never reached a provider, under the run's locks."""

        project = self.registry.get(record.project_id)
        store = ProjectStore(project)
        session_ids = [participant.session_id for participant in record.participants]
        async with self.locks.project_sessions(record.project_id, session_ids):
            current = store.load_auto_run(record.id)
            if not self._halted_locked(store, current):
                self._record_compaction_attempt(
                    current,
                    outcome=outcome,
                    warning=warning,
                )
                store.save_auto_run(current)
        self._publish_status(current)

    async def _run_compaction_attempt(
        self,
        record: AutoRunRecord,
        attempt: int,
    ) -> Literal["done", "retry"]:
        from app.runner import AutoRunRequest

        project = self.registry.get(record.project_id)
        store = ProjectStore(project)
        prompts = await self._turn_prompts(store, record)
        if prompts is None:
            return "done"
        material = self._context_material(store, record)
        plan = self._plan_compaction(material)
        if plan.outcome != "ready":
            await self._record_compaction_outcome(
                record,
                outcome=plan.outcome,
                warning=plan.warning,
            )
            return "done"
        assert plan.rendered is not None
        position, participant = self._summarizer(record)
        context_source, context_digest = store.write_auto_context(
            record.id,
            plan.rendered,
        )
        key = None
        try:
            async with self.locks.registry_project_sessions(
                record.project_id,
                [participant.session_id],
            ):
                current = store.load_auto_run(record.id)
                if self._halted_locked(store, current):
                    finished = current
                elif self._compaction_writer_exhausted(current):
                    store.save_auto_run(current)
                    finished = current
                else:
                    round_n = store.allocate_round(participant.session_id)
                    staged = Path("inputs") / f"round-{round_n:02d}" / "auto-context.md"
                    request = AutoRunRequest(
                        auto_id=record.id,
                        phase="compaction",
                        cycle=current.current_cycle,
                        position=position,
                        context_source=context_source,
                        context_root=store.auto_run_dir(record.id),
                        context_sha256=context_digest,
                        execution_prompt=compaction_prompt(staged.as_posix(), prompts=prompts),
                        initial_timeout_seconds=current.future_turn_timeout_seconds,
                        preserve_native_session=False,
                        ignore_returned_session=True,
                    )
                    key = await self.runner.start_auto_locked(
                        record.project_id,
                        participant.session_id,
                        request,
                    )
                    finished = None
        finally:
            store.remove_auto_context(record.id, context_source)
        if finished is not None:
            self._publish_status(finished)
            return "done"
        assert key is not None
        # Persisting active_key does not refresh the browser. Publish while the
        # key is live; otherwise the next automatic status event occurs only
        # after this round finishes and the timeline can never render it live.
        self.publish_current_status(record.project_id, record.id)
        result = await self.runner.wait(key)
        outcome: Literal["done", "retry"] = "done"
        async with self.locks.project_sessions(
            record.project_id,
            [participant.session_id],
        ):
            current = store.load_auto_run(record.id)
            if current.stop_requested:
                self._transition_terminal_locked(
                    store,
                    current,
                    "stopped",
                    "stopped by user",
                )
            elif result.status != "complete":
                outcome = self._classify_compaction_failure(
                    store,
                    current,
                    result,
                    attempt=attempt,
                    session_id=participant.session_id,
                )
            else:
                if current.active_key != key:
                    raise ConflictError("Auto active compaction changed")
                self._commit_compaction_locked(
                    store,
                    current,
                    material,
                    plan,
                    result=result,
                    session_id=participant.session_id,
                )
        self._publish_status(current)
        return outcome

    def _classify_compaction_failure(
        self,
        store: ProjectStore,
        current: AutoRunRecord,
        result: RoundRecord,
        *,
        attempt: int,
        session_id: str,
    ) -> Literal["done", "retry"]:
        """A failed compaction must never end the run.

        No content is lost -- nothing is retired -- and the render-time budget
        still protects every later prompt, which is exactly the behaviour the
        run had before Phase 7. Quota is the one exception, because a 429 says
        the account cannot spend anything at all.
        """

        category = result.error_category or "permanent"
        if category == "quota":
            current.quota_override = None
            self._transition_terminal_locked(
                store,
                current,
                "stopped",
                "paused: provider quota exhausted during compaction",
            )
            return "done"
        if is_retryable(category) and attempt < self.settings.auto_turn_retries:
            current.active_key = None
            current.active_timeout = None
            store.save_auto_run(current)
            return "retry"
        current.active_key = None
        current.active_timeout = None
        self._record_compaction_attempt(
            current,
            outcome="failed",
            warning=f"compaction provider failed: {result.error or result.status}",
            round_n=result.n,
            session_id=session_id,
        )
        store.save_auto_run(current)
        return "done"

    def _commit_compaction_locked(
        self,
        store: ProjectStore,
        current: AutoRunRecord,
        material: AutoMaterial,
        plan: CompactionPlan,
        *,
        result: RoundRecord,
        session_id: str,
    ) -> None:
        """Adopt a completed summary, or record why it was rejected.

        The per-attempt budget was a prediction; reading the real output within
        it and rendering the real post-compaction prompt is the check. A summary
        that fails it retires nothing, so the run continues on exactly the
        material it already had.
        """

        current.active_key = None
        current.active_timeout = None
        try:
            body = store.load_round_artifact(
                session_id,
                result.n,
                "output",
                plan.max_summary,
            )
        except StorageError as exc:
            self._record_compaction_attempt(
                current,
                outcome="failed",
                warning=f"Auto summary was rejected: {exc}",
                round_n=result.n,
                session_id=session_id,
            )
            store.save_auto_run(current)
            return
        if not self._post_compaction_fits(material, body):
            self._record_compaction_attempt(
                current,
                outcome="failed",
                warning=(
                    f"the {len(body)}-byte Auto summary does not leave a "
                    "renderable next prompt"
                ),
                round_n=result.n,
                session_id=session_id,
            )
            store.save_auto_run(current)
            return
        index = len(current.summaries) + 1
        digest = store.copy_auto_summary(
            current.id,
            index,
            store.rounds_dir(session_id) / f"round-{result.n:02d}.md",
            store.rounds_dir(session_id),
        )
        current.summaries.append(
            AutoSummary(
                path=f"summaries/{index:02d}.md",
                sha256=digest,
                created_at=utc_now(),
                cycle=current.current_cycle,
                round_n=result.n,
                session_id=session_id,
                retired_baseline_count=len(current.baseline_entries),
                retired_discussion_count=len(current.discussion),
                dropped_entries=plan.dropped_entries,
            )
        )
        current.retired_baseline_count = len(current.baseline_entries)
        current.retired_discussion_count = len(current.discussion)
        self._record_compaction_attempt(
            current,
            outcome="summarized",
            warning=plan.warning,
            round_n=result.n,
            session_id=session_id,
            summary_index=index - 1,
        )
        # current_cycle and next_participant are deliberately untouched:
        # compaction is not a discussion turn and must not consume a slot.
        store.save_auto_run(current)

    def _classify_turn_failure(
        self,
        store: ProjectStore,
        current: AutoRunRecord,
        result: RoundRecord,
        *,
        attempt: int,
        phase: str,
    ) -> Literal["done", "retry"]:
        """Decide whether a failed Auto turn retries, pauses, or ends the run.

        Must be called with the participant's session lock held.
        """

        category = result.error_category or "permanent"
        reason = f"{phase} provider failed: {result.error or result.status}"
        if current.kind == "build":
            if category == "quota":
                self._hand_over_locked(store, current, "quota", result.n)
                return "done"
            if is_retryable(category) and attempt >= self.settings.auto_turn_retries:
                self._hand_over_locked(store, current, "retries exhausted", result.n)
                return "done"
        if category == "quota":
            # A provider 429 proves the call cannot succeed; retrying it burns
            # nothing but latency. Pause to a resumable stopped instead, so
            # Continue Auto can recover the run.
            current.quota_override = None
            self._transition_terminal_locked(
                store,
                current,
                "stopped",
                f"paused: provider quota exhausted during {phase}",
            )
            return "done"
        if is_retryable(category) and attempt < self.settings.auto_turn_retries:
            # start_auto_locked rejects a new turn while either field is set, and
            # only _transition_terminal_locked clears them today, so clear and
            # persist them before the next attempt.
            current.active_key = None
            current.active_timeout = None
            store.save_auto_run(current)
            return "retry"
        self._transition_terminal_locked(store, current, "error", reason)
        return "done"

    async def _backoff_before_retry(self, attempt: int) -> None:
        """Bounded exponential backoff: base * 2**(k-1), capped at 4 * base."""

        base = self.settings.auto_retry_backoff_seconds
        await asyncio.sleep(min(base * 2 ** (attempt - 1), 4 * base))

    async def _run_discussion(
        self,
        record: AutoRunRecord,
        *,
        context: bytes | None = None,
        skills_warning: str | None = None,
    ) -> None:
        attempt = 0
        while True:
            # Only the first attempt may reuse the frozen candidate rendering;
            # a retry re-renders, because the record it describes was reloaded.
            if await self._run_discussion_attempt(
                record,
                attempt,
                context if attempt == 0 else None,
                skills_warning=skills_warning,
            ) != "retry":
                return
            attempt += 1
            await self._backoff_before_retry(attempt)
            # Honour Stop and shutdown between attempts; each attempt is a fresh
            # round, so the failed one stays visible in the session history.
            if self._quiescing:
                await self._transition_terminal(
                    record.project_id,
                    record.id,
                    "interrupted",
                    "application shutdown",
                )
                return
            if self.get(record.project_id, record.id).stop_requested:
                await self._transition_terminal(
                    record.project_id,
                    record.id,
                    "stopped",
                    "stopped by user",
                )
                return

    async def _run_discussion_attempt(
        self,
        record: AutoRunRecord,
        attempt: int,
        frozen_context: bytes | None = None,
        *,
        skills_warning: str | None = None,
    ) -> Literal["done", "retry"]:
        from app.runner import AutoRunRequest

        project = self.registry.get(record.project_id)
        store = ProjectStore(project)
        lease = None
        if record.kind == "build":
            refusal = await self._build_turn_refusal(record)
            if refusal is not None:
                await self._transition_terminal(
                    record.project_id, record.id, "error", refusal
                )
                return "done"
            lease = self._docker_leases.get((record.project_id, record.id))
            if record.docker is not None and lease is None:
                await self._transition_terminal(
                    record.project_id, record.id, "error",
                    "Docker lease is missing for this build turn",
                )
                return "done"
            # Prime the cache outside the session lock; the call inside
            # _build_coding_context then reads it.
            await self.runner.developer_tools()
        coding_turn = code_on(store, record, record.participants[record.next_participant].session_id)
        if coding_turn:
            lease = self._docker_leases.get((record.project_id, record.id))
            refusal = await self._code_turn_refusal(record, docker=lease is not None)
            if refusal is None and record.docker is not None and lease is None:
                refusal = "Docker lease is missing for this code-execution turn"
            if refusal is not None:
                await self._transition_terminal(record.project_id, record.id, "error", refusal)
                return "done"
            await self.runner.developer_tools()
        prompts = await self._turn_prompts(store, record)
        if prompts is None:
            return "done"
        if record.kind == "build":
            # Build turns add guidance/handover sections, so a frozen
            # compaction rendering made without them is never reused.
            context = await self._build_turn_context(store, record, prompts=prompts)
        elif coding_turn:
            # Guidance and the code-execution skills: never the frozen rendering.
            context = self._code_turn_context(store, record)
        else:
            context = (
                frozen_context
                if frozen_context is not None
                else self._discussion_turn_context(store, record)
            )
        context_source, context_digest = store.write_auto_context(record.id, context)
        participant = record.participants[record.next_participant]
        outbox_root = self._outbox_root(store, record, participant.session_id)
        download_policy, download_unavailable = self._download_policy(store, record, participant)
        temp_root = self._outbox_root(store, record, participant.session_id)
        downloads_on = download_policy is not None and download_policy.enabled
        convert_on = download_policy is not None and download_policy.convert
        spool_notes = ""
        view: QuestionView | None = None
        notes_view: NoteView | None = None
        unavailable: str | None = None
        turn_cycle: int | None = None
        spool_dir: Path | None = None
        key = None
        try:
            async with self.locks.registry_project_sessions(
                record.project_id,
                [participant.session_id],
            ):
                current = store.load_auto_run(record.id)
                if self._halted_locked(store, current):
                    terminal = current
                else:
                    # Before the round exists, so a failure here orphans nothing.
                    view, view_path, spool_dir, unavailable = self._prepare_questions_locked(
                        store, current, participant.session_id,
                        participant.agent, outbox_root
                    )
                    turn_cycle = current.current_cycle
                    if download_policy is not None:
                        spool_notes = "".join(turn_spool_notes(
                            temp_root, download_policy, agent=participant.agent,
                            build=current.kind == "build", prompts=prompts,
                        ))
                    notes_view, notes_path, notes_live = self._prepare_notes_locked(
                        store, current, view_path
                    )
                    marks_path = (
                        spool_dir.with_name(MARKS_NAME) if spool_dir is not None else None
                    )
                    turn_skills = self._turn_skills(
                        store, current, "build" if coding_turn else None
                    )
                    code_paths: CodeScope | None = None
                    code_note = ""
                    if coding_turn:
                        policy = store.coding_policy()
                        code_paths = code_scope(
                            store, store.load_session(participant.session_id),
                            global_code_roots(self.settings.home),
                        )
                        code_note = " " + render_code_execution_note(
                            prompts, project=store.project_path,
                            env=store.project_path / policy.env.dir, scope=code_paths,
                            hosts=policy.network_allowlist,
                        ) + (
                            docker_note(current.docker.backend, prompts=prompts)
                            if current.docker is not None
                            else ""
                        )
                    round_n = store.allocate_round(participant.session_id)
                    staged = Path("inputs") / f"round-{round_n:02d}" / "auto-context.md"
                    skills_note = (
                        skills_turn_note(
                            turn_skills[0],
                            (store.workspace_dir(participant.session_id) / staged).as_posix(),
                            prompts=prompts,
                        )
                        if turn_skills is not None
                        else ""
                    )
                    request = AutoRunRequest(
                        auto_id=record.id,
                        phase="discussion",
                        cycle=current.current_cycle,
                        position=current.next_participant,
                        context_source=context_source,
                        context_root=store.auto_run_dir(record.id),
                        context_sha256=context_digest,
                        execution_prompt=(
                            (
                                build_turn_prompt(
                                    (store.workspace_dir(participant.session_id) / staged).as_posix(),
                                    prompts=prompts,
                                )
                                + (
                                    docker_note(current.docker.backend, prompts=prompts)
                                    if current.docker is not None
                                    else ""
                                )
                                + skills_note
                                + (
                                    guidance_gate_note(spool_dir is not None, prompts=prompts)
                                    if current.guidance is not None or turn_skills is not None
                                    else ""
                                )
                                + disagreement_note(spool_dir is not None, prompts=prompts)
                                + spool_notes
                            )
                            if current.kind == "build"
                            else (
                                discussion_prompt(staged.as_posix(), prompts=prompts)
                                + code_note
                                + skills_note
                                + (
                                    guidance_gate_note(spool_dir is not None, prompts=prompts)
                                    if turn_skills is not None
                                    or (coding_turn and store.coding_policy().guidance_files)
                                    else ""
                                )
                                + disagreement_note(spool_dir is not None, prompts=prompts)
                                + spool_notes
                            )
                        ) + questions_prompt(
                            view_path, spool_dir, pause_enabled=current.pause_on_blocking_questions,
                            prompts=prompts,
                        ) + notes_prompt(notes_path, live=notes_live, marks_path=marks_path, prompts=prompts),
                        build=current.kind == "build",
                        docker=lease[0] if lease is not None else None,
                        downloads=downloads_on,
                        convert=convert_on,
                        code_execution=coding_turn,
                        code_scope=code_paths,
                        initial_timeout_seconds=current.future_turn_timeout_seconds,
                        preserve_native_session=False,
                        ignore_returned_session=True,
                    )
                    key = await self.runner.start_auto_locked(
                        record.project_id,
                        participant.session_id,
                        request,
                    )
                    terminal = None
        finally:
            store.remove_auto_context(record.id, context_source)
        if terminal is not None:
            self._publish_status(terminal)
            return "done"
        assert key is not None
        live = (
            LiveQuestions(
                QuestionStore(store.root, self.settings.auto_questions_view_limit),
                spool_dir,
                asked_by=participant.session_id,
                asked_by_name=participant.name,
                auto_run=record.number,
                cycle=turn_cycle,
                round_n=key.round_n,
            )
            if spool_dir is not None
            else None
        )
        # Persisting active_key does not refresh the browser. Publish while the
        # key is live; otherwise the next automatic status event occurs only
        # after this round finishes and the timeline can never render it live.
        self.publish_current_status(record.project_id, record.id)
        watch = self._start_question_watch(record, participant.session_id, live)
        download_turn = None
        if download_policy is not None and self.downloads is not None:
            download_turn = DownloadTurn(
                project_id=record.project_id, project_root=store.project_path,
                store_root=store.root, temp_dir=temp_root,
                auto_run=record.number, cycle=turn_cycle, round_n=key.round_n,
                agent=participant.session_id, agent_name=participant.name,
                session_id=participant.session_id, policy=download_policy,
                convert=download_policy.convert,
                prompts_loader=partial(load_prompts, self.settings.home, store),
            )
            self.downloads.begin_turn(download_turn)
        try:
            result = await self.runner.wait(key)
        finally:
            await self._stop_question_watch(watch)
            if download_turn is not None:
                await self.downloads.stop_watch(download_turn)
                # Every outcome keeps what the agent requested, as for questions.
                self.downloads.harvest(download_turn, final=True)
                self.downloads.end_turn(download_turn)
        if download_turn is not None and result.status == "complete":
            # Only a completed turn decides a pause; a stopped or failed one
            # is not held up by slow model checks (they finish in background).
            await self.downloads.settle(download_turn)
        outcome: Literal["done", "retry"] = "done"
        async with self.locks.project_sessions(record.project_id, [participant.session_id]):
            current = store.load_auto_run(record.id)
            # Every outcome keeps what the agent asked (user decision 4-5).
            if live is not None:
                live.harvest(final=True)
            if current.stop_requested:
                discard_outbox(outbox_root, name=MARKS_NAME)
                if live is not None:
                    live.mark_outcome("stopped")
                self._transition_terminal_locked(
                    store,
                    current,
                    "stopped",
                    "stopped by user",
                )
            elif result.status != "complete":
                discard_outbox(outbox_root, name=MARKS_NAME)
                if live is not None:
                    live.mark_outcome("failed")
                outcome = self._classify_turn_failure(
                    store,
                    current,
                    result,
                    attempt=attempt,
                    phase="discussion",
                )
            else:
                if current.active_key != key or result.auto is None:
                    raise ConflictError("Auto active discussion changed")
                output = store.load_round_artifact(
                    participant.session_id,
                    result.n,
                    "output",
                    self.settings.captured_output_limit,
                )
                digest = sha256(output).hexdigest()
                build_warning = (
                    await self._commit_build_turn(store, current, participant, output)
                    if current.kind == "build"
                    else None
                )
                asked = live.asked if live is not None else []
                marked, marks_warning = self._harvest_note_marks(outbox_root)
                assert notes_view is not None
                credit, note_warning = self._deliver_notes_locked(
                    store, current, participant.session_id, notes_view.seen, marked
                )
                assert view is not None
                current.discussion.append(
                    AutoTurn(
                        phase="discussion",
                        session_id=participant.session_id,
                        round_n=result.n,
                        cycle=current.current_cycle,
                        position=current.next_participant,
                        output_sha256=digest,
                        verdict=result.auto.verdict or "continue",
                        warning="; ".join(
                            item
                            for item in (
                                skills_warning,
                                build_warning,
                                unavailable,
                                download_unavailable,
                                *(
                                    self.downloads.turn_warnings(download_turn)
                                    if download_turn is not None
                                    else ()
                                ),
                                *(live.warnings if live is not None else ()),
                                marks_warning,
                                note_warning,
                            )
                            if item
                        ) or None,
                        timeout=deepcopy(result.timeout),
                        questions_sha256=view.sha256,
                        questions_seen=list(view.seen) or None,
                        asked=[question.id for question in asked] or None,
                        notes_sha256=notes_view.sha256,
                        notes_seen=list(notes_view.seen) or None,
                        notes_marked=list(credit.marked) or None,
                    )
                )
                current.active_key = None
                current.active_timeout = None
                self._advance_discussion_locked(store, current)
                self._pause_for_blocking_questions_locked(store, current, participant, asked)
                if download_turn is not None:
                    self._pause_for_download_approval_locked(
                        store, current, participant, self.downloads.turn_awaiting(download_turn)
                    )
        self._publish_status(current)
        return outcome

    def _discussion_context(
        self,
        store: ProjectStore,
        record: AutoRunRecord,
        *,
        reserve: int = 0,
    ) -> bytes:
        limit = self.settings.stateless_history_limit - reserve
        if limit <= 0:
            raise StorageError("build context sections leave no room for the discussion")
        material = self._context_material(store, record)
        topic = material.topic
        preparations = material.preparations
        baseline_entries = material.baseline_entries
        discussion_entries = material.discussion_entries
        summary = material.summary

        mandatory = render_discussion_context(
            topic,
            preparations=preparations,
            baseline_entries=[],
            discussion_entries=[],
            summary=summary,
        )
        if len(mandatory) > limit:
            raise StorageError("mandatory Auto discussion material exceeds context limit")
        pool: list[tuple[str, ContextEntry]] = [
            *(('baseline', entry) for entry in baseline_entries),
            *(('discussion', entry) for entry in discussion_entries),
        ]
        selected: list[tuple[str, ContextEntry]] = []
        newest_discussion = discussion_entries[-1] if discussion_entries else None
        for kind, entry in reversed(pool):
            if len(selected) >= self.settings.stateless_round_limit:
                continue
            candidate = [entry, *(item[1] for item in reversed(selected))]
            candidate_baseline = [item for item in candidate if item in baseline_entries]
            candidate_discussion = [item for item in candidate if item in discussion_entries]
            rendered = render_discussion_context(
                topic,
                preparations=preparations,
                baseline_entries=candidate_baseline,
                discussion_entries=candidate_discussion,
                summary=summary,
            )
            if len(rendered) <= limit:
                selected.append((kind, entry))
            elif entry is newest_discussion:
                raise StorageError("newest Auto discussion entry exceeds context limit")
        selected.reverse()
        return render_discussion_context(
            topic,
            preparations=preparations,
            baseline_entries=[entry for kind, entry in selected if kind == "baseline"],
            discussion_entries=[
                entry for kind, entry in selected if kind == "discussion"
            ],
            summary=summary,
        )

    def _compaction_decision(
        self,
        store: ProjectStore,
        record: AutoRunRecord,
    ) -> tuple[bool, bytes | None]:
        """Decide the boundary and, for the prompt-size unit, freeze the render.

        The rendering measured is the prompt *about to be sent*, not the one
        already sent: the response that just landed is what pushes the next
        prompt over the threshold, so measuring the previous one would dispatch
        one oversized turn and notice afterwards. Below the threshold the frozen
        bytes are handed straight to the turn they were rendered for, so there
        is no time-of-check/time-of-use gap; at or above they are discarded and
        the turn re-renders after the retirement counters move.

        The frozen rendering is a signal, never the compaction input: it has
        already dropped the oldest entries to fit the prompt budget, and
        summarizing that set while retiring the full one would destroy exactly
        the entries compaction exists to preserve.
        """

        policy = record.effective_context_policy
        if policy.mode == "off" or record.compaction_disabled_reason is not None:
            return False, None
        if policy.unit != "context":
            return (
                compaction_boundary_due(
                    record,
                    prompt_limit=self.settings.stateless_history_limit,
                ),
                None,
            )
        # A code-execution speaker's context carries guidance and its own skills,
        # so that is what is measured; it always re-renders, never frozen (R1-R8).
        code_speaker = record.next_participant < len(record.participants) and code_on(
            store, record, record.participants[record.next_participant].session_id
        )
        frozen = (
            self._code_turn_context(store, record)
            if code_speaker
            else self._discussion_turn_context(store, record)
        )
        due = compaction_boundary_due(
            record,
            prompt_limit=self.settings.stateless_history_limit,
            rendered_bytes=len(frozen),
        )
        return due, None if due or code_speaker else frozen

    async def _build_compaction_due(self, store: ProjectStore, record: AutoRunRecord) -> bool:
        """Build twin of _compaction_decision: it measures the build turn's own
        prompt, guidance and handover included. Never frozen: build turns
        always re-render."""

        policy = record.effective_context_policy
        if policy.mode == "off" or record.compaction_disabled_reason is not None:
            return False
        rendered = (
            len(await self._build_turn_context(store, record))
            if policy.unit == "context"
            else None
        )
        return compaction_boundary_due(
            record,
            prompt_limit=self.settings.stateless_history_limit,
            rendered_bytes=rendered,
        )

    def _context_material(
        self,
        store: ProjectStore,
        record: AutoRunRecord,
    ) -> AutoMaterial:
        """Every unretired, digest-verified piece of this run's own material.

        One loader for three readers -- the discussion prompt, 7e's headroom,
        and the compaction input -- so a compaction can never summarize a
        different set of entries from the one it is about to retire.
        """

        topic = store.load_auto_artifact(
            record.id,
            record.topic,
            self.settings.request_body_limit,
        )
        preparations = [
            ContextEntry(
                (
                    f"participant {turn.position + 1} {turn.session_id} "
                    f"sha256={turn.output_sha256}"
                ),
                store.load_auto_preparation(
                    record.id,
                    turn.session_id,
                    turn.output_sha256,
                    self.settings.captured_output_limit,
                ),
            )
            for turn in record.preparations
        ]
        baseline_bytes = store.load_auto_artifact(
            record.id,
            record.baseline,
            self.settings.stateless_history_limit,
        )
        baseline_entries: list[ContextEntry] = []
        previous_end = 0
        for entry in record.baseline_entries[record.retired_baseline_count:]:
            end = entry.offset + entry.length
            if (
                entry.offset < 0
                or entry.length <= 0
                or entry.offset < previous_end
                or end > len(baseline_bytes)
            ):
                raise OwnershipError("Auto baseline entry range is invalid")
            contents = baseline_bytes[entry.offset:end]
            if (
                len(contents) != entry.length
                or sha256(contents).hexdigest() != entry.sha256
            ):
                raise OwnershipError("Auto baseline entry digest does not match")
            previous_end = end
            baseline_entries.append(
                ContextEntry(
                    (
                        f"{entry.started_at} {entry.session_id} round {entry.round_n} "
                        f"sha256={entry.sha256}"
                    ),
                    contents,
                )
            )
        discussion_entries: list[ContextEntry] = []
        for turn in record.discussion[record.retired_discussion_count:]:
            contents = store.load_round_artifact(
                turn.session_id,
                turn.round_n,
                "output",
                self.settings.captured_output_limit,
            )
            if sha256(contents).hexdigest() != turn.output_sha256:
                raise OwnershipError("Auto discussion output digest does not match")
            discussion_entries.append(
                ContextEntry(
                    (
                        f"cycle {turn.cycle} participant {turn.position + 1} "
                        f"{turn.session_id} sha256={turn.output_sha256}"
                    ),
                    contents,
                )
            )
        return AutoMaterial(
            topic=topic,
            preparations=preparations,
            baseline_entries=baseline_entries,
            discussion_entries=discussion_entries,
            summary=self._summary_entry(store, record),
        )

    def _compaction_headroom(self, material: AutoMaterial) -> int:
        """The largest summary that still leaves a renderable next prompt.

        ``fixed`` is produced by the same call the next turn will make, with an
        empty body and the real label, so every heading, separator and trailing
        newline is counted exactly once and the arithmetic cannot drift from the
        renderer. The model is that everything pending is summarized and
        retired, so the post-compaction prompt is topic + preparations + one
        summary section.
        """

        fixed = len(
            render_discussion_context(
                material.topic,
                preparations=material.preparations,
                baseline_entries=[],
                discussion_entries=[],
                summary=ContextEntry(AUTO_SUMMARY_LABEL, b""),
            )
        )
        return min(
            self.settings.effective_auto_compact_output_limit,
            self.settings.stateless_history_limit - fixed,
        )

    def _post_compaction_fits(self, material: AutoMaterial, body: bytes) -> bool:
        """Whether the real post-compaction prompt fits, rendered not estimated."""

        rendered = render_discussion_context(
            material.topic,
            preparations=material.preparations,
            baseline_entries=[],
            discussion_entries=[],
            summary=ContextEntry(AUTO_SUMMARY_LABEL, body),
        )
        return len(rendered) <= self.settings.stateless_history_limit

    def _plan_compaction(self, material: AutoMaterial) -> CompactionPlan:
        """Decide, without calling a provider, whether this compaction can work.

        Both skip outcomes are properties of fixed inputs -- topic, preparations
        and the previous summary, none of which another discussion turn can
        shrink -- so 7b treats them as structural and disables the policy rather
        than re-testing them every cycle.
        """

        max_summary = self._compaction_headroom(material)
        minimum = self.settings.effective_auto_compact_min_output
        if max_summary < minimum:
            # Paying for a summary that cannot be rendered afterwards is
            # strictly worse than not compacting at all.
            return CompactionPlan(
                outcome="skipped_no_headroom",
                max_summary=max_summary,
                rendered=None,
                dropped_entries=(),
                warning=(
                    "no headroom for an Auto summary: mandatory material and "
                    "summary framing take "
                    f"{self.settings.stateless_history_limit - max_summary} of "
                    f"{self.settings.stateless_history_limit} bytes, leaving "
                    f"{max_summary} against a {minimum}-byte minimum"
                ),
            )
        limit = self.settings.effective_auto_compact_input_limit
        mandatory = len(
            render_compaction_context(
                material.topic,
                preparations=material.preparations,
                previous_summary=material.summary,
                baseline_entries=[],
                discussion_entries=[],
            )
        )
        if mandatory > limit:
            return CompactionPlan(
                outcome="skipped_overflow",
                max_summary=max_summary,
                rendered=None,
                dropped_entries=(),
                warning=(
                    "Auto compaction input cannot fit its mandatory material: "
                    f"{mandatory} bytes against a {limit}-byte limit"
                ),
            )
        pending = [
            *(("baseline", entry) for entry in material.baseline_entries),
            *(("discussion", entry) for entry in material.discussion_entries),
        ]
        selected: list[tuple[str, ContextEntry]] = []
        dropped: list[str] = []
        for kind, entry in reversed(pending):
            candidate = [(kind, entry), *selected]
            rendered = render_compaction_context(
                material.topic,
                preparations=material.preparations,
                previous_summary=material.summary,
                baseline_entries=[
                    item for item_kind, item in candidate if item_kind == "baseline"
                ],
                discussion_entries=[
                    item for item_kind, item in candidate if item_kind == "discussion"
                ],
            )
            if len(rendered) <= limit:
                selected = candidate
            else:
                # The one place content is deliberately discarded. These are the
                # same oldest entries the discussion renderer already drops
                # silently; here the drop is explicit, audited and surfaced.
                dropped.append(entry.label)
        dropped.reverse()
        return CompactionPlan(
            outcome="ready",
            max_summary=max_summary,
            rendered=render_compaction_context(
                material.topic,
                preparations=material.preparations,
                previous_summary=material.summary,
                baseline_entries=[
                    entry for kind, entry in selected if kind == "baseline"
                ],
                discussion_entries=[
                    entry for kind, entry in selected if kind == "discussion"
                ],
            ),
            dropped_entries=tuple(dropped),
            warning=(
                f"{len(dropped)} Auto entries were dropped without being "
                f"summarized to fit the {limit}-byte compaction input limit"
                if dropped
                else None
            ),
        )

    def _summary_entry(
        self,
        store: ProjectStore,
        record: AutoRunRecord,
    ) -> ContextEntry | None:
        """The newest Auto summary, digest-verified, or nothing.

        Only the newest is rendered: the older ones are audit, and re-admitting
        them would restore material the newest one already stands for. A missing
        or tampered summary raises like every other Auto artifact -- it stands in
        for content the run has stopped sending, so failing closed is the only
        honest answer.
        """

        summary = record.latest_summary
        if summary is None:
            return None
        return ContextEntry(
            AUTO_SUMMARY_LABEL,
            store.load_auto_summary(
                record.id,
                summary,
                self.settings.captured_output_limit,
            ),
        )

    def _advance_discussion_locked(
        self,
        store: ProjectStore,
        record: AutoRunRecord,
    ) -> None:
        if record.kind == "build":
            self._advance_build_locked(store, record)
            return
        latest = record.discussion[-1]
        last_participant = record.next_participant == len(record.participants) - 1
        if (
            record.agreement_policy == "first_agree"
            and record.current_cycle > 1
            and latest.verdict == "agree"
        ):
            self._transition_terminal_locked(
                store,
                record,
                "converged",
                "first participant agreement",
            )
            return
        if not last_participant:
            record.next_participant += 1
            store.save_auto_run(record)
            return
        cycle_turns = [
            turn for turn in record.discussion if turn.cycle == record.current_cycle
        ]
        unanimous = len(cycle_turns) == len(record.participants) and all(
            turn.verdict == "agree" for turn in cycle_turns
        )
        initial_first_agreement = (
            record.agreement_policy == "first_agree"
            and record.current_cycle == 1
            and len(cycle_turns) == len(record.participants)
            and any(turn.verdict == "agree" for turn in cycle_turns)
        )
        if initial_first_agreement:
            self._transition_terminal_locked(
                store,
                record,
                "converged",
                "first participant agreement after initial cycle",
            )
        elif record.agreement_policy == "all_agree" and unanimous:
            self._transition_terminal_locked(
                store,
                record,
                "converged",
                "all participants agreed",
            )
        elif record.current_cycle >= record.max_cycles:
            self._transition_terminal_locked(
                store,
                record,
                "limit_reached",
                "maximum discussion cycles reached",
            )
        else:
            record.current_cycle += 1
            record.next_participant = 0
            store.save_auto_run(record)

    def _outbox_root(self, store: ProjectStore, record: AutoRunRecord, session_id: str) -> Path:
        """Where a participant's questions outbox lives for this run kind.

        Build turns cannot write their workspace, which is under .delibra;
        the runner recreates their temp dir, with questions/, every turn.
        """

        if record.kind == "build":
            return self.settings.build_tmp_root / session_id
        return store.workspace_dir(session_id)

    def _prepare_questions_locked(
        self,
        store: ProjectStore,
        record: AutoRunRecord,
        session_id: str,
        agent: str,
        outbox_root: Path,
    ) -> tuple[QuestionView, Path, Path | None, str | None]:
        """Refresh the view and name the paths this turn's prompt carries.

        Returns the view, the view path to name, the spool directory (None when
        this turn cannot be given one) and a turn warning.
        """

        questions = QuestionStore(store.root, self.settings.auto_questions_view_limit)
        view = questions.refresh_view()
        if record.kind == "build":
            outbox_dir = outbox_root / QUESTIONS_DIR
            if agent == "claude" and not outbox_rule_expressible(outbox_dir):
                return view, questions.view_path, None, (
                    "question outbox unavailable: the build temp path cannot be "
                    "expressed in a Claude permission rule"
                )
            return view, questions.view_path, outbox_dir / SPOOL_NAME, None
        spool_dir = prepare_outbox(outbox_root, extra_names=(MARKS_NAME,))
        if first_unsafe_writable_root_character(str(store.project_path)) is None:
            return view, questions.view_path, spool_dir, None
        # Claude cannot read .delibra here (RunManager omits the project read
        # rule) and no provider's read from such a path is measured, so every
        # provider gets the same turn-start copy. Refreshing it mid-turn would
        # mean writing where the agent can plant a symlink; answers saved
        # during this turn reach the next one.
        copy = spool_dir.with_name(VIEW_COPY_NAME)
        atomic_write_bytes(copy, view.data)
        return view, copy, spool_dir, None

    def _prepare_notes_locked(
        self, store: ProjectStore, record: AutoRunRecord, questions_view_path: Path
    ) -> tuple[NoteView, Path, bool]:
        """Refresh the notes view and put it where this turn reads questions.

        Returns the view, the path to name, and whether that path is the live
        view (notes posted mid-turn appear in it). A turn that reads a
        turn-start copy of the questions view gets a turn-start copy of the
        notes beside it, for the same reason.
        """

        notes = NoteStore(store.root)
        view = notes.refresh_view(record.number)
        if questions_view_path.parent == store.root:
            return view, notes.view_path, True
        copy = questions_view_path.with_name(NOTES_VIEW_NAME)
        atomic_write_bytes(copy, view.data)
        return view, copy, False

    @staticmethod
    def _harvest_note_marks(outbox_root: Path) -> tuple[list[str], str | None]:
        """Take a completed turn's read marks; an invalid file only warns."""

        try:
            data = take_outbox(outbox_root, name=MARKS_NAME, limit=MARKS_MAX_BYTES)
            return (parse_marks(data) if data is not None else []), None
        except (OutboxError, OSError) as exc:
            return [], f"note read marks ignored: {exc}"

    def _start_question_watch(
        self, record: AutoRunRecord, session_id: str, live: LiveQuestions | None
    ) -> tuple[asyncio.Event, asyncio.Task[None]] | None:
        if live is None:
            return None
        stop = asyncio.Event()

        async def harvest() -> None:
            async with self.locks.project_sessions(record.project_id, [session_id]):
                added = live.harvest(final=False)
            if added:
                self.publish_questions(record.project_id, record.id)

        return stop, asyncio.create_task(watch_spool(live, harvest, stop))

    @staticmethod
    async def _stop_question_watch(
        watch: tuple[asyncio.Event, asyncio.Task[None]] | None,
    ) -> None:
        # A harvest is synchronous inside the lock, so cancelling never
        # interrupts one halfway; the turn-end harvest reads the rest.
        if watch is None:
            return
        stop, task = watch
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def _deliver_notes_locked(
        self,
        store: ProjectStore,
        record: AutoRunRecord,
        session_id: str | None,
        seen: Sequence[str],
        marked: Sequence[str] = (),
    ) -> tuple[NoteCredit, str | None]:
        """Credit a completed turn's notes and settle the rest; never fail the turn."""

        required = {
            record.participants[position].session_id
            for position in self._available_positions(record)
        }
        try:
            credit = NoteStore(store.root).record_delivery(
                record.number, session_id, seen, required, marked=marked
            )
        except StorageError:
            LOGGER.exception("Auto run %s could not record note delivery", record.id)
            return NoteCredit(), "notes store unavailable; this turn's note delivery was not recorded"
        if credit.unknown:
            return credit, f"note read marks named unknown notes: {', '.join(credit.unknown)}"
        return credit, None

    def _pause_for_blocking_questions_locked(
        self,
        store: ProjectStore,
        record: AutoRunRecord,
        participant: AutoParticipant,
        asked: list[Question],
    ) -> None:
        blocking = [question.id for question in asked if question.blocking]
        # A turn that already converged the run or reached its cycle limit
        # keeps that outcome; Continue Auto lists the open questions.
        if (
            not blocking
            or not record.pause_on_blocking_questions
            or record.status not in ACTIVE_AUTO_STATUSES
        ):
            return
        # The cursor already moved past this turn, so Continue Auto starts
        # with the next speaker.
        self._transition_terminal_locked(
            store,
            record,
            "stopped",
            f"paused: {participant.name} needs input ({', '.join(blocking)})",
        )

    def _pause_for_download_approval_locked(
        self,
        store: ProjectStore,
        record: AutoRunRecord,
        participant: AutoParticipant,
        awaiting: list[str],
    ) -> None:
        # Same exception as blocking questions: a converged or cycle-limited
        # turn keeps its outcome; the requests stay approvable (design S4).
        if (
            not awaiting
            or not record.pause_on_blocking_questions
            or record.status not in ACTIVE_AUTO_STATUSES
        ):
            return
        self._transition_terminal_locked(
            store,
            record,
            "stopped",
            f"paused: {participant.name} waiting for download approval ({', '.join(awaiting)})",
        )

    def _download_policy(
        self, store: ProjectStore, record: AutoRunRecord, participant: AutoParticipant
    ) -> tuple[DownloadPolicy | None, str | None]:
        """The turn's download policy, or None with a warning when the spool cannot be granted."""

        if self.downloads is None:
            return None, None
        policy = store.coding_policy().downloads
        if not (policy.enabled or policy.convert):
            return None, None
        spool = self._outbox_root(store, record, participant.session_id) / DOWNLOADS_DIR / DOWNLOAD_SPOOL
        # Discussion turns use the workspace, which every provider may write.
        if record.kind == "build" and participant.agent == "claude" and not outbox_rule_expressible(spool):
            return None, (
                "downloads unavailable: the build temp path cannot be expressed "
                "in a Claude permission rule"
            )
        return policy, None

    @staticmethod
    def _available_positions(record: AutoRunRecord) -> list[int]:
        gone = {item.session_id for item in record.unavailable}
        return [
            index
            for index, participant in enumerate(record.participants)
            if participant.session_id not in gone
        ]

    def _advance_build_locked(self, store: ProjectStore, record: AutoRunRecord) -> None:
        latest = record.discussion[-1]
        if (
            record.agreement_policy == "first_agree"
            and record.current_cycle > 1
            and latest.verdict == "agree"
        ):
            self._transition_terminal_locked(
                store, record, "converged", "first participant agreement"
            )
            return
        available = self._available_positions(record)
        later = [index for index in available if index > record.next_participant]
        if later:
            record.next_participant = later[0]
            store.save_auto_run(record)
            return
        self._end_build_cycle_locked(store, record, available)

    async def _hand_over_before_turn(self, record: AutoRunRecord) -> None:
        store = ProjectStore(self.registry.get(record.project_id))
        session_ids = [participant.session_id for participant in record.participants]
        async with self.locks.project_sessions(record.project_id, session_ids):
            current = store.load_auto_run(record.id)
            if current.status == "discussing":
                self._hand_over_locked(store, current, "quota", None)
        self._publish_status(current)

    def _hand_over_locked(
        self,
        store: ProjectStore,
        record: AutoRunRecord,
        reason: str,
        round_n: int | None,
    ) -> None:
        failed = record.participants[record.next_participant]
        failed_cycle = record.current_cycle
        started_epoch = self._failed_round_epoch(store, failed.session_id, round_n)
        discussion_len = len(record.discussion)

        def record_handover(to_session_id: str | None) -> None:
            record.handovers.append(
                AutoHandover(
                    failed.session_id,
                    to_session_id,
                    reason,
                    failed_cycle,
                    round_n,
                    started_epoch=started_epoch,
                    discussion_len=discussion_len,
                )
            )

        record.unavailable.append(
            AutoUnavailable(failed.session_id, reason, round_n, utc_now())
        )
        # Notes the remaining participants all have now count as delivered;
        # a failure is logged and leaves them pending.
        self._deliver_notes_locked(store, record, None, ())
        record.active_key = None
        record.active_timeout = None
        available = self._available_positions(record)
        if not available:
            record_handover(None)
            reasons = ", ".join(sorted({item.reason for item in record.unavailable}))
            # Cursor stays on the failed participant: the resume cursor for
            # "stopped" re-runs exactly that position.
            self._transition_terminal_locked(
                store, record, "stopped", f"paused: all agents unavailable ({reasons})"
            )
            return
        later = [index for index in available if index > record.next_participant]
        if later:
            target = later[0]
        else:
            # The cycle ends on a failure (D§6): its end-of-cycle rules run
            # over the available participants' turns. reconstruct_resume_cursor
            # reads a converged/limit_reached cursor from this cycle's latest
            # turn, so park the cursor there when one exists. A resumed cycle
            # can get here before any available participant spoke; the cursor
            # then stays on the failed position and the cycle is incomplete.
            latest = record.discussion[-1] if record.discussion else None
            if (
                latest is not None
                and latest.cycle == record.current_cycle
                and latest.position in available
            ):
                record.next_participant = latest.position
            self._end_build_cycle_locked(store, record, available)
            if record.status not in ACTIVE_AUTO_STATUSES:
                record_handover(None)
                store.save_auto_run(record)
                return
            target = record.next_participant
        record_handover(record.participants[target].session_id)
        record.next_participant = target
        store.save_auto_run(record)

    def _end_build_cycle_locked(
        self,
        store: ProjectStore,
        record: AutoRunRecord,
        available: list[int],
    ) -> None:
        """Build-run end-of-cycle rules, over the participants still available.

        Mirrors the discussion branch of `_advance_discussion_locked`, which
        stays untouched; only build runs ever have unavailable participants.
        """

        cycle_turns = [
            turn
            for turn in record.discussion
            if turn.cycle == record.current_cycle and turn.position in available
        ]
        complete = len(cycle_turns) == len(available)
        unanimous = complete and all(turn.verdict == "agree" for turn in cycle_turns)
        initial_first_agreement = (
            record.agreement_policy == "first_agree"
            and record.current_cycle == 1
            and complete
            and any(turn.verdict == "agree" for turn in cycle_turns)
        )
        if initial_first_agreement:
            self._transition_terminal_locked(
                store, record, "converged", "first participant agreement after initial cycle"
            )
        elif record.agreement_policy == "all_agree" and unanimous:
            self._transition_terminal_locked(
                store, record, "converged", "all participants agreed"
            )
        elif record.current_cycle >= record.max_cycles:
            self._transition_terminal_locked(
                store, record, "limit_reached", "maximum discussion cycles reached"
            )
        else:
            record.current_cycle += 1
            record.next_participant = available[0]
            store.save_auto_run(record)

    @staticmethod
    def _failed_round_epoch(store: ProjectStore, session_id: str, round_n: int | None) -> float | None:
        if round_n is None:
            return None  # pre-turn handover: no turn ran
        for item in store.load_session(session_id).rounds:
            if item.n == round_n:
                return datetime.fromisoformat(item.started_at.replace("Z", "+00:00")).timestamp()
        # Never substitute "now": that would hide edits made during the turn.
        raise StorageError("failed build round is missing from its session")

    async def _handover_section(
        self, store: ProjectStore, record: AutoRunRecord, *, prompts: Prompts = BUILT_IN
    ) -> bytes:
        if not record.handovers:
            return b""
        latest = record.handovers[-1]
        target = record.participants[record.next_participant].session_id
        # Only the turn that inherits the step. Once anyone has spoken
        # since the handover, it is history the transcript already holds.
        if latest.to_session_id != target or len(record.discussion) != latest.discussion_len:
            return b""
        names = {participant.session_id: participant.name for participant in record.participants}
        partial = b""
        if latest.round_n is not None:
            try:
                partial = store.load_round_artifact(
                    latest.from_session_id, latest.round_n, "output",
                    self.settings.captured_output_limit,
                )
            except NotFoundError:
                partial = b""
        files = (
            await asyncio.to_thread(
                modified_files_since, store.project_path, latest.started_epoch,
                env_dir=store.coding_policy().env.dir,
            )
            if latest.started_epoch is not None
            else []
        )
        return _untrusted_section(
            "Handover",
            render_handover(
                names.get(latest.from_session_id, "The previous agent"),
                latest.reason,
                partial[-HANDOVER_PARTIAL_LIMIT:],
                files,
                prompts=prompts,
            ),
        )

    def _discussion_turn_context(self, store: ProjectStore, record: AutoRunRecord) -> bytes:
        """A discussion turn's whole context: Skills, then the discussion. The
        compaction decision measures exactly this, and its frozen bytes are the
        turn's context (Codex review B3)."""

        turn_skills = self._turn_skills(store, record)
        section = (
            _untrusted_section("Skills", turn_skills[1]) if turn_skills is not None else b""
        )
        return section + self._discussion_context(store, record, reserve=len(section))

    async def _refresh_turn_skills(self, store: ProjectStore, record: AutoRunRecord) -> str | None:
        """Bring the run's skill folder up to the saved list before a turn reads it.

        User decision 2026-11-16: skills may change during a run. Between Auto turns no
        turn reads the folder (manual sends are refused while Auto is active), and the
        project lock keeps out every other writer of the folder. A halted run (Stop,
        shutdown, terminal) is left alone: its own guard ends it next. Returns a turn
        warning when the refresh fails; the refresh is all or nothing, so the previous
        folder and index stay as they were.
        """

        if store.skills_dir(record.id).is_dir():
            return None  # a run from before the shared folders keeps its own copy
        async with self.locks.project_sessions(record.project_id):
            current = store.load_auto_run(record.id)
            # Not stop_after_turn: "Keep going" can withdraw it before the turn's
            # guard runs, and that turn must not read stale skills.
            if (
                self._quiescing
                or current.status not in ("preparing", "discussing")
                or current.stop_requested
            ):
                return None
            mode = skill_mode(current.kind)
            if (
                current.status == "discussing"
                and current.next_participant < len(current.participants)
                and code_on(store, current, current.participants[current.next_participant].session_id)
            ):
                mode = "build"
            try:
                # The build folder also holds the guidance copies chat replies
                # read; refreshing without them would delete them (R1-R10).
                # Only for a code-execution discussion speaker: build runs carry
                # guidance in their context (R2-Q2-4). Read off the event loop.
                extra = (
                    guidance_entries(await asyncio.to_thread(
                        read_guidance_files, store.coding_policy().guidance_files
                    ))
                    if mode == "build" and current.kind == "discussion"
                    else []
                )
                await asyncio.to_thread(
                    refresh_skill_folder, store.root, mode, skill_paths_for(store, mode),
                    rewrite=True, max_index_bytes=SKILLS_INDEX_MAX_BYTES, extra=extra,
                )
            except (CodingPolicyError, StorageError) as exc:
                return f"Skills were not refreshed: {exc}"
        return None

    def _turn_skills(
        self, store: ProjectStore, record: AutoRunRecord, mode: SkillMode | None = None
    ) -> tuple[Path, bytes] | None:
        """The folder and index a turn reads: a run made before the shared
        folders keeps its own copy; every other run reads its mode's folder
        (`mode`, when given: code-execution participants read the build one)."""

        legacy = store.skills_dir(record.id)
        if legacy.is_dir():
            if record.skills is None:
                return None
            return legacy, store.load_auto_artifact(
                record.id, record.skills, SKILLS_INDEX_MAX_BYTES
            )
        mode = skill_mode(record.kind) if mode is None else mode
        index = read_skill_index(store.root, mode)
        # Empty when the folder holds only guidance copies: no skills to list.
        return (skill_folder(store.root, mode), index) if index else None

    def _code_turn_context(self, store: ProjectStore, record: AutoRunRecord) -> bytes:
        """A code-execution participant's context: the project's guidance files
        read now, the code-execution skills, then the discussion."""

        guidance_files = store.coding_policy().guidance_files
        try:
            guidance = read_guidance(guidance_files) if guidance_files else b""
        except CodingPolicyError as exc:
            raise StorageError(f"Guidance file changed or is unavailable: {exc}") from exc
        before = _untrusted_section("Guidance", guidance) if guidance else b""
        skills = self._turn_skills(store, record, "build")
        if skills is not None:
            before += _untrusted_section("Skills", skills[1])
        return before + self._discussion_context(store, record, reserve=len(before))

    async def _code_turn_refusal(self, record: AutoRunRecord, *, docker: bool) -> str | None:
        """The next participant's CLI must be verified for code execution (and Docker)."""

        participant = record.participants[record.next_participant]
        version = await self._build_version(participant.agent)
        if build_capable(participant.agent, version) and (
            not docker or docker_capable(participant.agent, version)
        ):
            return None
        found = version if version is not None else "(version probe failed)"
        return (
            f"{participant.name}: code execution is not in effect "
            f"({participant.agent} CLI {found} is not verified for code execution)."
        )

    async def _build_turn_context(
        self, store: ProjectStore, record: AutoRunRecord, *, prompts: Prompts = BUILT_IN
    ) -> bytes:
        """Build-only wrapper; the discussion renderer itself is untouched."""

        before = (
            _untrusted_section(
                "Guidance",
                store.load_auto_artifact(record.id, record.guidance, GUIDANCE_MAX_BYTES),
            )
            if record.guidance is not None
            else b""
        )
        skills = self._turn_skills(store, record)
        if skills is not None:
            before += _untrusted_section("Skills", skills[1])
        after = await self._handover_section(store, record, prompts=prompts)
        body = self._discussion_context(store, record, reserve=len(before) + len(after))
        return before + body + after

    async def _commit_build_turn(
        self,
        store: ProjectStore,
        record: AutoRunRecord,
        participant: AutoParticipant,
        output: bytes,
    ) -> str | None:
        """Commit a completed build turn; returns the turn's warning, if any."""

        if record.git is None or not record.git.enabled:
            return None
        excludes = project_download_excludes(store)
        if excludes is None:
            # Earlier download folders are unknown: never risk committing one (B5).
            record.git = AutoBuildGit(
                enabled=False, reason=DOWNLOADS_UNREADABLE, branch=None, head=None
            )
            return f"{DOWNLOADS_UNREADABLE}; commits disabled"
        lines = [line for line in output.decode("utf-8", "replace").splitlines() if line.strip()]
        record.git, warning = await commit_turn(
            store.project_path,
            record.git,
            f"Auto build {record.number} · cycle {record.current_cycle} · {participant.name}",
            "\n".join(lines[-3:]) or "(no output)",
            f"Delibra-Auto-Run: {record.id}",
            extra_excludes=excludes,
        )
        return warning

    async def _turn_prompts(self, store: ProjectStore, record: AutoRunRecord) -> Prompts | None:
        """The turn's prompt templates, read per turn so an edit reaches the next turn.

        None after ending the run: an invalid stored prompt fails closed, like an
        unreadable global instruction (design 2026-11-15, editable prompts).
        """

        try:
            return await asyncio.to_thread(load_prompts, self.settings.home, store)
        except (PromptError, StorageError) as exc:
            await self._transition_terminal(record.project_id, record.id, "error", str(exc))
            return None

    async def _transition_terminal(
        self,
        project_id: str,
        auto_id: str,
        status: str,
        reason: str,
    ) -> AutoRunRecord:
        project = self.registry.get(project_id)
        store = ProjectStore(project)
        record = store.load_auto_run(auto_id)
        session_ids = [participant.session_id for participant in record.participants]
        async with self.locks.project_sessions(project_id, session_ids):
            record = store.load_auto_run(auto_id)
            self._transition_terminal_locked(store, record, status, reason)
        self._publish_status(record)
        return record

    @staticmethod
    def _transition_terminal_locked(
        store: ProjectStore,
        record: AutoRunRecord,
        status: str,
        reason: str,
        *,
        quota_pause: AutoQuotaPause | None = None,
    ) -> None:
        if status not in TERMINAL_AUTO_STATUSES:
            raise ValueError("Auto terminal status is invalid")
        if record.status in ACTIVE_AUTO_STATUSES:
            record.status = status
            record.quota_pause = quota_pause
            record.terminal_reason = reason[:2_000]
            record.finished_at = utc_now()
            record.active_key = None
            record.active_timeout = None
            store.save_auto_run(record)
            # Never terminal_reason: error reasons quote provider errors and stderr.
            LOGGER.info(
                "Auto run %s #%s ended: %s", record.project_id, record.number, record.status
            )
        elif record.finished_at is None:
            record.finished_at = utc_now()
            if record.terminal_reason is None:
                record.terminal_reason = reason[:2_000]
            store.save_auto_run(record)
        if store.active_auto_run_id() == record.id:
            store.clear_auto_reservation(record.id)

    async def stop(self, project_id: str, auto_id: str) -> AutoRunRecord:
        project = self.registry.get(project_id)
        store = ProjectStore(project)
        claimed = False
        for attempt in range(AUTO_STOP_MAX_ATTEMPTS):
            expected_key = store.load_auto_run(auto_id).active_key
            session_ids = (
                [expected_key.session_id] if expected_key is not None else []
            )
            async with self.locks.project_sessions(project_id, session_ids):
                record = store.require_auto_owner(auto_id)
                if record.active_key == expected_key:
                    if expected_key is not None:
                        claimed = self.runner.claim_auto_cancel_locked(
                            expected_key,
                            auto_id,
                        )
                        if not claimed:
                            raise ConflictError(
                                "Auto turn can no longer be stopped"
                            )
                    record.stop_requested = True
                    store.save_auto_run(record)
                    active_key = expected_key
                    if active_key is None:
                        self._transition_terminal_locked(
                            store,
                            record,
                            "stopped",
                            "stopped by user",
                        )
                    break
            if attempt + 1 == AUTO_STOP_MAX_ATTEMPTS:
                raise StorageError("stop timed out")
            await asyncio.sleep(AUTO_STOP_RETRY_SECONDS)
        self._publish_status(record)
        if active_key is not None and claimed:
            await self.runner.finish_auto_cancel(active_key)
            task = self._tasks.get((project_id, auto_id))
            if task is not None and task is not asyncio.current_task():
                await asyncio.shield(task)
        return self.get(project_id, auto_id)

    async def request_stop_after_turn(
        self,
        project_id: str,
        auto_id: str,
    ) -> AutoRunRecord:
        """Park a graceful stop, leaving any live provider turn alone.

        Unlike `stop`, this touches neither the runner nor the driver task: it
        only raises the flag `_halted_locked` reads before the next step starts.
        """

        project = self.registry.get(project_id)
        store = ProjectStore(project)
        session_ids = [
            participant.session_id
            for participant in store.load_auto_run(auto_id).participants
        ]
        async with self.locks.project_sessions(project_id, session_ids):
            record = store.require_auto_owner(auto_id)
            if record.status not in ACTIVE_AUTO_STATUSES:
                raise ConflictError("Auto run is not active")
            if not record.stop_after_turn:
                record.stop_after_turn = True
                store.save_auto_run(record)
        self._publish_status(record)
        return record

    async def withdraw_stop_after_turn(
        self,
        project_id: str,
        auto_id: str,
    ) -> AutoRunRecord:
        """Take back a graceful stop that the guard has not consumed yet.

        Losing that race is not an error: the run is simply already stopped, and
        the caller renders the terminal panel with its Continue Auto form.
        """

        project = self.registry.get(project_id)
        store = ProjectStore(project)
        session_ids = [
            participant.session_id
            for participant in store.load_auto_run(auto_id).participants
        ]
        async with self.locks.project_sessions(project_id, session_ids):
            record = store.load_auto_run(auto_id)
            if (
                record.status not in ACTIVE_AUTO_STATUSES
                or store.active_auto_run_id() != record.id
            ):
                return record
            # An immediate Stop has already killed the turn; pretending the run
            # can keep going would contradict a cancellation in flight.
            if record.stop_requested:
                raise ConflictError("Auto run is already stopping")
            if record.stop_after_turn:
                record.stop_after_turn = False
                store.save_auto_run(record)
        self._publish_status(record)
        return record

    async def extend_cycles(
        self,
        project_id: str,
        auto_id: str,
        *,
        additional_cycles: int,
    ) -> AutoRunRecord:
        """Raise a running run's cycle limit; it never goes down.

        The limit is read only at a cycle's end, under these same locks, so the
        run either sees the new limit there or has already ended -- and an
        ended run is Continue Auto's to extend, never this method's.
        """

        project = self.registry.get(project_id)
        store = ProjectStore(project)
        session_ids = [
            participant.session_id
            for participant in store.load_auto_run(auto_id).participants
        ]
        async with self.locks.project_sessions(project_id, session_ids):
            record = store.load_auto_run(auto_id)
            if (
                record.status not in ACTIVE_AUTO_STATUSES
                or store.active_auto_run_id() != record.id
            ):
                raise ConflictError(
                    f"Auto {record.number} has ended ({record.status}); "
                    "use Continue Auto to add cycles"
                )
            room = AUTO_MAX_LIFETIME_CYCLES - record.max_cycles
            if room < 1:
                raise StorageError(
                    "Auto run is already at the lifetime cycle limit of "
                    f"{AUTO_MAX_LIFETIME_CYCLES}"
                )
            if type(additional_cycles) is not int or not 1 <= additional_cycles <= room:
                raise StorageError(
                    f"Additional Auto cycles must be from 1 through {room}"
                )
            record.max_cycles += additional_cycles
            store.save_auto_run(record)
        self._publish_status(record)
        return record

    def _publish_status(
        self, record: AutoRunRecord, kind: Literal["status", "questions"] = "status"
    ) -> AutoStatusEvent:
        key = (record.project_id, record.id)
        state = self._events.setdefault(key, _AutoEventState())
        event = AutoStatusEvent(
            state.next_event_id,
            kind,
            record.id,
            record.status,
        )
        state.next_event_id += 1
        size = len(record.id) + len(record.status) + 32
        state.replay.append(event)
        state.replay_bytes += size
        while len(state.replay) > 1 and state.replay_bytes > self.settings.replay_limit:
            removed = state.replay.popleft()
            state.replay_bytes -= len(removed.auto_id) + len(removed.status) + 32
        dropped: list[asyncio.Queue[AutoStatusEvent | None]] = []
        for queue in state.subscribers:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                dropped.append(queue)
        for queue in dropped:
            state.subscribers.discard(queue)
            while True:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            queue.put_nowait(None)
        return event

    async def subscribe(
        self,
        project_id: str,
        auto_id: str,
        last_event_id: int | str | None = None,
    ) -> AsyncIterator[AutoStatusEvent]:
        record = self.get(project_id, auto_id)
        key = (project_id, auto_id)
        state = self._events.get(key)
        events = tuple(state.replay) if state is not None else ()
        try:
            parsed = int(last_event_id) if last_event_id is not None else None
        except (TypeError, ValueError):
            parsed = -1
        latest = events[-1].event_id if events else 0
        missing = parsed is not None and (
            parsed < 0 or parsed > latest or (events and parsed < events[0].event_id - 1)
        )
        if not events and last_event_id is not None:
            initial = [
                AutoStatusEvent(0, "reset", auto_id, record.status),
                AutoStatusEvent(1, "status", auto_id, record.status),
            ]
        elif not events:
            initial = [AutoStatusEvent(1, "status", auto_id, record.status)]
        elif last_event_id is None and record.status in TERMINAL_AUTO_STATUSES:
            initial = [events[-1]]
        elif missing:
            initial = [
                AutoStatusEvent(max(0, latest - 1), "reset", auto_id, record.status),
                AutoStatusEvent(latest, "status", auto_id, record.status),
            ]
        else:
            threshold = parsed or 0
            initial = [event for event in events if event.event_id > threshold]

        queue: asyncio.Queue[AutoStatusEvent | None] | None = None
        if record.status in ACTIVE_AUTO_STATUSES and state is not None:
            queue = asyncio.Queue(maxsize=1_000)
            state.subscribers.add(queue)
        try:
            for event in initial:
                yield event
            while queue is not None:
                event = await queue.get()
                if event is None:
                    return
                yield event
                if event.status in TERMINAL_AUTO_STATUSES:
                    return
        finally:
            if state is not None and queue is not None:
                state.subscribers.discard(queue)

    def has_active_project(self, project_id: str) -> bool:
        validate_id(project_id, "project id")
        return any(
            candidate_project_id == project_id and not task.done()
            for (candidate_project_id, _), task in self._tasks.items()
        )

    def _reconcile_record_locked(
        self,
        store: ProjectStore,
        record: AutoRunRecord,
    ) -> None:
        if record.status not in ACTIVE_AUTO_STATUSES:
            return
        if record.active_key is not None and record.active_timeout is not None:
            session = store.load_session(record.active_key.session_id)
            active_round = next(
                (
                    item
                    for item in session.rounds
                    if item.n == record.active_key.round_n
                    and item.source.type == "auto"
                    and item.auto is not None
                    and item.auto.auto_id == record.id
                ),
                None,
            )
            if active_round is not None:
                active_round.timeout = deepcopy(record.active_timeout)
                store.save_session(session)
        self._transition_terminal_locked(
            store,
            record,
            "interrupted",
            "interrupted by restart",
        )

    def reconcile_store_locked(
        self,
        store: ProjectStore,
        records: Sequence[AutoRunRecord],
    ) -> None:
        by_id = {record.id: record for record in records}
        active_id = store.active_auto_run_id()
        for record in records:
            self._reconcile_record_locked(store, record)
        if (
            active_id is not None
            and active_id in by_id
            and store.active_auto_run_id() == active_id
        ):
            terminal = store.load_auto_run(active_id)
            if terminal.status in TERMINAL_AUTO_STATUSES:
                store.clear_auto_reservation(active_id)

    async def reconcile_project(
        self,
        project_id: str,
    ) -> AutoMigrationStatus:
        project = self.registry.get(project_id)
        store = ProjectStore(project)
        session_ids = [session.id for session in store.list_sessions()]
        async with self.locks.project_sessions(project_id, session_ids):
            status = store.migrate_auto_run_directories()
            self.reconcile_store_locked(store, status.readable_records)
            return status

    async def shutdown(self) -> None:
        self._quiescing = True
        tasks = list(self._tasks.values())
        for project_id, auto_id in list(self._tasks):
            try:
                project = self.registry.get(project_id)
                store = ProjectStore(project)
                claimed_key = None
                while True:
                    expected_key = store.load_auto_run(auto_id).active_key
                    session_ids = (
                        [expected_key.session_id]
                        if expected_key is not None
                        else []
                    )
                    async with self.locks.project_sessions(
                        project_id,
                        session_ids,
                    ):
                        record = store.load_auto_run(auto_id)
                        if record.active_key != expected_key:
                            continue
                        if record.status in ACTIVE_AUTO_STATUSES:
                            if expected_key is not None:
                                claimed = self.runner.claim_auto_cancel_locked(
                                    expected_key,
                                    auto_id,
                                )
                                if claimed:
                                    claimed_key = expected_key
                            self._transition_terminal_locked(
                                store,
                                record,
                                "interrupted",
                                "application shutdown",
                            )
                        break
                self._publish_status(record)
                if claimed_key is not None:
                    await self.runner.finish_auto_cancel(claimed_key)
            except Exception:
                LOGGER.exception("Failed to cancel Auto run %s during shutdown", auto_id)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await self.docker.stop_all(include_held=True)
        except Exception:
            LOGGER.exception("Could not stop Docker VMs during shutdown")

    @staticmethod
    def _error_reason(exc: Exception) -> str:
        message = str(exc).strip() or type(exc).__name__
        return f"{type(exc).__name__}: {message}"[:2_000]
