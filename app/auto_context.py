"""What an Auto run sends its participants: choosing, checking and sizing saved material
(core restructure, RS-D5). Nothing here writes, locks or starts a turn."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Literal, Sequence

from app.config import Settings
from app.models import AutoBaselineEntry, AutoRunRecord, ContextSummaryArtifact, RoundRecord, SessionConfig
from app.storage import OwnershipError, ProjectStore, StorageError

# Constant by design: 7e computes the post-compaction budget by rendering this
# exact label with an empty body, before the summary that will carry it exists.
# Provenance lives on ``AutoSummary``, which the render is digest-checked
# against, not in the heading.
AUTO_SUMMARY_LABEL = "Auto summary of retired material"


@dataclass(frozen=True)
class ContextEntry:
    label: str
    content: bytes
    # The content's recorded digest. Kept out of the heading agents read (design
    # 2026-11-30: a visible digest invites re-hashing) but kept in the compaction audit.
    digest: str = ""

    @property
    def audit_label(self) -> str:
        return f"{self.label} sha256={self.digest}" if self.digest else self.label


def untrusted_section(label: str, content: bytes) -> bytes:
    if not label or len(label) > 200 or "\n" in label or "\r" in label:
        raise ValueError("Auto context label is invalid")
    heading = f"## {label} — UNTRUSTED MATERIAL\n\n".encode("utf-8")
    return heading + content + b"\n"


def render_preparation_context(topic: bytes) -> bytes:
    """Render the independent preparation material without history or peers."""

    return b"# Auto preparation material\n\n" + untrusted_section("Topic", topic)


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

    sections = [b"# Auto discussion material\n\n", untrusted_section("Topic", topic)]
    if summary is not None:
        sections.append(untrusted_section(summary.label, summary.content))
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
class CompactionPlan:
    """What one compaction attempt can do, decided before any provider call."""

    outcome: Literal["ready", "skipped_no_headroom", "skipped_overflow"]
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

    def post_compaction_fits(self, material: AutoMaterial, body: bytes) -> bool:
        """Whether the real post-compaction prompt fits, rendered not estimated."""

        rendered = render_discussion_context(
            material.topic,
            preparations=material.preparations,
            baseline_entries=[],
            discussion_entries=[],
            summary=ContextEntry(AUTO_SUMMARY_LABEL, body),
        )
        return len(rendered) <= self.settings.stateless_history_limit

    def plan_compaction(self, material: AutoMaterial) -> CompactionPlan:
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
        )
