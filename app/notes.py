"""Notes the user sends to the agents of an Auto run.

``notes-history.json`` is the source of truth; ``notes.json`` is the view
agents read, regenerated on every write. A note leaves the view once every
available participant has completed a turn whose turn-start view held it.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from typing import TYPE_CHECKING, Any

from app.coding import open_without_symlinks
from app.questions import OutboxError
from app.prompts import BUILT_IN, MARKING, MARKING_TOOL, Prompts
from app.storage import (
    ConflictError,
    NotFoundError,
    StorageError,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_json_recovery_pair,
    load_owned_json_recover,
    utc_now,
)


if TYPE_CHECKING:
    from app.storage import ProjectStore

HISTORY_NAME = "notes-history.json"
VIEW_NAME = "notes.json"
HISTORY_FORMAT = "delibra-notes/1"
VIEW_FORMAT = "delibra-notes-view/1"
NOTE_MAX_CHARS = 20_000
MAX_PENDING_NOTES = 25
NOTE_ID = re.compile(r"N[1-9][0-9]{0,8}")
NOTE_STATUSES = frozenset({"pending", "delivered", "deleted", "undelivered"})
# An agent's read marks live beside its questions outbox, in their own file
# so a bad mark never costs the turn its questions.
MARKS_NAME = "notes-read.json"
MARKS_MAX_BYTES = 4 * 1024
MARKS_MAX_IDS = 100


def _text(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be text")
    return value


def _int(data: dict[str, Any], key: str) -> int:
    value = data.get(key)
    # ``type(...) is not int`` and not ``isinstance``: ``True`` is an ``int``.
    if type(value) is not int:
        raise ValueError(f"{key} must be an integer")
    return value


def _ids(data: dict[str, Any], key: str) -> list[str]:
    value = data.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{key} must be a list of text")
    return list(value)


@dataclass
class Note:
    id: str
    auto_run: int
    # The note's latest change: when it was posted, or last edited.
    posted_at: str
    text: str
    status: str = "pending"
    delivered_to: list[str] = field(default_factory=list)
    marked_by: list[str] = field(default_factory=list)
    closed_at: str | None = None
    # How many edits; only the revision counts them. An edit is allowed
    # while no agent has the note.
    edits: int = 0
    # Agreement does not end the run while an agent has not read this note (AP2).
    must_read: bool = False
    # How many times `must_read` was switched; the revision and `StaleNote` use it.
    switches: int = 0

    @property
    def number(self) -> int:
        return int(self.id[1:])

    def close(self, status: str, at: str) -> None:
        self.status = status
        self.closed_at = at

    @classmethod
    def from_dict(cls, data: Any) -> "Note":
        if not isinstance(data, dict):
            raise ValueError("note must be an object")
        note = cls(
            id=_text(data, "id"),
            auto_run=_int(data, "auto_run"),
            posted_at=_text(data, "posted_at"),
            text=_text(data, "text"),
            status=_text(data, "status"),
            delivered_to=_ids(data, "delivered_to"),
            marked_by=_ids(data, "marked_by"),
            closed_at=None if data.get("closed_at") is None else _text(data, "closed_at"),
            edits=0 if data.get("edits") is None else _int(data, "edits"),
            switches=0 if data.get("switches") is None else _int(data, "switches"),
        )
        must_read = data.get("must_read", False)
        if type(must_read) is not bool:
            raise ValueError("must_read must be true or false")
        note.must_read = must_read
        if not NOTE_ID.fullmatch(note.id):
            raise ValueError("note id is invalid")
        if note.status not in NOTE_STATUSES:
            raise ValueError("note status is invalid")
        if note.edits < 0 or note.switches < 0:
            raise ValueError("note edits and switches must not be negative")
        return note

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "auto_run": self.auto_run,
            "posted_at": self.posted_at,
            "text": self.text,
            "status": self.status,
            "delivered_to": list(self.delivered_to),
            "marked_by": list(self.marked_by),
            "closed_at": self.closed_at,
        }
        # Unedited notes keep the shape they had before edits existed.
        if self.edits:
            data["edits"] = self.edits
        if self.must_read:
            data["must_read"] = True
        if self.switches:
            data["switches"] = self.switches
        return data


@dataclass
class NoteBook:
    next_id: int = 1
    notes: list[Note] = field(default_factory=list)
    # Raised by a restore, so an open page takes the restored list as newer.
    revision_base: int = 0

    def find(self, note_id: str) -> Note:
        for note in self.notes:
            if note.id == note_id:
                return note
        raise NotFoundError(f"note {note_id} not found")

    @property
    def revision(self) -> int:
        """Grows with every change to any note and never shrinks, so two
        renderings of the list can be ordered: ids issued, deliveries, marks,
        edits, must-read switches and closures each add one."""

        return self.revision_base + self.next_id + sum(
            len(note.delivered_to)
            + len(note.marked_by)
            + note.edits
            + note.switches
            + (note.status != "pending")
            for note in self.notes
        )

    def stay_newer_than(self, revision: int) -> None:
        """Notes were taken out or replaced: an open page refuses an older revision."""

        self.revision_base += max(0, revision + 1 - self.revision)

    def pending(self, auto_run: int) -> list[Note]:
        return [
            note
            for note in self.notes
            if note.status == "pending" and note.auto_run == auto_run
        ]

    def unread_must_read(self, auto_run: int, required: Collection[str]) -> list[Note]:
        """The run's must-read notes that some ``required`` agent has not received."""

        return [
            note for note in self.pending(auto_run)
            if note.must_read and not set(required) <= set(note.delivered_to)
        ]

    @classmethod
    def from_dict(cls, data: Any) -> "NoteBook":
        if not isinstance(data, dict) or data.get("format") != HISTORY_FORMAT:
            raise ValueError(f"format is not {HISTORY_FORMAT}")
        notes = data.get("notes")
        if not isinstance(notes, list):
            raise ValueError("notes must be a list")
        book = cls(next_id=_int(data, "next_id"), notes=[Note.from_dict(item) for item in notes],
                   revision_base=_int(data, "revision_base") if "revision_base" in data else 0)
        ids = [note.id for note in book.notes]
        if len(ids) != len(set(ids)) or any(note.number >= book.next_id for note in book.notes):
            raise ValueError("note ids are inconsistent")
        return book

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": HISTORY_FORMAT,
            "next_id": self.next_id,
            "notes": [note.to_dict() for note in self.notes],
            **({"revision_base": self.revision_base} if self.revision_base else {}),
        }


class StaleNote(ConflictError):
    """The page that asked showed an older state of the note."""

    def __init__(self, note_id: str) -> None:
        super().__init__(f"{note_id} was changed on another page. The list is now up to date: check it, then try again")


def note_unread(note: Note) -> bool:
    """Pending and not yet in any agent's hands: the only note the user may edit."""

    return note.status == "pending" and not note.delivered_to and not note.marked_by


def _clean_text(text: str) -> str:
    text = text.strip()
    if not text or len(text) > NOTE_MAX_CHARS or "\x00" in text:
        raise StorageError(f"a note must be 1 to {NOTE_MAX_CHARS} characters")
    return text


@dataclass(frozen=True)
class NoteView:
    data: bytes
    sha256: str
    seen: tuple[str, ...]


@dataclass(frozen=True)
class NoteCredit:
    # Pending notes of the run a turn's marks credited, and marked ids that
    # name no note of the run at all.
    marked: tuple[str, ...] = ()
    unknown: tuple[str, ...] = ()


def parse_marks(data: bytes) -> list[str]:
    """Validate an agent's read marks, rejecting anything outside the schema."""

    if len(data) > MARKS_MAX_BYTES:
        raise OutboxError(f"read marks are larger than {MARKS_MAX_BYTES} bytes")
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise OutboxError("read marks are not valid UTF-8 JSON") from exc
    if not isinstance(payload, dict) or set(payload) != {"read"}:
        raise OutboxError('read marks must be an object whose only key is "read"')
    ids = payload["read"]
    if not isinstance(ids, list) or len(ids) > MARKS_MAX_IDS:
        raise OutboxError(f'"read" must be a list of at most {MARKS_MAX_IDS} note ids')
    if not all(isinstance(item, str) and NOTE_ID.fullmatch(item) for item in ids):
        raise OutboxError('"read" must hold note ids such as "N1"')
    return list(dict.fromkeys(ids))


def render_view(book: NoteBook, auto_run: int) -> NoteView:
    """The agent-facing view: this run's pending notes, oldest first."""

    shown = sorted(book.pending(auto_run), key=lambda note: note.number)
    data = (
        json.dumps(
            {
                "format": VIEW_FORMAT,
                "notes": [
                    {"id": note.id, "posted_at": note.posted_at, "text": note.text}
                    for note in shown
                ],
            },
            ensure_ascii=False,
            indent=1,
        )
        + "\n"
    ).encode("utf-8")
    return NoteView(data, sha256(data).hexdigest(), tuple(note.id for note in shown))


class NoteStore:
    """The project's note files. Every caller that writes holds the project lock."""

    def __init__(self, root: Path, *, view_path: Path | None = None) -> None:
        self.history_path = root / HISTORY_NAME
        self.view_path = view_path if view_path is not None else root / VIEW_NAME
        self._damaged = False  # a copy that is JSON but no history was seen by `load`

    def load(self) -> NoteBook:
        # A copy with an invalid field is as damaged as one that is not JSON: try the other.
        return load_owned_json_recover(
            self.history_path, self.history_path.parent, missing=NoteBook(), validate=self._book)

    def _book(self, data: Any) -> NoteBook:
        try:
            return NoteBook.from_dict(data)
        except (ValueError, StorageError):
            self._damaged = True
            raise

    def refresh_view(self, auto_run: int) -> NoteView:
        view = render_view(self.load(), auto_run)
        atomic_write_bytes(self.view_path, view.data)
        return view

    def _write_history(self, book: NoteBook, *, pair: bool = False) -> None:
        # A damaged copy must not become the backup, as an ordinary save would make it.
        write = atomic_write_json_recovery_pair if pair or self._damaged else atomic_write_json
        write(self.history_path, book.to_dict())
        self._damaged = False

    def _save(self, book: NoteBook, auto_run: int, *, holds: bool = False) -> None:
        # History first: a crash between the writes leaves a stale view,
        # which the next refresh_view rewrites, never a view the history lacks.
        # `holds`: what holds the run changed, and a recovered backup must not undo it.
        self._write_history(book, pair=holds)
        atomic_write_bytes(self.view_path, render_view(book, auto_run).data)

    def add(self, text: str, *, auto_run: int, undelivered: bool = False, must_read: bool = False) -> Note:
        """``undelivered`` keeps a note for a run that can never read it."""

        text = _clean_text(text)
        book = self.load()
        if not undelivered and len(book.pending(auto_run)) >= MAX_PENDING_NOTES:
            raise ConflictError(
                f"Auto {auto_run} already has {MAX_PENDING_NOTES} pending notes"
            )
        note = Note(f"N{book.next_id}", auto_run, utc_now(), text, must_read=must_read)
        if undelivered:
            note.close("undelivered", note.posted_at)
        book.next_id += 1
        book.notes.append(note)
        self._save(book, auto_run, holds=must_read)
        return note

    def set_must_read(self, note_id: str, on: bool, *, edits: int, switches: int) -> Note:
        """Switch a pending note that is still as the page showed it (`edits`, `switches`).
        The same click sent twice changes nothing the second time."""

        book = self.load()
        note = book.find(note_id)
        if note.status != "pending":
            raise ConflictError(f"{note.id} is already {note.status}")
        repeated = note.must_read == on and note.switches == switches + 1
        if note.edits != edits or (note.switches != switches and not repeated):
            raise StaleNote(note.id)
        if note.must_read != on:
            note.must_read = on
            note.switches += 1
            self._save(book, note.auto_run, holds=True)
        return note

    def edit(self, note_id: str, text: str) -> Note:
        """Replace an unread pending note's text; no agent saw the old one."""

        text = _clean_text(text)
        book = self.load()
        note = book.find(note_id)
        if note.status != "pending":
            raise ConflictError(f"{note.id} is already {note.status}")
        if not note_unread(note):
            raise ConflictError(f"{note.id} has already reached an agent")
        note.text = text
        note.posted_at = utc_now()
        note.edits += 1
        self._save(book, note.auto_run)
        return note

    def delete(self, note_id: str, *, edits: int | None = None, switches: int | None = None) -> Note:
        """`edits` and `switches`: the state the page showed, checked when given."""

        book = self.load()
        note = book.find(note_id)
        if note.status != "pending":
            raise ConflictError(f"{note.id} is already {note.status}")
        if edits not in (None, note.edits) or switches not in (None, note.switches):
            raise StaleNote(note.id)
        note.close("deleted", utc_now())
        self._save(book, note.auto_run, holds=note.must_read)
        return note

    def clear(self) -> int:
        """Delete every note; ids are never reused (turn records cite them)."""

        book = self.load()
        count, before = len(book.notes), book.revision
        if count:
            book.notes = []
            book.stay_newer_than(before)
        # Replace the backup too, or recovery could resurrect the notes.
        atomic_write_json_recovery_pair(self.history_path, book.to_dict())
        atomic_write_bytes(self.view_path, render_view(book, 0).data)
        return count

    def drop_runs(self, numbers: set[int], next_run: int, book: NoteBook | None = None) -> None:
        if book is None:
            book = self.load()
        kept, before = [item for item in book.notes if item.auto_run not in numbers], book.revision
        if len(kept) != len(book.notes):
            book.notes = kept
            book.stay_newer_than(before)
        atomic_write_json_recovery_pair(self.history_path, book.to_dict())
        atomic_write_bytes(self.view_path, render_view(book, next_run).data)

    def record_delivery(
        self,
        auto_run: int,
        session_id: str | None,
        seen: Collection[str],
        required: Collection[str],
        *,
        marked: Collection[str] = (),
    ) -> NoteCredit:
        """Credit a completed turn with the notes its turn-start view held or
        it marked read, then retire every note all ``required`` participants
        have received. ``session_id`` None only re-checks retirement."""

        book = self.load()
        closed_at = utc_now()
        run_ids = {note.id for note in book.notes if note.auto_run == auto_run}
        credited: list[str] = []
        for note in book.pending(auto_run):
            if session_id is not None:
                if note.id in marked:
                    credited.append(note.id)
                    if session_id not in note.marked_by:
                        note.marked_by.append(session_id)
                if (note.id in seen or note.id in marked) and session_id not in note.delivered_to:
                    note.delivered_to.append(session_id)
            if required and set(required) <= set(note.delivered_to):
                note.close("delivered", closed_at)
        self._save(book, auto_run)
        return NoteCredit(
            tuple(credited),
            tuple(item for item in marked if item not in run_ids),
        )

    def mark_read(self, auto_run: int, session_id: str, ids: Collection[str]) -> tuple[list[str], bool]:
        """Record that an agent read these pending notes; returns the ids that are pending, and
        whether any mark is new (an earlier turn that failed may have made them already).

        Not a delivery: the note stays in the view until the turn completes (step 3, N3)."""

        book = self.load()
        found = [note for note in book.pending(auto_run) if note.id in ids]
        new = [note for note in found if session_id not in note.marked_by]
        for note in new:
            note.marked_by.append(session_id)
        if new:  # the view holds no marks, so only the history changes
            self._write_history(book)
        return [note.id for note in found], bool(new)

    def abandon_before(self, auto_run: int) -> None:
        """A new run starts: earlier runs' pending notes never reach it."""

        book = self.load()
        closed_at = utc_now()
        for note in book.notes:
            if note.status == "pending" and note.auto_run < auto_run:
                note.close("undelivered", closed_at)
        self._save(book, auto_run)


def notes_prompt(
    view_path: Path,
    *,
    live: bool,
    marks_path: Path | None,
    sent: str = "during this run",
    overrides: str = "the topic",
    prompts: Prompts = BUILT_IN,
    tool: bool = False,
) -> str:
    """Name the notes view; promise mid-turn notes only when the file is live,
    and ask for read marks only when the turn has somewhere to write them."""

    reading = " " + prompts.render("notes_reading_live" if live else "notes_reading_copy")
    marking = (
        MARKING_TOOL if tool
        else MARKING.format(marks=marks_path.as_posix()) if marks_path is not None else ""
    )
    return " " + prompts.render(
        "notes", sent=sent, view_path=view_path.as_posix(), reading=reading, marking=marking,
        overrides=overrides,
    )


# Notes to a running chat reply (design 2026-11-02): one agent's own history,
# with the view and read marks in its workspace, which a chat turn can read
# and write. Every chat note carries this run number.
CHAT_NOTES_RUN = 0
CHAT_VIEW_NAME = "delibra-notes.json"
CHAT_MARKS_NAME = "delibra-notes-read.json"
CHAT_INTENT_NAME = "notes-credit.json"


def _read_marks(path: Path) -> bytes | None:
    """The agent's marks, opened without following a symlink anywhere."""

    try:
        descriptor = open_without_symlinks(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OutboxError(f"read marks are unavailable: {exc}") from exc
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OutboxError("read marks are not a regular file")
        return handle.read(MARKS_MAX_BYTES + 1)


class ChatNoteStore:
    """One agent's notes to its running chat reply. Writers hold that session's lock.

    A completed reply is credited in two steps around saving its round: the
    credit intent is written first (beside the history, where the agent cannot
    write), applied once the round is saved, and reconciled at the next turn
    start if the process stopped in between (Codex follow-up, 2026-11-02).
    """

    def __init__(self, session_dir: Path, workspace: Path) -> None:
        self._store = NoteStore(session_dir, view_path=workspace / CHAT_VIEW_NAME)
        self.view_path = workspace / CHAT_VIEW_NAME
        self.marks_path = workspace / CHAT_MARKS_NAME
        self.intent_path = session_dir / CHAT_INTENT_NAME

    def load(self) -> NoteBook:
        return self._store.load()

    def add(self, text: str, *, name: str) -> Note:
        if len(self.load().pending(CHAT_NOTES_RUN)) >= MAX_PENDING_NOTES:
            raise ConflictError(f"{name} already has {MAX_PENDING_NOTES} pending notes")
        return self._store.add(text, auto_run=CHAT_NOTES_RUN)

    def edit(self, note_id: str, text: str) -> Note:
        return self._store.edit(note_id, text)

    def delete(self, note_id: str) -> Note:
        return self._store.delete(note_id)

    @property
    def store(self) -> NoteStore:
        return self._store

    def clear(self) -> int:
        self.intent_path.unlink(missing_ok=True)
        return self._store.clear()

    def turn_start(
        self, session_id: str, round_status: Callable[[int], str | None]
    ) -> NoteView:
        """The view a chat turn starts with, after settling an earlier reply's
        credit; stale marks from an earlier turn go."""

        self.reconcile(session_id, round_status)
        self.marks_path.unlink(missing_ok=True)
        return self._store.refresh_view(CHAT_NOTES_RUN)

    def read_credit(self) -> tuple[list[str], list[str]]:
        """The ids the reply marked read, and the warnings they earn. Reads only."""

        warnings: list[str] = []
        marked: list[str] = []
        try:
            data = _read_marks(self.marks_path)
            if data is not None:
                marked = parse_marks(data)
        except OutboxError as exc:
            warnings.append(f"Note read marks ignored: {exc}")
        known = {note.id for note in self.load().notes}
        unknown = [item for item in marked if item not in known]
        if unknown:
            warnings.append(f"Note read marks name unknown notes: {', '.join(unknown)}")
        return marked, warnings

    def apply_credit(
        self, session_id: str, seen: Collection[str], marked: Collection[str]
    ) -> None:
        """Credit a reply whose completion is already saved."""

        self._store.record_delivery(
            CHAT_NOTES_RUN, session_id, seen, [session_id], marked=marked
        )
        self.marks_path.unlink(missing_ok=True)

    def record_intent(
        self, round_n: int, seen: Collection[str], marked: Collection[str]
    ) -> None:
        """Before the reply's completion is saved: what to credit if it is."""

        atomic_write_json(
            self.intent_path,
            {"round": round_n, "seen": list(seen), "marked": list(marked)},
        )

    def apply_intent(self, session_id: str) -> None:
        """Credit the saved intent and remove it."""

        intent = self._load_intent()
        if intent is not None:
            self.apply_credit(session_id, intent["seen"], intent["marked"])
        self.intent_path.unlink(missing_ok=True)

    def reconcile(
        self, session_id: str, round_status: Callable[[int], str | None]
    ) -> None:
        """Credit an intent whose round was saved complete; drop any other."""

        intent = self._load_intent()
        if intent is not None and round_status(intent["round"]) == "complete":
            self.apply_credit(session_id, intent["seen"], intent["marked"])
        self.intent_path.unlink(missing_ok=True)

    def _load_intent(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.intent_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return None  # an unreadable intent credits nothing rather than guess
        if (
            not isinstance(data, dict)
            or type(data.get("round")) is not int
            or not isinstance(data.get("seen"), list)
            or not isinstance(data.get("marked"), list)
            or not all(isinstance(item, str) for item in data["seen"] + data["marked"])
        ):
            return None
        return data


def chat_note_store(store: "ProjectStore", session_id: str) -> ChatNoteStore:
    return ChatNoteStore(store.session_dir(session_id), store.workspace_dir(session_id))
