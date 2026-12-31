from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sys
import threading

import pytest

from app import pi_server_test
from app.model_servers import Destination, ModelServerError, remove_server, save_server
from app.pi_check import Step
from app.pi_sandbox import PiTools, PiUnavailable
from app.pi_server_test import STEPS, DamagedResults, TestRecord as Record, forget_record, read_record, read_records, save_record
from app.storage import StorageError, atomic_write_json
from tests.test_pi_sandbox import PARTS, SERVER, fake_tools, linked

PASSED = tuple(Step(name, True) for name in STEPS)


@pytest.fixture(autouse=True)
def a_mac_whose_sandbox_works(monkeypatch) -> None:
    async def fine(_home: Path, _tools: PiTools) -> Step:
        return Step("Sandbox", True)

    monkeypatch.setattr(pi_server_test, "sandbox_check", fine)
    monkeypatch.setattr(pi_server_test.platform, "system", lambda: "Darwin")


def run(home: Path, tools: PiTools, projects=lambda: ()) -> Record:
    home.mkdir(exist_ok=True)
    return asyncio.run(pi_server_test.test_server(home, SERVER, projects, find=lambda: tools))


PI = '''#!%s
import json, pathlib, re, sys
prompt, argv = sys.stdin.read(), sys.argv
session = pathlib.Path(argv[argv.index("--session-dir") + 1]) / "s"
if "Remember the number" in prompt:
    session.write_text(re.search(r"number (\\d+)", prompt)[1])
    text = pathlib.Path("notes.txt").read_text().split()[-1]
    if %r: pathlib.Path("answer.txt").write_text(%r.replace("WORD", text))
    for name in %r: print(json.dumps({"type": "tool_execution_end", "toolName": name, "isError": False}))
else:
    text = %r.replace("NUMBER", session.read_text())
message = {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": text}]}
for event in ({"type": "message_end", "message": message}, {"type": "agent_settled", "aborted": False}):
    print(json.dumps(event))
'''


USED = ("grep", "read", "write")


def pi(writes: str = "WORD", used: tuple[str, ...] = USED, answer: str = "NUMBER") -> str:
    return PI % (sys.executable, writes, writes, used, answer)


@pytest.mark.parametrize(("change", "last", "passed", "detail"), [
    ({}, "Continue a chat", True, "remembered"), ({"answer": " **NUMBER**.\n"}, "Continue a chat", True, "remembered"),
    ({"writes": ""}, "Files", False, "file or the answer is wrong"), ({"writes": "WORD0"}, "Files", False, "file or the answer is wrong"),
    ({"used": ()}, "Files", False, "did not search or read or write"), ({"used": USED[1:]}, "Files", False, "did not search"),
    *(({"answer": wrong}, "Continue a chat", False, "did not remember") for wrong in ("?", "NUMBER0", "1NUMBER", "NUMBER or 54321"))])
def test_the_server_test_stops_at_the_first_failed_step(tmp_path, change, last, passed, detail) -> None:
    tools = fake_tools(tmp_path, pi=pi(**change))
    record = run(tmp_path / "d", tools)
    assert (record.steps[-1].name, record.passed) == (last, passed) and detail in record.steps[-1].detail
    assert list((tmp_path / "d/providers/pi/launches").iterdir()) == []


COPY_POLICY = '''import os, pathlib, sys
a = sys.argv
folder = pathlib.Path(%r)
folder.joinpath(f"policy-{len(list(folder.glob('policy-*')))}").write_text(pathlib.Path(a[a.index("--settings") + 1]).read_text())
os.execv(a[a.index("--") + 1], a[a.index("--") + 1:])
'''


def test_the_model_is_kept_out_of_every_registered_project(tmp_path: Path) -> None:
    real, link = tmp_path / "far/real", tmp_path / "link"
    real.mkdir(parents=True)
    link.symlink_to(real)
    known = [(link,), (link,), (link, tmp_path / "added-later")]  # for the programs, then for each question
    tools = fake_tools(tmp_path, COPY_POLICY % str(tmp_path), pi())
    assert run(tmp_path / "d", tools, lambda: known.pop(0)).passed
    denied = [set(json.loads((tmp_path / f"policy-{n}").read_text())["filesystem"]["denyRead"]) for n in (0, 1)]
    assert all({str(link), str(real)} <= rules for rules in denied)
    assert [str(tmp_path / "added-later") in rules for rules in denied] == [False, True]


def test_the_address_is_checked_before_every_question(tmp_path: Path, monkeypatch) -> None:
    answers = [Destination(f"http://192.168.1.{n}:8080/v1", f"192.168.1.{n}", 8080, False) for n in (10, 11)]

    async def moves(_url: str, _private_http: bool) -> Destination:
        if not answers:
            raise ModelServerError("Plain HTTP is allowed only to this machine or a private network; use HTTPS")
        return answers.pop(0)

    monkeypatch.setattr(pi_server_test, "locate", moves)
    tools = fake_tools(tmp_path, COPY_POLICY % str(tmp_path), pi())
    assert run(tmp_path / "d", tools).passed
    allowed = [json.loads((tmp_path / f"policy-{n}").read_text())["network"]["allowedDomains"] for n in (0, 1)]
    assert allowed == [["192.168.1.10:8080"], ["192.168.1.11:8080"]]
    answers.append(Destination(SERVER.url, "192.168.1.10", 8080, False))
    refused = run(tmp_path / "d", tools)  # the name now leads out of the private network
    assert not refused.passed and "Plain HTTP" in refused.steps[-1].detail and len(list(tmp_path.glob("policy-*"))) == 3


@pytest.mark.parametrize(("folder", "detail"), [(None, "list of projects"), ("tools", "outside your projects"), ("", "outside your projects")])
def test_nothing_starts_before_the_programs_are_known_to_be_outside_projects(tmp_path: Path, monkeypatch, folder: str | None, detail: str) -> None:
    def projects() -> tuple[Path, ...]:
        if folder is None:
            raise StorageError("registry.json is damaged")
        return (tmp_path / folder,)

    async def launched(*_args) -> Step:
        raise AssertionError("started")

    for name in ("sandbox_check", "run_launch"):
        monkeypatch.setattr(pi_server_test, name, launched)
    steps = run(tmp_path / "d", fake_tools(tmp_path), projects).steps
    assert [step.name for step in steps] == ["Start"] and detail in steps[0].detail
    if folder is not None:  # Delibra's own folder is no place for them either
        steps = run(tmp_path / "e", fake_tools(tmp_path / "e")).steps
        assert [step.name for step in steps] == ["Start"] and detail in steps[0].detail


@pytest.mark.parametrize("part", PARTS)
def test_nothing_starts_when_a_part_of_a_program_is_a_link_into_a_project(tmp_path: Path, monkeypatch, part: str) -> None:
    async def launched(*_args) -> Step:
        raise AssertionError("started")

    for name in ("sandbox_check", "run_launch"):
        monkeypatch.setattr(pi_server_test, name, launched)
    steps = run(tmp_path / "d", linked(tmp_path, part), lambda: (tmp_path / "project",)).steps
    assert [step.name for step in steps] == ["Start"] and "outside your projects" in steps[0].detail


def test_without_a_working_sandbox_pi_never_starts(tmp_path: Path, monkeypatch) -> None:
    tools = fake_tools(tmp_path, pi=f"#!/bin/sh\ntouch {tmp_path}/pi-ran\n")

    async def fails(_home: Path, _tools: PiTools) -> Step:
        return Step("Sandbox", False, "Pi could read another project")

    monkeypatch.setattr(pi_server_test, "sandbox_check", fails)
    assert [step.name for step in run(tmp_path / "d", tools).steps] == ["Programs", "Sandbox"]
    assert not (tmp_path / "pi-ran").exists()


def test_a_test_cancelled_while_a_launch_is_prepared_leaves_nothing(tmp_path: Path, monkeypatch) -> None:
    reached, release, real = threading.Event(), threading.Event(), pi_server_test.prepare

    def slow(*args, **kwargs):
        made = real(*args, **kwargs)
        reached.set()
        release.wait(5)
        return made

    async def cancel() -> None:
        task = asyncio.create_task(pi_server_test.test_server(tmp_path / "d", SERVER, lambda: (), find=lambda: fake_tools(tmp_path)))
        await asyncio.to_thread(reached.wait, 5)
        task.cancel()
        asyncio.get_running_loop().call_later(0.1, release.set)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert list((tmp_path / "d/providers/pi/launches").iterdir()) == []  # before the event loop ends

    (tmp_path / "d").mkdir()
    monkeypatch.setattr(pi_server_test, "prepare", slow)
    asyncio.run(cancel())


def test_missing_programs_are_named(tmp_path: Path, monkeypatch) -> None:
    def missing() -> PiTools:
        raise PiUnavailable("pi was not found")

    record = asyncio.run(pi_server_test.test_server(tmp_path, SERVER, lambda: (), find=missing))
    assert record.steps == (Step("Start", False, "pi was not found"),) and not record.passed
    monkeypatch.setattr(pi_server_test.platform, "system", lambda: "Linux")
    assert "macOS" in run(tmp_path / "d", fake_tools(tmp_path)).steps[0].detail


def record_of(steps: tuple[Step, ...] = PASSED) -> Record:
    return Record("qwen", pi_server_test.fingerprint(SERVER), "Pi 1, srt 1", pi_server_test.system_version(), "now", steps)


def test_a_pass_needs_every_step_in_order() -> None:
    assert record_of().passed
    for steps in ((), PASSED[2:3], PASSED[:4], PASSED[::-1], (*PASSED, PASSED[0]), (*PASSED[:4], Step(STEPS[4], False))):
        assert not record_of(steps).passed


def test_a_result_counts_only_for_what_was_tested(tmp_path: Path) -> None:
    save_record(tmp_path, SERVER.id, record_of())
    records = read_records(tmp_path)

    def read(server=SERVER, versions: str = "Pi 1, srt 1", model: str | None = None) -> Record | None:
        return read_record(records, server, versions, model)

    assert read() == record_of() and read(replace(SERVER, name="New")) == record_of()
    assert read(replace(SERVER, url="http://192.168.1.11:8080/v1")) is None and read(model="another-model") is None
    assert [read(versions=other) for other in ("Pi 2, srt 1", "Pi 1, srt 2", "")] == [None] * 3
    save_record(tmp_path, SERVER.id, replace(record_of(), versions=""))
    assert read_record(read_records(tmp_path), SERVER, "") is None  # unknown is never the same as unknown
    failed = record_of(PASSED[:3])
    save_record(tmp_path, SERVER.id, failed)
    assert read_record(read_records(tmp_path), SERVER, "Pi 2, srt 1") == failed  # still tells what went wrong
    forget_record(tmp_path, SERVER.id, "qwen")
    assert read_records(tmp_path) == {}
    (tmp_path / "providers/pi/tests.json").write_text("{broken")
    assert read_records(tmp_path) == {}


@pytest.mark.parametrize("closed", ["tests.json", ""])
def test_results_that_cannot_be_read_are_not_taken_for_none(tmp_path: Path, closed: str) -> None:
    other = "server-" + "b" * 32
    for server_id, name in ((SERVER.id, "Home"), (other, "Attic")):
        save_server(tmp_path, replace(SERVER, id=server_id, name=name))
        save_record(tmp_path, server_id, record_of())
    place = tmp_path / "providers/pi" / closed
    mode = place.stat().st_mode
    place.chmod(0)
    try:
        assert read_records(tmp_path) == {}  # the page still opens
        for change in (lambda: forget_record(tmp_path, SERVER.id, "qwen"), lambda: save_record(tmp_path, SERVER.id, record_of())):
            with pytest.raises((OSError, StorageError)):
                change()
    finally:
        place.chmod(mode)
    assert len(read_records(tmp_path)) == 2
    forget_record(tmp_path, SERVER.id, "qwen")
    assert list(read_records(tmp_path)) == [f"{other}/qwen"]


@pytest.mark.parametrize("damaged", [b"{broken", b"", b"[]", b'{"a": 1}', b"\xff", b"[" * 200_000], ids=str.split("cut empty list entry bytes deep"))
def test_damaged_results_are_kept_as_they_are(tmp_path: Path, damaged: bytes) -> None:
    save_record(tmp_path, SERVER.id, record_of())
    file = tmp_path / "providers/pi/tests.json"
    file.write_bytes(damaged)
    assert read_records(tmp_path) == {}  # the page still opens
    for change in (lambda: forget_record(tmp_path, SERVER.id, "qwen"), lambda: save_record(tmp_path, SERVER.id, record_of())):
        with pytest.raises(DamagedResults, match="tests.json"):
            change()
    assert file.read_bytes() == damaged


def test_results_of_removed_servers_go_first_then_the_oldest(tmp_path: Path) -> None:
    # The file is sorted by name, so the newest results have the first names here.
    def save(server: int, minute: int, model: str = "qwen") -> None:
        save_record(tmp_path, f"server-{server:032x}", replace(record_of(), model=model, at=f"2026-12-31T00:{minute:02}:00Z"))

    def add(server: int) -> None:
        save_server(tmp_path, replace(SERVER, id=f"server-{server:032x}", name=f"S{server}"))

    old = {f"server-{number:032x}/qwen": {"at": "2026-12-31T23:00:00Z"} for number in range(100, 163)}
    save(1, 0)
    atomic_write_json(tmp_path / "providers/pi/tests.json", old)
    add(1), add(2)
    save(2, 1), save(1, 2)
    assert set(read_records(tmp_path)) == {f"server-{number:032x}/qwen" for number in (1, 2)}
    for minute in range(3, 59):
        save(1 + minute % 2, minute, f"m{99 - minute}")
    for model in "abcdefgh":  # all in one minute; 66 in all
        save(1, 59, model)
    kept = read_records(tmp_path)
    assert len(kept) == 64 and not [key for key in kept if key.endswith("/qwen")]
    remove_server(tmp_path, f"server-{1:032x}")
    save(2, 59, "last")
    assert {key.split("/")[0] for key in read_records(tmp_path)} == {f"server-{2:032x}"}


@pytest.mark.parametrize("config", ["{broken", '{"model_servers": []}'])
def test_no_result_is_dropped_while_the_servers_cannot_be_read(tmp_path: Path, config: str) -> None:
    for server_id, name in ((SERVER.id, "Home"), ("server-" + "b" * 32, "Attic")):
        save_server(tmp_path, replace(SERVER, id=server_id, name=name))
        save_record(tmp_path, server_id, record_of())
    (tmp_path / "config.json").write_text(config)
    save_record(tmp_path, SERVER.id, record_of())
    assert len(read_records(tmp_path)) == 2


def test_a_saved_text_that_cannot_be_shown_does_not_break_the_page(tmp_path: Path) -> None:
    save_record(tmp_path, SERVER.id, Record(SERVER.model, pi_server_test.fingerprint(SERVER), "", pi_server_test.system_version(), "2026-12-31T00:00:00Z",
                                            (Step("Answer", False, "near \ud83d"),)))
    assert read_record(read_records(tmp_path), SERVER, "").steps[0].detail == "near ?"
