"""Shared server-authored view projections and identifiers."""

from __future__ import annotations

from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path
from typing import Any

from app.agent_defaults import EFFORT_LEVELS
from app.code_execution import code_execution_reason
from app.models import (
    AutoParticipant,
    AutoRunRecord,
    Project,
    RoundRecord,
    SessionConfig,
    TurnUsage,
    total_turn_usage,
)
from app.notes import NOTE_MAX_CHARS, NoteBook, NoteStore, chat_note_store
from app.storage import (
    NotFoundError,
    ProjectStore,
    StorageError,
    TERMINAL_AUTO_STATUSES,
    validate_id,
)
from app.change_report import ChangeReport, dir_highlight, highlight
from app.urls import project_url


def project_card(project: Project, closed: str | None = None) -> dict[str, Any]:
    """`closed`: why the project's files may not be opened now (a restore)."""

    try:
        if closed is not None:
            raise StorageError(closed)
        store = ProjectStore(project)
        has_legacy_sessions = store.has_legacy_session_directories()
        auto_active = store.active_auto_run_id() is not None
    except StorageError as exc:
        return {
            "project": project,
            "available": False,
            "error": str(exc),
            "closed": closed,
            "auto_active": False,
            "has_legacy_sessions": False,
        }
    return {
        "project": project,
        "available": True,
        "error": None,
        "closed": None,
        "auto_active": auto_active,
        "has_legacy_sessions": has_legacy_sessions,
    }


def round_dom_id(session_id: str, round_n: int) -> str:
    """Return the one DOM id used by live and completed round fragments."""
    validate_id(session_id, "session id")
    if round_n < 1:
        raise ValueError("round number must be positive")
    return f"round-{session_id}-{round_n}"


def quota_notice(record: RoundRecord | None) -> str | None:
    """State a quota refusal as a pause, or ``None`` for any other round.

    The stored round stays an error -- a call really did fail, and every status
    query and the startup reconciliation depend on that -- so the pause exists
    only in presentation, branched on the folded category.
    """

    if record is None or record.error_category != "quota":
        return None
    provider = record.agent.title()
    if record.source.type == "auto":
        return (
            f"Auto paused: {provider} quota limit reached."
            " Continue Auto when you are ready."
        )
    if record.source.type == "workflow":
        return f"{provider} quota limit reached: this task is paused. Retry it when you are ready."
    # Nothing was paused on a hand-sent prompt; claiming otherwise would be a
    # fabricated explanation.
    return (
        f"{provider} quota limit reached; this turn did not run."
        " Retry once the quota window resets."
    )


# Every Auto prompt repeats the run's topic (up to 100,000 characters), so a list of rounds
# shows only the ends of a longer one. Focus and the round's file have all of it.
LISTED_PROMPT_LIMIT = 16 * 1024
LISTED_PROMPT_END = 4 * 1024


def _listed_prompt(path: Path, *, whole: bool) -> dict[str, Any]:
    if not path.exists():
        return {"prompt": ""}
    size = path.stat().st_size
    if whole or size <= LISTED_PROMPT_LIMIT:
        return {"prompt": path.read_text(encoding="utf-8")}
    with path.open("rb") as source:
        start = source.read(LISTED_PROMPT_END)
        source.seek(size - LISTED_PROMPT_END)
        end = source.read(LISTED_PROMPT_END)
    return {
        "prompt": start.decode("utf-8", errors="ignore"),
        "prompt_end": end.decode("utf-8", errors="ignore"),
        "prompt_left_out": size - 2 * LISTED_PROMPT_END,
    }


def round_views(
    store: ProjectStore,
    session_id: str,
    *,
    auto_numbers: dict[str, int] | None = None,
    whole_prompt: int | None = None,
) -> list[dict[str, Any]]:
    if auto_numbers is None:
        auto_numbers = store.auto_number_map_for_view()
    config = store.load_session(session_id)
    rounds_dir = store.rounds_dir(session_id)
    views: list[dict[str, Any]] = []
    known = {record.n for record in config.rounds}
    for record in sorted(config.rounds, key=lambda item: item.n):
        prompt = rounds_dir / f"round-{record.n:02d}.prompt.md"
        system = rounds_dir / f"round-{record.n:02d}.system.md"
        output = rounds_dir / f"round-{record.n:02d}.md"
        partial = rounds_dir / f"round-{record.n:02d}.partial.md"
        auto_number = (
            auto_numbers.get(record.auto.auto_id)
            if record.auto is not None
            else None
        )
        views.append(
            {
                "n": record.n,
                "record": record,
                "quota_notice": quota_notice(record),
                **_listed_prompt(prompt, whole=record.auto is None or record.n == whole_prompt),
                # Only Auto rounds have one: the fixed rules that used to be in their prompt.
                "system": system.read_text(encoding="utf-8") if record.auto is not None and system.exists() else "",
                "output": (
                    output.read_text(encoding="utf-8")
                    if output.exists()
                    else partial.read_text(encoding="utf-8")
                    if partial.exists()
                    else ""
                ),
                "orphan": False,
                "changes": change_view(record.changes),
                "commits": commits_view(record.commits),
                "dom_id": round_dom_id(session_id, record.n),
                "auto_number": auto_number,
                "auto_url": (
                    project_url(
                        store.project.name,
                        f"/auto-runs/{auto_number}",
                    )
                    if auto_number is not None
                    else None
                ),
            }
        )
    scan = store.scan_round_files(session_id)
    for number in sorted({item.n for item in scan.orphans} - known):
        prompt = rounds_dir / f"round-{number:02d}.prompt.md"
        output = rounds_dir / f"round-{number:02d}.md"
        partial = rounds_dir / f"round-{number:02d}.partial.md"
        views.append(
            {
                "n": number,
                "record": None,
                "quota_notice": None,
                "prompt": prompt.read_text(encoding="utf-8") if prompt.exists() else "",
                "output": (
                    output.read_text(encoding="utf-8")
                    if output.exists()
                    else partial.read_text(encoding="utf-8")
                    if partial.exists()
                    else ""
                ),
                "orphan": True,
                "dom_id": round_dom_id(session_id, number),
                "auto_number": None,
                "auto_url": None,
            }
        )
    return sorted(views, key=lambda item: item["n"])


def change_view(data: dict[str, Any] | None) -> dict[str, Any] | None:
    """A round's change report for its footer; None when absent, empty or unreadable."""

    if data is None:
        return None
    try:
        report = ChangeReport.from_dict(data)
    except ValueError:
        return None
    if report.empty and not report.truncated:
        return None
    kinds = []
    for name, paths, total in (("created", report.created, report.total_created),
                               ("modified", report.modified, report.total_modified),
                               ("deleted", report.deleted, report.total_deleted)):
        kinds.append({"name": name, "total": total, "more": total - len(paths),
                      "paths": [{"path": path, "highlight": highlight(path), "openable": name != "deleted"}
                                for path in paths]})
    return {
        "kinds": kinds,
        "new_dirs": [{"path": path, "highlight": dir_highlight(path)} for path in report.new_dirs],
        "truncated": report.truncated,
    }


COMMIT_SUBJECT_SHOWN = 72


def commits_view(entries: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """A round's commit requests for its footer (design "Commit requests" step 4):
    "Committed abc1234 · <subject> · N files", or the refusal, in the order run."""

    views = []
    for entry in entries or []:
        name = entry.get("name") if isinstance(entry, dict) else None
        if not isinstance(name, str):
            continue
        refused, sha = entry.get("refused"), entry.get("sha")
        if isinstance(refused, str):
            views.append({"refused": True, "text": f"Commit {name} refused: {refused}", "sha": None})
        elif isinstance(entry.get("unknown"), str):
            views.append({"refused": True, "text": f"Commit {name} not confirmed: {entry['unknown']}", "sha": None})
        elif isinstance(sha, str) and sha:
            subject = str(entry.get("subject") or "")
            if len(subject) > COMMIT_SUBJECT_SHOWN:
                subject = subject[:COMMIT_SUBJECT_SHOWN] + "…"
            files = entry.get("files")
            count = f" · {files} file{'' if files == 1 else 's'}" if isinstance(files, int) else ""
            warning = f" · {entry['warning']}" if isinstance(entry.get("warning"), str) else ""
            views.append({"refused": False, "text": f"Committed {sha[:7]} · {subject}{count}{warning}", "sha": sha})
    return views


def conversation_round_views(
    store: ProjectStore,
    session_id: str,
    *,
    auto_numbers: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Project rounds visible as shared conversation messages."""

    return round_views(store, session_id, auto_numbers=auto_numbers)


def auto_run_usage(store: ProjectStore, auto_id: str) -> TurnUsage:
    """Total what one Auto run cost, across every round it produced.

    Preparation, discussion and failed attempts all bill, so all of them
    count: a total that silently omitted the failures would understate the
    run every time a turn was retried.
    """

    return total_turn_usage(
        record.usage
        for session in store.list_sessions()
        for record in session.rounds
        if record.auto is not None and record.auto.auto_id == auto_id
    )


def effort_levels() -> Mapping[str, list[str]]:
    return EFFORT_LEVELS


def selected_session(
    sessions: list[SessionConfig],
    requested_id: str | None,
) -> SessionConfig | None:
    ordered = sorted(sessions, key=lambda item: (item.name.casefold(), item.id))
    if requested_id is None:
        return ordered[0] if ordered else None
    validate_id(requested_id, "selected agent id")
    selected = next((item for item in sessions if item.id == requested_id), None)
    if selected is None:
        raise NotFoundError("selected agent does not belong to this project")
    return selected


def _truncate_plain_text(value: str, maximum: int = 240) -> str:
    cleaned = value.strip()
    if len(cleaned) <= maximum:
        return cleaned
    return cleaned[: maximum - 1] + "…"


def context_occupancy(config: SessionConfig) -> dict[str, Any] | None:
    """How full this session's provider window was, or ``None`` for unknown.

    Never estimated and never projected: the numerator is the last figure a
    provider reported, and a missing denominator leaves the percentage unknown
    rather than being guessed at.
    """

    observation = config.context_observation
    if observation is None or observation.used_tokens is None:
        return None
    if observation.round_n <= config.context_baseline_round:
        # It describes context that Clear or Compact has since retired.
        return None
    window = observation.context_window
    return {
        "used_tokens": observation.used_tokens,
        "context_window": window,
        "percent": (
            # Exact rather than a float division; counts are at most TOKEN_COUNT_LIMIT.
            round(Fraction(observation.used_tokens * 100, window))
            if window is not None and window > 0
            else None
        ),
        "round_n": observation.round_n,
        "resolved_model": observation.resolved_model,
    }


def agent_views(
    store: ProjectStore,
    sessions: list[SessionConfig],
    selected: SessionConfig | None,
) -> list[dict[str, Any]]:
    views: list[dict[str, Any]] = []
    for session in sorted(sessions, key=lambda item: (item.name.casefold(), item.id)):
        visible_rounds = [
            record
            for record in session.rounds
            if record.auto is None or record.auto.phase != "preparation"
        ]
        latest = max(visible_rounds, key=lambda item: item.n, default=None)
        preview_error: str | None = None
        if latest is None:
            preview = "No rounds yet."
            preview_status = "empty"
        elif latest.status == "running":
            preview = "Running…"
            preview_status = "running"
        else:
            rounds = store.rounds_dir(session.id)
            output = rounds / f"round-{latest.n:02d}.md"
            partial = rounds / f"round-{latest.n:02d}.partial.md"
            source = output if output.is_file() else partial
            text = source.read_text(encoding="utf-8") if source.is_file() else ""
            preview = text or "No output."
            preview = _truncate_plain_text(preview)
            if latest.status == "error":
                preview_error = _truncate_plain_text(latest.error or "Run failed.")
            preview_status = latest.status
        views.append(
            {
                "session": session,
                "selected": selected is not None and session.id == selected.id,
                "preview": preview,
                "preview_error": preview_error,
                "preview_status": preview_status,
                "latest_round": latest.n if latest is not None else None,
                "context_occupancy": context_occupancy(session),
                "replying": chat_reply_running(session),
                # Why a ticked agent's code execution is not in effect, if it is not.
                "code_reason": (
                    code_execution_reason(store, session) if session.code_execution else None
                ),
            }
        )
    return views




def chat_reply_running(session: SessionConfig) -> bool:
    """A chat reply is under way: not an Auto turn and not a compaction (B5)."""

    last = session.rounds[-1] if session.rounds else None
    return (
        session.status == "running"
        and last is not None
        and last.status == "running"
        and last.auto is None
        and last.source.type != "compact"
    )


def project_idle(store: ProjectStore) -> bool:
    """Nothing runs, as stored: no Auto run, no workflow and no agent mid-turn. The note
    edit routes also check the in-memory runners, under the lock."""

    return store.active_auto_run_id() is None and store.active_workflow_run_id() is None and not any(
        session.status == "running" for session in store.list_sessions()
    )


def chat_notes_context(
    store: ProjectStore,
    session: SessionConfig | None,
    *,
    auto_active: bool,
    auto_open: bool,
) -> dict[str, Any]:
    """One agent's notes to its running chat reply, newest first (design B).

    Sending needs a running chat reply; the list stays visible whenever no
    Auto run takes notes, so an idle agent's notes can be read and deleted.
    """

    replying = session is not None and chat_reply_running(session) and not auto_active
    shown = replying or not auto_open
    if session is None:
        return {
            "chat_notes": [],
            "chat_notes_session_id": "",
            "chat_notes_agent": "",
            "chat_notes_revision": 0,
            "chat_notes_replying": False,
            "chat_notes_shown": shown,
            "chat_notes_edit_open": False,
        }
    book = chat_note_store(store, session.id).load()
    return {
        "chat_notes": sorted(book.notes, key=lambda note: note.number, reverse=True),
        "chat_notes_session_id": session.id,
        "chat_notes_agent": session.name,
        "chat_notes_revision": book.revision,
        "chat_notes_replying": replying,
        "chat_notes_shown": shown,
        "chat_notes_edit_open": project_idle(store),
    }


def accepts_notes(record: AutoRunRecord | None) -> bool:
    """Any numbered run takes notes. An ended run's notes wait for Continue
    Auto; one that cannot continue keeps them as undelivered."""

    return record is not None and record.number is not None



def _readable_notes(store: ProjectStore) -> NoteBook | None:
    """None when neither copy can be read: a page must still show the run, and why it paused."""

    try:
        return NoteStore(store.root).load()
    except StorageError:
        return None


def auto_notes_context(store: ProjectStore, record: AutoRunRecord | None) -> dict[str, Any]:
    """The notes box and list for the run the Auto panel shows."""

    book = _readable_notes(store)
    unreadable = book is None
    book = book or NoteBook()
    names: dict[str, str] = {}
    if record is None or record.number is None:
        notes, available = [], set()
    else:
        names = {item.session_id: item.name for item in record.participants}
        available = {item.session_id for item in record.participants}
        notes = sorted(
            (note for note in book.notes if note.auto_run == record.number),
            key=lambda note: note.number,
            reverse=True,
        )
    return {
        "notes": notes,
        "note_counts": {note.id: len(available.intersection(note.delivered_to)) for note in notes},
        "note_marked": {
            note.id: [names.get(session_id, session_id) for session_id in note.marked_by]
            for note in notes
        },
        "note_participants": len(available),
        "must_read_waiting": [
            {
                "id": note.id,
                "missing": [names[item] for item in names if item not in note.delivered_to],
            }
            for note in reversed(notes)
            if note.status == "pending" and note.must_read and not available <= set(note.delivered_to)
        ],
        "notes_revision": book.revision,
        "notes_open": accepts_notes(record) and not unreadable,
        "notes_unreadable": unreadable,
        "notes_auto_id": record.id if record is not None else "",
        # Pending notes of an ended run reach agents only on Continue Auto.
        "notes_waiting": record is not None and record.status in TERMINAL_AUTO_STATUSES,
        "note_max": NOTE_MAX_CHARS,
        "notes_edit_open": project_idle(store),
    }


def undelivered_notes(store: ProjectStore, record: AutoRunRecord | None) -> list[dict[str, Any]]:
    """The run's pending notes and the available participants each still lacks."""

    if record is None or record.number is None:
        return []
    waiting = record.participants
    book = _readable_notes(store)
    if book is None:
        return []  # the run's status says the notes cannot be read
    pending = sorted(
        book.pending(record.number), key=lambda note: note.number
    )
    return [
        {
            "id": note.id,
            "missing": [
                item.name for item in waiting if item.session_id not in note.delivered_to
            ],
        }
        for note in pending
    ]
