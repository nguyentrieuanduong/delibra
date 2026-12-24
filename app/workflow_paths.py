"""A run's paths: the original investigation and its branches (D2, D9 to D12, R4).

Pure. The tasks before the comparison exist once per path. The comparison belongs to the whole run,
and what follows it is done once for all accepted paths, or once per accepted path. A workflow
without a comparison runs every path to its own end.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from app.workflows import Expansion, Instance, ItemList, OpenRepeat, Place, Workflow, comparison, expand, plan

# Branches the user can let the agents create without asking (D10). The user's own have no limit.
MAX_AUTO_BRANCHES = 19
# Automatic returns of one path to earlier work before the user is asked (D6, R9).
MAX_RETURNS = 3
REPORTS = ("joint", "separate")


@dataclass
class RunPath:
    n: int
    name: str
    created_at: str
    # What this branch explores, in the words of whoever created it.
    question: str = ""
    parent: int | None = None
    by: str = "user"  # user | agents; only the agents' own branches use the automatic allowance
    # This branch's plan; None: the run's own, which path 1 and the shared tasks follow.
    workflow: Workflow | None = None
    revision: int = 1
    returns: int = 0
    # What the work it was given had asked when it began: question id -> its status and number of
    # answers. Later answers belong to the path they were given on.
    asked: dict[str, list[Any]] = field(default_factory=dict)
    closed_at: str | None = None
    closed_reason: str = ""


@dataclass
class Review:
    """The settled choice after a comparison. The results it covered are its task's `inputs`."""

    accepted: list[int]
    report: str  # joint | separate
    by: str  # user | agents
    at: str
    # Paths whose separate report the user stopped.
    stopped: list[int] = field(default_factory=list)


def prefix(path: int, shared: bool) -> str:
    """Before the id of everything on a path. Item ids have no underscore, so it is never ambiguous;
    path 1 and work shared by all paths have none, as in runs saved before paths existed."""

    return "" if path == 0 or (path == 1 and not shared) else f"{path}__"


def expand_paths(workflow: Workflow, lists: Mapping[str, ItemList], paths: Sequence[RunPath],
                 review: Review | None) -> Expansion:
    tasks: list[Instance] = []
    places: list[Place] = []
    waiting: list[OpenRepeat] = []
    keys: list[tuple[str, int]] = []

    def take(source: Workflow, path: int, shared: bool, sources: tuple[int, ...], first: int, last: float) -> None:
        """Groups `first` to `last` of one plan, as one path's or the shared part of the run."""

        start = prefix(path, shared)
        own = {key.removeprefix(start): value for key, value in lists.items()
               if (key.startswith(start) if start else "__" not in key)}
        part = expand(source, own)
        made = {item.id: replace(item, id=start + item.id, path=path, shared=shared, sources=sources)
                for item in part.tasks if first <= item.group <= last}
        gaps = {id(item): replace(item, key=start + item.key, path=path, shared=shared)
                for item in part.open if first <= item.group <= last}
        tasks.extend(made.values())
        waiting.extend(gaps.values())
        keys.extend((start + key, group) for key, group in part.keys if first <= group <= last)
        # A stage that the comparison divides is finished, and approved, with its last task.
        places.extend(replace(place, id=start + place.id, path=path, shared=shared,
                              tasks=tuple(made[item.id] for item in place.tasks if item.id in made),
                              open=tuple(gaps[id(item)] for item in place.open if id(item) in gaps))
                      for place in part.places if first <= place.group <= last)

    for path in paths:
        source = path.workflow or workflow
        found = comparison(source)
        take(source, path.n, False, (), 0, float("inf") if found is None else found.group - 1)
    if (found := comparison(workflow)) is None:
        return Expansion(tuple(tasks), tuple(places), tuple(waiting), tuple(keys))
    still_open = tuple(path.n for path in paths if path.closed_at is None)
    # The comparison itself always builds on every open path; what follows, on the accepted ones.
    take(workflow, 0, True, still_open, found.group, found.group)
    if review is not None and review.report == "separate":
        for number in (path for path in review.accepted if path not in review.stopped):
            take(workflow, number, True, (number,), found.group + 1, float("inf"))
    else:
        accepted = still_open if review is None else tuple(review.accepted)
        take(workflow, 0, True, accepted, found.group + 1, float("inf"))
    return Expansion(tuple(tasks), tuple(places), tuple(waiting), tuple(keys))


def fewest_tasks(workflow: Workflow, paths: Sequence[RunPath], review: Review | None) -> int:
    """How many tasks a run has at least, without its repeats. Quick, also for a run that is damaged."""

    def once(source: Workflow) -> tuple[int, int]:
        """Those done on every path, and those after the comparison."""

        planned = plan(source)
        found = comparison(source, planned)
        single = [item for item in planned
                  if item.task.repeat is None and (item.substage is None or item.substage.repeat is None)]
        before = sum(found is None or item.group < found.group for item in single)
        return before, sum(found is not None and item.group > found.group for item in single)

    before, after = once(workflow)
    reports = len(review.accepted) - len(review.stopped) if review is not None and review.report == "separate" else 1
    return after * reports + sum(before if path.workflow is None else once(path.workflow)[0] for path in paths)
