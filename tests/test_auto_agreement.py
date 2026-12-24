"""How much agreement ends an Auto discussion (AC)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.auto_agreement import agreed, choice_label, choice_problem, end_reason


def turn(agent: int, cycle: int, verdict: str, round_n: int = 1, continues: int | None = None):
    return SimpleNamespace(session_id=str(agent), cycle=cycle, verdict=verdict, round_n=round_n, continues=continues)


def run(policy: str, votes: str, *, n: int | None = None, agents: int = 3, cycle: int = 2, earlier=()):
    """`votes`: this cycle's verdicts in speaking order, a(gree) or c(ontinue)."""

    turns = [turn(i, cycle, "agree" if v == "a" else "continue", 10 + i) for i, v in enumerate(votes)]
    return SimpleNamespace(
        agreement_policy=policy, agreement_threshold=n, current_cycle=cycle,
        participants=[None] * agents, next_participant=len(votes) - 1, discussion=[*earlier, *turns],
    )


@pytest.mark.parametrize(("policy", "n", "votes", "stops"), [
    ("first_agree", None, "a", True), ("first_agree", None, "c", False),
    ("first_agree", None, "ac", False),  # an agreement that did not stop the run is not re-used
    ("n_agree", 2, "a", False), ("n_agree", 2, "aa", True), ("n_agree", 2, "aca", True), ("n_agree", 2, "aac", False),
    ("n_agree", 1, "aaa", True),  # N lowered on Continue: three votes, not exactly one
    ("n_agree", 3, "aaa", True), ("n_agree", 3, "aac", False),
    ("all_agree", None, "aa", False), ("all_agree", None, "aaa", True), ("all_agree", None, "aca", False),
])
def test_later_cycles(policy, n, votes, stops) -> None:
    assert (end_reason(run(policy, votes, n=n)) is not None) is stops


@pytest.mark.parametrize(("policy", "n", "votes", "stops"), [
    ("first_agree", None, "aa", False), ("first_agree", None, "acc", True), ("first_agree", None, "ccc", False),
    ("n_agree", 2, "aa", False), ("n_agree", 2, "aac", True), ("n_agree", 2, "acc", False),
    ("all_agree", None, "aaa", True), ("all_agree", None, "aac", False),
])
def test_the_first_cycle_waits_for_everyone(policy, n, votes, stops) -> None:
    assert (end_reason(run(policy, votes, n=n, cycle=1)) is not None) is stops


def test_earlier_cycles_do_not_vote() -> None:
    earlier = [turn(0, 1, "agree"), turn(1, 1, "agree")]
    assert end_reason(run("n_agree", "a", n=2, earlier=earlier)) is None


def test_a_continuation_replaces_the_verdict_it_continues() -> None:
    record = run("n_agree", "a", n=2)
    record.discussion = [turn(0, 2, "agree", 5), turn(0, 2, "continue", 6, continues=5), turn(1, 2, "agree", 5)]
    record.next_participant = 1
    assert end_reason(record) is None
    record.discussion[1].verdict = "agree"  # still one vote for agent 0
    assert end_reason(record) == "2 of 3 participants agreed"


def test_the_reason_gives_the_actual_count() -> None:
    assert end_reason(run("n_agree", "aaa", n=1)) == "3 of 3 participants agreed"


@pytest.mark.parametrize(("policy", "n", "ok"), [
    ("all_agree", None, True), ("first_agree", None, True), ("n_agree", 1, True), ("n_agree", 3, True),
    ("n_agree", None, False), ("n_agree", 0, False), ("n_agree", 4, False), ("n_agree", True, False),
    ("n_agree", "2", False), ("all_agree", 2, False), ("most", None, False),
])
def test_choices(policy, n, ok) -> None:
    assert (choice_problem(policy, n, 3) is None) is ok


def test_labels() -> None:
    assert [choice_label(*c, 3) for c in (("all_agree", None), ("first_agree", None), ("n_agree", 2))] == [
        "All agree", "One agrees", "2 of 3 agree"]


@pytest.mark.parametrize(("policy", "threshold", "votes", "complete", "first_cycle", "latest_agrees", "ends"), [
    ("all_agree", None, 3, True, True, True, True), ("all_agree", None, 3, True, False, True, True),
    ("all_agree", None, 2, True, False, True, False), ("all_agree", None, 3, False, False, True, False),
    ("first_agree", None, 1, False, True, True, False), ("first_agree", None, 1, True, True, False, True),
    ("first_agree", None, 1, False, False, True, True), ("first_agree", None, 1, False, False, False, False),
    ("n_agree", 2, 1, True, False, True, False), ("n_agree", 2, 2, False, False, True, True),
    ("n_agree", 2, 3, False, False, True, True), ("n_agree", 2, 2, False, True, True, False),
])
def test_the_rule_needs_no_run_record(policy, threshold, votes, complete, first_cycle, latest_agrees, ends) -> None:
    """Workflows use the same rule without an Auto run (RS-D2)."""

    assert agreed(policy, threshold, participants=3, votes=votes, complete=complete, first_cycle=first_cycle,
                  latest_agrees=latest_agrees) is ends
