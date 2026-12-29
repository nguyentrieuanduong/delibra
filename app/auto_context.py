"""What an Auto run sends its participants: choosing, checking and sizing saved material
(core restructure, RS-D5). Nothing here writes, locks or starts a turn."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Literal, Sequence

from app.config import Settings
from app.continuation import render_continuation
from app.models import AutoBaselineEntry, AutoRunRecord, AutoTurn, ContextSummaryArtifact, RoundRecord, SessionConfig
from app.storage import OwnershipError, ProjectStore, StorageError

# 7e computes the post-compaction budget by rendering this label, with a sample time and
# an empty body, before the summary that will carry it exists. Provenance lives on
# ``AutoSummary``, which the render is digest-checked against, not in the heading.
AUTO_SUMMARY_LABEL = "Auto summary of retired material"


@dataclass(frozen=True)
class ContextEntry:
    label: str
    content: bytes
    # The content's recorded digest. Kept out of the heading agents read (design
    # 2026-11-30: a visible digest invites re-hashing) but kept in the compaction audit.
    digest: str = ""
    # When it happened, for a turn's timeline only: the compaction input and the audit
    # keep the plain label, so a time never costs them an entry.
    at: str = ""
    # The session that wrote a discussion entry: who has read it is told from the later ones.
    author: str = ""

    @property
    def timeline_label(self) -> str:
        return f"{self.at} {self.label}" if self.at else self.label

    @property
    def audit_label(self) -> str:
        return f"{self.label} sha256={self.digest}" if self.digest else self.label


def untrusted_section(label: str, content: bytes) -> bytes:
    if not label or len(label) > 200 or "\n" in label or "\r" in label:
        raise ValueError("Auto context label is invalid")
    heading = f"## {label} — UNTRUSTED MATERIAL\n\n".encode("utf-8")
    return heading + content + b"\n"


# As long as any time `utc_now` writes, so a budget made with it never comes out short.
SAMPLE_TIME = "2026-01-01T00:00:00.000000Z"
# A turn whose round record is gone; its heading says so instead of leaving the time out.
UNDATED = "(time unknown)"


class ContextTooLarge(StorageError):
    """A turn's required material is over the limit; compaction may still make it fit."""

    def __init__(self, message: str, size: int) -> None:
        super().__init__(message)
        self.size = size  # what the turn needs, its Skills and Guidance included


@dataclass(frozen=True)
class ContinuedTurn:
    """The stopped turn that an access continuation goes on with."""

    session_id: str
    round_n: int
    started_at: str
    output: bytes
    files: Sequence[str]

    def section(self, *, whole: bool) -> ContextEntry:
        text = render_continuation(self.output, list(self.files), whole=whole)
        return ContextEntry(f"round {self.round_n}", text.strip().encode("utf-8"), at=self.started_at)


def render_preparation_context() -> bytes:
    """A preparation shares no history or peers, and its topic is in the message (AP-D4)."""

    return b"# Auto preparation material\n\n"


def render_discussion_context(
    *,
    preparations: Sequence[ContextEntry],
    baseline_entries: Sequence[ContextEntry],
    discussion_entries: Sequence[ContextEntry],
    summary: ContextEntry | None = None,
    continued: ContextEntry | None = None,
) -> bytes:
    """Render already-selected discussion material, oldest first (AP-D2).

    The topic is not here: it is the user's own request, and agents' text in this
    file could imitate its heading (AP-D4). `turn_size` counts it. The summary,
    when present, is mandatory and stands for everything the run has retired, so it
    is charged before any optional entry. 7e's headroom is computed through this
    same function so the budget cannot drift from the prompt it predicts.
    `continued`, the turn this one goes on with, comes last.
    """

    sections = [b"# Auto discussion material\n\n"]
    sections.extend(
        untrusted_section(f"Conversation: {entry.label}", entry.content)
        for entry in baseline_entries
    )
    sections.extend(
        untrusted_section(f"Preparation: {entry.timeline_label}", entry.content)
        for entry in preparations
    )
    if summary is not None:
        sections.append(untrusted_section(summary.timeline_label, summary.content))
    sections.extend(
        untrusted_section(f"Discussion: {entry.timeline_label}", entry.content)
        for entry in discussion_entries
    )
    if continued is not None:
        sections.append(untrusted_section(f"The turn you continue: {continued.timeline_label}", continued.content))
    return b"\n".join(sections)


def turn_size(topic: bytes, rendered: bytes) -> int:
    """What a turn's limits count: its material file and the topic in its message."""

    return len(topic) + len(rendered)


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

    sections = [b"# Auto material to summarize\n\n", untrusted_section("Topic", topic)]
    if previous_summary is not None:
        sections.append(
            untrusted_section(
                f"Previous summary: {previous_summary.label}",
                previous_summary.content,
            )
        )
    sections.extend(
        untrusted_section(f"Preparation: {entry.label}", entry.content)
        for entry in preparations
    )
    sections.extend(
        untrusted_section(f"Conversation: {entry.label}", entry.content)
        for entry in baseline_entries
    )
    sections.extend(
        untrusted_section(f"Discussion: {entry.label}", entry.content)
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
class NextTurn:
    """What the turn after a compaction carries besides the run's own material."""

    continued: ContinuedTurn | None = None
    reserve: int = 0  # the bytes of its Skills and Guidance


@dataclass(frozen=True)
class CompactionPlan:
    """What one compaction attempt can do, decided before any provider call."""

    outcome: Literal["ready", "skipped_no_headroom", "skipped_overflow", "failed"]
    max_summary: int
    rendered: bytes | None
    dropped_entries: tuple[str, ...]
    warning: str | None


@dataclass(frozen=True)
class _BaselineCandidate:
    session_id: str
    round_n: int
    started_at: str
    contents: bytes


@dataclass(frozen=True)
class AutoContext:
    """Reads a run's material within the limits of `settings`."""

    settings: Settings

    def build_baseline(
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
            [heading, untrusted_section("Context summary", contents)]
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
            sections.append(untrusted_section("Recorded prompt", prompt))
        sections.append(untrusted_section("Completed output", output))
        return b"\n".join(sections)

    def discussion(
        self,
        store: ProjectStore,
        record: AutoRunRecord,
        *,
        reserve: int = 0,
        continued: ContinuedTurn | None = None,
    ) -> bytes:
        limit = self.settings.stateless_history_limit - reserve
        if limit <= 0:
            raise StorageError("code execution context leaves no room for the discussion")
        material = self.material(store, record)
        topic = material.topic
        preparations = material.preparations
        baseline_entries = material.baseline_entries
        discussion_entries = material.discussion_entries
        summary = material.summary
        # The continued turn appears once, last, with its files: whole while it is still an entry
        # (then the newest one), else the end of its output, which the summary only sums up.
        last: ContextEntry | None = None
        if continued is not None:
            turns = record.discussion[record.retired_discussion_count:]
            whole = bool(turns) and (turns[-1].session_id, turns[-1].round_n) == (
                continued.session_id, continued.round_n)
            last = continued.section(whole=whole)
            if whole:
                discussion_entries = discussion_entries[:-1]

        mandatory = render_discussion_context(
            preparations=preparations,
            baseline_entries=[],
            discussion_entries=[],
            summary=summary,
            continued=last,
        )
        if turn_size(topic, mandatory) > limit:
            raise ContextTooLarge(
                "mandatory Auto discussion material exceeds context limit", reserve + turn_size(topic, mandatory))
        pool: list[tuple[str, ContextEntry]] = [
            *(('baseline', entry) for entry in baseline_entries),
            *(('discussion', entry) for entry in discussion_entries),
        ]
        selected: list[tuple[str, ContextEntry]] = []
        newest_discussion = discussion_entries[-1] if discussion_entries and last is None else None
        for kind, entry in reversed(pool):
            if len(selected) >= self.settings.stateless_round_limit:
                continue
            candidate = [entry, *(item[1] for item in reversed(selected))]
            candidate_baseline = [item for item in candidate if item in baseline_entries]
            candidate_discussion = [item for item in candidate if item in discussion_entries]
            rendered = render_discussion_context(
                preparations=preparations,
                baseline_entries=candidate_baseline,
                discussion_entries=candidate_discussion,
                summary=summary,
                continued=last,
            )
            if turn_size(topic, rendered) <= limit:
                selected.append((kind, entry))
            elif entry is newest_discussion:
                raise ContextTooLarge(
                    "newest Auto discussion entry exceeds context limit", reserve + turn_size(topic, rendered))
        selected.reverse()
        return render_discussion_context(
            preparations=preparations,
            baseline_entries=[entry for kind, entry in selected if kind == "baseline"],
            discussion_entries=[
                entry for kind, entry in selected if kind == "discussion"
            ],
            summary=summary,
            continued=last,
        )

    def material(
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
        # When each turn started, for the headings: agents read the material as a timeline.
        started = {
            (session_id, item.n): item.started_at
            for session_id in {turn.session_id for turn in (*record.preparations, *record.discussion)}
            for item in store.load_session(session_id).rounds
        }

        def at(turn: AutoTurn) -> str:
            return started.get((turn.session_id, turn.round_n)) or UNDATED

        preparations = [
            ContextEntry(
                f"participant {turn.position + 1} {turn.session_id}",
                store.load_auto_preparation(
                    record.id,
                    turn.session_id,
                    turn.output_sha256,
                    self.settings.captured_output_limit,
                ),
                digest=turn.output_sha256,
                at=at(turn),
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
                    f"{entry.started_at} {entry.session_id} round {entry.round_n}",
                    contents,
                    digest=entry.sha256,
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
                    f"cycle {turn.cycle} participant {turn.position + 1} {turn.session_id}",
                    contents,
                    digest=turn.output_sha256,
                    at=at(turn),
                    author=turn.session_id,
                )
            )
        return AutoMaterial(
            topic=topic,
            preparations=preparations,
            baseline_entries=baseline_entries,
            discussion_entries=discussion_entries,
            summary=self._summary_entry(store, record),
        )

    def _after_compaction(self, material: AutoMaterial, body: bytes, after: NextTurn) -> int:
        """The size of the turn that follows a compaction which adopted `body`."""

        return after.reserve + turn_size(
            material.topic,
            render_discussion_context(
                preparations=material.preparations,
                baseline_entries=[],
                discussion_entries=[],
                summary=ContextEntry(AUTO_SUMMARY_LABEL, body, at=SAMPLE_TIME),
                continued=after.continued.section(whole=False) if after.continued is not None else None,
            ),
        )

    def _compaction_headroom(self, material: AutoMaterial, after: NextTurn) -> int:
        """The largest summary that still leaves a renderable next prompt.

        ``fixed`` is produced by the same call the next turn will make, with an
        empty body and the real label, so every heading, separator and trailing
        newline is counted exactly once and the arithmetic cannot drift from the
        renderer. The model is that everything pending is summarized and
        retired, so the post-compaction prompt is topic + preparations + one
        summary section, and what `after` adds.
        """

        return min(
            self.settings.effective_auto_compact_output_limit,
            self.settings.stateless_history_limit - self._after_compaction(material, b"", after),
        )

    def post_compaction_fits(self, material: AutoMaterial, body: bytes, after: NextTurn = NextTurn()) -> bool:
        """Whether the real post-compaction prompt fits, rendered not estimated."""

        return self._after_compaction(material, body, after) <= self.settings.stateless_history_limit

    def plan_compaction(self, material: AutoMaterial, after: NextTurn = NextTurn()) -> CompactionPlan:
        """Decide, without calling a provider, whether this compaction can work.

        Both skip outcomes are properties of fixed inputs -- topic, preparations
        and the previous summary, none of which another discussion turn can
        shrink -- so 7b treats them as structural and disables the policy rather
        than re-testing them every cycle. What only the next turn carries (`after`)
        may be gone at the next boundary, so having no room for it is `failed`:
        that one tries again later.
        """

        max_summary = self._compaction_headroom(material, NextTurn())
        minimum = self.settings.effective_auto_compact_min_output
        if max_summary >= minimum:
            left = self._compaction_headroom(material, after)
            if left < minimum:
                return CompactionPlan(
                    outcome="failed",
                    max_summary=left,
                    rendered=None,
                    dropped_entries=(),
                    warning=(
                        "no headroom for an Auto summary beside what the next turn carries "
                        f"(a stopped turn's reply, Skills or Guidance): {max(left, 0)} bytes "
                        f"against a {minimum}-byte minimum"
                    ),
                )
            max_summary = left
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
        # What was said since another agent last spoke: nobody but its author has read it.
        unread: list[ContextEntry] = []
        for entry in reversed(material.discussion_entries):
            if entry.author != material.discussion_entries[-1].author:
                break
            unread.append(entry)
        if unread and after.continued is not None and self.settings.stateless_history_limit < (
            after.reserve + turn_size(
                material.topic,
                render_discussion_context(
                    preparations=material.preparations, baseline_entries=[], discussion_entries=[],
                    summary=material.summary, continued=after.continued.section(whole=True)),
            )
        ):
            # Not even the next turn can carry the stopped reply whole: its author goes on with the end
            # of it. Keeping an earlier one would leave no summary, and end the run.
            unread = []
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
            elif any(entry is item for item in unread):
                return CompactionPlan(
                    outcome="failed",
                    max_summary=max_summary,
                    rendered=None,
                    dropped_entries=(),
                    warning=(
                        f"a reply that no other agent has read yet does not fit the {limit}-byte "
                        "compaction input limit, so nothing was summarized or dropped"
                    ),
                )
            else:
                # The one place content is deliberately discarded. These are the
                # same oldest entries the discussion renderer already drops
                # silently; here the drop is explicit, audited and surfaced.
                dropped.append(entry.audit_label)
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
            at=summary.created_at,
        )
