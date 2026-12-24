"""A workflow run's record, its rules and its files (R1, R4 to R7).

`.delibra/workflow-runs/index.json` keeps the next number; `run-<n>/run.json` is one run and
`run-<n>/contexts/` holds the exact material each turn received. Everything here is synchronous:
callers on the event loop change a record and save it without awaiting in between.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from copy import copy
from dataclasses import asdict, dataclass, field, fields
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Any, Literal
from uuid import uuid4

from app.auto_agreement import agreed
from app.storage import (
    ConflictError, NotFoundError, ProjectStore, StorageError, _remove_owned_entry, atomic_write_bytes,
    atomic_write_json, atomic_write_json_recovery_pair, ensure_owned_directory, load_owned_json_recover, utc_now,
    validate_id,
)
from app.workflows import PlannedTask, Workflow, WorkflowError, plan, used_roles

FORMAT = "delibra-workflow-run/1"
INDEX_FORMAT = "delibra-workflow-runs/1"
FOLDER = "workflow-runs"
RUN_FOLDER = re.compile(r"run-([1-9][0-9]{0,8})")
RUN_STATUSES = ("running", "pausing", "paused", "done", "stopped")
# running: turns are due. chat: the user writes or finishes. approval: the result waits for the
# user. paused: something needs the user (the reason says what).
TASK_STATUSES = ("pending", "running", "chat", "approval", "paused", "done")
PHASES = ("preparation", "discussion", "single", "chat", "follow_up")
TOPIC_MAX = 100_000
TEXT_MAX = 20_000
MAX_NOTES = 500
MAX_TOTAL_CYCLES = 200
RESTORED = "Restored from an archive; start a new run to go on"


def _checked(record: Any) -> Any:
    """A record read from a file, refused when a value has another type than its field."""

    kinds = {"str": str, "int": int, "bool": bool}
    for item in fields(record):
        value, (kind, _, optional) = getattr(record, item.name), item.type.partition(" | ")
        if value is None and optional:
            continue
        if kind == "dict[str, str]":
            wrong = type(value) is not dict or any(type(entry) is not str for entry in value.values())
        else:
            wrong = kind in kinds and type(value) is not kinds[kind]
        if wrong:
            raise TypeError(f"{item.name} is invalid")
    return record


@dataclass
class TurnRef:
    session_id: str
    round_n: int
    role: str
    phase: str
    status: str  # running | complete | error | cancelled
    cycle: int | None = None
    verdict: str | None = None
    # A direct follow-up's question, for later turns' context.
    question: str | None = None


@dataclass
class Decision:
    action: str  # approve | stop
    choice: str
    reason: str
    constraints: str
    decided_at: str
    # The turns that held the comparison when the user decided: [session id, round].
    turns: list[list[Any]] = field(default_factory=list)


@dataclass
class TaskRun:
    id: str
    max_cycles: int
    status: str = "pending"
    reason: str | None = None
    # How it stopped, for the page's buttons: limit | stopped | failed | quota | interrupted | blocked.
    pause: str | None = None
    sessions: dict[str, str] = field(default_factory=dict)
    cycle: int = 1
    position: int = 0
    turns: list[TurnRef] = field(default_factory=list)
    # The latest agreement: converged | limit, or None while discussing.
    outcome: str | None = None
    decisions: list[Decision] = field(default_factory=list)
    approved_at: str | None = None
    # Why the last message to the agent got no answer; the task itself is unchanged.
    message_error: str | None = None
    # That message, kept from sending it until its reply is complete: nothing typed is lost.
    unsent: str | None = None
    unsent_role: str | None = None

    def completed(self, phase: str) -> list[TurnRef]:
        return [item for item in self.turns if item.phase == phase and item.status == "complete"]

    def active(self) -> list[TurnRef]:
        return [item for item in self.turns if item.status == "running"]


@dataclass
class BoundAgent:
    """The project agent a role uses, as it was when the run started."""

    session_id: str
    name: str
    agent: str
    model: str
    effort: str
    # What the run was started with: whoever edits the agent later does not steer the run (R7).
    role_instructions: str = ""


@dataclass
class WorkflowNote:
    id: int
    task_id: str
    text: str
    created_at: str


@dataclass
class WorkflowRun:
    id: str
    number: int
    project_id: str
    workflow: Workflow
    topic: str
    agents: dict[str, BoundAgent]
    tasks: dict[str, TaskRun]
    created_at: str
    status: str = "running"
    reason: str | None = None
    # Stages and sub-stages the user approved: item id -> time.
    approvals: dict[str, str] = field(default_factory=dict)
    notes: list[WorkflowNote] = field(default_factory=list)
    # Who started or last resumed it: False rechecks the LAN opt-in before every turn (C4).
    local: bool = True
    finished_at: str | None = None

    def parts(self) -> list[Any]:
        """The run and every record in it that changes in place."""

        return [self, *self.tasks.values()]

    def task(self, task_id: str) -> TaskRun:
        found = self.tasks.get(task_id)
        if found is None:
            raise NotFoundError("task not found")
        return found

    def planned(self, task_id: str) -> PlannedTask:
        found = next((item for item in plan(self.workflow) if item.task.id == task_id), None)
        if found is None:
            raise NotFoundError("task not found")
        return found

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["workflow"] = self.workflow.to_dict()
        return {"format": FORMAT, **data}

    @classmethod
    def from_dict(cls, data: Any) -> "WorkflowRun":
        try:
            if data.pop("format") != FORMAT:
                raise StorageError("This workflow run was saved in a format this version cannot read")
            json.dumps(data, ensure_ascii=False).encode()  # a lone surrogate: no page can hold it
            data["workflow"] = Workflow.from_dict(data["workflow"])
            data["agents"] = {role: _checked(BoundAgent(**item)) for role, item in data["agents"].items()}
            data["notes"] = [_checked(WorkflowNote(**item)) for item in data["notes"]]
            tasks = {}
            for key, item in data["tasks"].items():
                item["turns"] = [_checked(TurnRef(**turn)) for turn in item["turns"]]
                item["decisions"] = [_checked(Decision(**entry)) for entry in item["decisions"]]
                tasks[key] = _checked(TaskRun(**item))
            data["tasks"] = tasks
            run = _checked(cls(**data))
            validate_id(run.id, "workflow run id")
        except (WorkflowError, KeyError, TypeError, AttributeError, UnicodeEncodeError) as exc:
            raise StorageError(f"This workflow run cannot be read: {exc}") from exc
        if run.status not in RUN_STATUSES or any(item.status not in TASK_STATUSES for item in run.tasks.values()):
            raise StorageError("This workflow run cannot be read: unknown status")
        if set(run.tasks) != {item.task.id for item in plan(run.workflow)}:
            raise StorageError("This workflow run cannot be read: its tasks do not match its plan")
        if any(key != item.id for key, item in run.tasks.items()):
            raise StorageError("This workflow run cannot be read: a task has another id")
        if not set(used_roles(run.workflow)) <= set(run.agents):
            raise StorageError("This workflow run cannot be read: a role has no agent")
        return run


# --- Rules -----------------------------------------------------------------------------------


def _containers(run: WorkflowRun):
    """Each sub-stage, then its stage, with the tasks inside, in plan order."""

    planned = plan(run.workflow)
    for stage in run.workflow.stages:
        inside = [item for item in planned if item.stage.id == stage.id]
        for substage in dict.fromkeys(item.substage for item in inside if item.substage is not None):
            yield substage, [item for item in inside if item.substage is substage]
        yield stage, inside


def waiting_approvals(run: WorkflowRun) -> list[str]:
    """Stages and sub-stages whose tasks are all done and which wait for the user."""

    return [item.id for item, inside in _containers(run)
            if item.approval and item.id not in run.approvals
            and all(run.tasks[entry.task.id].status == "done" for entry in inside)]


def ready_tasks(run: WorkflowRun) -> list[PlannedTask]:
    """Pending tasks whose every earlier task is done and approved."""

    planned = plan(run.workflow)
    open_groups = {item.group for item in planned if run.tasks[item.task.id].status != "done"}
    for waiting in waiting_approvals(run):
        inside = next(entries for item, entries in _containers(run) if item.id == waiting)
        open_groups.add(max(entry.group for entry in inside))
    first = min(open_groups, default=None)
    return [item for item in planned if item.group == first and run.tasks[item.task.id].status == "pending"]


def is_finished(run: WorkflowRun) -> bool:
    return all(item.status == "done" for item in run.tasks.values()) and not waiting_approvals(run)


def upstream(run: WorkflowRun, task_id: str) -> list[PlannedTask]:
    """The tasks whose results this one receives: every earlier group (its declared inputs)."""

    group = run.planned(task_id).group
    return [item for item in plan(run.workflow) if item.group < group]


def missing_preparations(run: WorkflowRun, task_id: str) -> list[str]:
    item, task = run.planned(task_id), run.task(task_id)
    if not item.task.prepare:
        return []
    ready = {turn.role for turn in task.completed("preparation")}
    return [role for role in item.roles if role not in ready]


def cycle_verdicts(task: TaskRun) -> list[str]:
    return [turn.verdict or "continue" for turn in task.completed("discussion") if turn.cycle == task.cycle]


def discussion_outcome(
    policy: str, threshold: int | None, *, cycle: int, max_cycles: int, participants: int, verdicts: Sequence[str],
) -> Literal["next", "converged", "limit"]:
    """After a completed turn. `verdicts` are this cycle's, in speaking order, one per agent."""

    complete = len(verdicts) >= participants
    if agreed(policy, threshold, participants=participants, votes=verdicts.count("agree"), complete=complete,
              first_cycle=cycle == 1, latest_agrees=verdicts[-1] == "agree"):
        return "converged"
    return "limit" if complete and cycle >= max_cycles else "next"


def result_turns(run: WorkflowRun, task_id: str) -> list[TurnRef]:
    """What a finished task passes on: each participant's last discussion reply, so a
    disagreement is never dropped; or the single agent's or chat's last reply."""

    item, task = run.planned(task_id), run.task(task_id)
    if item.task.mode != "debate":
        return task.completed("single" if item.task.mode == "single" else "chat")[-1:]
    last = {turn.role: turn for turn in task.completed("discussion")}
    return [last[role] for role in item.roles if role in last]


# --- Files -----------------------------------------------------------------------------------


class WorkflowRunStore:
    def __init__(self, store: ProjectStore) -> None:
        self.store = store
        self.root = store.root / FOLDER

    def _next_number(self) -> int:
        """Never reuses a number, also after Clear and reset, which keeps the index."""

        saved = 1
        if (self.root / "index.json").exists() or (self.root / "index.json.bak").exists():
            data = load_owned_json_recover(self.root / "index.json", self.store.root)
            if not isinstance(data, dict) or type(data.get("next_number")) is not int or data["next_number"] < 1:
                raise StorageError("the workflow run index is invalid")
            saved = data["next_number"]
        return max([saved, *(number + 1 for number in self._numbers())])

    def _numbers(self) -> list[int]:
        if not self.root.is_dir():
            return []
        return sorted(int(match.group(1)) for child in self.root.iterdir()
                      if (match := RUN_FOLDER.fullmatch(child.name)))

    def _dir(self, number: int) -> Path:
        return self.root / f"run-{number}"

    def create(self, run_id: str, workflow: Workflow, topic: str, agents: dict[str, BoundAgent],
               *, local: bool) -> WorkflowRun:
        ensure_owned_directory(self.root, self.store.root)
        number = self._next_number()
        atomic_write_json(self.root / "index.json", {"format": INDEX_FORMAT, "next_number": number + 1})
        run = WorkflowRun(
            id=validate_id(run_id, "workflow run id"), number=number, project_id=self.store.project.id,
            workflow=workflow, topic=topic, agents=agents,
            tasks={item.task.id: TaskRun(item.task.id, item.task.max_cycles) for item in plan(workflow)},
            created_at=utc_now(), local=local,
        )
        ensure_owned_directory(self._dir(number), self.store.root)
        try:
            ensure_owned_directory(self.contexts(run), self.store.root)
            self.save(run)
        except BaseException:
            # A run without its record is unreadable: it would spoil the next archive.
            with suppress(OSError, StorageError):
                _remove_owned_entry(self._dir(number))
            raise
        return run

    def save(self, run: WorkflowRun) -> None:
        atomic_write_json(self._dir(run.number) / "run.json", run.to_dict())

    def load(self, number: int) -> WorkflowRun:
        path = self._dir(number) / "run.json"
        if not path.is_file() and not path.with_name("run.json.bak").is_file():
            raise NotFoundError("workflow run not found")
        run = WorkflowRun.from_dict(load_owned_json_recover(path, self.store.root))
        if run.number != number or run.project_id != self.store.project.id:
            raise StorageError("This workflow run does not match its folder")
        return run

    def by_id(self, run_id: str) -> WorkflowRun:
        found = next((run for run in self.list()[0] if run.id == run_id), None)
        if found is None:
            raise NotFoundError("workflow run not found")
        return found

    def list(self) -> tuple[list[WorkflowRun], list[int]]:
        """Runs, newest first, and the numbers of runs that cannot be read."""

        runs, broken = [], []
        for number in reversed(self._numbers()):
            try:
                runs.append(self.load(number))
            except StorageError:
                broken.append(number)
        return runs, broken

    def contexts(self, run: WorkflowRun) -> Path:
        return self._dir(run.number) / "contexts"

    def write_context(self, run: WorkflowRun, contents: bytes) -> tuple[Path, str]:
        digest = sha256(contents).hexdigest()
        path = self.contexts(run) / f"{digest}.md"
        if not path.exists():
            atomic_write_bytes(path, contents)
        return path, digest

    def reply(self, turn: TurnRef) -> str:
        path = self.reply_path(turn)
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise StorageError(f"A saved reply cannot be read: {path.name}") from exc

    def reply_path(self, turn: TurnRef) -> Path:
        try:
            folder = self.store.rounds_dir(turn.session_id)
        except NotFoundError:
            # A store remembers the session folders it found first; this one is newer. A new
            # object, not a cleared cache: another thread may be reading through the old one.
            self.store = ProjectStore(self.store.project)
            folder = self.store.rounds_dir(turn.session_id)
        return folder / f"round-{turn.round_n:02d}.md"

    def clear(self) -> None:
        """Remove every run (Clear and reset); the index keeps the next number."""

        if not self.root.is_dir():
            return
        number = self._next_number()
        for child in list(self.root.iterdir()):
            if child.name in {"index.json", "index.json.bak"}:
                continue
            if RUN_FOLDER.fullmatch(child.name):
                # Stopped halfway, a run without its record would spoil the next archive.
                child = child.rename(self.root / f".removed-{uuid4().hex}")
            _remove_owned_entry(child)
        atomic_write_json_recovery_pair(
            self.root / "index.json", {"format": INDEX_FORMAT, "next_number": number})


def settle_restored(staged: ProjectStore, live: ProjectStore) -> None:
    """Runs from an archive come back as ended history. Their agents' copies hold the access of
    their own time, so going on would bring that back unseen. Numbers continue from both."""

    files, current = WorkflowRunStore(staged), WorkflowRunStore(live)
    runs, broken = files.list()
    if broken:
        raise StorageError("The archive holds a workflow run Delibra cannot read")
    for run in runs:
        for task in run.tasks.values():
            for turn in task.active():
                turn.status = "error"
        if run.status not in ("done", "stopped"):
            run.status, run.reason, run.finished_at = "stopped", RESTORED, utc_now()
        # Its recovery copy too: an older state there could go on.
        atomic_write_json_recovery_pair(files._dir(run.number) / "run.json", run.to_dict())
    agents = {run.id: {item.session_id for item in run.agents.values()} for run in runs}
    for session in staged.list_workflow_sessions():
        assert session.workflow is not None
        if session.workflow.run_id not in agents:
            # Left by a clear that stopped halfway. No page shows it; the archive keeps it.
            _remove_owned_entry(staged.session_dir(session.id))
            continue
        if session.workflow.source_id not in agents[session.workflow.run_id]:
            raise StorageError("The archive holds a workflow agent copied from another agent than its run's")
        session.cli_session_id = session.cli_session_channel = None
        session.status = "idle"
        # It never runs again, so it needs no access. The archive's lists are not even checked here,
        # and one that cannot be read would stop the user from removing the agent's own grants.
        session.code_execution = session.create_missing_writable_roots = False
        session.code_grants, session.code_hosts, session.writable_roots = [], [], []
        staged.save_session(session, replace_recovery=True, grants=True)
    if files.root.is_dir() or current.root.is_dir():
        ensure_owned_directory(files.root, staged.root)
        atomic_write_json_recovery_pair(files.root / "index.json", {
            "format": INDEX_FORMAT, "next_number": max(files._next_number(), current._next_number())})


def paused_runs(store: ProjectStore) -> list[int]:
    """Runs a Clear-and-reset would remove although they could still go on (C5). The project is idle
    then, so one still saved as running only could not save its end."""

    return [run.number for run in WorkflowRunStore(store).list()[0] if run.status not in ("done", "stopped")]


def open_for_input(run: WorkflowRun) -> None:
    if run.status in ("done", "stopped"):
        raise ConflictError("This workflow run has ended")


@contextmanager
def unchanged_on_failure(run: WorkflowRun) -> Iterator[None]:
    """Put the record back as it was when the change, or saving it, fails. Nothing may be awaited
    inside. The records themselves go back, not copies, since running tasks hold them."""

    def fields(record: Any) -> dict[str, Any]:
        return {name: copy(value) if isinstance(value, (list, dict)) else value for name, value in vars(record).items()}

    kept = [(record, fields(record)) for record in run.parts()]
    try:
        yield
    except BaseException:
        for record, before in kept:
            vars(record).clear()
            vars(record).update(before)
        raise


def interrupted(run: WorkflowRun, reason: str) -> bool:
    """Settle a run that was saved as running although nothing works on it any more. True: it was."""

    touched = run.status in ("running", "pausing")
    if touched:
        run.status, run.reason = "paused", reason
    for task in run.tasks.values():
        for turn in task.active():
            turn.status, touched = "error", True
            if task.status == "running":
                task.status, task.reason, task.pause = "paused", reason, "interrupted"
            else:
                task.message_error = f"{reason}. Send your message again"
        if task.unsent is not None and task.message_error is None:  # it still waited for a free turn
            task.message_error, touched = f"{reason}. Send your message again", True
    return touched
