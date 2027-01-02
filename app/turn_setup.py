"""What starting a turn decides, step by step (core restructure, RS-D4).

`RunManager._start_turn_locked` runs the steps; this module holds what they pass on and the
steps that need nothing but their arguments.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from app.change_report import Snapshot
from app.models import AutoRoundDescriptor, RoundRecord, SessionConfig, SourceDescriptor, TimeoutRecord
from app.request_channels import ChannelChoice

if TYPE_CHECKING:
    from app.access_requests import TurnSpools
    from app.code_tools import CodeTools
    from app.code_execution import CodeScope
    from app.coding import DownloadPolicy
    from app.docker_backend import TurnLease
    from app.download_manager import DownloadTurn
    from app.mcp_endpoint import McpTurn
    from app.nested_private import PrivateWatch
    from app.note_tool import NoteTool
    from app.pi_turns import ServerTurn
    from app.runner import AutoRunRequest, RunRequest

STATELESS_CONTINUATION_WARNING = (
    "Native context was reset or unavailable; bounded staged history supplied "
    "a stateless continuation."
)


@dataclass
class TurnPlan:
    """What a turn may do and is told, decided before its round exists."""

    code_paths: CodeScope | None = None
    spools: TurnSpools | None = None
    docker_lease: TurnLease | None = None
    docker_warnings: list[str] = field(default_factory=list)
    system_note: str = ""
    # A chat reply's turn-start notes view; None for Auto and compaction turns.
    notes_seen: tuple[str, ...] | None = None
    # Set when a chat reply may use Delibra downloads.
    download_policy: DownloadPolicy | None = None
    channel: ChannelChoice = ChannelChoice("files")
    # R16: the tools its native session started with are gone, so it starts again.
    fresh_native: bool = False
    # Pi: the model server and model this turn is for.
    server: ServerTurn | None = None


@dataclass(frozen=True)
class SessionChoice:
    strategy: Literal["native", "stateless"]
    resume_id: str | None = None
    forget_native: bool = False


def choose_session(
    config: SessionConfig, request: RunRequest, round_n: int, *, replay_code_chat: bool, fresh_native: bool,
) -> SessionChoice:
    """Continue the provider's own session, or run from the saved history."""

    if request.auto is not None:
        return SessionChoice("stateless", forget_native=not request.auto.preserve_native_session)
    if request.compact:
        # Never a native resume: a successful provider call advances external session state
        # that cannot be rolled back if the commit then fails. The native id is surrendered
        # on commit, not here.
        return SessionChoice("stateless")
    if request.force_stateless or replay_code_chat or fresh_native or request.has_workflow_material:
        return SessionChoice("stateless", forget_native=True)
    return SessionChoice("native" if round_n == 1 or config.cli_session_id else "stateless", config.cli_session_id)


@dataclass(frozen=True)
class ChatTools:
    """A chat reply's Delibra downloads turn, and its registered tools when it uses them."""

    downloads: DownloadTurn | None = None
    turn: McpTurn | None = None
    notes: NoteTool | None = None
    code: CodeTools | None = None


@dataclass
class StagedInputs:
    """The prompt and the files copied into the turn's own input folder."""

    prompt: str
    record_source: SourceDescriptor
    root: Path | None = None
    history: list[Path] = field(default_factory=list)
    source: Path | None = None


@dataclass(frozen=True)
class RoundFiles:
    """A round's own files in its agent's rounds folder."""

    prompt: Path
    partial: Path
    output: Path
    system: Path

    @classmethod
    def of(cls, rounds: Path, round_n: int) -> RoundFiles:
        stem = f"round-{round_n:02d}"
        return cls(rounds / f"{stem}.prompt.md", rounds / f"{stem}.partial.md", rounds / f"{stem}.md",
                   rounds / f"{stem}.system.md")


@dataclass(frozen=True)
class WriteWatch:
    """What the end of the turn compares: private folders, and the change report's "before"."""

    private: PrivateWatch | None = None
    scope: tuple[tuple[Path, ...], tuple[Path, ...], tuple[Path, ...]] | None = None
    before: Snapshot | None = None


def new_round(
    config: SessionConfig, request: RunRequest, round_n: int, *, started_at: str, strategy: str, plan: TurnPlan,
    staged: StagedInputs, coding_warnings: Sequence[str], timeout: TimeoutRecord,
) -> RoundRecord:
    warnings = [STATELESS_CONTINUATION_WARNING] if (
        request.auto is None and not request.has_workflow_material and round_n > 1 and strategy == "stateless") else []
    if plan.code_paths is not None:
        warnings += [f"Default root for code execution skipped: {item}" for item in plan.code_paths.skipped]
        warnings += plan.code_paths.warnings
    warnings += [*coding_warnings, *plan.docker_warnings]
    if plan.channel.warning:
        warnings.append(plan.channel.warning)
    if plan.server is not None and plan.server.no_web:
        warnings.append(plan.server.no_web)
    return RoundRecord(
        n=round_n,
        status="running",
        error=None,
        warnings=warnings,
        agent=config.agent,
        model=plan.server.model if plan.server is not None else config.model,
        effort=config.effort,
        started_at=started_at,
        finished_at=None,
        source=staged.record_source,
        retry_of=request.retry_of,
        auto=None if request.auto is None else _auto_descriptor(request.auto, staged),
        timeout=timeout,
    )


def _auto_descriptor(auto: AutoRunRequest, staged: StagedInputs) -> AutoRoundDescriptor:
    assert staged.source is not None
    return AutoRoundDescriptor(
        auto_id=auto.auto_id,
        phase=auto.phase,
        cycle=auto.cycle,
        position=auto.position,
        context_file=staged.source.as_posix(),
        context_sha256=auto.context_sha256,
    )
