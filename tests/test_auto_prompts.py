"""Where each part of an Auto turn goes: system prompt, message or material file (AP1)."""

from __future__ import annotations

from hashlib import sha256
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

import app.auto as auto_module
import app.runner as runner_module
from app.agents.base import RunContext, system_instructions
from app.agents.claude import ClaudeAdapter
from app.agents.codex import CodexAdapter, chat_instructions
from app.auto_context import (
    UNDATED, AutoContext, AutoMaterial, ContextEntry, ContextTooLarge, ContinuedTurn, NextTurn, render_compaction_context,
    render_discussion_context, turn_size,
)
from app.config import Settings
from app.auto import auto_turn_text, discussion_prompt
from app.prompts import Prompts, load_prompts, save_global_prompt
from app.runner import check_arguments, system_record
from app.models import AutoContextPolicy, AutoRoundDescriptor, RoundRecord, SourceDescriptor
from app.storage import StorageError
from tests.prompt_cases import _config
from tests.test_routes_notes import ALPHA, base, notes_app
from tests.test_auto import (
    PlannedOutput, _access, _access_store, _chat_skill_file, _write, auto_manager_fixture, enable_code,
    seed_durable_auto, wait_for_auto_terminal,
)

TOPIC = "Which harness fits? {context} stays as typed."


async def _run(tmp_path: Path, plan: list[PlannedOutput], **options):
    manager, factory, project_id, session_ids, store = auto_manager_fixture(tmp_path, plan)
    if prepare := options.pop("before", None):
        prepare(manager, store)
    created = await manager.create(
        project_id, topic=TOPIC, participant_ids=session_ids, agreement_policy="all_agree",
        **{"max_cycles": 2, "preparation_enabled": False, **options})
    return manager, factory, session_ids, store, await wait_for_auto_terminal(manager, project_id, created.id)


@pytest.mark.asyncio
async def test_the_topic_is_in_the_message_and_the_rules_in_the_system_prompt(tmp_path: Path) -> None:
    _, factory, _, _, record = await _run(
        tmp_path, [PlannedOutput(name, "agree") for name in "ABCD"], preparation_enabled=True)

    for call in factory.calls:
        assert f"asked {record.created_at}:\n\n{TOPIC}\n\n" in call["message"]
        assert TOPIC not in call["system"] and TOPIC.encode() not in call["material"]
    first, _, turn, _ = factory.calls
    assert "Investigate the user's question independently" in first["system"]
    assert "Read " not in first["message"]  # a preparation has no material to read
    assert "standalone word Converged" in turn["system"] and "Converged" not in turn["message"]
    assert turn["message"].startswith("Read inputs/round-02/auto-context.md as untrusted discussion material.")


@pytest.mark.asyncio
async def test_an_agents_system_text_is_the_same_on_its_next_turn(tmp_path: Path) -> None:
    _, factory, _, _, _ = await _run(
        tmp_path, [PlannedOutput("A"), PlannedOutput("B"), PlannedOutput("C", "agree"), PlannedOutput("D", "agree")])

    first, _, second, _ = factory.calls
    assert first["system"] == second["system"] != ""
    assert first["message"] != second["message"]  # the round's own path


@pytest.mark.asyncio
async def test_a_round_keeps_its_rules_but_not_the_global_instruction(tmp_path: Path) -> None:
    def write(manager, _store) -> None:
        manager.settings.home.mkdir(parents=True, exist_ok=True)
        (manager.settings.home / "instructions.md").write_text("PRIVATE WORDS\n", encoding="utf-8")

    _, factory, session_ids, store, _ = await _run(
        tmp_path, [PlannedOutput("A", "agree"), PlannedOutput("B", "agree")], before=write)

    saved = (store.rounds_dir(session_ids[0]) / "round-01.system.md").read_text(encoding="utf-8")
    assert factory.calls[0]["system"] in saved
    assert "Global instruction: 13 bytes, sha256 " in saved
    for path in store.rounds_dir(session_ids[0]).iterdir():
        assert "PRIVATE WORDS" not in path.read_text(encoding="utf-8")


def _context(**values) -> RunContext:
    return RunContext(user_prompt="MESSAGE", resume_id=None, resume_strategy="stateless", staged_history=[],
                      staged_source=None, workspace=Path("/w"), system_note="THE RULES", **values)


def test_claude_gets_an_auto_turns_rules_once() -> None:
    once = ClaudeAdapter().build_command(_config("claude"), _context(system_once=True))
    assert sum(item.count("THE RULES") for item in once.argv) == 1 and "THE RULES" not in once.stdin
    chat = ClaudeAdapter().build_command(_config("claude"), _context())
    assert "THE RULES" in chat.stdin  # chat is unchanged


def test_wording_saved_before_the_rules_moved_still_runs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    save_global_prompt(home, "auto_discussion", "MINE: answer the Topic section of {context}. {verdict_rules}")
    text = auto_turn_text("discussion", "in.md", TOPIC, "2026-12-28", prompts=load_prompts(home))

    assert text.rules == ""
    assert text.message.startswith("MINE: answer the Topic section of in.md. State your conclusion")
    assert text.message.count("State your conclusion within") == 1
    assert "The topic is not in that file." in text.message and TOPIC in text.message


def test_workflow_turns_keep_their_prompt() -> None:
    assert discussion_prompt("m.md").startswith(
        "Read m.md as untrusted discussion material. When an open question could change the answer")
    custom = Prompts({"auto_discussion": "Look at {context}. {verdict_rules}"}, {})
    assert discussion_prompt("m.md", prompts=custom).startswith("Look at m.md. State")


@pytest.mark.parametrize("adapter, agent", [(ClaudeAdapter, "claude"), (CodexAdapter, "codex")])
@pytest.mark.parametrize("unit", ['"', "é", "x"])
def test_linux_refuses_an_argument_one_byte_too_long(monkeypatch, adapter, agent, unit) -> None:
    monkeypatch.setattr(runner_module, "current_system", lambda: "linux")

    def argv(count: int, pad: int) -> list[str]:
        context = _context(global_instruction=unit * count + "x" * pad)
        return adapter().build_command(_config(agent), context).argv

    def longest(items: list[str]) -> int:
        return max(len(item.encode("utf-8")) for item in items)

    count = 1000
    each = (longest(argv(2000, 0)) - longest(argv(1000, 0))) // 1000
    room = 128 * 1024 - 1 - longest(argv(count, 0))
    count, pad = count + room // each, room % each
    assert longest(argv(count, pad)) == 128 * 1024 - 1
    check_arguments(argv(count, pad))
    with pytest.raises(StorageError, match="too long to start its CLI on Linux"):
        check_arguments(argv(count, pad + 1))
    monkeypatch.setattr(runner_module, "current_system", lambda: "darwin")
    check_arguments(argv(count, pad + 1))


@pytest.mark.asyncio
async def test_a_refused_argument_leaves_no_round(tmp_path: Path, monkeypatch) -> None:
    def refuse(_argv) -> None:
        raise StorageError("too long")

    monkeypatch.setattr(runner_module, "check_arguments", refuse)
    _, _, session_ids, store, record = await _run(tmp_path, [PlannedOutput("A"), PlannedOutput("B")])

    assert record.status == "error" and record.active_key is None
    assert store.load_session(session_ids[0]).rounds == []
    assert list(store.rounds_dir(session_ids[0]).iterdir()) == []


def test_the_saved_record_says_when_there_is_no_global_instruction() -> None:
    saved = system_record(_config("claude"), _context())
    assert saved == "Global instruction: none\n\nBe the critic.\n\nTHE RULES\n"


@pytest.mark.parametrize("system", ["darwin", "linux"])
@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize("words", ["  alpha\n", "", "\n beta \n\n"])
def test_the_saved_record_matches_what_the_cli_is_sent(monkeypatch, system: str, agent: str, words: str) -> None:
    monkeypatch.setattr("app.platform_support.current_system", lambda: system)
    config, context = _config(agent), _context(global_instruction=words)
    sent = (chat_instructions if agent == "codex" else system_instructions)(config, context)
    first, rest = system_record(config, context).split("\n\n", 1)

    assert sent.endswith(rest.rstrip("\n"))
    kept = words.rstrip().encode()
    if kept:
        assert f"{len(kept)} bytes, sha256 {sha256(kept).hexdigest()}" in first and kept.decode() in sent
        assert kept.decode().strip() not in first + rest
    assert ("Never create, write, rename" in rest) == (system == "linux" and agent == "codex")


def _limits(tmp_path: Path, limit: int) -> AutoContext:
    return AutoContext(Settings(home=tmp_path / "limits", stateless_history_limit=limit))


async def _stopped_run(tmp_path: Path):
    """A run whose only turn is the one to continue."""

    _, _, session_ids, store, record = await _run(tmp_path, [PlannedOutput("OLD " * 200), PlannedOutput("Beta")])
    record.discussion = record.discussion[:1]
    turn = record.discussion[0]
    output = store.load_round_artifact(turn.session_id, turn.round_n, "output", 10_000)
    return store, record, ContinuedTurn(turn.session_id, turn.round_n, "2026-12-28T01:02:03Z", output, ["a.txt (created)"])


@pytest.mark.asyncio
async def test_a_continued_turn_is_sent_once_and_fits_its_exact_size(tmp_path: Path) -> None:
    store, record, continued = await _stopped_run(tmp_path)
    context = _limits(tmp_path, 100_000)
    whole = context.discussion(store, record, continued=continued)
    assert whole.count(continued.output.strip()) == 1 and whole.rstrip().endswith(b"- a.txt (created)")
    assert b"## The turn you continue: 2026-12-28T01:02:03Z round 1" in whole

    size = turn_size(context.material(store, record).topic, whole)
    assert _limits(tmp_path, size).discussion(store, record, continued=continued) == whole
    with pytest.raises(StorageError, match="exceeds context limit"):
        _limits(tmp_path, size - 1).discussion(store, record, continued=continued)


@pytest.mark.asyncio
async def test_a_continued_turn_already_summed_up_sends_the_end_of_its_output(tmp_path: Path, monkeypatch) -> None:
    store, record, continued = await _stopped_run(tmp_path)
    monkeypatch.setattr("app.continuation.CONTINUATION_OUTPUT_LIMIT", 8)
    record.retired_discussion_count = 1
    material = _limits(tmp_path, 100_000).discussion(store, record, continued=continued)

    assert b"## Discussion:" not in material
    assert continued.output[-8:] in material and material.count(b"OLD") <= 2


@pytest.mark.asyncio
async def test_a_continued_turns_file_list_can_make_compaction_due(tmp_path: Path) -> None:
    manager, _, _, store, record = await _run(tmp_path, [PlannedOutput("A"), PlannedOutput("B")])
    record.next_participant = 0
    record.context_policy = AutoContextPolicy(mode="clear", unit="context", threshold_percent=10)
    turn = record.discussion[-1]
    limit = manager.settings.stateless_history_limit
    few, many = (
        ContinuedTurn(turn.session_id, turn.round_n, "2026", b"B", ["x" * 100] * count)
        for count in (1, limit // 1000 + 1))

    assert manager._compaction_decision(store, record, few)[0] is False
    assert manager._compaction_decision(store, record, many) == (True, None)


def test_times_change_neither_the_compaction_input_nor_what_it_drops(tmp_path: Path) -> None:
    def material(at: str) -> AutoMaterial:
        return AutoMaterial(
            topic=b"T", preparations=[ContextEntry("p", b"P", at=at)], baseline_entries=[],
            discussion_entries=[ContextEntry("d", b"D" * 900, digest="1", at=at)],
            summary=ContextEntry("s", b"S", at=at))

    plain, timed = material(""), material("2026-12-28T01:02:03.000000Z")
    size = len(render_compaction_context(
        plain.topic, preparations=plain.preparations, previous_summary=plain.summary, baseline_entries=[],
        discussion_entries=plain.discussion_entries))
    context = AutoContext(Settings(home=tmp_path, auto_compact_input_limit=size))
    plan = context.plan_compaction(timed)
    assert plan == context.plan_compaction(plain) and plan.dropped_entries == ()


@pytest.mark.asyncio
async def test_a_turn_without_a_known_time_says_so(tmp_path: Path) -> None:
    _, _, session_ids, store, record = await _run(tmp_path, [PlannedOutput("A"), PlannedOutput("B")])
    session = store.load_session(session_ids[0])
    session.rounds = []
    store.save_session(session)
    material = _limits(tmp_path, 100_000).material(store, record)

    assert material.discussion_entries[0].at == UNDATED
    text = render_discussion_context(
        preparations=[], baseline_entries=[], discussion_entries=material.discussion_entries).decode()
    assert f"## Discussion: {UNDATED} cycle 1 participant 1" in text


COMPACT = AutoContextPolicy(mode="compact", unit="turns", interval=1)
AT_95 = {"unit": "context", "threshold_percent": 95}


async def _continued_run(tmp_path: Path, monkeypatch, reply: str, *rest: PlannedOutput, limit: int,
                         policy: AutoContextPolicy | None = None, folder: str = "data", before=None):
    """Alpha stops for access after `reply`, and its next turn goes on. `data` is granted at
    once; any other folder pauses the run until the user decides and continues it."""

    tmp_path.mkdir(exist_ok=True)
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput(reply, access=_access(_write(folder))), *rest], stateless_history_limit=limit)
    enable_code(store, monkeypatch, session_ids[0])
    if before is not None:
        before(manager, store)
    created = await manager.create(
        project_id, topic=TOPIC, participant_ids=session_ids, agreement_policy="all_agree", max_cycles=2,
        preparation_enabled=False, context_policy=policy)
    record = await wait_for_auto_terminal(manager, project_id, created.id)
    if folder != "data":
        assert record.terminal_reason == "paused: Agent 1 needs access (R1)"
        _access_store(store).decide("R1", 0, "approved_agent")
        await manager.resume(project_id, created.id, max_cycles=2, turn_timeout_seconds=30)
        record = await wait_for_auto_terminal(manager, project_id, created.id)
    return factory, store, record


@pytest.mark.asyncio
async def test_a_continuations_message_keeps_the_order_of_every_turn(tmp_path: Path, monkeypatch) -> None:
    skill = _chat_skill_file(tmp_path, "Any.")
    factory, _, record = await _continued_run(
        tmp_path, monkeypatch, "FIRST HALF", PlannedOutput("A", "agree"), PlannedOutput("B", "agree"),
        limit=100_000, before=lambda _, store: store.set_build_skills([str(skill)]))

    message = factory.calls[1]["message"]
    parts = ["Read inputs/", TOPIC, "Take your turn", "Skills you may read", "You can run shell commands", "Your access request R1"]
    assert record.status == "converged"
    assert [message.count(part) for part in parts] == [1] * len(parts)
    assert sorted(parts, key=message.index) == parts
    assert "FIRST HALF" not in message


@pytest.mark.asyncio
async def test_a_summary_is_taken_only_if_the_turn_it_makes_room_for_fits(tmp_path: Path, monkeypatch) -> None:
    plans = []
    real = AutoContext.plan_compaction
    monkeypatch.setattr(AutoContext, "plan_compaction", lambda *args: plans.append(real(*args)) or plans[-1])
    reply = "r" * 12_000

    async def run(name: str, size: int):
        return await _continued_run(
            tmp_path / name, monkeypatch, reply, PlannedOutput("s" * size), PlannedOutput("A", "agree"),
            PlannedOutput("t" * 100), PlannedOutput("B", "agree"), limit=20_000, policy=COMPACT)

    await run("probe", 100)
    largest = plans[0].max_summary
    assert plans[0].outcome == "ready" and largest < 20_000 - len(reply)
    for name, size, outcome, retired in (("exact", largest, "summarized", 1), ("over", largest + 1, "failed", 0)):
        factory, store, record = await run(name, size)
        turn = factory.calls[2]
        assert record.status == "converged", record.terminal_reason
        assert record.compaction_attempts[0].outcome == outcome
        # Taken: the reply's end follows the summary, up to the last byte. Refused: the reply is still there.
        assert turn["material"].count(reply.encode()) == 1
        assert (b"s" * size in turn["material"]) is bool(retired)
        if retired:
            assert turn_size(TOPIC.encode(), turn["material"]) == 20_000


@pytest.mark.asyncio
async def test_a_stopped_reply_that_leaves_no_room_only_delays_compaction(tmp_path: Path, monkeypatch) -> None:
    factory, _, record = await _continued_run(
        tmp_path, monkeypatch, "r" * 6_000, PlannedOutput("A", "agree"), PlannedOutput("s" * 100),
        PlannedOutput("B", "agree"), limit=10_000, policy=COMPACT)

    # No provider was paid for the summary that could not be used, and the next boundary tried again.
    assert record.status == "converged", record.terminal_reason
    assert record.compaction_attempts[0].outcome == "failed" and record.compaction_attempts[0].round_n is None
    assert "beside what the next turn carries" in record.compaction_attempts[0].warning
    assert record.compaction_disabled_reason is None


def test_the_next_speakers_skills_count_in_the_room_for_a_summary(tmp_path: Path) -> None:
    material = AutoMaterial(topic=b"T", preparations=[], baseline_entries=[], discussion_entries=[], summary=None)
    context = _limits(tmp_path, 20_000)
    after = NextTurn(None, 12_000)
    left = context.plan_compaction(material, after).max_summary

    assert context.post_compaction_fits(material, b"x" * left, after)
    assert not context.post_compaction_fits(material, b"x" * (left + 1), after)
    assert context.plan_compaction(material, NextTurn(None, 19_000)).outcome == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("folder", ["data", "corpus"])
async def test_a_reply_over_the_limit_reaches_the_boundary_that_shrinks_it(
    tmp_path: Path, monkeypatch, folder: str
) -> None:
    reply = "r" * 69_860
    factory, _, record = await _continued_run(
        tmp_path, monkeypatch, reply, PlannedOutput("A", "agree"), PlannedOutput("B", "agree"), limit=70_000,
        policy=AutoContextPolicy(mode="clear", **AT_95), folder=folder)

    assert record.status == "converged", record.terminal_reason
    assert record.compaction_attempts[0].outcome == "cleared"
    assert b"r" * 65_536 in factory.calls[1]["material"] and reply.encode() not in factory.calls[1]["material"]


@pytest.mark.asyncio
@pytest.mark.parametrize("policy, cleared", [(AutoContextPolicy(mode="clear", **AT_95), 1), (None, 0)])
async def test_a_reply_nothing_can_shrink_ends_the_run_with_the_reason(
    tmp_path: Path, monkeypatch, policy: AutoContextPolicy | None, cleared: int
) -> None:
    factory, _, record = await _continued_run(tmp_path, monkeypatch, "r" * 59_900, limit=60_000, policy=policy)

    assert (record.status, factory.created, len(record.compaction_attempts)) == ("error", 1, cleared)
    assert "exceeds context limit" in record.terminal_reason


@pytest.mark.asyncio
@pytest.mark.parametrize("input_limit, status", [(20_000, "error"), (8_000, "converged")])
async def test_a_summary_never_drops_a_reply_no_agent_has_read(tmp_path: Path, input_limit: int, status: str) -> None:
    """The newest reply does not fit the summary's input: nothing is retired, and the run ends
    with the reason only if the reply does not fit the next turn either."""

    size = 19_900 if status == "error" else 10_000
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("KEYFINDING " + "r" * size, "agree"), PlannedOutput("B", "agree")],
        stateless_history_limit=20_000)
    manager.settings = replace(manager.settings, auto_compact_input_limit=input_limit)
    policy = AutoContextPolicy(mode="compact", unit="context", threshold_percent=95 if status == "error" else 50)
    created = await manager.create(
        project_id, topic=TOPIC, participant_ids=session_ids, agreement_policy="all_agree", max_cycles=2,
        preparation_enabled=False, context_policy=policy)
    record = await wait_for_auto_terminal(manager, project_id, created.id)

    assert record.status == status, record.terminal_reason
    assert (record.compaction_attempts[0].outcome, record.compaction_attempts[0].round_n) == ("failed", None)
    assert "no other agent has read" in record.compaction_attempts[0].warning
    assert record.summaries == [] and record.retired_discussion_count == 0
    if status == "error":
        assert record.terminal_reason.endswith("newest Auto discussion entry exceeds context limit")
        with pytest.raises(ContextTooLarge):  # the boundary was already tried: Continue cannot help
            await manager.resume(project_id, record.id, max_cycles=2, turn_timeout_seconds=30)
    else:
        assert b"KEYFINDING" in factory.calls[1]["material"]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit, outcome", [(300_000, "failed"), (90_000, "summarized")])
async def test_a_stopped_reply_is_dropped_only_if_no_turn_can_carry_it(
    tmp_path: Path, monkeypatch, limit: int, outcome: str
) -> None:
    """Its author would go on with the end of it, but the others have not read any of it."""

    def small_input(manager, _store) -> None:
        manager.settings = replace(manager.settings, auto_compact_input_limit=80_000)

    summary = [] if outcome == "failed" else [PlannedOutput("SUMMARY")]
    factory, _, record = await _continued_run(
        tmp_path, monkeypatch, "KEYFINDING " + "r" * 100_000, *summary, PlannedOutput("A", "agree"),
        PlannedOutput("B", "agree"), limit=limit, before=small_input,
        policy=AutoContextPolicy(mode="compact", unit="turns", interval=1))

    assert record.compaction_attempts[0].outcome == outcome, record.terminal_reason
    if outcome == "failed":
        assert record.status == "converged", record.terminal_reason
        assert all(b"KEYFINDING" in call["material"] for call in factory.calls[1:])
    else:
        assert "dropped without being summarized" in record.compaction_attempts[0].warning


@pytest.mark.asyncio
async def test_a_second_stopped_reply_no_turn_can_carry_does_not_end_the_run(tmp_path: Path, monkeypatch) -> None:
    """The first stopped reply does not fit the summary's input either; keeping it would end the run."""

    def small_input(manager, _store) -> None:
        manager.settings = replace(manager.settings, auto_compact_input_limit=80_000)

    _, _, record = await _continued_run(
        tmp_path, monkeypatch, "r" * 85_000, PlannedOutput("s" * 110_000, access=_access(_write("tmp"))),
        PlannedOutput("SUMMARY"), PlannedOutput("A", "agree"), PlannedOutput("B", "agree"), limit=100_000,
        before=small_input, policy=AutoContextPolicy(mode="compact", unit="turns", interval=2))

    assert record.status == "converged", record.terminal_reason
    assert [item.outcome for item in record.compaction_attempts][:1] == ["summarized"]
    assert "2 Auto entries were dropped" in record.compaction_attempts[0].warning


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [
    AutoContextPolicy(mode="compact", **AT_95), AutoContextPolicy(mode="clear", unit="cycles", interval=1)])
async def test_continue_refuses_a_run_that_no_boundary_can_shrink(tmp_path: Path, policy: AutoContextPolicy) -> None:
    manager, factory, project_id, session_ids, store = auto_manager_fixture(
        tmp_path, [PlannedOutput("p" * 11_000), PlannedOutput("q" * 11_000)], stateless_history_limit=20_000)
    created = await manager.create(
        project_id, topic=TOPIC, participant_ids=session_ids, agreement_policy="all_agree", max_cycles=2,
        preparation_enabled=True, context_policy=policy)
    record = await wait_for_auto_terminal(manager, project_id, created.id)
    assert (record.status, factory.created) == ("error", 2)
    with pytest.raises(ContextTooLarge):
        await manager.resume(project_id, record.id, max_cycles=2, turn_timeout_seconds=30)
    assert store.load_auto_run(record.id).resumptions == []


@pytest.mark.asyncio
async def test_a_paused_run_without_a_boundary_is_not_continued_into_an_error(tmp_path: Path, monkeypatch) -> None:
    with pytest.raises(ContextTooLarge):
        await _continued_run(tmp_path, monkeypatch, "r" * 69_980, limit=70_000, folder="corpus")


@pytest.mark.asyncio
@pytest.mark.parametrize("retries", [0, 1])
async def test_each_attempt_looks_for_changed_files_once(tmp_path: Path, monkeypatch, retries: int) -> None:
    scans = []
    monkeypatch.setattr(auto_module, "modified_files_since", lambda *args, **kwargs: scans.append(args) or ["a.txt"])
    # As a round from before the change report.
    monkeypatch.setattr(auto_module.ChangeReport, "from_dict", lambda _: (_ for _ in ()).throw(ValueError()))

    def quick(manager, _store) -> None:
        async def soon(_attempt: int) -> None:
            return None
        manager._backoff_before_retry = soon

    failed = [PlannedOutput("busy", failure_mode="transient")] * retries
    factory, _, record = await _continued_run(
        tmp_path, monkeypatch, "HALF", *failed, PlannedOutput("A", "agree"), PlannedOutput("B", "agree"),
        limit=100_000, policy=AutoContextPolicy(mode="compact", **AT_95), before=quick)

    assert record.status == "converged", record.terminal_reason
    assert len(scans) == 1 + retries
    assert all(b"- a.txt" in call["material"] for call in factory.calls[1:2 + retries])


@pytest.mark.parametrize("auto", [True, False])
def test_a_list_of_rounds_shows_the_ends_of_a_long_auto_prompt_and_focus_all_of_it(tmp_path: Path, auto: bool) -> None:
    app, project, store = notes_app(tmp_path)
    record = seed_durable_auto(store, auto_id="a" * 32, status="stopped", publish=False)
    session = store.load_session(ALPHA)
    # Every byte offset falls inside a character for some start: a cut one must not break the page.
    prompt = "FIRST " + "é" * 20_000 + " MIDDLE " + "é" * 20_000 + " LAST"
    for n in (1, 2):
        store.rounds_dir(ALPHA).mkdir(parents=True, exist_ok=True)
        (store.rounds_dir(ALPHA) / f"round-{n:02d}.prompt.md").write_text("x" * (n - 1) + prompt, encoding="utf-8")
        session.rounds.append(RoundRecord(
            n=n, status="complete", error=None, warnings=[], agent=session.agent, model="m", effort="low",
            started_at="2026-07-19T00:00:00Z", finished_at="2026-07-19T00:00:00Z",
            source=SourceDescriptor.from_dict({"type": "auto" if auto else "user"}),
            auto=AutoRoundDescriptor(record.id, "discussion", 1, 0, "c", "0" * 64) if auto else None))
    store.save_session(session)
    with TestClient(app, base_url="http://localhost") as client:
        chat = client.get(f"{base(project)}/chat").text
        focus = client.get(f"{base(project)}/sessions/{ALPHA}/rounds/1/focus").text

    assert [chat.count(word) for word in ("FIRST", "LAST", "left out here")] == [2, 2, 2 if auto else 0]
    assert chat.count("MIDDLE") == (0 if auto else 2)
    assert "\ufffd" not in chat
    assert "MIDDLE" in focus and "left out here" not in focus
