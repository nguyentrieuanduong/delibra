"""How much agreement ends an Auto discussion (design 2026-12-22, AC)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models import AutoRunRecord

POLICIES = frozenset({"all_agree", "first_agree", "n_agree"})


def choice_problem(policy: object, threshold: object, participants: int) -> str | None:
    """Why a policy and threshold cannot be used together, or None."""

    if policy not in POLICIES:
        return "Auto agreement policy is invalid"
    if policy != "n_agree":
        return None if threshold is None else "Only N agree takes a number of agents"
    if type(threshold) is not int or not 1 <= threshold <= participants:
        return f"N agree needs a whole number from 1 through {participants}"
    return None


def choice_label(policy: str, threshold: int | None, participants: int) -> str:
    if policy == "n_agree":
        return f"{threshold} of {participants} agree"
    return "All agree" if policy == "all_agree" else "One agrees"


def end_reason(record: AutoRunRecord) -> str | None:
    """Why the turn just recorded ends the run by agreement, or None.

    Votes are the current cycle's turns, one per agent: a continued turn gives way to its
    continuation. In cycle 1 everyone speaks before the check. Later, One and N stop only on
    a turn that itself agrees; `>=` because lowering N on Continue can leave more votes than N.
    """

    latest = record.discussion[-1]
    last = record.next_participant == len(record.participants) - 1
    first_cycle = record.current_cycle == 1
    continued = {(turn.session_id, turn.continues) for turn in record.discussion if turn.continues is not None}
    turns = [
        turn for turn in record.discussion
        if turn.cycle == record.current_cycle and (turn.session_id, turn.round_n) not in continued
    ]
    everyone = len(turns) == len(record.participants)
    votes = len({turn.session_id for turn in turns if turn.verdict == "agree"})
    if record.agreement_policy == "all_agree":
        return "all participants agreed" if last and everyone and votes == len(record.participants) else None
    needed = 1 if record.agreement_policy == "first_agree" else record.agreement_threshold
    assert needed is not None  # storage refuses an n_agree record without one
    if votes < needed:
        return None
    if first_cycle:
        if not (last and everyone):
            return None
    elif latest.verdict != "agree":
        return None
    if record.agreement_policy == "first_agree":
        return "first participant agreement after initial cycle" if first_cycle else "first participant agreement"
    return f"{votes} of {len(record.participants)} participants agreed"
