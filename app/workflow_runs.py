"""A workflow run's record, its rules and its files (R1, R4 to R7).

`.delibra/workflow-runs/index.json` keeps the next number; `run-<n>/run.json` is one run and
`run-<n>/contexts/` holds the exact material each turn received. Everything here is synchronous:
callers on the event loop change a record and save it without awaiting in between.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager, suppress
from copy import copy
from dataclasses import asdict, dataclass, field, fields, replace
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
from app.workflow_forms import FormError, changed_workflow, clean_change, clean_decision, clean_items, digest
from app.workflows import (
    Expansion, Instance, ItemList, OpenRepeat, SubStage, Task, Workflow, WorkflowError, WorkItem,
    expand, fed_repeat, list_key, repeated_items, used_roles,
)

FORMAT = "delibra-workflow-run/1"
INDEX_FORMAT = "delibra-workflow-runs/1"
FOLDER = "workflow-runs"
RUN_FOLDER = re.compile(r"run-([1-9][0-9]{0,8})")
RUN_STATUSES = ("running", "pausing", "paused", "done", "stopped")
# running: turns are due. chat: the user writes or finishes. approval: the result waits for the
# user. paused: something needs the user (the reason says what).
TASK_STATUSES = ("pending", "running", "chat", "approval", "paused", "done")
PHASES = ("preparation", "discussion", "form", "single", "chat", "follow_up")
TOPIC_MAX = 100_000
TEXT_MAX = 20_000
MAX_NOTES = 500
MAX_TOTAL_CYCLES = 200
RESTORED = "Restored from an archive; start a new run to go on"


def _fits(value: Any, kind: str) -> bool:
    """Whether a value read from a file has the type its field names. Records are checked by themselves."""

    if kind.endswith(" | None"):
        return value is None or _fits(value, kind.removesuffix(" | None"))
    if kind in ("str", "int", "bool"):
        return type(value).__name__ == kind
    if kind.startswith("dict[str, "):
        return type(value) is dict and all(
            type(key) is str and _fits(entry, kind[10:-1]) for key, entry in value.items())
    if kind.startswith("list["):
        return type(value) is list and all(_fits(entry, kind[5:-1]) for entry in value)
    if kind.startswith("tuple["):
        return type(value) is tuple and all(_fits(entry, kind[6:-1].removesuffix(", ...")) for entry in value)
    return True


def _checked(record: Any) -> Any:
    """A record read from a file, refused when a value has another type than its field."""

    for item in fields(record):
        if not _fits(getattr(record, item.name), item.type):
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
    # The version of each form this turn was shown: seeing one and not changing it agrees to it (R2).
    shown: dict[str, int] = field(default_factory=dict)
    # What went wrong with its questions and forms.
    warnings: list[str] = field(default_factory=list)
    # Forms it tried to submit or change, but which were refused, with the reason: it wanted
    # another text, so it agrees to nothing (R2). Also kept for a turn that failed.
    refused: dict[str, str] = field(default_factory=dict)
    # Forms it got through by the CLI's own report, also the same text again: this ends a refusal.
    accepted: list[str] = field(default_factory=list)
    # Forms it sent that the CLI's own report does not match (C8). Kept here because the same text
    # again makes no new version.
    unconfirmed: list[str] = field(default_factory=list)
    # It asked something blocking and got the answer before it ended, so it did not end the task.
    answered: bool = False


@dataclass
class FormVersion:
    """What one completed turn submitted. Versions are never changed or removed."""

    n: int
    kind: str  # decision | items
    role: str
    session_id: str
    round_n: int
    phase: str
    content: dict[str, Any]
    at: str
    # False: the CLI's own report does not match what Delibra received, so the user must look (C8).
    confirmed: bool = True


@dataclass
class Decision:
    action: str  # approve | other | stop
    choice: str
    reason: str
    constraints: str
    decided_at: str
    # The turns that held the comparison when the user decided: [session id, round].
    turns: list[list[Any]] = field(default_factory=list)
    # The record as the user saved it, and the agents' version it started from, kept apart (D13).
    record: dict[str, Any] | None = None
    from_version: int | None = None
    # Whether the agents had agreed and settled that version.
    agreed: bool = False


@dataclass
class TaskRun:
    id: str
    max_cycles: int
    status: str = "pending"
    reason: str | None = None
    # How it stopped, for the page's buttons: limit | form | question | stopped | failed | quota |
    # interrupted | blocked.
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
    forms: list[FormVersion] = field(default_factory=list)
    # Form turns since the last agreement, at most workflows.MAX_FORM_TURNS.
    form_turns: int = 0
    # Blocking questions of the last turn that still have no answer.
    blocked_by: list[str] = field(default_factory=list)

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
class Proposal:
    """A change to the plan that an agent proposed. Only the user can approve it (D1, C14)."""

    id: int
    task_id: str
    role: str
    session_id: str
    round_n: int
    revision: int
    reason: str
    changes: list[dict[str, Any]]
    # The new tasks' ids, fixed now so that what the user sees is what is approved.
    new_ids: list[str]
    at: str
    status: str = "pending"  # pending | approved | rejected | outdated
    decided_at: str | None = None


# Saved forms pass the rules of new ones, so that no page or prompt meets another shape.


def _saved_form(data: dict[str, Any]) -> FormVersion:
    form = _checked(FormVersion(**data))
    if form.kind not in ("decision", "items"):
        raise TypeError("a form's kind is invalid")
    form.content = clean_decision(form.content) if form.kind == "decision" else clean_items(form.content, "adaptive")
    return form


def _saved_decision(data: dict[str, Any]) -> Decision:
    decision = _checked(Decision(**data))
    if decision.record is not None:
        decision.record = clean_decision(decision.record)
    return decision


def _saved_proposal(data: dict[str, Any]) -> Proposal:
    proposal = _checked(Proposal(**data))
    clean_change({"revision": proposal.revision, "reason": proposal.reason, "changes": proposal.changes})
    if len(proposal.new_ids) != len(proposal.changes):
        raise TypeError("a proposed change has the wrong ids")
    return proposal


def _saved_list(data: dict[str, Any]) -> ItemList:
    def items(name: str) -> tuple[WorkItem, ...]:
        return tuple(_checked(WorkItem(entry["title"], tuple(entry["aspects"]), tuple(entry["sources"])))
                     for entry in data[name])

    return _checked(ItemList(items("items"), data["allowed"], items("left_out")))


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
    # Goes up with every approved change of the plan; `plans/plan-<revision>.json` keeps each one.
    revision: int = 1
    # Repeat id -> runs allowed without asking; the settled lists by `list_key`.
    limits: dict[str, int | None] = field(default_factory=dict)
    lists: dict[str, ItemList] = field(default_factory=dict)
    proposals: list[Proposal] = field(default_factory=list)

    @property
    def expansion(self) -> Expansion:
        """The plan with its repeats filled in; kept until the plan or a list changes."""

        kept = self.__dict__.get("_expansion")
        if kept is None or kept[0] is not self.workflow or kept[1] != self.lists:
            kept = (self.workflow, dict(self.lists), expand(self.workflow, self.lists))
            self.__dict__["_expansion"] = kept
        return kept[2]

    def match_tasks(self) -> None:
        """Give every task of the plan its record, and drop records of removed tasks."""

        self.tasks = {item.id: self.tasks.get(item.id) or TaskRun(item.id, item.task.max_cycles)
                      for item in self.expansion.tasks}

    def limit(self, item: Task | SubStage) -> int | None:
        """How many runs a repeat may take: as set for this run, also when it was cleared, or else
        as in the workflow."""

        assert item.repeat is not None
        return self.limits[item.id] if item.id in self.limits else item.repeat.limit

    def parts(self) -> list[Any]:
        """The run and every record in it that changes in place."""

        return [self, *self.tasks.values(), *self.proposals]

    def task(self, task_id: str) -> TaskRun:
        found = self.tasks.get(task_id)
        if found is None:
            raise NotFoundError("task not found")
        return found

    def planned(self, task_id: str) -> Instance:
        found = next((item for item in self.expansion.tasks if item.id == task_id), None)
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
            data["lists"] = {key: _saved_list(item) for key, item in data.get("lists", {}).items()}
            data["proposals"] = [_saved_proposal(item) for item in data.get("proposals", [])]
            tasks = {}
            for key, item in data["tasks"].items():
                item["turns"] = [_checked(TurnRef(**turn)) for turn in item["turns"]]
                item["decisions"] = [_saved_decision(entry) for entry in item["decisions"]]
                item["forms"] = [_saved_form(entry) for entry in item.get("forms", [])]
                tasks[key] = _checked(TaskRun(**item))
            data["tasks"] = tasks
            run = _checked(cls(**data))
            validate_id(run.id, "workflow run id")
        except (WorkflowError, FormError, KeyError, TypeError, AttributeError, UnicodeEncodeError) as exc:
            raise StorageError(f"This workflow run cannot be read: {exc}") from exc
        if run.status not in RUN_STATUSES or any(item.status not in TASK_STATUSES for item in run.tasks.values()):
            raise StorageError("This workflow run cannot be read: unknown status")
        if set(run.tasks) != {item.id for item in run.expansion.tasks}:
            raise StorageError("This workflow run cannot be read: its tasks do not match its plan")
        if any(key != item.id for key, item in run.tasks.items()):
            raise StorageError("This workflow run cannot be read: a task has another id")
        if not set(used_roles(run.workflow)) <= set(run.agents):
            raise StorageError("This workflow run cannot be read: a role has no agent")
        return run


# --- Rules -----------------------------------------------------------------------------------


def waiting_approvals(run: WorkflowRun) -> list[str]:
    """Stages and sub-stage runs whose tasks are all done and which wait for the user."""

    return [place.id for place in run.expansion.places
            if place.item.approval and place.id not in run.approvals and not place.open
            and all(run.tasks[entry.id].status == "done" for entry in place.tasks)]


def held_by_proposal(run: WorkflowRun) -> bool:
    """While the user has not decided on a proposed change, no new task starts."""

    return any(item.status == "pending" for item in run.proposals)


def ready_tasks(run: WorkflowRun) -> list[Instance]:
    """Pending tasks whose every earlier task is done and approved."""

    plan = run.expansion
    # What must finish first, as (last group, sub-stage, its run): each open task, repeat and approval.
    blockers = [(item.group, item.substage, item.lane) for item in plan.tasks if run.tasks[item.id].status != "done"]
    blockers += [(item.group, item.substage, item.lane) for item in plan.open]
    approvals = set(waiting_approvals(run))
    blockers += [(max(entry.group for entry in place.tasks), place.tasks[0].substage if place.lane else None, place.lane)
                 for place in plan.places if place.id in approvals]
    return [item for item in plan.tasks
            if run.tasks[item.id].status == "pending" and not any(item.after(*blocker) for blocker in blockers)]


def is_finished(run: WorkflowRun) -> bool:
    return (all(item.status == "done" for item in run.tasks.values()) and not run.expansion.open
            and not waiting_approvals(run) and not held_by_proposal(run))


def upstream(run: WorkflowRun, task_id: str) -> list[Instance]:
    """The tasks whose results this one receives: everything before it, without the other runs
    of its own sub-stage (its declared inputs)."""

    item = run.planned(task_id)
    return [entry for entry in run.expansion.tasks if item.after(entry.group, entry.substage, entry.lane)]


# --- Forms (R2) --------------------------------------------------------------------------------


def needed_forms(run: WorkflowRun, item: Instance) -> list[str]:
    return [*(["decision"] if item.task.decision else []),
            *(["items"] if fed_repeat(run.workflow, item.task.id) is not None else [])]


def visible_forms(run: WorkflowRun, task_id: str, kind: str) -> list[FormVersion]:
    """Versions of one form that others may see. What a preparation submitted stays private
    until every preparation has succeeded (C6)."""

    task = run.task(task_id)
    private = bool(missing_preparations(run, task_id))
    return [item for item in task.forms if item.kind == kind and not (private and item.phase == "preparation")]


def current_form(run: WorkflowRun, task_id: str, kind: str) -> FormVersion | None:
    return next(reversed(visible_forms(run, task_id, kind)), None)


def refused_form(run: WorkflowRun, task_id: str, kind: str, role: str) -> str | None:
    """Why the last form this participant sent, in any turn, did not count. A later turn without one
    changes nothing about it: only a form that is accepted does, or the user's decision (C8)."""

    last = next((turn for turn in reversed(run.task(task_id).turns)
                 if turn.role == role and (kind in turn.refused or kind in turn.accepted)), None)
    return None if last is None else last.refused.get(kind)


def _not_agreed(run: WorkflowRun, item: Instance, version: FormVersion) -> list[str]:
    """Participants who have not yet taken a turn that showed them this version, or whose own
    last form was refused."""

    task = run.task(item.id)
    refused = {role for role in item.roles if refused_form(run, item.id, version.kind, role)}
    seen = {turn.role for turn in task.turns if turn.status == "complete" and turn.phase in ("discussion", "form")
            and turn.shown.get(version.kind) == version.n}
    return [role for role in item.roles if role in refused or (role != version.role and role not in seen)]


def form_settled(run: WorkflowRun, task_id: str, kind: str) -> bool:
    """Whoever saw the newest version and wanted another text has submitted one, which is then
    the newest: so it is settled when all the others have seen it and no change was refused."""

    item, version = run.planned(task_id), current_form(run, task_id, kind)
    return version is not None and not _not_agreed(run, item, version)


def next_form_role(run: WorkflowRun, task_id: str, kind: str) -> str:
    """Who takes the next form turn, in speaking order: first someone whose own form was refused, then
    someone who has not agreed to the version."""

    item, task, version = run.planned(task_id), run.task(task_id), current_form(run, task_id, kind)
    order = [*item.roles[task.position:], *item.roles[:task.position]]
    refused = [role for role in order if refused_form(run, task_id, kind, role)]
    waiting = refused or (_not_agreed(run, item, version) if version is not None else order)
    return next(role for role in order if role in waiting)


def add_form(task: TaskRun, kind: str, turn: TurnRef, content: dict[str, Any], *, confirmed: bool) -> bool:
    """Keep a new version. The newest text again is an agreement, not a version (C13)."""

    last = next((item for item in reversed(task.forms) if item.kind == kind), None)
    # A chat knows its own last text without being shown it.
    if last is not None and (turn.phase == "chat" or turn.shown.get(kind) == last.n) and digest(last.content) == digest(content):
        return False
    task.forms.append(FormVersion((last.n if last else 0) + 1, kind, turn.role, turn.session_id, turn.round_n,
                                  turn.phase, content, utc_now(), confirmed))
    return True


def doubtful(run: WorkflowRun, task_id: str, kind: str) -> bool:
    """Whether the newest version, or what was sent since it was written, may not be the agents'
    own: then the user looks before anything follows from it (C8)."""

    version, turns = current_form(run, task_id, kind), run.task(task_id).turns
    if version is None:
        return False
    start = next((place for place, turn in enumerate(turns)
                  if (turn.session_id, turn.round_n) == (version.session_id, version.round_n)), 0)
    return not version.confirmed or any(kind in turn.unconfirmed for turn in turns[start:])


def can_review(run: WorkflowRun, task_id: str) -> bool:
    """Whether the user may finish the task now. A task with a form may also be finished while
    paused, without the agents' agreement (C7)."""

    item, task = run.planned(task_id), run.task(task_id)
    if task.status in ("chat", "approval"):
        return item.task.mode != "chat" or bool(task.completed("chat"))
    if task.status != "paused":
        return False
    if task.pause == "limit":
        return True
    return bool(needed_forms(run, item)) and any(
        turn.status == "complete" and turn.phase in ("discussion", "single", "chat") for turn in task.turns)


# --- Lists and plan changes -----------------------------------------------------------------------


def set_list(run: WorkflowRun, key: str, items: ItemList) -> None:
    """Fill one repeat in; its tasks join the plan."""

    run.lists[key] = items
    run.match_tasks()


def limit_lists(run: WorkflowRun, repeats: Collection[str]) -> None:
    """Apply a new number of runs to lists that are settled already. Runs that have started stay."""

    for item, substage in repeated_items(run.workflow):
        if item.id not in repeats:
            continue
        started: dict[str, int] = {}
        for entry in run.expansion.tasks:
            for part in entry.parts:
                if part.repeat_id == item.id:
                    # Inside a repeated sub-stage the run of the sub-stage may have its own list.
                    key = list_key(item, substage, entry.lane if substage is not None else None)
                    begun = part.number if run.tasks[entry.id].status != "pending" else 0
                    started[key] = max(started.get(key, 0), begun)
        lanes = {place.lane for place in run.expansion.places if substage is not None and place.item == substage}
        for key in {list_key(item, substage, lane) for lane in (None, *lanes)}:
            if (known := run.lists.get(key)) is not None:
                most = max(run.limit(item) or 0, started.get(key, 0))
                set_list(run, key, ItemList(known.items, min(most, len(known.items)), known.left_out))


def fed_key(run: WorkflowRun, task_id: str) -> str | None:
    """The list this task's agents write."""

    item = run.planned(task_id)
    found = fed_repeat(run.workflow, item.task.id)
    return None if found is None else list_key(found[0], found[1], item.lane)


def open_repeat(run: WorkflowRun, key: str) -> OpenRepeat:
    found = next((item for item in run.expansion.open if item.key == key), None)
    if found is None:
        raise ConflictError("This list is not waiting for you")
    return found


def writer_pending(run: WorkflowRun, repeat: OpenRepeat) -> bool:
    """Whether a task that writes this list has still to finish."""

    source = repeat.item.repeat.source if repeat.item.repeat is not None else ""
    return bool(source) and any(item.task.id == source and run.tasks[item.id].status != "done"
                                for item in run.expansion.tasks)


def preview_change(run: WorkflowRun, changes: list[dict[str, Any]], new_ids: list[str]) -> Workflow:
    """The plan after a change, or FormError. Work that has started, and what it received,
    cannot change."""

    changed = changed_workflow(run.workflow, changes, new_ids)
    if missing := [role for role in used_roles(changed) if role not in run.agents]:
        raise FormError(f"this run has no agent for {', '.join(missing)}; use the agents it started with")
    after = replace(run, workflow=changed)
    plan = after.expansion
    now = {item.id: item for item in plan.tasks}
    for item in run.expansion.tasks:
        if run.tasks[item.id].status == "pending":
            continue
        kept = now.get(item.id)
        if kept is None or kept.task != item.task:
            raise FormError(f"“{item.task.name}” has already started and cannot change")
        if [entry.id for entry in upstream(run, item.id)] != [
            entry.id for entry in plan.tasks if kept.after(entry.group, entry.substage, entry.lane)
        ]:
            raise FormError(f"“{item.task.name}” has already started, so nothing before it can change")
    return changed


def apply_change(run: WorkflowRun, proposal: Proposal) -> None:
    """Approve one proposal: a new revision of this run's plan. Others written for the old
    revision are out of date."""

    before = {place.id: [item.id for item in place.tasks] for place in run.expansion.places}
    run.workflow = preview_change(run, proposal.changes, proposal.new_ids)
    run.revision += 1
    run.match_tasks()
    for place in run.expansion.places:  # an approval holds only for the tasks the user saw
        if before.get(place.id) != [item.id for item in place.tasks]:
            run.approvals.pop(place.id, None)
    proposal.status, proposal.decided_at = "approved", utc_now()
    for other in run.proposals:
        if other.status == "pending":
            other.status, other.decided_at = "outdated", utc_now()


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
               *, local: bool, limits: dict[str, int | None] | None = None) -> WorkflowRun:
        ensure_owned_directory(self.root, self.store.root)
        number = self._next_number()
        atomic_write_json(self.root / "index.json", {"format": INDEX_FORMAT, "next_number": number + 1})
        run = WorkflowRun(
            id=validate_id(run_id, "workflow run id"), number=number, project_id=self.store.project.id,
            workflow=workflow, topic=topic, agents=agents, tasks={},
            created_at=utc_now(), local=local, limits=dict(limits or {}),
        )
        run.match_tasks()
        ensure_owned_directory(self._dir(number), self.store.root)
        try:
            ensure_owned_directory(self.contexts(run), self.store.root)
            self.save(run)
            self.keep_plan(run)
        except BaseException:
            # A run without its record is unreadable: it would spoil the next archive.
            with suppress(OSError, StorageError):
                _remove_owned_entry(self._dir(number))
            raise
        return run

    def folder(self, run: WorkflowRun) -> Path:
        """The run's folder; its agents' questions are kept there too, so they go where the run goes."""

        return self._dir(run.number)

    def keep_plan(self, run: WorkflowRun) -> None:
        """Keep the plan of this revision (R6)."""

        plans = self._dir(run.number) / "plans"
        ensure_owned_directory(plans, self.store.root)
        atomic_write_json(plans / f"plan-{run.revision}.json", run.workflow.to_dict())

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
        for proposal in run.proposals:
            if proposal.status == "pending":
                proposal.status, proposal.decided_at = "outdated", utc_now()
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
