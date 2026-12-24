"""Which workflow turns may run at the same time (R7, R8, C1 to C3)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.config import read_workflow_pools, save_workflow_pools
from app.workflow_pool import NoLongerWanted, TurnPool

pytestmark = pytest.mark.asyncio


class Desk:
    """Asks for slots and reports, by name, what runs."""

    def __init__(self, total: int = 8, project: int = 8) -> None:
        self.limits = [total, project]
        self.pool = TurnPool(lambda: (self.limits[0], self.limits[1]))
        self.running: list[str] = []
        self.release: dict[str, asyncio.Event] = {}
        self.tasks: dict[str, asyncio.Task] = {}

    async def ask(self, name: str, access: str = "none", project: str = "p", session: str | None = None,
                  wanted=lambda: True, roots=None) -> None:
        self.release[name] = asyncio.Event()

        async def turn() -> None:
            async with self.pool.slot(project, session or name, access, wanted, roots):
                self.running.append(name)
                await self.release[name].wait()
                self.running.remove(name)

        self.tasks[name] = asyncio.create_task(turn())
        await asyncio.sleep(0)

    async def end(self, name: str) -> None:
        self.release[name].set()
        await self.tasks[name]
        await asyncio.sleep(0)


async def test_both_limits_apply_and_a_raised_limit_starts_a_waiting_turn() -> None:
    desk = Desk(total=2, project=1)
    await desk.ask("a")
    await desk.ask("b")
    await desk.ask("c", project="q")
    await desk.ask("d", project="r")
    assert desk.running == ["a", "c"]
    assert desk.pool.waiting_sessions("p") == {"b"}
    await desk.end("a")
    assert desk.running == ["c", "b"]
    desk.limits[0] = 3
    desk.pool.recheck()
    await asyncio.sleep(0)
    assert desk.running == ["c", "b", "d"]


async def test_one_shared_writer_per_project_beside_private_turns() -> None:
    desk = Desk()
    await desk.ask("w1", "shared")
    await desk.ask("w2", "shared")
    await desk.ask("reader")
    await desk.ask("other project", "shared", project="q")
    assert desk.running == ["w1", "reader", "other project"]


async def test_an_unsandboxed_turn_runs_alone_and_is_not_overtaken_for_ever() -> None:
    desk = Desk()
    await desk.ask("reader")
    await desk.ask("alone", "alone")
    await desk.ask("late reader")
    assert desk.running == ["reader"]
    await desk.end("reader")
    assert desk.running == ["alone"]
    await desk.end("alone")
    assert desk.running == ["late reader"]


async def test_a_save_waits_for_another_agents_writing_turn_but_not_its_own() -> None:
    desk = Desk(total=1, project=1)
    await desk.ask("w", "shared", session="s1")
    await desk.ask("own save", "save", session="s1")
    await desk.ask("other save", "save", session="s2")
    assert desk.running == ["w", "own save"]
    await desk.end("w")
    assert desk.running == ["own save", "other save"]


async def test_a_paused_run_gives_up_its_place() -> None:
    desk, wanted = Desk(total=1), [True]
    await desk.ask("a")
    await desk.ask("b", wanted=lambda: wanted[0])
    await desk.ask("c")
    wanted[0] = False
    desk.pool.recheck()
    with pytest.raises(NoLongerWanted):
        await desk.tasks["b"]
    await desk.end("a")
    assert desk.running == ["c"]


async def test_a_cancelled_wait_or_turn_leaves_no_slot_taken() -> None:
    desk = Desk(total=1)
    for name in ("a", "b", "c"):
        await desk.ask(name)
    for name in ("b", "a"):
        desk.tasks[name].cancel()
        await asyncio.gather(desk.tasks[name], return_exceptions=True)
    await asyncio.sleep(0)
    assert "c" in desk.running
    async with desk.pool.saving("p", "x", "raw/x.md"):
        pass


async def test_a_save_waits_only_for_a_turn_that_may_write_its_target() -> None:
    desk = Desk()
    await desk.ask("a", "shared", roots=("notes/a",))
    await desk.ask("b", "shared", roots=("notes/b",))
    await desk.ask("save a", "save", session="a", roots=("raw/converted/x.md",))
    await desk.ask("save b", "save", session="b", roots=("raw/converted/y.md",))
    assert desk.running == ["a", "b", "save a", "save b"]  # neither waits for the other
    await desk.ask("c", "shared", roots=("raw",))
    await desk.ask("save into b", "save", session="a", roots=("notes/B/z.md",))
    assert "c" not in desk.running and "save into b" not in desk.running
    await desk.end("save a")
    await desk.end("save b")
    await desk.end("b")
    assert desk.running == ["a", "c", "save into b"]


async def test_saved_limits_are_read_back_and_a_wrong_pair_is_refused(tmp_path: Path) -> None:
    assert read_workflow_pools(tmp_path) == (2, 1)
    save_workflow_pools(tmp_path, 4, 3)
    assert read_workflow_pools(tmp_path) == (4, 3)
    for total, project in ((1, 2), (0, 0), (17, 1), (2, True), (None, 1)):
        with pytest.raises(ValueError, match="cannot be above"):
            save_workflow_pools(tmp_path, total, project)
    assert read_workflow_pools(tmp_path) == (4, 3)


async def test_a_turns_own_save_passes_the_writers_waiting_for_it() -> None:
    """The turn may be waiting for its converted file: behind the queue both would wait for ever."""

    desk = Desk(total=1, project=1)
    await desk.ask("a", "shared")
    await desk.ask("b", "shared")
    await desk.ask("save", "save", session="a")
    assert desk.running == ["a", "save"]
    await desk.end("a")
    assert desk.running == ["save"]  # b still does not write beside the save
    await desk.end("save")
    assert desk.running == ["b"]


async def test_a_readers_save_passes_waiting_writers_but_not_an_active_one() -> None:
    desk = Desk(total=2, project=2)
    await desk.ask("reader")
    await desk.ask("a", "shared")
    await desk.ask("b", "shared")
    await desk.ask("save", "save", session="reader")
    assert desk.running == ["reader", "a"]
    await desk.end("a")
    assert "save" in desk.running and "b" not in desk.running


@pytest.mark.parametrize("one, other, together", [
    (("notes",), ("data",), True), (("notes",), ("notes",), False), (("notes",), ("notes/2026",), False),
    (("notes/a.md",), ("notes",), False), (("notes",), ("notes-old",), True), (("Notes",), ("notes/x",), False),
    (("caf\u00e9",), ("cafe\u0301",), False), (("\u0390",), ("\u0399\u0308\u0301",), False), (("data", "notes/a"), ("notes/b", "data/x"), False), ((".",), ("data",), False),
    (None, ("data",), False),
])
async def test_writers_of_separate_folders_run_together(one, other, together: bool) -> None:
    desk = Desk()
    for name, roots in (("one", one), ("other", other)):
        await desk.ask(name, "shared", roots=roots)
    assert desk.running == (["one", "other"] if together else ["one"])
