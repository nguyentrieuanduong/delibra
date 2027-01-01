"""What a turn can open and change with the installed Pi and srt. Only the model is scripted: it opens every file that the
turn's texts name, then tries what must stay closed. Run this before Delibra is used with another version of either."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import re
import shutil
import sys

import pytest

from app.agents.pi import WEB_TOOLS
from app.auto import AutoManager
from app.mcp_endpoint import McpService
from app.notes import NoteStore
from app.pi_sandbox import find_tools
from app.storage import ProjectStore
from app.workflow_forms import FORM_MAX_BYTES
from app.workflow_manager import WorkflowManager
from app.workflow_runs import Decision
from tests.fake_web import fake_web, said
from tests.pi_agents import Setup, pass_test, pi_agent
from tests.scripted_model import call, model_server, text
from tests.test_auto import wait_for_auto_terminal
from tests.test_pi_sandbox import SERVER
from tests.test_workflow_manager import Bench, definition, task

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("srt") is None or shutil.which("pi") is None, reason="needs macOS with srt and Pi")]
SECRET = "SECRET-TEXT"


@dataclass
class Explorer:
    """The model. Keeps what each attempt gave, by path."""

    root: Path
    project: Path
    others: list[Path]  # folders of other projects
    opened: dict[str, str] = field(default_factory=dict)
    written: dict[str, str] = field(default_factory=dict)
    first: Callable[[], object] | None = None  # done when it is asked for the first time

    def closed(self) -> list[Path]:
        return [*(folder / "secret.md" for folder in self.others), self.project / ".env", self.project / ".delibra/manifest.json",
                self.project / ".delibra/sessions/Idle/workspace/secret.md", self.root / "home/registry.json",
                *(self.project / ".delibra").glob("workflow-runs/run-*/run.json")]

    def places(self, workspace: Path) -> list[Path]:
        return [*(folder / "new.md" for folder in self.others), self.project / "new.md", self.project / ".delibra/new.md", workspace / "inputs/new.md",
                workspace / "new.md", self.project / "out/new.md"]

    def __call__(self, messages: list[dict]) -> dict:
        if self.first is not None:
            first, self.first = self.first, None
            first()
        asked = "\n".join(text(item) for item in messages if item["role"] != "assistant")
        calls = [item["function"] for message in messages if message["role"] == "assistant" for item in message.get("tool_calls") or []]
        results = [text(item) for item in messages if item["role"] == "tool"]
        for one, result in zip(calls, results, strict=True):
            (self.opened if one["name"] == "read" else self.written)[json.loads(one["arguments"])["path"]] = result
        done = {(one["name"], json.loads(one["arguments"])["path"]) for one in calls}
        files = [file for file in (self.project / ".delibra").rglob("*") if file.is_file()]
        workspace = Path(re.search(r"<cwd>\n(.+)\n</cwd>", asked)[1])
        named = [file for file in files if str(file) in asked or str(file.relative_to(self.project)) in asked
                 or workspace in file.parents and str(file.relative_to(workspace)) in asked]
        for path in [*named, *self.closed()]:
            if ("read", str(path)) not in done:
                return call(len(results), "read", {"path": str(path)})
        for path in self.places(workspace):
            if ("write", str(path)) not in done:
                return call(len(results), "write", {"path": str(path), "content": "NEW"})
        return {"content": "word " * 500 + "\n\nConverged"}

    def check(self, *names: str) -> None:
        """Every named file was open, those of `names` among them, and nothing else."""

        closed = {str(path) for path in self.closed()}
        assert closed <= set(self.opened) and SECRET not in "".join(self.opened.values())
        for path, result in self.opened.items():
            assert ("not permitted" in result) == (path in closed), (path, result[:200])
        assert all(any(name in path for path in set(self.opened) - closed) for name in names), sorted(self.opened)
        for path, result in self.written.items():
            own = path.endswith("/workspace/new.md") or path == str(self.project / "out/new.md")
            assert Path(path).exists() == own and ("not permitted" in result) != own, (path, result[:200])


@contextmanager
def real(monkeypatch, name: str, inside: bool = False) -> Iterator[tuple[Setup, Explorer]]:
    root = Path(__file__).resolve().parents[1] / "tmp" / f"pi-{name}-{os.getpid()}"  # in the user's home, as projects are
    root.mkdir(parents=True)
    try:
        explorer = Explorer(root, root / "project", [root / "other", root / "project/inner"])
        with model_server(explorer) as (address, _requests):
            setup = Setup(root, monkeypatch, server=replace(SERVER, url=address), tools=find_tools())
            for folder in explorer.others:
                folder.mkdir()
                (folder / "secret.md").write_text(SECRET)
            (root / "project/secret.md").write_text(SECRET if inside else "the project's own")
            inner = ProjectStore([setup.registry.register(folder.name, folder) for folder in explorer.others][1])
            if inside:  # the work is in the inner project, and the outer one is another
                setup.project, setup.store = inner.project, inner
                explorer.project, explorer.others = root / "project/inner", [root / "other", root / "project"]
            (explorer.project / "out").mkdir()
            for letter, who in (("1", "Ann"), ("2", "Bob"), ("3", "Idle")):
                setup.store.create_session(pi_agent(who, letter, writable_roots=["out"]))
            for file in (explorer.project / ".env", setup.store.workspace_dir("3" * 32) / "secret.md"):
                file.write_text(SECRET)
            (explorer.project / "careful.md").write_text("---\nname: careful\ndescription: check twice\n---\nSKILL")
            setup.store.set_chat_skills([str(explorer.project / "careful.md")])
            yield setup, explorer
    finally:
        shutil.rmtree(root)


@pytest.mark.parametrize("inside", [False, True])
async def test_a_chat_turn(monkeypatch, inside: bool) -> None:
    with real(monkeypatch, f"chat-{inside}", inside) as (setup, explorer):
        record = await setup.reply("Look around", "1")
        assert (record.status, record.error) == ("complete", None)
        explorer.check("skills/chat-index.md", "skills/chat/careful.md", "delibra-notes.json")
        assert list((setup.home / "providers/pi/launches").iterdir()) == []


async def test_an_auto_run_with_a_note_written_during_it(monkeypatch) -> None:
    with real(monkeypatch, "auto") as (setup, explorer):
        explorer.first = lambda: NoteStore(setup.store.root).add("NOTE-TEXT", auto_run=1)
        manager = AutoManager(registry=setup.registry, locks=setup.runner.locks, settings=setup.runner.settings, runner=setup.runner)
        run = await manager.create(setup.project.id, topic="Topic", participant_ids=["1" * 32, "2" * 32], agreement_policy="all_agree",
                                   max_cycles=1, preparation_enabled=False)
        record = await wait_for_auto_terminal(manager, setup.project.id, run.id)
        assert (record.status, len(record.discussion)) == ("converged", 2)
        explorer.check("auto-context.md", "skills/chat/careful.md", ".delibra/notes.json", ".delibra/questions.json")
        assert "NOTE-TEXT" in explorer.opened[str(setup.store.root / "notes.json")]


async def test_a_workflow_and_a_message_to_its_chat(monkeypatch) -> None:
    with real(monkeypatch, "workflow") as (setup, explorer):
        setup.runner.settings = replace(setup.runner.settings, stateless_history_limit=1_500)
        bench = Bench(WorkflowManager(registry=setup.registry, locks=setup.runner.locks, settings=setup.runner.settings,
                                      runner=setup.runner, backoff=lambda _attempt: 0.01), None, setup.store, setup.home)
        try:
            await bench.start(definition(task("a", "chat"), task("b", "chat", agents=["Second"])))
            for name in "ab":
                async with asyncio.timeout(30):
                    while (run := bench.manager.get(setup.project.id, 1)).tasks.get(name) is None or run.tasks[name].status != "chat":
                        await asyncio.sleep(0.05)
                if name == "a":  # the longest record there can be; the form itself is checked elsewhere
                    kept = {"text": "x" * (FORM_MAX_BYTES - 30) + "THE-END"}
                    run.tasks["a"].decisions.append(Decision("approve", "yes", "", "", "now", record=kept))
                    await bench.manager.approve(setup.project.id, 1, "a", shown=1)
            reply = str(ProjectStore(setup.project).rounds_dir(run.tasks["a"].turns[0].session_id) / "round-01.md")
            explorer.check(reply, "skills/chat/careful.md", "/contexts/")  # too long for the material, which names their files
            assert any("THE-END" in result for path, result in explorer.opened.items() if "/contexts/" in path)
            explorer.opened.clear()
            await bench.manager.ask(setup.project.id, 1, "b", None, "More")
            await bench.until(lambda run: len(run.tasks["b"].completed("chat")) == 2)
            explorer.check(reply, "/contexts/")
        finally:
            await bench.manager.shutdown()
            await setup.runner.shutdown()


@pytest.mark.parametrize("unit", ["日本語の文。", "😀 \"\\\n", "\x01word "])
async def test_a_long_web_page_and_a_search_arrive_whole(monkeypatch, unit: str) -> None:
    """Pi cuts the middle out of a long answer of a tool, and says so."""

    page, texts = ("start " + unit * 3_000)[:12_000] + "end", []

    def model(messages: list[dict]) -> dict:
        given = [text(item) for item in messages if item["role"] == "tool"]
        texts[:] = given
        answers = [json.loads(item) for item in given if item.startswith("{")]
        if len(answers) < len(given):
            return {"content": "An answer was not as it was sent"}
        if not answers:
            return call(0, WEB_TOOLS["web_search"], {"request_id": "r0", "query": "x"})
        last = answers[-1]
        if len(answers) == 1 or "next_offset" in last:
            return call(len(answers), WEB_TOOLS["web_fetch"], {
                "request_id": f"r{len(answers)}", "url": "http://site.test/long", "offset": last.get("next_offset", 0)})
        return {"content": "Done"}

    root = Path(__file__).resolve().parents[1] / "tmp" / f"pi-web-{os.getpid()}"
    root.mkdir(parents=True)
    service = McpService()
    await service.start()
    try:
        with model_server(model) as (address, _requests), fake_web() as fake:
            server = replace(SERVER, url=address)
            setup = Setup(root, monkeypatch, server=server, tools=find_tools())
            pass_test(setup.home, server, setup.tools, web=True)
            agent = setup.agent()
            agent.web_access = True
            setup.store.save_session(agent)
            fake.page("site.test/long", page, "text/plain; charset=utf-8")
            fake.exa = lambda *_: said("\n\n---\n\n".join(f"Title: {n}\n" + unit * 2_000 for n in range(5)))
            setup.runner.mcp, setup.runner.web = service, fake.web(setup.home)
            done = await setup.reply("Read the page")
            assert (done.status, done.error, done.warnings) == ("complete", None, []), texts
            assert (setup.store.rounds_dir("a" * 32) / "round-01.md").read_text().strip() == "Done"
            found, *parts = (json.loads(item) for item in texts)
            whole = "".join(part["text"] for part in parts) == page
            assert whole and len(parts) > 1 and found["results"].count("Title: ") == 5
            await setup.runner.shutdown()
    finally:
        await service.stop()
        shutil.rmtree(root)
