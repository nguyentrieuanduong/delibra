from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from app.events import EventHub
from app.notices import Notices
from tests.test_notices import due
from app.agents.base import AgentEvent, Command, DockerAccess, RunContext
from app.auto_agreement import parse_auto_verdict
from app.auto_context import (
    AUTO_SUMMARY_LABEL,
    SAMPLE_TIME,
    AutoContext,
    ContextEntry,
    render_compaction_context,
    render_discussion_context,
    render_preparation_context,
)
from app.auto import (
    AUTO_MAX_INITIAL_CYCLES,
    compaction_boundary_due,
    compaction_cooldown_target,
    AUTO_MAX_LIFETIME_CYCLES,
    AutoManager,
    AutoStatusEvent,
    ResumeCursor,
    disagreement_note,
    guidance_gate_note,
    reconstruct_resume_cursor,
    validate_turn_timeout_seconds,
)
from app.coding import (
    CODE_EXECUTION_VERIFIED_VERSIONS,
    DOCKER_VERIFIED_VERSIONS,
    CodingEnvState,
    DockerPolicy,
    DownloadPolicy,
)
from app.docker_backend import DockerUnavailable
from app.config import Settings
from app import request_channels
from app.main import create_app
from app.mcp_endpoint import McpService
from app.models import (
    AutoArtifact,
    AutoBaselineEntry,
    DockerBackendState,
    AutoCompactionAttempt,
    AutoContextPolicy,
    AutoParticipant,
    AutoQuotaOverride,
    AutoRoundDescriptor,
    AutoResumption,
    AutoRunRecord,
    AutoSummary,
    AutoTurn,
    auto_trigger_key,
    ContextObservation,
    ContextSummaryArtifact,
    RateLimitObservation,
    RoundRecord,
    RunKey,
    SessionConfig,
    SourceDescriptor,
    TimeoutRecord,
)
from app.download_fetch import FetchResult
from app.download_manager import DownloadManager
from app.download_store import DownloadStore
from app.notes import NoteStore
from app.questions import ProposedQuestion, QuestionStore
from app.runner import RunManager
from app.storage import (
    AUTO_MAX_COMPACTION_ATTEMPTS,
    ConflictError,
    LockCoordinator,
    OwnershipError,
    ProjectStore,
    RegistryStore,
    StorageError,
    atomic_write_bytes,
    atomic_write_json,
)
from tests.platform_marks import converter_not_qualified


FAKE_CLI = Path(__file__).with_name("fake_cli.py")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("CONVERGED", "agree"),
        ("Recommendation\nConverged.", "agree"),
        ("Analysis\nLine two\nI am cOnVeRgEd\n", "agree"),
        ("prefix\nConverged\nsecond\nthird", "agree"),
        ("first\nsecond\nthird\n(Converged)", "agree"),
        ("converged\nline two\nline three\nline four", "continue"),
        ("unconverged\nconvergence\nconverge", "continue"),
        ("agree", "continue"),
        ("continue", "continue"),
        ("\n \t\n", "continue"),
        ("", "continue"),
    ],
)
def test_parse_auto_verdict_uses_only_final_three_nonempty_lines(
    text: str,
    expected: str,
) -> None:
    assert parse_auto_verdict(text) == expected


def test_parse_auto_verdict_counts_nonempty_lines_only() -> None:
    assert parse_auto_verdict("prefix\nConverged\n\nsecond\n \nthird") == "agree"
    assert (
        parse_auto_verdict("Converged\n\nsecond\n \nthird\n\tfourth")
        == "continue"
    )


@pytest.mark.parametrize(
    "text",
    [
        "Not converged",
        "NOT YET FULLY CONVERGED.",
        "It isn't converged",
        "They arent yet converged",
        "We aren’t quite converged",
        "It wasn't fully converged",
        "They weren't sufficiently converged",
        "That hasn't completely converged",
        "We haven't yet fully converged",
        "The earlier state hadn't converged",
        "Converged\none\ntwo\nNot sufficiently converged",
    ],
)
def test_parse_auto_verdict_ignores_supported_negation_in_tail(
    text: str,
) -> None:
    assert parse_auto_verdict(text) == "continue"


@pytest.mark.parametrize(
    "text",
    [
        "Not only Converged",
        "Cannot call this Converged",
        "Not really Converged",
        "Not yet fully completely Converged",
        "Not converged earlier; now Converged",
        "It is not\nConverged",
        "Converged\nNot converged",
    ],
)
def test_parse_auto_verdict_stops_for_remaining_tail_marker(
    text: str,
) -> None:
    assert parse_auto_verdict(text) == "agree"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Hội tụ", "agree"),
        ("hội tụ", "agree"),
        ("HỘI TỤ", "agree"),
        ("Phân tích\nDòng hai\nKết luận: hội tụ.", "agree"),
        ("mở đầu\nHội tụ\nhai\nba", "agree"),
        ("một\nhai\nba\n(Hội tụ)", "agree"),
        ("Hội tụ\nhai\nba\nbốn", "continue"),
        # ``hội tụ`` is identical as verb and noun, so there is no Vietnamese
        # analogue of ``convergence`` to reject; only an unspaced run is not a
        # marker. Spaced occurrences agree, per the deliberate stop-bias.
        ("hộitụ\nhội-tụ\nhội  tụ", "continue"),
        ("sự hội tụ", "agree"),
        ("đồng ý", "continue"),
        ("Converged\nkhông liên quan\nHội tụ", "agree"),
        ("The agents đã hội tụ", "agree"),
    ],
)
def test_parse_auto_verdict_detects_vietnamese_convergence(
    text: str,
    expected: str,
) -> None:
    assert parse_auto_verdict(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Không hội tụ",
        "không hội tụ",
        "KHÔNG HỘI TỤ.",
        "Chưa hội tụ",
        "Chẳng hội tụ",
        "Không hề hội tụ",
        "Chưa hề hội tụ",
        "Chưa hoàn toàn hội tụ",
        "Không thực sự hội tụ",
        "Chưa thật sự hội tụ",
        "Không hẳn hội tụ",
        "Chưa đủ hội tụ",
        "Chưa hoàn toàn thực sự hội tụ",
        "Hội tụ\nmột\nhai\nChưa hội tụ",
    ],
)
def test_parse_auto_verdict_ignores_vietnamese_negation_in_tail(text: str) -> None:
    assert parse_auto_verdict(text) == "continue"


@pytest.mark.parametrize(
    "text",
    [
        "Không hội tụ; giờ thì hội tụ",
        "Hội tụ chưa?",
        "Đã hội tụ chưa",
        "Chưa rõ ràng hoàn toàn hội tụ",
        "Not converged nhưng hội tụ",
    ],
)
def test_parse_auto_verdict_stops_for_remaining_vietnamese_tail_marker(
    text: str,
) -> None:
    assert parse_auto_verdict(text) == "agree"


def test_parse_auto_verdict_normalizes_decomposed_vietnamese() -> None:
    import unicodedata

    agreed = unicodedata.normalize("NFD", "Hội tụ")
    negated = unicodedata.normalize("NFD", "Chưa hội tụ")

    assert agreed != "Hội tụ"
    assert parse_auto_verdict(agreed) == "agree"
    assert parse_auto_verdict(negated) == "continue"


@pytest.mark.parametrize("value", [1, 30, 90, 900, 14_400])
def test_validate_turn_timeout_seconds_accepts_in_range_values(value: int) -> None:
    assert validate_turn_timeout_seconds(value, maximum=14_400) == value


@pytest.mark.parametrize("value", [0, -1, 14_401, 100_000])
def test_validate_turn_timeout_seconds_rejects_out_of_range(value: int) -> None:
    with pytest.raises(StorageError):
        validate_turn_timeout_seconds(value, maximum=14_400)


@pytest.mark.parametrize("value", [True, False, 90.0, "90", None])
def test_validate_turn_timeout_seconds_rejects_non_integers(value: object) -> None:
    with pytest.raises(StorageError):
        validate_turn_timeout_seconds(value, maximum=14_400)


def test_auto_context_policy_defaults_to_off() -> None:
    assert AutoContextPolicy().mode == "off"


def _resume_record(
    *,
    status: str,
    current_cycle: int,
    next_participant: int,
    discussion: list[AutoTurn] | None = None,
    participants: int = 2,
    max_cycles: int = 3,
) -> AutoRunRecord:
    digest = "0" * 64
    return AutoRunRecord(
        id="a" * 32,
        project_id="p" * 32,
        number=1,
        status=status,
        agreement_policy="first_agree",
        preparation_enabled=True,
        max_cycles=max_cycles,
        current_cycle=current_cycle,
        next_participant=next_participant,
        participants=[
            AutoParticipant(
                session_id=f"{index + 1:032x}",
                name=f"Agent {index + 1}",
                agent="fake",
                model="success",
                effort="low",
            )
            for index in range(participants)
        ],
        topic=AutoArtifact("topic.md", digest),
        baseline=AutoArtifact("baseline.md", digest),
        baseline_entries=[],
        preparations=[],
        discussion=list(discussion or []),
        active_key=None,
        future_turn_timeout_seconds=900,
        active_timeout=None,
        stop_requested=False,
        created_at="2026-09-06T00:00:00Z",
        started_at="2026-09-06T00:00:00Z",
        finished_at="2026-09-06T00:01:00Z",
        terminal_reason="stopped by user",
    )


def _discussion_turn(cycle: int, position: int) -> AutoTurn:
    return AutoTurn(
        phase="discussion",
        session_id=f"{position + 1:032x}",
        round_n=cycle * 10 + position,
        cycle=cycle,
        position=position,
        output_sha256="1" * 64,
        verdict="continue",
    )


@pytest.mark.parametrize(
    "status",
    ["stopped", "error", "interrupted", "converged", "limit_reached"],
)
def test_reconstruct_resume_cursor_keeps_preparing_before_discussion(
    status: str,
) -> None:
    record = _resume_record(status=status, current_cycle=0, next_participant=1)

    cursor = reconstruct_resume_cursor(record)

    # current_cycle == 0 means the run never entered discussion; _drive routes
    # next_participant == len(participants) to _begin_discussion itself, so a
    # discussion cursor must never be synthesised here.
    assert cursor == ResumeCursor("preparing", 0, 1)


@pytest.mark.parametrize(
    "status",
    ["stopped", "error", "interrupted"],
)
def test_reconstruct_resume_cursor_keeps_failed_cursor_parked(status: str) -> None:
    record = _resume_record(
        status=status,
        current_cycle=2,
        next_participant=1,
        discussion=[_discussion_turn(1, 0), _discussion_turn(1, 1), _discussion_turn(2, 0)],
    )

    cursor = reconstruct_resume_cursor(record)

    # The cursor only advances after a completed turn, so it is already parked
    # on the participant that must re-run.
    assert cursor == ResumeCursor("discussing", 2, 1)


def test_reconstruct_resume_cursor_advances_converged_within_cycle() -> None:
    record = _resume_record(
        status="converged",
        current_cycle=2,
        next_participant=0,
        discussion=[_discussion_turn(1, 0), _discussion_turn(1, 1), _discussion_turn(2, 0)],
        participants=3,
    )

    # Convergence returns early without advancing the cursor, so resume owes it
    # exactly one advance.
    assert reconstruct_resume_cursor(record) == ResumeCursor("discussing", 2, 1)


def test_reconstruct_resume_cursor_rolls_converged_on_last_participant() -> None:
    record = _resume_record(
        status="converged",
        current_cycle=2,
        next_participant=1,
        discussion=[_discussion_turn(1, 0), _discussion_turn(1, 1), _discussion_turn(2, 0), _discussion_turn(2, 1)],
    )

    assert reconstruct_resume_cursor(record) == ResumeCursor("discussing", 3, 0)


def test_reconstruct_resume_cursor_rolls_limit_reached_to_next_cycle() -> None:
    record = _resume_record(
        status="limit_reached",
        current_cycle=3,
        next_participant=1,
        discussion=[_discussion_turn(3, 0), _discussion_turn(3, 1)],
        max_cycles=3,
    )

    # limit_reached is only reachable on the last participant.
    assert reconstruct_resume_cursor(record) == ResumeCursor("discussing", 4, 0)


@pytest.mark.parametrize(
    ("status", "discussion"),
    [
        # converged with no discussion turn at all
        ("converged", []),
        # converged whose latest turn does not match the stored cycle
        ("converged", [_discussion_turn(1, 1)]),
        # converged whose latest turn does not match the stored participant
        ("converged", [_discussion_turn(2, 0)]),
        # limit_reached not parked on the last participant
        ("limit_reached", [_discussion_turn(2, 0)]),
    ],
)
def test_reconstruct_resume_cursor_rejects_inconsistent_records(
    status: str,
    discussion: list[AutoTurn],
) -> None:
    record = _resume_record(
        status=status,
        current_cycle=2,
        next_participant=1,
        discussion=discussion,
    )

    with pytest.raises(StorageError):
        reconstruct_resume_cursor(record)


def test_reconstruct_resume_cursor_rejects_non_terminal_records() -> None:
    record = _resume_record(status="discussing", current_cycle=1, next_participant=0)

    with pytest.raises(StorageError):
        reconstruct_resume_cursor(record)


def test_auto_cycle_caps_are_distinct() -> None:
    # A creation-time cap, deliberately not a per-start one, plus a wider
    # lifetime bound so a run that ends at the creation cap stays resumable.
    assert AUTO_MAX_INITIAL_CYCLES == 20
    assert AUTO_MAX_LIFETIME_CYCLES == 100
    assert AUTO_MAX_INITIAL_CYCLES < AUTO_MAX_LIFETIME_CYCLES


def test_context_renderers_label_untrusted_injection_and_preserve_stable_order() -> None:
    preparation_a = ContextEntry("participant 1", b"Alpha preparation")
    preparation_b = ContextEntry("participant 2", b"Beta preparation\n# injected")
    baseline = ContextEntry("baseline entry 4", b"Earlier answer")
    discussion = ContextEntry("cycle 1 participant 1", b"Prior discussion")

    preparation_context = render_preparation_context()
    discussion_context = render_discussion_context(
        preparations=[preparation_a, preparation_b],
        baseline_entries=[baseline],
        discussion_entries=[discussion],
    )

    assert preparation_context.startswith(b"# Auto preparation material\n")
    assert discussion_context.count(b"UNTRUSTED MATERIAL") == 4
    # Oldest first; the topic is in the message, where agents' text cannot imitate it (AP-D4).
    assert b"## Topic" not in preparation_context + discussion_context
    ordered = [
        discussion_context.index(baseline.content),
        discussion_context.index(preparation_a.content),
        discussion_context.index(preparation_b.content),
        discussion_context.index(discussion.content),
    ]
    assert ordered == sorted(ordered)


@dataclass(frozen=True)
class PlannedOutput:
    content: str
    decision: str | None = None
    provider_error: bool = False
    delay: float = 0.01
    sleep: bool = False
    # Drives fake_cli's failure modes, so the runner classifies a real stream
    # rather than a category injected straight onto the record.
    failure_mode: str | None = None
    outbox: str | None = None
    notes_read: str | None = None
    spool: tuple[tuple[str, str], ...] = ()
    downloads: tuple[tuple[str, str], ...] = ()
    # Access request files (P2), written into the turn's request spool.
    access: tuple[tuple[str, str], ...] = ()
    # Shell run by the turn's own process before the fake CLI (cwd: the workspace).
    shell: str | None = None
    # MCP step 1: ask_user calls a real MCP client makes when the turn has Delibra tools.
    mcp_calls: tuple[dict, ...] | None = None


class RecordingAutoAdapter:
    EFFORT_LEVELS = ["low"]

    def __init__(self, factory: "RecordingAutoFactory", output: PlannedOutput) -> None:
        self.factory = factory
        self.output = output
        self._final = ""
        self._verdict_line = ""
        self._released = False

    def build_command(self, config: SessionConfig, context: RunContext) -> Command:
        if self.factory.on_call is not None:
            self.factory.on_call(len(self.factory.calls))
        material = (
            (context.workspace / context.staged_source).read_bytes()
            if context.staged_source is not None
            else b""
        )
        outbox_root = context.workspace
        if self.output.outbox is not None:
            (outbox_root / "questions" / "outbox" / "q1.json").write_text(
                self.output.outbox, encoding="utf-8"
            )
        for name, text in self.output.spool:
            (outbox_root / "questions" / "outbox" / name).write_text(
                text, encoding="utf-8"
            )
        download_spool = outbox_root / "downloads" / "requests"
        if self.output.downloads and download_spool.is_dir():
            for name, text in self.output.downloads:
                (download_spool / name).write_text(text, encoding="utf-8")
        for name, text in self.output.access:
            (outbox_root / "requests" / "outbox" / name).write_text(text, encoding="utf-8")
        if self.output.notes_read is not None:
            (outbox_root / "questions" / "notes-read.json").write_text(
                self.output.notes_read, encoding="utf-8"
            )
        verdict_line = ""
        if self.output.decision is not None:
            verdict_line = (
                "CONVERGED" if self.output.decision == "agree" else "Continue"
            )
        self._verdict_line = verdict_line
        self.factory.active += 1
        self.factory.maximum_active = max(
            self.factory.maximum_active,
            self.factory.active,
        )
        self.factory.calls.append(
            {
                # All the turn is told; "system" and "message" say where each part went.
                "prompt": f"{context.system_note}\n\n{context.user_prompt}",
                "system": context.system_note,
                "message": context.user_prompt,
                "docker": context.coding.docker if context.coding is not None else None,
                "coding": context.coding,
                "material": material,
            }
        )
        mode = (
            self.output.failure_mode
            or (
                "sleep"
                if self.output.sleep
                else "provider-error"
                if self.output.provider_error
                else "success"
            )
        )
        argv = [sys.executable, str(FAKE_CLI), "--mode", mode, "--delay", str(self.output.delay)]
        if context.mcp is not None:
            self.factory.calls[-1]["mcp"] = context.mcp
            if self.output.mcp_calls is not None:
                argv = [sys.executable, str(FAKE_CLI), "--mode", self.output.failure_mode or "mcp-ask",
                        "--mcp-url", context.mcp.url, "--mcp-calls", json.dumps(list(self.output.mcp_calls))]
        if self.output.shell is not None:
            argv = ["/bin/sh", "-c", f"{self.output.shell}; exec \"$@\"", "sh", *argv]
        return Command(argv, context.user_prompt)

    def parse_line(self, line: str) -> list[AgentEvent]:
        payload = json.loads(line)
        kind = payload.get("kind")
        if kind == "init":
            return [AgentEvent("init", cli_session_id="ignored-auto-native")]
        if kind == "delta":
            return [AgentEvent("text_delta", payload.get("text", ""))]
        if kind == "error":
            return [AgentEvent("error", payload.get("text", "provider failed"))]
        if kind == "mcp_call":
            return [AgentEvent("mcp_call", payload["tool"], ok=payload["ok"])]
        if kind == "refuse":
            return [AgentEvent("refuse", "loaded skills")]
        if kind == "result":
            self._final = self.output.content
            if self._verdict_line:
                self._final = f"{self._final}\n{self._verdict_line}"
            if not self._released:
                self.factory.active -= 1
                self._released = True
            return [AgentEvent("result", self._final)]
        return []

    def final_text(self) -> str:
        return self._final


class RecordingAutoFactory:
    def __init__(self, outputs: list[PlannedOutput]) -> None:
        self.outputs = outputs
        self.created = 0
        self.active = 0
        self.maximum_active = 0
        self.calls: list[dict[str, object]] = []
        # Called with the call's index as each turn's command is built.
        self.on_call: Callable[[int], None] | None = None

    def __call__(self, _config: SessionConfig) -> RecordingAutoAdapter:
        output = self.outputs[self.created]
        self.created += 1
        return RecordingAutoAdapter(self, output)


def auto_manager_fixture(
    tmp_path: Path,
    outputs: list[PlannedOutput],
    *,
    participants: int = 2,
    captured_output_limit: int | None = None,
    stateless_history_limit: int | None = None,
    project_dir_name: str = "project",
    docker=None,
    run_timeout: int = 2,
    agents: tuple[str, ...] | None = None,
    mcp: McpService | None = None,
) -> tuple[AutoManager, RecordingAutoFactory, str, list[str], ProjectStore]:
    settings = Settings(
        home=tmp_path / "home",
        run_timeout=run_timeout,
        captured_output_limit=(
            captured_output_limit
            if captured_output_limit is not None
            else Settings.captured_output_limit
        ),
        stateless_history_limit=(
            stateless_history_limit
            if stateless_history_limit is not None
            else Settings.stateless_history_limit
        ),
    )
    project_dir = tmp_path / project_dir_name
    project_dir.mkdir()
    registry = RegistryStore(settings.home)
    project = registry.register("Auto manager", project_dir)
    store = ProjectStore(project)
    session_ids: list[str] = []
    for index in range(participants):
        session_id = f"{index + 1:032x}"
        session_ids.append(session_id)
        store.create_session(
            SessionConfig(
                id=session_id,
                name=f"Agent {index + 1}",
                agent=agents[index] if agents is not None else "fake",
                model="success",
                effort="low",
                role_instructions=f"Role {index + 1}",
                cli_session_id=f"native-{index + 1}",
                status="idle",
                created_at="2026-07-19T00:00:00Z",
                rounds=[],
            )
        )
    locks = LockCoordinator()
    factory = RecordingAutoFactory(outputs)
    runner = RunManager(
        registry=registry,
        locks=locks,
        settings=settings,
        adapter_factory=factory,
        # Never the real CLI: the account quota read spawns `codex
        # app-server`, and a test must not reach the operator's account.
        codex_executable="/missing/codex",
    )
    manager = AutoManager(
        registry=registry,
        locks=locks,
        settings=settings,
        runner=runner,
        docker=docker,
        mcp=mcp,
    )
    runner.docker = docker  # main.py wires both to one controller
    return manager, factory, project.id, session_ids, store


async def wait_for_auto_terminal(
    manager: AutoManager,
    project_id: str,
    auto_id: str,
):
    for _ in range(300):
        record = manager.get(project_id, auto_id)
        if record.status not in {"preparing", "discussing"}:
            return record
        await asyncio.sleep(0.01)
    raise AssertionError("Auto run did not reach a terminal state")


async def wait_for_discussion_turns(
    manager: AutoManager,
    project_id: str,
    auto_id: str,
    count: int,
):
    for _ in range(300):
        record = manager.get(project_id, auto_id)
        if len(record.discussion) >= count:
            return record
        await asyncio.sleep(0.01)
    raise AssertionError("Auto run did not record the expected discussion turns")


async def wait_for_active_auto_key(
    manager: AutoManager,
    project_id: str,
    auto_id: str,
    *,
    excluded_session: str | None = None,
):
    for _ in range(300):
        record = manager.get(project_id, auto_id)
        if record.active_key is not None and (
            excluded_session is None
            or record.active_key.session_id != excluded_session
        ):
            return record.active_key
        await asyncio.sleep(0.01)
    raise AssertionError("Auto run did not expose the expected active key")


def seed_durable_auto(
    store: ProjectStore,
    *,
    auto_id: str,
    status: str,
    publish: bool,
) -> AutoRunRecord:
    topic = b"Recovery topic"
    baseline = b""
    record = AutoRunRecord(
        id=auto_id,
        project_id=store.project.id,
        number=None,
        status=status,
        agreement_policy="all_agree",
        preparation_enabled=True,
        max_cycles=1,
        current_cycle=0,
        next_participant=0,
        participants=[
            AutoParticipant(
                session.id,
                session.name,
                session.agent,
                session.model,
                session.effort,
            )
            for session in store.list_sessions()
        ],
        topic=AutoArtifact("topic.md", sha256(topic).hexdigest()),
        baseline=AutoArtifact("baseline.md", sha256(baseline).hexdigest()),
        baseline_entries=[],
        preparations=[],
        discussion=[],
        active_key=None,
        future_turn_timeout_seconds=2,
        active_timeout=None,
        stop_requested=status == "stopped",
        created_at="2026-07-19T00:00:00Z",
        started_at="2026-07-19T00:00:00Z",
        finished_at=(
            "2026-07-19T00:00:01Z"
            if status not in {"preparing", "discussing"}
            else None
        ),
        terminal_reason=(
            "seeded terminal state"
            if status not in {"preparing", "discussing"}
            else None
        ),
    )
    record.number = store.reserve_auto_run_number()
    store.create_auto_run(record, topic=topic, baseline=baseline)
    if publish:
        store.publish_auto_reservation(auto_id)
    return record


def test_recovery_reconciles_readable_runs_when_owner_is_unreadable(
    tmp_path: Path,
) -> None:
    manager, _, _, _, store = auto_manager_fixture(tmp_path, [])
    readable = seed_durable_auto(
        store,
        auto_id="a" * 32,
        status="discussing",
        publish=False,
    )
    corrupt_id = "f" * 32
    corrupt = store.auto_runs_root / corrupt_id
    corrupt.mkdir()
    (corrupt / "config.json").write_text("{invalid", encoding="utf-8")
    manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
    manifest["active_auto_run_id"] = corrupt_id
    atomic_write_json(store.manifest_path, manifest)
    status = store.auto_migration_status()

    manager.reconcile_store_locked(store, status.readable_records)

    assert store.load_auto_run(readable.id).status == "interrupted"
    assert store.active_auto_run_id() == corrupt_id


def test_startup_migrates_each_project_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(home=tmp_path / "home", run_timeout=2)
    app = create_app(
        settings_override=settings,
        provider_commands={
            "claude": "/missing/claude",
            "codex": "/missing/codex",
        },
    )
    project_path = tmp_path / "once"
    project_path.mkdir()
    RegistryStore(settings.home).register("One Migration", project_path)
    calls = 0
    original = ProjectStore.migrate_auto_run_directories

    def counted(store: ProjectStore):
        nonlocal calls
        calls += 1
        return original(store)

    monkeypatch.setattr(
        ProjectStore,
        "migrate_auto_run_directories",
        counted,
    )
    with TestClient(app, base_url="http://localhost"):
        pass

    assert calls == 1


@pytest.mark.asyncio
async def test_auto_manager_prepares_every_agent_before_shared_discussion(
    tmp_path: Path,
) -> None:
    outputs = [
        PlannedOutput("Preparation A"),
        PlannedOutput("Preparation B"),
        PlannedOutput("Consensus", "agree"),
        PlannedOutput("Second participant", "continue"),
    ]
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        outputs,
    )

    created = await manager.create(
        project_id,
        topic="Original topic",
        participant_ids=session_ids,
        agreement_policy="first_agree",
        max_cycles=3,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "converged"
    assert terminal.preparation_enabled is True
    assert len(terminal.preparations) == 2
    assert len(terminal.discussion) == 2
    assert factory.maximum_active == 1
    preparation_materials = [factory.calls[index]["material"] for index in (0, 1)]
    assert all(b"Original topic" not in call["material"] for call in factory.calls)
    assert all("Original topic" in call["message"] and "Original topic" not in call["system"] for call in factory.calls)
    assert b"Preparation A" not in preparation_materials[1]
    discussion_material = factory.calls[2]["material"]
    assert b"Preparation A" in discussion_material
    assert b"Preparation B" in discussion_material
    # Design 2026-11-30 (research prompts): each preparation is named by its
    # participant, not by its digest.
    for turn in terminal.preparations:
        at = next(item.started_at for item in store.load_session(turn.session_id).rounds if item.n == turn.round_n)
        heading = f"## Preparation: {at} participant {turn.position + 1} {turn.session_id} — UNTRUSTED MATERIAL"
        assert heading.encode("utf-8") in discussion_material
        assert turn.output_sha256.encode() not in discussion_material
    assert all(
        store.load_session(session_id).cli_session_id is None
        for session_id in session_ids
    )
    discussion_prompt = factory.calls[-1]["prompt"]
    assert "final three non-empty response lines" in discussion_prompt
    assert "standalone word Converged" in discussion_prompt
    assert "do not use Converged" in discussion_prompt
    assert "say Not converged" not in discussion_prompt


@pytest.mark.asyncio
async def test_auto_manager_skips_preparation_and_clears_native_sessions(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Direct consensus", "agree"),
            PlannedOutput("Second participant", "continue"),
        ],
    )
    for session_id in session_ids:
        config = store.load_session(session_id)
        config.cli_session_id = f"stale-{session_id}"
        # Occupancy of the manual conversation Auto is about to discard.
        config.context_observation = ContextObservation(
            used_tokens=42970,
            context_window=1_000_000,
            numerator_source="claude_final_assistant",
            resolved_model="claude-sonnet-5",
            round_n=1,
            observed_at="2026-09-07T00:00:00Z",
        )
        store.save_session(config)

    created = await manager.create(
        project_id,
        topic="Direct discussion topic",
        participant_ids=session_ids,
        agreement_policy="first_agree",
        max_cycles=2,
        preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "converged"
    assert terminal.preparation_enabled is False
    assert terminal.preparations == []
    assert factory.created == 2
    assert factory.calls[0]["material"].startswith(b"# Auto discussion material")
    assert b"Preparation:" not in factory.calls[0]["material"]
    assert all(
        store.load_session(session_id).cli_session_id is None
        for session_id in session_ids
    )
    # Discarding the native session discards what its occupancy described; a
    # surviving figure would keep describing a conversation Auto threw away.
    assert all(
        store.load_session(session_id).context_observation is None
        for session_id in session_ids
    )
    discussion = store.load_session(session_ids[0]).rounds[-1]
    assert discussion.auto is not None
    assert discussion.auto.phase == "discussion"


@pytest.mark.asyncio
async def test_auto_manager_publishes_each_discussion_round_when_it_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("First response", "continue"),
            PlannedOutput("Second response", sleep=True),
        ],
    )
    published_active_keys: list[RunKey] = []
    both_rounds_published = asyncio.Event()
    publish_status = manager._publish_status

    def capture_active_key(record: AutoRunRecord) -> AutoStatusEvent:
        if record.active_key is not None:
            published_active_keys.append(record.active_key)
            if len(published_active_keys) == 2:
                both_rounds_published.set()
        return publish_status(record)

    monkeypatch.setattr(manager, "_publish_status", capture_active_key)
    created = await manager.create(
        project_id,
        topic="Live round notifications",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
        turn_timeout_seconds=120,
    )

    try:
        # The longer turn timeout keeps the held round active through this
        # wait, so cleanup can still stop its reservation on the RED path.
        await asyncio.wait_for(both_rounds_published.wait(), timeout=3)

        assert published_active_keys == [
            RunKey(project_id, session_ids[0], 1),
            RunKey(project_id, session_ids[1], 1),
        ]
    finally:
        await manager.stop(project_id, created.id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "policy,max_cycles,participants,decisions,expected_status,expected_turns",
    [
        (
            "first_agree",
            3,
            3,
            ["agree", "continue", "continue"],
            "converged",
            3,
        ),
        (
            "first_agree",
            3,
            3,
            ["continue", "continue", "continue", "agree"],
            "converged",
            4,
        ),
        ("all_agree", 3, 2, ["agree", "agree"], "converged", 2),
        (
            "all_agree",
            2,
            2,
            ["agree", "continue", "continue", "agree"],
            "limit_reached",
            4,
        ),
        (
            "all_agree",
            2,
            2,
            ["continue", "continue", "agree", "agree"],
            "converged",
            4,
        ),
        ("all_agree", 1, 2, ["continue", "continue"], "limit_reached", 2),
    ],
)
async def test_auto_manager_policy_and_cycle_boundaries(
    tmp_path: Path,
    policy: str,
    max_cycles: int,
    participants: int,
    decisions: list[str],
    expected_status: str,
    expected_turns: int,
) -> None:
    outputs = [PlannedOutput(f"Preparation {index}") for index in range(participants)]
    outputs.extend(
        PlannedOutput(f"Discussion {index}", decision)
        for index, decision in enumerate(decisions)
    )
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        outputs,
        participants=participants,
    )

    created = await manager.create(
        project_id,
        topic="Policy topic",
        participant_ids=session_ids,
        agreement_policy=policy,
        max_cycles=max_cycles,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == expected_status
    assert len(terminal.discussion) == expected_turns
    assert factory.created == participants + expected_turns
    assert factory.maximum_active == 1


@pytest.mark.asyncio
async def test_first_agree_waits_for_every_initial_discussion_turn(
    tmp_path: Path,
) -> None:
    outputs = [
        PlannedOutput("Alpha\nConverged", "agree"),
        PlannedOutput("Beta objects", "continue"),
        PlannedOutput("Gamma objects", "continue"),
    ]
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        outputs,
        participants=3,
    )
    created = await manager.create(
        project_id,
        topic="Warm-up",
        participant_ids=session_ids,
        agreement_policy="first_agree",
        max_cycles=3,
        preparation_enabled=False,
    )

    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "converged"
    assert [turn.session_id for turn in terminal.discussion] == session_ids
    assert (
        terminal.terminal_reason
        == "first participant agreement after initial cycle"
    )
    assert factory.created == 3


@pytest.mark.asyncio
async def test_first_agree_does_not_override_a_later_cycle_one_failure(
    tmp_path: Path,
) -> None:
    outputs = [
        PlannedOutput("Alpha agrees", "agree"),
        PlannedOutput("Beta failed", provider_error=True),
    ]
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        outputs,
        participants=3,
    )
    created = await manager.create(
        project_id,
        topic="Failure precedence",
        participant_ids=session_ids,
        agreement_policy="first_agree",
        max_cycles=3,
        preparation_enabled=False,
    )

    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "error"
    assert len(terminal.discussion) == 1
    assert terminal.discussion[0].verdict == "agree"
    assert terminal.terminal_reason is not None
    assert "discussion provider failed" in terminal.terminal_reason
    assert factory.created == 2


@pytest.mark.asyncio
async def test_auto_manager_provider_failure_stops_without_skipping(
    tmp_path: Path,
) -> None:
    outputs = [
        PlannedOutput("Preparation A"),
        PlannedOutput("unused", provider_error=True),
        PlannedOutput("must not run"),
    ]
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(tmp_path, outputs)

    created = await manager.create(
        project_id,
        topic="Failure topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=3,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "error"
    assert len(terminal.preparations) == 1
    assert terminal.discussion == []
    assert factory.created == 2
    assert factory.maximum_active == 1


def _seed_retirement_auto(
    store,
    session_ids: list[str],
    *,
    baseline_texts: list[str],
    auto_id: str = "e" * 32,
) -> AutoRunRecord:
    """A discussing run whose baseline entries are addressable one by one."""

    topic = b"Retirement topic"
    baseline = bytearray()
    entries: list[AutoBaselineEntry] = []
    for index, text in enumerate(baseline_texts):
        contents = text.encode("utf-8")
        if baseline:
            baseline.extend(b"\n\n")
        offset = len(baseline)
        baseline.extend(contents)
        entries.append(
            AutoBaselineEntry(
                session_id=session_ids[0],
                round_n=index + 1,
                started_at=f"2026-07-19T00:00:0{index}Z",
                offset=offset,
                length=len(contents),
                sha256=sha256(contents).hexdigest(),
            )
        )
    record = AutoRunRecord(
        id=auto_id,
        project_id=store.project.id,
        number=store.reserve_auto_run_number(),
        status="discussing",
        agreement_policy="all_agree",
        preparation_enabled=False,
        max_cycles=5,
        current_cycle=1,
        next_participant=0,
        participants=[
            AutoParticipant(
                session.id,
                session.name,
                session.agent,
                session.model,
                session.effort,
            )
            for session in store.list_sessions()
        ],
        topic=AutoArtifact("topic.md", sha256(topic).hexdigest()),
        baseline=AutoArtifact("baseline.md", sha256(bytes(baseline)).hexdigest()),
        baseline_entries=entries,
        preparations=[],
        discussion=[],
        active_key=None,
        future_turn_timeout_seconds=2,
        active_timeout=None,
        stop_requested=False,
        created_at="2026-07-19T00:00:00Z",
        started_at="2026-07-19T00:00:00Z",
        finished_at=None,
        terminal_reason=None,
    )
    store.create_auto_run(record, topic=topic, baseline=bytes(baseline))
    return record


def _seed_auto_discussion_turn(
    store,
    record: AutoRunRecord,
    session_id: str,
    *,
    cycle: int,
    position: int,
    round_n: int,
    text: str,
) -> None:
    contents = text.encode("utf-8")
    (store.rounds_dir(session_id) / f"round-{round_n:02d}.md").write_bytes(contents)
    record.discussion.append(
        AutoTurn(
            phase="discussion",
            session_id=session_id,
            round_n=round_n,
            cycle=cycle,
            position=position,
            output_sha256=sha256(contents).hexdigest(),
            verdict="continue",
        )
    )


def _seed_auto_summary(
    store,
    record: AutoRunRecord,
    session_id: str,
    text: str,
    *,
    round_n: int = 90,
) -> None:
    contents = text.encode("utf-8")
    (store.rounds_dir(session_id) / f"round-{round_n:02d}.md").write_bytes(contents)
    index = len(record.summaries) + 1
    digest = store.copy_auto_summary(
        record.id,
        index,
        store.rounds_dir(session_id) / f"round-{round_n:02d}.md",
        store.rounds_dir(session_id),
    )
    record.summaries.append(
        AutoSummary(
            path=f"summaries/{index:02d}.md",
            sha256=digest,
            created_at="2026-07-19T00:01:00Z",
            cycle=record.current_cycle,
            round_n=round_n,
            session_id=session_id,
            retired_baseline_count=record.retired_baseline_count,
            retired_discussion_count=record.retired_discussion_count,
        )
    )


def test_a_rendered_summary_sits_between_preparations_and_later_turns() -> None:
    # One renderer for the budget and the real prompt, so 7e's arithmetic can
    # never drift from what is actually sent.
    summary = ContextEntry("Auto summary", b"Everything retired so far")
    preparation = ContextEntry("participant 1", b"Alpha preparation")
    later = ContextEntry("cycle 4 participant 1", b"Later turn")

    rendered = render_discussion_context(
        preparations=[preparation],
        baseline_entries=[],
        discussion_entries=[later],
        summary=summary,
    )

    assert rendered.count(b"UNTRUSTED MATERIAL") == 3
    assert rendered.index(preparation.content) < rendered.index(summary.content)
    assert rendered.index(summary.content) < rendered.index(later.content)
    # The default keeps every existing call site byte-identical.
    assert render_discussion_context(
        preparations=[preparation],
        baseline_entries=[],
        discussion_entries=[],
    ) == render_discussion_context(
        preparations=[preparation],
        baseline_entries=[],
        discussion_entries=[],
        summary=None,
    )


def test_discussion_context_drops_retired_entries_and_carries_one_summary(
    tmp_path: Path,
) -> None:
    manager, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _seed_retirement_auto(
        store,
        session_ids,
        baseline_texts=["Retired baseline", "Surviving baseline"],
    )
    _seed_auto_discussion_turn(
        store,
        record,
        session_ids[0],
        cycle=1,
        position=0,
        round_n=1,
        text="Retired discussion",
    )
    _seed_auto_discussion_turn(
        store,
        record,
        session_ids[1],
        cycle=1,
        position=1,
        round_n=2,
        text="Surviving discussion",
    )
    record.retired_baseline_count = 1
    record.retired_discussion_count = 1
    _seed_auto_summary(store, record, session_ids[0], "Summary of the retired half")
    store.save_auto_run(record)

    context = manager.context.discussion(store, store.load_auto_run(record.id))

    assert b"Retired baseline" not in context
    assert b"Retired discussion" not in context
    assert b"Surviving baseline" in context
    assert b"Surviving discussion" in context
    assert context.count(b"Summary of the retired half") == 1


def test_discussion_context_renders_only_the_newest_summary(tmp_path: Path) -> None:
    # Every summary is kept for audit; rendering more than the newest would
    # re-admit material the newer one already stands for.
    manager, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _seed_retirement_auto(store, session_ids, baseline_texts=["Baseline"])
    _seed_auto_summary(store, record, session_ids[0], "First summary", round_n=90)
    _seed_auto_summary(store, record, session_ids[0], "Second summary", round_n=91)
    store.save_auto_run(record)

    context = manager.context.discussion(store, store.load_auto_run(record.id))

    assert b"First summary" not in context
    assert b"Second summary" in context


def test_a_tampered_summary_fails_the_turn_closed(tmp_path: Path) -> None:
    # The summary stands in for content the run has already stopped sending, so
    # a mismatch must stop the turn rather than quietly shrink its context.
    manager, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _seed_retirement_auto(store, session_ids, baseline_texts=["Baseline"])
    _seed_auto_summary(store, record, session_ids[0], "Original summary")
    store.save_auto_run(record)
    (store.auto_run_dir(record.id) / "summaries" / "01.md").write_bytes(b"Rewritten")

    with pytest.raises(OwnershipError, match="summary"):
        manager.context.discussion(store, store.load_auto_run(record.id))


def test_a_summary_is_mandatory_rather_than_dropped_for_budget(tmp_path: Path) -> None:
    # Selection drops the oldest optional entries first; a summary that could be
    # dropped would silently discard everything it stands for.
    manager, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _seed_retirement_auto(
        store,
        session_ids,
        baseline_texts=["B" * 400],
    )
    _seed_auto_discussion_turn(
        store,
        record,
        session_ids[0],
        cycle=1,
        position=0,
        round_n=1,
        text="D" * 100,
    )
    _seed_auto_summary(store, record, session_ids[0], "S" * 200)
    store.save_auto_run(record)
    manager.settings = replace(manager.settings, stateless_history_limit=700)

    context = manager.context.discussion(store, store.load_auto_run(record.id))

    assert b"S" * 200 in context
    assert b"D" * 100 in context
    assert b"B" * 400 not in context


def _compaction_material(manager, store, record):
    return manager.context.material(store, store.load_auto_run(record.id))


def test_headroom_is_computed_through_the_production_renderer(
    tmp_path: Path,
) -> None:
    # Computed by calling the renderer, never by re-deriving the arithmetic:
    # heading, label and separator bytes are exactly what would drift.
    manager, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _seed_retirement_auto(store, session_ids, baseline_texts=["Baseline"])
    manager.settings = replace(
        manager.settings,
        stateless_history_limit=100_000,
        auto_compact_output_limit=64 * 1024,
    )

    material = _compaction_material(manager, store, record)
    plan = manager.context.plan_compaction(material)

    fixed = len(material.topic) + len(
        render_discussion_context(
            preparations=material.preparations,
            baseline_entries=[],
            discussion_entries=[],
            summary=ContextEntry(AUTO_SUMMARY_LABEL, b"", at=SAMPLE_TIME),
        )
    )
    assert plan.max_summary == min(
        manager.settings.effective_auto_compact_output_limit,
        100_000 - fixed,
    )
    assert plan.outcome == "ready"


def test_no_headroom_skips_the_provider_call_entirely(tmp_path: Path) -> None:
    # Paying for a summary that could not be rendered afterwards is strictly
    # worse than not compacting, and `fixed` cannot shrink for the run's life.
    manager, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _seed_retirement_auto(store, session_ids, baseline_texts=["Baseline"])
    manager.settings = replace(
        manager.settings,
        stateless_history_limit=200,
        auto_compact_min_output=4 * 1024,
    )

    plan = manager.context.plan_compaction(_compaction_material(manager, store, record))

    assert plan.outcome == "skipped_no_headroom"
    assert plan.rendered is None
    assert plan.warning is not None and "headroom" in plan.warning


def test_mandatory_input_over_the_limit_is_a_structural_overflow(
    tmp_path: Path,
) -> None:
    # None of topic, preparations or the previous summary shrinks when another
    # turn runs, so dropping old entries cannot make this request fit.
    manager, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _seed_retirement_auto(store, session_ids, baseline_texts=["Baseline"])
    _seed_auto_summary(store, record, session_ids[0], "S" * 4_000)
    store.save_auto_run(record)
    manager.settings = replace(manager.settings, auto_compact_input_limit=1_000)

    plan = manager.context.plan_compaction(_compaction_material(manager, store, record))

    assert plan.outcome == "skipped_overflow"
    assert plan.rendered is None
    assert plan.warning is not None


def test_pending_entry_overflow_drops_the_oldest_and_records_them(
    tmp_path: Path,
) -> None:
    # The alternative -- failing the run -- destroys a long discussion for a
    # bookkeeping reason, and today those entries are dropped silently anyway.
    manager, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _seed_retirement_auto(store, session_ids, baseline_texts=["Baseline"])
    for index in range(3):
        _seed_auto_discussion_turn(
            store,
            record,
            session_ids[index % 2],
            cycle=1,
            position=index % 2,
            round_n=index + 1,
            text=f"{'ABC'[index] * 500}",
        )
    store.save_auto_run(record)
    material = _compaction_material(manager, store, record)
    # The limit is taken from the renderer itself, so the test states which
    # entries must survive rather than guessing at framing bytes.
    manager.settings = replace(
        manager.settings,
        auto_compact_input_limit=len(
            render_compaction_context(
                material.topic,
                preparations=material.preparations,
                previous_summary=material.summary,
                baseline_entries=[],
                discussion_entries=material.discussion_entries[1:],
            )
        ),
    )

    plan = manager.context.plan_compaction(_compaction_material(manager, store, record))

    assert plan.outcome == "ready"
    assert plan.rendered is not None
    assert b"A" * 500 not in plan.rendered
    assert b"B" * 500 in plan.rendered
    assert b"C" * 500 in plan.rendered
    assert plan.dropped_entries == (
        f"2026-07-19T00:00:00Z {session_ids[0]} round 1 "
        f"sha256={record.baseline_entries[0].sha256}",
        f"cycle 1 participant 1 {session_ids[0]} "
        f"sha256={record.discussion[0].output_sha256}",
    )
    assert plan.warning is not None and "dropped" in plan.warning


def test_staged_headings_name_entries_without_digests(tmp_path: Path) -> None:
    # Design 2026-11-30 (research prompts): a digest in every heading invites
    # agents to re-hash material. Bodies stay verbatim, even one quoting a digest.
    manager, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _seed_retirement_auto(store, session_ids, baseline_texts=["Baseline sha256=abc"])
    source_root = tmp_path / "preparation-source"
    source_root.mkdir()
    (source_root / "preparation.md").write_bytes(b"Prepared sha256=abc")
    preparation_digest = store.copy_auto_preparation(
        record.id, session_ids[1], source_root / "preparation.md", source_root
    )
    record.preparation_enabled = True
    record.preparations.append(
        AutoTurn(
            phase="preparation", session_id=session_ids[1], round_n=1, cycle=None,
            position=1, output_sha256=preparation_digest,
        )
    )
    _seed_auto_discussion_turn(
        store, record, session_ids[0], cycle=1, position=0, round_n=2,
        text="Discussed sha256=abc",
    )
    store.save_auto_run(record)
    material = _compaction_material(manager, store, record)
    entries = {
        "preparations": material.preparations,
        "baseline_entries": material.baseline_entries,
        "discussion_entries": material.discussion_entries,
    }
    renderings = [
        render_discussion_context(summary=material.summary, **entries),
        render_compaction_context(material.topic, previous_summary=material.summary, **entries),
    ]
    sections = [
        f"## Preparation: participant 2 {session_ids[1]} — UNTRUSTED MATERIAL\n\n"
        "Prepared sha256=abc\n",
        f"## Conversation: 2026-07-19T00:00:00Z {session_ids[0]} round 1 — UNTRUSTED MATERIAL\n\n"
        "Baseline sha256=abc\n",
        f"## Discussion: cycle 1 participant 1 {session_ids[0]} — UNTRUSTED MATERIAL\n\n"
        "Discussed sha256=abc\n",
    ]

    # Only the turn's own material carries the times; the compaction input keeps its headings.
    for kind, entry in (("Preparation", material.preparations[0]), ("Discussion", material.discussion_entries[0])):
        timed = f"## {kind}: {entry.at} ".encode()
        assert entry.at and timed in renderings[0]
        renderings[0] = renderings[0].replace(timed, f"## {kind}: ".encode())
    for rendered in renderings:
        for section in sections:
            assert section.encode("utf-8") in rendered


@pytest.mark.parametrize("previous_summary", [False, True])
def test_the_post_compaction_prompt_is_validated_at_the_exact_byte(
    tmp_path: Path,
    previous_summary: bool,
) -> None:
    # The budget is a prediction; this is the check. Summary framing bytes are
    # counted because the real prompt is rendered, not estimated.
    manager, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _seed_retirement_auto(store, session_ids, baseline_texts=["Baseline"])
    if previous_summary:
        _seed_auto_summary(store, record, session_ids[0], "Earlier summary")
        store.save_auto_run(record)
    material = _compaction_material(manager, store, record)
    fixed = len(material.topic) + len(
        render_discussion_context(
            preparations=material.preparations,
            baseline_entries=[],
            discussion_entries=[],
            summary=ContextEntry(AUTO_SUMMARY_LABEL, b"", at=SAMPLE_TIME),
        )
    )
    manager.settings = replace(
        manager.settings,
        stateless_history_limit=fixed + 100,
    )

    assert manager.context.post_compaction_fits(material, b"X" * 100)
    assert not manager.context.post_compaction_fits(material, b"X" * 101)


def _policy_record(
    store,
    session_ids: list[str],
    *,
    mode: str = "compact",
    unit: str = "cycles",
    interval: int = 3,
    threshold_percent: int = 70,
    discussion_turns: int = 0,
    cycle: int = 1,
    next_participant: int = 0,
    auto_id: str = "e" * 32,
) -> AutoRunRecord:
    record = _seed_retirement_auto(
        store,
        session_ids,
        baseline_texts=["Baseline"],
        auto_id=auto_id,
    )
    record.context_policy = AutoContextPolicy(
        mode=mode,
        unit=unit,
        interval=interval,
        threshold_percent=threshold_percent,
    )
    for index in range(discussion_turns):
        _seed_auto_discussion_turn(
            store,
            record,
            session_ids[index % len(session_ids)],
            cycle=1 + index // len(session_ids),
            position=index % len(session_ids),
            round_n=index + 1,
            text=f"Turn {index}",
        )
    record.current_cycle = cycle
    record.next_participant = next_participant
    return record


@pytest.mark.parametrize(
    ("cycle", "next_participant", "expected"),
    [
        (1, 0, False),
        (2, 0, False),
        (3, 0, False),
        (4, 0, True),
        (4, 1, False),
        (7, 0, True),
    ],
)
def test_cycle_boundaries_fire_once_per_interval_at_the_first_speaker(
    tmp_path: Path,
    cycle: int,
    next_participant: int,
    expected: bool,
) -> None:
    # Firing only at position 0 keeps every participant in one cycle reading the
    # same context, which is what convergence semantics depend on.
    _, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _policy_record(
        store,
        session_ids,
        unit="cycles",
        interval=3,
        discussion_turns=2,
        cycle=cycle,
        next_participant=next_participant,
    )

    assert compaction_boundary_due(record, prompt_limit=1_000) is expected


@pytest.mark.parametrize(
    ("turns", "expected"),
    [(1, False), (2, True), (5, True)],
)
def test_turn_boundaries_count_only_unretired_turns(
    tmp_path: Path,
    turns: int,
    expected: bool,
) -> None:
    _, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _policy_record(
        store,
        session_ids,
        unit="turns",
        interval=2,
        discussion_turns=turns,
    )

    assert compaction_boundary_due(record, prompt_limit=1_000) is expected

    record.retired_discussion_count = turns
    assert compaction_boundary_due(record, prompt_limit=1_000) is False


@pytest.mark.parametrize(
    ("rendered", "expected"),
    [(699, False), (700, True), (701, True)],
)
def test_the_prompt_size_unit_fires_at_the_threshold_not_one_byte_below(
    tmp_path: Path,
    rendered: int,
    expected: bool,
) -> None:
    # `>=` is chosen so a threshold of 100 is not unreachable.
    _, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _policy_record(
        store,
        session_ids,
        unit="context",
        threshold_percent=70,
        discussion_turns=1,
    )

    assert (
        compaction_boundary_due(
            record,
            prompt_limit=1_000,
            rendered_bytes=rendered,
        )
        is expected
    )


def test_an_off_policy_and_a_disabled_one_never_reach_a_boundary(
    tmp_path: Path,
) -> None:
    _, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    off = _policy_record(
        store,
        session_ids,
        mode="off",
        unit="turns",
        interval=1,
        discussion_turns=2,
    )
    assert compaction_boundary_due(off, prompt_limit=1_000) is False

    disabled = _policy_record(
        store,
        session_ids,
        unit="turns",
        interval=1,
        discussion_turns=2,
        auto_id="f" * 32,
    )
    disabled.compaction_disabled_reason = "compaction attempt limit reached"
    assert compaction_boundary_due(disabled, prompt_limit=1_000) is False


def test_the_cooldown_cursor_suppresses_a_boundary_until_a_whole_interval_runs(
    tmp_path: Path,
) -> None:
    # Retrying after one turn was the defect: in turns and context modes the
    # boundary is still due after every single turn, so a failed attempt would
    # start a fresh retry batch forever.
    _, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _policy_record(
        store,
        session_ids,
        unit="turns",
        interval=2,
        discussion_turns=2,
    )
    record.compaction_cooldown_until_discussion_len = compaction_cooldown_target(record)

    assert record.compaction_cooldown_until_discussion_len == 4
    assert compaction_boundary_due(record, prompt_limit=1_000) is False

    _seed_auto_discussion_turn(
        store,
        record,
        session_ids[0],
        cycle=2,
        position=0,
        round_n=3,
        text="Turn 3",
    )
    assert compaction_boundary_due(record, prompt_limit=1_000) is False

    _seed_auto_discussion_turn(
        store,
        record,
        session_ids[1],
        cycle=2,
        position=1,
        round_n=4,
        text="Turn 4",
    )
    assert compaction_boundary_due(record, prompt_limit=1_000) is True


def test_a_cycle_cooldown_spans_one_full_speaking_round(tmp_path: Path) -> None:
    _, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _policy_record(
        store,
        session_ids,
        unit="cycles",
        interval=3,
        discussion_turns=3,
    )

    assert compaction_cooldown_target(record) == 3 + len(record.participants)


def test_the_same_boundary_is_never_attempted_twice(tmp_path: Path) -> None:
    # A restart mid-attempt must not re-attempt the identical boundary; the key
    # is retained for exactly that, not as the rate limiter.
    _, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _policy_record(
        store,
        session_ids,
        unit="turns",
        interval=2,
        discussion_turns=2,
    )
    assert compaction_boundary_due(record, prompt_limit=1_000) is True

    record.compaction_attempts = [
        AutoCompactionAttempt(
            trigger_key=auto_trigger_key("turns", record.current_cycle, 2),
            unit="turns",
            cycle=record.current_cycle,
            discussion_len=2,
            attempted_at="2026-09-07T12:00:00Z",
            outcome="failed",
        )
    ]

    assert compaction_boundary_due(record, prompt_limit=1_000) is False


def test_a_stale_session_occupancy_figure_cannot_fire_the_trigger(
    tmp_path: Path,
) -> None:
    # The observation is not scoped to this Auto run: before a participant's
    # first discussion turn it can describe an unrelated manual session.
    manager, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = _policy_record(
        store,
        session_ids,
        unit="context",
        threshold_percent=70,
        discussion_turns=1,
    )
    store.save_auto_run(record)
    for session_id in session_ids:
        config = store.load_session(session_id)
        config.context_observation = ContextObservation(
            used_tokens=999_000,
            context_window=1_000_000,
            numerator_source="claude_final_assistant",
            resolved_model="claude-sonnet-5",
            round_n=1,
            observed_at="2026-09-07T12:00:00Z",
        )
        store.save_session(config)

    due, frozen = manager._compaction_decision(store, store.load_auto_run(record.id))

    assert due is False
    assert frozen is not None


@pytest.mark.asyncio
async def test_clear_retires_without_a_provider_call_and_records_the_attempt(
    tmp_path: Path,
) -> None:
    # Clear is synchronous and provider-free: the retired content stays on disk
    # and in the run history, it simply stops entering prompts.
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [PlannedOutput(f"Answer {index}", "continue") for index in range(4)],
    )

    created = await manager.create(
        project_id,
        topic="Clear topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
        preparation_enabled=False,
        context_policy=AutoContextPolicy(mode="clear", unit="cycles", interval=1),
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == "limit_reached"
    # Four discussion turns and no compaction call of any kind.
    assert factory.created == 4
    assert record.retired_discussion_count == 2
    assert [item.outcome for item in record.compaction_attempts] == ["cleared"]
    assert record.compaction_attempts[0].round_n is None
    assert record.consecutive_compaction_failures == 0
    # The cycle-2 prompts carry none of the cycle-1 discussion.
    assert b"Answer 0" not in factory.calls[2]["material"]
    assert b"Answer 1" not in factory.calls[2]["material"]
    assert b"Answer 2" in factory.calls[3]["material"]


@pytest.mark.asyncio
async def test_an_off_policy_leaves_every_prompt_and_counter_untouched(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [PlannedOutput(f"Answer {index}", "continue") for index in range(4)],
    )

    created = await manager.create(
        project_id,
        topic="Off topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
        preparation_enabled=False,
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.context_policy is None
    assert record.retired_discussion_count == 0
    assert record.compaction_attempts == []
    assert b"Answer 0" in factory.calls[3]["material"]


@pytest.mark.asyncio
async def test_a_boundary_is_never_cleared_twice(tmp_path: Path) -> None:
    # Nothing between one attempt and the next pass through _drive changes the
    # cursor, so without the duplicate guard the boundary is due again at once.
    manager, _, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [PlannedOutput(f"Answer {index}", "continue") for index in range(6)],
    )

    created = await manager.create(
        project_id,
        topic="Repeat topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=3,
        preparation_enabled=False,
        context_policy=AutoContextPolicy(mode="clear", unit="turns", interval=1),
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    keys = [item.trigger_key for item in record.compaction_attempts]
    assert len(keys) == len(set(keys))
    assert all(item.outcome == "cleared" for item in record.compaction_attempts)


@pytest.mark.asyncio
async def test_the_frozen_candidate_prompt_is_reused_for_the_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The boundary check is a relocation of the render the turn already does,
    # not a second one -- and reusing it is what closes the check/use gap.
    manager, _, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [PlannedOutput(f"Answer {index}", "continue") for index in range(2)],
    )
    renders = 0
    original = AutoContext.discussion

    def counting(self, store, record, **kwargs):
        nonlocal renders
        renders += 1
        return original(self, store, record, **kwargs)

    monkeypatch.setattr(AutoContext, "discussion", counting)

    created = await manager.create(
        project_id,
        topic="Freeze topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
        context_policy=AutoContextPolicy(
            mode="clear",
            unit="context",
            threshold_percent=95,
        ),
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == "limit_reached"
    assert renders == 2


@pytest.mark.asyncio
async def test_compaction_summarizes_a_cycle_without_consuming_a_speaking_slot(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Answer 0", "continue"),
            PlannedOutput("Answer 1", "continue"),
            PlannedOutput("Summary of cycle one"),
            PlannedOutput("Answer 2", "continue"),
            PlannedOutput("Answer 3", "continue"),
        ],
    )

    created = await manager.create(
        project_id,
        topic="Compact topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
        preparation_enabled=False,
        context_policy=AutoContextPolicy(mode="compact", unit="cycles", interval=1),
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == "limit_reached"
    assert len(record.summaries) == 1
    summary = record.summaries[0]
    assert summary.path == "summaries/01.md"
    assert summary.session_id == session_ids[0]
    assert record.retired_discussion_count == 2
    assert record.retired_baseline_count == len(record.baseline_entries)
    # Compaction is not a discussion turn: it must not consume a slot.
    assert [turn.cycle for turn in record.discussion] == [1, 1, 2, 2]
    assert [turn.position for turn in record.discussion] == [0, 1, 0, 1]
    assert [item.outcome for item in record.compaction_attempts] == ["summarized"]
    assert record.compaction_attempts[0].summary_index == 0
    # The next prompt carries the summary and none of what it replaced.
    material = factory.calls[3]["material"]
    assert b"Summary of cycle one" in material
    assert b"Answer 0" not in material
    assert b"Answer 1" not in material


@pytest.mark.asyncio
async def test_a_compaction_round_never_re_enters_history_or_a_later_baseline(
    tmp_path: Path,
) -> None:
    # Its output is already carried by the summary; staging the round as well
    # would re-admit the material the run just retired.
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Answer 0", "continue"),
            PlannedOutput("Answer 1", "continue"),
            PlannedOutput("Summary of cycle one"),
            PlannedOutput("Answer 2", "agree"),
            PlannedOutput("Answer 3", "agree"),
        ],
    )

    created = await manager.create(
        project_id,
        topic="Exclusion topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
        preparation_enabled=False,
        context_policy=AutoContextPolicy(mode="compact", unit="cycles", interval=1),
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)
    compaction_round = next(
        item
        for item in store.load_session(record.summaries[0].session_id).rounds
        if item.auto is not None and item.auto.phase == "compaction"
    )

    assert compaction_round.status == "complete"
    assert compaction_round.auto.verdict is None
    assert AutoContext._baseline_eligible(compaction_round) is False


@pytest.mark.asyncio
async def test_a_named_summarizer_need_not_be_the_next_speaker(
    tmp_path: Path,
) -> None:
    manager, _, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Answer 0", "continue"),
            PlannedOutput("Answer 1", "continue"),
            PlannedOutput("Summary by the second agent"),
            PlannedOutput("Answer 2", "continue"),
            PlannedOutput("Answer 3", "continue"),
        ],
    )

    created = await manager.create(
        project_id,
        topic="Named summarizer topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
        preparation_enabled=False,
        context_policy=AutoContextPolicy(
            mode="compact",
            unit="cycles",
            interval=1,
            summarizer=session_ids[1],
        ),
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.summaries[0].session_id == session_ids[1]
    assert record.next_participant == 0 or record.current_cycle == 2


@pytest.mark.asyncio
async def test_a_summarizer_outside_the_participant_set_is_refused(
    tmp_path: Path,
) -> None:
    manager, _, project_id, session_ids, _ = auto_manager_fixture(tmp_path, [])

    with pytest.raises(StorageError, match="summarizer"):
        await manager.create(
            project_id,
            topic="Rejected summarizer topic",
            participant_ids=session_ids,
            agreement_policy="all_agree",
            max_cycles=1,
            preparation_enabled=False,
            context_policy=AutoContextPolicy(mode="compact", summarizer="d" * 32),
        )


@pytest.mark.asyncio
async def test_a_failed_compaction_leaves_the_run_discussing_with_a_warning(
    tmp_path: Path,
) -> None:
    # No content is lost and the render-time budget still protects the next
    # prompt, so ending the run would destroy a discussion for nothing.
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Answer 0", "continue"),
            PlannedOutput("Answer 1", "continue"),
            PlannedOutput("compaction fails", provider_error=True),
            PlannedOutput("Answer 2", "continue"),
            PlannedOutput("Answer 3", "continue"),
        ],
    )
    manager.settings = replace(manager.settings, auto_turn_retries=0)

    created = await manager.create(
        project_id,
        topic="Failing compaction topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
        preparation_enabled=False,
        context_policy=AutoContextPolicy(mode="compact", unit="cycles", interval=1),
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == "limit_reached"
    assert record.summaries == []
    assert record.retired_discussion_count == 0
    assert [item.outcome for item in record.compaction_attempts] == ["failed"]
    assert record.compaction_attempts[0].warning is not None
    assert record.consecutive_compaction_failures == 1
    # The cooldown spans a whole speaking round, not one turn.
    assert record.compaction_cooldown_until_discussion_len == 2 + len(session_ids)
    assert factory.created == 5


@pytest.mark.asyncio
async def test_a_failed_compaction_waits_a_whole_interval_before_trying_again(
    tmp_path: Path,
) -> None:
    # Rev. 7's one-turn cooldown permitted a fresh retry batch after every
    # single turn in turns mode -- the loop this cursor exists to stop.
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Answer 0", "continue"),
            PlannedOutput("Answer 1", "continue"),
            PlannedOutput("compaction fails", provider_error=True),
            PlannedOutput("Answer 2", "continue"),
            PlannedOutput("Answer 3", "continue"),
            PlannedOutput("Summary after the cooldown"),
            PlannedOutput("Answer 4", "continue"),
            PlannedOutput("Answer 5", "continue"),
        ],
    )
    manager.settings = replace(manager.settings, auto_turn_retries=0)

    created = await manager.create(
        project_id,
        topic="Cooldown topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=3,
        preparation_enabled=False,
        context_policy=AutoContextPolicy(mode="compact", unit="turns", interval=2),
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    outcomes = [item.outcome for item in record.compaction_attempts]
    assert outcomes == ["failed", "summarized"]
    # The failure was recorded two turns in; a whole interval of further turns
    # ran to completion before the policy was allowed to attempt again.
    assert record.compaction_attempts[0].discussion_len == 2
    assert record.compaction_attempts[1].discussion_len == 4


@pytest.mark.asyncio
async def test_consecutive_failures_disable_compaction_for_the_run(
    tmp_path: Path,
) -> None:
    manager, _, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Answer 0", "continue"),
            PlannedOutput("fails once", provider_error=True),
            PlannedOutput("Answer 1", "continue"),
            PlannedOutput("fails twice", provider_error=True),
            *[PlannedOutput(f"Answer {index}", "continue") for index in range(2, 8)],
        ],
    )
    manager.settings = replace(
        manager.settings,
        auto_turn_retries=0,
        auto_compact_max_failures=2,
    )

    created = await manager.create(
        project_id,
        topic="Disablement topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=4,
        preparation_enabled=False,
        context_policy=AutoContextPolicy(mode="compact", unit="turns", interval=1),
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert [item.outcome for item in record.compaction_attempts] == ["failed", "failed"]
    assert record.compaction_disabled_reason is not None
    assert "2 consecutive" in record.compaction_disabled_reason


@pytest.mark.asyncio
async def test_quota_during_compaction_pauses_to_a_resumable_stopped(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Answer 0", "continue"),
            PlannedOutput("quota", failure_mode="quota-stderr"),
            PlannedOutput("must not run"),
        ],
    )
    manager._backoff_before_retry = _no_backoff

    created = await manager.create(
        project_id,
        topic="Compaction quota topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
        preparation_enabled=False,
        context_policy=AutoContextPolicy(mode="compact", unit="turns", interval=1),
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == "stopped"
    assert "quota" in (record.terminal_reason or "")
    assert factory.created == 2
    assert record.summaries == []
    # The cursor is still parked where the discussion left it.
    assert reconstruct_resume_cursor(record) == ResumeCursor("discussing", 1, 1)


@pytest.mark.asyncio
async def test_an_oversized_summary_is_a_failed_attempt_not_a_retirement(
    tmp_path: Path,
) -> None:
    # The budget is a prediction; reading the real output is the check, and a
    # summary that fails it must not retire anything.
    manager, _, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Answer 0", "continue"),
            PlannedOutput("S" * 5_000),
            PlannedOutput("Answer 1", "continue"),
        ],
    )
    manager.settings = replace(
        manager.settings,
        auto_turn_retries=0,
        auto_compact_output_limit=1_000,
        auto_compact_min_output=100,
    )

    created = await manager.create(
        project_id,
        topic="Oversized summary topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
        context_policy=AutoContextPolicy(mode="compact", unit="turns", interval=1),
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.summaries == []
    assert record.retired_discussion_count == 0
    assert record.compaction_attempts[0].outcome == "failed"
    assert "summary" in (record.compaction_attempts[0].warning or "")


@pytest.mark.asyncio
async def test_stop_during_a_compaction_terminates_cleanly(tmp_path: Path) -> None:
    # Stop claims the active key and cancels exactly as it does for a
    # discussion turn; a compaction holds no special state to unwind.
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Answer 0", "continue"),
            PlannedOutput("never completes", sleep=True),
            PlannedOutput("must not run"),
        ],
    )

    created = await manager.create(
        project_id,
        topic="Stop during compaction topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
        preparation_enabled=False,
        context_policy=AutoContextPolicy(mode="compact", unit="turns", interval=1),
    )
    await wait_for_discussion_turns(manager, project_id, created.id, 1)
    await wait_for_active_auto_key(manager, project_id, created.id)
    assert factory.created == 2
    await manager.stop(project_id, created.id)
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == "stopped"
    assert record.summaries == []
    assert record.retired_discussion_count == 0
    assert factory.created == 2


@pytest.mark.asyncio
async def test_a_run_interrupted_mid_compaction_resumes_where_it_was_parked(
    tmp_path: Path,
) -> None:
    # A compaction touches neither the discussion list nor the cursor, so the
    # reconstruction is unaffected by one and the trigger is simply re-evaluated.
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Answer 0", "continue"),
            PlannedOutput("Answer 1", "continue"),
            PlannedOutput("never completes", sleep=True),
            PlannedOutput("Summary after the restart"),
            PlannedOutput("Answer 2", "continue"),
            PlannedOutput("Answer 3", "continue"),
        ],
    )
    created = await manager.create(
        project_id,
        topic="Interrupted compaction topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
        preparation_enabled=False,
        context_policy=AutoContextPolicy(mode="compact", unit="turns", interval=2),
    )
    await wait_for_discussion_turns(manager, project_id, created.id, 2)
    await wait_for_active_auto_key(manager, project_id, created.id)
    await manager.stop(project_id, created.id)
    stopped = await wait_for_auto_terminal(manager, project_id, created.id)

    assert reconstruct_resume_cursor(stopped) == ResumeCursor("discussing", 2, 0)

    await manager.resume(
        project_id,
        created.id,
        max_cycles=2,
        turn_timeout_seconds=120,
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == "limit_reached"
    assert [item.outcome for item in record.compaction_attempts] == ["summarized"]
    assert record.retired_discussion_count == 2


@pytest.mark.asyncio
async def test_a_structural_skip_disables_the_policy_on_its_first_occurrence(
    tmp_path: Path,
) -> None:
    # `fixed` -- topic, preparations and summary framing -- cannot shrink for
    # the life of the run, so re-testing it every cycle is pure waste.
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("P" * 1_000),
            PlannedOutput("P" * 1_000),
            *[PlannedOutput(f"Answer {index}", "continue") for index in range(6)],
        ],
    )
    # Large preparations against a small prompt limit leave room for a
    # discussion entry but not for a summary worth paying for.
    manager.settings = replace(
        manager.settings,
        stateless_history_limit=2_800,
        auto_compact_output_limit=100_000,
        auto_compact_min_output=1_000,
    )

    created = await manager.create(
        project_id,
        topic="No headroom topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=3,
        preparation_enabled=True,
        context_policy=AutoContextPolicy(mode="compact", unit="turns", interval=1),
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == "limit_reached"
    # One attempt and one warning, no matter how many turns followed it.
    assert [item.outcome for item in record.compaction_attempts] == [
        "skipped_no_headroom"
    ]
    assert record.compaction_disabled_reason is not None
    assert "headroom" in record.compaction_disabled_reason
    assert record.summaries == []
    # Two preparations and six discussion turns; no compaction call at all.
    assert factory.created == 8


@pytest.mark.asyncio
async def test_the_writer_stops_at_its_cap_instead_of_growing_an_unloadable_record(
    tmp_path: Path,
) -> None:
    # The validator's bound sits above this one precisely so it is never
    # reached: a record that no longer loads is far worse than not compacting.
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput(f"Answer {index}", "continue") for index in range(4)],
    )
    created = await manager.create(
        project_id,
        topic="Attempt cap topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    await wait_for_auto_terminal(manager, project_id, created.id)
    record = store.load_auto_run(created.id)
    record.context_policy = AutoContextPolicy(
        mode="clear",
        unit="turns",
        interval=1,
    )
    record.compaction_attempts = [
        AutoCompactionAttempt(
            trigger_key=auto_trigger_key("turns", 1, index),
            unit="turns",
            cycle=1,
            discussion_len=index,
            attempted_at="2026-09-07T12:00:00Z",
            outcome="cleared",
        )
        for index in range(AUTO_MAX_COMPACTION_ATTEMPTS)
    ]
    store.save_auto_run(record)

    await manager.resume(
        project_id,
        created.id,
        max_cycles=2,
        turn_timeout_seconds=120,
    )
    resumed = await wait_for_auto_terminal(manager, project_id, created.id)

    assert len(resumed.compaction_attempts) == AUTO_MAX_COMPACTION_ATTEMPTS
    assert resumed.compaction_disabled_reason == "compaction attempt limit reached"
    assert resumed.retired_discussion_count == 0
    # Still loadable, which is the whole point of capping the writer.
    assert store.load_auto_run(created.id).status == resumed.status


@pytest.mark.asyncio
def _seed_baseline_round(
    store,
    session_id: str,
    number: int,
    *,
    text: str,
) -> None:
    config = store.load_session(session_id)
    rounds = store.rounds_dir(session_id)
    (rounds / f"round-{number:02d}.prompt.md").write_text(f"Prompt {number}")
    (rounds / f"round-{number:02d}.md").write_text(text)
    config.rounds.append(
        RoundRecord(
            n=number,
            status="complete",
            error=None,
            warnings=[],
            agent="fake",
            model="success",
            effort="low",
            started_at=f"2026-07-19T00:00:0{number}Z",
            finished_at=f"2026-07-19T00:00:0{number}Z",
            source=SourceDescriptor(type="user"),
        )
    )
    store.save_session(config)


def _seed_session_summary(store, session_id: str, text: str, *, source_round: int):
    config = store.load_session(session_id)
    context_dir = store.context_dir(session_id)
    context_dir.mkdir(mode=0o700, exist_ok=True)
    body = text.encode("utf-8")
    (context_dir / f"summary-{source_round:02d}.md").write_bytes(body)
    config.context_summary = ContextSummaryArtifact(
        path=f"context/summary-{source_round:02d}.md",
        sha256=sha256(body).hexdigest(),
        source_round=source_round,
        created_at=f"2026-07-19T00:00:0{source_round}Z",
        model="fake",
    )
    config.context_baseline_round = source_round
    store.save_session(config)


@pytest.mark.asyncio
async def test_auto_baseline_honours_each_session_clear_and_compact(
    tmp_path: Path,
) -> None:
    # Without this, one Auto run undoes both operations: cleared rounds
    # reappear in baseline.md and a compacted session contributes the very
    # rounds its summary replaced.
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Done", "agree"), PlannedOutput("Second", "continue")],
    )
    compacted, cleared = session_ids
    _seed_baseline_round(store, compacted, 1, text="Retired answer")
    _seed_baseline_round(store, compacted, 2, text="Surviving answer")
    _seed_session_summary(store, compacted, "Summary of round 1", source_round=1)
    _seed_baseline_round(store, cleared, 1, text="Forgotten answer")
    config = store.load_session(cleared)
    config.context_baseline_round = 1
    store.save_session(config)

    created = await manager.create(
        project_id,
        topic="Baseline topic",
        participant_ids=session_ids,
        agreement_policy="first_agree",
        max_cycles=1,
    )
    baseline = store.load_auto_artifact(
        created.id,
        created.baseline,
        manager.settings.stateless_history_limit,
    )
    # Drained before asserting: a failed assertion must not leave a run driving.
    await wait_for_auto_terminal(manager, project_id, created.id)

    assert b"Retired answer" not in baseline
    assert b"Forgotten answer" not in baseline
    assert b"Surviving answer" in baseline
    assert baseline.count(b"Summary of round 1") == 1
    assert b"Summarized through round: 1" in baseline
    # The summary is a verified entry like any other, so the per-entry digest
    # check in the discussion prompt covers it for free.
    entry = next(
        item for item in created.baseline_entries if item.round_n == 1
    )
    contents = baseline[entry.offset : entry.offset + entry.length]
    assert sha256(contents).hexdigest() == entry.sha256


@pytest.mark.asyncio
async def test_auto_creation_fails_when_summaries_alone_exceed_the_budget(
    tmp_path: Path,
) -> None:
    # Creation is interactive, so refusing is safe; silently starting a run on
    # misrepresented history is not.
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Done", "agree")],
    )
    manager.settings = replace(manager.settings, stateless_history_limit=200)
    for session_id in session_ids:
        _seed_session_summary(store, session_id, "S" * 150, source_round=1)

    try:
        with pytest.raises(StorageError, match="summaries"):
            await manager.create(
                project_id,
                topic="Baseline topic",
                participant_ids=session_ids,
                agreement_policy="first_agree",
                max_cycles=1,
            )
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_auto_manager_creation_snapshots_bounded_verified_baseline(
    tmp_path: Path,
) -> None:
    outputs = [
        PlannedOutput("Preparation A"),
        PlannedOutput("Preparation B"),
        PlannedOutput("Done", "agree"),
        PlannedOutput("Second participant", "continue"),
    ]
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        outputs,
    )
    for index, session_id in enumerate(reversed(session_ids), start=1):
        config = store.load_session(session_id)
        rounds = store.rounds_dir(session_id)
        (rounds / "round-01.prompt.md").write_text(f"Prompt {index}")
        (rounds / "round-01.md").write_text(f"Answer {index}")
        config.rounds.append(
            RoundRecord(
                n=1,
                status="complete",
                error=None,
                warnings=[],
                agent="fake",
                model="success",
                effort="low",
                started_at=f"2026-07-19T00:00:0{index}Z",
                finished_at=f"2026-07-19T00:00:0{index}Z",
                source=SourceDescriptor(type="user"),
            )
        )
        store.save_session(config)
    hidden = store.load_session(session_ids[0])
    hidden_rounds = store.rounds_dir(session_ids[0])
    (hidden_rounds / "round-02.prompt.md").write_text("Private prompt")
    (hidden_rounds / "round-02.md").write_text("Private preparation")
    hidden.rounds.append(
        RoundRecord(
            n=2,
            status="complete",
            error=None,
            warnings=[],
            agent="fake",
            model="success",
            effort="low",
            started_at="2026-07-19T00:00:03Z",
            finished_at="2026-07-19T00:00:03Z",
            source=SourceDescriptor(type="auto"),
            auto=AutoRoundDescriptor(
                auto_id="e" * 32,
                phase="preparation",
                cycle=None,
                position=0,
                context_file="inputs/round-02/auto-context.md",
                context_sha256="f" * 64,
            ),
        )
    )
    store.save_session(hidden)

    created = await manager.create(
        project_id,
        topic="Baseline topic",
        participant_ids=session_ids,
        agreement_policy="first_agree",
        max_cycles=1,
    )
    baseline = store.load_auto_artifact(
        created.id,
        created.baseline,
        manager.settings.stateless_history_limit,
    )

    assert len(created.baseline_entries) == 2
    assert b"Private preparation" not in baseline
    assert [entry.started_at for entry in created.baseline_entries] == sorted(
        entry.started_at for entry in created.baseline_entries
    )
    for entry in created.baseline_entries:
        contents = baseline[entry.offset : entry.offset + entry.length]
        assert sha256(contents).hexdigest() == entry.sha256
        assert f"Session: {entry.session_id}".encode() in contents
    await wait_for_auto_terminal(manager, project_id, created.id)
    assert all(b"Answer" not in factory.calls[index]["material"] for index in (0, 1))
    assert b"Answer 1" in factory.calls[2]["material"]
    assert b"Answer 2" in factory.calls[2]["material"]


@pytest.mark.asyncio
async def test_auto_manager_artifact_failure_is_terminal_without_provider_call(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("unused"), PlannedOutput("unused")],
    )
    created = await manager.create(
        project_id,
        topic="Artifact topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
    )
    (store.auto_run_dir(created.id) / "topic.md").write_text("tampered")

    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "error"
    assert factory.created == 0
    assert store.active_auto_run_id() is None


@pytest.mark.asyncio
async def test_deleted_writable_root_makes_auto_terminal_without_provider_call(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("unused")],
    )
    writable = store.project_path / "shared"
    writable.mkdir()
    config = store.load_session(session_ids[0])
    config.writable_roots = store.validate_session_writable_roots(["shared"])
    store.save_session(config)
    writable.rmdir()

    created = await manager.create(
        project_id,
        topic="Stale writable root",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "error"
    assert "shared" in (terminal.terminal_reason or "")
    assert factory.created == 0


@pytest.mark.asyncio
async def test_auto_manager_reservation_failure_persists_error_without_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("unused")],
    )

    def fail_reservation(_store: ProjectStore, _auto_id: str) -> None:
        raise StorageError("reservation write failed")

    monkeypatch.setattr(ProjectStore, "publish_auto_reservation", fail_reservation)

    with pytest.raises(StorageError, match="reservation write"):
        await manager.create(
            project_id,
            topic="Reservation topic",
            participant_ids=session_ids,
            agreement_policy="all_agree",
            max_cycles=1,
        )

    records = store.list_auto_runs()
    assert len(records) == 1 and records[0].status == "error"
    assert factory.created == 0


@pytest.mark.asyncio
async def test_auto_manager_create_defaults_turn_timeout_to_run_timeout(
    tmp_path: Path,
) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Alpha", "agree"), PlannedOutput("Beta", "agree")],
    )

    created = await manager.create(
        project_id,
        topic="Default timeout topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert created.future_turn_timeout_seconds == manager.settings.run_timeout
    assert terminal.future_turn_timeout_seconds == manager.settings.run_timeout
    assert (
        store.load_auto_run(created.id).future_turn_timeout_seconds
        == manager.settings.run_timeout
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [30, 90, 14_400])
async def test_auto_manager_create_round_trips_turn_timeout_seconds(
    tmp_path: Path,
    seconds: int,
) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Alpha", "agree"), PlannedOutput("Beta", "agree")],
    )

    created = await manager.create(
        project_id,
        topic="Turn timeout topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
        turn_timeout_seconds=seconds,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert created.future_turn_timeout_seconds == seconds
    assert terminal.status == "converged"
    # Preserved exactly through every turn and across a reload — never floored
    # through minutes.
    assert terminal.future_turn_timeout_seconds == seconds
    assert store.load_auto_run(created.id).future_turn_timeout_seconds == seconds


@pytest.mark.asyncio
async def test_auto_manager_create_rejects_over_cap_turn_timeout(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("unused")],
    )

    with pytest.raises(StorageError, match="turn time limit"):
        await manager.create(
            project_id,
            topic="Over cap topic",
            participant_ids=session_ids,
            agreement_policy="all_agree",
            max_cycles=1,
            turn_timeout_seconds=manager.settings.max_run_timeout + 1,
        )

    assert store.list_auto_runs() == []
    assert factory.created == 0


@pytest.mark.asyncio
async def test_auto_manager_oversized_output_stops_without_advancing(
    tmp_path: Path,
) -> None:
    outputs = [
        PlannedOutput("Preparation A"),
        PlannedOutput("Preparation B"),
        PlannedOutput("x" * 100, "continue"),
        PlannedOutput("must not run", "agree"),
    ]
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        outputs,
        captured_output_limit=64,
    )
    created = await manager.create(
        project_id,
        topic="Output bound topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
    )

    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "error"
    assert terminal.discussion == []
    assert factory.created == 3


@pytest.mark.asyncio
async def test_auto_manager_rejects_oversized_newest_baseline_before_creation(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("must not run")],
        stateless_history_limit=128,
    )
    config = store.load_session(session_ids[0])
    config.rounds.append(
        RoundRecord(
            n=1,
            status="complete",
            error=None,
            warnings=[],
            agent=config.agent,
            model=config.model,
            effort=config.effort,
            started_at="2026-07-19T00:00:00Z",
            finished_at="2026-07-19T00:00:01Z",
            source=SourceDescriptor(type="user"),
        )
    )
    store.save_session(config)
    rounds = store.rounds_dir(config.id)
    (rounds / "round-01.prompt.md").write_text("Prompt", encoding="utf-8")
    (rounds / "round-01.md").write_text("x" * 256, encoding="utf-8")

    with pytest.raises(StorageError, match="exceeds"):
        await manager.create(
            project_id,
            topic="Baseline bound",
            participant_ids=session_ids,
            agreement_policy="all_agree",
            max_cycles=1,
        )

    assert factory.created == 0
    assert store.list_auto_runs() == []


@pytest.mark.asyncio
async def test_auto_manager_stops_before_discussion_when_preparations_exceed_context(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("a" * 220), PlannedOutput("b" * 220)],
        stateless_history_limit=512,
    )
    created = await manager.create(
        project_id,
        topic="Mandatory preparation bound",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
    )

    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "error"
    assert "mandatory Auto discussion material" in (terminal.terminal_reason or "")
    assert factory.created == 2


@pytest.mark.asyncio
async def test_auto_manager_stops_before_next_turn_when_newest_discussion_is_too_large(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("A"),
            PlannedOutput("B"),
            PlannedOutput("x" * 400, "continue"),
            PlannedOutput("must not run", "agree"),
        ],
        stateless_history_limit=650,
    )
    created = await manager.create(
        project_id,
        topic="Newest discussion bound",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
    )

    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "error"
    assert "newest Auto discussion entry" in (terminal.terminal_reason or "")
    assert len(terminal.discussion) == 1
    assert factory.created == 3


def test_auto_context_rejects_negative_baseline_ranges_even_with_matching_digest(
    tmp_path: Path,
) -> None:
    manager, _, _, session_ids, store = auto_manager_fixture(tmp_path, [])
    record = seed_durable_auto(
        store,
        auto_id="9" * 32,
        status="preparing",
        publish=False,
    )
    baseline = b"0123456789"
    (store.auto_run_dir(record.id) / "baseline.md").write_bytes(baseline)
    record.baseline = AutoArtifact(
        "baseline.md",
        sha256(baseline).hexdigest(),
    )
    forged = baseline[-5:-2]
    record.baseline_entries = [
        AutoBaselineEntry(
            session_id=session_ids[0],
            round_n=1,
            started_at="2026-07-19T00:00:00Z",
            offset=-5,
            length=3,
            sha256=sha256(forged).hexdigest(),
        )
    ]
    store.save_auto_run(record)

    with pytest.raises(OwnershipError, match="range"):
        manager.context.discussion(store, record)


@pytest.mark.asyncio
async def test_auto_manager_preparation_storage_failure_does_not_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outputs = [PlannedOutput("Preparation A"), PlannedOutput("must not run")]
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(tmp_path, outputs)

    def fail_copy(*_args, **_kwargs) -> str:
        raise StorageError("preparation copy failed")

    monkeypatch.setattr(ProjectStore, "copy_auto_preparation", fail_copy)
    created = await manager.create(
        project_id,
        topic="Storage failure topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
    )

    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "error"
    assert terminal.preparations == []
    assert factory.created == 1


@pytest.mark.asyncio
async def test_auto_manager_status_replay_and_reads_never_start_more_calls(
    tmp_path: Path,
) -> None:
    outputs = [
        PlannedOutput("Preparation A"),
        PlannedOutput("Preparation B"),
        PlannedOutput("Done", "agree"),
        PlannedOutput("Second participant", "continue"),
    ]
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(tmp_path, outputs)
    created = await manager.create(
        project_id,
        topic="Status topic",
        participant_ids=session_ids,
        agreement_policy="first_agree",
        max_cycles=1,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)
    calls_before_reads = factory.created

    assert manager.get(project_id, created.id).status == "converged"
    assert manager.latest(project_id).id == created.id
    late = [event async for event in manager.subscribe(project_id, created.id)]
    reset = [
        event
        async for event in manager.subscribe(
            project_id,
            created.id,
            last_event_id=999_999,
        )
    ]
    manager._events.clear()
    recovered = [
        event
        async for event in manager.subscribe(
            project_id,
            created.id,
            last_event_id=1,
        )
    ]

    assert [(event.kind, event.status) for event in late] == [
        ("status", terminal.status)
    ]
    assert [event.kind for event in reset] == ["reset", "status"]
    assert [event.kind for event in recovered] == ["reset", "status"]
    assert all(
        event.auto_id == created.id for event in [*late, *reset, *recovered]
    )
    assert factory.created == calls_before_reads


def test_auto_manager_lifecycle_is_wired_and_reconciles_restart(tmp_path: Path) -> None:
    settings = Settings(home=tmp_path / "home", run_timeout=2)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    registry = RegistryStore(settings.home)
    project = registry.register("Restart", project_dir)
    store = ProjectStore(project)
    participants: list[AutoParticipant] = []
    for index in range(2):
        session_id = f"{index + 1:032x}"
        config = SessionConfig(
            id=session_id,
            name=f"Agent {index + 1}",
            agent="fake",
            model="success",
            effort="low",
            role_instructions="Test",
            cli_session_id=None,
            status="idle",
            created_at="2026-07-19T00:00:00Z",
            rounds=[],
        )
        store.create_session(config)
        participants.append(
            AutoParticipant(
                session_id,
                config.name,
                config.agent,
                config.model,
                config.effort,
            )
        )
    topic = b"Restart topic"
    baseline = b""
    record = AutoRunRecord(
        id="f" * 32,
        project_id=project.id,
        number=None,
        status="preparing",
        agreement_policy="all_agree",
        preparation_enabled=True,
        max_cycles=1,
        current_cycle=0,
        next_participant=0,
        participants=participants,
        topic=AutoArtifact("topic.md", sha256(topic).hexdigest()),
        baseline=AutoArtifact("baseline.md", sha256(baseline).hexdigest()),
        baseline_entries=[],
        preparations=[],
        discussion=[],
        active_key=None,
        future_turn_timeout_seconds=2,
        active_timeout=None,
        stop_requested=False,
        created_at="2026-07-19T00:00:00Z",
        started_at="2026-07-19T00:00:00Z",
        finished_at=None,
        terminal_reason=None,
    )
    record.number = store.reserve_auto_run_number()
    store.create_auto_run(record, topic=topic, baseline=baseline)
    store.publish_auto_reservation(record.id)
    app = create_app(
        settings_override=settings,
        adapter_factory_override=RecordingAutoFactory([]),
    )

    with TestClient(app, base_url="http://localhost"):
        assert isinstance(app.state.auto_manager, AutoManager)
        reconciled = ProjectStore(project).load_auto_run(record.id)
        assert reconciled.status == "interrupted"
        assert ProjectStore(project).active_auto_run_id() is None


@pytest.mark.asyncio
async def test_auto_restart_interrupts_orphan_and_clears_terminal_pointer(
    tmp_path: Path,
) -> None:
    manager, _, project_id, _, store = auto_manager_fixture(tmp_path, [])
    orphan = seed_durable_auto(
        store,
        auto_id="d" * 32,
        status="discussing",
        publish=False,
    )

    await manager.reconcile_project(project_id)

    interrupted = store.load_auto_run(orphan.id)
    assert interrupted.status == "interrupted"
    assert interrupted.terminal_reason == "interrupted by restart"
    assert store.active_auto_run_id() is None

    terminal = seed_durable_auto(
        store,
        auto_id="e" * 32,
        status="stopped",
        publish=True,
    )
    await manager.reconcile_project(project_id)

    assert store.load_auto_run(terminal.id).status == "stopped"
    assert store.active_auto_run_id() is None


@pytest.mark.asyncio
async def test_auto_restart_copies_active_timeout_journal_to_interrupted_round(
    tmp_path: Path,
) -> None:
    manager, _, project_id, session_ids, store = auto_manager_fixture(tmp_path, [])
    auto = seed_durable_auto(
        store,
        auto_id="b" * 32,
        status="preparing",
        publish=True,
    )
    key = RunKey(project_id, session_ids[0], 1)
    timeout = TimeoutRecord(
        initial_seconds=2,
        effective_seconds=62,
        hard_cap_seconds=14_400,
        deadline_at="2026-07-19T00:01:02Z",
        version=1,
        extensions=[],
    )
    config = store.load_session(key.session_id)
    config.status = "running"
    config.rounds.append(
        RoundRecord(
            n=1,
            status="running",
            error=None,
            warnings=[],
            agent=config.agent,
            model=config.model,
            effort=config.effort,
            started_at="2026-07-19T00:00:00Z",
            finished_at=None,
            source=SourceDescriptor(type="auto"),
            auto=AutoRoundDescriptor(
                auto_id=auto.id,
                phase="preparation",
                cycle=None,
                position=0,
                context_file="inputs/round-01/auto-context.md",
                context_sha256="1" * 64,
                verdict=None,
            ),
            timeout=TimeoutRecord(
                initial_seconds=2,
                effective_seconds=2,
                hard_cap_seconds=14_400,
                deadline_at="2026-07-19T00:00:02Z",
            ),
        )
    )
    store.save_session(config)
    auto.active_key = key
    auto.active_timeout = timeout
    store.save_auto_run(auto)

    store.reconcile_session(key.session_id)
    await manager.reconcile_project(project_id)

    recovered = store.load_session(key.session_id).rounds[0]
    assert recovered.status == "error"
    assert recovered.timeout == timeout
    assert store.load_auto_run(auto.id).status == "interrupted"


@pytest.mark.asyncio
@pytest.mark.parametrize("broken_target", ["missing", "invalid"])
async def test_auto_restart_leaves_missing_or_invalid_pointer_reserved(
    tmp_path: Path,
    broken_target: str,
) -> None:
    manager, _, project_id, _, store = auto_manager_fixture(tmp_path, [])
    auto_id = "c" * 32
    if broken_target == "missing":
        manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
        manifest["active_auto_run_id"] = auto_id
        atomic_write_json(store.manifest_path, manifest)
    else:
        seed_durable_auto(
            store,
            auto_id=auto_id,
            status="preparing",
            publish=True,
        )
        (store.auto_run_dir(auto_id) / "config.json").write_text(
            "{invalid",
            encoding="utf-8",
        )

    await manager.reconcile_project(project_id)

    assert store.active_auto_run_id() == auto_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope,expected_future",
    [("current", 2), ("current_and_future_auto", 62)],
)
async def test_auto_future_timeout_scope_is_atomic_and_later_turn_starts_fresh(
    tmp_path: Path,
    scope: str,
    expected_future: int,
) -> None:
    outputs = [
        PlannedOutput("Preparation A", delay=0.25),
        PlannedOutput("Preparation B", delay=0.25),
        PlannedOutput("unused", "continue"),
    ]
    manager, _, project_id, session_ids, _ = auto_manager_fixture(tmp_path, outputs)
    created = await manager.create(
        project_id,
        topic="Timeout topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
    )
    first_key = await wait_for_active_auto_key(manager, project_id, created.id)
    before = manager.runner.timeout_snapshot(first_key)

    extension = await manager.runner.extend_timeout(
        first_key,
        1,
        scope,
        before.version,
    )

    assert extension.auto_id == created.id
    updated = manager.get(project_id, created.id)
    assert updated.active_timeout is not None
    assert updated.active_timeout.effective_seconds == 62
    assert updated.future_turn_timeout_seconds == expected_future

    second_key = await wait_for_active_auto_key(
        manager,
        project_id,
        created.id,
        excluded_session=first_key.session_id,
    )
    second_timeout = manager.runner.timeout_snapshot(second_key)
    assert second_timeout.initial_seconds == expected_future
    assert second_timeout.effective_seconds == expected_future
    assert second_timeout.version == 0
    await manager.stop(project_id, created.id)


@pytest.mark.asyncio
async def test_auto_stop_claim_prevents_later_turn_during_timeout_race(
    tmp_path: Path,
) -> None:
    outputs = [
        PlannedOutput("never completes", sleep=True),
        PlannedOutput("must not run"),
    ]
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        outputs,
    )
    created = await manager.create(
        project_id,
        topic="Stop topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
    )
    key = await wait_for_active_auto_key(manager, project_id, created.id)
    timeout = manager.runner.timeout_snapshot(key)

    stop_result, timeout_result = await asyncio.gather(
        manager.stop(project_id, created.id),
        manager.runner.extend_timeout(key, 1, "current", timeout.version),
        return_exceptions=True,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert not isinstance(stop_result, BaseException)
    assert terminal.status == "stopped"
    assert terminal.stop_requested is True
    assert factory.created == 1
    round_record = store.load_session(key.session_id).rounds[-1]
    assert round_record.status == "cancelled"
    assert timeout_result is not None


@pytest.mark.asyncio
async def test_stop_after_turn_keeps_the_in_flight_turn_then_stops(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha", delay=0.2),
            PlannedOutput("must not run"),
        ],
    )
    created = await manager.create(
        project_id,
        topic="Graceful stop topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
        preparation_enabled=False,
    )
    key = await wait_for_active_auto_key(manager, project_id, created.id)

    pending = await manager.request_stop_after_turn(project_id, created.id)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert pending.stop_after_turn is True
    assert pending.status == "discussing"
    assert pending.stop_requested is False
    assert terminal.status == "stopped"
    assert terminal.terminal_reason == "stopped after the current turn by user"
    # The point of the graceful stop: the turn that was already running is kept.
    assert len(terminal.discussion) == 1
    assert store.load_session(key.session_id).rounds[-1].status == "complete"
    assert factory.created == 1


@pytest.mark.asyncio
async def test_withdrawing_stop_after_turn_lets_auto_reach_its_own_terminal(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha", delay=0.2),
            PlannedOutput("Beta", "agree"),
            PlannedOutput("Alpha again", "agree"),
        ],
    )
    created = await manager.create(
        project_id,
        topic="Withdrawn stop topic",
        participant_ids=session_ids,
        agreement_policy="first_agree",
        max_cycles=2,
        preparation_enabled=False,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)

    await manager.request_stop_after_turn(project_id, created.id)
    withdrawn = await manager.withdraw_stop_after_turn(project_id, created.id)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert withdrawn.stop_after_turn is False
    assert terminal.status == "converged"
    assert factory.created > 1


@pytest.mark.asyncio
async def test_withdrawing_after_the_run_already_stopped_is_not_an_error(
    tmp_path: Path,
) -> None:
    manager, _, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Alpha")],
    )
    created = await manager.create(
        project_id,
        topic="Late withdrawal topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)
    await manager.request_stop_after_turn(project_id, created.id)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    late = await manager.withdraw_stop_after_turn(project_id, created.id)

    assert terminal.status == "stopped"
    assert late.status == "stopped"
    assert late.terminal_reason == "stopped after the current turn by user"


@pytest.mark.asyncio
async def test_stop_now_escalates_a_pending_stop_after_turn(tmp_path: Path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("never completes", sleep=True),
            PlannedOutput("must not run"),
        ],
    )
    created = await manager.create(
        project_id,
        topic="Escalation topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
        preparation_enabled=False,
    )
    key = await wait_for_active_auto_key(manager, project_id, created.id)

    await manager.request_stop_after_turn(project_id, created.id)
    await manager.stop(project_id, created.id)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "stopped"
    assert terminal.stop_requested is True
    assert terminal.terminal_reason == "stopped by user"
    assert terminal.discussion == []
    assert store.load_session(key.session_id).rounds[-1].status == "cancelled"
    assert factory.created == 1


@pytest.mark.asyncio
async def test_withdrawing_is_refused_once_stop_now_has_been_claimed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("never completes", sleep=True),
            PlannedOutput("must not run"),
        ],
    )
    created = await manager.create(
        project_id,
        topic="Refused withdrawal topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
        preparation_enabled=False,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)
    # Hold Stop open between claiming the cancel and killing the provider: the
    # only window where the run is still active and stop_requested is set.
    claimed = asyncio.Event()
    release = asyncio.Event()
    original_finish = manager.runner.finish_auto_cancel

    async def blocked_finish(key):
        claimed.set()
        await release.wait()
        return await original_finish(key)

    monkeypatch.setattr(manager.runner, "finish_auto_cancel", blocked_finish)
    stopping = asyncio.create_task(manager.stop(project_id, created.id))
    await asyncio.wait_for(claimed.wait(), timeout=5)

    with pytest.raises(ConflictError, match="already stopping"):
        await manager.withdraw_stop_after_turn(project_id, created.id)

    release.set()
    await stopping
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)
    assert terminal.status == "stopped"
    assert terminal.terminal_reason == "stopped by user"


@pytest.mark.asyncio
async def test_resume_clears_a_consumed_stop_after_turn_request(
    tmp_path: Path,
) -> None:
    manager, _, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha", "continue", delay=0.2),
            PlannedOutput("Beta", "agree"),
            PlannedOutput("Alpha again", "agree"),
        ],
    )
    created = await manager.create(
        project_id,
        topic="Resume after graceful stop",
        participant_ids=session_ids,
        agreement_policy="first_agree",
        max_cycles=2,
        preparation_enabled=False,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)
    await manager.request_stop_after_turn(project_id, created.id)
    stopped = await wait_for_auto_terminal(manager, project_id, created.id)

    resumed = await manager.resume(
        project_id,
        created.id,
        max_cycles=1,
        turn_timeout_seconds=120,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert stopped.stop_after_turn is True
    assert resumed.stop_after_turn is False
    # A stale flag would stop the resumed run at its very first guard.
    assert terminal.status == "converged"
    assert len(terminal.discussion) > len(stopped.discussion)


@pytest.mark.asyncio
async def test_auto_retries_a_transient_discussion_failure_then_succeeds(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("attempt 1", failure_mode="transient"),
            PlannedOutput("attempt 2", failure_mode="transient"),
            PlannedOutput("Alpha", "agree"),
            PlannedOutput("Beta", "agree"),
        ],
    )
    manager.settings = replace(
        manager.settings,
        auto_turn_retries=2,
        auto_retry_backoff_seconds=1,
    )
    manager._backoff_before_retry = _no_backoff

    created = await manager.create(
        project_id,
        topic="Retry topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    # Two failures, then a success: three attempts for the first speaker.
    assert terminal.status == "converged"
    assert factory.created == 4
    rounds = store.load_session(session_ids[0]).rounds
    # Each attempt is a fresh round, so the failed ones stay visible.
    assert [r.status for r in rounds] == ["error", "error", "complete"]
    assert all(r.error_category == "retryable_transport" for r in rounds[:2])


@pytest.mark.asyncio
async def test_auto_goes_terminal_after_exhausting_retries(tmp_path: Path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput(f"attempt {n}", failure_mode="transient") for n in range(3)],
    )
    manager.settings = replace(
        manager.settings,
        auto_turn_retries=2,
        auto_retry_backoff_seconds=1,
    )
    manager._backoff_before_retry = _no_backoff

    created = await manager.create(
        project_id,
        topic="Exhaust topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "error"
    assert "discussion provider failed" in (terminal.terminal_reason or "")
    assert factory.created == 3
    # The cursor stays parked on the failed participant, so Continue Auto
    # re-runs it rather than skipping it.
    assert reconstruct_resume_cursor(terminal) == ResumeCursor("discussing", 1, 0)


@pytest.mark.asyncio
async def test_auto_disables_retry_when_configured_to_zero(tmp_path: Path) -> None:
    manager, factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("only attempt", failure_mode="transient")],
    )
    manager.settings = replace(manager.settings, auto_turn_retries=0)
    manager._backoff_before_retry = _no_backoff

    created = await manager.create(
        project_id,
        topic="No retry topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "error"
    assert factory.created == 1


@pytest.mark.asyncio
async def test_auto_quota_failure_pauses_to_resumable_stopped_without_retry(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("quota", failure_mode="quota-stderr"),
            PlannedOutput("must not run"),
        ],
    )
    manager.settings = replace(manager.settings, auto_turn_retries=2)
    manager._backoff_before_retry = _no_backoff

    created = await manager.create(
        project_id,
        topic="Quota topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    # A 429 proves the call cannot succeed, so it must pause rather than retry.
    assert terminal.status == "stopped"
    assert "quota" in (terminal.terminal_reason or "")
    assert factory.created == 1
    assert reconstruct_resume_cursor(terminal) == ResumeCursor("discussing", 1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation_enabled", [False, True])
async def test_auto_pauses_on_known_low_quota_before_dispatching_a_turn(
    tmp_path: Path,
    preparation_enabled: bool,
) -> None:
    manager, factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("must not run"), PlannedOutput("must not run either")],
    )
    now = datetime.now(timezone.utc)
    manager.runner.usage.record(
        RateLimitObservation(
            provider="fake",
            account_key="default",
            window="five_hour",
            used_percent=94.0,
            status="unknown",
            resets_at=now + timedelta(hours=1),
            observed_at=now,
            source="codex_rollout_token_count",
        )
    )

    created = await manager.create(
        project_id,
        topic="Pause before spending quota",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=preparation_enabled,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "stopped"
    assert terminal.quota_pause is not None
    assert terminal.quota_pause.observation.remaining_percent == 6.0
    assert factory.created == 0


@pytest.mark.asyncio
async def test_quota_crossing_during_a_turn_pauses_before_the_following_turn(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("first finishes", delay=0.1), PlannedOutput("must not run")],
    )
    created = await manager.create(
        project_id,
        topic="Finish only the running turn",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    for _ in range(100):
        if factory.created == 1:
            break
        await asyncio.sleep(0.005)
    now = datetime.now(timezone.utc)
    manager.runner.usage.record(
        RateLimitObservation(
            provider="fake",
            account_key="default",
            window="five_hour",
            used_percent=94.0,
            status="unknown",
            resets_at=now + timedelta(hours=1),
            observed_at=now,
            source="codex_rollout_token_count",
        )
    )

    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "stopped"
    assert len(terminal.discussion) == 1
    assert factory.created == 1


@pytest.mark.asyncio
async def test_first_codex_auto_dispatch_hydrates_quota_before_starting(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("must not run"), PlannedOutput("must not run either")],
    )
    for session_id in session_ids:
        config = store.load_session(session_id)
        config.agent = "codex"
        store.save_session(config)
    rollout_dir = manager.settings.codex_home / "sessions" / "2026" / "09" / "07"
    rollout_dir.mkdir(parents=True)
    reset = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp())
    (rollout_dir / "rollout-2026-09-07T10-02-47-cold-start-thread.jsonl").write_text(
        json.dumps(
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {
                            "used_percent": 94.0,
                            "window_minutes": 300,
                            "resets_at": reset,
                        }
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    created = await manager.create(
        project_id,
        topic="Hydrate before dispatch",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "stopped"
    assert terminal.quota_pause is not None
    assert terminal.quota_pause.observation.provider == "codex"
    assert factory.created == 0


@pytest.mark.asyncio
async def test_continuing_a_quota_pause_grants_the_exact_window_override(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Alpha", "continue"), PlannedOutput("Beta", "continue")],
    )
    now = datetime.now(timezone.utc)
    reset = now + timedelta(hours=1)
    manager.runner.usage.record(
        RateLimitObservation(
            provider="fake",
            account_key="default",
            window="five_hour",
            used_percent=94.0,
            status="unknown",
            resets_at=reset,
            observed_at=now,
            source="codex_rollout_token_count",
        )
    )
    created = await manager.create(
        project_id,
        topic="Continue despite low quota",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    paused = await wait_for_auto_terminal(manager, project_id, created.id)
    assert paused.quota_pause is not None
    manager.runner.usage.record(
        RateLimitObservation(
            provider="fake",
            account_key="default",
            window="five_hour",
            used_percent=97.0,
            status="unknown",
            resets_at=reset,
            observed_at=now + timedelta(seconds=1),
            source="codex_rollout_token_count",
        )
    )

    resumed = await manager.resume(
        project_id,
        created.id,
        max_cycles=1,
        turn_timeout_seconds=120,
    )
    override = resumed.quota_override
    finished = await wait_for_auto_terminal(manager, project_id, created.id)

    assert override is not None
    assert (override.provider, override.account_key, override.window) == (
        "fake",
        "default",
        "five_hour",
    )
    assert override.resets_at == reset
    assert override.used_percent_at_grant == 94.0
    assert override.granted_from_status == "unknown"
    assert resumed.quota_pause == paused.quota_pause
    assert finished.status == "limit_reached"
    assert finished.quota_pause is None
    assert factory.created == 2
    assert store.load_auto_run(created.id).quota_override == override

    resumed_nonquota = await manager.resume(
        project_id,
        created.id,
        max_cycles=2,
        turn_timeout_seconds=120,
    )
    repaused = await wait_for_auto_terminal(manager, project_id, created.id)

    assert resumed_nonquota.quota_override is None
    assert repaused.status == "stopped"
    assert repaused.quota_pause is not None
    assert factory.created == 2
    assert repaused.resumptions[0].quota_override == override
    assert repaused.resumptions[1].quota_override is None


@pytest.mark.asyncio
async def test_five_hour_override_never_suppresses_a_weekly_pause(
    tmp_path: Path,
) -> None:
    manager, _factory, _project_id, _session_ids, _store = auto_manager_fixture(
        tmp_path,
        [],
    )
    now = datetime.now(timezone.utc)
    reset = now + timedelta(hours=1)
    manager.runner.usage.record(
        RateLimitObservation(
            provider="fake",
            account_key="default",
            window="five_hour",
            used_percent=94.0,
            status="unknown",
            resets_at=reset,
            observed_at=now,
            source="codex_rollout_token_count",
        )
    )
    manager.runner.usage.record(
        RateLimitObservation(
            provider="fake",
            account_key="default",
            window="seven_day",
            used_percent=98.0,
            status="unknown",
            resets_at=reset + timedelta(days=6),
            observed_at=now,
            source="codex_rollout_token_count",
        )
    )
    override = AutoQuotaOverride(
        provider="fake",
        account_key="default",
        window="five_hour",
        resets_at=reset,
        used_percent_at_grant=94.0,
        granted_at=now,
        granted_from_status="unknown",
    )

    pause = await manager.runner.quota_pause_observation("fake", override)

    assert pause is not None
    assert pause.window == "seven_day"


@pytest.mark.asyncio
async def test_provider_quota_error_clears_an_existing_user_override(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("quota", failure_mode="quota-stderr")],
    )
    now = datetime.now(timezone.utc)
    manager.runner.usage.record(
        RateLimitObservation(
            provider="fake",
            account_key="default",
            window="five_hour",
            used_percent=94.0,
            status="unknown",
            resets_at=now + timedelta(hours=1),
            observed_at=now,
            source="codex_rollout_token_count",
        )
    )
    created = await manager.create(
        project_id,
        topic="Provider rejects despite override",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    await wait_for_auto_terminal(manager, project_id, created.id)

    await manager.resume(
        project_id,
        created.id,
        max_cycles=1,
        turn_timeout_seconds=120,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "stopped"
    assert terminal.quota_override is None
    assert terminal.quota_pause is None
    assert factory.created == 1


@pytest.mark.asyncio
async def test_auto_retry_clears_active_state_between_attempts(
    tmp_path: Path,
) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("attempt 1", failure_mode="transient"),
            PlannedOutput("Alpha", "agree"),
            PlannedOutput("Beta", "agree"),
        ],
    )
    manager.settings = replace(manager.settings, auto_turn_retries=1)
    seen: list[object] = []

    async def record_state(attempt: int) -> None:
        seen.append(store.load_auto_run(created.id).active_key)

    manager._backoff_before_retry = record_state

    created = await manager.create(
        project_id,
        topic="Active state topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    # start_auto_locked rejects a new turn while active_key is set, so it must
    # be cleared and persisted before the next attempt.
    assert terminal.status == "converged"
    assert seen == [None]


async def _no_backoff(attempt: int) -> None:
    return None


async def _stopped_auto(tmp_path: Path, *, extra_outputs: list[PlannedOutput] | None = None):
    """Drive a run to a real `stopped` state, parked mid-discussion."""

    outputs = [
        PlannedOutput("Alpha one", "continue"),
        PlannedOutput("Beta one", "continue"),
        *(extra_outputs or []),
    ]
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        outputs,
    )
    created = await manager.create(
        project_id,
        topic="Resume topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)
    assert terminal.status == "limit_reached"
    return manager, factory, project_id, session_ids, store, created


@pytest.mark.asyncio
async def test_auto_resume_continues_cycle_instead_of_restarting(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, _ids, store, created = await _stopped_auto(
        tmp_path,
        extra_outputs=[
            PlannedOutput("Alpha two", "agree"),
            PlannedOutput("Beta two", "agree"),
        ],
    )

    resumed = await manager.resume(
        project_id,
        created.id,
        max_cycles=2,
        turn_timeout_seconds=120,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    # limit_reached is only reachable on the last participant, so the cursor
    # rolls to the next cycle rather than restarting at cycle 1.
    assert resumed.status == "discussing"
    assert resumed.current_cycle == 2
    assert resumed.next_participant == 0
    assert terminal.status == "converged"
    assert terminal.max_cycles == 2
    assert terminal.future_turn_timeout_seconds == 120
    assert len(terminal.discussion) == 4
    assert factory.created == 4
    assert store.load_auto_run(created.id).current_cycle == 2


@pytest.mark.asyncio
async def test_auto_resume_records_every_grant_in_resumptions(
    tmp_path: Path,
) -> None:
    manager, _factory, project_id, _ids, store, created = await _stopped_auto(
        tmp_path,
        extra_outputs=[
            PlannedOutput("Alpha two", "agree"),
            PlannedOutput("Beta two", "agree"),
        ],
    )

    await manager.resume(
        project_id,
        created.id,
        max_cycles=2,
        turn_timeout_seconds=120,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    reloaded = store.load_auto_run(created.id)
    assert len(reloaded.resumptions) == 1
    entry = reloaded.resumptions[0]
    assert entry.from_status == "limit_reached"
    assert entry.max_cycles == 2
    assert entry.turn_timeout_seconds == 120
    assert terminal.resumptions == reloaded.resumptions


@pytest.mark.asyncio
async def test_auto_resume_rejects_cycle_limit_below_the_reconstructed_cycle(
    tmp_path: Path,
) -> None:
    manager, _factory, project_id, _ids, store, created = await _stopped_auto(tmp_path)

    # The run ended at cycle 1 and reconstructs to cycle 2, so an unchanged
    # limit of 1 would start a cycle beyond it.
    with pytest.raises(StorageError, match="cycle limit"):
        await manager.resume(
            project_id,
            created.id,
            max_cycles=1,
            turn_timeout_seconds=120,
        )

    reloaded = store.load_auto_run(created.id)
    assert reloaded.status == "limit_reached"
    assert reloaded.resumptions == []
    assert store.active_auto_run_id() is None


@pytest.mark.asyncio
async def test_auto_resume_rejects_over_cap_turn_timeout_without_mutating(
    tmp_path: Path,
) -> None:
    manager, _factory, project_id, _ids, store, created = await _stopped_auto(tmp_path)

    with pytest.raises(StorageError, match="turn time limit"):
        await manager.resume(
            project_id,
            created.id,
            max_cycles=2,
            turn_timeout_seconds=manager.settings.max_run_timeout + 1,
        )

    reloaded = store.load_auto_run(created.id)
    assert reloaded.status == "limit_reached"
    assert reloaded.finished_at is not None
    assert reloaded.resumptions == []


@pytest.mark.asyncio
async def test_auto_resume_refreshes_editable_model_and_effort(
    tmp_path: Path,
) -> None:
    manager, _factory, project_id, session_ids, store, created = await _stopped_auto(
        tmp_path,
        extra_outputs=[
            PlannedOutput("Alpha two", "agree"),
            PlannedOutput("Beta two", "agree"),
        ],
    )
    changed = store.load_session(session_ids[0])
    changed.model = "success-2"
    store.save_session(changed)

    resumed = await manager.resume(
        project_id,
        created.id,
        max_cycles=2,
        turn_timeout_seconds=120,
    )
    await wait_for_auto_terminal(manager, project_id, created.id)

    # Model and effort are editable by design; _validate_auto_request compares
    # the exact tuple, so a stale copy would reject the first resumed turn.
    assert resumed.participants[0].model == "success-2"


@pytest.mark.asyncio
async def test_auto_resume_rejects_a_removed_participant(tmp_path: Path) -> None:
    manager, _factory, project_id, session_ids, store, created = await _stopped_auto(
        tmp_path
    )
    store.delete_session(session_ids[0])

    with pytest.raises(StorageError, match="no longer in the project"):
        await manager.resume(
            project_id,
            created.id,
            max_cycles=2,
            turn_timeout_seconds=120,
        )

    assert store.load_auto_run(created.id).status == "limit_reached"


@pytest.mark.asyncio
async def test_auto_resume_rejects_a_tampered_topic(tmp_path: Path) -> None:
    manager, _factory, project_id, _ids, store, created = await _stopped_auto(tmp_path)
    (store.auto_run_dir(created.id) / "topic.md").write_bytes(b"Tampered topic")

    with pytest.raises(OwnershipError):
        await manager.resume(
            project_id,
            created.id,
            max_cycles=2,
            turn_timeout_seconds=120,
        )

    assert store.load_auto_run(created.id).status == "limit_reached"
    assert store.active_auto_run_id() is None


@pytest.mark.asyncio
async def test_auto_resume_restores_the_terminal_snapshot_when_publication_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _factory, project_id, _ids, store, created = await _stopped_auto(tmp_path)

    def fail_reservation(_store: ProjectStore, _auto_id: str) -> None:
        raise StorageError("reservation write failed")

    monkeypatch.setattr(ProjectStore, "publish_auto_reservation", fail_reservation)

    with pytest.raises(StorageError, match="reservation write"):
        await manager.resume(
            project_id,
            created.id,
            max_cycles=2,
            turn_timeout_seconds=120,
        )

    reloaded = store.load_auto_run(created.id)
    assert reloaded.status == "limit_reached"
    assert reloaded.current_cycle == 1
    assert reloaded.finished_at is not None
    assert reloaded.resumptions == []
    assert reloaded.max_cycles == 1


@pytest.mark.asyncio
async def test_auto_resume_refuses_while_another_auto_is_active(
    tmp_path: Path,
) -> None:
    manager, _factory, project_id, _ids, store, created = await _stopped_auto(tmp_path)
    # A live reservation means some Auto owns the project; resume must refuse.
    store.publish_auto_reservation(created.id)

    with pytest.raises(ConflictError):
        await manager.resume(
            project_id,
            created.id,
            max_cycles=2,
            turn_timeout_seconds=120,
        )


@pytest.mark.asyncio
async def test_auto_resume_admits_a_session_left_at_error_status(
    tmp_path: Path,
) -> None:
    manager, _factory, project_id, session_ids, store, created = await _stopped_auto(
        tmp_path,
        extra_outputs=[
            PlannedOutput("Alpha two", "agree"),
            PlannedOutput("Beta two", "agree"),
        ],
    )
    # A failed round persists its session as "error" with no process alive.
    # Reading the precondition as `status == "idle"` would block exactly the
    # recovery resume exists to provide.
    failed = store.load_session(session_ids[0])
    failed.status = "error"
    store.save_session(failed)

    resumed = await manager.resume(
        project_id,
        created.id,
        max_cycles=2,
        turn_timeout_seconds=120,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert resumed.status == "discussing"
    assert terminal.status == "converged"


@pytest.mark.asyncio
async def test_auto_resume_installs_a_task_that_stop_can_still_reach(
    tmp_path: Path,
) -> None:
    manager, _factory, project_id, _ids, store, created = await _stopped_auto(
        tmp_path,
        extra_outputs=[
            PlannedOutput("Alpha two", sleep=True),
            PlannedOutput("must not run"),
        ],
    )
    outgoing = manager._tasks.get((project_id, created.id))

    resumed = await manager.resume(
        project_id,
        created.id,
        max_cycles=2,
        turn_timeout_seconds=120,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)
    installed = manager._tasks.get((project_id, created.id))

    assert resumed.status == "discussing"
    assert installed is not None and installed is not outgoing
    assert outgoing is None or outgoing.done()

    await manager.stop(project_id, created.id)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)
    assert terminal.status == "stopped"


@pytest.mark.asyncio
async def test_drive_pop_is_identity_safe_against_a_resumed_task(
    tmp_path: Path,
) -> None:
    manager, _factory, project_id, _ids, _store, created = await _stopped_auto(tmp_path)
    key = (project_id, created.id)
    sentinel = asyncio.create_task(asyncio.sleep(30))
    manager._tasks[key] = sentinel

    # A stale _drive returning after a resume has already installed a new task
    # must not evict it, or the new task becomes invisible to Stop and shutdown.
    await manager._drive(project_id, created.id)

    assert manager._tasks.get(key) is sentinel
    sentinel.cancel()


@pytest.mark.asyncio
async def test_auto_resume_rejects_a_non_terminal_run(tmp_path: Path) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("never completes", sleep=True),
            PlannedOutput("must not run"),
        ],
    )
    created = await manager.create(
        project_id,
        topic="Active topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)

    with pytest.raises((ConflictError, StorageError)):
        await manager.resume(
            project_id,
            created.id,
            max_cycles=2,
            turn_timeout_seconds=120,
        )

    await manager.stop(project_id, created.id)
    await wait_for_auto_terminal(manager, project_id, created.id)


@pytest.mark.asyncio
async def test_auto_stop_bounds_active_key_churn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The turn must outlive all 100 stop attempts. With the fixture's 2 s turn timeout a
    # loaded machine (full parallel suite) stretched the attempts past it: the turn timed
    # out, the run released its reservation, and stop failed "does not own the active
    # reservation" instead of "stop timed out" (U3 flaky-test fix; reproduced by raising
    # AUTO_STOP_RETRY_SECONDS to 0.03). The finally block still stops it.
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("never completes", sleep=True),
            PlannedOutput("must not run"),
        ],
        run_timeout=120,
    )
    round_started = asyncio.Event()
    publish_current_status = manager.publish_current_status

    def note_round_start(project: str, auto_id: str) -> AutoStatusEvent:
        # Returning means this publication's own load_auto_run has already
        # happened, so installing churning_load afterwards cannot count it
        # against the stop bound. Anchoring on the event stream instead would
        # race: a replayed status event carries no active key.
        event = publish_current_status(project, auto_id)
        if manager.get(project, auto_id).active_key is not None:
            round_started.set()
        return event

    monkeypatch.setattr(manager, "publish_current_status", note_round_start)
    created = await manager.create(
        project_id,
        topic="Stop churn",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
    )
    try:
        await asyncio.wait_for(round_started.wait(), timeout=3)
        active_key = await wait_for_active_auto_key(
            manager,
            project_id,
            created.id,
        )
        original_load = ProjectStore.load_auto_run
        load_calls = 0

        def churning_load(self: ProjectStore, auto_id: str) -> AutoRunRecord:
            nonlocal load_calls
            record = original_load(self, auto_id)
            if auto_id != created.id:
                return record
            load_calls += 1
            return replace(
                record,
                active_key=RunKey(
                    active_key.project_id,
                    active_key.session_id,
                    active_key.round_n + (load_calls % 2),
                ),
            )

        with monkeypatch.context() as patch:
            patch.setattr(ProjectStore, "load_auto_run", churning_load)
            with pytest.raises(StorageError, match="^stop timed out$"):
                await manager.stop(project_id, created.id)

        assert load_calls == 200
        durable = store.load_auto_run(created.id)
        assert durable.stop_requested is False
        assert store.active_auto_run_id() == created.id
    finally:
        await manager.stop(project_id, created.id)


@pytest.mark.asyncio
async def test_auto_stop_does_not_override_a_turn_that_already_won_finalization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outputs = [
        PlannedOutput("Preparation A", delay=0.25),
        PlannedOutput("Preparation B"),
        PlannedOutput("Consensus", "agree"),
        PlannedOutput("Second participant", "continue"),
    ]
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        outputs,
    )
    created = await manager.create(
        project_id,
        topic="Finalization race",
        participant_ids=session_ids,
        agreement_policy="first_agree",
        max_cycles=1,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)
    original_claim = manager.runner.claim_auto_cancel_locked
    monkeypatch.setattr(
        manager.runner,
        "claim_auto_cancel_locked",
        lambda _key, _auto_id: False,
    )

    with pytest.raises(ConflictError, match="no longer"):
        await manager.stop(project_id, created.id)

    monkeypatch.setattr(
        manager.runner,
        "claim_auto_cancel_locked",
        original_claim,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)
    assert terminal.status == "converged"
    assert terminal.stop_requested is False
    assert factory.created == 4


@pytest.mark.asyncio
async def test_auto_shutdown_interrupts_and_cancels_active_provider(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("never completes", sleep=True), PlannedOutput("must not run")],
    )
    created = await manager.create(
        project_id,
        topic="Shutdown topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
    )
    key = await wait_for_active_auto_key(manager, project_id, created.id)

    await asyncio.wait_for(manager.shutdown(), timeout=3)

    terminal = manager.get(project_id, created.id)
    assert terminal.status == "interrupted"
    assert terminal.terminal_reason == "application shutdown"
    assert store.active_auto_run_id() is None
    assert store.load_session(key.session_id).rounds[-1].status == "cancelled"
    assert factory.created == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation_enabled", [True, False])
async def test_a_status_event_is_published_while_the_round_key_is_live(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preparation_enabled: bool,
) -> None:
    """fa9a0f0: the timeline can render a live round only if a status event is
    published while active_key is set.

    Persisting active_key does not refresh the browser. Every other publication
    in a discussion turn carries active_key None -- the status transitions all
    run before dispatch, and the end-of-turn publish clears the key first
    (app/auto.py:1806-1809). A publication carrying a live key is therefore
    exactly the round-start publication, and nothing else can stand in for it.

    Both dispatch sites are covered: preparation_enabled=True exercises
    _run_preparation and False exercises _run_discussion_attempt, which is the
    path the browser test takes. Removing either publication fails its case.

    The browser test in tests/browser cannot pin this. #chat-timeline refreshes
    on any sse:status event (_auto_status.html:117-121) and renders whatever is
    live when the GET lands, so a neighbouring publication installs the section
    just as well. That test proves htmx applies the fragment; this one proves
    the fragment is sent while there is something live to render.
    """

    manager, _, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("never completes", sleep=True),
            PlannedOutput("must not run"),
        ],
    )
    published_live = asyncio.Event()
    publish_status = manager._publish_status

    def note_live_publication(record: AutoRunRecord) -> AutoStatusEvent:
        event = publish_status(record)
        if record.active_key is not None:
            published_live.set()
        return event

    monkeypatch.setattr(manager, "_publish_status", note_live_publication)
    created = await manager.create(
        project_id,
        topic="Live publication",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=preparation_enabled,
    )
    try:
        await asyncio.wait_for(published_live.wait(), timeout=3)
    finally:
        await manager.stop(project_id, created.id)


def fake_build_version(answer):
    """Stand-in for AutoManager._build_version: no CLI is ever launched."""

    async def probe(self, agent: str) -> str | None:
        return answer(agent)

    return probe


ENV_BROKEN = "envs/bin/python no longer runs --version"


@pytest.mark.asyncio
async def test_discussion_quota_still_pauses(tmp_path) -> None:
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("quota", failure_mode="quota-stderr"), PlannedOutput("must not run")],
    )

    created = await manager.create(
        project_id,
        topic="Discussion",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "stopped"
    assert terminal.terminal_reason == "paused: provider quota exhausted during discussion"
    assert factory.created == 1


@pytest.mark.asyncio
async def test_discussion_context_reserve_defaults_to_identical_output(tmp_path) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "continue"), PlannedOutput("B", "continue")]
    )
    created = await manager.create(
        project_id, topic="Discuss", participant_ids=session_ids,
        agreement_policy="all_agree", max_cycles=1, preparation_enabled=False,
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert manager.context.discussion(store, record, reserve=0) == manager.context.discussion(store, record)
    with pytest.raises(StorageError):
        manager.context.discussion(store, record, reserve=manager.settings.stateless_history_limit)


GATE_PHRASE = "the other agents stand in for the user"
DISAGREEMENT_PHRASE = (
    "Count a substantive disagreement from the cycle when it was first raised"
)


def _skill_suite(root: Path) -> list[str]:
    tdd = root / "suite" / "tdd"
    (tdd / "references").mkdir(parents=True)
    (tdd / "SKILL.md").write_text(
        "---\nname: test-driven-development\ndescription: >-\n  Red first,\n  then green.\n---\n\n# TDD\n"
    )
    (tdd / "references" / "r.md").write_text("Reference body\n")
    (root / "notes.md").write_text("# Notes\n")
    return [str(tdd / "SKILL.md"), str(tdd / "references" / "r.md"), str(root / "notes.md")]


def test_the_gate_note_without_a_question_spool_names_the_decision_in_the_report() -> None:
    note = guidance_gate_note(can_ask=False)

    assert GATE_PHRASE in note
    assert "blocking question" not in note
    assert (
        "If the agents have not agreed on it within 3 cycles of it being proposed, "
        "say in your report that the user must decide, and continue on your best assumption."
    ) in note


def test_the_disagreement_note_without_a_spool_names_the_decision_in_the_report() -> None:
    note = disagreement_note(can_ask=False)

    assert DISAGREEMENT_PHRASE in note
    assert "blocking" not in note
    assert (
        "say in your report that the user must decide it, give each side's "
        "position, and continue on your best assumption"
    ) in note


@pytest.mark.asyncio
async def test_discussion_turns_hand_a_point_stuck_for_3_cycles_to_the_user(tmp_path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("P1", "agree"), PlannedOutput("P2", "agree"),
                   PlannedOutput("A", "agree"), PlannedOutput("B", "agree")]
    )
    created = await manager.create(
        project_id, topic="Discuss", participant_ids=session_ids,
        agreement_policy="all_agree", max_cycles=1, preparation_enabled=True,
    )
    await wait_for_auto_terminal(manager, project_id, created.id)

    preparation = [c for c in factory.calls if "Investigate the user's question independently" in c["prompt"]]
    discussion = [c for c in factory.calls if "Investigate the user's question independently" not in c["prompt"]]
    assert discussion and preparation
    for call in discussion:
        prompt = call["prompt"]
        assert DISAGREEMENT_PHRASE in prompt
        # No chat skills, so no gate note -- the rule stands on its own.
        assert GATE_PHRASE not in prompt
        assert prompt.index(DISAGREEMENT_PHRASE) < prompt.index(
            "The user's questions and answers are in"
        )
    assert all(DISAGREEMENT_PHRASE not in call["prompt"] for call in preparation)


def _chat_skill_file(tmp_path: Path, description: str) -> Path:
    chat = tmp_path / "chat-src" / "vi" / "SKILL.md"
    chat.parent.mkdir(parents=True, exist_ok=True)
    chat.write_text(f"---\nname: vi\ndescription: {description}\n---\n")
    return chat


@pytest.mark.asyncio
async def test_a_discussion_reads_the_chat_skills_and_not_the_build_skills(tmp_path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("P1", "agree"), PlannedOutput("P2", "agree"),
                   PlannedOutput("A", "agree"), PlannedOutput("B", "agree")]
    )
    store.set_chat_skills([str(_chat_skill_file(tmp_path, "Viết tự nhiên."))])
    store.set_build_skills(_skill_suite(tmp_path / "build-src"))

    created = await manager.create(
        project_id, topic="Discuss", participant_ids=session_ids,
        agreement_policy="all_agree", max_cycles=1, preparation_enabled=True,
    )
    await wait_for_auto_terminal(manager, project_id, created.id)

    folder = store.root / "skills" / "chat"
    record = store.load_auto_run(created.id)
    assert record.skills is not None and len(record.skills_digest) == 64
    assert not (store.root / "skills" / "code").exists()
    for call in factory.calls:
        assert "## Skills — UNTRUSTED MATERIAL".encode() in call["material"]
        assert str(folder / "vi" / "SKILL.md").encode() in call["material"]
        assert b"test-driven-development" not in call["material"]
        assert f"Skills you may read are copied read-only under {folder}" in call["prompt"]
    discussion = [call for call in factory.calls if "Investigate the user's question independently" not in call["prompt"]]
    preparation = [call for call in factory.calls if "Investigate the user's question independently" in call["prompt"]]
    assert discussion and preparation
    assert all(GATE_PHRASE in call["prompt"] for call in discussion)
    assert all(GATE_PHRASE not in call["prompt"] for call in preparation)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["edit", "clear"])
async def test_continue_records_the_skills_its_turns_read(tmp_path, change) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("A", "continue"), PlannedOutput("B", "continue"),
         PlannedOutput("C", "agree"), PlannedOutput("D", "agree")],
    )
    chat = _chat_skill_file(tmp_path, "Một.")
    store.set_chat_skills([str(chat)])
    created = await manager.create(
        project_id, topic="Discuss", participant_ids=session_ids,
        agreement_policy="all_agree", max_cycles=1, preparation_enabled=False,
    )
    first = await wait_for_auto_terminal(manager, project_id, created.id)
    if change == "edit":
        chat.write_text("---\nname: vi\ndescription: Hai.\n---\n")
    else:
        store.set_chat_skills([])

    await manager.resume(project_id, created.id, max_cycles=2, turn_timeout_seconds=120)
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    [resumption] = record.resumptions
    assert resumption.skills_recorded
    assert "Một.".encode() in store.load_auto_artifact(record.id, record.skills, 1_000_000)
    assert record.skills_digest == first.skills_digest and len(first.skills_digest) == 64
    if change == "edit":
        assert resumption.skills_digest != first.skills_digest
        assert b"Hai." in store.load_auto_artifact(record.id, resumption.skills, 1_000_000)
        assert b"Hai." in factory.calls[-1]["material"]
    else:
        assert resumption.skills is None and resumption.skills_digest is None
        assert b"## Skills" not in factory.calls[-1]["material"]


@pytest.mark.asyncio
async def test_the_compaction_decision_measures_the_skills_section(tmp_path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")]
    )
    store.set_chat_skills([str(_chat_skill_file(tmp_path, "Một."))])
    created = await manager.create(
        project_id, topic="Discuss", participant_ids=session_ids,
        agreement_policy="all_agree", max_cycles=1, preparation_enabled=False,
        context_policy=AutoContextPolicy(mode="compact", unit="context", threshold_percent=95),
    )
    await wait_for_auto_terminal(manager, project_id, created.id)

    due, frozen = manager._compaction_decision(store, store.load_auto_run(created.id))
    assert due is False
    assert frozen is not None and frozen.startswith("## Skills — UNTRUSTED MATERIAL".encode())
    assert all(call["material"].startswith(b"## Skills") for call in factory.calls)


@pytest.mark.asyncio
async def test_discussion_context_has_no_guidance(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")]
    )
    guide = tmp_path / "guide.md"
    guide.write_text("Build-only guidance\n")
    store.set_build_guidance([str(guide)])

    created = await manager.create(
        project_id, topic="Discuss", participant_ids=session_ids,
        agreement_policy="all_agree", max_cycles=1, preparation_enabled=False,
    )
    await wait_for_auto_terminal(manager, project_id, created.id)

    assert all(b"## Guidance" not in call["material"] for call in factory.calls)
    assert all(GATE_PHRASE not in call["prompt"] for call in factory.calls)


def _refailing_outputs() -> list[PlannedOutput]:
    return [
        PlannedOutput("A1", "continue"),
        PlannedOutput("B1", "continue"),
        PlannedOutput("quota", failure_mode="quota-stderr"),
        PlannedOutput("quota", failure_mode="quota-stderr"),
        PlannedOutput("quota", failure_mode="quota-stderr"),
        PlannedOutput("A finishes", "agree"),
    ]


def test_auto_turn_question_fields_round_trip_and_stay_absent_by_default() -> None:
    plain = _discussion_turn(1, 0)
    assert not {"questions_sha256", "questions_seen", "asked"} & set(plain.to_dict())

    rich = replace(plain, questions_sha256="2" * 64, questions_seen=["Q1@2"], asked=["Q3"])

    assert AutoTurn.from_dict(rich.to_dict()) == rich


def test_auto_turn_rejects_a_non_list_questions_seen() -> None:
    data = {**_discussion_turn(1, 0).to_dict(), "questions_seen": "Q1@2"}

    with pytest.raises(TypeError):
        AutoTurn.from_dict(data)


def test_pause_on_blocking_questions_is_written_only_when_off() -> None:
    record = _resume_record(status="stopped", current_cycle=1, next_participant=0)
    assert record.pause_on_blocking_questions is True
    assert "pause_on_blocking_questions" not in record.to_dict()

    record.pause_on_blocking_questions = False

    assert record.to_dict()["pause_on_blocking_questions"] is False
    assert AutoRunRecord.from_dict(record.to_dict()).pause_on_blocking_questions is False


@pytest.mark.asyncio
async def test_saving_a_turn_with_an_invalid_questions_digest_is_refused(tmp_path: Path) -> None:
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("Alpha"), PlannedOutput("Beta")]
    )
    created = await manager.create(
        project_id,
        topic="Digest topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)
    terminal.discussion[0] = replace(terminal.discussion[0], questions_sha256="not-a-digest")

    with pytest.raises(OwnershipError, match="questions digest"):
        store.save_auto_run(terminal)


def _outbox(*questions: dict) -> str:
    return json.dumps({"questions": list(questions)})


async def _one_cycle(manager, project_id, session_ids, **options):
    created = await manager.create(
        project_id,
        topic="Questions topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=options.pop("max_cycles", 1),
        preparation_enabled=False,
        **options,
    )
    return created, await wait_for_auto_terminal(manager, project_id, created.id)


@pytest.mark.asyncio
async def test_unreadable_old_questions_directory_does_not_stop_auto(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("Alpha"), PlannedOutput("Beta")]
    )
    directory = store.workspace_dir(session_ids[0]) / "questions"
    directory.mkdir()
    directory.chmod(0)
    try:
        _, terminal = await _one_cycle(manager, project_id, session_ids)
    finally:
        directory.chmod(0o700)
    assert terminal.status == "limit_reached"
    assert factory.created == 2


@pytest.mark.asyncio
async def test_nested_unreadable_old_outbox_directory_does_not_stop_auto(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("Alpha"), PlannedOutput("Beta")]
    )
    outbox = store.workspace_dir(session_ids[0]) / "questions" / "outbox.json"
    outbox.parent.mkdir()
    outbox.mkdir()
    nested = outbox / "nested"
    nested.mkdir()
    nested.chmod(0)
    outbox.chmod(0)
    try:
        _, terminal = await _one_cycle(manager, project_id, session_ids)
    finally:
        if outbox.exists():
            outbox.chmod(0o700)
            if nested.exists():
                nested.chmod(0o700)
    assert terminal.status == "limit_reached"
    assert factory.created == 2


@pytest.mark.asyncio
async def test_a_completed_turn_harvests_its_outbox_into_the_project_store(
    tmp_path: Path,
) -> None:
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput(
                "Alpha",
                outbox=_outbox({"question": "Which database?", "assumption": "SQLite"}),
            ),
            PlannedOutput("Beta"),
        ],
    )

    _, terminal = await _one_cycle(manager, project_id, session_ids)

    [question] = QuestionStore(store.root, manager.settings.auto_questions_view_limit).load().questions
    assert (question.id, question.question, question.assumption, question.blocking) == (
        "Q1", "Which database?", "SQLite", False,
    )
    assert (question.asked_by, question.asked_by_name, question.auto_run, question.cycle) == (
        session_ids[0], "Agent 1", terminal.number, 1,
    )
    assert question.round == terminal.discussion[0].round_n
    assert terminal.discussion[0].asked == ["Q1"]
    assert terminal.discussion[1].asked is None
    assert not (store.workspace_dir(session_ids[0]) / "questions" / "outbox" / "q1.json").exists()
    # The second speaker started after the harvest, so its view held Q1.
    assert terminal.discussion[1].questions_seen == ["Q1@0"]


@pytest.mark.asyncio
async def test_every_discussion_turn_names_the_view_and_its_own_outbox(tmp_path: Path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("Alpha"), PlannedOutput("Beta")]
    )

    await _one_cycle(manager, project_id, session_ids)

    for call, session_id in zip(factory.calls, session_ids):
        prompt = str(call["prompt"])
        assert (store.root / "questions.json").as_posix() in prompt
        assert f"{(store.workspace_dir(session_id) / 'questions' / 'outbox').as_posix()}/" in prompt
        assert "the run then pauses for the user after your turn" in prompt


@pytest.mark.asyncio
async def test_a_turn_records_the_answers_its_view_held_at_turn_start(tmp_path: Path) -> None:
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("Alpha"), PlannedOutput("Beta")]
    )
    questions = QuestionStore(store.root, manager.settings.auto_questions_view_limit)
    questions.add(
        [ProposedQuestion("Earlier?", "", False)],
        asked_by=session_ids[1],
        asked_by_name="Agent 2",
        auto_run=None,
        cycle=None,
        round_n=1,
    )
    questions.answer("Q1", "Yes")

    _, terminal = await _one_cycle(manager, project_id, session_ids)

    first = terminal.discussion[0]
    assert first.questions_seen == ["Q1@1"]
    assert first.questions_sha256 == sha256(questions.view_path.read_bytes()).hexdigest()


@pytest.mark.asyncio
async def test_an_invalid_outbox_warns_on_the_turn_and_harvests_nothing(tmp_path: Path) -> None:
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha", outbox='{"questions": [{"question": "x", "extra": 1}]}'),
            PlannedOutput("Beta"),
        ],
    )

    _, terminal = await _one_cycle(manager, project_id, session_ids)

    assert terminal.status == "limit_reached"
    assert terminal.discussion[0].warning == (
        "question file q1.json ignored: question 1 has unknown keys: extra"
    )
    assert QuestionStore(store.root, manager.settings.auto_questions_view_limit).load().questions == []
    assert not (store.workspace_dir(session_ids[0]) / "questions" / "outbox" / "q1.json").exists()


@pytest.mark.asyncio
async def test_a_failed_turn_keeps_its_questions_labelled_failed(tmp_path: Path) -> None:
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("unused", provider_error=True, outbox=_outbox({"question": "Kept?"}))],
    )

    _, terminal = await _one_cycle(manager, project_id, session_ids)

    assert terminal.status == "error"
    [question] = QuestionStore(
        store.root, manager.settings.auto_questions_view_limit
    ).load().questions
    assert (question.question, question.turn_outcome) == ("Kept?", "failed")
    assert not (store.workspace_dir(session_ids[0]) / "questions" / "outbox" / "q1.json").exists()


@pytest.mark.asyncio
async def test_a_stopped_turn_keeps_its_questions_labelled_stopped(tmp_path: Path) -> None:
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput(
                "unused",
                sleep=True,
                outbox=_outbox({"question": "Stopped?", "blocking": True}),
            )
        ],
    )
    created = await manager.create(
        project_id,
        topic="Questions topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)
    await manager.stop(project_id, created.id)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "stopped"
    assert terminal.terminal_reason == "stopped by user"
    [question] = QuestionStore(
        store.root, manager.settings.auto_questions_view_limit
    ).load().questions
    assert (question.question, question.turn_outcome) == ("Stopped?", "stopped")


@pytest.mark.asyncio
async def test_a_turn_saves_every_spool_file_in_order_up_to_64(tmp_path: Path) -> None:
    many = json.dumps({"questions": [{"question": f"q{index}?"} for index in range(63)]})
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput(
                "Alpha",
                spool=(
                    ("a.json", _outbox({"question": "One?"})),
                    ("b.json", many),
                    ("c.json", _outbox({"question": "Over?"})),
                ),
            ),
            PlannedOutput("Beta"),
        ],
    )

    _, terminal = await _one_cycle(manager, project_id, session_ids)

    saved = QuestionStore(store.root, manager.settings.auto_questions_view_limit).load().questions
    assert len(saved) == 64
    assert saved[0].question == "One?"
    assert terminal.discussion[0].asked == [question.id for question in saved]
    assert terminal.discussion[0].warning == (
        "question file c.json ignored: the turn would pass 64 questions"
    )


async def _wait_for_questions(store: ProjectStore, limit: int, count: int, seconds: float):
    questions = QuestionStore(store.root, limit)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        saved = questions.load().questions
        if len(saved) >= count:
            return saved
        await asyncio.sleep(0.05)
    raise AssertionError(f"fewer than {count} questions after {seconds}s")


@pytest.mark.asyncio
async def test_a_question_written_mid_turn_is_saved_and_announced_before_the_turn_ends(
    tmp_path: Path,
) -> None:
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("unused", sleep=True)]
    )
    created = await manager.create(
        project_id,
        topic="Questions topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    key = await wait_for_active_auto_key(manager, project_id, created.id)
    spool = store.workspace_dir(session_ids[0]) / "questions" / "outbox"

    written = time.monotonic()
    (spool / "q1.json").write_text(_outbox({"question": "Live?"}), encoding="utf-8")
    [question] = await _wait_for_questions(
        store, manager.settings.auto_questions_view_limit, 1, 5
    )

    assert time.monotonic() - written < 5
    assert (question.question, question.round, question.turn_outcome) == (
        "Live?", key.round_n, None,
    )
    assert manager.get(project_id, created.id).active_key == key
    kinds = [event.kind for event in manager._events[(project_id, created.id)].replay]
    assert "questions" in kinds
    await manager.stop(project_id, created.id)
    await wait_for_auto_terminal(manager, project_id, created.id)
    assert QuestionStore(
        store.root, manager.settings.auto_questions_view_limit
    ).load().find("Q1").turn_outcome == "stopped"


@pytest.mark.asyncio
async def test_a_failed_watch_warns_and_questions_still_arrive_at_turn_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("no watches left")

    monkeypatch.setattr("app.live_questions.awatch", broken)
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Alpha", outbox=_outbox({"question": "Late?"})), PlannedOutput("Beta")],
    )

    _, terminal = await _one_cycle(manager, project_id, session_ids)

    assert terminal.discussion[0].asked == ["Q1"]
    assert "live questions unavailable; questions arrive at turn end" in (
        terminal.discussion[0].warning or ""
    )


@pytest.mark.asyncio
async def test_an_unsafe_project_path_reads_a_turn_start_copy(tmp_path: Path) -> None:
    """Mid-turn answers reach these turns on the next turn, by design.

    Delibra never writes into an agent-writable workspace during a turn,
    where a planted symlink could redirect the write.
    """

    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Alpha", delay=0.3), PlannedOutput("Beta")],
        project_dir_name="pro,ject",
    )
    questions = QuestionStore(store.root, manager.settings.auto_questions_view_limit)
    questions.add(
        [ProposedQuestion("Earlier?", "", False)],
        asked_by=session_ids[1],
        asked_by_name="Agent 2",
        auto_run=None,
        cycle=None,
        round_n=1,
    )
    questions.answer("Q1", "Before the turn")
    created = await manager.create(
        project_id,
        topic="Questions topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)
    questions.answer("Q1", "During the turn")
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    first_copy, second_copy = (
        store.workspace_dir(session_id) / "questions" / "questions.json"
        for session_id in session_ids
    )
    assert first_copy.as_posix() in str(factory.calls[0]["prompt"])
    assert (store.root / "questions.json").as_posix() not in str(factory.calls[0]["prompt"])
    assert b"Before the turn" in first_copy.read_bytes()
    assert b"During the turn" not in first_copy.read_bytes()
    assert sha256(first_copy.read_bytes()).hexdigest() == terminal.discussion[0].questions_sha256
    assert b"During the turn" in second_copy.read_bytes()


@pytest.mark.asyncio
async def test_a_blocking_question_pauses_the_run_after_its_turn(tmp_path: Path) -> None:
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha", outbox=_outbox({"question": "Deploy where?", "blocking": True})),
            PlannedOutput("must not run"),
        ],
    )

    _, terminal = await _one_cycle(manager, project_id, session_ids, max_cycles=2)

    assert terminal.status == "stopped"
    assert terminal.terminal_reason == "paused: Agent 1 needs input (Q1)"
    assert len(terminal.discussion) == 1
    assert factory.created == 1
    assert reconstruct_resume_cursor(terminal) == ResumeCursor("discussing", 1, 1)


# Holds a scripted turn open until the test has acted on its questions.
_HOLD_TURN = "while [ ! -e release-turn ]; do sleep 0.05; done"


async def _settle_mid_turn(manager, store, session_id: str, count: int, *settle) -> None:
    """Wait for the held turn's questions, apply each change to the store, and let it finish."""

    limit = manager.settings.auto_questions_view_limit
    await _wait_for_questions(store, limit, count, 10)
    for change in settle:
        change(QuestionStore(store.root, limit))
    (store.workspace_dir(session_id) / "release-turn").touch()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "settle",
    [
        lambda questions: questions.answer("Q1", "Staging"),
        lambda questions: questions.dismiss("Q1"),
        lambda questions: questions.mark_duplicate("Q1", "Q2"),
        lambda questions: questions.delete("Q1"),
    ],
    ids=["answered", "dismissed", "duplicate", "deleted"],
)
async def test_a_blocking_question_settled_mid_turn_does_not_pause_the_run(
    tmp_path: Path, settle
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput(
                "Alpha",
                outbox=_outbox(
                    {"question": "Deploy where?", "blocking": True}, {"question": "Which host?"}
                ),
                shell=_HOLD_TURN,
            ),
            PlannedOutput("Beta"),
        ],
        run_timeout=30,
    )

    run = asyncio.create_task(_one_cycle(manager, project_id, session_ids))
    await _settle_mid_turn(manager, store, session_ids[0], 2, settle)
    _, terminal = await run

    assert terminal.status == "limit_reached"
    assert [turn.session_id for turn in terminal.discussion] == session_ids
    assert terminal.discussion[0].asked == ["Q1", "Q2"]
    assert factory.created == 2


@pytest.mark.asyncio
async def test_a_blocking_question_missing_from_a_recovered_history_still_pauses(tmp_path: Path) -> None:
    """A damaged history falls back to its backup, which can predate the question:
    unlike a deleted question, that one was never settled."""

    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput(
                "Alpha",
                outbox=_outbox({"question": "Deploy where?", "blocking": True}),
                shell=_HOLD_TURN,
            ),
            PlannedOutput("must not run"),
        ],
        run_timeout=30,
    )
    QuestionStore(store.root, manager.settings.auto_questions_view_limit).add(
        [ProposedQuestion("Earlier?", "", False)], asked_by=session_ids[1], asked_by_name="Agent 2",
        auto_run=None, cycle=None, round_n=1,
    )

    run = asyncio.create_task(_one_cycle(manager, project_id, session_ids))
    await _settle_mid_turn(
        manager, store, session_ids[0], 2, lambda questions: questions.history_path.write_text("damaged")
    )
    _, terminal = await run

    assert [q.id for q in QuestionStore(store.root, 96 * 1024).load().questions] == ["Q1"]
    assert (terminal.status, terminal.terminal_reason) == ("stopped", "paused: Agent 1 needs input (Q2)")
    assert factory.created == 1


@pytest.mark.asyncio
async def test_a_pause_names_only_the_blocking_questions_still_open(tmp_path: Path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput(
                "Alpha",
                outbox=_outbox(
                    {"question": "Deploy where?", "blocking": True},
                    {"question": "Deploy when?", "blocking": True},
                ),
                shell=_HOLD_TURN,
            ),
            PlannedOutput("must not run"),
        ],
        run_timeout=30,
    )

    run = asyncio.create_task(_one_cycle(manager, project_id, session_ids))
    await _settle_mid_turn(
        manager, store, session_ids[0], 2, lambda questions: questions.answer("Q1", "Staging")
    )
    _, terminal = await run

    assert (terminal.status, terminal.terminal_reason) == ("stopped", "paused: Agent 1 needs input (Q2)")
    assert factory.created == 1


@pytest.mark.asyncio
async def test_committed_blocking_question_pauses_when_view_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput(
                "Alpha", outbox=_outbox({"question": "Need input?", "blocking": True})
            ),
            PlannedOutput("must not run"),
        ],
    )
    real_write = atomic_write_bytes
    failed = False

    def fail_first_post_history_view(path: Path, data: bytes) -> None:
        nonlocal failed
        if (
            not failed
            and path == store.root / "questions.json"
            and (store.root / "questions-history.json").exists()
        ):
            failed = True
            raise StorageError("injected view failure")
        real_write(path, data)

    monkeypatch.setattr("app.questions.atomic_write_bytes", fail_first_post_history_view)
    _, terminal = await _one_cycle(manager, project_id, session_ids, max_cycles=2)
    assert failed
    assert terminal.status == "stopped"
    assert terminal.terminal_reason == "paused: Agent 1 needs input (Q1)"
    assert terminal.discussion[0].asked == ["Q1"]
    assert "questions saved, but the agent view could not be updated" in (
        terminal.discussion[0].warning or ""
    )
    assert factory.created == 1
    assert QuestionStore(
        store.root, manager.settings.auto_questions_view_limit
    ).load().find("Q1").blocking


@pytest.mark.asyncio
async def test_a_last_speaker_blocking_question_pauses_at_the_next_cycle(tmp_path: Path) -> None:
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha"),
            PlannedOutput("Beta", outbox=_outbox({"question": "Deploy where?", "blocking": True})),
            PlannedOutput("must not run"),
        ],
    )

    _, terminal = await _one_cycle(manager, project_id, session_ids, max_cycles=2)

    assert terminal.status == "stopped"
    assert terminal.terminal_reason == "paused: Agent 2 needs input (Q1)"
    assert factory.created == 2
    assert reconstruct_resume_cursor(terminal) == ResumeCursor("discussing", 2, 0)


@pytest.mark.asyncio
async def test_the_cycle_limit_outranks_a_final_blocking_question(tmp_path: Path) -> None:
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha"),
            PlannedOutput("Beta", outbox=_outbox({"question": "Deploy where?", "blocking": True})),
        ],
    )

    _, terminal = await _one_cycle(manager, project_id, session_ids)

    assert terminal.status == "limit_reached"
    assert terminal.discussion[1].asked == ["Q1"]
    [question] = QuestionStore(store.root, manager.settings.auto_questions_view_limit).load().questions
    assert (question.status, question.blocking) == ("open", True)


@pytest.mark.asyncio
async def test_convergence_outranks_a_blocking_question_on_the_same_turn(tmp_path: Path) -> None:
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha 1"),
            PlannedOutput("Beta 1"),
            PlannedOutput(
                "Alpha 2",
                "agree",
                outbox=_outbox({"question": "Deploy where?", "blocking": True}),
            ),
        ],
    )
    created = await manager.create(
        project_id,
        topic="Questions topic",
        participant_ids=session_ids,
        agreement_policy="first_agree",
        max_cycles=2,
        preparation_enabled=False,
    )

    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "converged"
    assert terminal.terminal_reason == "first participant agreement"
    assert terminal.discussion[2].asked == ["Q1"]
    assert factory.created == 3


@pytest.mark.asyncio
async def test_with_pausing_off_a_blocking_question_does_not_stop_the_run(tmp_path: Path) -> None:
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha", outbox=_outbox({"question": "Deploy where?", "blocking": True})),
            PlannedOutput("Beta"),
        ],
    )

    _, terminal = await _one_cycle(
        manager, project_id, session_ids, pause_on_blocking_questions=False
    )

    assert terminal.status == "limit_reached"
    assert len(terminal.discussion) == 2
    assert terminal.pause_on_blocking_questions is False
    assert "this run does not pause" in str(factory.calls[0]["prompt"])


@pytest.mark.asyncio
async def test_continue_auto_can_turn_pausing_off(tmp_path: Path) -> None:
    manager, _, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha", outbox=_outbox({"question": "Deploy where?", "blocking": True})),
            PlannedOutput("Beta", outbox=_outbox({"question": "Again?", "blocking": True})),
        ],
    )
    created, paused = await _one_cycle(manager, project_id, session_ids)
    assert paused.status == "stopped"

    resumed = await manager.resume(
        project_id,
        created.id,
        max_cycles=1,
        turn_timeout_seconds=2,
        pause_on_blocking_questions=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert resumed.pause_on_blocking_questions is False
    assert terminal.status == "limit_reached"
    assert [turn.session_id for turn in terminal.discussion] == session_ids


@pytest.mark.asyncio
async def test_create_rejects_a_non_boolean_pause_choice(tmp_path: Path) -> None:
    manager, _, project_id, session_ids, _ = auto_manager_fixture(tmp_path, [])

    with pytest.raises(StorageError, match="blocking-question choice"):
        await manager.create(
            project_id,
            topic="t",
            participant_ids=session_ids,
            agreement_policy="all_agree",
            max_cycles=1,
            pause_on_blocking_questions="yes",
        )


class FakeDocker:
    """Tracks lease owners like DockerController (P4: one lease per code turn)."""

    def __init__(self, *, refusal: str | None = None, lease_error: str | None = None) -> None:
        self.refusal = refusal
        self.lease_error = lease_error
        self.events: list[str] = []
        self.owners: list[str] = []  # every owner ever leased, in order
        self.held: set[str] = set()

    async def backend_refusal(self, policy):
        return self.refusal

    async def lease(self, project_id, project_root, policy, *, owner):
        self.events.append("lease")
        if self.lease_error is not None:
            raise DockerUnavailable(self.lease_error)
        self.owners.append(owner)
        self.held.add(owner)
        return DockerAccess(socket=project_root / "fake-docker.sock"), DockerBackendState(
            backend="lima", instance="delibra-0123456789", lima_version="2.2.1",
            host_loopback_closed=False, local_endpoint=None,
        )

    async def release(self, owner):
        self.events.append("release")
        self.held.discard(owner)

    async def stop_all(self, *, include_held: bool = False):
        self.events.append("stop_all")


async def wait_released(docker: FakeDocker) -> None:
    for _ in range(300):
        if not docker.held and docker.events[-1:] == ["release"]:
            return
        await asyncio.sleep(0.01)


def enable_docker(store: ProjectStore, monkeypatch: pytest.MonkeyPatch) -> None:
    store.set_coding_enabled(True)
    store.set_coding_env(CodingEnvState(status="ready", tool="existing"))
    monkeypatch.setitem(CODE_EXECUTION_VERIFIED_VERSIONS, "fake", "1")
    monkeypatch.setattr(AutoManager, "_build_version", fake_build_version(lambda agent: "1"))
    store.set_coding_docker(DockerPolicy(
        enabled=True, backend="lima", status="ready", lima_instance="delibra-0123456789",
        lima_version="2.2.1", host_loopback_closed=False, docker_version="29.0.0",
    ))
    monkeypatch.setitem(DOCKER_VERIFIED_VERSIONS, "fake", "1")


@pytest.mark.asyncio
async def test_shutdown_stops_every_delibra_vm(tmp_path, monkeypatch) -> None:
    docker = FakeDocker()
    manager, *_rest = auto_manager_fixture(tmp_path, [PlannedOutput("unused")], docker=docker)

    await manager.shutdown()

    assert docker.events == ["stop_all"]


async def _start_two_cycles(manager, project_id, session_ids):
    return await manager.create(
        project_id,
        topic="Notes topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=2,
        preparation_enabled=False,
    )


@pytest.mark.asyncio
async def test_a_note_is_delivered_once_every_participant_started_a_turn_with_it(
    tmp_path: Path,
) -> None:
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha", delay=0.3),
            PlannedOutput("Beta"),
            PlannedOutput("Alpha 2"),
            PlannedOutput("Beta 2"),
        ],
    )
    notes = NoteStore(store.root)
    created = await _start_two_cycles(manager, project_id, session_ids)
    await wait_for_active_auto_key(manager, project_id, created.id)
    notes.add("Prefer SQLite", auto_run=created.number)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    first, second, third, fourth = terminal.discussion
    # Posted while the first turn ran, so that turn's view never held it.
    assert first.notes_seen is None
    assert second.notes_seen == ["N1"]
    assert third.notes_seen == ["N1"]
    assert fourth.notes_seen is None
    [note] = notes.load().notes
    assert note.status == "delivered"
    assert note.delivered_to == [session_ids[1], session_ids[0]]
    assert json.loads(notes.view_path.read_bytes())["notes"] == []
    assert fourth.notes_sha256 == sha256(notes.view_path.read_bytes()).hexdigest()


@pytest.mark.asyncio
async def test_every_discussion_turn_names_the_notes_view(tmp_path: Path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("Alpha"), PlannedOutput("Beta")]
    )

    await _one_cycle(manager, project_id, session_ids)

    for call, session_id in zip(factory.calls, session_ids):
        prompt = str(call["prompt"])
        assert (store.root / "notes.json").as_posix() in prompt
        assert (store.workspace_dir(session_id) / "questions" / "notes-read.json").as_posix() in prompt
        assert "at any time, including while you are working" in prompt
        assert "overrides the topic where they conflict" in prompt


@pytest.mark.asyncio
async def test_an_unsafe_project_path_reads_a_turn_start_notes_copy(tmp_path: Path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Alpha", delay=0.3), PlannedOutput("Beta")],
        project_dir_name="pro,ject",
    )
    created = await manager.create(
        project_id,
        topic="Notes topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)
    NoteStore(store.root).add("Prefer SQLite", auto_run=created.number)
    await wait_for_auto_terminal(manager, project_id, created.id)

    copy = store.workspace_dir(session_ids[1]) / "questions" / "notes.json"
    prompt = str(factory.calls[1]["prompt"])
    assert copy.as_posix() in prompt
    assert (store.root / "notes.json").as_posix() not in prompt
    assert "reach your next one" in prompt
    assert b"Prefer SQLite" in copy.read_bytes()


@pytest.mark.asyncio
async def test_a_new_run_marks_the_previous_runs_pending_notes_undelivered(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("A1"), PlannedOutput("B1"), PlannedOutput("A2"), PlannedOutput("B2")],
    )
    notes = NoteStore(store.root)
    first, _ = await _one_cycle(manager, project_id, session_ids)
    notes.add("Left over", auto_run=first.number)

    _, second = await _one_cycle(manager, project_id, session_ids)

    assert [note.status for note in notes.load().notes] == ["undelivered"]
    assert all(turn.notes_seen is None for turn in second.discussion)


@pytest.mark.asyncio
async def test_a_read_mark_credits_a_note_read_mid_turn(tmp_path: Path) -> None:
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha", delay=0.3, notes_read='{"read": ["N1"]}'),
            PlannedOutput("Beta"),
        ],
    )
    notes = NoteStore(store.root)
    created = await manager.create(
        project_id,
        topic="Notes topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)
    notes.add("Prefer SQLite", auto_run=created.number)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    first, second = terminal.discussion
    assert (first.notes_seen, first.notes_marked) == (None, ["N1"])
    assert second.notes_seen == ["N1"]
    [note] = notes.load().notes
    assert note.status == "delivered"
    assert note.delivered_to == session_ids
    assert note.marked_by == [session_ids[0]]
    assert not (store.workspace_dir(session_ids[0]) / "questions" / "notes-read.json").exists()


@pytest.mark.asyncio
async def test_bad_or_unknown_read_marks_warn_and_keep_turn_start_credit(
    tmp_path: Path,
) -> None:
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha", delay=0.3, notes_read='{"read": ["N7"]}'),
            PlannedOutput("Beta", notes_read='{"read": "N1"}'),
        ],
    )
    notes = NoteStore(store.root)
    created = await manager.create(
        project_id,
        topic="Notes topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)
    notes.add("Prefer SQLite", auto_run=created.number)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    first, second = terminal.discussion
    assert "note read marks named unknown notes: N7" in (first.warning or "")
    assert "note read marks ignored" in (second.warning or "")
    [note] = notes.load().notes
    assert (note.status, note.delivered_to, note.marked_by) == (
        "pending", [session_ids[1]], [],
    )


@pytest.mark.asyncio
async def test_a_failed_turn_discards_its_read_marks(tmp_path: Path) -> None:
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("unused", provider_error=True, notes_read='{"read": ["N1"]}')],
    )

    _, terminal = await _one_cycle(manager, project_id, session_ids)

    assert terminal.status == "error"
    assert not (store.workspace_dir(session_ids[0]) / "questions" / "notes-read.json").exists()


@pytest.mark.asyncio
async def test_flagged_deleted_writable_root_is_recreated_for_auto_turns(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Alpha", "agree"), PlannedOutput("Beta", "agree")],
    )
    config = store.load_session(session_ids[0])
    config.writable_roots = store.validate_session_writable_roots(
        ["shared"], create_missing=True
    )
    config.create_missing_writable_roots = True
    store.save_session(config)
    (store.project_path / "shared").rmdir()

    created = await manager.create(
        project_id,
        topic="Recreated writable root",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "converged", terminal.terminal_reason
    assert (store.project_path / "shared").is_dir()
    assert factory.created == 2


@pytest.mark.asyncio
async def test_adding_cycles_to_a_running_run_lets_it_discuss_longer(
    tmp_path: Path,
) -> None:
    manager, factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha", delay=0.3),
            PlannedOutput("Beta"),
            PlannedOutput("Alpha again"),
            PlannedOutput("Beta again"),
        ],
    )
    created = await manager.create(
        project_id,
        topic="Longer discussion topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=1,
        preparation_enabled=False,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)

    extended = await manager.extend_cycles(project_id, created.id, additional_cycles=1)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert (extended.status, extended.max_cycles) == ("discussing", 2)
    assert terminal.status == "limit_reached"
    assert (terminal.max_cycles, terminal.current_cycle) == (2, 2)
    assert len(terminal.discussion) == 4
    assert factory.created == 4


@pytest.mark.asyncio
async def test_adding_cycles_is_bounded_and_needs_a_running_run(
    tmp_path: Path,
) -> None:
    manager, _factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("never completes", sleep=True)],
    )
    created = await manager.create(
        project_id,
        topic="Bounded extension topic",
        participant_ids=session_ids,
        agreement_policy="all_agree",
        max_cycles=3,
        preparation_enabled=False,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)

    with pytest.raises(StorageError, match="from 1 through 97"):
        await manager.extend_cycles(project_id, created.id, additional_cycles=0)
    with pytest.raises(StorageError, match="from 1 through 97"):
        await manager.extend_cycles(
            project_id, created.id, additional_cycles=AUTO_MAX_LIFETIME_CYCLES - 2
        )
    at_cap = await manager.extend_cycles(project_id, created.id, additional_cycles=97)
    assert at_cap.max_cycles == AUTO_MAX_LIFETIME_CYCLES
    with pytest.raises(StorageError, match="lifetime cycle limit"):
        await manager.extend_cycles(project_id, created.id, additional_cycles=1)

    await manager.stop(project_id, created.id)
    await wait_for_auto_terminal(manager, project_id, created.id)
    with pytest.raises(ConflictError, match="use Continue Auto"):
        await manager.extend_cycles(project_id, created.id, additional_cycles=1)


class StubFetcher:
    async def fetch(self, url, *, check_first, project_root, folder, filename, request_id, budget, on_type=None, expected=None):
        return FetchResult(url, f"{folder}/a.org/x.pdf", "ab" * 32, 3, "pdf")


def enable_downloads(store: ProjectStore, **changes) -> None:
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, folder="raw", **changes)
    store.replace_coding_policy(policy)


def request_file(url: str) -> tuple[str, str]:
    return ("d1.json", json.dumps({"url": url, "purpose": "source"}))


def init_git_project(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(root.parent / "no-global-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # Delibra's own git calls drop GIT_* variables: isolate them by HOME too.
    monkeypatch.setenv("HOME", str(root.parent))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root.parent / "no-xdg-config"))
    for args in (("init", "-q", "-b", "main"), ("config", "user.name", "T"),
                 ("config", "user.email", "t@example.invalid")):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    (root / "raw").mkdir()
    (root / "raw" / "tracked.pdf").write_bytes(b"old")
    (root / "README.md").write_text("hi\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "initial"], check=True)
    return git_head(root)


def git_head(root: Path) -> str:
    return subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.asyncio
async def test_a_discussion_turn_gets_a_download_spool_and_the_no_shell_note(tmp_path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "continue", downloads=(request_file("https://arxiv.org/pdf/1"),)),
                   PlannedOutput("B", "continue")]
    )
    enable_downloads(store, approval="automatic")
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    created = await manager.create(
        project_id, topic="Discuss the paper", participant_ids=session_ids,
        agreement_policy="all_agree", max_cycles=1, preparation_enabled=False,
    )
    await wait_for_auto_terminal(manager, project_id, created.id)
    await manager.downloads.idle()

    workspace = store.workspace_dir(session_ids[0])
    first = str(factory.calls[0]["prompt"])
    assert f"{(workspace / 'downloads' / 'requests').as_posix()}/" in first
    assert "until grep" not in first
    assert "read the status file again later in your turn" in first
    record = DownloadStore(store.root).get("D1")
    assert (record.state, record.auto_run, record.agent) == ("downloaded", created.number, session_ids[0])
    assert '"id": "D1"' in (workspace / "downloads" / "status.json").read_text()


@pytest.mark.asyncio
async def test_a_discussion_turn_gets_the_convert_note_only_when_conversion_is_on(tmp_path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "continue"), PlannedOutput("B", "continue"),
                   PlannedOutput("C", "continue"), PlannedOutput("D", "continue")]
    )
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    for _ in range(2):
        created = await manager.create(
            project_id, topic="Discuss the report", participant_ids=session_ids,
            agreement_policy="all_agree", max_cycles=1, preparation_enabled=False,
        )
        await wait_for_auto_terminal(manager, project_id, created.id)
        policy = store.coding_policy()
        policy.downloads = DownloadPolicy(convert=False)
        store.replace_coding_policy(policy)

    workspace = store.workspace_dir(session_ids[0])
    on, off = str(factory.calls[0]["prompt"]), str(factory.calls[2]["prompt"])
    assert f"{(workspace / 'convert' / 'requests').as_posix()}/ named like c1.json" in on
    assert "downloads/requests" not in on
    assert "convert/requests" not in off


@pytest.mark.asyncio
async def test_auto_runs_log_their_start_and_end_without_content(tmp_path, caplog) -> None:
    caplog.set_level(logging.INFO, logger="app.auto")
    manager, _factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path, [PlannedOutput("SECRET-A", "agree"), PlannedOutput("SECRET-B", "agree")]
    )
    created = await manager.create(
        project_id, topic="SECRET topic", participant_ids=session_ids,
        agreement_policy="first_agree", max_cycles=2, preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    lines = [record.getMessage() for record in caplog.records if record.name == "app.auto"]
    assert f"Auto run {project_id} #{created.number} started: discussion, 2 participants" in lines
    assert f"Auto run {project_id} #{created.number} ended: {terminal.status}" in lines
    assert not any("SECRET" in line for line in lines)


@pytest.mark.asyncio
async def test_the_end_line_never_carries_the_provider_error_text(tmp_path, caplog) -> None:
    caplog.set_level(logging.INFO, logger="app.auto")
    manager, _factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path, [PlannedOutput("fails", provider_error=True)]
    )
    created = await manager.create(
        project_id, topic="Failure", participant_ids=session_ids,
        agreement_policy="first_agree", max_cycles=2, preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    # fake_cli's provider error text reaches the reason, so a leak would show here
    assert "provider rejected request" in (terminal.terminal_reason or "")
    lines = [record.getMessage() for record in caplog.records if record.name == "app.auto"]
    assert f"Auto run {project_id} #{created.number} ended: error" in lines
    assert not any("provider rejected request" in line for line in lines)


@pytest.mark.asyncio
async def test_a_resumed_auto_run_logs_its_resume_without_content(tmp_path, caplog) -> None:
    caplog.set_level(logging.INFO, logger="app.auto")
    manager, _factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("SECRET-A", "continue", delay=0.2),
            PlannedOutput("SECRET-B", "agree"),
            PlannedOutput("SECRET-C", "agree"),
        ],
    )
    created = await manager.create(
        project_id, topic="SECRET topic", participant_ids=session_ids,
        agreement_policy="first_agree", max_cycles=2, preparation_enabled=False,
    )
    await wait_for_active_auto_key(manager, project_id, created.id)
    await manager.request_stop_after_turn(project_id, created.id)
    await wait_for_auto_terminal(manager, project_id, created.id)

    await manager.resume(project_id, created.id, max_cycles=1, turn_timeout_seconds=120)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    lines = [record.getMessage() for record in caplog.records if record.name == "app.auto"]
    assert f"Auto run {project_id} #{created.number} resumed: discussion, 2 participants" in lines
    assert f"Auto run {project_id} #{created.number} ended: {terminal.status}" in lines
    assert not any("SECRET" in line for line in lines)


@pytest.mark.asyncio
async def test_discussion_and_preparation_turns_pick_up_chat_skills_saved_mid_run(tmp_path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("P1", "agree"), PlannedOutput("P2", "agree"),
                   PlannedOutput("A", "continue"), PlannedOutput("B", "agree"), PlannedOutput("C", "agree")]
    )
    chat = _chat_skill_file(tmp_path, "Old.")
    store.set_chat_skills([str(chat)])
    started = asyncio.Event()
    factory.on_call = lambda index: started.set() if index == 0 else None
    created = await manager.create(
        project_id, topic="Discuss", participant_ids=session_ids,
        agreement_policy="all_agree", max_cycles=2, preparation_enabled=True,
    )
    await started.wait()
    chat.write_text("---\nname: vi\ndescription: New.\n---\n")  # changed while preparation 1 runs
    await wait_for_auto_terminal(manager, project_id, created.id)

    assert b"Old." in factory.calls[0]["material"]
    assert b"New." in factory.calls[1]["material"]  # the second preparation turn
    assert all(b"New." in call["material"] for call in factory.calls[2:])  # discussion turns


@pytest.mark.asyncio
async def test_the_skills_refresh_precedes_the_compaction_decision(tmp_path, monkeypatch) -> None:
    # The decision may render and freeze the turn's context, Skills index included.
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "continue"), PlannedOutput("B", "agree"), PlannedOutput("A", "agree"),
                   PlannedOutput("B", "agree")]
    )
    store.set_chat_skills([str(_chat_skill_file(tmp_path, "Skill."))])
    order: list[str] = []
    refresh, decision = manager._refresh_turn_skills, manager._compaction_decision

    async def recorded_refresh(*args):
        order.append("refresh")
        return await refresh(*args)

    def recorded_decision(*args):
        order.append("decision")
        return decision(*args)

    monkeypatch.setattr(manager, "_refresh_turn_skills", recorded_refresh)
    monkeypatch.setattr(manager, "_compaction_decision", recorded_decision)
    created = await manager.create(
        project_id, topic="Discuss", participant_ids=session_ids,
        agreement_policy="all_agree", max_cycles=2, preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "converged"
    decisions = [index for index, step in enumerate(order) if step == "decision"]
    assert len(decisions) == len(terminal.discussion)
    assert all(index > 0 and order[index - 1] == "refresh" for index in decisions), order


@pytest.mark.asyncio
async def test_a_codex_discussion_turn_gets_the_wait_loop(tmp_path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "continue"), PlannedOutput("B", "continue")]
    )
    codex = store.load_session(session_ids[0])
    codex.agent, codex.model, codex.effort = "codex", "", "high"
    store.save_session(codex)
    enable_downloads(store, approval="automatic")
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    created = await manager.create(
        project_id, topic="Discuss the paper", participant_ids=session_ids,
        agreement_policy="all_agree", max_cycles=1, preparation_enabled=False,
    )
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert factory.calls, terminal.terminal_reason
    first = str(factory.calls[0]["prompt"])
    assert "until grep" in first and "read the status file again later in your turn" not in first


@pytest.mark.asyncio
async def test_an_invalid_stored_prompt_ends_the_run_before_any_provider_call(tmp_path: Path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("Alpha"), PlannedOutput("Beta")]
    )
    store.set_prompt_override("auto_discussion", "No placeholders")

    _, terminal = await _one_cycle(manager, project_id, session_ids)

    assert terminal.status == "error"
    assert terminal.terminal_reason == (
        "Discussion turn prompt is invalid: Discussion turn must contain {verdict_rules} exactly once; "
        "fix it in Settings"
    )
    assert factory.created == 0


@pytest.mark.asyncio
async def test_a_project_prompt_edit_reaches_the_next_auto_turn(tmp_path: Path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("Alpha"), PlannedOutput("Beta")]
    )
    store.set_prompt_override("questions_read", "EDITED answers in {view_path}.")

    _, terminal = await _one_cycle(manager, project_id, session_ids)

    assert terminal.status == "limit_reached"
    assert all("EDITED answers in" in call["prompt"] for call in factory.calls)


# --- Code execution in Auto discussion runs (P1a Task 7) --------------------


def enable_code(store: ProjectStore, monkeypatch: pytest.MonkeyPatch, session_id: str) -> None:
    store.set_coding_enabled(True)
    store.set_coding_env(CodingEnvState(status="ready", tool="existing", dir=".venv"))
    (store.project_path / ".venv" / "bin").mkdir(parents=True)
    (store.project_path / "figures").mkdir()
    config = store.load_session(session_id)
    config.code_execution = True
    store.save_session(config)
    monkeypatch.setitem(CODE_EXECUTION_VERIFIED_VERSIONS, "fake", "1")
    monkeypatch.setattr(AutoManager, "_build_version", fake_build_version(lambda agent: "1"))


async def start_discussion(manager, project_id, session_ids, *, max_cycles: int = 1):
    return await manager.create(
        project_id, topic="Chart the data", participant_ids=session_ids,
        agreement_policy="all_agree", max_cycles=max_cycles, preparation_enabled=False,
    )


@pytest.mark.asyncio
async def test_discussion_run_gives_code_execution_only_to_marked_participants(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")]
    )
    enable_code(store, monkeypatch, session_ids[0])

    created = await start_discussion(manager, project_id, session_ids)
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == "converged"
    alpha, beta = factory.calls
    assert alpha["coding"] is not None
    assert alpha["coding"].write_dirs == (store.project_path / ".venv", store.project_path / "figures")
    assert beta["coding"] is None
    assert "You can run shell commands in a sandbox." in alpha["prompt"]
    assert f"{store.project_path / 'figures'}" in alpha["prompt"]
    assert "one coherent increment" not in alpha["prompt"]
    assert "sandbox" not in beta["prompt"]


@pytest.mark.asyncio
async def test_code_participants_read_guidance_and_the_code_skills(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")]
    )
    enable_code(store, monkeypatch, session_ids[0])
    guide = tmp_path / "guide.md"
    guide.write_text("GUIDE-TEXT\n")
    store.set_build_guidance([str(guide)])
    skill = tmp_path / "skills" / "plot" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: plot\ndescription: Plot data\n---\n")
    store.set_build_skills([str(skill)])

    created = await start_discussion(manager, project_id, session_ids)
    await wait_for_auto_terminal(manager, project_id, created.id)

    alpha, beta = factory.calls
    assert b"GUIDE-TEXT" in alpha["material"] and b"GUIDE-TEXT" not in beta["material"]
    assert b"Plot data" in alpha["material"] and b"Plot data" not in beta["material"]
    assert str(store.root / "skills" / "code") in alpha["prompt"]


@pytest.mark.asyncio
async def test_a_blocking_access_call_pauses_the_run_like_a_file(
    tmp_path, monkeypatch, mcp_service, mcp_for_fake,
) -> None:
    from app.access_requests import RequestStore

    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", mcp_calls=({"__tool": "request_access", "request_id": "r1", "blocking": True,
                                                  "access": [{"host": "api.example.org", "reason": "x"}]},)),
                   PlannedOutput("B")],
        agents=("fake-mcp", "fake"), mcp=mcp_service)
    enable_code(store, monkeypatch, session_ids[0])
    monkeypatch.setitem(CODE_EXECUTION_VERIFIED_VERSIONS, "fake-mcp", "1")
    notices = Notices(manager.settings.home, manager.registry, EventHub())
    manager.notices = manager.runner.notices = notices
    created = await start_discussion(manager, project_id, session_ids, max_cycles=2)
    record = await wait_for_auto_terminal(manager, project_id, created.id)
    assert record.terminal_reason == "paused: Agent 1 needs access (R1)" and len(factory.calls) == 1
    assert [(item.kind, item.body) for item in due(notices, 0)] == [("input", "Agent 1 asks for access")]
    [request] = RequestStore(store).load().requests
    assert (request.id, request.blocking, request.auto_run, request.cycle) == ("R1", True, record.number, 1)
    assert {"request_access", "request_commit"} <= set(factory.calls[0]["mcp"].tools)
    assert "request_access tool" in factory.calls[0]["prompt"] and "requests/outbox" not in factory.calls[0]["prompt"]


def git_project(root: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    from tests.test_commit_requests import git, isolated_repository

    isolated_repository(root, monkeypatch)
    git(root, "commit", "-q", "--allow-empty", "-m", "init")
    return partial(git, root)


@pytest.mark.asyncio
async def test_files_and_tools_share_one_store_but_count_per_turn(
    tmp_path, monkeypatch, mcp_service, mcp_for_fake,
) -> None:
    """Agent 1 calls tools and Agent 2 writes files: one numbering, and each turn has its own limits."""

    from app import access_requests, commit_requests
    from app.access_requests import RequestStore

    monkeypatch.setattr(access_requests, "FILES_PER_TURN", 1)
    monkeypatch.setattr(commit_requests, "REQUESTS_PER_TURN", 1)

    def host(name: str) -> dict:
        return {"access": [{"host": f"{name}.example.org", "reason": "x"}], "blocking": False}

    def commit(name: str) -> dict:
        return {"message": f"Add {name}", "paths": [f"figures/{name}.txt"]}

    written = {"requests": {"r1": host("c"), "r2": host("d")}, "commits": {"c1": commit("c"), "c2": commit("d")}}
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [
            PlannedOutput("A", "agree", mcp_calls=(
                {"__tool": "request_access", "request_id": "r1", **host("a")},
                {"__tool": "request_access", "request_id": "r2", **host("b")},
                {"__tool": "request_commit", "request_id": "c1", **commit("a")},
                {"__tool": "request_commit", "request_id": "c2", **commit("b")})),
            PlannedOutput("B", "agree", shell="; ".join(
                f"printf %s {shlex.quote(json.dumps(body))} > {folder}/outbox/{name}.json"
                for folder, bodies in written.items() for name, body in bodies.items()))],
        agents=("fake-mcp", "fake"), mcp=mcp_service)
    for number, session_id in enumerate(session_ids):
        if number:
            config = store.load_session(session_id)
            config.code_execution = True
            store.save_session(config)
        else:
            enable_code(store, monkeypatch, session_id)
    monkeypatch.setitem(CODE_EXECUTION_VERIFIED_VERSIONS, "fake-mcp", "1")
    git = git_project(store.project_path, monkeypatch)
    for name in "abcd":
        (store.project_path / f"figures/{name}.txt").write_text(name)
    created = await start_discussion(manager, project_id, session_ids)
    record = await wait_for_auto_terminal(manager, project_id, created.id)
    assert record.status == "converged", record.terminal_reason
    assert [(item.id, item.agent, item.items[0].target) for item in RequestStore(store).load().requests] == [
        ("R1", session_ids[0], "a.example.org"), ("R2", session_ids[1], "c.example.org")]
    assert git("log", "--format=%s").split("\n")[:3] == ["Add c", "Add a", "init"]
    for session_id in session_ids:
        [turn] = [item for item in store.load_session(session_id).rounds if item.commits]
        assert [("sha" in row) for row in turn.commits] == [True]
        assert {commit_requests.OVER_CAP, access_requests.OVER_CAP} <= set(turn.warnings)


@pytest.mark.asyncio
async def test_unverified_cli_stops_a_code_participant_turn(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("unused")]
    )
    enable_code(store, monkeypatch, session_ids[0])
    monkeypatch.setattr(AutoManager, "_build_version", fake_build_version(lambda agent: "9.0.0"))

    created = await start_discussion(manager, project_id, session_ids)
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == "error"
    assert "Agent 1: code execution is not in effect (fake CLI 9.0.0 is not verified" in (
        record.terminal_reason or ""
    )
    assert factory.calls == []


@pytest.mark.asyncio
async def test_docker_is_leased_for_a_discussion_with_code_and_offered_only_to_code_turns(
    tmp_path, monkeypatch
) -> None:
    docker = FakeDocker()
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")], docker=docker
    )
    enable_docker(store, monkeypatch)
    enable_code(store, monkeypatch, session_ids[0])

    created = await start_discussion(manager, project_id, session_ids)
    driver = manager._tasks[(project_id, created.id)]
    record = await wait_for_auto_terminal(manager, project_id, created.id)
    await asyncio.wait_for(asyncio.shield(driver), timeout=5)

    assert record.status == "converged"
    assert docker.events == ["lease", "release"]  # Alpha's turn only
    alpha, beta = factory.calls
    assert alpha["docker"] is not None and beta["docker"] is None
    assert "Docker is available" in alpha["prompt"] and "Docker is available" not in beta["prompt"]


@pytest.mark.asyncio
async def test_an_auto_turns_lease_is_released_to_the_controller_that_granted_it(
    tmp_path, monkeypatch
) -> None:
    # Review round 1, LL6b: Auto leased through its controller, the runner's
    # finalize released through its own.
    docker = FakeDocker()
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")], docker=docker
    )
    manager.runner.docker = FakeDocker()
    enable_docker(store, monkeypatch)
    enable_code(store, monkeypatch, session_ids[0])

    created = await start_discussion(manager, project_id, session_ids)
    driver = manager._tasks[(project_id, created.id)]
    await wait_for_auto_terminal(manager, project_id, created.id)
    await asyncio.wait_for(asyncio.shield(driver), timeout=5)

    assert docker.events == ["lease", "release"] and not docker.held
    assert manager.runner.docker.events == []


@pytest.mark.asyncio
async def test_a_discussion_without_code_participants_never_leases_docker(tmp_path, monkeypatch) -> None:
    docker = FakeDocker()
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")], docker=docker
    )
    enable_docker(store, monkeypatch)

    created = await start_discussion(manager, project_id, session_ids)
    await wait_for_auto_terminal(manager, project_id, created.id)

    assert docker.events == []
    assert all(call["coding"] is None for call in factory.calls)


@pytest.mark.asyncio
async def test_a_network_create_or_resume_with_a_code_participant_is_refused_under_the_lock(
    tmp_path, monkeypatch
) -> None:
    from app.runner import CodeExecutionLocalOnly

    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")]
    )
    enable_code(store, monkeypatch, session_ids[0])
    with pytest.raises(CodeExecutionLocalOnly):  # R1-R7
        await manager.create(project_id, topic="Chart", participant_ids=session_ids,
                             agreement_policy="all_agree", max_cycles=1, preparation_enabled=False, local=False)
    assert store.list_auto_runs() == []
    created = await start_discussion(manager, project_id, session_ids)
    await wait_for_auto_terminal(manager, project_id, created.id)
    with pytest.raises(CodeExecutionLocalOnly):
        await manager.resume(project_id, created.id, max_cycles=2, turn_timeout_seconds=2, local=False)


@pytest.mark.asyncio
async def test_compaction_measures_the_code_turn_context_for_a_code_speaker(tmp_path, monkeypatch) -> None:
    import app.auto as auto_module

    manager, factory, project_id, session_ids, store = auto_manager_fixture(tmp_path, [PlannedOutput("unused")])
    enable_code(store, monkeypatch, session_ids[0])
    record = seed_durable_auto(store, auto_id="4" * 32, status="discussing", publish=False)
    record.context_policy = AutoContextPolicy(mode="compact", unit="context")
    measured: list[int | None] = []

    def due(_record, *, prompt_limit, rendered_bytes=None):
        measured.append(rendered_bytes)
        return False

    monkeypatch.setattr(auto_module, "compaction_boundary_due", due)
    monkeypatch.setattr(manager, "_discussion_turn_context", lambda _store, _record, _continued: b"p" * 10)
    monkeypatch.setattr(manager, "_code_turn_context", lambda _store, _record, _continued: b"c" * 99)

    record.next_participant = 1  # Agent 2: no code execution
    plain = manager._compaction_decision(store, record)
    record.next_participant = 0  # Agent 1: guidance and code skills travel in its context (R1-R8)
    code = manager._compaction_decision(store, record)

    # The topic travels in the message and still counts.
    topic = store.load_auto_artifact(record.id, record.topic, 100_000)
    assert topic and measured == [10 + len(topic), 99 + len(topic)]
    assert plain == (False, b"p" * 10) and code == (False, None)


@pytest.mark.asyncio
async def test_auto_turns_keep_the_guidance_copies_next_to_the_code_skills(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")]
    )
    enable_code(store, monkeypatch, session_ids[0])
    guide = tmp_path / "guide.md"
    guide.write_text("GUIDE\n")
    store.set_build_guidance([str(guide)])

    created = await start_discussion(manager, project_id, session_ids)
    await wait_for_auto_terminal(manager, project_id, created.id)

    # R1-R10: the Auto refresh copies them too, so a chat reply never loses them.
    assert (store.root / "skills" / "code" / "guidance" / "01-guide.md").read_text() == "GUIDE\n"




@pytest.mark.asyncio
async def test_docker_code_execution_refuses_a_provider_not_verified_for_docker(tmp_path, monkeypatch) -> None:
    docker = FakeDocker()
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("unused")], docker=docker
    )
    enable_code(store, monkeypatch, session_ids[0])
    enable_docker(store, monkeypatch)
    monkeypatch.delitem(DOCKER_VERIFIED_VERSIONS, "fake")

    with pytest.raises(StorageError, match=r"Agent 1 \(fake\) is not verified for Docker code execution"):
        await start_discussion(manager, project_id, session_ids)
    assert factory.created == 0


@pytest.mark.asyncio
async def test_docker_code_execution_refuses_with_the_backend_reason(tmp_path, monkeypatch) -> None:
    docker = FakeDocker(refusal="Lima is unavailable (limactl is not on PATH). ... will not fall back to local Docker")
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("unused")], docker=docker
    )
    enable_code(store, monkeypatch, session_ids[0])
    enable_docker(store, monkeypatch)

    with pytest.raises(StorageError, match="will not fall back to local Docker"):
        await start_discussion(manager, project_id, session_ids)


@pytest.mark.asyncio
async def test_a_docker_run_leases_nothing_at_creation_and_writes_no_docker_record(tmp_path, monkeypatch) -> None:
    docker = FakeDocker()
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")], docker=docker
    )
    enable_code(store, monkeypatch, session_ids[0])
    enable_docker(store, monkeypatch)
    gate = asyncio.Event()
    leasing = docker.lease

    async def held_lease(*args, **kwargs):
        await gate.wait()
        return await leasing(*args, **kwargs)

    docker.lease = held_lease
    created = await start_discussion(manager, project_id, session_ids)

    assert docker.events == [] and created.docker is None
    gate.set()
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)
    assert terminal.docker is None  # read for old records, never written (P4)


@pytest.mark.asyncio
async def test_code_execution_without_docker_never_touches_the_controller(tmp_path, monkeypatch) -> None:
    docker = FakeDocker()
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")], docker=docker
    )
    enable_code(store, monkeypatch, session_ids[0])

    created = await start_discussion(manager, project_id, session_ids)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.docker is None
    assert docker.events == []


@pytest.mark.asyncio
async def test_each_code_turn_leases_and_releases_with_its_own_owner(tmp_path, monkeypatch) -> None:
    docker = FakeDocker()
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("A", "continue"), PlannedOutput("B", "continue"),
         PlannedOutput("A2", "agree"), PlannedOutput("B2", "agree")],
        docker=docker,
    )
    enable_code(store, monkeypatch, session_ids[0])
    enable_docker(store, monkeypatch)

    created = await start_discussion(manager, project_id, session_ids, max_cycles=2)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)
    await wait_released(docker)

    assert terminal.status == "converged"
    assert docker.events == ["lease", "release", "lease", "release"]  # Agent 1's two turns
    first, second = docker.owners
    assert first != second and all(owner.startswith(f"{project_id}:{session_ids[0]}:setup-") for owner in docker.owners)
    assert docker.held == set()
    assert [call["docker"] is not None for call in factory.calls] == [True, False, True, False]


@pytest.mark.asyncio
async def test_a_failed_docker_start_parks_a_resumable_run(tmp_path, monkeypatch) -> None:
    docker = FakeDocker(lease_error="limactl start delibra-0123456789 failed: boot failed")
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")], docker=docker
    )
    enable_code(store, monkeypatch, session_ids[0])
    enable_docker(store, monkeypatch)

    created = await start_discussion(manager, project_id, session_ids)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "stopped"
    assert terminal.terminal_reason.startswith("paused: Docker is unavailable: limactl start")
    assert factory.created == 0
    assert docker.events == ["lease"]

    docker.lease_error = None
    await manager.resume(project_id, created.id, max_cycles=2, turn_timeout_seconds=60)
    resumed = await wait_for_auto_terminal(manager, project_id, created.id)
    await wait_released(docker)
    assert resumed.status == "converged"
    assert docker.events == ["lease", "lease", "release"]


@pytest.mark.asyncio
async def test_stopping_a_docker_run_releases_the_vm(tmp_path, monkeypatch) -> None:
    docker = FakeDocker()
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", sleep=True), PlannedOutput("B", "agree")], docker=docker
    )
    enable_code(store, monkeypatch, session_ids[0])
    enable_docker(store, monkeypatch)

    created = await start_discussion(manager, project_id, session_ids)
    await wait_for_active_auto_key(manager, project_id, created.id)
    assert len(docker.held) == 1
    await manager.stop(project_id, created.id)
    await wait_for_auto_terminal(manager, project_id, created.id)
    await wait_released(docker)

    assert docker.events == ["lease", "release"] and docker.held == set()


@pytest.mark.asyncio
async def test_an_awaiting_download_pauses_a_non_terminal_turn(tmp_path, monkeypatch) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "continue", downloads=(request_file("https://arxiv.org/pdf/1"),)),
                   PlannedOutput("B", "agree")]
    )
    enable_code(store, monkeypatch, session_ids[0])
    enable_downloads(store)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    created = await start_discussion(manager, project_id, session_ids, max_cycles=2)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)
    assert terminal.status == "stopped"
    assert terminal.terminal_reason == "paused: Agent 1 waiting for download approval (D1)"
    assert DownloadStore(store.root).get("D1").state == "awaiting"


@pytest.mark.asyncio
async def test_a_terminal_turn_keeps_its_outcome_with_an_awaiting_download(tmp_path, monkeypatch) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "continue"),
                   PlannedOutput("B", "agree", downloads=(request_file("https://arxiv.org/pdf/1"),))]
    )
    enable_code(store, monkeypatch, session_ids[0])
    enable_downloads(store)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    created = await start_discussion(manager, project_id, session_ids, max_cycles=1)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)
    assert terminal.status != "stopped"
    assert "download approval" not in (terminal.terminal_reason or "")
    assert DownloadStore(store.root).get("D1").state == "awaiting"


@pytest.mark.asyncio
async def test_download_warnings_join_the_turn_warning(tmp_path, monkeypatch) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree", downloads=(("big.json", "x" * 20000),)),
                   PlannedOutput("B", "agree")]
    )
    enable_code(store, monkeypatch, session_ids[0])
    enable_downloads(store)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    created = await start_discussion(manager, project_id, session_ids)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)
    assert "download request big.json refused" in (terminal.discussion[0].warning or "")
    assert DownloadStore(store.root).load().requests == []


@pytest.mark.asyncio
async def test_the_turn_skills_refresh_runs_under_the_project_lock_and_skips_a_halted_run(
    tmp_path, monkeypatch
) -> None:
    import app.auto as auto_module

    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")]
    )
    sources = _skill_suite(tmp_path / "skills-src")
    enable_code(store, monkeypatch, session_ids[0])
    store.set_build_skills(sources)
    held: list[bool] = []
    real = auto_module.refresh_skill_folder

    def recorded(*args, **kwargs):
        if kwargs.get("max_index_bytes") is not None:  # the per-turn refresh
            held.append(manager.locks.project_lock(project_id).locked())
        return real(*args, **kwargs)

    monkeypatch.setattr(auto_module, "refresh_skill_folder", recorded)
    created = await start_discussion(manager, project_id, session_ids)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)
    assert held and all(held)

    held.clear()
    assert await manager._refresh_turn_skills(store, terminal) is None  # converged: halted
    stopping = store.load_auto_run(created.id)
    stopping.status, stopping.stop_requested = "discussing", True
    store.save_auto_run(stopping)
    assert await manager._refresh_turn_skills(store, stopping) is None
    assert held == []
    # Stop after this turn can still be withdrawn ("Keep going") before the
    # guard runs, so the refresh must not be skipped for it.
    graceful = store.load_auto_run(created.id)
    graceful.stop_requested, graceful.stop_after_turn = False, True
    store.save_auto_run(graceful)
    await manager._refresh_turn_skills(store, graceful)
    assert held == [True]


@pytest.mark.asyncio
async def test_an_os_error_in_the_turn_skills_refresh_becomes_the_turn_warning(
    tmp_path, monkeypatch
) -> None:
    import app.skill_folders as folders

    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "continue"), PlannedOutput("B", "agree"), PlannedOutput("A", "agree")]
    )
    sources = _skill_suite(tmp_path / "skills-src")
    store.set_chat_skills(sources[:2])
    created = await start_discussion(manager, project_id, session_ids)
    store.set_chat_skills(sources)  # changed, so the next turn's refresh rewrites
    real_rename = folders.os.rename

    def failing_rename(source, destination):
        if str(source).endswith("-staging"):
            raise OSError("rename refused")
        return real_rename(source, destination)

    monkeypatch.setattr(folders.os, "rename", failing_rename)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status in {"limit_reached", "converged"}
    warnings = [turn.warning or "" for turn in terminal.discussion]
    assert any(w.startswith("Skills were not refreshed: ") for w in warnings), warnings
    assert (store.root / "skills" / "chat").is_dir()


# --- Access requests pause and continue Auto (P2 Task 4) -----------------------------------


def _access(*items: dict, blocking: bool = True) -> tuple[tuple[str, str], ...]:
    return (("r1.json", json.dumps({"access": list(items), "blocking": blocking})),)


def _write(path: str) -> dict:
    return {"write": path, "reason": "needed"}


def _access_store(store: ProjectStore):
    from app.access_requests import RequestStore

    return RequestStore(store)


async def _resume(manager, project_id, auto_id, *, max_cycles: int = 1):
    await manager.resume(project_id, auto_id, max_cycles=max_cycles, turn_timeout_seconds=120)
    return await wait_for_auto_terminal(manager, project_id, auto_id)


@pytest.mark.asyncio
async def test_a_blocking_request_with_a_pending_item_pauses_for_the_same_speaker(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("Alpha needs a folder", access=_access(_write("corpus"))), PlannedOutput("no")]
    )
    enable_code(store, monkeypatch, session_ids[0])

    created = await start_discussion(manager, project_id, session_ids, max_cycles=2)
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert (record.status, record.terminal_reason) == ("stopped", "paused: Agent 1 needs access (R1)")
    assert record.resume_same_speaker is True and record.continuation_of == record.discussion[0].round_n
    assert factory.created == 1
    assert reconstruct_resume_cursor(record) == ResumeCursor("discussing", 1, 0)
    [request] = _access_store(store).load().requests
    assert (request.auto_run, request.cycle, request.round) == (record.number, 1, record.discussion[0].round_n)


@pytest.mark.asyncio
async def test_an_access_pause_omits_a_question_answered_mid_turn(tmp_path, monkeypatch) -> None:
    manager, _, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput(
                "Alpha needs a folder",
                access=_access(_write("corpus")),
                outbox=_outbox({"question": "Which corpus?", "blocking": True}),
                shell=_HOLD_TURN,
            ),
            PlannedOutput("no"),
        ],
        run_timeout=30,
    )
    enable_code(store, monkeypatch, session_ids[0])

    created = await start_discussion(manager, project_id, session_ids, max_cycles=2)
    await _settle_mid_turn(
        manager, store, session_ids[0], 1, lambda questions: questions.answer("Q1", "The small one")
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert (record.status, record.terminal_reason) == ("stopped", "paused: Agent 1 needs access (R1)")


@pytest.mark.asyncio
async def test_converging_on_the_requesting_turn_wins(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("Agree", "agree"), PlannedOutput("Done", "agree", access=_access(_write("corpus")))]
    )
    enable_code(store, monkeypatch, session_ids[1])

    created = await start_discussion(manager, project_id, session_ids)
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == "converged" and record.resume_same_speaker is False
    assert _access_store(store).load().requests[0].pending


@pytest.mark.asyncio
async def test_continue_after_decisions_runs_a_continuation_turn_whose_verdict_counts(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("Alpha first half", access=_access(_write("corpus"), {"host": "api.example.org",
                                                                                 "reason": "api"}),
                          shell="echo 1 > ../../../../figures/chart.txt"),
            PlannedOutput("Alpha finished", "agree"),
            PlannedOutput("Beta agrees", "agree"),
        ],
    )
    enable_code(store, monkeypatch, session_ids[0])
    created = await start_discussion(manager, project_id, session_ids)
    paused = await wait_for_auto_terminal(manager, project_id, created.id)
    requests = _access_store(store)
    requests.decide("R1", 0, "approved_agent")
    requests.decide("R1", 1, "denied")

    record = await _resume(manager, project_id, created.id)

    assert record.status == "converged", record.terminal_reason
    stopped, continued, beta = record.discussion
    assert (continued.session_id, continued.cycle, continued.position) == (session_ids[0], 1, 0)
    assert continued.continues == stopped.round_n and beta.continues is None
    assert record.continuation_of is None and record.resume_same_speaker is False
    prompt = factory.calls[1]["message"]
    # What the user decided comes after the request it belongs to (AP1).
    assert prompt.index("Chart the data") < prompt.index("Take your turn") < prompt.index("Your access request R1 was decided: ")
    assert '"corpus" (write): approved for this agent' in prompt and '"api.example.org" (host): denied' in prompt
    # The stopped turn's own words could name another request: they stay in the untrusted file.
    material = factory.calls[1]["material"].decode("utf-8")
    assert "Alpha first half" not in prompt and "figures/chart.txt" not in prompt
    started = store.load_session(session_ids[0]).rounds[0].started_at
    last = material[material.rindex(f"## The turn you continue: {started} round 1"):]
    assert material.count("Alpha first half") == 1  # not a discussion entry as well
    assert last.split("\n", 1)[0].endswith("— UNTRUSTED MATERIAL")
    assert "Alpha first half" in last and "- figures/chart.txt (created)" in last
    assert store.project_path / "corpus" in factory.calls[1]["coding"].write_dirs
    assert [item.status for item in requests.load().find("R1").items] == ["approved_agent", "denied"]
    assert paused.discussion[0].verdict == "continue"


@pytest.mark.asyncio
async def test_a_batch_that_created_a_default_root_continues_at_once(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Need data", access=_access(_write("data"))), PlannedOutput("Wrote data", "agree"),
         PlannedOutput("Beta", "agree")],
    )
    enable_code(store, monkeypatch, session_ids[0])

    created = await start_discussion(manager, project_id, session_ids)
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == "converged", record.terminal_reason
    assert factory.created == 3 and (store.project_path / "data").is_dir()
    assert '\n\nYour access request R1 was decided: "data" (write): A default root' in factory.calls[1]["message"]
    assert store.project_path / "data" in factory.calls[1]["coding"].write_dirs
    assert record.discussion[1].continues == record.discussion[0].round_n


@pytest.mark.asyncio
async def test_a_batch_that_changed_no_access_does_not_continue(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Need figures", "agree", access=_access(_write("figures"), _write(".git/x"))),
         PlannedOutput("Beta", "agree")],
    )
    enable_code(store, monkeypatch, session_ids[0])

    created = await start_discussion(manager, project_id, session_ids)
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == "converged" and factory.created == 2
    assert [turn.session_id for turn in record.discussion] == session_ids
    assert [item.status for item in _access_store(store).load().requests[0].items] == ["auto_approved", "auto_denied"]


@pytest.mark.asyncio
async def test_a_third_blocking_request_in_a_cycle_pauses_with_the_limit_and_resumes_with_the_next_speaker(
    tmp_path, monkeypatch
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [
            PlannedOutput("one", access=_access(_write("data"))),
            PlannedOutput("two", access=_access(_write("tmp"))),
            PlannedOutput("three", access=_access(_write("notebooks"))),
            PlannedOutput("Beta", "agree"),
        ],
    )
    enable_code(store, monkeypatch, session_ids[0])

    created = await start_discussion(manager, project_id, session_ids, max_cycles=2)
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert (record.status, record.terminal_reason) == ("stopped", "paused: Agent 1 asked for access 3 times in cycle 1")
    assert factory.created == 3 and record.resume_same_speaker is False and record.continuation_of is None
    assert reconstruct_resume_cursor(record) == ResumeCursor("discussing", 1, 1)
    resumed = await _resume(manager, project_id, created.id, max_cycles=1)
    assert "Your access request" not in factory.calls[3]["message"]
    assert resumed.discussion[-1].session_id == session_ids[1]


@pytest.mark.asyncio
async def test_a_non_blocking_request_never_pauses(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("A", "agree", access=_access(_write("corpus"), blocking=False)), PlannedOutput("B", "agree")],
    )
    enable_code(store, monkeypatch, session_ids[0])

    created = await start_discussion(manager, project_id, session_ids)
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == "converged" and factory.created == 2
    assert _access_store(store).load().requests[0].pending


@pytest.mark.asyncio
async def test_a_blocking_question_and_access_pause_together_for_the_same_speaker(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("A", access=_access(_write("corpus")),
                       outbox=_outbox({"question": "Which source?", "blocking": True})),
         PlannedOutput("no")],
    )
    enable_code(store, monkeypatch, session_ids[0])

    created = await start_discussion(manager, project_id, session_ids, max_cycles=2)
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.terminal_reason == "paused: Agent 1 needs input (Q1) and access (R1)"
    assert record.resume_same_speaker is True
    assert reconstruct_resume_cursor(record) == ResumeCursor("discussing", 1, 0)



@pytest.mark.asyncio
async def test_blocking_access_pauses_even_with_blocking_questions_not_pausing(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("A", access=_access(_write("corpus")),
                       outbox=_outbox({"question": "Which source?", "blocking": True})),
         PlannedOutput("no")],
    )
    enable_code(store, monkeypatch, session_ids[0])

    created = await manager.create(
        project_id, topic="Chart the data", participant_ids=session_ids, agreement_policy="all_agree",
        max_cycles=2, preparation_enabled=False, pause_on_blocking_questions=False,
    )
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    # An undecided access item cannot be assumed (user decision); the question part
    # of the reason follows the option, so only the access part is named.
    assert (record.status, record.terminal_reason) == ("stopped", "paused: Agent 1 needs access (R1)")
    assert record.resume_same_speaker is True


@pytest.mark.asyncio
async def test_an_access_pause_wakes_the_pages_request_lists(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("A", access=_access(_write("corpus"))), PlannedOutput("no")],
    )
    enable_code(store, monkeypatch, session_ids[0])
    published: list[str] = []
    manager.downloads = __import__("types").SimpleNamespace(publish=published.append)
    monkeypatch.setattr(manager, "_download_policy", lambda store: None)  # no download turns here

    created = await start_discussion(manager, project_id, session_ids, max_cycles=2)
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.terminal_reason == "paused: Agent 1 needs access (R1)"
    # Continue depends on the pause, which changes no request: the stream must wake.
    assert published and published[-1] == project_id


@pytest.mark.asyncio
async def test_a_participant_blocked_by_the_removed_folder_check_takes_its_turns(tmp_path: Path) -> None:
    # The fail-closed block was removed (user decision 2026-12-03).
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("Alpha"), PlannedOutput("Beta")],
    )
    path = store.session_dir(session_ids[0]) / "config.json"
    data = json.loads(path.read_text())
    data["check_block"] = {"root": "figures", "reason": "permission denied", "at": "2026-12-03T00:00:00Z"}
    path.write_text(json.dumps(data))

    created = await manager.create(project_id, topic="Discussion", participant_ids=session_ids,
                                   agreement_policy="all_agree", max_cycles=1, preparation_enabled=False)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert not terminal.terminal_reason or "blocked" not in terminal.terminal_reason
    assert len(terminal.discussion) == 2 and factory.created == 2


# --- Ubuntu U1: Linux research admission and the effective capability ------------


def _auto_on_linux(monkeypatch, admission) -> None:
    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    converter_not_qualified(monkeypatch)
    monkeypatch.setattr("app.platform_support.linux_research_admission", admission)


async def _admit_all(provider, version, **_kw):
    return None


@pytest.mark.asyncio
async def test_on_linux_auto_creation_refuses_an_unqualified_participant(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(tmp_path, [PlannedOutput("unused")])
    config = store.load_session(session_ids[1])
    config.agent = "codex"
    store.save_session(config)
    monkeypatch.setattr(AutoManager, "_build_version", fake_build_version(lambda agent: "1"))
    seen: list[str] = []

    async def refuse_codex(provider, version, **_kw):
        seen.append(provider)
        return "Codex is not qualified on this system: no evidence" if provider == "codex" else None

    _auto_on_linux(monkeypatch, refuse_codex)
    with pytest.raises(StorageError, match="Agent 2: Codex is not qualified on this system"):
        await start_discussion(manager, project_id, session_ids)
    assert sorted(seen) == ["codex", "fake"]
    assert store.active_auto_run_id() is None and factory.created == 0


@pytest.mark.asyncio
async def test_on_linux_a_code_enabled_auto_run_takes_no_docker_lease(tmp_path, monkeypatch) -> None:
    docker = FakeDocker()
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("A", "continue"), PlannedOutput("B", "continue"),
         PlannedOutput("C", "agree"), PlannedOutput("D", "agree")],
        docker=docker,
    )
    enable_code(store, monkeypatch, session_ids[0])
    enable_docker(store, monkeypatch)
    _auto_on_linux(monkeypatch, _admit_all)

    created = await start_discussion(manager, project_id, session_ids)
    stopped = await wait_for_auto_terminal(manager, project_id, created.id)
    assert stopped.status == "limit_reached"
    await manager.resume(project_id, created.id, max_cycles=2, turn_timeout_seconds=120)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)

    assert terminal.status == "converged" and factory.created == 4
    assert docker.events == []
    assert all(call["coding"] is None and call["docker"] is None for call in factory.calls)


@pytest.mark.asyncio
async def test_on_linux_auto_resume_refuses_an_unqualified_participant(tmp_path, monkeypatch) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "continue"), PlannedOutput("B", "continue")]
    )
    monkeypatch.setattr(AutoManager, "_build_version", fake_build_version(lambda agent: "1"))
    _auto_on_linux(monkeypatch, _admit_all)
    created = await start_discussion(manager, project_id, session_ids)
    await wait_for_auto_terminal(manager, project_id, created.id)

    async def refuse(provider, version, **_kw):
        return "Claude is not qualified on this system: CLI 9.0.0 is not 2.1.322 or a newer release of that major"

    _auto_on_linux(monkeypatch, refuse)
    with pytest.raises(StorageError, match="Agent 1: Claude is not qualified on this system"):
        await manager.resume(project_id, created.id, max_cycles=2, turn_timeout_seconds=120)
    assert store.load_auto_run(created.id).status == "limit_reached" and factory.created == 2


@pytest.mark.asyncio
async def test_on_linux_a_discussion_turn_gets_no_convert_note(tmp_path, monkeypatch) -> None:
    # Ubuntu U1: `convert` stays saved (on by default); the converter cannot run on Linux.
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")]
    )
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    _auto_on_linux(monkeypatch, _admit_all)
    created = await manager.create(
        project_id, topic="Discuss the report", participant_ids=session_ids,
        agreement_policy="all_agree", max_cycles=1, preparation_enabled=False,
    )
    await wait_for_auto_terminal(manager, project_id, created.id)

    assert factory.calls and all("convert/requests" not in str(call["prompt"]) for call in factory.calls)
    assert store.coding_policy().downloads.convert is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["build_command", "cancel"])
async def test_a_discussion_turn_that_fails_before_it_registers_releases_its_lease(
    tmp_path, monkeypatch, failure
) -> None:
    docker = FakeDocker()
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")], docker=docker
    )
    enable_code(store, monkeypatch, session_ids[0])
    enable_docker(store, monkeypatch)

    def broken(config):
        if failure == "cancel":
            raise asyncio.CancelledError
        raise StorageError("argv could not be built")

    manager.runner.adapter_factory = broken
    created = await start_discussion(manager, project_id, session_ids)
    driver = manager._tasks[(project_id, created.id)]
    await asyncio.wait({driver}, timeout=5)

    assert docker.events[:1] == ["lease"]
    assert docker.held == set()
    assert not manager.runner._active


@pytest.mark.asyncio
async def test_codex_auto_start_and_resume_with_blocked_bwrap(tmp_path, monkeypatch, blocked_codex) -> None:
    manager, factory, project, sessions, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("A", "continue"), PlannedOutput("B", "continue"),
                   PlannedOutput("C", "agree"), PlannedOutput("D", "agree")],
    )
    for session in sessions:
        config = store.load_session(session)
        config.agent = "codex"
        store.save_session(config)

    async def version(agent: str) -> str:
        return "codex-cli 0.175.0"

    monkeypatch.setattr(manager, "_build_version", version)
    monkeypatch.setattr(manager.runner, "cli_version", version)
    with pytest.raises(StorageError) as error:
        await start_discussion(manager, project, sessions)
    assert blocked_codex.BWRAP_BLOCKED in str(error.value)
    blocked_codex.configure_sandbox_off(("codex",), False)
    manager.settings.codex_home.mkdir(mode=0o700)
    (manager.settings.codex_home / "auth.json").write_text("{}")
    created = await start_discussion(manager, project, sessions)
    assert (await wait_for_auto_terminal(manager, project, created.id)).status == "limit_reached"
    await manager.resume(project, created.id, max_cycles=2, turn_timeout_seconds=120)
    assert (await wait_for_auto_terminal(manager, project, created.id)).status == "converged"
    assert factory.created == 4


# ------------------------------------------------------------------ MCP step 1 (ask_user)


def qualify_for_mcp(monkeypatch, provider: str) -> None:
    """Agent ``provider`` qualifies for MCP on this host at CLI version 1.0.0."""
    monkeypatch.setattr("app.request_channels.MCP_QUALIFIED", {(provider, "macos"): "1.0.0"})
    monkeypatch.setattr("app.request_channels.host_key", lambda host=None: "macos")
    monkeypatch.setattr("app.request_channels.read_request_channels", lambda home: {provider: "mcp"})

    async def version(self, agent):
        return "1.0.0"

    monkeypatch.setattr("app.runner.RunManager.cli_version", version)


@pytest.fixture
def mcp_for_fake(monkeypatch):
    """Participant agent "fake-mcp" qualifies for MCP; "fake" keeps files."""
    qualify_for_mcp(monkeypatch, "fake-mcp")


@pytest_asyncio.fixture
async def mcp_service():
    service = McpService()
    await service.start()
    try:
        yield service
    finally:
        await service.stop()


async def late_call(url: str) -> httpx.Response:
    async with httpx.AsyncClient() as http:
        return await http.post(url, json={
            "jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "ask_user", "arguments": {
                "request_id": "late", "question": "Late?", "assumption": "", "blocking": False}}})


@pytest.mark.asyncio
async def test_mixed_channels_ask_into_one_store_with_one_id_sequence(tmp_path, mcp_service, mcp_for_fake) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("first", mcp_calls=(
            {"request_id": "q1", "question": "Over MCP?", "assumption": "yes", "blocking": False},)),
         PlannedOutput("second", outbox=_outbox({"question": "Over files?"}))],
        agents=("fake-mcp", "fake"), mcp=mcp_service,
    )
    _, terminal = await _one_cycle(manager, project_id, session_ids, max_cycles=1)
    questions = QuestionStore(store.root, 50).load().questions
    assert [(q.id, q.question, q.asked_by) for q in questions] == [
        ("Q1", "Over MCP?", session_ids[0]), ("Q2", "Over files?", session_ids[1])]
    assert terminal.discussion[0].asked == ["Q1"] and terminal.discussion[1].asked == ["Q2"]
    assert "ask_user" in factory.calls[0]["prompt"] and "/questions/outbox" not in factory.calls[0]["prompt"]
    assert "/questions/outbox" in factory.calls[1]["prompt"]
    assert factory.calls[0]["mcp"].tools == ("ask_user", "mark_notes_read") and "mcp" not in factory.calls[1]
    assert not terminal.discussion[0].warning  # healthy: initialized, listed, one call


@pytest.mark.asyncio
async def test_an_unqualified_version_uses_files_and_says_why(tmp_path, mcp_service, mcp_for_fake, monkeypatch) -> None:
    async def old(self, agent):
        return "0.9.0"

    monkeypatch.setattr("app.runner.RunManager.cli_version", old)
    manager, factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path, [PlannedOutput("one"), PlannedOutput("two")],
        agents=("fake-mcp", "fake"), mcp=mcp_service)
    _, terminal = await _one_cycle(manager, project_id, session_ids, max_cycles=1)
    assert "mcp" not in factory.calls[0]
    assert "0.9.0 is not qualified" in terminal.discussion[0].warning


@pytest.mark.asyncio
async def test_a_turn_that_never_initializes_warns(tmp_path, mcp_service, mcp_for_fake) -> None:
    manager, factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path, [PlannedOutput("one"), PlannedOutput("two")],  # mcp_calls None: no initialize
        agents=("fake-mcp", "fake"), mcp=mcp_service)
    _, terminal = await _one_cycle(manager, project_id, session_ids, max_cycles=1)
    assert "mcp" in factory.calls[0]
    assert "Delibra tools were unavailable in this turn" in terminal.discussion[0].warning


@pytest.mark.asyncio
async def test_a_blocking_mcp_question_pauses_like_a_file_question(tmp_path, mcp_service, mcp_for_fake) -> None:
    manager, factory, project_id, session_ids, _ = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Alpha", mcp_calls=(
            {"request_id": "q1", "question": "Deploy where?", "assumption": "", "blocking": True},)),
         PlannedOutput("must not run")],
        agents=("fake-mcp", "fake"), mcp=mcp_service,
    )
    _, terminal = await _one_cycle(manager, project_id, session_ids, max_cycles=2)
    assert terminal.status == "stopped"
    assert terminal.terminal_reason == "paused: Agent 1 needs input (Q1)"
    assert factory.created == 1


@pytest.mark.asyncio
async def test_a_late_call_during_runner_finalization_is_refused(
    tmp_path, mcp_service, mcp_for_fake, monkeypatch
) -> None:
    # Hold the runner's finalization after the CLI exits, then call the turn's URL.
    held, release = asyncio.Event(), asyncio.Event()
    real = RunManager._finalize  # runs after the CLI exited and after the runner closed the turn
    async def hold(self, *args, **kwargs):
        held.set()
        await release.wait()
        return await real(self, *args, **kwargs)
    monkeypatch.setattr(RunManager, "_finalize", hold)
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("one", mcp_calls=()), PlannedOutput("two")],
        agents=("fake-mcp", "fake"), mcp=mcp_service)
    run = asyncio.create_task(_one_cycle(manager, project_id, session_ids, max_cycles=1))
    await asyncio.wait_for(held.wait(), 10)
    reply = await late_call(factory.calls[0]["mcp"].url)
    release.set()
    await run
    assert reply.status_code == 404 and reply.json()["error"]["code"] == -32001
    assert QuestionStore(store.root, 50).load().questions == []


@pytest.mark.asyncio
async def test_calls_stop_when_the_cli_exits_even_if_a_child_holds_stdout(tmp_path, mcp_service, mcp_for_fake) -> None:
    # fake_cli mode exit-leaving-child: a child sleeping 1.5 s holds stdout; init and result,
    # exit 0. The test posts one call while the child still holds the pipe.
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("one", failure_mode="exit-leaving-child"), PlannedOutput("two")],
        agents=("fake-mcp", "fake"), mcp=mcp_service)
    run = asyncio.create_task(_one_cycle(manager, project_id, session_ids, max_cycles=1))
    for _ in range(100):
        if factory.calls and "mcp" in factory.calls[0]:
            break
        await asyncio.sleep(0.05)
    # The leader has exited; the child still holds stdout (no-interval case: Task 2's unit test, R3 B3).
    await asyncio.sleep(1.0)
    reply = await late_call(factory.calls[0]["mcp"].url)
    await run
    assert reply.status_code == 404 and reply.json()["error"]["code"] == -32001
    assert QuestionStore(store.root, 50).load().questions == []


@pytest.mark.asyncio
async def test_the_url_expires_when_setup_fails_after_launch(tmp_path, mcp_service, mcp_for_fake, monkeypatch) -> None:
    manager, factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path, [PlannedOutput("one", sleep=True), PlannedOutput("two")],
        agents=("fake-mcp", "fake"), mcp=mcp_service)
    def boom(*args, **kwargs):
        raise RuntimeError("status publication failed")
    monkeypatch.setattr(manager, "publish_current_status", boom)
    with contextlib.suppress(Exception):
        await _one_cycle(manager, project_id, session_ids, max_cycles=1)
    url = factory.calls[0]["mcp"].url
    async with httpx.AsyncClient() as http:
        reply = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert reply.status_code == 404


@pytest.mark.asyncio
async def test_listener_loss_while_waiting_for_locks_uses_files(
    tmp_path, mcp_service, mcp_for_fake, monkeypatch
) -> None:
    manager, factory, project_id, session_ids, _store = auto_manager_fixture(
        tmp_path, [PlannedOutput("one"), PlannedOutput("two")],
        agents=("fake-mcp", "fake"), mcp=mcp_service)
    # The pre-lock choice says MCP; the listener is gone by registration (R2 B8: this test
    # must reach the recheck, not an unavailable listener from the outset).
    monkeypatch.setattr("app.request_channels.turn_channel",
                        lambda *args, **kwargs: request_channels.ChannelChoice("mcp"))
    await mcp_service.stop()
    _, terminal = await _one_cycle(manager, project_id, session_ids, max_cycles=1)
    assert "mcp" not in factory.calls[0]
    assert "listener is not running" in terminal.discussion[0].warning
    assert "/questions/outbox" in factory.calls[0]["prompt"]


@pytest.mark.asyncio
async def test_a_refused_claude_turn_ends_the_run_and_saves_nothing(tmp_path, mcp_service, monkeypatch) -> None:
    # Agent name "claude" so verify_init is on; the adapter is still the recording fake.
    qualify_for_mcp(monkeypatch, "claude")
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("one", failure_mode="refuse-then-ask", mcp_calls=(
            {"request_id": "q1", "question": "Leak?", "assumption": "", "blocking": False},)),
         PlannedOutput("two")],
        agents=("claude", "fake"), mcp=mcp_service)
    _, terminal = await _one_cycle(manager, project_id, session_ids, max_cycles=1)
    assert terminal.status == "error"
    assert QuestionStore(store.root, 50).load().questions == []


# ------------------------------------------------------------------ MCP step 2 (downloads, conversions)
class BudgetStubFetcher:
    """StubFetcher that charges the run budget it is given (round 2, F12)."""

    def __init__(self):
        self.reserved: list[int] = []
        self.keys: set[str] = set()

    async def fetch(self, url, *, check_first, project_root, folder, filename, request_id, budget, on_type=None, expected=None):
        self.reserved.append(await budget.reserve(3))
        self.keys.add(budget.budget_key)
        return FetchResult(url, f"{folder}/a.org/{request_id}.pdf", "ab" * 32, 3, "pdf")


@pytest.mark.asyncio
async def test_mixed_channels_request_downloads_into_one_store(tmp_path, mcp_service, mcp_for_fake, monkeypatch) -> None:
    from app.download_manager import DownloadManager
    from app.download_store import DownloadStore

    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("first", mcp_calls=({"__tool": "request_download", "request_id": "r1",
                                            "url": "https://arxiv.org/pdf/1", "purpose": "p"},)),
         PlannedOutput("second", downloads=(request_file("https://arxiv.org/pdf/2"),))],
        agents=("fake-mcp", "fake"), mcp=mcp_service)
    enable_downloads(store, approval="automatic")  # manual would pause the run at D1
    monkeypatch.setattr("app.download_tools.TURN_MAX_REQUESTS", 1)    # a shared per-turn counter
    monkeypatch.setattr("app.download_manager.TURN_MAX_REQUESTS", 1)  # would refuse the second
    fetcher = BudgetStubFetcher()
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=fetcher)
    _, terminal = await _one_cycle(manager, project_id, session_ids, max_cycles=1)
    await manager.downloads.idle()
    records = DownloadStore(store.root).load().requests
    assert [(r.id, r.agent) for r in records] == [("D1", session_ids[0]), ("D2", session_ids[1])]
    assert {r.state for r in records} == {"downloaded"}
    key = str(terminal.number)
    assert records[0].budget_key == records[1].budget_key == key  # one run budget
    assert fetcher.reserved == [3, 3] and fetcher.keys == {key}
    assert DownloadStore(store.root).load().run_bytes[key] == 6
    assert factory.calls[0]["mcp"].tools == (
        "ask_user", "mark_notes_read", "request_download", "request_conversion")
    assert "downloads/requests" not in factory.calls[0]["prompt"] and "downloads/requests" in factory.calls[1]["prompt"]
    assert not terminal.discussion[0].warning
    workspace = store.workspace_dir(session_ids[0])
    assert json.loads((workspace / "downloads" / "status.json").read_text())["requests"][0]["request"] == "r1"


@pytest.mark.asyncio
async def test_an_auto_tools_turn_has_its_status_views_before_launch(tmp_path, mcp_service, mcp_for_fake) -> None:
    from app.download_manager import DownloadManager

    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("one", mcp_calls=()), PlannedOutput("two")],
        agents=("fake-mcp", "fake"), mcp=mcp_service)
    enable_downloads(store, convert=True)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    seen = []
    workspace = store.workspace_dir(session_ids[0])
    factory.on_call = lambda index: seen.append(
        (workspace / "convert" / "status.json").is_file() and (workspace / "downloads" / "status.json").is_file()
        and not (workspace / "downloads" / "requests").exists()) if index == 0 else None
    await _one_cycle(manager, project_id, session_ids, max_cycles=1)
    assert seen == [True] and "mcp" in factory.calls[0]


@pytest.mark.asyncio
async def test_auto_listener_loss_before_the_decision_uses_files(tmp_path, mcp_service, mcp_for_fake, monkeypatch) -> None:
    from app import request_channels
    from app.download_manager import DownloadManager

    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("one"), PlannedOutput("two")], agents=("fake-mcp", "fake"), mcp=mcp_service)
    enable_downloads(store, convert=True)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    # The pre-lock choice says MCP; the listener is gone by the in-lock decision.
    monkeypatch.setattr("app.request_channels.turn_channel",
                        lambda *args, **kwargs: request_channels.ChannelChoice("mcp"))
    await mcp_service.stop()
    _, terminal = await _one_cycle(manager, project_id, session_ids, max_cycles=1)
    assert "mcp" not in factory.calls[0]
    assert "/convert/requests/" in factory.calls[0]["prompt"] and "request_conversion" not in factory.calls[0]["prompt"]
    assert "listener is not running" in terminal.discussion[0].warning


@pytest.mark.asyncio
async def test_a_files_save_while_auto_waits_wins(tmp_path, mcp_service, mcp_for_fake, monkeypatch) -> None:
    # Round 3, F15: the setting is read again inside the setup lock.
    channels = {"fake-mcp": "mcp"}
    monkeypatch.setattr("app.request_channels.read_request_channels", lambda home: dict(channels))
    real = request_channels.turn_channel

    def decided_then_saved(*args, **kwargs):
        choice = real(*args, **kwargs)  # the pre-lock decision: MCP
        channels["fake-mcp"] = "files"  # the user saves Files while the turn waits for the locks
        return choice

    monkeypatch.setattr("app.request_channels.turn_channel", decided_then_saved)
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("one"), PlannedOutput("two")], agents=("fake-mcp", "fake"), mcp=mcp_service)
    _, terminal = await _one_cycle(manager, project_id, session_ids, max_cycles=1)
    assert "mcp" not in factory.calls[0] and mcp_service._turns == {}
    assert not terminal.discussion[0].warning


@pytest.mark.asyncio
async def test_a_failed_start_ends_the_download_turn(tmp_path, mcp_service, mcp_for_fake, monkeypatch) -> None:
    from app.download_manager import DownloadManager

    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("one"), PlannedOutput("two")], agents=("fake-mcp", "fake"), mcp=mcp_service)
    enable_downloads(store, convert=True)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    begun = []
    real_begin = manager.downloads.begin_turn
    monkeypatch.setattr(manager.downloads, "begin_turn", lambda turn: begun.append(turn) or real_begin(turn))

    async def refuse(*args, **kwargs):
        raise StorageError("could not start")

    monkeypatch.setattr(manager.runner, "start_auto_locked", refuse)
    with contextlib.suppress(Exception):
        await _one_cycle(manager, project_id, session_ids, max_cycles=1)
    assert begun and manager.downloads._turns == {} and mcp_service._turns == {}


@pytest.mark.asyncio
async def test_a_question_only_tools_turn_clears_and_scans_both_spools(tmp_path, mcp_service, mcp_for_fake) -> None:
    # Round 3, F10: both features off; the turn still offers ask_user over MCP.
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("one", mcp_calls=(), shell="mkdir -p convert/requests && echo {} > convert/requests/c1.json"),
         PlannedOutput("two")],
        agents=("fake-mcp", "fake"), mcp=mcp_service)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=False, convert=False)
    store.replace_coding_policy(policy)
    stale = store.workspace_dir(session_ids[0]) / "downloads" / "requests"
    stale.mkdir(parents=True)
    (stale / "d9.json").write_text("{}")
    _, terminal = await _one_cycle(manager, project_id, session_ids, max_cycles=1)
    assert factory.calls[0]["mcp"].tools == ("ask_user", "mark_notes_read")
    assert not stale.exists()
    assert terminal.discussion[0].warning == (
        "convert request files were ignored: this turn used Delibra's tools (c1.json)")


async def _parked(tmp_path: Path, verdicts: list[str], policy: str, threshold: int | None, more: list[str]):
    """Three agents, one plain first cycle, then `verdicts` in cycle 2, stopped there; `more` comes after."""

    outputs = [PlannedOutput(f"one {i}", "continue") for i in range(3)]
    outputs += [PlannedOutput(f"two {i}", verdict) for i, verdict in enumerate(verdicts)]
    outputs += [PlannedOutput("failed", provider_error=True)] if len(verdicts) < 3 else []
    outputs += [PlannedOutput(f"more {i}", verdict) for i, verdict in enumerate(more)]
    manager, _factory, project_id, ids, store = auto_manager_fixture(tmp_path, outputs, participants=3)
    created = await manager.create(
        project_id, topic="T", participant_ids=ids, agreement_policy=policy, agreement_threshold=threshold,
        max_cycles=2, preparation_enabled=False)
    record = await wait_for_auto_terminal(manager, project_id, created.id)
    assert record.status == "error" and record.next_participant == len(verdicts)
    return manager, project_id, created.id, store


@pytest.mark.asyncio
@pytest.mark.parametrize(("before", "after", "next_verdict", "stops"), [
    (("all_agree", None), ("first_agree", None), "agree", True),
    (("all_agree", None), ("first_agree", None), "continue", False),  # already met, but the newest objects
    (("all_agree", None), ("n_agree", 2), "agree", True),
    (("n_agree", 3), ("n_agree", 1), "agree", True),
    (("n_agree", 3), ("n_agree", 1), "continue", False),
    (("n_agree", 3), ("first_agree", None), "agree", True),
    (("n_agree", 3), ("all_agree", None), "agree", True),
    (("all_agree", None), ("n_agree", 3), "continue", False),
])
async def test_a_new_choice_counts_the_votes_already_in_the_cycle(
    tmp_path: Path, before, after, next_verdict: str, stops: bool
) -> None:
    manager, project_id, auto_id, store = await _parked(tmp_path, ["agree", "agree"], *before, [next_verdict])
    await manager.resume(project_id, auto_id, max_cycles=2, turn_timeout_seconds=60,
                         agreement_policy=after[0], agreement_threshold=after[1])
    record = await wait_for_auto_terminal(manager, project_id, auto_id)
    assert record.status == ("converged" if stops else "limit_reached")
    assert (record.agreement_policy, record.agreement_threshold) == after
    assert store.load_auto_run(auto_id).resumptions[-1].agreement_policy == after[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("after", "more", "status"), [
    (("all_agree", None), ["agree", "agree"], "limit_reached"),  # the first speaker of the cycle did not
    (("n_agree", 2), ["agree", "agree"], "converged"),
    (("n_agree", 2), ["agree", "continue"], "limit_reached"),
])
async def test_one_agrees_can_become_stricter_mid_cycle(tmp_path: Path, after, more: list[str], status: str) -> None:
    manager, project_id, auto_id, _store = await _parked(tmp_path, ["continue"], "first_agree", None, more)
    await manager.resume(project_id, auto_id, max_cycles=2, turn_timeout_seconds=60,
                         agreement_policy=after[0], agreement_threshold=after[1])
    record = await wait_for_auto_terminal(manager, project_id, auto_id)
    assert record.status == status and len(record.discussion) == 6


@pytest.mark.asyncio
async def test_the_choice_survives_a_quota_pause(tmp_path: Path) -> None:
    manager, _factory, project_id, ids, store = auto_manager_fixture(tmp_path, [
        PlannedOutput("quota", failure_mode="quota-stderr"),
        PlannedOutput("one", "agree"), PlannedOutput("two", "agree")])
    created = await manager.create(project_id, topic="T", participant_ids=ids, agreement_policy="n_agree",
                                   agreement_threshold=2, max_cycles=1, preparation_enabled=False)
    paused = await wait_for_auto_terminal(manager, project_id, created.id)
    assert paused.status == "stopped" and store.load_auto_run(created.id).agreement_threshold == 2
    # No choice sent, as the access panel's Continue does.
    await manager.resume(project_id, created.id, max_cycles=1, turn_timeout_seconds=60)
    record = await wait_for_auto_terminal(manager, project_id, created.id)
    assert record.status == "converged" and record.terminal_reason == "2 of 2 participants agreed"


@pytest.mark.asyncio
async def test_a_resume_without_a_choice_keeps_the_saved_one(tmp_path: Path) -> None:
    manager, project_id, auto_id, _store = await _parked(tmp_path, ["agree"], "n_agree", 2, ["agree"])
    await manager.resume(project_id, auto_id, max_cycles=2, turn_timeout_seconds=60)
    record = await wait_for_auto_terminal(manager, project_id, auto_id)
    assert (record.agreement_policy, record.agreement_threshold) == ("n_agree", 2)
    assert record.terminal_reason == "2 of 3 participants agreed"


@pytest.mark.parametrize(("policy", "digest"), [
    ("first_agree", "e3d3c41e41d417f298a4f5b30bc104a7becb2d773ddeffec7bb078228d0da610"),
    ("all_agree", "16644f78bf3beb1a78d5e6224e1feaaf3e86978926238d6aa8111f657bbec905"),
])
def test_records_without_a_threshold_are_saved_byte_for_byte_as_before(policy: str, digest: str) -> None:
    """The digests are of the same record written at deb7ab40, before N agree existed."""

    record = _resume_record(status="stopped", current_cycle=1, next_participant=0)
    record.agreement_policy = policy
    record.resumptions = [
        AutoResumption("2026-09-06T01:00:00Z", "stopped", 4, 60),
        AutoResumption("2026-09-06T02:00:00Z", "error", 5, 60, skills_recorded=True),
    ]
    saved = json.dumps(record.to_dict())
    assert sha256(saved.encode()).hexdigest() == digest
    assert json.dumps(AutoRunRecord.from_dict(json.loads(saved)).to_dict()) == saved


@pytest.mark.parametrize("change", [
    {"agreement_policy": "n_agree"}, {"agreement_policy": "n_agree", "agreement_threshold": 9},
    {"agreement_threshold": 1},
])
def test_an_inconsistent_agreement_choice_is_refused_at_load(change) -> None:
    data = _resume_record(status="stopped", current_cycle=1, next_participant=0).to_dict() | change
    with pytest.raises(OwnershipError):
        ProjectStore._validate_auto_record(AutoRunRecord.from_dict(data), "p" * 32)


@pytest.mark.parametrize("choice", [
    {"agreement_policy": "n_agree"}, {"agreement_policy": "n_agree", "agreement_threshold": 9},
    {"agreement_policy": "all_agree", "agreement_threshold": 1}, {"agreement_threshold": 1},
])
def test_an_inconsistent_choice_in_a_resumption_is_refused_at_load(choice) -> None:
    record = _resume_record(status="stopped", current_cycle=1, next_participant=0)
    record.resumptions = [AutoResumption("2026-09-06T01:00:00Z", "stopped", 3, 60)]
    data = record.to_dict()
    data["resumptions"][0] |= choice
    with pytest.raises(OwnershipError):
        ProjectStore._validate_auto_record(AutoRunRecord.from_dict(data), "p" * 32)


def test_a_boolean_threshold_is_refused_when_read() -> None:
    data = _resume_record(status="stopped", current_cycle=1, next_participant=0).to_dict()
    choice = {"agreement_policy": "n_agree", "agreement_threshold": True}
    with pytest.raises((TypeError, ValueError)):
        AutoRunRecord.from_dict(data | choice)
    record = _resume_record(status="stopped", current_cycle=1, next_participant=0)
    record.resumptions = [AutoResumption("2026-09-06T01:00:00Z", "stopped", 3, 60)]
    data = record.to_dict()
    data["resumptions"][0] |= choice
    with pytest.raises((TypeError, ValueError)):
        AutoRunRecord.from_dict(data)


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_a_note_marked_by_tool_is_delivered_only_when_the_turn_completes(
    tmp_path: Path, mcp_service, mcp_for_fake, fails: bool
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Alpha", failure_mode="mcp-ask-fail" if fails else None, mcp_calls=(
            {"__tool": "mark_notes_read", "request_id": "m1", "notes": ["N1"]},)), PlannedOutput("Beta")],
        agents=("fake-mcp", "fake"), mcp=mcp_service,
    )
    notes = NoteStore(store.root)
    created = await manager.create(
        project_id, topic="Notes", participant_ids=session_ids, agreement_policy="all_agree",
        max_cycles=1, preparation_enabled=False)
    notes.add("Prefer SQLite", auto_run=created.number)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)
    [note] = notes.load().notes
    assert note.marked_by == [session_ids[0]]
    if fails:
        assert (note.status, note.delivered_to) == ("pending", [])
    else:
        assert terminal.discussion[0].notes_marked == ["N1"] and note.status == "delivered"
    assert "mark_notes_read" in factory.calls[0]["prompt"] and "notes-read.json" not in factory.calls[0]["prompt"]


@pytest.mark.asyncio
async def test_a_turn_start_copy_limits_what_a_tools_turn_can_mark(tmp_path: Path, mcp_service, mcp_for_fake) -> None:
    """N9: a note posted after the copy was made is unknown to the tool and to the marks file."""

    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [PlannedOutput("Alpha"), PlannedOutput("Beta", notes_read='{"read": ["N1", "N2"]}', mcp_calls=(
            {"__tool": "mark_notes_read", "request_id": "m1", "notes": ["N1", "N2"]},))],
        agents=("fake", "fake-mcp"), mcp=mcp_service, project_dir_name="pro,ject",
    )
    notes = NoteStore(store.root)
    # Each note is posted once that turn's copy exists: N1 is in Beta's copy, N2 is not.
    factory.on_call = lambda index: notes.add(f"note {index + 1}", auto_run=1)
    created = await manager.create(
        project_id, topic="Notes", participant_ids=session_ids, agreement_policy="all_agree",
        max_cycles=1, preparation_enabled=False)
    terminal = await wait_for_auto_terminal(manager, project_id, created.id)
    assert terminal.discussion[1].notes_marked == ["N1"]
    assert [(note.id, note.marked_by, note.delivered_to) for note in notes.load().notes] == [
        ("N1", [session_ids[1]], [session_ids[1]]), ("N2", [], [])]


# ------------------------------------------------------------------ downloads in preparation turns (WP3)
def _status(store: ProjectStore, session_id: str, kind: str = "downloads") -> list[dict]:
    return json.loads((store.workspace_dir(session_id) / kind / "status.json").read_text())["requests"]


async def _prepared_run(manager, project_id, session_ids):
    created = await manager.create(project_id, topic="Research topic", participant_ids=session_ids,
                                   agreement_policy="all_agree", max_cycles=1, preparation_enabled=True)
    return await wait_for_auto_terminal(manager, project_id, created.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["fake-mcp", "fake"])
async def test_each_preparation_sees_only_its_own_requests_and_discussion_sees_all(
    tmp_path, mcp_service, mcp_for_fake, monkeypatch, agent: str
) -> None:
    from app.convert_store import ConversionStore

    monkeypatch.setattr("app.converter_env.ready", lambda: True)  # offered whatever this machine has

    def asks(n: int) -> PlannedOutput:  # both agents name their requests the same
        url, path = f"https://arxiv.org/pdf/{n}", f"notes{n}.exe"
        if agent == "fake":
            return PlannedOutput("prep", downloads=(request_file(url),), shell=(
                f"mkdir -p convert/requests && echo '{json.dumps({'path': path})}' > convert/requests/c1.json"))
        return PlannedOutput("prep", mcp_calls=(
            {"__tool": "request_download", "request_id": "r1", "url": url, "purpose": "p"},
            {"__tool": "request_conversion", "request_id": "r2", "path": path}))

    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path,
        [asks(1), asks(2), PlannedOutput("one", mcp_calls=()), PlannedOutput("two", mcp_calls=())],
        agents=(agent, agent), mcp=mcp_service)
    enable_downloads(store, approval="automatic", convert=True)
    fetcher = BudgetStubFetcher()
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=fetcher)
    seen: dict[int, list[list[str]]] = {}
    ended: list[list[list[str]]] = []
    real_end = manager.downloads.end_turn

    def views(session_id: str) -> list[list[str]]:
        return [[item["id"] for item in _status(store, session_id, kind)] for kind in ("downloads", "convert")]

    def end_turn(turn):
        if manager.downloads._turns.get((turn.project_id, turn.session_id)) is turn:
            manager.downloads._refresh(turn.project_id, turn.project_root, DownloadStore(turn.store_root))
            ended.append(views(turn.session_id))
        real_end(turn)

    manager.downloads.end_turn = end_turn
    factory.on_call = lambda index: seen.__setitem__(index, views(session_ids[index % 2]))
    terminal = await _prepared_run(manager, project_id, session_ids)
    await manager.downloads.idle()

    records = DownloadStore(store.root).load().requests
    assert [(r.id, r.agent, r.cycle, r.auto_run) for r in records] == [
        ("D1", session_ids[0], None, terminal.number), ("D2", session_ids[1], None, terminal.number)]
    assert [r.id for r in ConversionStore(store.root).load()] == ["C1", "C2"]
    assert seen[0] == seen[1] == [[], []]  # the second does not learn what the first looked for
    assert ended[:2] == [[["D1"], ["C1"]], [["D2"], ["C2"]]]
    assert seen[2] == seen[3] == [["D1", "D2"], ["C1", "C2"]]
    assert fetcher.keys == {str(terminal.number)}  # one run budget
    for call in factory.calls[:2]:
        prompt = str(call["prompt"])
        note = "downloads/requests/" if agent == "fake" else "request_download tool"
        assert note in call["system"] and note not in call["message"]  # with the other fixed rules (AP-D1)
        if agent == "fake":
            assert "downloads/requests/" in prompt and "mcp" not in call
        else:
            assert "request_download tool" in prompt and "downloads/requests/" not in prompt
            assert call["mcp"].tools == ("request_download", "request_conversion")
        # Still no questions and no notes.
        assert "ask_user" not in prompt and "questions/" not in prompt and "mark_notes_read" not in prompt
    assert [turn.warning for turn in terminal.preparations] == [None, None]
    assert manager.downloads._turns == {} and mcp_service._turns == {}


@pytest.mark.asyncio
async def test_a_manual_request_waits_in_the_panel_and_its_result_reaches_the_discussion(tmp_path) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("prep one", downloads=(request_file("https://arxiv.org/pdf/1"),)),
                   PlannedOutput("prep two"), PlannedOutput("one"), PlannedOutput("two")])
    enable_downloads(store)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    states: dict[int, list[tuple[str, str]]] = {}

    def on_call(index: int) -> None:
        states[index] = [(item["id"], item["state"]) for item in _status(store, session_ids[index % 2])]
        if index == 1:  # approved while the next agent prepares
            manager.downloads.approve(store.project_path, store.root, "D1", project_id)

    factory.on_call = on_call
    terminal = await _prepared_run(manager, project_id, session_ids)
    assert terminal.status == "limit_reached" and factory.created == 4  # never paused
    assert states[1] == [] and states[2] == [("D1", "downloaded")]
    assert "Approval is manual: do not wait for it" in str(factory.calls[0]["prompt"])


@pytest.mark.asyncio
async def test_a_preparation_without_downloads_is_told_exactly_what_it_was(tmp_path, mcp_service, mcp_for_fake) -> None:
    from app.auto import auto_turn_text

    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("p1"), PlannedOutput("p2"), PlannedOutput("one", mcp_calls=()), PlannedOutput("two")],
        agents=("fake-mcp", "fake"), mcp=mcp_service)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=False, convert=False)
    store.replace_coding_policy(policy)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    folder, before = store.workspace_dir(session_ids[0]) / "downloads", []
    factory.on_call = lambda index: before.append(folder.exists())
    terminal = await _prepared_run(manager, project_id, session_ids)
    first, was = factory.calls[0], auto_turn_text(
        "preparation", "inputs/round-01/auto-context.md", "Research topic", terminal.created_at)
    assert (first["message"], first["system"], "mcp" in first) == (was.message, was.rules, False)
    assert before[:2] == [False, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["failed", "stopped", "never started"])
async def test_every_end_of_a_preparation_closes_its_requests(
    tmp_path, mcp_service, mcp_for_fake, monkeypatch, end: str
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("p1", mcp_calls=(
            {"__tool": "request_download", "request_id": "r1", "url": "https://arxiv.org/pdf/1", "purpose": "p"},),
            provider_error=end == "failed", sleep=end == "stopped")],
        agents=("fake-mcp", "fake"), mcp=mcp_service, run_timeout=10)
    enable_downloads(store, approval="automatic", convert=True)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    begun, real_begin = [], manager.downloads.begin_turn
    monkeypatch.setattr(manager.downloads, "begin_turn", lambda turn: begun.append(turn) or real_begin(turn))
    if end == "never started":
        async def refuse(*args, **kwargs):
            raise StorageError("could not start")

        monkeypatch.setattr(manager.runner, "start_auto_locked", refuse)
    created = await manager.create(project_id, topic="t", participant_ids=session_ids, agreement_policy="all_agree",
                                   max_cycles=1, preparation_enabled=True)
    if end == "stopped":
        async with asyncio.timeout(10):
            while not begun or not factory.calls:
                await asyncio.sleep(0.02)
        await manager.stop(project_id, created.id)
    with contextlib.suppress(Exception):
        await wait_for_auto_terminal(manager, project_id, created.id)
    await manager.downloads.idle()
    assert begun and begun[0].own_only and begun[0].watch is None
    assert manager.downloads._turns == {} and mcp_service._turns == {}
    if end == "failed":
        assert DownloadStore(store.root).get("D1").state == "downloaded"  # what it asked for is kept


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation", [True, False])
@pytest.mark.parametrize("change", ["manual", "off"])
async def test_a_turn_starts_with_the_download_settings_saved_last(tmp_path, monkeypatch, preparation: bool, change: str) -> None:
    ask = PlannedOutput("asks", downloads=(request_file("https://arxiv.org/pdf/1"),))
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [ask, PlannedOutput("two"), PlannedOutput("three"), PlannedOutput("four")])
    enable_downloads(store, approval="automatic")
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    really = manager._choose_channel

    async def choose(agent: str):  # the user saves while Delibra asks the CLI for its version
        policy = store.coding_policy()
        policy.downloads = replace(policy.downloads, **({"approval": "manual"} if change == "manual" else {"enabled": False}))
        store.replace_coding_policy(policy)
        return await really(agent)

    monkeypatch.setattr(manager, "_choose_channel", choose)
    created = await manager.create(project_id, topic="t", participant_ids=session_ids, agreement_policy="all_agree",
                                   max_cycles=1, preparation_enabled=preparation)
    await wait_for_auto_terminal(manager, project_id, created.id)
    await manager.downloads.idle()
    assert [r.state for r in DownloadStore(store.root).load().requests] == (["awaiting"] if change == "manual" else [])
    assert ("Approval is manual" in str(factory.calls[0]["prompt"])) == (change == "manual")


@pytest.mark.asyncio
@pytest.mark.parametrize(("downloads", "convert"), [(True, False), (False, True), (False, False)])
async def test_a_preparation_finds_no_earlier_status_file(tmp_path, monkeypatch, downloads: bool, convert: bool) -> None:
    monkeypatch.setattr("app.converter_env.ready", lambda: True)
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("p1"), PlannedOutput("p2"), PlannedOutput("one"), PlannedOutput("two")])
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=downloads, convert=convert)
    store.replace_coding_policy(policy)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    workspace, seen = store.workspace_dir(session_ids[0]), []
    for kind in ("downloads", "convert"):
        (workspace / kind / "requests").mkdir(parents=True)
        (workspace / kind / "status.json").write_text('{"requests": [{"id": "OLD"}]}')
        (workspace / kind / "requests" / "old.json").write_text("{}")
    factory.on_call = lambda index: seen.append([
        path.read_text() for kind in ("downloads", "convert") for path in (workspace / kind).rglob("*.json")])
    await _prepared_run(manager, project_id, session_ids)
    assert len(seen[0]) == downloads + convert and "OLD" not in "".join(seen[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["fake-mcp", "fake"])
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("kind", ["downloads", "convert"])
async def test_a_preparation_does_not_start_beside_an_earlier_status_file(
    tmp_path, mcp_service, mcp_for_fake, monkeypatch, agent: str, enabled: bool, kind: str
) -> None:
    from app import questions

    monkeypatch.setattr("app.converter_env.ready", lambda: True)
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("p1")], agents=(agent, agent), mcp=mcp_service)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=enabled, convert=enabled)
    store.replace_coding_policy(policy)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    status = store.workspace_dir(session_ids[0]) / kind / "status.json"
    status.parent.mkdir(parents=True)
    status.write_text('{"requests": [{"id": "OLD"}]}')
    really = questions._remove_entry

    def refuse(descriptor: int, name: str) -> None:
        if name == "status.json" and os.path.samestat(os.fstat(descriptor), status.parent.stat()):
            raise PermissionError(13, "Permission denied", name)
        really(descriptor, name)

    monkeypatch.setattr(questions, "_remove_entry", refuse)
    terminal = await _prepared_run(manager, project_id, session_ids)
    assert terminal.status == "error" and f"{kind} folder of an earlier turn could not be cleared" in (terminal.terminal_reason or "")
    assert factory.created == 0 and store.load_session(session_ids[0]).rounds == []
    assert manager.downloads._turns == {} and mcp_service._turns == {}
    assert list(store.auto_run_dir(terminal.id).glob(".turn-context-*")) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("kind", ["downloads", "convert"])
async def test_a_preparation_does_not_start_when_an_earlier_folder_cannot_be_looked_up(
    tmp_path, monkeypatch, enabled: bool, kind: str
) -> None:
    """An error is not "there is none": the folder may be there, with another agent's requests in it."""

    monkeypatch.setattr("app.converter_env.ready", lambda: True)
    manager, factory, project_id, session_ids, store = auto_manager_fixture(tmp_path, [PlannedOutput("p1")])
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=enabled, convert=enabled)
    store.replace_coding_policy(policy)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    folder = store.workspace_dir(session_ids[0]) / kind
    folder.mkdir(parents=True)
    (folder / "status.json").write_text('{"requests": [{"id": "OLD"}]}')
    really, failed = os.lstat, []

    def lstat(path, **options):
        if not failed and os.fspath(path) == str(folder):
            failed.append(path)
            raise OSError(5, "Input/output error", str(path))
        return really(path, **options)

    monkeypatch.setattr(os, "lstat", lstat)
    terminal = await _prepared_run(manager, project_id, session_ids)
    assert failed and factory.created == 0 and store.load_session(session_ids[0]).rounds == []
    assert terminal.status == "error" and f"{kind} folder of an earlier turn could not be cleared" in (terminal.terminal_reason or "")
    assert manager.downloads._turns == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation", [True, False])
async def test_a_turn_that_ends_while_it_is_set_up_leaves_no_context_file(tmp_path, monkeypatch, preparation: bool) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(tmp_path, [])
    enable_downloads(store)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())

    async def refuse(agent: str):
        raise StorageError("no version")

    monkeypatch.setattr(manager, "_choose_channel", refuse)
    created = await manager.create(project_id, topic="t", participant_ids=session_ids, agreement_policy="all_agree",
                                   max_cycles=1, preparation_enabled=preparation)
    with contextlib.suppress(Exception):
        await wait_for_auto_terminal(manager, project_id, created.id)
    assert list(store.auto_run_dir(created.id).glob(".turn-context-*")) == []


@pytest.mark.asyncio
async def test_a_preparation_that_is_run_again_lists_only_its_new_requests(tmp_path) -> None:
    ask = (request_file("https://arxiv.org/pdf/1"),)
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("p1", downloads=ask, provider_error=True), PlannedOutput("p1", downloads=ask),
                   PlannedOutput("p2"), PlannedOutput("one"), PlannedOutput("two")])
    enable_downloads(store, approval="automatic")
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    ended, really = [], manager.downloads.end_turn

    def end_turn(turn):
        if (turn.project_id, turn.session_id) in manager.downloads._turns:
            manager.downloads._refresh(turn.project_id, turn.project_root, DownloadStore(turn.store_root))
            ended.append([item["id"] for item in _status(store, turn.session_id)])
        really(turn)

    manager.downloads.end_turn = end_turn
    failed = await _prepared_run(manager, project_id, session_ids)
    assert failed.status == "error" and not failed.preparations
    await manager.resume(project_id, failed.id, max_cycles=1, turn_timeout_seconds=30)
    await wait_for_auto_terminal(manager, project_id, failed.id)
    assert ended[:3] == [["D1"], ["D2"], []] and ended[3] == ["D1", "D2"]


@pytest.mark.asyncio
async def test_a_preparation_keeps_the_warnings_of_its_requests(tmp_path) -> None:
    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("p1", downloads=(("bad.json", "[]"),)), PlannedOutput("p2"),
                   PlannedOutput("one"), PlannedOutput("two")])
    enable_downloads(store)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    terminal = await _prepared_run(manager, project_id, session_ids)
    assert "download request bad.json refused" in terminal.preparations[0].warning
    assert terminal.preparations[1].warning is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["files", "listener"])
async def test_a_preparation_uses_files_when_the_tools_go_while_it_waits(
    tmp_path, mcp_service, mcp_for_fake, monkeypatch, change: str
) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("p1"), PlannedOutput("p2"), PlannedOutput("one"), PlannedOutput("two")],
        agents=("fake-mcp", "fake"), mcp=mcp_service)
    enable_downloads(store)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    channels, really = {"fake-mcp": "mcp"}, manager._choose_channel
    monkeypatch.setattr("app.request_channels.read_request_channels", lambda home: channels)

    async def choose(agent: str):
        chosen = await really(agent)
        if agent == "fake-mcp" and chosen.channel == "mcp":
            if change == "files":
                channels["fake-mcp"] = "files"
            else:
                await mcp_service.stop()
        return chosen

    monkeypatch.setattr(manager, "_choose_channel", choose)
    terminal = await _prepared_run(manager, project_id, session_ids)
    assert "mcp" not in factory.calls[0] and "downloads/requests/" in factory.calls[0]["system"]
    assert (terminal.preparations[0].warning is not None) == (change == "listener")


@pytest.mark.asyncio
async def test_a_preparations_tools_wait_for_the_cli_to_start_cleanly(tmp_path, mcp_service, mcp_for_fake, monkeypatch) -> None:
    from app.providers import traits

    manager, _factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("p1", mcp_calls=()), PlannedOutput("p2")], agents=("fake-mcp", "fake"), mcp=mcp_service)
    enable_downloads(store)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    asked, really = [], mcp_service.register
    monkeypatch.setattr(mcp_service, "register", lambda **given: asked.append(given["verify_init"]) or really(**given))
    monkeypatch.setattr("app.auto.traits", lambda agent: replace(traits(agent), checks_tools_start=True))
    await _prepared_run(manager, project_id, session_ids)
    assert asked[0] is True


@pytest.mark.asyncio
async def test_a_preparation_does_not_wait_for_the_model_check(tmp_path) -> None:
    release, started = asyncio.Event(), asyncio.Event()

    async def check(provider, command, model, items, scratch, *, prompts):
        started.set()
        await release.wait()
        return {rid: ("allow", None) for rid, _ in items}

    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("p1", downloads=(request_file("https://arxiv.org/pdf/1"),)), PlannedOutput("p2", sleep=True)],
        run_timeout=20)
    enable_downloads(store, approval="automatic", model_check=True)
    manager.downloads = DownloadManager(manager.settings, {"claude": "claude"}, fetcher=StubFetcher(), model_check=check)
    created = await manager.create(project_id, topic="t", participant_ids=session_ids, agreement_policy="all_agree",
                                   max_cycles=1, preparation_enabled=True)
    async with asyncio.timeout(10):
        await started.wait()
        while len(factory.calls) < 2:  # the next agent starts meanwhile
            await asyncio.sleep(0.02)
    assert DownloadStore(store.root).get("D1").state == "checking"
    await manager.stop(project_id, created.id)
    release.set()
    await manager.downloads.idle()
    assert DownloadStore(store.root).get("D1").state == "downloaded"
