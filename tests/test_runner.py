from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import shlex
import signal
import shutil
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from typing import Awaitable, Callable
from unittest.mock import AsyncMock, Mock
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.agents.base import AgentEvent, Command, DockerAccess, RunContext, shell_only_environment
from app.coding import CodingEnvState, DownloadPolicy
from app.coding_env import developer_tools_dir
from app.global_instruction import GlobalInstructionError, save_global_instruction
from app.config import Settings
from app.models import (
    AutoArtifact,
    AutoParticipant,
    AutoRoundDescriptor,
    AutoRunRecord,
    ContextObservation,
    ContextSummaryArtifact,
    ContextReading,
    RateLimitReading,
    RoundRecord,
    SessionConfig,
    SourceDescriptor,
    TurnUsage,
)
from app.runner import (
    AutoRunRequest,
    RunManager,
    SessionBusy,
    inherited_environment,
)
from app.storage import (
    CodexRolloutState,
    ConflictError,
    LockCoordinator,
    OwnershipError,
    ProjectStore,
    RegistryStore,
    StorageError,
    atomic_write_text,
    read_codex_rollout_state,
)
from app.turn_setup import STATELESS_CONTINUATION_WARNING
from tests.platform_marks import converter_not_qualified


FAKE_CLI = Path(__file__).with_name("fake_cli.py")
# MCP step 2: the tool calls a chat turn's fake CLI makes ("__tool" names the tool).
MCP_CALLS: list[dict] = []


class FakeAdapter:
    EFFORT_LEVELS = ["low"]

    def __init__(self, mode: str, contexts: list[RunContext] | None = None) -> None:
        self.mode = mode
        self.contexts = contexts
        self._final = ""

    def build_command(self, config: SessionConfig, context: RunContext) -> Command:
        if self.contexts is not None:
            self.contexts.append(context)
        if self.mode == "spawn-failure":
            return Command(["/definitely/missing/delibra-cli"], context.user_prompt)
        mcp = (["--mcp-url", context.mcp.url, "--mcp-calls", json.dumps(MCP_CALLS)]
               if context.mcp is not None and self.mode in ("mcp-ask", "mcp-ask-claude") else [])
        return Command(
            [sys.executable, str(FAKE_CLI), "--mode", self.mode, *mcp],
            context.user_prompt,
        )

    def parse_line(self, line: str) -> list[AgentEvent]:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            return [AgentEvent("error", "fake malformed JSONL")]
        kind = payload.get("kind")
        if kind == "init":
            return [AgentEvent("init", cli_session_id=payload.get("session_id"))]
        if kind == "delta":
            return [AgentEvent("text_delta", payload.get("text", ""))]
        if kind == "progress":
            return [AgentEvent("progress", "Fake progress")]
        if kind == "error":
            return [AgentEvent("error", payload.get("text", "fake provider error"))]
        if kind == "usage":
            return [
                AgentEvent(
                    "turn_usage",
                    usage=TurnUsage(
                        input_tokens=payload["input"],
                        output_tokens=payload["output"],
                    ),
                ),
                AgentEvent(
                    "context_usage",
                    context=ContextReading(
                        used_tokens=payload["used"],
                        context_window=payload["window"],
                        numerator_source="claude_final_assistant",
                    ),
                ),
            ]
        if kind == "rate_limit":
            return [
                AgentEvent(
                    "rate_limit",
                    rate_limit=RateLimitReading(
                        window=payload["window"],
                        used_percent=None,
                        status=payload["status"],
                        resets_at=datetime.fromtimestamp(
                            payload["resets_at"], timezone.utc
                        ),
                        source="claude_rate_limit_event",
                    ),
                )
            ]
        if kind == "result":
            self._final = payload.get("text", "")
            return [AgentEvent("result", self._final)]
        if kind == "verified":
            return [AgentEvent("verified", ok=payload["ok"])]
        if kind == "refuse":
            return [AgentEvent("refuse", "Claude loaded skills outside Delibra's control")]
        if kind == "mcp_call":
            return [AgentEvent("mcp_call", payload["tool"], ok=payload["ok"])]
        return [AgentEvent("warning", "fake unknown event")]

    def final_text(self) -> str:
        return self._final


class AdapterFactory:
    def __init__(self, contexts: list[RunContext] | None = None) -> None:
        self.contexts = contexts

    def __call__(self, config: SessionConfig) -> FakeAdapter:
        return FakeAdapter(config.model, self.contexts)


class AutoVerdictAdapter(FakeAdapter):
    def __init__(
        self,
        final_line: str,
        contexts: list[RunContext],
    ) -> None:
        super().__init__("success", contexts)
        self.content = "x" * 600
        self.final_line = final_line
        self.response = f"{self.content}\n{self.final_line}"

    def parse_line(self, line: str) -> list[AgentEvent]:
        payload = json.loads(line)
        kind = payload.get("kind")
        if kind == "init":
            return [AgentEvent("init", cli_session_id="must-be-ignored")]
        if kind == "delta" and payload.get("text") == "Hel":
            return [AgentEvent("text_delta", self.content)]
        if kind == "delta":
            return [AgentEvent("text_delta", f"\n{self.final_line}")]
        if kind == "result":
            self._final = self.response
            return [AgentEvent("result", self._final)]
        if kind == "progress":
            return [AgentEvent("progress", "Fake progress")]
        return []


def session(
    session_id: str = "a" * 32, *, mode: str = "success", agent: str = "fake"
) -> SessionConfig:
    return SessionConfig(
        id=session_id,
        name=f"runner test {session_id[:4]}",
        agent=agent,
        model=mode,
        effort="low",
        role_instructions="Test role",
        cli_session_id=None,
        status="idle",
        created_at="2026-07-17T00:00:00Z",
        rounds=[],
    )


def setup_manager(
    tmp_path: Path,
    *,
    mode: str = "success",
    settings_transform: Callable[[Settings], Settings] | None = None,
    contexts: list[RunContext] | None = None,
    final_writer=atomic_write_text,
    agent: str = "fake",
) -> tuple[RunManager, str, str, ProjectStore]:
    home = tmp_path / "home"
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    registry = RegistryStore(home)
    project = registry.register("Runner", project_dir)
    store = ProjectStore(project)
    config = session(mode=mode, agent=agent)
    store.create_session(config)
    app_settings = Settings(home=home, run_timeout=2)
    if settings_transform:
        app_settings = settings_transform(app_settings)
    manager = RunManager(
        registry=registry,
        locks=LockCoordinator(),
        settings=app_settings,
        adapter_factory=AdapterFactory(contexts),
        final_writer=final_writer,
        # Never the real CLI: the account quota read spawns `codex
        # app-server`, and a test must not reach the operator's account.
        codex_executable="/missing/codex",
    )
    return manager, project.id, config.id, store


def create_runner_auto_record(
    store: ProjectStore,
    session_id: str,
    *,
    status: str,
    agent: str = "fake",
    model: str = "success",
) -> AutoRunRecord:
    second_id = "b" * 32
    store.create_session(session(second_id))
    topic = b"Frozen Auto context"
    record = AutoRunRecord(
        id="c" * 32,
        project_id=store.project.id,
        number=None,
        status=status,
        agreement_policy="all_agree",
        preparation_enabled=True,
        max_cycles=3,
        current_cycle=1 if status == "discussing" else 0,
        next_participant=0,
        participants=[
            AutoParticipant(
                session_id,
                f"runner test {session_id[:4]}",
                agent,
                model,
                "low",
            ),
            AutoParticipant(
                second_id,
                f"runner test {second_id[:4]}",
                "fake",
                "success",
                "low",
            ),
        ],
        topic=AutoArtifact("topic.md", sha256(topic).hexdigest()),
        baseline=AutoArtifact("baseline.md", sha256(b"").hexdigest()),
        baseline_entries=[],
        preparations=[],
        discussion=[],
        active_key=None,
        future_turn_timeout_seconds=2,
        active_timeout=None,
        stop_requested=False,
        created_at="2026-07-19T00:00:00Z",
        started_at="2026-07-19T00:00:01Z",
        finished_at=None,
        terminal_reason=None,
    )
    record.number = store.reserve_auto_run_number()
    store.create_auto_run(
        record,
        topic=topic,
        baseline=b"",
    )
    store.publish_auto_reservation(record.id)
    return record


def auto_run_request(
    store: ProjectStore,
    record: AutoRunRecord,
    *,
    phase: str,
) -> AutoRunRequest:
    run_dir = store.auto_run_dir(record.id)
    return AutoRunRequest(
        auto_id=record.id,
        phase=phase,
        cycle=1 if phase == "discussion" else None,
        position=0,
        context_source=run_dir / "topic.md",
        context_root=run_dir,
        context_sha256=record.topic.sha256,
        execution_prompt="Read inputs/round-01/auto-context.md and respond.",
        initial_timeout_seconds=2,
        preserve_native_session=True,
        ignore_returned_session=True,
    )


@pytest.mark.asyncio
async def test_auto_run_stages_only_verified_frozen_inputs_and_preserves_native_id(
    tmp_path: Path,
) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        contexts=contexts,
    )
    config = store.load_session(session_id)
    config.cli_session_id = "preserved-native-session"
    store.save_session(config)
    auto_record = create_runner_auto_record(
        store,
        session_id,
        status="preparing",
    )

    async with manager.locks.registry_project_sessions(project_id, [session_id]):
        key = await manager.start_auto_locked(
            project_id,
            session_id,
            auto_run_request(store, auto_record, phase="preparation"),
        )
    record = await manager.wait(key)

    staged_context = Path("inputs/round-01/auto-context.md")
    assert contexts[0].resume_strategy == "stateless"
    assert contexts[0].resume_id is None
    assert contexts[0].staged_history == []
    assert contexts[0].staged_source == staged_context
    assert (store.workspace_dir(session_id) / staged_context).read_bytes() == (
        b"Frozen Auto context"
    )
    assert not (store.workspace_dir(session_id) / "inputs/round-01/shared-context.md").exists()
    assert record.source.type == "auto"
    assert record.auto == AutoRoundDescriptor(
        auto_id=auto_record.id,
        phase="preparation",
        cycle=None,
        position=0,
        context_file=staged_context.as_posix(),
        context_sha256=auto_record.topic.sha256,
        verdict=None,
    )
    assert STATELESS_CONTINUATION_WARNING not in record.warnings
    assert "provider did not return a native session id" not in record.warnings
    assert store.load_session(session_id).cli_session_id == "preserved-native-session"


@pytest.mark.asyncio
async def test_auto_discussion_streams_and_persists_complete_agreement_response(
    tmp_path: Path,
) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path)
    auto_record = create_runner_auto_record(store, session_id, status="discussing")
    manager.adapter_factory = lambda _config: AutoVerdictAdapter(
        "CONVERGED",
        contexts,
    )

    async with manager.locks.registry_project_sessions(project_id, [session_id]):
        key = await manager.start_auto_locked(
            project_id,
            session_id,
            auto_run_request(
                store,
                auto_record,
                phase="discussion",
            ),
        )
    record = await manager.wait(key)
    events = await collect(manager, key, 0)
    output_path = store.rounds_dir(session_id) / "round-01.md"
    expected_response = f"{'x' * 600}\nCONVERGED"

    assert record.status == "complete"
    assert record.auto is not None and record.auto.verdict == "agree"
    assert output_path.read_text() == expected_response
    assert (
        "".join(event.data for event in events if event.kind == "text_delta")
        == expected_response
    )
    assert not any(event.kind in {"reset", "snapshot"} for event in events)


@pytest.mark.asyncio
async def test_auto_discussion_preserves_continue_response_without_warning(
    tmp_path: Path,
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    auto_record = create_runner_auto_record(store, session_id, status="discussing")
    manager.adapter_factory = lambda _config: AutoVerdictAdapter(
        "Continue",
        [],
    )

    async with manager.locks.registry_project_sessions(project_id, [session_id]):
        key = await manager.start_auto_locked(
            project_id,
            session_id,
            auto_run_request(
                store,
                auto_record,
                phase="discussion",
            ),
        )
    record = await manager.wait(key)
    output = (store.rounds_dir(session_id) / "round-01.md").read_text()

    assert record.auto is not None and record.auto.verdict == "continue"
    assert output == f"{'x' * 600}\nContinue"
    assert not any("verdict" in warning.casefold() for warning in record.warnings)


@pytest.mark.asyncio
async def test_auto_run_rejects_context_digest_change_before_round_allocation(
    tmp_path: Path,
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    auto_record = create_runner_auto_record(store, session_id, status="preparing")
    request = replace(
        auto_run_request(store, auto_record, phase="preparation"),
        context_sha256="f" * 64,
    )

    with pytest.raises(ConflictError, match="context digest"):
        async with manager.locks.registry_project_sessions(project_id, [session_id]):
            await manager.start_auto_locked(project_id, session_id, request)

    assert store.load_session(session_id).rounds == []
    assert not (store.workspace_dir(session_id) / "inputs/round-01").exists()


@pytest.mark.asyncio
async def test_auto_owner_can_start_only_the_expected_participant(
    tmp_path: Path,
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    auto_record = create_runner_auto_record(store, session_id, status="preparing")
    unexpected_session_id = auto_record.participants[1].session_id

    with pytest.raises(ConflictError, match="participant configuration changed"):
        async with manager.locks.registry_project_sessions(
            project_id,
            [unexpected_session_id],
        ):
            await manager.start_auto_locked(
                project_id,
                unexpected_session_id,
                auto_run_request(store, auto_record, phase="preparation"),
            )

    assert store.load_session(unexpected_session_id).rounds == []


def test_generic_retry_rejects_auto_rounds() -> None:
    config = session()
    config.rounds.append(
        RoundRecord(
            n=1,
            status="error",
            error="provider failed",
            warnings=[],
            agent="fake",
            model="success",
            effort="low",
            started_at="2026-07-19T00:00:00Z",
            finished_at="2026-07-19T00:00:01Z",
            source=SourceDescriptor(type="auto"),
        )
    )

    with pytest.raises(ConflictError, match="unsupported"):
        RunManager._retry_record(config, 1)


@pytest.mark.asyncio
async def test_active_auto_reservation_blocks_manual_start_and_retry(
    tmp_path: Path,
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    config = store.load_session(session_id)
    rounds = store.rounds_dir(session_id)
    (rounds / "round-01.prompt.md").write_text("Retry prompt")
    (rounds / "round-01.md").write_text("Failed output")
    config.rounds.append(
        RoundRecord(
            n=1,
            status="error",
            error="provider failed",
            warnings=[],
            agent="fake",
            model="success",
            effort="low",
            started_at="2026-07-19T00:00:00Z",
            finished_at="2026-07-19T00:00:01Z",
            source=SourceDescriptor(type="user"),
        )
    )
    store.save_session(config)
    create_runner_auto_record(store, session_id, status="preparing")

    with pytest.raises(ConflictError, match="active Auto"):
        await manager.start(project_id, session_id, "Manual request")
    with pytest.raises(ConflictError, match="active Auto"):
        await manager.retry(project_id, session_id, 1)


@pytest.mark.asyncio
async def test_active_auto_reservation_blocks_public_cancel(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="sleep")
    key = await manager.start(project_id, session_id, "Keep running")
    auto_record = create_runner_auto_record(store, session_id, status="preparing")

    with pytest.raises(ConflictError, match="active Auto"):
        await manager.cancel(key)

    assert manager.active_key(project_id, session_id) == key
    store.clear_auto_reservation(auto_record.id)
    await manager.cancel(key)


@pytest.mark.asyncio
async def test_manual_round_snapshots_the_project_turn_timeout(
    tmp_path: Path,
) -> None:
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        mode="sleep",
        settings_transform=lambda value: replace(
            value,
            run_timeout=2,
            max_run_timeout=30,
        ),
    )
    store.set_turn_timeout_seconds(7, maximum=30)
    key = await manager.start(project_id, session_id, "Question")
    try:
        assert manager.timeout_snapshot(key).initial_seconds == 7
        store.set_turn_timeout_seconds(9, maximum=30)
        assert manager.timeout_snapshot(key).initial_seconds == 7
        assert manager.timeout_snapshot(key).effective_seconds == 7
    finally:
        await manager.cancel(key)


@pytest.mark.parametrize("stale_kind", ["deleted", "symlink"])
@pytest.mark.asyncio
async def test_stale_writable_root_fails_before_quota_adapter_or_round(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stale_kind: str,
) -> None:
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        agent="codex",
    )
    writable = store.project_path / "shared"
    writable.mkdir()
    config = store.load_session(session_id)
    config.writable_roots = store.validate_session_writable_roots(["shared"])
    store.save_session(config)
    writable.rmdir()
    if stale_kind == "symlink":
        outside = tmp_path / "outside"
        outside.mkdir()
        writable.symlink_to(outside, target_is_directory=True)

    calls: list[str] = []

    async def quota_refresh() -> None:
        calls.append("quota")

    def allocate_round(_store: ProjectStore, _session_id: str) -> int:
        calls.append("round")
        return 1

    def adapter_factory(_config: SessionConfig) -> FakeAdapter:
        calls.append("adapter")
        return FakeAdapter("success")

    monkeypatch.setattr(manager, "refresh_codex_quota", quota_refresh)
    monkeypatch.setattr(ProjectStore, "allocate_round", allocate_round)
    monkeypatch.setattr(manager, "adapter_factory", adapter_factory)

    with pytest.raises(StorageError, match="shared"):
        await manager.start(project_id, session_id, "Question")

    assert calls == []
    assert store.load_session(session_id).rounds == []


@pytest.mark.asyncio
async def test_writable_roots_are_resolved_into_run_context(tmp_path: Path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        contexts=contexts,
    )
    for name in ("alpha", "zeta"):
        (store.project_path / name).mkdir()
    config = store.load_session(session_id)
    config.writable_roots = store.validate_session_writable_roots(
        ["zeta", "alpha"]
    )
    store.save_session(config)

    await manager.wait(await manager.start(project_id, session_id, "Question"))

    assert contexts[0].writable_roots == (
        store.project_path / "alpha",
        store.project_path / "zeta",
    )


@pytest.mark.asyncio
async def test_project_root_is_resolved_into_run_context(tmp_path: Path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        contexts=contexts,
    )

    await manager.wait(await manager.start(project_id, session_id, "Question"))

    assert contexts[0].project_root == store.project_path


@pytest.mark.asyncio
async def test_rule_unsafe_project_path_keeps_reads_in_the_workspace(
    tmp_path: Path,
) -> None:
    unsafe_parent = tmp_path / "a,b"
    unsafe_parent.mkdir()
    contexts: list[RunContext] = []
    manager, project_id, session_id, _store = setup_manager(
        unsafe_parent,
        contexts=contexts,
    )

    await manager.wait(await manager.start(project_id, session_id, "Question"))

    assert contexts[0].project_root is None


@pytest.mark.asyncio
async def test_retry_appends_stateless_round_and_clears_ambiguous_native_state(
    tmp_path: Path,
) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        mode="provider-error",
        contexts=contexts,
    )
    failed = await manager.wait(
        await manager.start(project_id, session_id, "Original")
    )
    assert failed.status == "error"
    persisted = store.load_session(session_id)
    assert persisted.cli_session_id == "fake-native-session"
    persisted.model = "success"
    store.save_session(persisted)

    retried = await manager.wait(
        await manager.retry(project_id, session_id, failed.n)
    )

    assert retried.status == "complete"
    assert retried.retry_of == failed.n
    assert retried.source.type == "user"
    assert contexts[-1].user_prompt == "Original"
    assert contexts[-1].resume_strategy == "stateless"
    assert contexts[-1].resume_id is None
    assert all("round-01" not in path.name for path in contexts[-1].staged_history)
    assert (
        store.rounds_dir(session_id) / "round-01.prompt.md"
    ).read_text() == "Original"


def test_subprocess_environment_does_not_inherit_server_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DELIBRA_SERVER_SECRET", "must-not-reach-agent")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-reach-agent")
    manager, _, session_id, store = setup_manager(tmp_path)
    config = store.load_session(session_id)
    environment = manager._subprocess_environment(
        config, store.workspace_dir(session_id)
    )
    assert "DELIBRA_SERVER_SECRET" not in environment
    assert "OPENAI_API_KEY" not in environment
    assert set(environment) <= {
        "PATH",
        "HOME",
        "USER",
        "SHELL",
        "LANG",
        "LC_ALL",
        "TERM",
        "TMPDIR",
    }


@pytest.mark.asyncio
async def test_symlinked_private_tmp_becomes_visible_error_without_outside_write(
    tmp_path: Path,
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    private_tmp = store.workspace_dir(session_id) / ".tmp"
    private_tmp.rmdir()
    outside = tmp_path / "outside-tmp"
    outside.mkdir()
    private_tmp.symlink_to(outside, target_is_directory=True)

    record = await manager.wait(
        await manager.start(project_id, session_id, "Question")
    )
    assert record.status == "error"
    assert "symlink" in (record.error or "")
    assert not list(outside.iterdir())


def test_codex_auth_symlink_is_rejected(tmp_path: Path) -> None:
    manager, _, _, _ = setup_manager(tmp_path)
    manager.settings.codex_home.mkdir(mode=0o700)
    outside = tmp_path / "outside-auth.json"
    outside.write_text('{"token":"outside"}', encoding="utf-8")
    (manager.settings.codex_home / "auth.json").symlink_to(outside)

    with pytest.raises(StorageError, match="symlink"):
        manager._prepare_codex_home()


def test_codex_auth_home_never_copies_ambient_auth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ambient = tmp_path / "ambient"
    (ambient / ".codex").mkdir(parents=True)
    (ambient / ".codex" / "auth.json").write_text(
        "ambient-auth-sentinel",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(ambient))
    manager, _, _, _ = setup_manager(tmp_path)

    with pytest.raises(StorageError, match="isolated login"):
        manager._prepare_codex_home()

    assert not (manager.settings.codex_home / "auth.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        # A proven retryable event alone.
        ("transient", "retryable_transport"),
        # Unrecognized stderr folds to unknown and is dropped, so it cannot
        # suppress the retry this feature exists to enable.
        ("transient-noisy-stderr", "retryable_transport"),
        # Quota evidence reaching only stderr must still be classified: the
        # adapter never sees it, and it must pause rather than retry.
        ("quota-stderr", "quota"),
        # Explicit quota outranks retryable evidence in the same stream.
        ("transient-then-quota", "quota"),
        # A nonzero exit with no JSON error event stays terminal.
        ("nonzero", "permanent"),
        ("provider-error", "permanent"),
    ],
)
async def test_round_records_the_folded_error_category(
    tmp_path: Path,
    mode: str,
    expected: str,
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path, mode=mode)

    key = await manager.start(project_id, session_id, "Classify me")
    record = await manager.wait(key)

    assert record.status == "error"
    assert record.error_category == expected
    assert store.load_session(session_id).rounds[-1].error_category == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["codex-auth-event", "codex-auth-stderr"])
async def test_codex_auth_failures_classify_as_auth_despite_normalization(
    tmp_path: Path,
    mode: str,
) -> None:
    # _normalize_error rewrites the message into user-facing instructions that
    # no longer carry the auth markers, so classification must read the raw text.
    manager, project_id, session_id, store = setup_manager(tmp_path, mode=mode)
    config = store.load_session(session_id)
    config.agent = "codex"
    store.save_session(config)
    manager.settings.codex_home.mkdir(mode=0o700)
    (manager.settings.codex_home / "auth.json").write_text("{}", encoding="utf-8")

    key = await manager.start(project_id, session_id, "Auth me")
    record = await manager.wait(key)

    assert record.status == "error"
    assert record.error_category == "auth"
    assert "codex login --device-auth" in (record.error or "")


@pytest.mark.asyncio
async def test_round_persists_billing_and_the_session_context_observation(
    tmp_path: Path,
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="usage")

    key = await manager.start(project_id, session_id, "Measure me")
    record = await manager.wait(key)

    assert record.usage == TurnUsage(input_tokens=11, output_tokens=3)
    reloaded = store.load_session(session_id)
    assert reloaded.rounds[-1].usage == record.usage
    observation = reloaded.context_observation
    assert observation is not None
    assert observation.used_tokens == 14
    assert observation.context_window == 100
    # Only the runner knows which round the reading belongs to.
    assert observation.round_n == record.n
    assert observation.observed_at


@pytest.mark.asyncio
async def test_a_failed_round_still_records_what_it_cost(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="usage-error")

    key = await manager.start(project_id, session_id, "Bill me anyway")
    record = await manager.wait(key)

    assert record.status == "error"
    assert record.usage == TurnUsage(input_tokens=11, output_tokens=3)
    assert store.load_session(session_id).rounds[-1].usage == record.usage


@pytest.mark.asyncio
async def test_a_round_reporting_no_usage_keeps_the_last_known_observation(
    tmp_path: Path,
) -> None:
    """A silent turn is not evidence that the window emptied."""

    manager, project_id, session_id, store = setup_manager(tmp_path)
    config = store.load_session(session_id)
    config.context_observation = ContextObservation(
        used_tokens=14,
        context_window=100,
        numerator_source="claude_final_assistant",
        resolved_model="claude-sonnet-5",
        round_n=1,
        observed_at="2026-09-07T00:00:00Z",
    )
    store.save_session(config)

    key = await manager.start(project_id, session_id, "Say nothing about usage")
    record = await manager.wait(key)

    assert record.usage is None
    assert "usage" not in record.to_dict()
    assert store.load_session(session_id).context_observation == config.context_observation


@pytest.mark.asyncio
async def test_successful_round_has_no_error_category(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)

    key = await manager.start(project_id, session_id, "Succeed")
    record = await manager.wait(key)

    assert record.status == "complete"
    assert record.error_category is None
    assert "error_category" not in record.to_dict()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["codex-auth-event", "codex-auth-stderr"])
async def test_codex_auth_errors_are_normalized_before_replay_and_persistence(
    tmp_path: Path,
    mode: str,
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path, mode=mode)
    config = store.load_session(session_id)
    config.agent = "codex"
    store.save_session(config)
    manager.settings.codex_home.mkdir(mode=0o700)
    (manager.settings.codex_home / "auth.json").write_text("{}", encoding="utf-8")

    key = await manager.start(project_id, session_id, "Retry me")
    record = await manager.wait(key)
    events = await collect(manager, key, 0)
    persisted_output = (
        store.rounds_dir(session_id) / f"round-{record.n:02d}.md"
    ).read_text(encoding="utf-8")
    combined = (record.error or "") + " " + " ".join(
        event.data for event in events
    ) + " " + persisted_output

    assert record.status == "error"
    assert "refresh token was revoked" not in combined
    assert "codex login --device-auth" in combined
    assert f"CODEX_HOME={shlex.quote(str(manager.settings.codex_home))}" in combined
    assert (manager.settings.codex_home / "auth.json").read_text(
        encoding="utf-8"
    ) == "{}"


@pytest.mark.asyncio
async def test_codex_auth_missing_isolated_login_can_retry_after_login(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    manager, project_id, session_id, store = setup_manager(tmp_path)
    config = store.load_session(session_id)
    config.agent = "codex"
    store.save_session(config)

    failed = await manager.wait(
        await manager.start(project_id, session_id, "Retry me")
    )
    assert failed.status == "error"
    assert "codex login --device-auth" in (failed.error or "")

    manager.settings.codex_home.mkdir(mode=0o700, exist_ok=True)
    (manager.settings.codex_home / "auth.json").write_text(
        "{}",
        encoding="utf-8",
    )
    retried = await manager.wait(
        await manager.retry(project_id, session_id, failed.n)
    )

    assert retried.status == "complete"
    assert retried.retry_of == failed.n


@pytest.mark.asyncio
async def test_full_subscriber_queue_disconnects_only_that_subscriber(
    tmp_path: Path,
) -> None:
    manager, project_id, session_id, _ = setup_manager(tmp_path, mode="sleep")
    key = await manager.start(project_id, session_id, "Question")
    active = manager._active[key]
    queue = asyncio.Queue(maxsize=1)
    active.subscribers.add(queue)

    manager._publish(active, "progress", "first")
    manager._publish(active, "progress", "second")

    assert queue not in active.subscribers
    assert await queue.get() is None
    await manager.cancel(key)


async def collect(manager: RunManager, key, last_event_id: int | str | None = None):
    return [event async for event in manager.subscribe(key, last_event_id)]


@pytest.mark.asyncio
async def test_success_persists_final_config_and_removes_partial_after_both(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    key = await manager.start(project_id, session_id, "Question")
    record = await manager.wait(key)

    config = store.load_session(session_id)
    assert record.status == "complete"
    assert config.status == "idle"
    assert config.cli_session_id == "fake-native-session"
    assert config.rounds[0].status == "complete"
    rounds = store.rounds_dir(session_id)
    assert (rounds / "round-01.prompt.md").read_text() == "Question"
    assert (rounds / "round-01.md").read_text() == "Hello"
    assert not (rounds / "round-01.partial.md").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("malformed", "malformed"),
        ("provider-error", "provider rejected"),
        ("empty-result", "empty final"),
        ("nonzero", "exited with code 7"),
    ],
)
async def test_terminal_precedence_records_visible_errors_and_partial(
    tmp_path: Path,
    mode: str,
    message: str,
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path, mode=mode)
    key = await manager.start(project_id, session_id, "Question")
    record = await manager.wait(key)

    assert record.status == "error"
    assert message in (record.error or "")
    assert store.load_session(session_id).status == "error"
    assert (store.rounds_dir(session_id) / "round-01.md").read_text().startswith("Hel")
    if mode == "nonzero":
        assert "deliberate stderr tail" in (record.error or "")


@pytest.mark.asyncio
async def test_missing_session_id_is_success_with_warning(tmp_path: Path) -> None:
    manager, project_id, session_id, _ = setup_manager(tmp_path, mode="no-session")
    record = await manager.wait(await manager.start(project_id, session_id, "Question"))
    assert record.status == "complete"
    assert any("session id" in warning for warning in record.warnings)


@pytest.mark.asyncio
async def test_final_write_failure_marks_error_and_preserves_partial(tmp_path: Path) -> None:
    def failing_final_writer(path: Path, contents: str) -> None:
        if path.name == "round-01.md":
            raise StorageError("disk unavailable")
        atomic_write_text(path, contents)

    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        final_writer=failing_final_writer,
    )
    key = await manager.start(project_id, session_id, "Question")
    record = await manager.wait(key)
    assert record.status == "error"
    assert "persist final output" in (record.error or "")
    assert (store.rounds_dir(session_id) / "round-01.partial.md").read_text() == "Hello"


@pytest.mark.asyncio
async def test_auto_discussion_final_write_error_has_no_verdict(
    tmp_path: Path,
) -> None:
    def failing_final_writer(path: Path, contents: str) -> None:
        if path.name == "round-01.md":
            raise StorageError("disk unavailable")
        atomic_write_text(path, contents)

    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        final_writer=failing_final_writer,
    )
    auto_record = create_runner_auto_record(
        store,
        session_id,
        status="discussing",
    )
    manager.adapter_factory = lambda _config: AutoVerdictAdapter("CONVERGED", [])

    async with manager.locks.registry_project_sessions(
        project_id,
        [session_id],
    ):
        key = await manager.start_auto_locked(
            project_id,
            session_id,
            auto_run_request(store, auto_record, phase="discussion"),
        )
    record = await manager.wait(key)

    assert record.status == "error"
    assert record.auto is not None
    assert record.auto.verdict is None
    assert "persist final output" in (record.error or "")


@pytest.mark.asyncio
async def test_total_metadata_loss_still_emits_error_and_keeps_partial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_save = ProjectStore.save_session

    def fail_terminal_save(self: ProjectStore, config: SessionConfig) -> None:
        if config.status != "running":
            raise StorageError("metadata volume unavailable")
        original_save(self, config)

    monkeypatch.setattr(ProjectStore, "save_session", fail_terminal_save)
    manager, project_id, session_id, store = setup_manager(tmp_path)
    key = await manager.start(project_id, session_id, "Question")
    record = await manager.wait(key)
    events = await collect(manager, key, 0)
    assert record.status == "error"
    assert "terminal metadata" in (record.error or "")
    assert any(event.kind == "error" for event in events)
    assert events[-1].kind == "done"
    assert (store.rounds_dir(session_id) / "round-01.partial.md").exists()


@pytest.mark.asyncio
async def test_auto_discussion_metadata_error_has_no_verdict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    auto_record = create_runner_auto_record(
        store,
        session_id,
        status="discussing",
    )
    manager.adapter_factory = lambda _config: AutoVerdictAdapter("CONVERGED", [])
    original_save = ProjectStore.save_session

    def fail_terminal_save(
        self: ProjectStore,
        config: SessionConfig,
    ) -> None:
        if config.status != "running":
            raise StorageError("metadata volume unavailable")
        original_save(self, config)

    monkeypatch.setattr(ProjectStore, "save_session", fail_terminal_save)
    async with manager.locks.registry_project_sessions(
        project_id,
        [session_id],
    ):
        key = await manager.start_auto_locked(
            project_id,
            session_id,
            auto_run_request(store, auto_record, phase="discussion"),
        )
    record = await manager.wait(key)

    assert record.status == "error"
    assert record.auto is not None
    assert record.auto.verdict is None
    assert "terminal metadata" in (record.error or "")


@pytest.mark.asyncio
async def test_line_and_output_caps_kill_child_and_persist_prefix(tmp_path: Path) -> None:
    limited = lambda settings: replace(
        settings,
        stdout_line_limit=200,
        captured_output_limit=40,
    )
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        mode="huge-line",
        settings_transform=limited,
    )
    record = await manager.wait(await manager.start(project_id, session_id, "Question"))
    assert record.status == "error"
    assert "line limit" in (record.error or "")

    second_id = "b" * 32
    store.create_session(session(second_id, mode="flood"))
    record = await manager.wait(await manager.start(project_id, second_id, "Question"))
    assert record.status == "error"
    assert "output limit" in (record.error or "")
    persisted = (store.rounds_dir(second_id) / "round-01.md").read_bytes()
    assert 0 < len(persisted) <= 40


@pytest.mark.asyncio
async def test_timeout_cancel_and_shutdown_finalize_without_orphan_processes(tmp_path: Path) -> None:
    short = lambda settings: replace(settings, run_timeout=1)
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        mode="sleep",
        settings_transform=short,
    )
    timeout_record = await manager.wait(
        await manager.start(project_id, session_id, "Question")
    )
    assert timeout_record.status == "error"
    assert "timed out" in (timeout_record.error or "")

    cancel_id = "b" * 32
    store.create_session(session(cancel_id, mode="spawn-child"))
    cancel_key = await manager.start(project_id, cancel_id, "Question")
    await asyncio.sleep(0.1)
    await manager.cancel(cancel_key)
    assert (await manager.wait(cancel_key)).status == "cancelled"

    shutdown_id = "c" * 32
    store.create_session(session(shutdown_id, mode="sleep"))
    shutdown_key = await manager.start(project_id, shutdown_id, "Question")
    await manager.shutdown()
    assert (await manager.wait(shutdown_key)).status == "cancelled"


@pytest.mark.asyncio
async def test_timeout_extension_adds_to_old_deadline_and_persists_before_wake(
    tmp_path: Path,
) -> None:
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        mode="sleep",
        settings_transform=lambda value: replace(
            value,
            run_timeout=1,
            max_run_timeout=180,
        ),
    )
    key = await manager.start(project_id, session_id, "Question")
    before = manager.timeout_snapshot(key)

    result = await manager.extend_timeout(key, 1, "current", before.version)

    assert result.timeout.effective_seconds == before.effective_seconds + 60
    assert result.timeout.version == 1
    persisted = store.load_session(session_id).rounds[-1].timeout
    assert persisted == result.timeout
    await manager.cancel(key)


@pytest.mark.asyncio
async def test_timeout_extension_rejects_stale_over_cap_and_claimed_runs(
    tmp_path: Path,
) -> None:
    manager, project_id, session_id, _ = setup_manager(
        tmp_path,
        mode="sleep",
        settings_transform=lambda value: replace(
            value,
            run_timeout=1,
            max_run_timeout=61,
        ),
    )
    key = await manager.start(project_id, session_id, "Question")
    initial = manager.timeout_snapshot(key)
    try:
        await manager.extend_timeout(key, 1, "current", initial.version)
        with pytest.raises(ConflictError, match="version"):
            await manager.extend_timeout(key, 1, "current", initial.version)
        with pytest.raises(ConflictError, match="maximum"):
            await manager.extend_timeout(key, 1, "current", 1)
        manager._active[key].timeout_claimed = True
        with pytest.raises(ConflictError, match="no longer"):
            await manager.extend_timeout(key, 1, "current", 1)
    finally:
        await manager.cancel(key)


@pytest.mark.asyncio
async def test_spawn_failure_is_an_error_round_and_session_is_not_stuck(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="spawn-failure")
    key = await manager.start(project_id, session_id, "Question")
    record = await manager.wait(key)
    assert record.status == "error"
    assert "spawn" in (record.error or "")
    assert store.load_session(session_id).status == "error"


@pytest.mark.asyncio
async def test_busy_session_two_subscribers_replay_and_late_done(tmp_path: Path) -> None:
    manager, project_id, session_id, _ = setup_manager(tmp_path)
    key = await manager.start(project_id, session_id, "Question")
    with pytest.raises(SessionBusy):
        await manager.start(project_id, session_id, "Another")

    first, second = await asyncio.gather(collect(manager, key), collect(manager, key))
    await manager.wait(key)
    assert [event.kind for event in first] == [event.kind for event in second]
    assert first[-1].kind == "done"
    assert all(event.event_id > 0 for event in first)

    pivot = first[1].event_id
    replay = await collect(manager, key, pivot)
    assert all(event.event_id > pivot for event in replay if event.kind != "reset")
    assert replay[-1].kind == "done"
    late = await collect(manager, key)
    assert late[-1].kind == "done"


@pytest.mark.asyncio
async def test_replay_gap_emits_reset_snapshot_then_authoritative_done(tmp_path: Path) -> None:
    tiny_replay = lambda settings: replace(settings, replay_limit=90)
    manager, project_id, session_id, _ = setup_manager(
        tmp_path,
        settings_transform=tiny_replay,
    )
    key = await manager.start(project_id, session_id, "Question")
    await manager.wait(key)
    events = await collect(manager, key, 0)
    assert events[0].kind == "reset"
    assert any(event.kind == "snapshot" for event in events)
    assert events[-1].kind == "done"
    for invalid in ("not-an-id", -1, 999_999):
        invalid_events = await collect(manager, key, invalid)
        assert invalid_events[0].kind == "reset"
        assert invalid_events[-1].kind == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["gone", "live", "descendants"])
async def test_group_signal_permission_error_during_exit(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    process = Mock(spec=asyncio.subprocess.Process, pid=123, returncode=None)
    process.wait = AsyncMock(side_effect=TimeoutError if state == "live" else None)

    def denied(pid: int, sig: int) -> None:
        assert pid == process.pid
        if sig == 0 and state == "gone" and process.wait.await_count:
            raise ProcessLookupError
        raise PermissionError("group signal denied")

    monkeypatch.setattr(os, "killpg", denied)
    if state == "gone":
        await RunManager._signal_group(process, signal.SIGTERM)
    else:
        with pytest.raises(PermissionError, match="group signal denied"):
            await RunManager._signal_group(process, signal.SIGKILL)


@pytest.mark.asyncio
async def test_cancel_exit_race_finalizes_exactly_once(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    key = await manager.start(project_id, session_id, "Question")
    await asyncio.gather(manager.cancel(key), manager.wait(key))
    record = await manager.wait(key)
    assert record.status in {"complete", "cancelled"}
    assert len(store.load_session(session_id).rounds) == 1
    done = [event for event in await collect(manager, key, 0) if event.kind == "done"]
    assert len(done) == 1


@pytest.mark.asyncio
async def test_stateless_history_is_newest_bounded_chronological_and_oversize_is_clean(
    tmp_path: Path,
) -> None:
    contexts: list[RunContext] = []
    bounded = lambda settings: replace(
        settings,
        stateless_round_limit=2,
        stateless_history_limit=200,
    )
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        contexts=contexts,
        settings_transform=bounded,
    )
    config = store.load_session(session_id)
    config.cli_session_id = None
    rounds = store.rounds_dir(session_id)
    for number in (1, 2, 3):
        (rounds / f"round-{number:02d}.prompt.md").write_text(
            f"prompt {number}", encoding="utf-8"
        )
        (rounds / f"round-{number:02d}.md").write_text(
            f"answer {number}", encoding="utf-8"
        )
        config.rounds.append(
            RoundRecord(
                n=number,
                status="complete",
                error=None,
                warnings=[],
                agent="fake",
                model="success",
                effort="low",
                started_at="2026-07-17T00:00:00Z",
                finished_at="2026-07-17T00:00:01Z",
                source=SourceDescriptor(type="user"),
            )
        )
    store.save_session(config)

    await manager.wait(await manager.start(project_id, session_id, "Continue"))
    staged = contexts[-1].staged_history
    assert [path.name for path in staged] == [
        "round-02.prompt.md",
        "round-02.md",
        "round-03.prompt.md",
        "round-03.md",
    ]
    manifest = json.loads((store.workspace_dir(session_id) / "inputs/round-04/history/manifest.json").read_text())
    assert manifest["round_limit"] == 2
    assert manifest["byte_limit"] == 200
    assert manifest["omitted_rounds"] == [1]

    oversize_id = "b" * 32
    oversized = session(oversize_id)
    oversized.rounds.append(config.rounds[0])
    store.create_session(oversized)
    oversized_rounds = store.rounds_dir(oversize_id)
    (oversized_rounds / "round-01.prompt.md").write_text("p" * 300)
    (oversized_rounds / "round-01.md").write_text("a" * 300)
    with pytest.raises(StorageError, match="newest history round exceeds"):
        await manager.start(project_id, oversize_id, "Continue")
    assert store.load_session(oversize_id).rounds == oversized.rounds
    assert not (store.workspace_dir(oversize_id) / "inputs/round-02").exists()


def test_stateless_history_excludes_auto_preparation_rounds(tmp_path: Path) -> None:
    manager, _, session_id, store = setup_manager(tmp_path)
    config = store.load_session(session_id)
    rounds = store.rounds_dir(session_id)
    for number, phase in ((1, None), (2, "preparation")):
        (rounds / f"round-{number:02d}.prompt.md").write_text(f"prompt {number}")
        (rounds / f"round-{number:02d}.md").write_text(f"answer {number}")
        config.rounds.append(
            RoundRecord(
                n=number,
                status="complete",
                error=None,
                warnings=[],
                agent="fake",
                model="success",
                effort="low",
                started_at=f"2026-07-17T00:00:0{number}Z",
                finished_at=f"2026-07-17T00:00:0{number}Z",
                source=SourceDescriptor(type="auto" if phase else "user"),
                auto=(
                    AutoRoundDescriptor(
                        auto_id="c" * 32,
                        phase=phase,
                        cycle=None,
                        position=0,
                        context_file=(
                            f"inputs/round-{number:02d}/auto-context.md"
                        ),
                        context_sha256="d" * 64,
                    )
                    if phase
                    else None
                ),
            )
        )
    store.save_session(config)

    input_root, staged = manager._stage_history(store, config, 3)

    assert [path.name for path in staged] == ["round-01.prompt.md", "round-01.md"]
    manager._cleanup_input_root(input_root)


def seed_rounds(
    store: ProjectStore,
    config: SessionConfig,
    numbers,
    *,
    size: int = 8,
    phase: str | None = None,
) -> None:
    rounds = store.rounds_dir(config.id)
    for number in numbers:
        (rounds / f"round-{number:02d}.prompt.md").write_text("p" * size)
        (rounds / f"round-{number:02d}.md").write_text("a" * size)
        config.rounds.append(
            RoundRecord(
                n=number,
                status="complete",
                error=None,
                warnings=[],
                agent="fake",
                model="success",
                effort="low",
                started_at=f"2026-07-17T00:00:{number:02d}Z",
                finished_at=f"2026-07-17T00:00:{number:02d}Z",
                source=SourceDescriptor(type="auto" if phase else "user"),
                auto=(
                    AutoRoundDescriptor(
                        auto_id="c" * 32,
                        phase=phase,
                        cycle=1,
                        position=0,
                        context_file=f"inputs/round-{number:02d}/auto-context.md",
                        context_sha256="d" * 64,
                    )
                    if phase
                    else None
                ),
            )
        )
    store.save_session(config)


def write_summary(
    store: ProjectStore,
    config: SessionConfig,
    text: str,
    *,
    source_round: int,
) -> None:
    context_dir = store.context_dir(config.id)
    context_dir.mkdir(mode=0o700, exist_ok=True)
    body = text.encode("utf-8")
    path = context_dir / f"summary-{source_round:02d}.md"
    path.write_bytes(body)
    config.context_summary = ContextSummaryArtifact(
        path=f"context/summary-{source_round:02d}.md",
        sha256=sha256(body).hexdigest(),
        source_round=source_round,
        created_at="2026-07-17T00:01:00Z",
        model="fake",
    )
    store.save_session(config)


def test_stage_history_retires_rounds_at_or_below_the_context_baseline(
    tmp_path: Path,
) -> None:
    manager, _, session_id, store = setup_manager(tmp_path)
    config = store.load_session(session_id)
    seed_rounds(store, config, (1, 2, 3))
    config.context_baseline_round = 2
    store.save_session(config)

    input_root, staged = manager._stage_history(store, config, 4)

    assert [path.name for path in staged] == ["round-03.prompt.md", "round-03.md"]
    manifest = json.loads((input_root / "history" / "manifest.json").read_text())
    assert manifest["included_rounds"] == [3]
    # Retired rounds are not "omitted for budget": they are gone by decision.
    assert manifest["omitted_rounds"] == []
    assert manifest["context_baseline_round"] == 2
    manager._cleanup_input_root(input_root)


def test_stage_history_excludes_auto_compaction_rounds(tmp_path: Path) -> None:
    # A compaction round summarizes Auto's own material; leaking it into an
    # unrelated manual chat would import context the user never sent there.
    manager, _, session_id, store = setup_manager(tmp_path)
    config = store.load_session(session_id)
    seed_rounds(store, config, (1,))
    seed_rounds(store, config, (2,), phase="compaction")

    input_root, staged = manager._stage_history(store, config, 3)

    assert [path.name for path in staged] == ["round-01.prompt.md", "round-01.md"]
    manager._cleanup_input_root(input_root)


def test_stage_history_charges_the_summary_first_and_never_drops_it(
    tmp_path: Path,
) -> None:
    # The summary stands in for every retired round, so it is mandatory and is
    # charged before any round competes for the remaining budget.
    bounded = lambda settings: replace(settings, stateless_history_limit=120)
    manager, _, session_id, store = setup_manager(
        tmp_path,
        settings_transform=bounded,
    )
    config = store.load_session(session_id)
    seed_rounds(store, config, (1, 2, 3), size=20)
    config.context_baseline_round = 1
    store.save_session(config)
    write_summary(store, config, "S" * 60, source_round=1)

    input_root, staged = manager._stage_history(store, config, 4)

    assert [path.name for path in staged] == [
        "summary.md",
        "round-03.prompt.md",
        "round-03.md",
    ]
    manifest = json.loads((input_root / "history" / "manifest.json").read_text())
    assert manifest["summary_bytes"] == 60
    assert manifest["summary_source_round"] == 1
    assert manifest["included_rounds"] == [3]
    assert manifest["omitted_rounds"] == [2]
    manager._cleanup_input_root(input_root)


def test_stage_history_fails_when_the_summary_cannot_fit_with_the_newest_round(
    tmp_path: Path,
) -> None:
    bounded = lambda settings: replace(settings, stateless_history_limit=100)
    manager, _, session_id, store = setup_manager(
        tmp_path,
        settings_transform=bounded,
    )
    config = store.load_session(session_id)
    seed_rounds(store, config, (1,), size=30)
    write_summary(store, config, "S" * 90, source_round=1)

    with pytest.raises(StorageError, match="summary"):
        manager._stage_history(store, config, 2)

    # Nothing is silently dropped, and the boundary survives the refusal.
    reloaded = store.load_session(session_id)
    assert reloaded.context_summary is not None
    assert not (store.workspace_dir(session_id) / "inputs/round-02").exists()


def test_stage_history_fails_closed_on_a_tampered_summary(tmp_path: Path) -> None:
    manager, _, session_id, store = setup_manager(tmp_path)
    config = store.load_session(session_id)
    seed_rounds(store, config, (1,))
    write_summary(store, config, "Original summary", source_round=1)
    (store.context_dir(session_id) / "summary-01.md").write_text("Tampered")

    with pytest.raises(OwnershipError):
        manager._stage_history(store, config, 2)

    reloaded = store.load_session(session_id)
    assert reloaded.context_summary is not None
    assert reloaded.context_baseline_round == config.context_baseline_round


@pytest.mark.asyncio
async def test_codex_occupancy_takes_its_denominator_from_the_rollout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Codex reports the numerator on stdout and the window only in the rollout,
    # so the observation is only complete once the two are joined.
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        mode="usage-no-window",
        agent="codex",
    )
    manager.settings.codex_home.mkdir(mode=0o700, parents=True)
    (manager.settings.codex_home / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        "app.runner.read_codex_rollout_state",
        lambda *_args, **_kwargs: CodexRolloutState([], context_window=258_400),
    )

    await manager.wait(await manager.start(project_id, session_id, "Question"))

    observation = store.load_session(session_id).context_observation
    assert observation is not None
    assert observation.used_tokens == 14
    assert observation.context_window == 258_400


@pytest.mark.asyncio
async def test_codex_round_is_billed_and_sized_from_its_rollout_segment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # codex-cli 0.162.1 reports a resumed thread's running total on stdout;
    # the rollout segment is this round.
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        mode="usage-no-window",
        agent="codex",
    )
    manager.settings.codex_home.mkdir(mode=0o700, parents=True)
    (manager.settings.codex_home / "auth.json").write_text("{}", encoding="utf-8")
    round_usage = TurnUsage(
        input_tokens=32777, output_tokens=5, cache_read_tokens=32640,
        cache_creation_tokens=0, reasoning_tokens=0,
    )
    monkeypatch.setattr(
        "app.runner.read_codex_rollout_state",
        lambda *_args, **_kwargs: CodexRolloutState(
            [], context_window=258_400, turn_usage=round_usage, last_tokens=32782
        ),
    )

    record = await manager.wait(await manager.start(project_id, session_id, "Question"))

    assert record.usage == round_usage
    observation = store.load_session(session_id).context_observation
    assert (observation.used_tokens, observation.context_window) == (32782, 258_400)
    assert observation.numerator_source == "codex_last_token_usage"


def _resume_codex(store, session_id) -> None:
    config = store.load_session(session_id)
    config.cli_session_id = "01900000-0000-7000-8000-000000000003"
    store.save_session(config)


@pytest.mark.asyncio
async def test_a_resumed_codex_round_without_its_segment_start_has_unknown_billing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, project_id, session_id, store = setup_manager(
        tmp_path, mode="usage-no-window", agent="codex",
    )
    manager.settings.codex_home.mkdir(mode=0o700, parents=True)
    (manager.settings.codex_home / "auth.json").write_text("{}", encoding="utf-8")
    _resume_codex(store, session_id)
    monkeypatch.setattr(
        "app.runner.read_codex_rollout_state",
        lambda *_args, **_kwargs: CodexRolloutState([], turn_usage=None, last_tokens=32782),
    )

    record = await manager.wait(await manager.start(project_id, session_id, "Question"))

    # Stdout reported 11 + 3 here; on a resumed 0.162.1 turn that is the
    # thread's running total, so it must not be stored as this round's bill.
    assert record.usage is None
    assert store.load_session(session_id).context_observation.used_tokens == 32782


@pytest.mark.asyncio
async def test_a_resumed_codex_round_without_rollout_figures_keeps_no_stdout_reading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, project_id, session_id, store = setup_manager(
        tmp_path, mode="usage-no-window", agent="codex",
    )
    manager.settings.codex_home.mkdir(mode=0o700, parents=True)
    (manager.settings.codex_home / "auth.json").write_text("{}", encoding="utf-8")
    _resume_codex(store, session_id)
    monkeypatch.setattr(
        "app.runner.read_codex_rollout_state",
        lambda *_args, **_kwargs: CodexRolloutState([]),
    )

    record = await manager.wait(await manager.start(project_id, session_id, "Question"))

    assert record.usage is None
    assert store.load_session(session_id).context_observation is None


@pytest.mark.asyncio
async def test_a_resumed_codex_round_never_takes_the_previous_turns_segment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, project_id, session_id, store = setup_manager(
        tmp_path, mode="usage-no-window", agent="codex",
    )
    home = manager.settings.codex_home
    home.mkdir(mode=0o700, parents=True)
    (home / "auth.json").write_text("{}", encoding="utf-8")
    _resume_codex(store, session_id)
    thread = "01900000-0000-7000-8000-000000000003"
    day = home / "sessions" / "2026" / "10" / "16"
    day.mkdir(parents=True)
    counts = {"input_tokens": 32777, "cached_input_tokens": 32640, "output_tokens": 5,
              "reasoning_output_tokens": 0, "cache_write_input_tokens": 0, "total_tokens": 32782}
    # The previous run's turn, written long before this round started; this
    # run's process (the fake CLI) writes no rollout at all.
    (day / f"rollout-2026-10-16T10-00-00-{thread}.jsonl").write_text(
        "".join(
            json.dumps({"timestamp": "2026-10-16T10:00:00.000Z", "type": "event_msg", "payload": payload}) + "\n"
            for payload in (
                {"type": "task_started", "turn_id": "previous"},
                {"type": "token_count", "info": {"last_token_usage": counts, "total_token_usage": counts}, "rate_limits": None},
            )
        ),
        encoding="utf-8",
    )
    calls: list[dict] = []

    def reader(codex_home, _thread_id, **kwargs):
        calls.append(kwargs)
        return read_codex_rollout_state(codex_home, thread, **kwargs)

    monkeypatch.setattr("app.runner.read_codex_rollout_state", reader)

    record = await manager.wait(await manager.start(project_id, session_id, "Question"))

    assert calls and calls[0]["turn_since"] is not None
    assert record.usage is None
    assert store.load_session(session_id).context_observation is None


@pytest.mark.asyncio
async def test_clear_context_retires_every_round_and_the_native_session(
    tmp_path: Path,
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    config = store.load_session(session_id)
    seed_rounds(store, config, (1, 2))
    write_summary(store, config, "Old summary", source_round=1)
    config = store.load_session(session_id)
    config.cli_session_id = "native-abc"
    config.context_observation = ContextObservation(
        used_tokens=10,
        context_window=100,
        numerator_source="claude_final_assistant",
        resolved_model="fake",
        round_n=2,
        observed_at="2026-07-17T00:00:02Z",
    )
    store.save_session(config)

    await manager.clear_context(project_id, session_id)

    cleared = store.load_session(session_id)
    assert cleared.context_baseline_round == 2
    assert cleared.context_summary is None
    assert cleared.cli_session_id is None
    assert cleared.context_observation is None
    # The rounds themselves stay: Clear retires context, it does not delete history.
    assert [record.n for record in cleared.rounds] == [1, 2]
    input_root, staged = manager._stage_history(store, cleared, 3)
    assert staged == []
    manager._cleanup_input_root(input_root)


@pytest.mark.asyncio
async def test_clear_context_refuses_a_busy_session(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="sleep")
    key = await manager.start(project_id, session_id, "Keep running")

    with pytest.raises(SessionBusy):
        await manager.clear_context(project_id, session_id)

    await manager.cancel(key)
    await manager.wait(key)
    assert store.load_session(session_id).context_baseline_round == 0


@pytest.mark.asyncio
async def test_compact_commits_one_summary_and_retires_what_it_summarized(
    tmp_path: Path,
) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        contexts=contexts,
    )
    config = store.load_session(session_id)
    seed_rounds(store, config, (1, 2))
    config = store.load_session(session_id)
    config.cli_session_id = "native-abc"
    store.save_session(config)

    record = await manager.wait(await manager.compact(project_id, session_id))

    assert record.status == "complete"
    assert record.source.type == "compact"
    committed = store.load_session(session_id)
    summary = committed.context_summary
    assert summary is not None
    assert summary.source_round == record.n
    assert store.load_context_summary(session_id, summary, 4096) == b"Hello"
    # The compaction round retires the rounds it read *and itself*, in one
    # comparison, and the native session goes with them.
    assert committed.context_baseline_round == record.n
    assert committed.cli_session_id is None
    assert committed.context_observation is None
    # A compaction is never a native resume: a successful call advances
    # provider state that a later failed commit could not roll back.
    assert contexts[-1].resume_strategy == "stateless"
    assert contexts[-1].resume_id is None
    assert [path.name for path in contexts[-1].staged_history] == [
        "round-01.prompt.md",
        "round-01.md",
        "round-02.prompt.md",
        "round-02.md",
    ]

    # The next ordinary turn carries the summary and none of the retired rounds.
    await manager.wait(await manager.start(project_id, session_id, "Continue"))
    assert [path.name for path in contexts[-1].staged_history] == ["summary.md"]


@pytest.mark.asyncio
async def test_compact_stages_every_unretired_round_past_ordinary_budgets(
    tmp_path: Path,
) -> None:
    # The ordinary history builder drops rounds once its budgets are hit;
    # advancing the baseline past a round nothing summarized would discard it
    # permanently, so compaction reads them all or refuses.
    contexts: list[RunContext] = []
    tight = lambda settings: replace(
        settings,
        stateless_round_limit=1,
        stateless_history_limit=64,
    )
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        contexts=contexts,
        settings_transform=tight,
    )
    config = store.load_session(session_id)
    seed_rounds(store, config, (1, 2, 3), size=20)

    await manager.wait(await manager.compact(project_id, session_id))

    assert [path.name for path in contexts[-1].staged_history] == [
        "round-01.prompt.md",
        "round-01.md",
        "round-02.prompt.md",
        "round-02.md",
        "round-03.prompt.md",
        "round-03.md",
    ]


@pytest.mark.asyncio
async def test_compact_refuses_a_snapshot_over_the_input_limit(
    tmp_path: Path,
) -> None:
    small = lambda settings: replace(settings, compact_input_limit=32)
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        settings_transform=small,
    )
    config = store.load_session(session_id)
    seed_rounds(store, config, (1, 2), size=20)

    with pytest.raises(StorageError, match="compaction input"):
        await manager.compact(project_id, session_id)

    unchanged = store.load_session(session_id)
    assert unchanged.context_baseline_round == 0
    assert unchanged.context_summary is None
    assert unchanged.rounds == config.rounds
    assert unchanged.status == "idle"


@pytest.mark.asyncio
async def test_a_failed_compaction_leaves_the_boundary_exactly_as_it_was(
    tmp_path: Path,
) -> None:
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        mode="provider-error",
    )
    config = store.load_session(session_id)
    seed_rounds(store, config, (1,))
    config = store.load_session(session_id)
    config.cli_session_id = "native-abc"
    store.save_session(config)

    record = await manager.wait(await manager.compact(project_id, session_id))

    assert record.status == "error"
    reloaded = store.load_session(session_id)
    assert reloaded.context_baseline_round == 0
    assert reloaded.context_summary is None
    # The native session is only surrendered by a compaction that committed.
    assert reloaded.cli_session_id == "native-abc"


@pytest.mark.asyncio
async def test_a_summary_over_the_output_limit_fails_without_committing(
    tmp_path: Path,
) -> None:
    small = lambda settings: replace(settings, compact_output_limit=3)
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        settings_transform=small,
    )
    config = store.load_session(session_id)
    seed_rounds(store, config, (1,))

    record = await manager.wait(await manager.compact(project_id, session_id))

    assert record.status == "error"
    assert "summary" in (record.error or "")
    reloaded = store.load_session(session_id)
    assert reloaded.context_summary is None
    assert reloaded.context_baseline_round == 0


@pytest.mark.asyncio
async def test_compact_refuses_a_busy_session(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="sleep")
    key = await manager.start(project_id, session_id, "Keep running")

    with pytest.raises(SessionBusy):
        await manager.compact(project_id, session_id)

    await manager.cancel(key)
    await manager.wait(key)


@pytest.mark.asyncio
async def test_migrated_legacy_workspace_continues_statelessly(
    tmp_path: Path,
) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        contexts=contexts,
    )
    named_directory = store.session_dir(session_id)
    os.replace(named_directory, store.sessions_root / session_id)
    store._invalidate_session_directory_cache()

    first_key = await manager.start(project_id, session_id, "First")
    first = await manager.wait(first_key)
    assert first.status == "complete"
    assert store.load_session(session_id).cli_session_id == "fake-native-session"

    migrated = store.migrate_session_directories()
    assert migrated.complete
    assert store.load_session(session_id).cli_session_id is None

    second_key = await manager.start(project_id, session_id, "Continue")
    second = await manager.wait(second_key)

    assert second.status == "complete"
    assert contexts[-1].resume_strategy == "stateless"
    assert contexts[-1].resume_id is None
    assert [path.name for path in contexts[-1].staged_history] == [
        "round-01.prompt.md",
        "round-01.md",
    ]
    assert STATELESS_CONTINUATION_WARNING in second.warnings
    assert store.load_session(session_id).cli_session_id == "fake-native-session"


@pytest.mark.asyncio
async def test_a_rate_limit_event_reaches_the_shared_account_wide_monitor(
    tmp_path: Path,
) -> None:
    manager, project_id, session_id, _ = setup_manager(tmp_path, mode="rate-limit")

    key = await manager.start(project_id, session_id, "Ask")
    record = await manager.wait(key)

    assert record.status == "complete"
    observed = manager.usage.report("fake", "five_hour")
    assert observed.status == "rejected"
    assert observed.source == "claude_rate_limit_event"


@pytest.mark.asyncio
async def test_quota_write_failure_warns_without_failing_a_successful_round(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_usage_write(*_args, **_kwargs) -> None:
        raise OSError("read-only quota store")

    monkeypatch.setattr("app.usage.atomic_write_owned_json", fail_usage_write)
    manager, project_id, session_id, _ = setup_manager(tmp_path, mode="rate-limit")

    record = await manager.wait(await manager.start(project_id, session_id, "Ask"))

    assert record.status == "complete"
    assert record.warnings == [
        "quota state could not be persisted; it will not survive a restart"
    ]
    assert manager.usage.durability_degraded is True
    assert manager.usage.report("fake", "five_hour").status == "rejected"


def write_codex_rollout(home: Path, thread_id: str) -> None:
    directory = home / "codex-home" / "sessions" / "2026" / "09" / "07"
    directory.mkdir(parents=True)
    (directory / f"rollout-2026-09-07T10-02-47-{thread_id}.jsonl").write_text(
        json.dumps(
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {
                            "used_percent": 94.0,
                            "window_minutes": 300,
                            "resets_at": int(time.time()) + 3600,
                        }
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_an_auto_turn_still_seeds_codex_quota_from_its_own_rollout(
    tmp_path: Path,
) -> None:
    """Every Auto turn sets `ignore_returned_session`, and that is exactly where
    pause decisions matter, so the thread id is captured separately from the
    resumable session id it deliberately discards."""

    manager, project_id, session_id, store = setup_manager(tmp_path, agent="codex")
    (manager.settings.codex_home).mkdir(parents=True, exist_ok=True)
    (manager.settings.codex_home / "auth.json").write_text("{}", encoding="utf-8")
    write_codex_rollout(manager.settings.home, "fake-native-session")
    auto_record = create_runner_auto_record(
        store, session_id, status="preparing", agent="codex"
    )

    async with manager.locks.registry_project_sessions(project_id, [session_id]):
        key = await manager.start_auto_locked(
            project_id,
            session_id,
            auto_run_request(store, auto_record, phase="preparation"),
        )
    record = await manager.wait(key)

    assert record.status == "complete"
    assert store.load_session(session_id).cli_session_id is None
    assert manager.usage.report("codex", "five_hour").used_percent == 94.0


def ready_build_project(store: ProjectStore) -> None:
    store.set_coding_enabled(True)
    store.set_network_allowlist(["pypi.org"])
    store.set_coding_env(CodingEnvState(status="ready", tool="venv"))


def record_spawns(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    spawned: list[dict] = []
    original = asyncio.create_subprocess_exec

    async def recording(*argv, **kwargs):
        env = dict(kwargs.get("env") or {})
        temp = Path(env["TMPDIR"])
        spawned.append(
            {
                "argv0": argv[0],
                "cwd": Path(kwargs["cwd"]),
                "env": env,
                "tmp_entries": sorted(path.name for path in temp.iterdir()),
                "tmp_mode": temp.stat().st_mode & 0o777,
            }
        )
        return await original(*argv, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", recording)
    return spawned


async def run_auto_turn(manager, project_id, session_id, store):
    record = create_runner_auto_record(store, session_id, status="discussing")
    request = auto_run_request(store, record, phase="discussion")
    async with manager.locks.registry_project_sessions(project_id, [session_id]):
        key = await manager.start_auto_locked(project_id, session_id, request)
    return await manager.wait(key)


@pytest.mark.asyncio
async def test_discussion_auto_turn_is_unchanged(tmp_path, monkeypatch) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    ready_build_project(store)
    spawned = record_spawns(monkeypatch)

    await run_auto_turn(manager, project_id, session_id, store)

    assert contexts[0].coding is None
    assert spawned[0]["cwd"] == store.workspace_dir(session_id)
    assert spawned[0]["env"]["TMPDIR"] == str(store.workspace_dir(session_id) / ".tmp")
    assert "VIRTUAL_ENV" not in spawned[0]["env"]


@pytest.mark.asyncio
async def test_developer_tools_dir_is_cached_between_build_turns(tmp_path, monkeypatch) -> None:
    manager, _project_id, _session_id, _store = setup_manager(tmp_path, contexts=[])
    calls: list[dict] = []
    monkeypatch.setattr(
        "app.runner.developer_tools_dir", lambda environ: calls.append(environ) or None
    )

    assert await manager.developer_tools() is None
    assert await manager.developer_tools() is None
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_failing_rollout_read_never_strands_the_round(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="usage-no-window", agent="codex")
    manager.settings.codex_home.mkdir(mode=0o700, parents=True)
    (manager.settings.codex_home / "auth.json").write_text("{}", encoding="utf-8")
    _resume_codex(store, session_id)

    def broken(*_args, **_kwargs):
        raise RuntimeError("rollout unreadable")

    monkeypatch.setattr("app.runner.read_codex_rollout_state", broken)

    record = await asyncio.wait_for(
        manager.wait(await manager.start(project_id, session_id, "Question")), 10
    )

    assert record.status == "complete"
    assert record.usage is None
    assert "Codex usage could not be read from its rollout" in record.warnings


@pytest.mark.asyncio
async def test_an_unexpected_finalization_failure_ends_the_round(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)

    def broken(**_kwargs):
        raise RuntimeError("finalization broke")

    monkeypatch.setattr("app.runner.CompletedRun", broken)
    key = await manager.start(project_id, session_id, "Question")

    try:
        record = await asyncio.wait_for(manager.wait(key), 10)
    except RuntimeError as exc:
        assert "finalization broke" in str(exc)
    else:  # the wait started after the round left the active set
        assert record.status == "error"
    assert manager.active_key(project_id, session_id) is None
    saved = store.load_session(session_id)
    assert saved.status == "error"
    assert saved.rounds[-1].status == "error"
    assert "finalization broke" in (saved.rounds[-1].error or "")


@pytest.mark.asyncio
async def test_an_adopted_conda_env_is_activated_as_conda(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)
    (store.project_path / ".venv" / "conda-meta").mkdir()
    await manager.wait(await manager.start(project_id, session_id, "Use the environment"))

    shell = shell_only_environment(contexts[-1].coding)
    assert shell["CONDA_PREFIX"] == str(store.project_path / ".venv")
    assert "VIRTUAL_ENV" not in shell


def _chat_skill(tmp_path: Path, description: str = "Viết tự nhiên.") -> Path:
    skill = tmp_path / "src" / "vi-humanize" / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text(f"---\nname: vi-humanize\ndescription: {description}\n---\n")
    return skill


@pytest.mark.asyncio
async def test_a_chat_turn_reads_the_chat_skills_without_changing_the_prompt(tmp_path: Path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    skill = _chat_skill(tmp_path)
    store.set_chat_skills([str(skill)])

    await manager.wait(await manager.start(project_id, session_id, "Question"))

    folder = store.root / "skills" / "chat"
    index = store.root / "skills" / "chat-index.md"
    assert (folder / "vi-humanize" / "SKILL.md").read_bytes() == skill.read_bytes()
    assert f"Skills you may read are listed in {index.as_posix()}" in contexts[0].system_note
    assert contexts[0].user_prompt == "Question"
    assert (store.rounds_dir(session_id) / "round-01.prompt.md").read_text() == "Question"


@pytest.mark.asyncio
async def test_a_chat_turn_without_chat_skills_has_no_skills_note(tmp_path: Path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)

    await manager.wait(await manager.start(project_id, session_id, "Question"))

    assert "Skills you may read" not in contexts[0].system_note
    assert not (store.root / "skills" / "chat").exists()


@pytest.mark.asyncio
async def test_a_bad_chat_skill_refuses_the_send_before_a_round(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    skill = _chat_skill(tmp_path)
    store.set_chat_skills([str(skill)])
    skill.unlink()

    with pytest.raises(StorageError, match="^Skill file changed or is unavailable: "):
        await manager.start(project_id, session_id, "Question")
    assert store.load_session(session_id).rounds == []


@pytest.mark.asyncio
async def test_the_chat_folder_is_not_rewritten_while_another_agent_replies(tmp_path: Path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    skill = _chat_skill(tmp_path)
    store.set_chat_skills([str(skill)])
    await manager.wait(await manager.start(project_id, session_id, "First"))
    other = session("b" * 32, mode="sleep")
    store.create_session(other)
    await manager.start(project_id, other.id, "Hold")
    _chat_skill(tmp_path, "EDITED")

    await manager.wait(await manager.start(project_id, session_id, "Second"))

    copied = store.root / "skills" / "chat" / "vi-humanize" / "SKILL.md"
    assert "EDITED" not in copied.read_text()
    assert "Skills you may read" in contexts[-1].system_note
    await manager.shutdown()


@pytest.mark.asyncio
async def test_a_bad_chat_skill_is_refused_even_while_another_agent_replies(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    skill = _chat_skill(tmp_path)
    store.set_chat_skills([str(skill)])
    await manager.wait(await manager.start(project_id, session_id, "First"))
    other = session("b" * 32, mode="sleep")
    store.create_session(other)
    await manager.start(project_id, other.id, "Hold")
    skill.unlink()
    (tmp_path / "elsewhere.md").write_text("---\nname: x\n---\n")
    skill.symlink_to(tmp_path / "elsewhere.md")

    with pytest.raises(StorageError, match="^Skill file changed or is unavailable: "):
        await manager.start(project_id, session_id, "Second")
    assert len(store.load_session(session_id).rounds) == 1
    await manager.shutdown()


@pytest.mark.asyncio
async def test_a_missing_chat_index_is_not_rewritten_while_another_agent_replies(tmp_path: Path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    skill = _chat_skill(tmp_path)
    store.set_chat_skills([str(skill)])
    await manager.wait(await manager.start(project_id, session_id, "First"))
    other = session("b" * 32, mode="sleep")
    store.create_session(other)
    await manager.start(project_id, other.id, "Hold")
    (store.root / "skills" / "chat-index.md").unlink()
    copied = store.root / "skills" / "chat" / "vi-humanize" / "SKILL.md"
    before = copied.stat().st_mtime_ns
    _chat_skill(tmp_path, "EDITED")

    record = await manager.wait(await manager.start(project_id, session_id, "Second"))

    assert record.status == "complete"
    assert "Skills you may read" not in contexts[-1].system_note
    assert copied.stat().st_mtime_ns == before
    assert not (store.root / "skills" / "chat-index.md").exists()
    await manager.shutdown()


from app.notes import ChatNoteStore, chat_note_store  # noqa: E402
from app.views import chat_reply_running  # noqa: E402


@pytest.mark.asyncio
async def test_a_pending_chat_note_reaches_the_next_reply_and_is_delivered(tmp_path: Path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    notes = chat_note_store(store, session_id)
    notes.add("Answer in Vietnamese", name="A")

    await manager.wait(await manager.start(project_id, session_id, "Question"))

    view = store.workspace_dir(session_id) / "delibra-notes.json"
    assert (
        f"Notes the user sent to you in this conversation are in {view.as_posix()}"
        in contexts[0].system_note
    )
    assert "delibra-notes-read.json" in contexts[0].system_note
    assert contexts[0].user_prompt == "Question"
    [note] = notes.load().notes
    assert (note.status, note.delivered_to) == ("delivered", [session_id])
    assert not notes.intent_path.exists()


@pytest.mark.asyncio
async def test_marks_written_by_the_reply_are_credited(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="mark-notes")
    notes = chat_note_store(store, session_id)
    notes.add("x", name="A")

    await manager.wait(await manager.start(project_id, session_id, "Question"))

    assert notes.load().notes[0].marked_by == [session_id]


@pytest.mark.asyncio
async def test_a_failed_reply_delivers_nothing(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="nonzero")
    notes = chat_note_store(store, session_id)
    notes.add("x", name="A")

    await manager.wait(await manager.start(project_id, session_id, "Question"))

    assert notes.load().notes[0].status == "pending"
    assert not notes.intent_path.exists()


@pytest.mark.asyncio
async def test_a_reply_whose_end_cannot_be_saved_delivers_nothing(tmp_path: Path, monkeypatch) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    notes = chat_note_store(store, session_id)
    notes.add("x", name="A")
    original = ProjectStore.save_session

    def failing(self, config, *args, **kwargs):
        if config.status != "running":
            raise StorageError("disk full")
        return original(self, config, *args, **kwargs)

    monkeypatch.setattr(ProjectStore, "save_session", failing)
    record = await manager.wait(await manager.start(project_id, session_id, "Question"))
    monkeypatch.undo()

    assert record.status == "error"
    assert notes.load().notes[0].status == "pending"


@pytest.mark.asyncio
async def test_a_reply_saved_before_its_credit_is_credited_after_a_restart(
    tmp_path: Path, monkeypatch
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    notes = chat_note_store(store, session_id)
    notes.add("Only once", name="A")

    def stop(self, session_id):
        raise RuntimeError("the process stops here")

    # The process "stops" between saving the reply and crediting its notes.
    monkeypatch.setattr(ChatNoteStore, "apply_intent", stop)
    first = await manager.wait(await manager.start(project_id, session_id, "First"))
    monkeypatch.undo()
    assert first.status == "complete"
    assert notes.load().notes[0].status == "pending"
    assert notes.intent_path.exists()

    restarted = RunManager(
        registry=manager.registry,
        locks=LockCoordinator(),
        settings=manager.settings,
        adapter_factory=AdapterFactory(),
        final_writer=atomic_write_text,
        codex_executable="/missing/codex",
    )
    config = store.load_session(session_id)
    config.model = "echo-notes"
    store.save_session(config)
    second = await restarted.wait(await restarted.start(project_id, session_id, "Second"))

    assert second.status == "complete"
    assert notes.load().notes[0].status == "delivered"
    assert "Only once" not in (store.rounds_dir(session_id) / "round-02.md").read_text()
    assert not notes.intent_path.exists()


@pytest.mark.asyncio
async def test_replying_is_true_only_during_a_chat_reply(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="sleep")
    assert manager.replying(project_id, session_id) is False
    await manager.start(project_id, session_id, "Hold")
    assert manager.replying(project_id, session_id) is True
    assert chat_reply_running(store.load_session(session_id)) is True
    await manager.shutdown()
    assert manager.replying(project_id, session_id) is False


@pytest.mark.asyncio
async def test_a_compaction_is_not_a_reply(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    await manager.wait(await manager.start(project_id, session_id, "First"))
    config = store.load_session(session_id)
    config.model = "sleep"
    store.save_session(config)

    await manager.compact(project_id, session_id)

    assert store.load_session(session_id).status == "running"
    assert manager.replying(project_id, session_id) is False
    assert chat_reply_running(store.load_session(session_id)) is False
    await manager.shutdown()


@pytest.mark.asyncio
async def test_every_turn_reads_the_global_instruction_unless_the_project_opts_out(tmp_path: Path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    save_global_instruction(manager.settings.home, "Be concise.\n")
    await manager.wait(await manager.start(project_id, session_id, "First"))
    # Edited between turns: the next turn reads the new text.
    save_global_instruction(manager.settings.home, "Cite sources.\n")
    await manager.wait(await manager.start(project_id, session_id, "Second"))
    store.set_use_global_instruction(False)
    await manager.wait(await manager.start(project_id, session_id, "Third"))

    assert [item.global_instruction for item in contexts] == ["Be concise.\n", "Cite sources.\n", ""]
    assert contexts[0].user_prompt == "First"


@pytest.mark.asyncio
async def test_an_unreadable_global_instruction_refuses_the_turn(tmp_path: Path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    (manager.settings.home / "instructions.md").write_bytes(b"\xff")

    with pytest.raises(GlobalInstructionError, match="not valid UTF-8"):
        await manager.start(project_id, session_id, "Question")
    assert store.load_session(session_id).rounds == []
    # Switched off, the project does not read the file at all.
    store.set_use_global_instruction(False)
    await manager.wait(await manager.start(project_id, session_id, "Question"))


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["agent", "project"])
async def test_flagged_deleted_writable_root_is_recreated_before_the_turn(
    tmp_path: Path,
    owner: str,
) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(
        tmp_path,
        contexts=contexts,
    )
    if owner == "project":
        store.set_writable_roots(["out/logs"], create_missing=True)
    else:
        config = store.load_session(session_id)
        config.writable_roots = store.validate_session_writable_roots(
            ["out/logs"], create_missing=True
        )
        config.create_missing_writable_roots = True
        store.save_session(config)
    shutil.rmtree(store.project_path / "out")

    await manager.wait(await manager.start(project_id, session_id, "Question"))

    assert (store.project_path / "out" / "logs").is_dir()
    assert contexts[0].writable_roots == (store.project_path / "out" / "logs",)


def test_require_all_quiescent_locked_refuses_a_running_agent_and_writes_nothing(
    tmp_path: Path,
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    idle = session("b" * 32)
    idle.cli_session_id = "native-b"
    store.create_session(idle)
    running = store.load_session(session_id)
    running.status = "running"
    store.save_session(running)

    with pytest.raises(SessionBusy):
        manager.require_all_quiescent_locked(store, project_id)

    assert store.load_session("b" * 32).cli_session_id == "native-b"
    running.status = "idle"
    store.save_session(running)
    assert sorted(
        config.id for config in manager.require_all_quiescent_locked(store, project_id)
    ) == sorted([session_id, "b" * 32])


@pytest.mark.asyncio
async def test_a_failed_turn_logs_a_warning_without_its_text(tmp_path, caplog) -> None:
    caplog.set_level(logging.WARNING, logger="app.runner")
    manager, project_id, session_id, _store = setup_manager(tmp_path, mode="provider-error")

    record = await manager.wait(await manager.start(project_id, session_id, "SECRET question"))

    lines = [r.getMessage() for r in caplog.records if r.name == "app.runner"]
    assert (
        f"Turn failed: project {project_id}, agent {session_id}, round {record.n}, "
        f"category {record.error_category}"
    ) in lines
    assert not any("SECRET" in line for line in lines)


def _save_roots_mid_turn(monkeypatch: pytest.MonkeyPatch, store: ProjectStore, roots: list[str]) -> None:
    """Save project writable roots while the turn's process streams (no lock held)."""

    real = FakeAdapter.parse_line
    done: list[bool] = []

    def parse_line(self, line):
        if not done:
            done.append(True)
            store.set_writable_roots(roots)
        return real(self, line)

    monkeypatch.setattr(FakeAdapter, "parse_line", parse_line)


@pytest.mark.asyncio
async def test_a_roots_save_during_a_turn_still_resets_the_native_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    (store.project_path / "out").mkdir()
    first = await manager.wait(await manager.start(project_id, session_id, "One"))
    assert first.status == "complete"
    assert store.load_session(session_id).cli_session_id is not None

    _save_roots_mid_turn(monkeypatch, store, ["out"])
    second = await manager.wait(await manager.start(project_id, session_id, "Two"))
    assert second.status == "complete"
    # The id this turn returned was made with the old roots: never resumed.
    assert store.load_session(session_id).cli_session_id is None

    await manager.wait(await manager.start(project_id, session_id, "Three"))
    assert contexts[-1].resume_id is None


@pytest.mark.asyncio
async def test_a_roots_save_during_an_auto_turn_still_resets_the_native_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    (store.project_path / "out").mkdir()
    config = store.load_session(session_id)
    config.cli_session_id = "preserved-native-session"
    store.save_session(config)
    auto_record = create_runner_auto_record(store, session_id, status="preparing")

    _save_roots_mid_turn(monkeypatch, store, ["out"])
    async with manager.locks.registry_project_sessions(project_id, [session_id]):
        key = await manager.start_auto_locked(
            project_id, session_id, auto_run_request(store, auto_record, phase="preparation")
        )
    await manager.wait(key)

    assert store.load_session(session_id).cli_session_id is None


class RecordingDownloads:
    def __init__(self) -> None:
        self.events: list[tuple[str, object]] = []

    def begin_turn(self, turn) -> None:
        self.events.append(("begin", turn))

    async def stop_watch(self, turn) -> None:
        self.events.append(("stop", turn))

    def harvest(self, turn, *, final: bool) -> None:
        self.events.append(("harvest", final))

    def agents_stopped(self, _project_id, _store_root, _session_ids) -> None:
        pass

    def end_turn(self, turn) -> None:
        self.events.append(("end", turn))

    def publish(self, project_id) -> None:
        self.events.append(("publish", project_id))


@pytest.mark.asyncio
async def test_a_failed_finalize_still_ends_the_chat_download_turn(tmp_path: Path, monkeypatch) -> None:
    # Review round 1 (pre-existing, now inconsistent): the fallback path ends the turn too.
    manager, project_id, session_id, store = setup_manager(tmp_path)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, approval="automatic")
    store.replace_coding_policy(policy)
    downloads = RecordingDownloads()
    manager.downloads = downloads

    async def broken(active, returncode):
        raise RuntimeError("injected")

    monkeypatch.setattr(manager, "_finalize_locked", broken)
    key = await manager.start(project_id, session_id, "Find the paper")
    with pytest.raises(RuntimeError):
        await manager.wait(key)
    assert [kind for kind, _ in downloads.events] == ["begin", "stop", "harvest", "end"]  # requests kept


@pytest.mark.asyncio
async def test_a_chat_reply_gets_downloads_when_they_are_on(tmp_path: Path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, approval="automatic")
    store.replace_coding_policy(policy)
    downloads = RecordingDownloads()
    manager.downloads = downloads

    record = await manager.wait(await manager.start(project_id, session_id, "Find the paper"))

    workspace = store.workspace_dir(session_id)
    assert (workspace / "downloads" / "requests").is_dir()
    assert f"{(workspace / 'downloads' / 'requests').as_posix()}/" in contexts[0].system_note
    assert "read the status file again later in your turn" in contexts[0].system_note
    turn = downloads.events[0][1]
    assert (turn.auto_run, turn.round_n, turn.session_id) == (0, record.n, session_id)
    assert [kind for kind, _ in downloads.events] == ["begin", "stop", "harvest", "end"]


@pytest.mark.asyncio
async def test_a_chat_reply_has_no_downloads_when_they_are_off(tmp_path: Path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(convert=False)
    store.replace_coding_policy(policy)
    manager.downloads = RecordingDownloads()

    await manager.wait(await manager.start(project_id, session_id, "Hi"))

    assert "downloads/requests" not in contexts[0].system_note
    assert manager.downloads.events == []


@pytest.mark.asyncio
async def test_a_chat_reply_can_convert_with_downloads_off(tmp_path: Path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    downloads = RecordingDownloads()
    manager.downloads = downloads

    await manager.wait(await manager.start(project_id, session_id, "Read the report"))

    workspace = store.workspace_dir(session_id)
    note = contexts[0].system_note
    assert f"{(workspace / 'convert' / 'requests').as_posix()}/ named like c1.json" in note
    assert "downloads/requests" not in note
    turn = downloads.events[0][1]
    assert (turn.convert, turn.policy.enabled) == (True, False)


@pytest.mark.asyncio
async def test_a_chat_reply_has_no_convert_spool_when_conversion_is_off(tmp_path: Path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(convert=False)
    store.replace_coding_policy(policy)
    manager.downloads = RecordingDownloads()

    await manager.wait(await manager.start(project_id, session_id, "Hi"))

    assert "convert/requests" not in contexts[0].system_note
    assert manager.downloads.events == []
    assert not (store.workspace_dir(session_id) / "convert").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("agent, waits", [("claude", False), ("codex", True)])
async def test_only_codex_chat_replies_get_the_wait_loop(tmp_path: Path, agent: str, waits: bool) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts, agent=agent)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, approval="automatic")
    store.replace_coding_policy(policy)
    manager.downloads = RecordingDownloads()

    await manager.wait(await manager.start(project_id, session_id, "Find the paper"))

    note = contexts[0].system_note
    assert ("until grep" in note) is waits
    assert ("read the status file again later in your turn" in note) is not waits


@pytest.mark.asyncio
async def test_chat_notes_are_separate_paragraphs(tmp_path: Path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, approval="automatic")
    store.replace_coding_policy(policy)
    manager.downloads = RecordingDownloads()

    await manager.wait(await manager.start(project_id, session_id, "Find the paper"))

    note = contexts[0].system_note
    assert "\n\nTo get Markdown from a PDF" in note  # the convert note is its own paragraph


@pytest.mark.asyncio
async def test_each_chat_turn_and_compaction_reads_the_prompts(tmp_path: Path) -> None:
    from app.prompts import save_global_prompt

    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    home = manager.settings.home
    save_global_prompt(home, "notes", "GLOBAL-NOTES at {view_path}.{reading}{marking} {sent} {overrides}")
    await manager.wait(await manager.start(project_id, session_id, "First"))
    # Edited between turns: the next turn reads the new text, and a project override wins.
    store.set_prompt_override("notes", "PROJECT-NOTES at {view_path}.{reading}{marking} {sent} {overrides}")
    store.set_prompt_override("compact", "PROJECT-COMPACT summary.")
    await manager.wait(await manager.start(project_id, session_id, "Second"))
    await manager.wait(await manager.compact(project_id, session_id))

    assert "GLOBAL-NOTES at" in contexts[0].system_note
    assert "PROJECT-NOTES at" in contexts[1].system_note and "GLOBAL-NOTES" not in contexts[1].system_note
    assert contexts[2].user_prompt == "PROJECT-COMPACT summary."


@pytest.mark.asyncio
async def test_an_invalid_stored_prompt_refuses_the_chat_turn_before_a_round(tmp_path: Path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    store.set_prompt_override("questions_read", "No placeholders")

    with pytest.raises(StorageError, match=r"^Questions: reading answers prompt is invalid: .*fix it in Settings$"):
        await manager.start(project_id, session_id, "Question")
    assert store.load_session(session_id).rounds == []
    assert contexts == []


# --- Code execution in chat replies (P1a Task 6) ----------------------------


def code_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, version: str = "1", mode: str = "success"):
    from app.coding import CODE_EXECUTION_VERIFIED_VERSIONS

    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(
        tmp_path, contexts=contexts, mode=mode,
        settings_transform=lambda settings: replace(settings, run_timeout=15),
    )
    store.set_coding_enabled(True)
    store.set_network_allowlist(["pypi.org"])
    store.set_coding_env(CodingEnvState(status="ready", tool="venv", dir=".venv"))
    (store.project_path / ".venv" / "bin").mkdir(parents=True)
    (store.project_path / "figures").mkdir()
    config = store.load_session(session_id)
    config.code_execution = True
    store.save_session(config)
    monkeypatch.setitem(CODE_EXECUTION_VERIFIED_VERSIONS, "fake", "1")

    async def cli_version(agent: str) -> str | None:
        return version

    monkeypatch.setattr(manager, "cli_version", cli_version)
    return manager, project_id, session_id, store, contexts


@pytest.mark.asyncio
async def test_chat_reply_of_a_code_execution_agent_gets_the_code_context(tmp_path, monkeypatch) -> None:
    from app.agents.claude import ClaudeAdapter

    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)
    spawned = record_spawns(monkeypatch)

    await manager.wait(await manager.start(project_id, session_id, "Plot it"))

    [context] = contexts
    root = store.project_path
    coding = context.coding
    assert coding is not None
    assert coding.write_dirs == (root / ".venv", root / "figures")
    assert coding.env_dir == root / ".venv"
    assert "You can run shell commands in a sandbox." in context.system_note
    assert f"{root / 'figures'}" in context.system_note
    assert f"({root / '.venv'})" in context.system_note
    [spawn] = spawned
    assert spawn["cwd"] == store.workspace_dir(session_id)
    assert shell_only_environment(coding)["PATH"].split(os.pathsep)[0] == str(root / ".venv" / "bin")
    assert_no_agent_writable_path(spawn["env"]["PATH"], root, store.workspace_dir(session_id), coding)
    config = store.load_session(session_id)
    argv = ClaudeAdapter("claude").build_command(replace(config, agent="claude", effort="low"), context).argv
    assert "Bash" in argv[argv.index("--tools") + 1]


@pytest.mark.asyncio
async def test_approved_grants_and_hosts_reach_the_code_execution_turn(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)
    (store.project_path / "corpus" / "raw").mkdir(parents=True)
    (store.project_path / "shared").mkdir()
    store.update_session_grants(session_id, lambda config: (
        config.code_grants.append("corpus/raw"), config.code_hosts.extend(["api.example.org", "pypi.org"])))
    policy = store.coding_policy()
    policy.code_grants = ["shared"]
    store.replace_coding_policy(policy)

    await manager.wait(await manager.start(project_id, session_id, "Plot it"))

    [context] = contexts
    root = store.project_path
    assert context.coding.write_dirs == (root / ".venv", root / "corpus" / "raw", root / "figures", root / "shared")
    assert context.coding.network_allowlist == ("pypi.org", "api.example.org")
    assert "pypi.org, api.example.org" in context.system_note


@pytest.mark.asyncio
async def test_a_code_execution_reply_gets_fresh_request_and_commit_spools(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)
    workspace = store.workspace_dir(session_id)
    (workspace / "requests" / "outbox").mkdir(parents=True)
    (workspace / "requests" / "outbox" / "old.json").write_text("{}")
    (workspace / "commits" / "results").mkdir(parents=True)
    (workspace / "commits" / "results" / "old.json").write_text("{}")

    await manager.wait(await manager.start(project_id, session_id, "Plot it"))

    for spool in ("requests/outbox", "commits/outbox", "commits/results"):
        assert (workspace / spool).is_dir() and not any((workspace / spool).iterdir())
    note = contexts[0].system_note
    assert f"{workspace / 'requests' / 'outbox'}/" in note
    assert str(store.root / "requests.json") in note
    assert ar_module().RequestStore(store).load().requests == []


def ar_module():
    from app import access_requests

    return access_requests


@pytest.mark.asyncio
async def test_a_request_written_mid_turn_is_saved_before_the_turn_ends(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch, mode="access-request")

    completed = await manager.wait(await manager.start(project_id, session_id, "Crawl it"))

    assert store.load_round_artifact(session_id, completed.n, "output", 10_000) == b"taken live"
    [request] = ar_module().RequestStore(store).load().requests
    assert (request.id, request.agent, request.round, request.auto_run, request.blocking) == (
        "R1", session_id, completed.n, None, True)
    assert [(item.target, item.status) for item in request.items] == [
        ("corpus", "pending"), ("api.example.org", "pending")]


@pytest.mark.asyncio
async def test_harvests_read_git_off_the_event_loop_and_pass_it_on(tmp_path, monkeypatch) -> None:
    import threading

    from app import code_execution, project_git, runner

    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch, mode="access-request")
    threads: list[str] = []

    def off_loop(root):
        threads.append(threading.current_thread().name)
        return project_git.GitReserved()

    def on_loop(root):
        raise AssertionError("git read on the classify path")

    monkeypatch.setattr(runner, "git_reserved", off_loop)
    monkeypatch.setattr(ar_module(), "git_reserved", on_loop)
    monkeypatch.setattr(code_execution, "git_reserved", on_loop)

    completed = await manager.wait(await manager.start(project_id, session_id, "Crawl it"))

    [request] = ar_module().RequestStore(store).load().requests
    assert request.round == completed.n
    assert threads and threading.main_thread().name not in threads, threads


@pytest.mark.asyncio
async def test_an_invalid_request_file_warns_and_is_removed(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch, mode="access-request-bad")

    completed = await manager.wait(await manager.start(project_id, session_id, "Crawl it"))

    assert any(warning.startswith("access request bad.json: access must list 1 to 32 items")
               for warning in completed.warnings)
    assert not (store.workspace_dir(session_id) / "requests" / "outbox" / "bad.json").exists()
    assert ar_module().RequestStore(store).load().requests == []


@pytest.mark.asyncio
async def test_commit_requests_are_executed_live_and_recorded_on_the_round(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch, mode="commit-request")
    root = store.project_path

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    # Delibra's own git calls drop GIT_* variables: isolate them by HOME too.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "no-xdg-config"))
    git("init", "-q", "-b", "main")
    git("config", "user.name", "Tester")
    git("config", "user.email", "tester@example.com")
    (root / "README.md").write_text("readme\n")
    git("add", "README.md")
    git("commit", "-qm", "init")

    completed = await manager.wait(await manager.start(project_id, session_id, "Chart it"))

    results = json.loads(store.load_round_artifact(session_id, completed.n, "output", 10_000))
    sha = git("rev-parse", "HEAD").strip()
    assert results["c1.json"] == {"status": "committed", "commit": sha, "files": 1}
    assert results["c2.json"] == {"status": "refused", "reason": "README.md: outside your write scope"}
    assert git("show", "--name-only", "--format=", "HEAD").split() == ["figures/out.txt"]
    assert f"Delibra-Agent: {store.load_session(session_id).name}" in git("log", "-1", "--format=%B")
    record = next(item for item in store.load_session(session_id).rounds if item.n == completed.n)
    assert record.commits == [
        {"name": "c1.json", "sha": sha, "subject": "Add c1.json", "files": 1},
        {"name": "c2.json", "refused": "README.md: outside your write scope"},
    ]
    note = contexts[0].system_note
    assert f"{store.workspace_dir(session_id) / 'commits' / 'outbox'}/" in note
    assert f"{store.workspace_dir(session_id) / 'commits' / 'results'}/" in note


@pytest.mark.asyncio
async def test_a_code_execution_turn_records_what_it_changed(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch, mode="write-files")
    (store.project_path / "figures" / "old.txt").write_text("old\n")
    (store.project_path / "figures" / "gone.txt").write_text("bye\n")

    completed = await manager.wait(await manager.start(project_id, session_id, "Chart it"))

    record = next(item for item in store.load_session(session_id).rounds if item.n == completed.n)
    assert record.changes is not None
    assert (record.changes["created"], record.changes["modified"], record.changes["deleted"]) == (
        ["figures/new/chart.png"], ["figures/old.txt"], ["figures/gone.txt"])
    assert record.changes["new_dirs"] == ["figures/new"]


@pytest.mark.asyncio
async def test_a_reply_without_code_execution_records_no_change_report(tmp_path) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)

    completed = await manager.wait(await manager.start(project_id, session_id, "Hello"))

    assert next(item for item in store.load_session(session_id).rounds if item.n == completed.n).changes is None


@pytest.mark.asyncio
async def test_a_forced_stateless_reply_does_not_resume_the_native_session(tmp_path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    await manager.wait(await manager.start(project_id, session_id, "First"))
    assert store.load_session(session_id).cli_session_id

    await manager.wait(await manager.start(project_id, session_id, "Again", force_stateless=True))

    assert contexts[1].resume_strategy == "stateless" and contexts[1].resume_id is None


@pytest.mark.asyncio
async def test_a_reply_without_code_execution_gets_no_request_spool(tmp_path) -> None:
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)

    await manager.wait(await manager.start(project_id, session_id, "Hello"))

    assert not (store.workspace_dir(session_id) / "requests").exists()
    assert "requests/outbox" not in contexts[0].system_note


@pytest.mark.asyncio
async def test_code_execution_replies_read_guidance_beside_the_code_skills(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)
    guide = tmp_path / "guide.md"
    guide.write_text("# Use pandas\n")
    store.set_build_guidance([str(guide)])

    await manager.wait(await manager.start(project_id, session_id, "Plot it"))

    copied = store.root / "skills" / "code" / "guidance" / "01-guide.md"
    assert copied.read_text() == "# Use pandas\n"
    assert f"Read the files in {copied.parent} before acting" in contexts[0].system_note


@pytest.mark.asyncio
async def test_without_project_switch_the_agent_replies_without_code(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)
    store.set_coding_enabled(False)

    await manager.wait(await manager.start(project_id, session_id, "Hi"))

    assert contexts[0].coding is None
    assert "sandbox" not in contexts[0].system_note


@pytest.mark.asyncio
async def test_unverified_cli_refuses_the_reply(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch, version="9.0.0")

    with pytest.raises(StorageError, match=r"code execution is not in effect \(fake CLI 9.0.0 is not verified"):
        await manager.start(project_id, session_id, "Hi")

    assert contexts == [] and store.load_session(session_id).rounds == []


def _linux(monkeypatch, admission):
    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    converter_not_qualified(monkeypatch)
    monkeypatch.setattr("app.platform_support.linux_research_admission", admission)


async def _admit(provider, version, **_kw):
    return None


@pytest.mark.asyncio
async def test_on_linux_an_unqualified_provider_is_refused_before_a_round(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)

    async def refuse(provider, version, **_kw):
        return "Claude is not qualified on this system: no evidence for Ubuntu 24.04 on aarch64"

    _linux(monkeypatch, refuse)
    with pytest.raises(StorageError, match="is not qualified on this system: no evidence"):
        await manager.start(project_id, session_id, "Hi")
    assert contexts == [] and store.load_session(session_id).rounds == []


@pytest.mark.asyncio
async def test_on_linux_a_code_enabled_project_runs_plain_research_turns(tmp_path, monkeypatch) -> None:
    # code_project: switch on, environment ready, the agent's code_execution on (as copied from macOS).
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)
    _linux(monkeypatch, _admit)
    key = await manager.start(project_id, session_id, "Hi")
    await manager.wait(key)
    assert contexts and contexts[0].coding is None          # no coding context
    assert len(store.load_session(session_id).rounds) == 1   # an ordinary research round


@pytest.mark.asyncio
async def test_on_macos_the_admission_is_never_consulted(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)

    async def boom(*_a, **_kw):
        raise AssertionError("admission consulted on macOS")

    monkeypatch.setattr("app.platform_support.linux_research_admission", boom)
    key = await manager.start(project_id, session_id, "Hi")
    await manager.wait(key)
    assert contexts[0].coding is not None                    # macOS: code execution as today


@pytest.mark.asyncio
async def test_auto_request_flag_must_match_the_participant(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)
    record = create_runner_auto_record(store, session_id, status="discussing")
    store.save_auto_run(record)
    request = auto_run_request(store, record, phase="discussion")
    async with manager.locks.registry_project_sessions(project_id, [session_id]):
        with pytest.raises(StorageError, match="code execution flag"):
            await manager.start_auto_locked(project_id, session_id, request)
        key = await manager.start_auto_locked(project_id, session_id, replace(request, code_execution=True))
    await manager.wait(key)

    coding = contexts[0].coding
    assert coding is not None


def assert_no_agent_writable_path(path: str, root: Path, workspace: Path, coding) -> None:
    """R1-S1: nothing an agent can write is on the CLI process's own PATH."""

    writable = [coding.env_dir, *coding.write_dirs, workspace, coding.temp_dir, root]
    for entry in path.split(os.pathsep):
        if not entry:
            continue
        resolved = Path(entry).resolve()
        assert not any(resolved == item.resolve() or resolved.is_relative_to(item.resolve()) for item in writable), entry


@pytest.mark.asyncio
async def test_a_claude_code_turn_gets_the_env_path_through_a_delibra_owned_env_file(tmp_path, monkeypatch) -> None:
    from app.coding import CODE_EXECUTION_VERIFIED_VERSIONS

    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts, agent="claude")
    store.set_coding_enabled(True)
    store.set_coding_env(CodingEnvState(status="ready", tool="venv", dir=".venv"))
    (store.project_path / ".venv" / "bin").mkdir(parents=True)
    config = store.load_session(session_id)
    config.code_execution = True
    store.save_session(config)
    monkeypatch.setitem(CODE_EXECUTION_VERIFIED_VERSIONS, "claude", "1")

    async def cli_version(agent: str) -> str | None:
        return "1"

    monkeypatch.setattr(manager, "cli_version", cli_version)
    spawned = record_spawns(monkeypatch)

    await manager.wait(await manager.start(project_id, session_id, "Plot it"))

    env = spawned[0]["env"]
    coding = contexts[0].coding
    assert_no_agent_writable_path(env["PATH"], store.project_path, store.workspace_dir(session_id), coding)
    env_file = Path(env["CLAUDE_ENV_FILE"])
    # Outside everything the agent may write: Delibra's home, mode 0600.
    assert env_file.is_relative_to(manager.settings.home) and not env_file.is_relative_to(coding.temp_dir)
    assert env_file.stat().st_mode & 0o777 == 0o600
    script = env_file.read_text()
    assert f"export PATH={shlex.quote(shell_only_environment(coding)['PATH'])}" in script
    assert f"export VIRTUAL_ENV={shlex.quote(str(store.project_path / '.venv'))}" in script


def test_the_app_starts_clis_by_absolute_path(tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from app.main import create_app

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("claude", "codex"):
        (bin_dir / name).write_text("#!/bin/sh\nexit 1\n")
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    app = create_app(settings_override=Settings(home=tmp_path / "home"))
    with TestClient(app, base_url="http://localhost"):
        commands = app.state.auto_manager.provider_commands
    assert commands == {"claude": str(bin_dir / "claude"), "codex": str(bin_dir / "codex")}


class LeavesAChildAdapter(FakeAdapter):
    """A CLI that starts a background command (as a shell turn could) and exits."""

    def __init__(self, marker: Path) -> None:
        super().__init__("success")
        self.marker = marker

    def build_command(self, config: SessionConfig, context: RunContext) -> Command:
        script = (f"(sleep 1; touch {shlex.quote(str(self.marker))}) >/dev/null 2>&1 </dev/null & "
                  f"exec {shlex.quote(sys.executable)} {shlex.quote(str(FAKE_CLI))} --mode success")
        return Command(["/bin/sh", "-c", script], context.user_prompt)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [True, False])
async def test_a_shell_turn_leaves_no_background_process_behind(tmp_path, monkeypatch, code) -> None:
    manager, project_id, session_id, store, _contexts = code_project(tmp_path, monkeypatch)
    if not code:
        store.set_coding_enabled(False)
    marker = tmp_path / "background-wrote"
    manager.adapter_factory = lambda config: LeavesAChildAdapter(marker)

    await manager.wait(await manager.start(project_id, session_id, "Plot it"))
    await asyncio.sleep(2)

    # R1-S4: the CLI's process group is killed when a shell turn ends; a turn
    # without a shell keeps today's behaviour.
    assert marker.exists() is (not code)


class PlantsNestedFoldersAdapter(FakeAdapter):
    """A CLI whose shell turn leaves a nested .git and .delibra behind (R3-S2-4)."""

    def __init__(self, plant: str) -> None:
        super().__init__("success")
        self.plant = plant

    def build_command(self, config: SessionConfig, context: RunContext) -> Command:
        script = f"{self.plant} && exec {shlex.quote(sys.executable)} {shlex.quote(str(FAKE_CLI))} --mode success"
        return Command(["/bin/sh", "-c", script], context.user_prompt)


@pytest.mark.asyncio
async def test_nested_git_and_delibra_left_by_a_code_turn_are_quarantined(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, _contexts = code_project(tmp_path, monkeypatch)
    root = store.project_path
    workspace = store.workspace_dir(session_id)
    (root / "figures" / "lib").mkdir()
    (root / "figures" / "lib" / ".git").write_text("gitdir: ../../.git/modules/lib\n")  # a submodule
    plant = " && ".join((
        f"mkdir -p {shlex.quote(str(root / 'figures' / 'repo' / '.git' / 'hooks'))}",
        f"mkdir -p {shlex.quote(str(root / '.venv' / 'x' / '.Delibra'))}",
        f"mkdir -p {shlex.quote(str(workspace / 'w' / '.git'))}",
    ))
    manager.adapter_factory = lambda config: PlantsNestedFoldersAdapter(plant)

    await manager.wait(await manager.start(project_id, session_id, "Plot it"))

    [record] = store.load_session(session_id).rounds
    for folder, name in ((root / "figures" / "repo", ".git"), (workspace / "w", ".git")):
        assert not (folder / name).exists(), folder
        [moved] = [item.name for item in folder.iterdir()]
        assert moved.startswith(f"{name}.quarantined-"), moved
        assert any(f"{name} appeared during this turn and was quarantined" in item and moved in item
                   for item in record.warnings), record.warnings
    assert (root / "figures" / "lib" / ".git").read_text() == "gitdir: ../../.git/modules/lib\n"
    assert (root / ".delibra").is_dir()
    # The environment folder is not scanned (user decision 2026-12-03, performance).
    assert (root / ".venv" / "x" / ".Delibra").is_dir()
    assert not any(".venv" in item for item in record.warnings), record.warnings


@pytest.mark.asyncio
async def test_the_unscanned_environment_folder_keeps_its_sandbox_denies(tmp_path, monkeypatch) -> None:
    from app.agents.claude import ClaudeAdapter
    from app.agents.codex import CodexAdapter

    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)

    await manager.wait(await manager.start(project_id, session_id, "Plot it"))

    [context] = contexts
    env = (store.project_path / ".venv").as_posix()
    assert context.coding.env_dir.as_posix() == env and context.coding.env_dir in context.coding.write_dirs
    config = store.load_session(session_id)
    claude = ClaudeAdapter("claude").build_command(replace(config, agent="claude", effort="high"), context).argv
    deny = json.loads(claude[claude.index("--settings") + 1])["sandbox"]["filesystem"]["denyWrite"]
    tools = claude[claude.index("--disallowedTools") + 1].split(",")
    codex = " ".join(CodexAdapter("codex").build_command(replace(config, agent="codex", effort="high"), context).argv)
    for name in (".git", ".delibra"):
        assert f"{env}/**/{name}" in deny and f"{env}/**/{name}/**" in deny
        assert f"Edit(/{env}/**/{name}/**)" in tools
        assert f'"{env}/**/{name}"="deny"' in codex and f'"{env}/**/{name}/**"="deny"' in codex


@pytest.mark.asyncio
async def test_a_code_turn_leaves_repository_shaped_folders_and_its_temp_folder_alone(tmp_path, monkeypatch) -> None:
    # Accepted risk, approved by the user on 2026-12-03 (performance): only nested
    # .git/.delibra in the roots and the workspace are moved aside; a folder git
    # would open as a repository is not looked for, and the temp folder is not walked.
    manager, project_id, session_id, store, _contexts = code_project(tmp_path, monkeypatch)
    shaped = store.project_path / "figures" / "shaped"
    temp = manager.settings.code_tmp_root / session_id
    plant = " && ".join((
        f"mkdir -p {shlex.quote(str(shaped / 'objects'))} {shlex.quote(str(shaped / 'refs'))}",
        f"printf 'ref: refs/heads/main\\n' > {shlex.quote(str(shaped / 'HEAD'))}",
        f"mkdir -p {shlex.quote(str(temp / 't' / '.git'))}",
    ))
    manager.adapter_factory = lambda config: PlantsNestedFoldersAdapter(plant)

    record = await manager.wait(await manager.start(project_id, session_id, "Plot it"))

    assert record.status == "complete"
    assert sorted(item.name for item in shaped.iterdir()) == ["HEAD", "objects", "refs"]
    assert not any("quarantined" in item for item in record.warnings), record.warnings
    assert not (manager.settings.home / "folder-check").exists()


@pytest.mark.asyncio
async def test_a_network_start_is_refused_under_the_lock_for_a_code_execution_agent(tmp_path, monkeypatch) -> None:
    from app.runner import CodeExecutionLocalOnly

    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)
    # R1-R7: the route checked an older flag; the runner checks again under the lock.
    with pytest.raises(CodeExecutionLocalOnly):
        await manager.start(project_id, session_id, "Plot it", local=False)
    assert contexts == [] and store.load_session(session_id).rounds == []
    config = store.load_session(session_id)
    config.code_execution = False
    store.save_session(config)
    await manager.wait(await manager.start(project_id, session_id, "Hi", local=False))


@pytest.mark.asyncio
async def test_a_symlinked_default_root_is_skipped_with_a_turn_warning(tmp_path, monkeypatch) -> None:
    from app.code_execution import set_global_code_roots

    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    (store.project_path / "data").symlink_to(outside)
    set_global_code_roots(manager.settings.home, ["figures", "data"])

    record = await manager.wait(await manager.start(project_id, session_id, "Plot it"))

    assert contexts[0].coding is not None and store.project_path / "data" not in contexts[0].coding.write_dirs
    assert any("data" in warning and "symlink" in warning for warning in record.warnings), record.warnings


@pytest.mark.asyncio
async def test_the_guidance_note_names_a_folder_that_holds_guidance(tmp_path, monkeypatch) -> None:
    import app.runner as runner_module

    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)
    guide = tmp_path / "guide.md"
    guide.write_text("# Use pandas\n")
    store.set_build_guidance([str(guide)])

    def stale(*_args, **_kwargs):
        return None  # another turn is reading the folder; nothing was copied

    monkeypatch.setattr(runner_module, "refresh_skill_folder", stale)
    await manager.wait(await manager.start(project_id, session_id, "Plot it"))

    assert "guidance from the user" not in contexts[0].system_note  # R1-R10


class BareNameAdapter(FakeAdapter):
    def __init__(self, name: str) -> None:
        super().__init__("success")
        self.name = name

    def build_command(self, config: SessionConfig, context: RunContext) -> Command:
        command = super().build_command(config, context)
        return Command([self.name, *command.argv[1:]], command.stdin)


@pytest.mark.asyncio
async def test_a_cli_by_bare_name_is_found_on_the_servers_path_or_refused(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    bin_dir = tmp_path / "server-bin"
    bin_dir.mkdir()
    (bin_dir / "fake-cli").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    spawned = record_spawns(monkeypatch)

    manager.adapter_factory = lambda config: BareNameAdapter("fake-cli")
    await manager.wait(await manager.start(project_id, session_id, "Hi"))
    assert spawned[0]["argv0"] == str(bin_dir / "fake-cli")

    manager.adapter_factory = lambda config: BareNameAdapter("delibra-missing-cli")
    with pytest.raises(StorageError, match="delibra-missing-cli was not found on this machine's PATH"):
        await manager.start(project_id, session_id, "Hi")


@pytest.mark.asyncio
async def test_stored_base_reads_are_checked_again_at_every_turn(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)
    home = Path.home()
    store.set_coding_env(CodingEnvState(status="ready", tool="venv", dir=".venv",
                                        base_reads=[str(home), str(manager.settings.home)], uv_dir=str(home)))

    record = await manager.wait(await manager.start(project_id, session_id, "Plot it"))

    coding = contexts[0].coding
    # R2-S2-1(b): a planted or stale manifest never widens the sandbox's reads.
    assert home not in coding.read_roots and manager.settings.home not in coding.read_roots
    assert coding.uv_dir is None
    assert any("not granted" in warning for warning in record.warnings), record.warnings


@pytest.mark.asyncio
async def test_a_network_retry_is_refused_under_the_lock_for_a_code_execution_agent(tmp_path, monkeypatch) -> None:
    from app.runner import CodeExecutionLocalOnly

    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch)
    config = store.load_session(session_id)
    config.code_execution = False
    store.save_session(config)
    manager.adapter_factory = lambda config: FakeAdapter("provider-error")
    failed = await manager.wait(await manager.start(project_id, session_id, "Hi", local=False))
    assert failed.status == "error"
    config = store.load_session(session_id)
    config.code_execution = True
    store.save_session(config)

    with pytest.raises(CodeExecutionLocalOnly):  # R2-Q2-3
        await manager.retry(project_id, session_id, failed.n, local=False)
    config = store.load_session(session_id)
    config.code_execution = False
    store.save_session(config)
    manager.adapter_factory = lambda config: FakeAdapter("success")
    retried = await manager.wait(await manager.retry(project_id, session_id, failed.n, local=False))
    assert retried.status == "complete"


@pytest.mark.asyncio
async def test_a_requested_host_that_resolves_privately_is_flagged_on_its_item(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch, mode="access-request")
    monkeypatch.setattr(ar_module(), "system_resolve", lambda host: ["10.0.0.5"])

    await manager.wait(await manager.start(project_id, session_id, "Crawl it"))

    [request] = ar_module().RequestStore(store).load().requests
    assert [(item.target, item.warning) for item in request.items] == [
        ("corpus", None), ("api.example.org", "api.example.org resolves to a private address (10.0.0.5)")]


# --- Removed scans (user decision 2026-12-03: accepted risk) ----------------------------


class NoCodePlantAdapter(FakeAdapter):
    """A turn without code execution that writes into its writable root (as Codex's
    shell or Claude's Write tool can)."""

    def __init__(self, plant: str) -> None:
        super().__init__("success")
        self.plant = plant
        self.contexts: list[RunContext] = []

    def build_command(self, config: SessionConfig, context: RunContext) -> Command:
        assert context.coding is None
        script = f"{self.plant} && exec {shlex.quote(sys.executable)} {shlex.quote(str(FAKE_CLI))} --mode success"
        return Command(["/bin/sh", "-c", script], context.user_prompt)


@pytest.mark.asyncio
async def test_a_turn_without_code_execution_leaves_what_it_wrote(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    notes = store.project_path / "notes"
    notes.mkdir()
    config = store.load_session(session_id)
    config.writable_roots = ["notes"]
    store.save_session(config)
    plant = f"mkdir -p {shlex.quote(str(notes / 'z' / '.git'))}"
    manager.adapter_factory = lambda config: NoCodePlantAdapter(plant)

    record = await manager.wait(await manager.start(project_id, session_id, "Write notes"))

    assert record.status == "complete"
    assert (notes / "z" / ".git").is_dir()
    assert [item.name for item in (notes / "z").iterdir()] == [".git"]
    assert not any(".git" in item for item in record.warnings), record.warnings


@pytest.mark.asyncio
async def test_an_agent_blocked_by_the_removed_folder_check_runs_again(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store = setup_manager(tmp_path)
    path = store.session_dir(session_id) / "config.json"
    data = json.loads(path.read_text())
    data["check_block"] = {"root": "notes", "reason": "not checked (Permission denied)",
                           "at": "2026-12-03T00:00:00Z", "others": 0}
    path.write_text(json.dumps(data))

    record = await manager.wait(await manager.start(project_id, session_id, "Write notes"))

    assert record.status == "complete"
    assert "check_block" not in json.loads(path.read_text())


@pytest.mark.asyncio
async def test_on_linux_a_saved_conversion_switch_gives_no_convert_spool(tmp_path: Path, monkeypatch) -> None:
    # Ubuntu U1: `convert` defaults to on and stays in the manifest; the converter cannot run here.
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    assert store.coding_policy().downloads.convert is True
    manager.downloads = RecordingDownloads()
    _linux(monkeypatch, _admit)

    await manager.wait(await manager.start(project_id, session_id, "Hi"))

    assert "convert/requests" not in contexts[0].system_note
    assert manager.downloads.events == []
    assert not (store.workspace_dir(session_id) / "convert").exists()
    assert store.coding_policy().downloads.convert is True


@pytest.mark.asyncio
@pytest.mark.parametrize("system, watched", [("linux", True), ("darwin", False)])
async def test_on_linux_a_codex_chat_turn_quarantines_new_private_folders(tmp_path, monkeypatch, system, watched) -> None:
    """Ubuntu U1 (review round 2): Codex's Linux sandbox cannot refuse a new nested `.git`/
    `.delibra`, nor moving an existing one aside, so the turn is checked afterwards as a code
    turn is. macOS refuses them in the sandbox and is not scanned."""

    manager, project_id, session_id, store = setup_manager(tmp_path, agent="codex")
    manager.settings.codex_home.mkdir(parents=True, exist_ok=True)
    (manager.settings.codex_home / "auth.json").write_text("{}", encoding="utf-8")
    root = store.project_path / "notes"
    (root / "repo" / ".git").mkdir(parents=True)
    (root / "repo" / ".git" / "config").write_text("[core]\n")
    (root / "lib" / ".git").mkdir(parents=True)  # present before the turn, untouched
    store.set_writable_roots(["notes"], create_missing=False)
    workspace = store.workspace_dir(session_id)
    plant = " && ".join((
        f"mkdir -p {shlex.quote(str(root / 'a' / '.git'))}",
        f"mv {shlex.quote(str(root / 'repo' / '.git'))} {shlex.quote(str(root / 'repo' / 'old'))}",
        f"mkdir {shlex.quote(str(root / 'repo' / '.git'))}",
        f"mkdir -p {shlex.quote(str(workspace / 'w' / '.delibra'))}",
    ))
    manager.adapter_factory = lambda config: PlantsNestedFoldersAdapter(plant)
    if system == "linux":
        _linux(monkeypatch, _admit)

    await manager.wait(await manager.start(project_id, session_id, "Hi"))

    [record] = store.load_session(session_id).rounds
    assert record.status == "complete", record.error
    for folder, name in ((root / "a", ".git"), (root / "repo", ".git"), (workspace / "w", ".delibra")):
        assert (folder / name).exists() is not watched, folder
        assert any(f"{name} appeared during this turn and was quarantined" in item for item in record.warnings) is watched
    assert (root / "lib" / ".git").is_dir()


# P4 Task 3: one Docker lease per code-execution turn.


class FakeLeases:
    """A DockerController double that tracks lease owners like the real one."""

    def __init__(self, *, error: str | None = None) -> None:
        self.error = error
        self.owners: set[str] = set()
        self.events: list[tuple[str, str]] = []
        # Awaited right after a lease is granted, with the owner (event-controlled tests).
        self.after_lease: Callable[[str], Awaitable[None]] | None = None

    async def backend_refusal(self, policy) -> str | None:
        return None

    async def lease(self, project_id, project_root, policy, *, owner):
        from app.docker_backend import DockerUnavailable
        from app.models import DockerBackendState

        if self.error is not None:
            raise DockerUnavailable(self.error)
        assert owner not in self.owners
        self.owners.add(owner)
        self.events.append(("lease", owner))
        if self.after_lease is not None:
            await self.after_lease(owner)
        return DockerAccess(socket=project_root / "fake-docker.sock"), DockerBackendState(
            backend="lima", instance="delibra-0123456789", lima_version="2.3.1",
            host_loopback_closed=True, local_endpoint=None,
        )

    async def release(self, owner: str) -> None:
        self.owners.discard(owner)
        self.events.append(("release", owner))


def docker_project(tmp_path, monkeypatch, *, mode: str = "success", error: str | None = None):
    from app.coding import DOCKER_VERIFIED_VERSIONS, DockerPolicy

    manager, project_id, session_id, store, contexts = code_project(tmp_path, monkeypatch, mode=mode)
    monkeypatch.setitem(DOCKER_VERIFIED_VERSIONS, "fake", "1")
    store.set_coding_docker(DockerPolicy(
        enabled=True, backend="lima", status="ready", lima_instance="delibra-0123456789",
        lima_version="2.3.1", host_loopback_closed=True, docker_version="29.10.1", updated_at="t",
    ))
    leases = FakeLeases(error=error)
    manager.docker = leases
    return manager, project_id, session_id, store, contexts, leases


def assert_turn_cleaned_up(manager, store, session_id, leases) -> None:
    assert leases.owners == set()
    assert not manager._active
    assert store.load_session(session_id).status != "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["success", "error"])
async def test_a_code_execution_chat_reply_leases_docker_for_its_turn(tmp_path, monkeypatch, mode) -> None:
    manager, project_id, session_id, store, contexts, leases = docker_project(tmp_path, monkeypatch, mode=mode)

    key = await manager.start(project_id, session_id, "Chart it")
    assert len(leases.owners) == 1  # held while the turn runs
    await manager.wait(key)

    coding = contexts[0].coding
    assert coding is not None and coding.docker is not None
    assert coding.docker.socket.name == "fake-docker.sock"
    assert "Docker is available" in contexts[0].system_note
    [(_kind, owner)] = [event for event in leases.events if event[0] == "lease"]
    assert owner.startswith(f"{project_id}:{session_id}:setup-")
    assert leases.events[-1] == ("release", owner)
    assert_turn_cleaned_up(manager, store, session_id, leases)


@pytest.mark.asyncio
async def test_a_cancelled_chat_reply_releases_its_lease(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, _contexts, leases = docker_project(tmp_path, monkeypatch, mode="sleep")

    key = await manager.start(project_id, session_id, "Chart it")
    await manager.cancel(key)
    await manager.wait(key)

    assert_turn_cleaned_up(manager, store, session_id, leases)


@pytest.mark.asyncio
async def test_a_failed_lease_runs_the_reply_without_docker_and_says_why(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts, leases = docker_project(
        tmp_path, monkeypatch, error="limactl start failed: boot failed"
    )

    record = await manager.wait(await manager.start(project_id, session_id, "Chart it"))

    assert record.status == "complete"
    assert contexts[0].coding is not None and contexts[0].coding.docker is None
    assert "Docker is available" not in contexts[0].system_note
    assert "Docker unavailable: limactl start failed: boot failed" in record.warnings


@pytest.mark.asyncio
async def test_an_agent_without_code_execution_never_leases(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, contexts, leases = docker_project(tmp_path, monkeypatch)
    config = store.load_session(session_id)
    config.code_execution = False
    store.save_session(config)

    await manager.wait(await manager.start(project_id, session_id, "Hi"))

    assert leases.events == []


@pytest.mark.asyncio
async def test_a_build_command_failure_after_the_lease_releases_it(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, _contexts, leases = docker_project(tmp_path, monkeypatch)

    class Broken(FakeAdapter):
        def build_command(self, config, context):
            raise StorageError("argv could not be built")

    manager.adapter_factory = lambda config: Broken("success")
    with pytest.raises(StorageError, match="argv could not be built"):
        await manager.start(project_id, session_id, "Chart it")

    assert leases.events[0][0] == "lease" and leases.owners == set()
    assert not manager._active


@pytest.mark.asyncio
async def test_a_cancel_before_the_turn_is_registered_releases_the_lease(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, _contexts, leases = docker_project(tmp_path, monkeypatch)

    def cancelled(config):
        raise asyncio.CancelledError

    manager.adapter_factory = cancelled
    with pytest.raises(asyncio.CancelledError):
        await manager.start(project_id, session_id, "Chart it")

    assert leases.owners == set() and not manager._active


@pytest.mark.asyncio
async def test_a_cancel_during_spawn_releases_the_lease_and_ends_the_round(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, _contexts, leases = docker_project(tmp_path, monkeypatch)
    spawning = asyncio.Event()

    async def slow_spawn(*args, **kwargs):
        spawning.set()
        await asyncio.sleep(10)

    monkeypatch.setattr("app.runner.asyncio.create_subprocess_exec", slow_spawn)
    start = asyncio.create_task(manager.start(project_id, session_id, "Chart it"))
    await spawning.wait()
    start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start

    assert_turn_cleaned_up(manager, store, session_id, leases)


@pytest.mark.asyncio
async def test_a_failure_after_spawn_kills_the_process_group_and_stops_the_watches(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, _contexts, leases = docker_project(tmp_path, monkeypatch, mode="sleep")
    spawned: list[asyncio.subprocess.Process] = []
    watches: list[asyncio.Task] = []
    real_spawn = asyncio.create_subprocess_exec
    real_watch = manager._start_access_watch

    async def recording_spawn(*args, **kwargs):
        process = await real_spawn(*args, **kwargs)
        spawned.append(process)
        return process

    def recording_watch(project_id, turn):
        watch = real_watch(project_id, turn)
        watches.append(watch[1])
        return watch

    def broken_commit_turn(*args, **kwargs):
        raise RuntimeError("commit spool unreadable")

    monkeypatch.setattr("app.runner.asyncio.create_subprocess_exec", recording_spawn)
    monkeypatch.setattr(manager, "_start_access_watch", recording_watch)
    monkeypatch.setattr("app.runner.CommitTurn", broken_commit_turn)
    with pytest.raises(RuntimeError, match="commit spool unreadable"):
        await manager.start(project_id, session_id, "Chart it")

    [process] = spawned
    assert process.returncode is not None
    with pytest.raises(ProcessLookupError):
        os.killpg(process.pid, 0)
    assert watches and all(task.done() for task in watches)
    assert_turn_cleaned_up(manager, store, session_id, leases)


@pytest.mark.asyncio
async def test_two_simultaneous_starts_keep_their_own_leases(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, _contexts, leases = docker_project(tmp_path, monkeypatch, mode="sleep")
    gates: dict[str, asyncio.Event] = {}
    both_leased = asyncio.Event()

    async def hold(owner: str) -> None:
        gates[owner] = asyncio.Event()
        if len(gates) == 2:
            both_leased.set()
        await gates[owner].wait()

    leases.after_lease = hold
    start_a = asyncio.create_task(manager.start(project_id, session_id, "A"))
    await asyncio.sleep(0)
    start_b = asyncio.create_task(manager.start(project_id, session_id, "B"))
    await both_leased.wait()
    token_a, token_b = list(gates)

    # Both past acquisition, neither in the lock.
    assert leases.owners == {token_a, token_b} and not manager._active
    gates[token_a].set()
    key = await start_a
    gates[token_b].set()
    with pytest.raises(ConflictError):
        await start_b

    # A registered, B refused by the busy-session check: B released only its own token.
    assert leases.owners == {token_a}
    assert [record.n for record in store.load_session(session_id).rounds] == [key.round_n]
    await manager.cancel(key)
    await manager.wait(key)
    assert leases.owners == set()


@pytest.mark.asyncio
async def test_a_send_to_a_busy_session_never_leases_docker(tmp_path, monkeypatch) -> None:
    # Review round 1, LM2: a refused send must not wait on a cold start first.
    manager, project_id, session_id, store, _contexts, leases = docker_project(tmp_path, monkeypatch, mode="sleep")
    key = await manager.start(project_id, session_id, "A")
    leases.events.clear()

    with pytest.raises(SessionBusy):
        await manager.start(project_id, session_id, "B")

    assert leases.events == []
    await manager.cancel(key)
    await manager.wait(key)


@pytest.mark.asyncio
async def test_a_send_during_auto_never_leases_docker(tmp_path, monkeypatch) -> None:
    manager, project_id, session_id, store, _contexts, leases = docker_project(tmp_path, monkeypatch)
    monkeypatch.setattr(ProjectStore, "require_auto_inactive", lambda self: (_ for _ in ()).throw(
        ConflictError("Auto is running")
    ))

    with pytest.raises(ConflictError, match="Auto is running"):
        await manager.start(project_id, session_id, "Chart it")

    assert leases.events == []


@pytest.mark.asyncio
async def test_an_unexpected_lease_error_runs_the_reply_without_docker(tmp_path, monkeypatch) -> None:
    # LL6e: only DockerUnavailable was caught; anything else failed the send.
    manager, project_id, session_id, store, contexts, leases = docker_project(tmp_path, monkeypatch)

    async def broken(*args, **kwargs):
        raise RuntimeError("limactl answered nonsense")

    leases.lease = broken
    record = await manager.wait(await manager.start(project_id, session_id, "Chart it"))

    assert record.status == "complete"
    assert contexts[0].coding is not None and contexts[0].coding.docker is None
    assert "Docker unavailable: RuntimeError" in record.warnings


@pytest.mark.asyncio
async def test_a_lease_goes_back_to_the_controller_that_granted_it(tmp_path, monkeypatch) -> None:
    # LL6b: whoever releases (setup or finalize), the granting controller gets it.
    manager, project_id, session_id, store, _contexts, leases = docker_project(tmp_path, monkeypatch, mode="sleep")
    key = await manager.start(project_id, session_id, "Chart it")
    manager.docker = FakeLeases()

    await manager.cancel(key)
    await manager.wait(key)

    assert leases.owners == set() and leases.events[-1][0] == "release"


@pytest.mark.asyncio
async def test_a_real_turns_finalize_starts_the_real_controllers_idle_timer(monkeypatch) -> None:
    # Review round 1 test gap: the runner and DockerController together.
    import tempfile

    from app.docker_backend import VmState, instance_name
    from tests.test_docker_backend import leased_controller

    home = Path(tempfile.mkdtemp(prefix="dlb-", dir="/tmp")).resolve()
    try:
        (home / "t").mkdir()
        manager, project_id, session_id, store, _contexts, _leases = docker_project(home / "t", monkeypatch)
        controller, fake, _project, clock = leased_controller(home)
        fake.findmnt = f"{store.project_path} virtiofs ro,relatime\n"
        policy = await controller.prepare_lima(project_id, store.project_path)
        assert policy.status == "ready", policy.error
        store.set_coding_docker(policy)
        store.set_docker_idle_minutes(7)
        manager.docker = controller

        record = await manager.wait(await manager.start(project_id, session_id, "Chart it"))

        assert record.status == "complete", record.warnings
        assert controller.state(instance_name(project_id)) == VmState("running", seconds_left=7 * 60)
        await clock.advance(minutes=7)
        assert controller.state(instance_name(project_id)) == VmState("stopped")
    finally:
        shutil.rmtree(home, ignore_errors=True)


@pytest.mark.asyncio
async def test_a_stop_failure_warning_never_shows_the_stop_command(tmp_path, monkeypatch) -> None:
    # Review round 2: chat warnings reach LAN viewers.
    from app.docker_backend import DockerStopFailed

    manager, project_id, session_id, store, contexts, leases = docker_project(tmp_path, monkeypatch)

    async def stuck(*args, **kwargs):
        raise DockerStopFailed("boot failed; stop it with `LIMA_HOME=/h/lima limactl stop --force x`", "boot failed")

    leases.lease = stuck
    record = await manager.wait(await manager.start(project_id, session_id, "Chart it"))

    assert "Docker unavailable: boot failed" in record.warnings
    assert not any("LIMA_HOME" in warning for warning in record.warnings)


@pytest.mark.asyncio
async def test_a_project_rebound_during_the_lease_runs_without_that_vm(tmp_path, monkeypatch) -> None:
    # Review round 2 (LL5 residual): the VM shares the old path; never offer it.
    manager, project_id, session_id, store, contexts, leases = docker_project(tmp_path, monkeypatch)
    real_lease = leases.lease

    async def moved(project_id, project_root, policy, *, owner):
        result = await real_lease(project_id, project_root, policy, owner=owner)
        moved_to = project_root.parent / "moved"
        shutil.copytree(project_root, moved_to)
        manager.registry.rebind(project_id, moved_to)
        return result

    leases.lease = moved
    record = await manager.wait(await manager.start(project_id, session_id, "Chart it"))

    assert contexts[0].coding is not None and contexts[0].coding.docker is None
    assert "Docker unavailable: the project moved while its Docker VM was starting" in record.warnings
    assert leases.owners == set()


@pytest.mark.asyncio
async def test_codex_chat_with_blocked_bwrap_needs_opt_out(tmp_path, monkeypatch, blocked_codex) -> None:
    manager, project, session, store, contexts = code_project(tmp_path, monkeypatch, version="codex-cli 0.175.0")
    config = store.load_session(session)
    config.agent = "codex"
    config.code_execution = False
    store.save_session(config)
    with pytest.raises(StorageError) as error:
        await manager.start(project, session, "Hi")
    assert blocked_codex.BWRAP_BLOCKED in str(error.value)
    blocked_codex.configure_sandbox_off(("codex",), False)
    manager.settings.codex_home.mkdir(mode=0o700)
    (manager.settings.codex_home / "auth.json").write_text("{}")
    await manager.wait(await manager.start(project, session, "Hi"))
    assert len(contexts) == 1 and contexts[0].coding is None


def mcp_turn_for(project_id: str, session_id: str, saved: list, *, verify_init: bool):
    from app.mcp_endpoint import McpService, Tool

    @asynccontextmanager
    async def no_lock():
        yield

    service = McpService()
    service.port = 40123
    tool = Tool("ask_user", "Ask.", {}, lambda arguments: saved.append(arguments["request_id"]) or {"id": "Q1"})
    return service.register(project_name="Runner", agent_name="runner test", project_id=project_id,
                            session_id=session_id, round_n=1, tools={"ask_user": tool}, lock=no_lock,
                            force=True, verify_init=verify_init)


async def start_mcp_discussion(tmp_path: Path, mode: str, *, verify_init: bool = True, agent: str = "claude",
                               with_mcp: bool = True):
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, mode=mode, contexts=contexts, agent=agent)
    auto_record = create_runner_auto_record(store, session_id, status="discussing", agent=agent, model=mode)
    saved: list = []
    turn = mcp_turn_for(project_id, session_id, saved, verify_init=verify_init) if with_mcp else None
    request = replace(auto_run_request(store, auto_record, phase="discussion"), mcp_turn=turn)
    async with manager.locks.registry_project_sessions(project_id, [session_id]):
        key = await manager.start_auto_locked(project_id, session_id, request)
    return manager, key, turn, saved, contexts, store, session_id


@pytest.mark.asyncio
@pytest.mark.parametrize("ok", [False, True])
async def test_only_a_clean_verified_event_opens_a_claude_mcp_turns_writes(tmp_path, monkeypatch, ok) -> None:
    from app.mcp_endpoint import call_tool

    monkeypatch.setattr("app.mcp_endpoint.VERIFY_SECONDS", 0.4)
    manager, key, turn, saved, *_ = await start_mcp_discussion(tmp_path, f"verified-{str(ok).lower()}")
    result, is_error = await call_tool(turn, "ask_user", {"request_id": "r1"})  # waits on `verified`
    await manager.wait(key)
    assert turn.cli_unavailable is (not ok)
    assert turn.verified.is_set() is ok
    if ok:
        assert (result, is_error) == ({"id": "Q1"}, False) and saved == ["r1"]
    else:
        assert is_error and "not verified" in result["error"] and saved == []


@pytest.mark.asyncio
async def test_a_refused_mcp_turn_is_final_permanent_and_bounded(tmp_path, monkeypatch) -> None:
    from app.mcp_endpoint import TurnClosing, call_tool

    monkeypatch.setattr("app.mcp_endpoint.VERIFY_SECONDS", 0.2)
    monkeypatch.setattr("app.runner.TERMINATE_GRACE_SECONDS", 0.5)  # keeps the suite fast
    started = time.monotonic()
    manager, key, turn, saved, *_ = await start_mcp_discussion(tmp_path, "refuse-ignore-term")
    waiting = asyncio.create_task(call_tool(turn, "ask_user", {"request_id": "r1"}))
    for _ in range(100):
        if turn.state != "open":
            break
        await asyncio.sleep(0.02)
    assert turn.state in {"closing", "closed"}  # revoked as soon as the refuse event arrived
    record = await manager.wait(key)
    outcome = (await asyncio.gather(waiting, return_exceptions=True))[0]
    assert time.monotonic() - started < 4  # TERM ignored, KILL after the grace
    assert record.status == "error" and record.error_category == "permanent"  # not quota
    assert isinstance(outcome, TurnClosing) or outcome[1] is True
    assert saved == []


@pytest.mark.asyncio
async def test_a_claude_mcp_turn_gets_the_memory_variable_and_its_url(tmp_path) -> None:
    manager, key, turn, _, contexts, store, session_id = await start_mcp_discussion(
        tmp_path, "print-env", verify_init=False)
    record = await manager.wait(key)
    assert record.status == "complete"
    assert (store.rounds_dir(session_id) / "round-01.md").read_text() == "1"
    assert contexts[0].mcp is not None and contexts[0].mcp.url == turn.url


@pytest.mark.asyncio
async def test_a_files_turn_keeps_auto_memory_unset_and_no_mcp(tmp_path) -> None:
    manager, key, _, _, contexts, store, session_id = await start_mcp_discussion(
        tmp_path, "print-env", with_mcp=False)
    record = await manager.wait(key)
    assert record.status == "complete"
    assert (store.rounds_dir(session_id) / "round-01.md").read_text() == "<unset>"
    assert contexts[0].mcp is None


@pytest.mark.asyncio
async def test_cli_reported_mcp_calls_reach_the_turn(tmp_path) -> None:
    manager, key, turn, *_ = await start_mcp_discussion(tmp_path, "mcp-call-failed", verify_init=False,
                                                        agent="fake")
    await manager.wait(key)
    assert turn.cli_reported["ask_user"] == 1 and turn.cli_failed["ask_user"] == 1



@pytest.mark.asyncio
async def test_a_cancelled_run_settles_a_refusals_stuck_stop(tmp_path, monkeypatch) -> None:
    from app.runner import RunManager

    monkeypatch.setattr("app.runner.TERMINATE_GRACE_SECONDS", 0.5)
    real, stuck = RunManager._terminate, asyncio.Event()

    async def terminate(self, active):
        if active.stopping is not None and asyncio.current_task() is active.stopping:
            await stuck.wait()  # the refusal's own stop hangs; never set
        return await real(self, active)

    monkeypatch.setattr(RunManager, "_terminate", terminate)
    manager, key, turn, *_ = await start_mcp_discussion(tmp_path, "refuse-ignore-term")
    active = manager._active[key]
    for _ in range(100):
        if active.stopping is not None:
            break
        await asyncio.sleep(0.02)
    assert active.stopping is not None
    active.task.cancel()
    await asyncio.wait_for(manager.wait(key), 10)
    assert active.stopping.done()  # cancelled and awaited, never left running
    assert active.process.returncode is not None



# ----- MCP step 2: chat turns on Delibra tools (R4, R9, R15, R16, S2-1)
def qualify_chat_for_mcp(monkeypatch, provider: str) -> None:
    monkeypatch.setattr("app.request_channels.MCP_QUALIFIED", {(provider, "macos"): "1.0.0"})
    monkeypatch.setattr("app.request_channels.host_key", lambda host=None: "macos")
    monkeypatch.setattr("app.request_channels.read_request_channels", lambda home: {provider: "mcp"})

    async def version(self, agent):
        return "1.0.0"

    monkeypatch.setattr("app.runner.RunManager.cli_version", version)


def enable_chat_downloads(store: ProjectStore) -> None:
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, approval="manual", convert=True)
    store.replace_coding_policy(policy)


@pytest_asyncio.fixture
async def mcp_service():
    from app.mcp_endpoint import McpService

    service = McpService()
    await service.start()
    try:
        yield service
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_a_chat_turn_on_tools_requests_a_download_through_mcp(tmp_path, monkeypatch, mcp_service):
    from app.download_manager import DownloadManager
    from app.download_store import DownloadStore
    from tests.test_auto import StubFetcher

    qualify_chat_for_mcp(monkeypatch, "fake")
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="mcp-ask", contexts=contexts)
    enable_chat_downloads(store)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    manager.mcp = mcp_service
    monkeypatch.setattr(sys.modules[__name__], "MCP_CALLS", [
        {"__tool": "request_download", "request_id": "r1", "url": "https://arxiv.org/pdf/1", "purpose": "p"}])
    record = await manager.wait(await manager.start(project_id, session_id, "Find it"))
    workspace = store.workspace_dir(session_id)
    assert contexts[0].mcp is not None and contexts[0].mcp.tools == (
        "request_download", "request_conversion", "mark_notes_read")
    assert "request_download tool" in contexts[0].system_note and "downloads/requests" not in contexts[0].system_note
    assert not (workspace / "downloads" / "requests").exists()
    assert DownloadStore(store.root).get("D1").state == "awaiting"
    assert json.loads(record_output(store, session_id, record.n))[0] == {
        "id": "D1", "state": "awaiting", "reason": "waiting for your approval"}
    assert record.status == "complete" and not record.warnings
    assert mcp_service._turns == {}  # the URL answers 404 after finalize
    await manager.downloads.idle()


def record_output(store: ProjectStore, session_id: str, n: int) -> str:
    return (store.rounds_dir(session_id) / f"round-{n:02d}.md").read_text()


@pytest.mark.asyncio
async def test_a_chat_turn_without_download_tools_launches_as_before(tmp_path, monkeypatch, mcp_service):
    qualify_chat_for_mcp(monkeypatch, "fake")
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    policy = store.coding_policy(); policy.downloads = DownloadPolicy(convert=False); store.replace_coding_policy(policy)
    manager.downloads = RecordingDownloads(); manager.mcp = mcp_service
    await manager.wait(await manager.start(project_id, session_id, "Hi"))
    assert contexts[0].mcp is None and mcp_service._turns == {}


@pytest.mark.asyncio
async def test_a_claude_mcp_chat_whose_setting_turns_to_files_runs_stateless_with_safe_mode(
        tmp_path, monkeypatch, mcp_service):
    # Round 2, F8: also the planted-metadata case (a stored "mcp" with Claude set to files).
    qualify_chat_for_mcp(monkeypatch, "claude")
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts, agent="claude")
    manager.downloads = RecordingDownloads(); manager.mcp = mcp_service
    await manager.wait(await manager.start(project_id, session_id, "Zero"))  # a round to stage
    config = store.load_session(session_id)
    config.cli_session_id, config.cli_session_channel = "planted-session", "mcp"
    store.save_session(config)
    monkeypatch.setattr("app.request_channels.read_request_channels", lambda home: {"claude": "files"})
    record = await manager.wait(await manager.start(project_id, session_id, "Hi"))
    assert contexts[1].mcp is None and contexts[1].resume_id is None and contexts[1].resume_strategy == "stateless"
    assert any("Claude's request channel is files now" in w for w in record.warnings)


@pytest.mark.asyncio
async def test_a_files_save_during_the_version_probe_wins(tmp_path, monkeypatch, mcp_service):
    # Round 3, F15: the setting is read again after the last await before the decision.
    qualify_chat_for_mcp(monkeypatch, "claude")
    channels = {"claude": "mcp"}
    monkeypatch.setattr("app.request_channels.read_request_channels", lambda home: dict(channels))

    async def version(self, agent):
        channels["claude"] = "files"  # the user saved Files while the probe ran
        return "1.0.0"

    monkeypatch.setattr("app.runner.RunManager.cli_version", version)
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts, agent="claude")
    manager.downloads = RecordingDownloads(); manager.mcp = mcp_service
    await manager.wait(await manager.start(project_id, session_id, "Hi"))
    assert contexts[0].mcp is None and mcp_service._turns == {}


@pytest.mark.asyncio
async def test_listener_loss_before_the_decision_uses_files_with_the_warning(tmp_path, monkeypatch, mcp_service):
    qualify_chat_for_mcp(monkeypatch, "fake")
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    manager.downloads = RecordingDownloads(); manager.mcp = mcp_service
    await mcp_service.stop()
    record = await manager.wait(await manager.start(project_id, session_id, "Hi"))
    assert contexts[0].mcp is None
    assert "/convert/requests/" in contexts[0].system_note
    assert any("tool listener is not running" in w for w in record.warnings)


@pytest.mark.asyncio
async def test_a_failed_setup_after_registration_expires_the_url(tmp_path, monkeypatch, mcp_service):
    qualify_chat_for_mcp(monkeypatch, "fake")
    manager, project_id, session_id, store = setup_manager(tmp_path)
    manager.downloads = RecordingDownloads(); manager.mcp = mcp_service
    registered = []
    real_register = mcp_service.register
    monkeypatch.setattr(mcp_service, "register", lambda **kw: registered.append(real_register(**kw)) or registered[-1])
    monkeypatch.setattr(manager, "_resolved", lambda command: (_ for _ in ()).throw(StorageError("no CLI")))
    with pytest.raises(StorageError):
        await manager.start(project_id, session_id, "Hi")
    assert registered and mcp_service._turns == {}


@pytest.mark.asyncio
async def test_a_claude_chat_turn_on_tools_gets_the_memory_variable(tmp_path, monkeypatch, mcp_service):
    qualify_chat_for_mcp(monkeypatch, "claude")
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="print-env", contexts=contexts, agent="claude")
    manager.downloads = RecordingDownloads(); manager.mcp = mcp_service
    record = await manager.wait(await manager.start(project_id, session_id, "Hi"))
    assert record_output(store, session_id, record.n) == "1" and contexts[0].mcp is not None


# ----- MCP step 2: a resumed chat keeps its channel (R16)
@pytest.mark.asyncio
async def test_a_resumed_files_chat_stays_on_files_until_clear(tmp_path, monkeypatch, mcp_service):
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    manager.downloads = RecordingDownloads(); manager.mcp = mcp_service
    await manager.wait(await manager.start(project_id, session_id, "One"))   # files (not qualified yet)
    assert store.load_session(session_id).cli_session_channel == "files"
    qualify_chat_for_mcp(monkeypatch, "fake")
    await manager.wait(await manager.start(project_id, session_id, "Two"))
    assert contexts[1].mcp is None and contexts[1].resume_strategy == "native"
    await manager.clear_context(project_id, session_id)
    await manager.wait(await manager.start(project_id, session_id, "Three"))
    assert contexts[2].mcp is not None
    assert store.load_session(session_id).cli_session_channel == "mcp"


@pytest.mark.asyncio
async def test_an_mcp_chat_whose_tools_are_gone_runs_one_stateless_files_turn(tmp_path, monkeypatch, mcp_service):
    qualify_chat_for_mcp(monkeypatch, "fake")
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    manager.downloads = RecordingDownloads(); manager.mcp = mcp_service
    await manager.wait(await manager.start(project_id, session_id, "One"))
    assert store.load_session(session_id).cli_session_channel == "mcp"
    await mcp_service.stop()
    second = await manager.wait(await manager.start(project_id, session_id, "Two"))
    assert contexts[1].mcp is None and contexts[1].resume_strategy == "stateless" and contexts[1].resume_id is None
    assert any("tool listener is not running" in w for w in second.warnings)
    await manager.wait(await manager.start(project_id, session_id, "Three"))
    assert contexts[2].resume_strategy == "native"
    assert store.load_session(session_id).cli_session_channel == "files"


@pytest.mark.asyncio
async def test_an_mcp_chat_stays_on_mcp_when_the_setting_turns_to_files(tmp_path, monkeypatch, mcp_service):
    qualify_chat_for_mcp(monkeypatch, "fake")
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    manager.downloads = RecordingDownloads(); manager.mcp = mcp_service
    await manager.wait(await manager.start(project_id, session_id, "One"))
    monkeypatch.setattr("app.request_channels.read_request_channels", lambda home: {"fake": "files"})
    await manager.wait(await manager.start(project_id, session_id, "Two"))
    assert contexts[1].mcp is not None and contexts[1].resume_strategy == "native"


@pytest.mark.asyncio
async def test_a_no_tools_turn_keeps_the_mcp_channel_of_its_session(tmp_path, monkeypatch, mcp_service):
    # Round 2, F7: MCP -> both features off -> conversion on again, same native id.
    qualify_chat_for_mcp(monkeypatch, "fake")
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    manager.downloads = RecordingDownloads(); manager.mcp = mcp_service
    await manager.wait(await manager.start(project_id, session_id, "One"))       # MCP (conversion on by default)
    policy = store.coding_policy(); policy.downloads = DownloadPolicy(convert=False); store.replace_coding_policy(policy)
    await manager.wait(await manager.start(project_id, session_id, "Two"))       # no tools, native resume
    assert contexts[1].mcp is None and contexts[1].resume_strategy == "native"
    assert store.load_session(session_id).cli_session_channel == "mcp"
    policy.downloads = DownloadPolicy(convert=True); store.replace_coding_policy(policy)
    await manager.wait(await manager.start(project_id, session_id, "Three"))
    assert contexts[2].mcp is not None and contexts[2].resume_strategy == "native"


# ----- MCP step 2: file channels behind Claude's isolation check (R11, R12)
ISOLATION = "file requests were not processed: Claude's startup was refused"


def git_init(monkeypatch, tmp_path: Path, root: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "no-xdg-config"))
    git("init", "-q", "-b", "main")
    git("config", "user.name", "Tester")
    git("config", "user.email", "tester@example.com")
    (root / "README.md").write_text("readme\n")
    git("add", "README.md")
    git("commit", "-qm", "init")


def git_commits(root: Path) -> int:
    out = subprocess.run(["git", "-C", str(root), "rev-list", "--count", "HEAD"],
                         check=True, capture_output=True, text=True).stdout
    return int(out.strip())


def set_mode(store: ProjectStore, session_id: str, mode: str) -> None:
    config = store.load_session(session_id)
    config.model = mode
    store.save_session(config)


def seed_mcp_resume(store: ProjectStore, session_id: str, native: str = "earlier-session") -> None:
    config = store.load_session(session_id)
    config.cli_session_id, config.cli_session_channel = native, "mcp"
    store.save_session(config)


def saved_native_ids(store: ProjectStore, session_id: str) -> list:
    folder = store.session_dir(session_id)
    return [json.loads((folder / name).read_text()).get("cli_session_id") for name in ("config.json", "config.json.bak")
            if (folder / name).exists()]


def claude_chat_on_mcp(tmp_path, monkeypatch, service, *, mode, contexts=None):
    qualify_chat_for_mcp(monkeypatch, "claude")
    manager, project_id, session_id, store = setup_manager(
        tmp_path, mode=mode, contexts=contexts, agent="claude",
        settings_transform=lambda settings: replace(settings, run_timeout=15))
    manager.downloads = RecordingDownloads()
    manager.mcp = service
    return manager, project_id, session_id, store


def code_chat_on_mcp(tmp_path, monkeypatch, service, *, mode, contexts):
    """A Claude code-execution chat on MCP: one version, "1.0.0", qualifies both."""

    from app.coding import CODE_EXECUTION_VERIFIED_VERSIONS

    manager, project_id, session_id, store = claude_chat_on_mcp(tmp_path, monkeypatch, service, mode=mode,
                                                                contexts=contexts)
    store.set_coding_enabled(True)
    store.set_coding_env(CodingEnvState(status="ready", tool="venv", dir=".venv"))
    (store.project_path / ".venv" / "bin").mkdir(parents=True)
    (store.project_path / "figures").mkdir()
    config = store.load_session(session_id)
    config.code_execution = True
    store.save_session(config)
    monkeypatch.setitem(CODE_EXECUTION_VERIFIED_VERSIONS, "claude", "1.0.0")
    git_init(monkeypatch, tmp_path, store.project_path)
    return manager, project_id, session_id, store


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["refuse-with-files", "noinit-with-files"])
async def test_an_unverified_claude_turn_processes_no_file_requests(tmp_path, monkeypatch, mcp_service, mode):
    from app.access_requests import RequestStore
    from app.notes import chat_note_store

    monkeypatch.setattr("app.runner.TERMINATE_GRACE_SECONDS", 0.5)
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = code_chat_on_mcp(tmp_path, monkeypatch, mcp_service, mode=mode,
                                                              contexts=contexts)
    chat_note_store(store, session_id).add("Read me", name="user")
    record = await manager.wait(await manager.start(project_id, session_id, "Work"))
    assert contexts[0].mcp is not None                     # the turn really launched on MCP
    assert record.status == "error" and record.error_category == "permanent"  # never a quota pause
    assert RequestStore(store).load().requests == []       # zero access records
    assert git_commits(store.project_path) == 1            # only the initial commit
    assert record.warnings.count(ISOLATION) == 1
    workspace = store.workspace_dir(session_id)
    assert not (workspace / "requests" / "outbox" / "r1.json").exists()
    assert not (workspace / "commits" / "outbox" / "c1.json").exists()
    assert not (workspace / "delibra-notes-read.json").exists()
    assert store.load_session(session_id).cli_session_id is None


def set_calls(monkeypatch, *calls: dict) -> None:
    monkeypatch.setattr(sys.modules[__name__], "MCP_CALLS", [dict(call) for call in calls])


ASK_ACCESS = {"__tool": "request_access", "request_id": "r1", "blocking": False, "access": [
    {"host": "api.example.org", "reason": "the dataset API"}, {"write": ".git/hooks", "reason": "x"}]}
ASK_COMMIT = {"__tool": "request_commit", "request_id": "c1", "message": "Add a chart", "paths": ["figures/out.txt"]}


@pytest.mark.asyncio
async def test_a_code_chat_on_tools_requests_access_and_commits_by_call(tmp_path, monkeypatch, mcp_service):
    from app.access_requests import RequestStore

    contexts: list[RunContext] = []
    manager, project_id, session_id, store = code_chat_on_mcp(tmp_path, monkeypatch, mcp_service,
                                                              mode="mcp-ask-claude", contexts=contexts)
    published = []
    manager.downloads.publish = lambda project: published.append(project)
    policy = store.coding_policy()  # the tools are offered with downloads and conversion off too
    policy.downloads = DownloadPolicy(convert=False)
    store.replace_coding_policy(policy)
    (store.project_path / "figures" / "out.txt").write_text("chart")
    set_calls(monkeypatch, ASK_ACCESS, ASK_COMMIT, ASK_COMMIT)
    record = await manager.wait(await manager.start(project_id, session_id, "Work"))
    access, commit, retry = json.loads(record_output(store, session_id, record.n))
    assert contexts[0].mcp.tools == ("mark_notes_read", "request_access", "request_commit")
    assert access["id"] == "R1" and [item["status"] for item in access["items"]] == ["not decided yet", "denied"]
    assert [item.id for item in RequestStore(store).load().requests] == ["R1"] and published == [project_id]
    assert commit["status"] == "committed" and retry == commit
    assert git_commits(store.project_path) == 2
    assert [entry["name"] for entry in record.commits] == ["c1"]
    workspace = store.workspace_dir(session_id)
    assert not (workspace / "requests" / "outbox").exists() and not (workspace / "commits" / "outbox").exists()
    note = contexts[0].system_note
    assert "request_access tool" in note and "outbox" not in note
    assert "not with files" not in contexts[0].user_prompt  # only a resumed chat is told again
    set_calls(monkeypatch)
    await manager.wait(await manager.start(project_id, session_id, "More"))
    assert contexts[1].resume_id and contexts[1].user_prompt.endswith(
        "request_access and request_commit tools, not with files.)")


@pytest.mark.asyncio
async def test_a_timeout_before_the_startup_report_is_not_called_a_refusal(tmp_path, monkeypatch, mcp_service):
    # Review round 2: the timeout branch of the unchecked case.
    from app.runner import ISOLATION_UNCHECKED, MCP_NO_INIT

    qualify_chat_for_mcp(monkeypatch, "claude")
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(
        tmp_path, mode="sleep", contexts=contexts, agent="claude",
        settings_transform=lambda settings: replace(settings, run_timeout=1))
    manager.downloads = RecordingDownloads()
    manager.mcp = mcp_service
    seed_mcp_resume(store, session_id)
    record = await manager.wait(await manager.start(project_id, session_id, "One"))
    assert contexts[0].mcp is not None
    assert record.status == "error" and "timed out" in (record.error or "")
    assert MCP_NO_INIT not in (record.error or "")
    assert record.warnings.count(ISOLATION_UNCHECKED) == 1 and ISOLATION not in record.warnings
    assert saved_native_ids(store, session_id) == [None, None]


@pytest.mark.asyncio
async def test_a_refused_research_chat_warns_once_without_watchers(tmp_path, monkeypatch, mcp_service):
    monkeypatch.setattr("app.runner.TERMINATE_GRACE_SECONDS", 0.5)
    manager, project_id, session_id, store = claude_chat_on_mcp(tmp_path, monkeypatch, mcp_service,
                                                                mode="refuse-with-files")
    record = await manager.wait(await manager.start(project_id, session_id, "Hi"))
    assert record.warnings.count(ISOLATION) == 1
    assert not (store.workspace_dir(session_id) / "delibra-notes-read.json").exists()


@pytest.mark.asyncio
async def test_request_files_on_a_tools_turn_are_named_and_never_carried_out(tmp_path, monkeypatch, mcp_service):
    from app.access_requests import RequestStore

    contexts: list[RunContext] = []
    manager, project_id, session_id, store = code_chat_on_mcp(tmp_path, monkeypatch, mcp_service,
                                                              mode="unconnected-with-files", contexts=contexts)
    record = await manager.wait(await manager.start(project_id, session_id, "Work"))
    assert contexts[0].mcp is not None and record.status == "complete"
    assert RequestStore(store).load().requests == [] and git_commits(store.project_path) == 1
    assert "access request files were ignored: this turn used Delibra's tools (r1.json)" in record.warnings
    assert "commit request files were ignored: this turn used Delibra's tools (c1.json)" in record.warnings
    assert "Delibra tools were unavailable in this turn" in record.warnings
    assert ISOLATION not in record.warnings


@pytest.mark.asyncio
async def test_a_refused_turn_forgets_the_native_session(tmp_path, monkeypatch, mcp_service):
    monkeypatch.setattr("app.runner.TERMINATE_GRACE_SECONDS", 0.5)
    contexts: list[RunContext] = []
    # "print-env" reports a clean init (a Claude MCP turn without one is refused).
    manager, project_id, session_id, store = claude_chat_on_mcp(tmp_path, monkeypatch, mcp_service,
                                                                mode="print-env", contexts=contexts)
    first = await manager.wait(await manager.start(project_id, session_id, "One"))  # a completed round to stage
    assert first.status == "complete"
    seed_mcp_resume(store, session_id)
    set_mode(store, session_id, "refuse-ignore-term")
    await manager.wait(await manager.start(project_id, session_id, "Two"))
    assert contexts[1].mcp is not None and contexts[1].resume_id == "earlier-session"
    assert saved_native_ids(store, session_id) == [None, None]  # neither copy keeps an id
    set_mode(store, session_id, "print-env")
    await manager.wait(await manager.start(project_id, session_id, "Three"))
    assert contexts[2].resume_id is None and contexts[2].resume_strategy == "stateless"
    staged = "".join(path.read_text() for path in
                     (store.workspace_dir(session_id) / p for p in contexts[2].staged_history))
    assert "One" in staged


@pytest.mark.asyncio
async def test_a_refusal_survives_a_failed_cleanup(tmp_path, monkeypatch, mcp_service):
    # Round 2/3, F2, review round 1: the workspace is gone by finalize (its ownership check raises);
    # the turn still ends and the refusal still lands.
    monkeypatch.setattr("app.runner.TERMINATE_GRACE_SECONDS", 0.5)
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = claude_chat_on_mcp(tmp_path, monkeypatch, mcp_service,
                                                                mode="refuse-ignore-term", contexts=contexts)
    seed_mcp_resume(store, session_id)
    real_finalize = manager._finalize

    async def finalize_without_workspace(active, returncode):
        shutil.rmtree(store.workspace_dir(session_id))
        await real_finalize(active, returncode)

    monkeypatch.setattr(manager, "_finalize", finalize_without_workspace)
    key = await manager.start(project_id, session_id, "One")
    record = await asyncio.wait_for(manager.wait(key), 10)
    assert record.status == "error"
    assert record.warnings.count(ISOLATION) == 1
    assert saved_native_ids(store, session_id) == [None, None]


@pytest.mark.asyncio
async def test_a_cancel_before_the_startup_report_is_not_called_a_refusal(tmp_path, monkeypatch, mcp_service):
    # Review round 1: a Cancel before init leaves isolation unknown: files are still discarded and the
    # native session dropped, but the turn says why, without a refusal or MCP_NO_INIT.
    from app.runner import ISOLATION_UNCHECKED, MCP_NO_INIT

    contexts: list[RunContext] = []
    manager, project_id, session_id, store = claude_chat_on_mcp(tmp_path, monkeypatch, mcp_service,
                                                                mode="sleep", contexts=contexts)
    seed_mcp_resume(store, session_id)
    key = await manager.start(project_id, session_id, "One")
    await asyncio.sleep(0.3)
    await manager.cancel(key)
    record = await manager.wait(key)
    assert contexts[0].mcp is not None
    assert record.status == "cancelled"
    assert record.warnings.count(ISOLATION_UNCHECKED) == 1 and ISOLATION not in record.warnings
    assert MCP_NO_INIT not in (record.error or "")
    assert saved_native_ids(store, session_id) == [None, None]


@pytest.mark.asyncio
async def test_a_transient_save_failure_still_forgets_the_refused_session(tmp_path, monkeypatch, mcp_service):
    # Round 3, F2: the recovery pair writes .bak first; a failed primary write is retried.
    import app.storage as storage

    monkeypatch.setattr("app.runner.TERMINATE_GRACE_SECONDS", 0.5)
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = claude_chat_on_mcp(tmp_path, monkeypatch, mcp_service,
                                                                mode="refuse-ignore-term", contexts=contexts)
    seed_mcp_resume(store, session_id)
    real = storage.atomic_write_bytes
    failed: list[Path] = []

    def flaky(path, data, *args, **kwargs):
        if path.name == "config.json" and b'"cli_session_id": null' in data and not failed:
            failed.append(path)
            raise StorageError("disk")
        return real(path, data, *args, **kwargs)

    monkeypatch.setattr(storage, "atomic_write_bytes", flaky)
    await manager.wait(await manager.start(project_id, session_id, "One"))
    assert failed and saved_native_ids(store, session_id) == [None, None]
    set_mode(store, session_id, "print-env")
    await manager.wait(await manager.start(project_id, session_id, "Two"))
    assert contexts[1].resume_id is None and contexts[1].resume_strategy == "stateless"


@pytest.mark.asyncio
async def test_a_failure_after_spawn_on_a_refused_resume_settles_once(tmp_path, monkeypatch, mcp_service):
    # Round 3, F1: _abort_setup skips _finalize; the refusal decision still runs.
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = code_chat_on_mcp(tmp_path, monkeypatch, mcp_service,
                                                              mode="sleep", contexts=contexts)
    seed_mcp_resume(store, session_id)
    workspace = store.workspace_dir(session_id)

    def broken_commit_turn(*args, **kwargs):
        (workspace / "requests" / "outbox").mkdir()  # a tools turn has none; an agent may make it
        (workspace / "requests" / "outbox" / "r1.json").write_text('{"access": []}')
        (workspace / "delibra-notes-read.json").write_text('{"read": []}')
        raise RuntimeError("commit spool unreadable")

    monkeypatch.setattr("app.runner.CommitTurn", broken_commit_turn)
    with pytest.raises(RuntimeError, match="commit spool unreadable"):
        await manager.start(project_id, session_id, "Chart it")
    assert contexts[0].mcp is not None and contexts[0].resume_id == "earlier-session"
    [record] = [r for r in store.load_session(session_id).rounds if r.n == 1]
    assert record.warnings.count(ISOLATION) == 1 and record.error_category == "permanent"
    assert not (workspace / "requests" / "outbox" / "r1.json").exists()
    assert not (workspace / "delibra-notes-read.json").exists()
    assert saved_native_ids(store, session_id) == [None, None]
    assert mcp_service._turns == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["refuse-with-files", "noinit-with-files"])
async def test_an_unverified_claude_auto_turn_drops_its_marks_and_warns_once(tmp_path, monkeypatch, mode):
    import app.runner as runner_module

    monkeypatch.setattr("app.runner.TERMINATE_GRACE_SECONDS", 0.5)
    present: list[bool] = []
    real_discard = runner_module.discard_entry

    def discard(root, name):
        present.append((root / name).exists())  # the fake wrote it before its refusal or exit
        real_discard(root, name)

    monkeypatch.setattr(runner_module, "discard_entry", discard)
    manager, key, turn, saved, contexts, store, session_id = await start_mcp_discussion(tmp_path, mode)
    marks = store.workspace_dir(session_id) / "questions" / "notes-read.json"
    record = await manager.wait(key)
    assert contexts[0].mcp is not None and present == [True]
    assert record.status == "error" and record.error_category == "permanent"
    assert record.warnings.count(ISOLATION) == 1
    assert not marks.exists()


async def mcp_post(url: str, method: str, params: dict | None = None):
    import httpx

    async with httpx.AsyncClient() as http:
        return await http.post(url, json={"jsonrpc": "2.0", "id": 9, "method": method, "params": params or {}})


@pytest.mark.asyncio
async def test_a_chat_call_after_the_cli_exits_is_refused(tmp_path, monkeypatch, mcp_service):
    from app.download_store import DownloadStore

    qualify_chat_for_mcp(monkeypatch, "fake")
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    enable_chat_downloads(store)
    manager.downloads = RecordingDownloads(); manager.mcp = mcp_service
    held, release = asyncio.Event(), asyncio.Event()
    real = RunManager._finalize

    async def hold(self, *args, **kwargs):
        held.set()
        await release.wait()
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(RunManager, "_finalize", hold)
    key = await manager.start(project_id, session_id, "Hi")
    await asyncio.wait_for(held.wait(), 10)
    reply = await mcp_post(contexts[0].mcp.url, "tools/call", {"name": "request_download", "arguments": {
        "request_id": "late", "url": "https://arxiv.org/pdf/1", "purpose": ""}})
    release.set()
    await manager.wait(key)
    assert reply.status_code == 404 and reply.json()["error"]["code"] == -32001
    assert DownloadStore(store.root).load().requests == []
    assert (await mcp_post(contexts[0].mcp.url, "ping")).status_code == 404


@pytest.mark.asyncio
async def test_a_chat_tool_failure_is_a_tool_error_and_a_turn_warning(tmp_path, monkeypatch, mcp_service):
    from app.download_manager import DownloadManager
    from tests.test_auto import StubFetcher

    qualify_chat_for_mcp(monkeypatch, "fake")
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="mcp-ask", contexts=contexts)
    enable_chat_downloads(store)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    manager.mcp = mcp_service

    def broken(*args, **kwargs):
        raise RuntimeError("store exploded")

    monkeypatch.setattr(manager.downloads, "accept_download", broken)
    monkeypatch.setattr(sys.modules[__name__], "MCP_CALLS", [
        {"__tool": "request_download", "request_id": "r1", "url": "https://arxiv.org/pdf/1", "purpose": "p"}])
    record = await manager.wait(await manager.start(project_id, session_id, "Find it"))
    assert json.loads(record_output(store, session_id, record.n)) == [{"error": "Delibra could not record this call"}]
    assert "Delibra tool call failed: request_download" in record.warnings


@pytest.mark.asyncio
async def test_a_cancelled_chat_turn_expires_its_url(tmp_path, monkeypatch, mcp_service):
    qualify_chat_for_mcp(monkeypatch, "fake")
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="sleep", contexts=contexts)
    manager.downloads = RecordingDownloads(); manager.mcp = mcp_service
    key = await manager.start(project_id, session_id, "Hi")
    assert contexts[0].mcp is not None and mcp_service._turns
    await manager.cancel(key)
    record = await manager.wait(key)
    assert record.status == "cancelled" and mcp_service._turns == {}
    assert (await mcp_post(contexts[0].mcp.url, "ping")).status_code == 404


@pytest.mark.asyncio
async def test_a_chat_turn_on_tools_marks_notes_and_still_reads_the_file(tmp_path, monkeypatch, mcp_service):
    from app.download_manager import DownloadManager
    from app.notes import CHAT_MARKS_NAME, chat_note_store
    from tests.test_auto import StubFetcher

    qualify_chat_for_mcp(monkeypatch, "fake")
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, mode="mcp-ask", contexts=contexts)
    enable_chat_downloads(store)
    manager.downloads = DownloadManager(manager.settings, {}, fetcher=StubFetcher())
    manager.mcp = mcp_service
    published = []
    manager.events = SimpleNamespace(publish=lambda kind, project: published.append((kind, project)))
    monkeypatch.setattr(sys.modules[__name__], "MCP_CALLS", [
        {"__tool": "mark_notes_read", "request_id": "m1", "notes": ["N1"]}])
    notes = chat_note_store(store, session_id)
    real = type(notes).turn_start

    def posted_after_the_start(self, *args):
        view = real(self, *args)
        self.add("by tool", name="Alpha"), self.add("by file", name="Alpha"), self.add("unread", name="Alpha")
        self.marks_path.write_text('{"read": ["N2"]}')  # a resumed chat whose old text names the file (N7)
        return view

    monkeypatch.setattr(type(notes), "turn_start", posted_after_the_start)
    record = await manager.wait(await manager.start(project_id, session_id, "Go"))
    assert record.status == "complete" and not record.warnings
    assert [(n.status, n.marked_by) for n in notes.load().notes] == [
        ("delivered", [session_id]), ("delivered", [session_id]), ("pending", [])]
    assert "mark_notes_read" in contexts[0].system_note and CHAT_MARKS_NAME not in contexts[0].system_note
    assert published == [("notes", project_id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["mcp", "files"])
async def test_a_resumed_chat_without_tools_is_told_where_to_mark_notes(tmp_path, monkeypatch, mcp_service, first) -> None:
    """Both CLIs keep the first turn's system text, which named only the tool (MCP3-5)."""

    from app.notes import CHAT_MARKS_NAME, chat_note_store

    if first == "mcp":
        qualify_chat_for_mcp(monkeypatch, "fake")
    contexts: list[RunContext] = []
    manager, project_id, session_id, store = setup_manager(tmp_path, contexts=contexts)
    manager.downloads = RecordingDownloads(); manager.mcp = mcp_service
    await manager.wait(await manager.start(project_id, session_id, "One"))
    policy = store.coding_policy(); policy.downloads = DownloadPolicy(convert=False); store.replace_coding_policy(policy)
    notes = chat_note_store(store, session_id)
    real = type(notes).turn_start

    def marks_the_file(self, *args):
        view = real(self, *args)
        self.add("read me", name="Alpha")
        self.marks_path.write_text('{"read": ["N1"]}')
        return view

    monkeypatch.setattr(type(notes), "turn_start", marks_the_file)
    second = await manager.wait(await manager.start(project_id, session_id, "Two"))
    assert contexts[1].mcp is None and contexts[1].resume_strategy == "native"
    marks = (store.workspace_dir(session_id) / CHAT_MARKS_NAME).as_posix()
    assert (marks in contexts[1].user_prompt) == (first == "mcp") and contexts[1].user_prompt.startswith("Two")
    assert (store.rounds_dir(session_id) / f"round-{second.n:02d}.prompt.md").read_text() == "Two"
    assert [(note.status, note.marked_by) for note in notes.load().notes] == [("delivered", [session_id])]
    policy.downloads = DownloadPolicy(convert=True); store.replace_coding_policy(policy)
    await manager.wait(await manager.start(project_id, session_id, "Three"))  # the tool is back, or was never there
    assert contexts[2].user_prompt == "Three" and (contexts[2].mcp is not None) == (first == "mcp")
