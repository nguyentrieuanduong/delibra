"""From an empty Delibra to a finished workflow on the user's own model server, by the pages alone."""

from __future__ import annotations

from collections.abc import Iterator
from functools import partial
import os
from pathlib import Path
import shutil
import sys
import threading
import time
from typing import Any

from playwright.sync_api import expect
import pytest
import uvicorn

from app import pi_check, pi_server_test, platform_support
from app.config import Settings
from app.main import create_app
from app.model_servers import ModelServer, save_server
from app.models import AutoParticipant
from app.pi_check import Step
from app.storage import ProjectStore
from tests.pi_agents import pi_agent
from tests.scripted_model import model_server
from tests.test_auto_storage import create_numeric_auto_run
from tests.test_pi_sandbox import fake_tools

# Pi's part in it, for a machine without Pi: ask the server, use the tools it names, keep the chat in the session file.
PI = f"#!{sys.executable}\n" + '''import json, pathlib, sys, urllib.request
prompt, a = sys.stdin.read(), sys.argv
def option(name): return a[a.index(name) + 1] if name in a else None
def say(**event): print(json.dumps(event), flush=True)
provider = json.loads(pathlib.Path(option("--agent-dir"), "models.json").read_text())["providers"]["server"]
session, folder = option("--session-id") or "none", option("--session-dir")
file = next(iter(pathlib.Path(folder).glob(f"*_{session}.jsonl")), pathlib.Path(folder, f"2026_{session}.jsonl")) if folder else None
messages = [json.loads(line)["message"] for line in file.read_text().splitlines()[1:]] if file and file.exists() else []
messages.append({"role": "user", "content": prompt})
def use(name, given):
    if name == "grep":
        return "\\n".join(f"{item}: {item.read_text()}" for item in pathlib.Path(given["path"]).glob("*.txt") if given["pattern"] in item.read_text())
    return pathlib.Path(given["path"]).read_text() if name == "read" else str(pathlib.Path(given["path"]).write_text(given["content"]))
say(type="session", id=session)
while True:
    asked = urllib.request.Request(provider["baseUrl"] + "/chat/completions", json.dumps({"model": option("--model"), "messages": messages}).encode())
    message = {"role": "assistant"}
    for line in urllib.request.urlopen(asked).read().decode().splitlines():
        if line.startswith("data: {"):
            for choice in json.loads(line[6:])["choices"]:
                message |= choice["delta"]
    messages.append(message)
    if "tool_calls" not in message:
        break
    call = message["tool_calls"][0]
    messages.append({"role": "tool", "tool_call_id": call["id"], "content": use(call["function"]["name"], json.loads(call["function"]["arguments"]))})
    say(type="tool_execution_end", toolName=call["function"]["name"], isError=False)
if file:
    lines = [{"type": "session", "id": session, "cwd": str(pathlib.Path.cwd())}, *({"type": "message", "message": item} for item in messages)]
    file.write_text("".join(json.dumps(line) + "\\n" for line in lines))
say(type="message_end", message={"role": "assistant", "content": [{"type": "text", "text": message["content"]}], "stopReason": "stop",
                                 "usage": {"input": 100, "output": 5, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 105}})
say(type="agent_settled", aborted=False)
'''
with_pi = pytest.mark.skipif(sys.platform != "darwin" or shutil.which("srt") is None or shutil.which("pi") is None,
                             reason="needs macOS with srt and Pi")


@pytest.fixture
def empty(monkeypatch, request: pytest.FixtureRequest) -> Iterator[tuple[str, Any, Path]]:
    """A Delibra that has never been used, with the installed Pi and srt or with doubles. Not in tmp_path: srt's rules
    are for a folder inside the user's home."""

    root = Path(__file__).resolve().parents[2] / "tmp" / f"pi-pages-{os.getpid()}"
    (root / "project").mkdir(parents=True)
    app = create_app(settings_override=Settings(home=root / "home", run_timeout=60),
                     provider_commands={"claude": str(root / "missing"), "codex": str(root / "missing")})
    if request.param == "double":
        tools = fake_tools(root, pi=PI)

        async def fine(*_args: object) -> Step:
            return Step("Sandbox", True)

        monkeypatch.setattr(platform_support, "current_system", lambda: "darwin")
        monkeypatch.setattr(pi_server_test.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(pi_server_test, "sandbox_check", fine)
        monkeypatch.setattr(pi_server_test, "find_tools", lambda: tools)
        app.state.run_model_server_test = partial(pi_server_test.test_server, find=lambda: tools)
    else:
        for name in ("OTHER_HOST", "OTHER_ADDRESS"):
            monkeypatch.setattr(pi_check, name, "http://127.0.0.1:1/")  # tests stay off the network
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        until = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < until, "the server did not start"
            time.sleep(0.05)
        if request.param == "double":
            app.state.manager.pi._find = lambda: tools
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}", app, root
    finally:
        server.should_exit = True
        thread.join(10)
        shutil.rmtree(root)


@pytest.mark.browser
@pytest.mark.parametrize("empty", ["double", pytest.param("installed", marks=with_pi)], indirect=True)
def test_everything_is_set_up_and_used_through_the_pages(empty: tuple[str, Any, Path], page: Any) -> None:
    (base, app, root), popups = empty, []
    page.on("dialog", lambda dialog: (popups.append(dialog.message), dialog.accept()))
    page.set_default_timeout(20_000)
    with model_server() as (address, requests):
        page.goto(base)
        page.get_by_text("Register project").first.click()
        page.get_by_label("Name", exact=True).fill("Demo")
        page.get_by_label("Absolute directory path").fill(str(root / "project"))
        page.get_by_role("button", name="Register project").click()
        store = ProjectStore(app.state.registry.list_projects()[0])

        page.goto(f"{base}/settings/agents")
        servers = page.locator("[aria-labelledby=model-servers-heading]")
        for label, value in (("Name", "Home"), ("Address", address), ("Default model", "demo"), ("Context size (tokens)", "32768")):
            servers.get_by_label(label, exact=True).fill(value)
        servers.get_by_role("button", name="Save server").last.click()
        servers.get_by_role("button", name="Test server").click()
        expect(servers.locator("strong")).to_have_text("Test passed", timeout=60_000)

        page.goto(f"{base}/projects/Demo/chat")
        for number, name in enumerate(("Ann", "Bob"), start=1):
            form = page.locator("#agent-sidebar form[data-session-config-form]").first
            if not form.is_visible():
                page.locator("#agent-sidebar summary", has_text="Create agent").click()
            form.locator("[name=name]").fill(name)
            form.locator("[name=agent]").select_option(label="Pi · Home")
            form.get_by_role("button", name="Create agent").click()
            expect(page.locator("#agent-sidebar .agent-card")).to_have_count(number)

        page.goto(f"{base}/projects/Demo/chat")
        for number in (1, 2):  # the second goes on in Pi's own session
            page.locator("#chat-composer-prompt").fill("Hello")
            page.locator("#chat-composer button[type=submit]").first.click()
            expect(page.locator(".output:visible", has_text=f"Messages from you: {number}.")).to_have_count(1, timeout=15_000)
        expect(page.locator("#chat-composer-prompt")).to_be_enabled()

        page.locator("[data-auto-open]").click()
        setup = page.locator("[data-auto-setup-dialog]")
        setup.locator("[name=topic]").fill("Which tool?")
        setup.locator("form button[type=submit]").click()
        expect(page.locator("#auto-status h2")).to_contain_text("Auto 1 · converged", timeout=30_000)

        page.goto(f"{base}/settings/workflows")
        page.get_by_label("New workflow").fill("Mine")
        page.get_by_role("button", name="Create").click()
        page.goto(f"{base}/projects/Demo/workflows")
        page.locator("[name=workflow]").first.select_option(label="Mine")
        page.get_by_label("Topic").fill("Which tool?")
        page.get_by_role("button", name="Start workflow").click()
        expect(page.locator("#workflow-status")).to_contain_text("Finished", timeout=30_000)

        assert popups == [] and {request["model"] for request in requests} == {"demo"}
        agents = store.list_sessions()
        assert {(agent.agent, agent.server_url) for agent in agents} == {("pi", address)}
        assert [item.status for item in agents[0].rounds][:2] == ["complete"] * 2 and agents[0].rounds[1].warnings == []
        assert store.list_workflow_sessions() and list((root / "home/providers/pi/launches").iterdir()) == []


@pytest.mark.browser
@pytest.mark.parametrize("empty", ["double"], indirect=True)
def test_agreeing_in_the_auto_history_takes_the_question_away(empty: tuple[str, Any, Path], page: Any) -> None:
    base, app, root = empty
    server = ModelServer("server-" + "a" * 32, "Home", "http://127.0.0.1:9/v1", "demo", context=32_768)
    save_server(root / "home", server)
    store = ProjectStore(app.state.registry.register("Demo", root / "project"))
    agent = pi_agent("Ann", server_url="http://127.0.0.1:10/v1")
    both = [agent, pi_agent("Bob", "b", agent="claude", server="")]
    for item in both:
        store.create_session(item)
    record = create_numeric_auto_run(store, number=1, auto_id="a" * 32)
    record.status, record.terminal_reason, record.finished_at = "stopped", "Stopped", "2026-07-19T00:01:00Z"
    record.participants = [AutoParticipant.of(item) for item in both]
    store.save_auto_run(record)
    page.goto(f"{base}/projects/Demo/chat")
    form = page.locator("#agent-sidebar form[data-session-config-form]").first
    page.locator("#agent-sidebar summary", has_text="Create agent").click()
    expect(form.locator("[name=model]")).to_have_attribute("placeholder", "CLI default")
    form.locator("[name=agent]").select_option(label="Pi · Home")
    expect(form.locator("[name=model]")).to_have_attribute("placeholder", "The server's model")

    page.locator("#auto-history-index button").click()
    history = page.locator("#auto-history-view")
    history.locator(".auto-resume summary").click()
    history.get_by_role("button", name="Continue here").click()
    expect(page.get_by_role("button", name="Continue here")).to_have_count(0)  # also on the agent and under Auto's status
    assert store.load_auto_run(record.id).participants[0].server_url == store.load_session(agent.id).server_url == server.url
