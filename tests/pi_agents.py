"""A model server and a Pi that needs neither: the double for turns of Pi agents. What it does is in the prompt."""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import sys

from app import platform_support
from app.agents.pi import PiAdapter
from app.config import Settings
from app.model_servers import ModelServer, save_server
from app.models import SessionConfig
from app.pi_check import Step
from app.pi_sandbox import PiTools
from app.pi_server_test import STEPS, WEB_STEP, TestRecord, fingerprint, save_record, system_version
from app.pi_turns import PiTurns
from app.runner import RunManager
from app.storage import LockCoordinator, ProjectStore, RegistryStore, utc_now
from tests.test_pi_sandbox import SERVER, fake_tools

# Keeps the rules of every launch beside itself, then runs the command without a sandbox.
SRT = '''import json, os, sys
a = sys.argv
with open(a[a.index("--settings") + 1]) as rules, open(os.path.join(os.path.dirname(a[0]), "rules.jsonl"), "a") as kept:
    kept.write(json.dumps(json.load(rules)) + "\\n")
rest = a[a.index("--", 1) + 1:]
os.execv(rest[0], rest)
'''
PI = f"#!{sys.executable}\n" + '''import json, os, pathlib, re, sys, time
prompt, a = sys.stdin.read(), sys.argv
def option(name): return a[a.index(name) + 1] if name in a else None
def say(**event): print(json.dumps(event), flush=True)
here = pathlib.Path(__file__).parent
with (here / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps({"prompt": prompt, "argv": a, "cwd": os.getcwd()}) + "\\n")
session, folder = option("--session-id"), option("--session-dir")
known = False
if folder and session:
    known = any(pathlib.Path(folder).glob(f"*_{session}.jsonl"))
    if not known:
        pathlib.Path(folder, f"2026_{session}.jsonl").write_text(json.dumps({"type": "session", "id": session, "cwd": os.getcwd()}) + "\\n")
say(type="session", id=session or "none")
say(type="agent_start")
if "HOLD" in prompt:
    while not (here / "go").exists():
        time.sleep(0.02)
web = pathlib.Path(option("--agent-dir"), "mcp.json")
if web.exists():
    import urllib.request
    url = json.loads(web.read_text())["mcpServers"]["delibra"]["url"]
    def ask(method, **params):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        request = urllib.request.Request(url, body, {"Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(request, timeout=30))["result"]
    ask("initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "pi", "version": "1"})
    offered = [item["name"] for item in ask("tools/list")["tools"]]
    found = []
    # An Auto or workflow prompt names the file that holds the topic.
    texts = [prompt, *(pathlib.Path(name).read_text() for name in re.findall(r"[^\\s`]+\\.md", prompt) if pathlib.Path(name).is_file())]
    lines = dict.fromkeys(line.strip("> ") for text in texts for line in text.splitlines() if line.strip("> ").startswith("WEB "))
    for n, line in enumerate(lines):
        name, arguments = line[4:].split(" ", 1)
        arguments = json.loads(arguments)
        say(type="tool_execution_start", toolName="mcp__delibra__" + name, args=arguments)
        result = ask("tools/call", name=name, arguments={"request_id": f"r{n}", **arguments})
        found.append(result["structuredContent"])
        say(type="tool_execution_end", toolName="mcp__delibra__" + name, isError=result["isError"])
    with (here / "web.jsonl").open("a") as kept:
        kept.write(json.dumps({"url": url, "offered": offered, "found": found}) + "\\n")
text = ("continued" if known else "new chat") + (" word" * 500 if "LONG" in prompt else "")
if web.exists():
    text += "".join(f"\\nSource: {item['url']} ({item['characters']})" for item in found if "url" in item)
if "Converged" in prompt + " ".join(a):  # an Auto turn, whose rules ask for it
    text += "\\n\\nNot converged" if (here / "no-summary").exists() else "\\n\\nConverged"
say(type="message_update", assistantMessageEvent={"type": "text_delta", "delta": text})
usage = {"input": 10, "output": 5, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 15}
if "auto-context.md" in prompt and "ummar" in prompt and (here / "no-summary").exists():
    say(type="message_end", message={"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "the server is full", "usage": usage})
elif "FAIL" in prompt:
    say(type="message_end", message={"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "429 rate limit, please login", "usage": usage})
else:
    say(type="message_end", message={"role": "assistant", "content": [{"type": "text", "text": text}], "stopReason": "stop", "usage": usage})
say(type="agent_settled", aborted=False)
'''


def pass_test(home: Path, server: ModelServer, tools: PiTools, *, ok: bool = True, web: bool | None = None) -> None:
    save_record(home, server.id, TestRecord(server.model, fingerprint(server), tools.versions, system_version(), utc_now(),
                                            (*(Step(name, ok, "") for name in STEPS),
                                             *([Step(WEB_STEP, web, "")] if web is not None else []))))


def installed_pi(tmp_path: Path, monkeypatch) -> PiTools:
    monkeypatch.setattr(platform_support, "current_system", lambda: "darwin")
    return fake_tools(tmp_path, SRT, PI)


def pi_agent(name: str = "Pia", letter: str = "a", **more: object) -> SessionConfig:
    return SessionConfig(**{"id": letter * 32, "name": name, "agent": "pi", "model": "", "effort": "medium", "role_instructions": "Role",
                            "cli_session_id": None, "status": "idle", "created_at": "2026-07-17T00:00:00Z", "rounds": [],
                            "server": SERVER.id, **more})


def calls(tmp_path: Path) -> list[dict]:
    file = tmp_path / "tools/calls.jsonl"
    return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []


def rules(tmp_path: Path, launch: int = -1) -> dict:
    return json.loads((tmp_path / "tools/rules.jsonl").read_text().splitlines()[launch])


def closed_files(tmp_path: Path, launch: int = -1) -> list[str]:
    """Files inside .delibra that the turn's texts name, as Pi would find them, and its sandbox keeps from it."""

    call, project = calls(tmp_path)[launch], tmp_path / "project"
    texts = [call["prompt"], *call["argv"], *(file.read_text() for file in Path(call["cwd"], "inputs").rglob("*.md"))]
    files = [file for file in (project / ".delibra").rglob("*") if file.is_file()]
    named = [file for file in files if any(str(file.relative_to(project)) in text for text in texts)]
    allowed = [Path(item) for item in rules(tmp_path, launch)["filesystem"]["allowRead"] if item != str(project)]
    return sorted(str(file.relative_to(project)) for file in named
                  if not any(item in (file, *file.parents) for item in allowed))


class Setup:
    """A project with one Pi agent, whose server passed its test."""

    def __init__(self, tmp_path: Path, monkeypatch, *, server: ModelServer = SERVER, adapters: Callable | None = None,
                 tools: PiTools | None = None) -> None:
        self.tmp_path, self.home, self.server = tmp_path, tmp_path / "home", server
        self.registry = RegistryStore(self.home)
        (tmp_path / "project").mkdir()
        self.project = self.registry.register("P", tmp_path / "project")
        self.store = ProjectStore(self.project)
        self.tools = tools or installed_pi(tmp_path, monkeypatch)
        self.save(server)
        pass_test(self.home, server, self.tools)
        self.config = pi_agent()
        self.store.create_session(self.config)
        self.runner = RunManager(
            registry=self.registry, locks=LockCoordinator(), settings=Settings(home=self.home, run_timeout=20),
            adapter_factory=lambda config: PiAdapter() if config.agent == "pi" else adapters(config),
            codex_executable="/missing/codex")
        self.runner.pi = PiTurns(self.home, self.registry, find=lambda: self.tools, tools_up=lambda: (
            self.runner.mcp is not None and self.runner.mcp.available))

    def save(self, server: ModelServer) -> None:
        save_server(self.home, server)

    def agent(self, letter: str = "a") -> SessionConfig:
        return self.store.load_session(letter * 32)

    async def send(self, prompt: str, letter: str = "a", **more: object):
        return await self.runner.start(self.project.id, letter * 32, prompt, **more)

    async def reply(self, prompt: str, letter: str = "a", **more: object):
        return await self.runner.wait(await self.send(prompt, letter, **more))
