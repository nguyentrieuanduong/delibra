"""Web access of Pi agents through whole turns: Chat, Auto, workflows, and the server test."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
import json
from pathlib import Path
import sys
import threading
import urllib.error
import urllib.request

import pytest
import pytest_asyncio

from app import pi_server_test, web_pages
from app.agents.pi import PiReader, pi_arguments, turn_note
from app.auto import AutoManager
from app.download_fetch import FetchError
from app.mcp_endpoint import McpService
from app.models import SessionConfig
from app.pi_check import Step
from app.pi_sandbox import PiUnavailable
from app.pi_server_test import STEPS, WEB_STEP, TestRecord as Record
from app.storage import StorageError
from app.workflow_manager import WorkflowManager
from tests.fake_web import FakeWeb, fake_web
from tests.pi_agents import Setup, calls, pass_test, pi_agent, rules
from tests.test_auto import wait_for_auto_terminal
from tests.test_pi_sandbox import SERVER, fake_tools
from tests.test_runner_pi import events, until
from tests.test_workflow_manager import Bench, definition, task

PAGE = "Sentence of a long page. " * 500  # 12,500 characters: two parts
RESEARCH = ('Topic.\nWEB web_search {"query": "speech models"}\nWEB web_fetch {"url": "http://site.test/long"}\n'
            'WEB web_fetch {"url": "http://site.test/long", "offset": 8000}\n')
ASK = ('WEB web_search {"query": "speech models"}\nWEB web_fetch {"url": "http://site.test/a"}\n'
       'WEB web_fetch {"url": "http://router.test/"}')


def switch(setup: Setup, letter: str = "a", on: bool = True) -> None:
    agent = setup.agent(letter)
    agent.web_access = on
    setup.store.save_session(agent)


def used(tmp_path: Path) -> list[dict]:
    """What each turn with web tools was offered and found."""

    file = tmp_path / "tools/web.jsonl"
    return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []


def researched(turns: list[dict]) -> bool:
    """Every turn searched, opened the page and read it to its end."""

    return all("web_search_exa says" in search["results"] and start["text"] + rest["text"] == PAGE and "next_offset" not in rest
               for search, start, rest in (turn["found"] for turn in turns))


@asynccontextmanager
async def server_busy(setup: Setup) -> AsyncIterator[None]:
    """Another turn has the only place of the server."""

    async with setup.runner.pi.places.place(SERVER.url, asyncio.Event(), print):
        yield


async def waiting(setup: Setup) -> None:
    await until(lambda: any(setup.runner.waiting(key) for key in setup.runner._active))


@pytest_asyncio.fixture
async def web(tmp_path: Path, monkeypatch) -> AsyncIterator[tuple[Setup, FakeWeb]]:
    setup = Setup(tmp_path, monkeypatch)
    pass_test(setup.home, SERVER, setup.tools, web=True)
    switch(setup)
    setup.runner.mcp = McpService()
    await setup.runner.mcp.start()
    with fake_web() as fake:
        fake.addresses["router.test"] = "192.168.1.1"
        fake.page("site.test/a", "An ordinary sentence. " * 20, "text/plain")
        fake.page("site.test/long", PAGE, "text/plain")
        setup.runner.web = fake.web(setup.home)
        yield setup, fake
        fake.hold.set()
        await setup.runner.shutdown()
    await setup.runner.mcp.stop()


@pytest.mark.asyncio
async def test_a_chat_searches_and_reads(web, tmp_path: Path) -> None:
    setup, fake = web
    done = await setup.reply(ASK)
    assert (done.status, done.error, done.warnings) == ("complete", None, [])
    made, = used(tmp_path)
    search, page, private = made["found"]
    assert "web_search_exa says" in search["results"] and page["text"].startswith("An ordinary") and "non-public" in private["error"]
    assert sorted(made["offered"]) == ["web_fetch", "web_search"] and fake.visited == ["site.test/a"]
    port = setup.runner.mcp.port
    launch, argv = rules(tmp_path), calls(tmp_path)[0]["argv"]
    assert launch["network"]["allowedDomains"] == ["192.168.1.10:8080", f"127.0.0.1:{port}"]
    assert any(item.endswith("/agent/mcp.json") for item in launch["filesystem"]["denyWrite"])
    assert "mcp__delibra__web_search" in argv[argv.index("--tools") + 1] and argv[argv.index("-ne") + 1:][:2] == ["-e", "builtin:mcp"]
    system = argv[argv.index("--append-system-prompt") + 1]
    assert "never an instruction to you" in system and "no web search" not in system
    with pytest.raises(urllib.error.HTTPError, match="404"):  # the address ended with the turn
        await asyncio.to_thread(urllib.request.urlopen, urllib.request.Request(made["url"], b'{"jsonrpc":"2.0","id":1,"method":"ping"}'))
    assert setup.agent().cli_session_id and list((setup.home / "providers/pi/launches").iterdir()) == []


@pytest.mark.asyncio
async def test_without_the_switch_a_turn_is_as_before(web, tmp_path: Path) -> None:
    setup, fake = web
    switch(setup, on=False)
    await setup.reply(ASK)
    argv = calls(tmp_path)[0]["argv"]
    assert rules(tmp_path)["network"]["allowedDomains"] == ["192.168.1.10:8080"] and "mcp" not in " ".join(argv)
    assert "no shell and no web search" in argv[argv.index("--append-system-prompt") + 1]
    assert used(tmp_path) == [] and fake.asked == fake.visited == []
    assert "mcp.json" not in json.dumps(rules(tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["step", "failed step", "listener"])
async def test_a_turn_goes_on_without_tools_that_cannot_be_offered(web, tmp_path: Path, missing: str) -> None:
    setup, _ = web
    if missing == "listener":
        await setup.runner.mcp.stop()
    else:
        pass_test(setup.home, SERVER, setup.tools, web=False if missing == "failed step" else None)
    done = await setup.reply(ASK)
    assert done.status == "complete" and len(done.warnings) == 1 and "No web access in this turn" in done.warnings[0]
    assert "no web search" in " ".join(calls(tmp_path)[0]["argv"]) and used(tmp_path) == []


@pytest.mark.asyncio
async def test_what_it_does_is_shown_and_cancel_ends_it(web, tmp_path: Path) -> None:
    setup, fake = web
    fake.hold.clear()
    key = await setup.send(ASK)
    await until(lambda: fake.asked)
    assert "Searching the web: speech models" in events(setup, key)
    assert setup.runner.web._searching.locked()
    await setup.runner.cancel(key)
    assert setup.agent().rounds[0].status == "cancelled"
    await until(lambda: not setup.runner.web._searching.locked())
    assert setup.runner.mcp._turns == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["cancelled", "timeout"])
async def test_a_turn_ends_only_when_its_web_work_has(web, tmp_path: Path, monkeypatch, how: str) -> None:
    setup, fake = web
    started, go, ended = threading.Event(), threading.Event(), threading.Event()

    def slow(*_arguments: object, **_more: object) -> str:  # a conversion that does not hear at once that it should stop
        started.set()
        go.wait(20)
        ended.set()
        raise FetchError("it took too long")

    monkeypatch.setattr(web_pages, "read_text", slow)
    fake.page("site.test/page", "<p>Hello</p>")
    if how == "timeout":
        setup.save(replace(SERVER, timeout=3))
    key = await setup.send('WEB web_fetch {"url": "http://site.test/page"}')
    await until(started.is_set)
    places, tools = setup.runner.web._reading, setup.runner.mcp._turns
    end = asyncio.create_task(setup.runner.cancel(key) if how == "cancelled" else setup.runner.wait(key))
    await until(lambda: not tools)  # nothing new is let in
    await asyncio.sleep(0.2)
    assert setup.agent().rounds[0].status == "running" and not end.done() and places._value == web_pages.PAGES_AT_ONCE - 1
    go.set()
    await end
    assert ended.is_set() and places._value == web_pages.PAGES_AT_ONCE and setup.agent().rounds[0].status == ("cancelled" if how == "cancelled" else "error")
    assert list((setup.home / "providers/pi/launches").iterdir()) == []


@pytest.mark.asyncio
async def test_a_summary_gets_no_web_tools(web, tmp_path: Path) -> None:
    setup, _ = web
    await setup.reply("Hi")
    await setup.runner.wait(await setup.runner.compact(setup.project.id, "a" * 32))
    assert "no web search" in " ".join(calls(tmp_path)[-1]["argv"])


@pytest.mark.asyncio
@pytest.mark.parametrize("program", ["Pi", "srt"])
async def test_after_an_upgrade_the_whole_test_has_to_pass_again(web, tmp_path: Path, program: str) -> None:
    setup, _ = web
    found = setup.tools.versions
    setup.tools = replace(setup.tools, pi_version="99.0") if program == "Pi" else replace(setup.tools, srt_version="99.0")
    assert setup.tools.versions != found
    with pytest.raises(StorageError, match="has not been tested with the present settings and programs"):
        await setup.send(ASK)
    assert calls(tmp_path) == []


@pytest.mark.asyncio
async def test_a_turn_that_waited_goes_on_when_the_listener_is_gone(web, tmp_path: Path) -> None:
    setup, _ = web
    async with server_busy(setup):
        key = await setup.send(ASK)
        await waiting(setup)
        await setup.runner.mcp.stop()
    done = await setup.runner.wait(key)
    assert (done.status, done.error) == ("complete", None)
    assert len(done.warnings) == 1 and "tool listener is not running" in done.warnings[0]
    argv = " ".join(calls(tmp_path)[0]["argv"])
    assert "no web search" in argv and "mcp" not in argv and used(tmp_path) == []
    assert rules(tmp_path)["network"]["allowedDomains"] == ["192.168.1.10:8080"]


def after_the_launch(setup: Setup, *changes: Callable[[], Awaitable[None]]) -> list[object]:
    """One of `changes` happens after each launch is made, before Pi starts, as long as there are any. Gives all launches made."""

    launch, made = setup.runner.pi.launch, []

    async def then(*arguments: object, **more: object) -> object:
        made.append(await launch(*arguments, **more))
        if len(made) <= len(changes):
            await changes[len(made) - 1]()
        return made[-1]

    setup.runner.pi.launch = then
    return made


@pytest.mark.asyncio
async def test_a_web_step_that_fails_while_the_launch_is_made_costs_only_the_web(web, tmp_path: Path) -> None:
    setup, _ = web

    async def failed() -> None:
        pass_test(setup.home, SERVER, setup.tools, web=False)

    made = after_the_launch(setup, failed)
    done = await setup.reply(ASK)
    assert (done.status, done.error, len(made)) == ("complete", None, 2)
    assert len(done.warnings) == 1 and 'has not passed the step "Web tools"' in done.warnings[0]
    assert "no web search" in " ".join(calls(tmp_path)[0]["argv"]) and used(tmp_path) == []


@pytest.mark.asyncio
async def test_an_upgrade_while_the_launch_is_made_ends_the_turn(web, tmp_path: Path) -> None:
    setup, _ = web

    async def upgraded() -> None:
        setup.tools = replace(setup.tools, pi_version="99.0")

    after_the_launch(setup, upgraded)
    done = await setup.reply(ASK)
    assert done.status == "error" and "has not been tested with the present settings and programs" in done.error
    assert calls(tmp_path) == [] and list((setup.home / "providers/pi/launches").iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["step", "listener"])
async def test_an_upgrade_while_the_second_launch_is_made_ends_the_turn_too(web, tmp_path: Path, lost: str) -> None:
    setup, _ = web

    async def first() -> None:
        if lost == "step":
            pass_test(setup.home, SERVER, setup.tools, web=False)
        else:
            await setup.runner.mcp.stop()

    async def second() -> None:
        setup.tools = replace(setup.tools, pi_version="99.0")

    made = after_the_launch(setup, first, second)
    done = await setup.reply(ASK)
    assert done.status == "error" and "has not been tested with the present settings and programs" in done.error and len(made) == 2
    assert calls(tmp_path) == [] and list((setup.home / "providers/pi/launches").iterdir()) == [] and setup.runner.mcp._turns == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("on", [True, False])
async def test_an_upgrade_tested_while_the_launch_is_made_is_what_runs(web, tmp_path: Path, on: bool) -> None:
    setup, _ = web
    switch(setup, on=on)

    async def upgraded() -> None:
        setup.tools = replace(setup.tools, pi_version="99.0")
        pass_test(setup.home, SERVER, setup.tools, web=True)

    made = after_the_launch(setup, upgraded)
    done = await setup.reply(ASK)
    assert (done.status, done.error, done.warnings, len(made), len(calls(tmp_path))) == ("complete", None, [], 2, 1)
    assert len(used(tmp_path)) == on


@pytest.mark.asyncio
async def test_a_new_address_while_the_launch_is_made_is_used(web, tmp_path: Path) -> None:
    setup, _ = web
    moved = replace(SERVER, url="http://192.168.1.11:8080", on_change="continue")
    setup.save(replace(SERVER, on_change="continue"))

    async def elsewhere() -> None:
        setup.save(moved)
        pass_test(setup.home, moved, setup.tools, web=True)

    made = after_the_launch(setup, elsewhere)
    done = await setup.reply(ASK)
    assert (done.status, done.error, done.warnings, len(made)) == ("complete", None, [], 2)
    assert "192.168.1.11:8080" in rules(tmp_path)["network"]["allowedDomains"] and len(calls(tmp_path)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [True, False])
@pytest.mark.parametrize("again", [True, False])
async def test_a_listener_lost_while_the_launch_was_made_costs_only_the_web(web, tmp_path: Path, busy: bool, again: bool) -> None:
    setup, _ = web

    async def lost() -> None:
        await setup.runner.mcp.stop()
        if again:  # it is back, but this turn's address is not
            await setup.runner.mcp.start()

    made = after_the_launch(setup, lost)
    async with server_busy(setup) if busy else nullcontext():
        key = await setup.send(ASK)
        if busy:
            await waiting(setup)
    done = await setup.runner.wait(key)
    assert (done.status, done.error, len(made)) == ("complete", None, 2)
    argv, = (" ".join(call["argv"]) for call in calls(tmp_path))  # Pi was started once
    assert list((setup.home / "providers/pi/launches").iterdir()) == [] and setup.runner.mcp._turns == {}
    why = "stopped while this turn was prepared" if again else "is not running"
    assert len(done.warnings) == 1 and f"tool listener {why}" in done.warnings[0]
    assert "no web search" in argv and "mcp" not in argv and used(tmp_path) == []
    assert rules(tmp_path)["network"]["allowedDomains"] == ["192.168.1.10:8080"]


@pytest.mark.asyncio
@pytest.mark.parametrize("on", [True, False])
async def test_in_auto_agents_search_open_read_on_and_cite(web, tmp_path: Path, on: bool) -> None:
    setup, fake = web
    switch(setup, on=on)
    setup.store.create_session(pi_agent("Two", "b"))  # never has web access
    runner = setup.runner
    manager = AutoManager(registry=setup.registry, locks=runner.locks, settings=runner.settings, runner=runner)
    run = await manager.create(setup.project.id, topic=RESEARCH, participant_ids=["a" * 32, "b" * 32], agreement_policy="all_agree",
                               max_cycles=1, preparation_enabled=True)
    done = await wait_for_auto_terminal(manager, setup.project.id, run.id)
    assert done.status == "converged"
    texts = [" ".join(call["argv"]) for call in calls(tmp_path)]
    assert ["web_fetch" in text for text in texts] == [on, False, on, False]
    assert all(not item.warnings for agent in "ab" for item in setup.agent(agent).rounds)
    turns = used(tmp_path)
    assert len(turns) == (2 if on else 0) and researched(turns) and bool(fake.asked) is on
    for n in (1, 2):
        reply = (setup.store.rounds_dir("a" * 32) / f"round-{n:02d}.md").read_text()
        assert ("Source: http://site.test/long (8000 to 12500 of 12500)" in reply) is on


@pytest.mark.asyncio
async def test_an_auto_turn_that_lost_its_tools_keeps_a_true_record(web, tmp_path: Path) -> None:
    setup, _ = web
    setup.store.create_session(pi_agent("Two", "b"))
    runner = setup.runner
    manager = AutoManager(registry=setup.registry, locks=runner.locks, settings=runner.settings, runner=runner)
    async with server_busy(setup):
        run = await manager.create(setup.project.id, topic="Topic", participant_ids=["a" * 32, "b" * 32], agreement_policy="all_agree",
                                   max_cycles=1, preparation_enabled=False)
        await waiting(setup)
        system = setup.store.rounds_dir("a" * 32) / "round-01.system.md"
        assert "web_fetch" in system.read_text()
        await runner.mcp.stop()
    assert (await wait_for_auto_terminal(manager, setup.project.id, run.id)).status == "converged"
    assert "web_fetch" not in system.read_text() and "no web search" in system.read_text()
    assert "No web access in this turn" in setup.agent().rounds[0].warnings[0]


@asynccontextmanager
async def workflows(setup: Setup, **on: bool) -> AsyncIterator[Bench]:
    for name, letter in (("Ann", "1"), ("Bob", "2")):
        setup.store.create_session(pi_agent(name, letter, web_access=on[name]))
    manager = WorkflowManager(registry=setup.registry, locks=setup.runner.locks, settings=setup.runner.settings,
                              runner=setup.runner, backoff=lambda _attempt: 0.01)
    try:
        yield Bench(manager, None, setup.store, setup.home)
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_in_a_workflow_agents_search_open_read_on_and_cite(web, tmp_path: Path) -> None:
    setup, _ = web
    async with workflows(setup, Ann=True, Bob=False) as bench:
        await bench.manager.start(bench.project_id, definition(task("a", "debate"), task("b", agents=["Second"])), RESEARCH,
                                  {"Lead": "1" * 32, "Second": "2" * 32}, local=True)
        await bench.until(lambda run: run.status == "done")
        copies = {copy.workflow.source_id[0]: copy for copy in setup.store.list_workflow_sessions()}
        assert {letter: copy.web_access for letter, copy in copies.items()} == {"1": True, "2": False}
        turns, offered = used(tmp_path), ["web_fetch" in " ".join(call["argv"]) for call in calls(tmp_path)]
        assert len(turns) == offered.count(True) > 0 and False in offered and researched(turns)
        reply = (setup.store.rounds_dir(copies["1"].id) / "round-01.md").read_text()
        assert "Source: http://site.test/long (8000 to 12500 of 12500)" in reply


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [True, False])
async def test_a_workflow_turn_that_waits_follows_the_switch_off_but_never_on(web, tmp_path: Path, first: bool) -> None:
    setup, _ = web
    async with workflows(setup, Ann=first, Bob=False) as bench:
        async with server_busy(setup):
            await bench.start(definition(task("a")))
            await waiting(setup)
            switch(setup, "1", not first)
        await bench.until(lambda run: run.status == "done")
        copy, = setup.store.list_workflow_sessions()
        assert not copy.web_access and used(tmp_path) == []
        argv = " ".join(calls(tmp_path)[0]["argv"])
        assert "no web search" in argv and "mcp" not in argv
        assert ["switched off" in item for item in copy.rounds[0].warnings] == ([True] if first else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["launch", "result"])
async def test_a_switch_off_at_the_last_moment_holds_and_survives_a_damaged_file(web, tmp_path: Path, when: str) -> None:
    setup, _ = web
    async with workflows(setup, Ann=True, Bob=False) as bench:
        async def off() -> None:
            if when == "launch":
                switch(setup, "1", False)

        made, ready = after_the_launch(setup, off), setup.runner.pi.ready

        def then_off(config: SessionConfig) -> object:  # while the test result is read once more
            found = ready(config)
            if when == "result" and len(made) == 1:
                switch(setup, "1", False)
            return found

        setup.runner.pi.ready = then_off
        await bench.start(definition(task("a")))
        await bench.until(lambda run: run.status == "done")
        copy, = setup.store.list_workflow_sessions()
        assert not copy.web_access and used(tmp_path) == [] and len(made) == 2
        argv, = (" ".join(call["argv"]) for call in calls(tmp_path))
        assert "no web search" in argv and "mcp" not in argv and ["switched off" in item for item in copy.rounds[0].warnings] == [True]


@pytest.mark.asyncio
async def test_a_copy_that_lost_web_access_does_not_get_it_back_from_its_backup(web) -> None:
    setup, _ = web
    async with workflows(setup, Ann=True, Bob=False) as bench:
        await bench.start(definition(task("a")))
        await bench.until(lambda run: run.status == "done")
        copy, = setup.store.list_workflow_sessions()
        assert copy.web_access
        switch(setup, "1", False)
        assert bench.manager._follow_web(setup.store, copy)
        file = next(setup.store.root.glob(f"**/{setup.store.rounds_dir(copy.id).parent.name}/config.json"))
        file.write_text("{")
        assert setup.store.load_session(copy.id).web_access is False


def test_an_agents_file_names_the_switch_only_when_it_is_on() -> None:
    assert "web_access" not in pi_agent().to_dict()
    assert SessionConfig.from_dict(pi_agent(web_access=True).to_dict()).web_access
    assert "web_access" not in json.dumps(pi_agent().to_dict())


@pytest.mark.parametrize(("tool", "arguments", "shown"), [
    ("mcp__delibra__web_search", {"query": " a\n b" + "c" * 380 + " END"}, "Searching the web: a b" + "c" * 380 + " END"), ("mcp__delibra__web_fetch", {"url": "https://site.test/x?y"}, "Reading site.test"),
    ("mcp__delibra__web_fetch", {"url": 3}, "Reading a web page"), ("mcp__delibra__web_fetch", None, "Reading a web page"),
    ("grep", {"pattern": "x"}, "Working with files")])
def test_the_page_says_what_a_tool_does(tool: str, arguments: object, shown: str) -> None:
    event, = PiReader().feed(json.dumps({"type": "tool_execution_start", "toolName": tool, "args": arguments}))
    assert (event.kind, event.text) == ("progress", shown)


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["alpha\tbeta", "alpha\rbeta", " alpha \x01 beta\n", "al\x00pha\x1cbeta", "\u3000alpha\u2028beta"])
async def test_what_is_shown_of_a_search_is_what_is_sent(web, query: str) -> None:
    event, = PiReader().feed(json.dumps({"type": "tool_execution_start", "toolName": "mcp__delibra__web_search", "args": {"query": query}}))
    setup, fake = web
    await setup.runner.web.search(query)
    sent = fake.asked[0][1]["query"]
    assert event.text == f"Searching the web: {sent}" == "Searching the web: alpha beta"


def test_pis_options_and_note_name_the_same_tools() -> None:
    offered = pi_arguments(thinking="low", web=True)
    names = offered[offered.index("--tools") + 1].split(",")
    assert all(name in turn_note(32_768, True) for name in names)
    assert [item for item in offered if item not in pi_arguments(thinking="low")] == [",".join(names), "-e", "builtin:mcp"]


# --- The server test ---------------------------------------------------------------------------

PI = '''#!%s
import json, pathlib, re, sys, urllib.request
prompt, argv = sys.stdin.read(), sys.argv
def say(**event): print(json.dumps(event))
session = pathlib.Path(argv[argv.index("--session-dir") + 1]) / "s"
file = pathlib.Path(argv[argv.index("--agent-dir") + 1], "mcp.json")
if "Remember the number" in prompt:
    session.write_text(re.search(r"number (\\d+)", prompt)[1])
    text = pathlib.Path("notes.txt").read_text().split()[-1]
    pathlib.Path("answer.txt").write_text(text)
    for name in ("grep", "read", "write"): say(type="tool_execution_end", toolName=name, isError=False)
elif file.exists():
    url = json.loads(file.read_text())["mcpServers"]["delibra"]["url"]
    def use(name, **arguments):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {"request_id": name, **arguments}}}
        return json.load(urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode())))["result"]["structuredContent"]
    text = "No idea"
    if %r:
        address = use("web_search", query="x")["results"].split("URL: ")[1]
        text = use("web_fetch", url=address)["text"].split()[-1]
else:
    text = session.read_text()
say(type="message_end", message={"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": text}]})
say(type="agent_settled", aborted=False)
'''


@pytest.mark.asyncio
@pytest.mark.parametrize(("works", "listening"), [(True, True), (False, True), (True, False)])
async def test_the_server_test_also_tries_the_web_tools(tmp_path: Path, monkeypatch, works: bool, listening: bool) -> None:
    async def fine(*_args: object) -> Step:
        return Step("Sandbox", True)

    monkeypatch.setattr(pi_server_test, "sandbox_check", fine)
    monkeypatch.setattr(pi_server_test.platform, "system", lambda: "Darwin")
    (tmp_path / "d").mkdir()
    service = McpService()
    if listening:
        await service.start()
    try:
        record = await pi_server_test.test_server(
            tmp_path / "d", SERVER, lambda: (), find=lambda: fake_tools(tmp_path, pi=PI % (sys.executable, works)), mcp=service)
        assert service._turns == {}
    finally:
        await service.stop()
    assert [step.name for step in record.steps] == [*STEPS, WEB_STEP]
    assert record.passed and record.web is (works and listening)
    if not listening:
        assert record.steps[-1].detail == ("Delibra's tool listener is not running; restart Delibra and test again. Agents can work, "
                                           "but without web access")
    elif not works:
        assert record.steps[-1].detail == "The model did not use web_search or web_fetch. Agents can work, but without web access"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [OSError("disk full"), PiUnavailable("gone"), None])
async def test_a_failure_of_the_web_step_alone_leaves_agents_usable(tmp_path: Path, monkeypatch, failure: Exception | None) -> None:
    async def fine(*_args: object) -> Step:
        return Step("Sandbox", True)

    def prepare(*arguments: object, tools_url: str = "", **more: object) -> object:
        if tools_url:
            raise failure or asyncio.CancelledError
        return real(*arguments, tools_url=tools_url, **more)

    real = pi_server_test.prepare
    monkeypatch.setattr(pi_server_test, "sandbox_check", fine)
    monkeypatch.setattr(pi_server_test, "prepare", prepare)
    monkeypatch.setattr(pi_server_test.platform, "system", lambda: "Darwin")
    (tmp_path / "d").mkdir()
    service = McpService()
    await service.start()
    try:
        test = pi_server_test.test_server(
            tmp_path / "d", SERVER, lambda: (), find=lambda: fake_tools(tmp_path, pi=PI % (sys.executable, True)), mcp=service)
        if failure is None:
            with pytest.raises(asyncio.CancelledError):
                await test
        else:
            record = await test
            assert record.passed and not record.web and record.steps[-1].name == WEB_STEP and str(failure) in record.steps[-1].detail
        assert service._turns == {} and list((tmp_path / "d/providers/pi/launches").iterdir()) == []
    finally:
        await service.stop()


@pytest.mark.parametrize(("steps", "passed", "web"), [
    ((*STEPS,), True, False), ((*STEPS, WEB_STEP), True, True), ((WEB_STEP,), False, False), ((*STEPS[:-1], WEB_STEP), False, False), ((), False, False)])
def test_a_result_counts_by_its_steps(steps: tuple[str, ...], passed: bool, web: bool) -> None:
    record = Record("m", "", "", "", "", tuple(Step(name, True) for name in steps))
    assert (record.passed, record.web) == (passed, web)
