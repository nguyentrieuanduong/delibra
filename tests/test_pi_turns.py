from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import unicodedata

import pytest

from app import pi_sessions
from app.pi_turns import Places, Unwanted
from tests.platform_marks import MAC

SERVER_ID, AGENT, PROJECT = "server-" + "a" * 32, "b" * 32, "c" * 32
SESSION = "3d7bd495-e947-44ff-8c58-676b9d4b2ace"


def places(limits: dict[str, int]) -> Places:
    return Places(lambda url: limits.get(url, 1))


async def settle() -> None:
    """Lets every task go as far as it can. Steps of the loop, not time: a busy machine can hold it up."""

    for _ in range(50):
        await asyncio.sleep(0)


def test_turns_of_one_address_run_in_the_order_they_came() -> None:
    async def scenario() -> None:
        limits, seen = {"a": 1}, []
        line = places(limits)
        stop = asyncio.Event()

        async def turn(name: str, url: str, hold: asyncio.Event) -> None:
            async with line.place(url, stop, lambda ahead: seen.append(f"{name} waits behind {ahead}")):
                seen.append(name)
                await hold.wait()

        first, second, third, other = (asyncio.Event() for _ in range(4))
        tasks = [asyncio.create_task(turn(*item)) for item in (
            ("1", "a", first), ("2", "a", second), ("3", "a", third), ("other server", "b", other))]
        await settle()
        assert sorted(seen) == ["1", "2 waits behind 1", "3 waits behind 2", "other server"]
        first.set()
        await settle()
        assert seen[4:] == ["2"]
        limits["a"] = 2
        line.recheck()  # the setting was raised
        await settle()
        assert seen[5:] == ["3"]
        for event in (second, third, other):
            event.set()
        await asyncio.gather(*tasks)
        assert line.busy == {}

    asyncio.run(scenario())


def test_a_cancelled_wait_gives_its_place_to_the_next_one() -> None:
    async def scenario() -> None:
        line, never, stop = places({}), asyncio.Event(), asyncio.Event()
        entered = asyncio.Event()

        async def third() -> None:
            async with line.place("a", never, lambda _ahead: None):
                entered.set()

        async with line.place("a", never, lambda _ahead: None):
            async def second() -> None:
                async with line.place("a", stop, lambda _ahead: None):
                    raise AssertionError("it was cancelled")
            tasks = asyncio.create_task(second()), asyncio.create_task(third())
            await asyncio.sleep(0.01)
            stop.set()
            with pytest.raises(Unwanted):
                await tasks[0]
        await asyncio.wait_for(entered.wait(), 1)  # not lost with the one that left
        await tasks[1]
        # Both at the same moment: the place comes free and the user cancels.
        stop.clear()
        holder = line.place("a", never, lambda _ahead: None)
        await holder.__aenter__()
        waiting = asyncio.create_task(second())
        await asyncio.sleep(0.01)
        stop.set()
        await holder.__aexit__(None, None, None)
        with pytest.raises(Unwanted):
            await waiting
        assert line.busy == {}

    asyncio.run(scenario())


def write_session(home: Path, workspace: Path, session: str = SESSION, agent: str = AGENT) -> Path:
    folder = pi_sessions.folder(home, SERVER_ID, PROJECT, agent)
    file = folder / f"2026-12-31T14-14-50-688Z_{session}.jsonl"
    file.write_text(json.dumps({"type": "session", "version": 3, "id": session, "cwd": str(workspace)}) + "\n{}\n")
    return file


def test_a_session_counts_only_for_the_folder_it_was_made_in(tmp_path: Path) -> None:
    here, moved = tmp_path / "here", tmp_path / "moved"
    here.mkdir()
    moved.mkdir()
    folder = pi_sessions.folder(tmp_path, SERVER_ID, PROJECT, AGENT)
    assert not pi_sessions.found(folder, SESSION, here)
    file = write_session(tmp_path, here)
    # Pi looks only among the sessions of its own folder: elsewhere it starts an empty one with this id and says nothing.
    assert pi_sessions.found(folder, SESSION, here) and not pi_sessions.found(folder, SESSION, moved)
    assert not pi_sessions.found(folder, "0" * 8 + SESSION[8:], here) and not pi_sessions.found(folder, "*", here)
    file.write_text('{"cut')
    assert not pi_sessions.found(folder, SESSION, here)
    file.unlink()
    file.symlink_to(write_session(tmp_path, here, agent="d" * 32))
    assert not pi_sessions.found(folder, SESSION, here)


@MAC
def test_a_folder_is_known_by_its_name_on_disk(tmp_path: Path) -> None:
    # macOS opens a folder by other capitals and accent forms too. Pi compares the name that the system reports.
    def reported(folder: Path) -> Path:
        return Path(subprocess.run([sys.executable, "-c", "import os; print(os.getcwd())"], cwd=folder, capture_output=True,
                                   text=True, check=True).stdout.rstrip("\n"))

    (tmp_path / unicodedata.normalize("NFD", "Café")).mkdir()
    typed = tmp_path / unicodedata.normalize("NFC", "café")  # as the user registered it
    folder = pi_sessions.folder(tmp_path, SERVER_ID, PROJECT, AGENT)
    write_session(tmp_path, reported(typed))
    assert str(reported(typed)) != str(typed) and pi_sessions.found(folder, SESSION, typed)
    typed.rename(tmp_path / "CAFE\u0301")  # the registered path still opens it, and Pi would start an empty chat
    assert typed.is_dir() and not pi_sessions.found(folder, SESSION, typed)


def test_only_the_session_an_agent_refers_to_is_kept(tmp_path: Path) -> None:
    other = "4" * 8 + SESSION[8:]
    kept, old, gone = (write_session(tmp_path, tmp_path), write_session(tmp_path, tmp_path, other),
                       write_session(tmp_path, tmp_path, agent="d" * 32))
    pi_sessions.sweep(tmp_path, lambda server, project, agent: SESSION if (server, project, agent) == (SERVER_ID, PROJECT, AGENT) else None)
    assert kept.is_file() and not old.exists() and not gone.parent.exists()
    pi_sessions.sweep(tmp_path / "no-pi-yet", lambda *_: None)
    pi_sessions.forget(tmp_path, project=PROJECT, agent=AGENT)
    assert not kept.parent.exists()


def test_removal_never_follows_a_link_and_ignores_what_is_not_its_own(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    (outside / PROJECT / AGENT).mkdir(parents=True)
    root = tmp_path / "providers/pi/sessions"
    root.mkdir(parents=True)
    (root / SERVER_ID).symlink_to(outside)
    (root / "notes").mkdir()
    pi_sessions.forget(tmp_path, project=PROJECT)
    pi_sessions.sweep(tmp_path, lambda *_: None)
    assert (outside / PROJECT / AGENT).is_dir() and (root / "notes").is_dir()


@pytest.mark.parametrize("wrong", ["..", "a/b", ""])
def test_a_folder_name_is_an_id(tmp_path: Path, wrong: str) -> None:
    with pytest.raises(ValueError):
        pi_sessions.folder(tmp_path, SERVER_ID, PROJECT, wrong)
