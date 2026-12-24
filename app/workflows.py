"""Workflow definitions: the plan a user writes, and how it resolves into tasks.

Design: docs/specs/2026-12-17-custom-workflows-design.md (D4, D5, D7, R6). Pure: no I/O.
A definition names agent *roles* ("Lead", "Second"); each project binds roles to its own agents
when a run starts, so one definition is reusable everywhere.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
from typing import Any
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
ITEM_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
# Text a reader is not shown but an agent reads. Zero-width characters that come along when copying
# from a web page are dropped. The rest is refused: controls, direction overrides, blank letters, tags
# (except in a flag), and joiners, marks and variation selectors in a row or where they change
# nothing, which can spell out hidden words. Emoji and scripts keep the single ones they need.
DROPPED = re.compile("[\u00ad\u200b\u2060\ufeff]")
# England, Scotland and Wales, the only flags fonts draw from tags. Others look like a black flag but can spell words.
_FLAG = re.compile("\U0001f3f4(?:%s)\U000e007f" % "|".join(
    "".join(chr(0xE0000 + ord(letter)) for letter in place) for place in ("gbeng", "gbsct", "gbwls")))
_JOINERS, _VARIATION = "\u200c\u200d", "\u180b-\u180d\ufe00-\ufe0f\U000e0100-\U000e01ef"
INVISIBLE = re.compile(
    "[\x80-\x9f\u034f\u115f\u1160\u17b4\u17b5\u180e\u2028-\u202e\u2061-\u206f\u2800\u3164\uffa0\ufff9-\ufffb"
    "\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e007f]"
    f"|[{_VARIATION}]{{2}}|[{_JOINERS}]{{2}}|[{_VARIATION}{_JOINERS}\u061c\u200e\u200f]{{3}}"
    "|(?<![\u3400-\u9fff\uf900-\ufaff\U00020000-\U0003ffff])[\U000e0100-\U000e01ef]")


class WorkflowError(ValueError):
    """A definition the user must fix; the message is shown as it is."""


def new_item_id() -> str:
    return uuid4().hex[:12]


def _text(value: object, label: str, maximum: int, *, required: bool = True, lines: bool = False) -> str:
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


def _shown(name: str) -> str:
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
        raise WorkflowError(f"{label} has unknown fields: {', '.join(_shown(item) for item in unknown)}")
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
    roles = tuple(_text(item, f"{label}: agent role", 40) for item in value)
    if len(set(roles)) != len(roles):
        raise WorkflowError(f"{label}: each agent role can be chosen once")
    return roles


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

    KEYS = {"kind", "id", "name", "mode", "instructions", "agents", "approval", "decision", "prepare",
            "agreement", "agreement_threshold", "max_cycles", "with_previous"}

    @classmethod
    def from_dict(cls, raw: object) -> "Task":
        data = _keys(raw, cls.KEYS, "a task")
        name = _text(data.get("name"), "Task name", NAME_MAX)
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
        decision = _flag(data, "decision")
        return cls(
            id=_item_id(data.get("id")), name=name, mode=mode,
            instructions=_text(data.get("instructions", ""), f"{name}: instructions", INSTRUCTIONS_MAX,
                               required=False, lines=True),
            agents=_agents(data.get("agents"), name),
            approval=_flag(data, "approval") or decision or mode == "chat",
            decision=decision, prepare=_flag(data, "prepare") and mode == "debate",
            agreement=agreement, agreement_threshold=threshold, max_cycles=cycles,
            with_previous=_flag(data, "with_previous"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "task", "id": self.id, "name": self.name, "mode": self.mode,
            "instructions": self.instructions, "agents": None if self.agents is None else list(self.agents),
            "approval": self.approval, "decision": self.decision, "prepare": self.prepare,
            "agreement": self.agreement, "agreement_threshold": self.agreement_threshold, "max_cycles": self.max_cycles,
            "with_previous": self.with_previous,
        }


@dataclass(frozen=True)
class SubStage:
    id: str
    name: str
    approval: bool = False
    agents: tuple[str, ...] | None = None
    tasks: tuple[Task, ...] = ()

    @classmethod
    def from_dict(cls, raw: object) -> "SubStage":
        data = _keys(raw, {"kind", "id", "name", "approval", "agents", "tasks"}, "a sub-stage")
        name = _text(data.get("name"), "Sub-stage name", NAME_MAX)
        tasks = data.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            raise WorkflowError(f"{name}: add at least one task")
        if any(isinstance(item, dict) and item.get("kind") == "substage" for item in tasks):
            raise WorkflowError(f"{name}: a sub-stage cannot contain another sub-stage")
        return cls(id=_item_id(data.get("id")), name=name, approval=_flag(data, "approval"),
                   agents=_agents(data.get("agents"), name), tasks=tuple(Task.from_dict(item) for item in tasks))

    def to_dict(self) -> dict[str, Any]:
        return {"kind": "substage", "id": self.id, "name": self.name, "approval": self.approval,
                "agents": None if self.agents is None else list(self.agents),
                "tasks": [item.to_dict() for item in self.tasks]}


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
        name = _text(data.get("name"), "Stage name", NAME_MAX)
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
        name = _text(data.get("name"), "Workflow name", NAME_MAX)
        roles = data.get("roles")
        if not isinstance(roles, list) or not 1 <= len(roles) <= MAX_ROLES:
            raise WorkflowError(f"define 1 to {MAX_ROLES} agent roles")
        names = tuple(_text(item, "Agent role", 40) for item in roles)
        if len({item.casefold() for item in names}) != len(names):
            raise WorkflowError("agent roles must have different names")
        stages = data.get("stages")
        if not isinstance(stages, list) or not 1 <= len(stages) <= MAX_STAGES:
            raise WorkflowError(f"add 1 to {MAX_STAGES} stages")
        workflow = cls(id=_item_id(data.get("id")), name=name, roles=names,
                       stages=tuple(Stage.from_dict(item) for item in stages),
                       description=_text(data.get("description", ""), "Description", DESCRIPTION_MAX,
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


def used_roles(workflow: Workflow) -> list[str]:
    used = {role for item in plan(workflow) for role in item.roles}
    return [role for role in workflow.roles if role in used]


def most_turns(workflow: Workflow) -> int:
    """The agent turns a run takes when every debate uses all its cycles, without retries,
    added cycles or chat messages: the workload shown before starting (D6)."""

    return sum(len(item.roles) * (item.task.max_cycles + item.task.prepare) if item.task.mode == "debate" else 1
               for item in plan(workflow))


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
analyze, the sources to use and the evidence each question needs. Follow the user's choice even where you \
recommended something else. Do not start the research."""

COLLECT = """\
Collect the documents and data the approved plan needs. For each source give its location, what it \
supports, the relevant excerpt and any doubt about it. Say what you could not find."""

ANALYZE = """\
Analyze every aspect in the approved plan, keeping a separate result for each one. Give findings with \
their evidence, and list the objections that remain."""

EVALUATE = """\
Decide what follows from the findings. Check the claims that drive the outcome against their original \
sources. Compare competing explanations, and say where the evidence is insufficient. State which \
conclusions the report can support, and what needs more work before it is written. Do not draft the report."""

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
    research starts: on the task, not the stage, because only a task can still be discussed then.
    In WF1 Evaluate always stops for the user, because agents cannot yet propose what happens next."""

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
                task("analyze", "Analyze research aspects", ANALYZE, prepare=True)]},
            {"id": "conclude", "name": "Conclude & Report", "items": [
                task("evaluate", "Evaluate findings and conclusions", EVALUATE, prepare=True, approval=True),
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
