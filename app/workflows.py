"""Workflow definitions: the plan a user writes, and how it resolves into tasks.

Design: docs/specs/2026-12-17-custom-workflows-design.md (D3 to D7, R6). Pure: no I/O.
A definition names agent *roles* ("Lead", "Second"); each project binds roles to its own agents
when a run starts, so one definition is reusable everywhere.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
import math
import re
from typing import Any, NamedTuple
from uuid import uuid4

FORMAT = "delibra-workflow/1"
MODES = ("chat", "single", "debate")
AGREEMENTS = ("first_agree", "n_agree", "all_agree")
NAME_MAX = 120
DESCRIPTION_MAX = 2_000
INSTRUCTIONS_MAX = 20_000
MAX_ROLES = 8
MAX_STAGES = 20
MAX_TASKS = 100
MAX_CYCLES = 50
DEFAULT_CYCLES = 3
# How a repeated task or sub-stage divides its work (D7): one run per aspect, or per related group.
GROUPINGS = ("separate", "adaptive")
MAX_ITEMS = 50
ITEM_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
# Text a reader is not shown but an agent reads. Zero-width characters that come along when copying
# from a web page are dropped. The rest is refused: controls, direction overrides, blank letters, tags
# (except in a flag), and joiners, marks and variation selectors in a row or where they change
# nothing, which can spell out hidden words. Emoji and scripts keep the single ones they need.
DROPPED = re.compile("[\u00ad\u200b\u2060\ufeff]")
# England, Scotland and Wales, the only flags fonts draw from tags. Others look like a black flag but can spell words.
_FLAG = re.compile("\U0001f3f4(?:%s)\U000e007f" % "|".join(
    "".join(chr(0xE0000 + ord(letter)) for letter in place) for place in ("gbeng", "gbsct", "gbwls")))
_JOINERS, _VARIATION = "\u200c\u200d", "\u180b-\u180d\u180f\ufe00-\ufe0f\U000e0100-\U000e01ef"
INVISIBLE = re.compile(
    "[\x80-\x9f\u034f\u115f\u1160\u17b4\u17b5\u180e\u2028-\u202e\u2061-\u206f\u2800\u3164\uffa0\ufff0-\ufffb"
    "\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e00ff\U000e01f0-\U000e0fff]"
    f"|[{_VARIATION}]{{2}}|[{_JOINERS}]{{2}}|[{_VARIATION}{_JOINERS}\u061c\u200e\u200f]{{3}}"
    "|(?<![\u3400-\u9fff\uf900-\ufaff\U00020000-\U0003ffff])[\U000e0100-\U000e01ef]")
# Flags, and the separator that belongs to Mongolian spelling.
_KEPT_OR_HIDDEN = re.compile(
    f"(?P<kept>{_FLAG.pattern}|(?<=[\u1820-\u18aa])\u180e(?=[\u1820-\u18aa]))|{INVISIBLE.pattern}")
# NUL stays, for the caller to refuse: it is never part of a text.
_SEPARATORS = str.maketrans({**{code: None for code in (*range(1, 32), 127) if chr(code) not in "\t\n"},
                             "\r": "\n", "\u2028": "\n", "\u2029": "\n", "\x85": "\n", "\u2800": " "})


class WorkflowError(ValueError):
    """A definition the user must fix; the message is shown as it is."""


def new_item_id() -> str:
    return uuid4().hex[:12]


def clean_text(value: object, label: str, maximum: int, *, required: bool = True, lines: bool = False) -> str:
    """The rules for all text in a workflow, from the user, a file or an agent."""

    if not isinstance(value, str):
        raise WorkflowError(f"{label} must be text")
    text = DROPPED.sub("", value.replace("\r\n", "\n")).strip()
    if required and not text:
        raise WorkflowError(f"{label} must not be empty")
    if len(text) > maximum:
        raise WorkflowError(f"{label} must be at most {maximum} characters")
    allowed = "\n\t" if lines else ""
    # A lone surrogate is legal in JSON, but no page or prompt can hold it.
    if any((ord(char) < 32 and char not in allowed) or ord(char) == 127 or 0xD800 <= ord(char) < 0xE000
           for char in text):
        raise WorkflowError(f"{label} must not contain control characters")
    if hidden := INVISIBLE.search(_FLAG.sub("", text)):
        raise WorkflowError(f"{label} must not contain invisible characters (U+{ord(hidden.group()[0]):04X})")
    return text


def without_hidden(text: str) -> str:
    """The text as a page shows it. For words that must not be lost, where `clean_text` would refuse them."""

    text = DROPPED.sub("", text.replace("\r\n", "\n")).translate(_SEPARATORS)
    while (left := _KEPT_OR_HIDDEN.sub(lambda found: found.group() if found.group("kept") else "", text)) != text:
        text = left  # what stood around a hidden character may now be a hidden sequence itself
    return text


def shown_name(name: str) -> str:
    """A name from the file inside a message: whatever a page cannot hold is spelled out."""

    return (name if name.isprintable() else ascii(name))[:60]


def _flag(data: dict[str, Any], key: str) -> bool:
    value = data.get(key, False)
    if type(value) is not bool:
        raise WorkflowError(f"{key} must be true or false")
    return value


def _keys(data: object, allowed: set[str], label: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise WorkflowError(f"{label} must be an object")
    if unknown := sorted(set(data) - allowed):
        raise WorkflowError(f"{label} has unknown fields: {', '.join(shown_name(item) for item in unknown)}")
    return data


def _item_id(value: object) -> str:
    if not isinstance(value, str) or ITEM_ID.fullmatch(value) is None:
        raise WorkflowError("an item id is invalid")
    return value


def _agents(value: object, label: str) -> tuple[str, ...] | None:
    """Roles chosen at this level, in speaking order; None inherits from the level above."""

    if value is None:
        return None
    if not isinstance(value, list) or not value or any(not isinstance(item, str) for item in value):
        raise WorkflowError(f"{label}: choose at least one agent role, or inherit")
    roles = tuple(clean_text(item, f"{label}: agent role", 40) for item in value)
    if len(set(roles)) != len(roles):
        raise WorkflowError(f"{label}: each agent role can be chosen once")
    return roles


@dataclass(frozen=True)
class Repeat:
    """A task or sub-stage that runs once per item of a list (D3, D5)."""

    grouping: str
    # Runs allowed without asking the user again; None: the user has not said yet, so all wait.
    limit: int | None = None
    # The task whose agents write the list; "" when the user writes it.
    source: str = ""

    @classmethod
    def from_dict(cls, raw: object, label: str) -> "Repeat | None":
        if raw is None:
            return None
        data = _keys(raw, {"grouping", "limit", "source"}, f"{label}: the repeat setting")
        if data.get("grouping") not in GROUPINGS:
            raise WorkflowError(f"{label}: choose one run per item or per group of items")
        source = data.get("source", "")
        return cls(data["grouping"], repeat_limit(data.get("limit"), label), _item_id(source) if source else "")

    def to_dict(self) -> dict[str, Any]:
        return {"grouping": self.grouping, "limit": self.limit, "source": self.source}


def repeat_limit(value: object, label: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 1 <= value <= MAX_ITEMS:
        raise WorkflowError(f"{label}: the number of runs must be a whole number from 1 to {MAX_ITEMS}")
    return value


@dataclass(frozen=True)
class Task:
    id: str
    name: str
    mode: str
    instructions: str = ""
    agents: tuple[str, ...] | None = None
    # An automatic task waits for the user before the run continues. Chat always does.
    approval: bool = False
    # The approval form asks for the user's decision and saves it as a record (D13).
    decision: bool = False
    # Debate only.
    prepare: bool = False
    agreement: str = "first_agree"
    # Only with n_agree: how many agents must agree.
    agreement_threshold: int | None = None
    max_cycles: int = DEFAULT_CYCLES
    # Runs alongside the task before it, in the same stage or sub-stage (D8).
    with_previous: bool = False
    repeat: Repeat | None = None
    # Compares every path of the run. It and the tasks after it belong to the whole run (D12, R4).
    compare: bool = False

    KEYS = {"kind", "id", "name", "mode", "instructions", "agents", "approval", "decision", "prepare",
            "agreement", "agreement_threshold", "max_cycles", "with_previous", "repeat", "compare"}

    @classmethod
    def from_dict(cls, raw: object) -> "Task":
        data = _keys(raw, cls.KEYS, "a task")
        name = clean_text(data.get("name"), "Task name", NAME_MAX)
        mode = data.get("mode")
        if mode not in MODES:
            raise WorkflowError(f"{name}: choose Chat, Single agent or Debate")
        agreement = data.get("agreement", "first_agree")
        if agreement not in AGREEMENTS:
            raise WorkflowError(f"{name}: the agreement rule is invalid")
        threshold = data.get("agreement_threshold")
        if agreement != "n_agree":
            threshold = None
        elif type(threshold) is not int or threshold < 1:
            raise WorkflowError(f"{name}: say how many agents must agree")
        cycles = data.get("max_cycles", DEFAULT_CYCLES)
        if type(cycles) is not int or not 1 <= cycles <= MAX_CYCLES:
            raise WorkflowError(f"{name}: cycles must be a whole number from 1 to {MAX_CYCLES}")
        decision, compare = _flag(data, "decision"), _flag(data, "compare")
        if compare and (decision or data.get("repeat") is not None):
            raise WorkflowError(f"{name}: a task that compares the paths runs once and cannot also ask for a decision")
        return cls(
            id=_item_id(data.get("id")), name=name, mode=mode,
            instructions=clean_text(data.get("instructions", ""), f"{name}: instructions", INSTRUCTIONS_MAX,
                               required=False, lines=True),
            agents=_agents(data.get("agents"), name),
            approval=_flag(data, "approval") or decision or mode == "chat",
            decision=decision, prepare=_flag(data, "prepare") and mode == "debate",
            agreement=agreement, agreement_threshold=threshold, max_cycles=cycles,
            with_previous=_flag(data, "with_previous"), repeat=Repeat.from_dict(data.get("repeat"), name),
            compare=compare,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "task", "id": self.id, "name": self.name, "mode": self.mode,
            "instructions": self.instructions, "agents": None if self.agents is None else list(self.agents),
            "approval": self.approval, "decision": self.decision, "prepare": self.prepare,
            "agreement": self.agreement, "agreement_threshold": self.agreement_threshold, "max_cycles": self.max_cycles,
            "with_previous": self.with_previous, "repeat": None if self.repeat is None else self.repeat.to_dict(),
            "compare": self.compare,
        }


@dataclass(frozen=True)
class SubStage:
    id: str
    name: str
    approval: bool = False
    agents: tuple[str, ...] | None = None
    tasks: tuple[Task, ...] = ()
    repeat: Repeat | None = None

    @classmethod
    def from_dict(cls, raw: object) -> "SubStage":
        data = _keys(raw, {"kind", "id", "name", "approval", "agents", "tasks", "repeat"}, "a sub-stage")
        name = clean_text(data.get("name"), "Sub-stage name", NAME_MAX)
        tasks = data.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            raise WorkflowError(f"{name}: add at least one task")
        if any(isinstance(item, dict) and item.get("kind") == "substage" for item in tasks):
            raise WorkflowError(f"{name}: a sub-stage cannot contain another sub-stage")
        return cls(id=_item_id(data.get("id")), name=name, approval=_flag(data, "approval"),
                   agents=_agents(data.get("agents"), name), tasks=tuple(Task.from_dict(item) for item in tasks),
                   repeat=Repeat.from_dict(data.get("repeat"), name))

    def to_dict(self) -> dict[str, Any]:
        return {"kind": "substage", "id": self.id, "name": self.name, "approval": self.approval,
                "agents": None if self.agents is None else list(self.agents),
                "tasks": [item.to_dict() for item in self.tasks],
                "repeat": None if self.repeat is None else self.repeat.to_dict()}


@dataclass(frozen=True)
class Stage:
    id: str
    name: str
    approval: bool = False
    agents: tuple[str, ...] | None = None
    items: tuple[Task | SubStage, ...] = ()

    @classmethod
    def from_dict(cls, raw: object) -> "Stage":
        data = _keys(raw, {"id", "name", "approval", "agents", "items"}, "a stage")
        name = clean_text(data.get("name"), "Stage name", NAME_MAX)
        items = data.get("items")
        if not isinstance(items, list) or not items:
            raise WorkflowError(f"{name}: add at least one task")
        return cls(
            id=_item_id(data.get("id")), name=name, approval=_flag(data, "approval"),
            agents=_agents(data.get("agents"), name),
            items=tuple(SubStage.from_dict(item) if isinstance(item, dict) and item.get("kind") == "substage"
                        else Task.from_dict(item) for item in items),
        )

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "approval": self.approval,
                "agents": None if self.agents is None else list(self.agents),
                "items": [item.to_dict() for item in self.items]}


@dataclass(frozen=True)
class Workflow:
    id: str
    name: str
    roles: tuple[str, ...]
    stages: tuple[Stage, ...]
    description: str = ""
    # The default team, in speaking order.
    agents: tuple[str, ...] = field(default=())

    @classmethod
    def from_dict(cls, raw: object) -> "Workflow":
        data = _keys(raw, {"format", "id", "name", "description", "roles", "agents", "stages"}, "the workflow")
        if data.get("format") != FORMAT:
            raise WorkflowError("this workflow was saved in a format this version cannot read")
        name = clean_text(data.get("name"), "Workflow name", NAME_MAX)
        roles = data.get("roles")
        if not isinstance(roles, list) or not 1 <= len(roles) <= MAX_ROLES:
            raise WorkflowError(f"define 1 to {MAX_ROLES} agent roles")
        names = tuple(clean_text(item, "Agent role", 40) for item in roles)
        if len({item.casefold() for item in names}) != len(names):
            raise WorkflowError("agent roles must have different names")
        stages = data.get("stages")
        if not isinstance(stages, list) or not 1 <= len(stages) <= MAX_STAGES:
            raise WorkflowError(f"add 1 to {MAX_STAGES} stages")
        workflow = cls(id=_item_id(data.get("id")), name=name, roles=names,
                       stages=tuple(Stage.from_dict(item) for item in stages),
                       description=clean_text(data.get("description", ""), "Description", DESCRIPTION_MAX,
                                         required=False, lines=True),
                       agents=_agents(data.get("agents") or list(names), "The workflow") or names)
        planned = plan(workflow)  # checks every task's team
        if len(planned) > MAX_TASKS:
            raise WorkflowError(f"a workflow can have at most {MAX_TASKS} tasks")
        # Also the teams every task overrides: the editor shows them.
        levels = [("The workflow", workflow.agents)]
        for stage in workflow.stages:
            levels += [(item.name, item.agents) for item in (stage, *stage.items)]
        for label, chosen in levels:
            if missing := [role for role in chosen or () if role not in names]:
                raise WorkflowError(f"{label}: unknown agent role {missing[0]}")
        ids = [workflow_item for stage in workflow.stages for workflow_item in _ids(stage)]
        if "workflow" in ids:  # the editor's name for the whole workflow
            raise WorkflowError("an item id is invalid")
        if len(set(ids)) != len(ids):
            raise WorkflowError("two items have the same id")
        _check_sources(workflow, planned)
        _check_comparison(workflow, planned)
        return workflow

    def to_dict(self) -> dict[str, Any]:
        return {"format": FORMAT, "id": self.id, "name": self.name, "description": self.description,
                "roles": list(self.roles), "agents": list(self.agents),
                "stages": [item.to_dict() for item in self.stages]}


def _ids(stage: Stage) -> list[str]:
    found = [stage.id]
    for item in stage.items:
        found.append(item.id)
        if isinstance(item, SubStage):
            found.extend(task.id for task in item.tasks)
    return found


@dataclass(frozen=True)
class PlannedTask:
    """One task with everything inherited filled in, and its place in the order."""

    task: Task
    stage: Stage
    substage: SubStage | None
    roles: tuple[str, ...]
    # Where the team was chosen: "workflow", "stage", "sub-stage" or "task".
    roles_from: str
    # Tasks of one group may run together; a group starts when every earlier one is finished.
    group: int


def plan(workflow: Workflow) -> list[PlannedTask]:
    planned: list[PlannedTask] = []
    group = -1
    for stage in workflow.stages:
        for item in stage.items:
            substage = item if isinstance(item, SubStage) else None
            for index, task in enumerate(substage.tasks if substage is not None else (item,)):
                assert isinstance(task, Task)
                previous = planned[-1] if planned else None
                together = (task.with_previous and previous is not None and previous.stage is stage
                            and previous.substage is substage)
                group += 0 if together else 1
                roles, source = workflow.agents, "workflow"
                for level, chosen in (("stage", stage.agents),
                                      ("sub-stage", substage.agents if substage else None), ("task", task.agents)):
                    if chosen is not None:
                        roles, source = chosen, level
                if missing := [role for role in roles if role not in workflow.roles]:
                    raise WorkflowError(f"{task.name}: unknown agent role {missing[0]}")
                if task.mode == "debate" and len(roles) < 2:
                    raise WorkflowError(f"{task.name}: a debate needs at least two agent roles")
                if task.mode != "debate":
                    roles = roles[:1]
                elif task.agreement_threshold is not None and task.agreement_threshold > len(roles):
                    raise WorkflowError(f"{task.name}: only {len(roles)} agents take part, so "
                                        f"{task.agreement_threshold} cannot agree")
                planned.append(PlannedTask(task, stage, substage, roles, source, group))
    return planned


# --- Repeats ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkItem:
    """One entry of a repeat's list: an aspect, or a group of related ones (D7)."""

    title: str
    aspects: tuple[str, ...] = ()
    # What this item needs: names of earlier tasks, files and links. Naming an earlier task puts
    # its result into the item's material and the other results behind file names (D7).
    sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class ItemList:
    """The settled list of one repeat. The first `allowed` items run; the rest wait for the user."""

    items: tuple[WorkItem, ...]
    allowed: int
    # Items the user decided not to run, kept for the record.
    left_out: tuple[WorkItem, ...] = ()
    # Names this list in a run: written again, it is another one even with the same items.
    made: str = ""


@dataclass(frozen=True)
class Part:
    """Which item of which repeat a task instance works on."""

    repeat_id: str
    number: int
    items: tuple[WorkItem, ...]

    @property
    def item(self) -> WorkItem:
        return self.items[self.number - 1]


class Spot(NamedTuple):
    """Where work stands in a run, to tell what comes after what."""

    path: int
    shared: bool
    group: int
    substage: SubStage | None
    lane: int | None


@dataclass(frozen=True)
class Instance(PlannedTask):
    """A planned task as it runs: once, or once per item (`<task id>_<number>`)."""

    id: str = ""
    # The sub-stage run it belongs to: tasks of different runs do not see each other.
    lane: int | None = None
    parts: tuple[Part, ...] = ()
    # The path it belongs to. The comparison and what follows are shared: 0, or one report per path.
    path: int = 1
    shared: bool = False
    # For shared work: the paths whose results it builds on.
    sources: tuple[int, ...] = ()

    @property
    def spot(self) -> Spot:
        return Spot(self.path, self.shared, self.group, self.substage, self.lane)

    def after(self, other: Spot) -> bool:
        """Whether this task comes after that work. Groups count only within one plan."""

        if self.shared and not other.shared:
            return other.path in self.sources
        if self.shared != other.shared or other.path not in ((0, self.path) if self.shared else (self.path,)):
            return False
        return other.group < self.group and (
            other.lane is None or other.substage is not self.substage or other.lane == self.lane)


@dataclass(frozen=True)
class OpenRepeat:
    """A repeat with items that may not run yet: no list, or more items than allowed."""

    key: str
    item: Task | SubStage
    stage: Stage
    substage: SubStage | None
    lane: int | None
    group: int  # the last group it covers
    path: int = 1
    shared: bool = False

    @property
    def spot(self) -> Spot:
        return Spot(self.path, self.shared, self.group, self.substage, self.lane)


@dataclass(frozen=True)
class Place:
    """A stage, or one run of a sub-stage, with the tasks inside."""

    id: str
    item: Stage | SubStage
    lane: int | None
    tasks: tuple[Instance, ...]
    open: tuple[OpenRepeat, ...]
    group: int = 0  # the last group inside
    path: int = 1
    shared: bool = False


@dataclass(frozen=True)
class Expansion:
    tasks: tuple[Instance, ...]
    places: tuple[Place, ...]
    open: tuple[OpenRepeat, ...]
    # Every list this expansion asked for, with the last group its repeat covers.
    keys: tuple[tuple[str, int], ...] = ()


def repeated_items(workflow: Workflow) -> list[tuple[Task | SubStage, SubStage | None]]:
    """Every repeated task and sub-stage, with the sub-stage a repeated task is in."""

    found: list[tuple[Task | SubStage, SubStage | None]] = []
    for stage in workflow.stages:
        for item in stage.items:
            if item.repeat is not None:
                found.append((item, None))
            if isinstance(item, SubStage):
                found += [(task, item) for task in item.tasks if task.repeat is not None]
    return found


def fed_repeat(workflow: Workflow, task_id: str) -> tuple[Task | SubStage, SubStage | None] | None:
    """The repeat whose list this task's agents write."""

    return next((entry for entry in repeated_items(workflow)
                 if entry[0].repeat is not None and entry[0].repeat.source == task_id), None)


def list_key(item: Task | SubStage, substage: SubStage | None, lane: int | None) -> str:
    """Where a repeat's list is kept. Inside a repeated sub-stage every run has its own list,
    unless one task before the sub-stage writes it for all of them."""

    assert item.repeat is not None
    own = substage is not None and lane is not None and (
        not item.repeat.source or any(task.id == item.repeat.source for task in substage.tasks))
    return f"{item.id}_{lane}" if own else item.id


def _check_sources(workflow: Workflow, planned: list[PlannedTask]) -> None:
    where = {item.task.id: item for item in planned}
    sources: set[str] = set()
    for item, substage in repeated_items(workflow):
        assert item.repeat is not None
        source = item.repeat.source
        if not source:
            continue
        writer = where.get(source)
        first = where[item.id if isinstance(item, Task) else item.tasks[0].id]
        if writer is None or writer.group >= first.group:
            raise WorkflowError(f"{item.name}: the task that writes its list must come before it")
        if writer.task.repeat is not None or (
            writer.substage is not None and writer.substage.repeat is not None and writer.substage is not substage
        ):
            raise WorkflowError(f"{item.name}: the task that writes its list must run only once")
        if source in sources:
            raise WorkflowError(f"{writer.task.name}: one task can write the list for only one repeat")
        sources.add(source)


def comparison(workflow: Workflow, planned: list[PlannedTask] | None = None) -> PlannedTask | None:
    """The task that compares the paths: what comes before it is done once per path."""

    return next((item for item in planned or plan(workflow) if item.task.compare), None)


def _check_comparison(workflow: Workflow, planned: list[PlannedTask]) -> None:
    found = comparison(workflow, planned)
    if found is None:
        return
    name = found.task.name
    if sum(item.task.compare for item in planned) > 1:
        raise WorkflowError("only one task can compare the paths")
    if found.group == 0:
        raise WorkflowError(f"{name}: a comparison needs earlier work to compare")
    if sum(item.group == found.group for item in planned) > 1:
        raise WorkflowError(f"{name}: nothing can run at the same time as the comparison")
    if found.substage is not None and found.substage.repeat is not None:
        raise WorkflowError(f"{name}: the comparison runs once, so its sub-stage cannot repeat")
    groups = {item.task.id: item.group for item in planned}
    for item, _substage in repeated_items(workflow):
        assert item.repeat is not None
        first = groups[item.id if isinstance(item, Task) else item.tasks[0].id]
        if item.repeat.source and groups[item.repeat.source] <= found.group < first:
            raise WorkflowError(f"{item.name}: the task that writes its list must come after “{name}”")


def expand(workflow: Workflow, lists: Mapping[str, ItemList], *, first: float = 0, last: float = math.inf,
           most_tasks: float = math.inf, most_open: float = math.inf) -> Expansion:
    """The plan as it runs, with every repeat whose list is known turned into its tasks. Only tasks of
    the groups `first` to `last`. More than `most_tasks`, or repeats that wait, are an error: a small
    damaged file could ask for millions."""

    template = {item.task.id: item for item in plan(workflow)}
    tasks: list[Instance] = []
    places: list[Place] = []
    waiting: list[OpenRepeat] = []
    keys: list[tuple[str, int]] = []

    def last_group(item: Task | SubStage) -> int:
        return template[(item if isinstance(item, Task) else item.tasks[-1]).id].group

    def check() -> None:
        """Wherever one of the two grows."""

        if len(tasks) > most_tasks or len(waiting) > most_open:
            raise WorkflowError("it has more work than its plan and lists allow")

    def parts(item: Task | SubStage, substage: SubStage | None, lane: int | None, stage: Stage) -> list[Part | None]:
        if item.repeat is None:
            return [None]
        key = list_key(item, substage, lane)
        found = lists.get(key)
        keys.append((key, last_group(item)))
        if found is None or len(found.items) > found.allowed:
            waiting.append(OpenRepeat(key, item, stage, substage, lane, last_group(item)))
            check()
        if found is None:
            return []
        return [Part(item.id, number, found.items) for number in range(1, min(found.allowed, len(found.items)) + 1)]

    def add(task: Task, stage: Stage, substage: SubStage | None, outer: Part | None) -> None:
        lane = outer.number if outer is not None else None
        base = template[task.id]
        if not first <= base.group <= last:
            return
        for part in parts(task, substage, lane, stage):
            both = tuple(entry for entry in (outer, part) if entry is not None)
            tasks.append(Instance(
                base.task, base.stage, base.substage, base.roles, base.roles_from, base.group,
                id="_".join([task.id, *(str(entry.number) for entry in both)]), lane=lane, parts=both))
        check()

    for stage in workflow.stages:
        stage_tasks, stage_open = len(tasks), len(waiting)
        for item in stage.items:
            if isinstance(item, Task):
                add(item, stage, None, None)
                continue
            for part in parts(item, None, None, stage):
                first_task, first_open = len(tasks), len(waiting)
                for task in item.tasks:
                    add(task, stage, item, part)
                lane = part.number if part is not None else None
                places.append(Place(item.id if lane is None else f"{item.id}_{lane}", item, lane,
                                    tuple(tasks[first_task:]), tuple(waiting[first_open:]), last_group(item)))
        places.append(Place(stage.id, stage, None, tuple(tasks[stage_tasks:]), tuple(waiting[stage_open:]),
                            last_group(stage.items[-1])))
    return Expansion(tuple(tasks), tuple(places), tuple(waiting), tuple(keys))


def used_roles(workflow: Workflow) -> list[str]:
    used = {role for item in plan(workflow) for role in item.roles}
    return [role for role in workflow.roles if role in used]


# Short extra turns after an agreement, to settle what the agents submit (R2).
MAX_FORM_TURNS = 3


def most_turns(workflow: Workflow, limits: Mapping[str, int | None] | None = None) -> int:
    """The agent turns a run takes when every debate uses all its cycles and every form all its
    extra turns, without retries, added cycles or chat messages: the workload shown before
    starting (D6). A repeat without a limit counts once."""

    def times(item: Task | SubStage | None) -> int:
        if item is None or item.repeat is None:
            return 1
        return (limits[item.id] if limits and item.id in limits else item.repeat.limit) or 1

    total = 0
    for item in plan(workflow):
        task = item.task
        turns = len(item.roles) * (task.max_cycles + task.prepare) if task.mode == "debate" else 1
        if task.mode != "chat" and (task.decision or task.compare or fed_repeat(workflow, task.id) is not None):
            turns += MAX_FORM_TURNS
        total += turns * times(task) * times(item.substage)
    return total


def copy_workflow(workflow: Workflow, name: str) -> Workflow:
    return Workflow.from_dict({**workflow.to_dict(), "id": new_item_id(), "name": name})


# --- Built-in templates ---------------------------------------------------------------------

# D13, verbatim: the clarification guidance the user approved on 2026-12-18.
CLARIFY = """\
Identify the outcome the user wants, the constraints and what would count as success. Separate the goal \
from any solution the user proposed. Identify missing information that could change the choice. During \
preparation, state conditional findings. During discussion or Chat, ask the user about unresolved \
requirements that matter to the decision.

Proactively investigate credible alternatives. For a proposed build, check whether an existing product, \
adapting a tool, or changing the process could meet the requirements. Include keeping the current approach \
or taking no action when viable. For other topics, consider alternative explanations or approaches \
appropriate to the question. Avoid inventing options to fill a quota.

Compare viable options against the same criteria. Explain what each solves, where it falls short, costs, \
risks, side effects and workarounds. Cite sources beside material claims. Distinguish tested results from \
documentation and inference. Flag what you could not verify. Recommend one direction, explain the \
strongest objection and say what evidence would change your recommendation. Leave the choice to the user."""

PLAN = """\
Turn the user's approved decision into a research plan. List the research questions, the aspects to \
analyze, the sources to use and the evidence each question needs. Group aspects that use the same evidence \
or must be compared; keep independent ones apart. Follow the user's choice even where you \
recommended something else. Do not start the research."""

COLLECT = """\
Collect the documents and data the approved plan needs. For each source give its location, what it \
supports, the relevant excerpt and any doubt about it. Say what you could not find."""

ANALYZE = """\
Analyze every aspect you are given, keeping a separate result for each one. Give findings with \
their evidence, and list the objections that remain."""

EVALUATE = """\
Decide what follows from the findings. Check the claims that drive the outcome against their original \
sources. Compare competing explanations, and say where the evidence is insufficient. State which \
conclusions the report can support, and what needs more work before it is written. Check sources that \
several paths share, so that one source does not count as independent evidence twice. Do not draft the report."""

DRAFT = """\
Draft the report from the evaluated conclusions. Include the disagreements and the gaps in the evidence, \
and cite sources beside the claims they support. Put the complete report in your reply."""

REVISE = """\
Review the draft against the sources and the evaluated conclusions, and correct it. Keep any competing \
conclusions that remain. During independent preparation, only list the corrections the draft needs. \
Otherwise put the complete revised report in your reply."""


def research_template() -> Workflow:
    """Research and report: three stages, seven tasks, two agents (design, "Default template").

    Agents prepare independently before every debate except the draft: two complete drafts would leave
    the debate choosing between texts. The user approves the clarified topic, and the plan before the
    research starts: on the task, not the stage, because only a task can still be
    discussed, and its list edited, then. Evaluate compares the paths of the run, and its review
    can send work back or propose a branch (D12)."""

    def task(item_id: str, name: str, instructions: str, **more: Any) -> dict[str, Any]:
        return {"kind": "task", "id": item_id, "name": name, "mode": "debate", "instructions": instructions, **more}

    return Workflow.from_dict({
        "format": FORMAT, "id": "research-report", "name": "Research and report",
        "description": "Clarify a topic, research it, and write a reviewed report.",
        "roles": ["Lead", "Second"], "agents": ["Lead", "Second"],
        "stages": [
            {"id": "define", "name": "Define & Plan", "items": [
                task("clarify", "Clarify the topic", CLARIFY, prepare=True, decision=True, approval=True),
                task("plan", "Develop the research plan", PLAN, prepare=True, approval=True)]},
            {"id": "research", "name": "Research & Analyze", "items": [
                task("collect", "Collect documents and data", COLLECT, prepare=True),
                # No limit is set here: the user sets it when approving the topic (D3).
                task("analyze", "Analyze research aspects", ANALYZE, prepare=True,
                     repeat={"grouping": "adaptive", "limit": None, "source": "plan"})]},
            {"id": "conclude", "name": "Conclude & Report", "items": [
                task("evaluate", "Evaluate findings and conclusions", EVALUATE, prepare=True, compare=True),
                task("draft", "Draft the report", DRAFT),
                task("revise", "Review and revise", REVISE, prepare=True)]},
        ],
    })


def single_agent(workflow: Workflow, *, workflow_id: str, name: str) -> Workflow:
    """The one-agent form of a workflow (D4): a decision task becomes Chat, a debate Single agent."""

    role = workflow.roles[0]

    def convert(task: Task) -> Task:
        mode = task.mode if task.mode != "debate" else "chat" if task.decision else "single"
        return replace(task, mode=mode, agents=None, prepare=False)

    stages = tuple(
        replace(stage, agents=None, items=tuple(
            replace(item, agents=None, tasks=tuple(convert(task) for task in item.tasks))
            if isinstance(item, SubStage) else convert(item) for item in stage.items))
        for stage in workflow.stages)
    changed = replace(workflow, id=workflow_id, name=name, roles=(role,), agents=(role,), stages=stages)
    return Workflow.from_dict(changed.to_dict())


def built_in_workflows() -> list[Workflow]:
    template = research_template()
    return [template, single_agent(template, workflow_id="research-report-one",
                                   name="Research and report (one agent)")]


BUILT_IN_IDS = frozenset({"research-report", "research-report-one"})
