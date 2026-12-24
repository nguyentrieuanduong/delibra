from __future__ import annotations

import pytest

from app.workflow_runs import discussion_outcome


@pytest.mark.parametrize("policy, threshold, cycle, verdicts, expected", [
    ("first_agree", None, 1, ["agree"], "next"),  # everybody speaks once first
    ("first_agree", None, 1, ["agree", "continue"], "converged"),
    ("first_agree", None, 1, ["continue", "continue"], "next"),
    ("first_agree", None, 2, ["agree"], "converged"),
    ("first_agree", None, 2, ["continue"], "next"),
    ("first_agree", None, 3, ["continue", "continue"], "limit"),
    ("all_agree", None, 1, ["agree", "agree"], "converged"),
    ("all_agree", None, 1, ["agree", "continue"], "next"),
    ("all_agree", None, 3, ["agree"], "next"),
    ("all_agree", None, 3, ["continue", "agree"], "limit"),
    ("n_agree", 2, 1, ["agree", "agree"], "next"),  # of three
    ("n_agree", 2, 1, ["agree", "agree", "continue"], "converged"),
    ("n_agree", 2, 2, ["agree", "agree"], "converged"),
    ("n_agree", 2, 2, ["agree", "continue"], "next"),
    ("n_agree", 2, 3, ["continue", "agree", "continue"], "limit"),
])
def test_discussion_outcome(policy: str, threshold: int | None, cycle: int, verdicts: list[str], expected: str) -> None:
    assert discussion_outcome(
        policy, threshold, cycle=cycle, max_cycles=3, participants=3 if threshold else 2,
        verdicts=verdicts) == expected
