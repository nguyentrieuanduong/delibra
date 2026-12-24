"""How much agreement ends a discussion (design 2026-12-22, AC), and how a reply says it agrees."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Literal
import unicodedata

if TYPE_CHECKING:
    from app.models import AutoRunRecord

POLICIES = frozenset({"all_agree", "first_agree", "n_agree"})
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


def agreed(
    policy: str, threshold: int | None, *, participants: int, votes: int, complete: bool,
    first_cycle: bool, latest_agrees: bool,
) -> bool:
    """Whether the turn just recorded ends a discussion by agreement.

    `votes`: distinct agents whose current-cycle verdict is "agree". `complete`: everyone has
    spoken in this cycle. In cycle 1 everyone speaks before the check. Later, One and N stop
    only on a turn that itself agrees; `>=` because a lowered N can leave more votes than N.
    """

    needed = {"all_agree": participants, "first_agree": 1}.get(policy, threshold)
    assert needed is not None  # storage refuses an n_agree record without one
    if votes < needed:
        return False
    return complete if first_cycle or policy == "all_agree" else latest_agrees


def end_reason(record: AutoRunRecord) -> str | None:
    """Why the turn just recorded ends the run by agreement, or None.

    Votes are the current cycle's turns, one per agent: a continued turn gives way to its
    continuation. `agreed` holds the rule.
    """

    latest = record.discussion[-1]
    last = record.next_participant == len(record.participants) - 1
    first_cycle = record.current_cycle == 1
    continued = {(turn.session_id, turn.continues) for turn in record.discussion if turn.continues is not None}
    turns = [
        turn for turn in record.discussion
        if turn.cycle == record.current_cycle and (turn.session_id, turn.round_n) not in continued
    ]
    votes = len({turn.session_id for turn in turns if turn.verdict == "agree"})
    if not agreed(
        record.agreement_policy, record.agreement_threshold, participants=len(record.participants), votes=votes,
        complete=last and len(turns) == len(record.participants), first_cycle=first_cycle,
        latest_agrees=latest.verdict == "agree",
    ):
        return None
    if record.agreement_policy == "all_agree":
        return "all participants agreed"
    if record.agreement_policy == "first_agree":
        return "first participant agreement after initial cycle" if first_cycle else "first participant agreement"
    return f"{votes} of {len(record.participants)} participants agreed"
