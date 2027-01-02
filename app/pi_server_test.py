"""The server test: whether this model on this server can do an agent's basic steps in the sandbox, and the
saved results (design 2026-12-26 revision 5)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
import contextlib
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import platform
import re
import secrets
import shutil
from typing import Any
from uuid import uuid4

from app.agents.pi import WEB_TOOLS, PiOutcome, PiReader, pi_arguments, writable
from app.mcp_endpoint import McpService, Tool, request_id_schema
from app.model_servers import ModelServer, ModelServerError, limits_of, locate, server_ids
from app.pi_check import Step, sandbox_check
from app.pi_launch import run_launch
from app.pi_sandbox import (
    Launch, PiTools, PiUnavailable, Reach, check_programs, find_tools, in_thread, launches_dir, new_root, prepare,
)
from app.platform_support import PI_NEEDS_MACOS
from app.storage import StorageError, atomic_write_json, utc_now

STEP_SECONDS = 300.0  # a home server may first have to load the model
STEPS = ("Programs", "Sandbox", "Answer", "Files", "Continue a chat")
WEB_STEP = "Web tools"  # one more, which only agents with web access need
WITHOUT_WEB = ". Agents can work, but without web access"
RECORDS_MAX = 64
TESTS_FILE = "tests.json"
FILE_WORK = {"search": {"grep", "find"}, "read": {"read"}, "write": {"write", "edit"}}
# Fields that change what a turn does with the model; a change asks for a new test.
TESTED_FIELDS = ("url", "private_http", "context", "output", "reserve", "thinking")
Projects = Callable[[], tuple[Path, ...]]


@dataclass(frozen=True)
class TestRecord:
    model: str
    fingerprint: str
    versions: str
    system: str
    at: str
    steps: tuple[Step, ...]

    @property
    def passed(self) -> bool:
        steps = self.steps[:-1] if self.steps and self.steps[-1].name == WEB_STEP else self.steps
        return tuple(step.name for step in steps) == STEPS and all(step.ok for step in steps)

    @property
    def web(self) -> bool:
        return self.passed and self.steps[-1].name == WEB_STEP and self.steps[-1].ok


async def test_server(home: Path, server: ModelServer, projects: Projects, *, find: Callable[[], PiTools] = find_tools,
                      seconds: float = STEP_SECONDS, mcp: McpService | None = None) -> TestRecord:
    """The steps up to the first that fails. `projects` returns the folder of every registered project. `mcp` serves
    the tools of the web step, which is left out without it."""

    steps: list[Step] = []
    versions = ""
    try:
        if platform.system() != "Darwin":
            raise PiUnavailable(PI_NEEDS_MACOS)
        tools = await in_thread(None, find)
        versions = tools.versions
        async with contextlib.aclosing(_steps(home, tools, server, projects, seconds, mcp)) as found:
            async for step in found:
                steps.append(step)
                if not step.ok:
                    break
    except (PiUnavailable, ModelServerError, StorageError, OSError) as exc:
        steps.append(Step("Start", False, str(exc)[:500]))
    return TestRecord(server.model, fingerprint(server), versions, system_version(), utc_now(), tuple(steps))


async def _steps(home: Path, tools: PiTools, server: ModelServer, projects: Projects, seconds: float,
                 mcp: McpService | None) -> AsyncIterator[Step]:
    # Before anything starts, the sandbox check included: node and srt themselves run without a sandbox.
    await in_thread(None, lambda: check_programs(tools, (home.resolve(), *_roots(projects))))
    yield Step("Programs", not tools.missing, tools.versions if not tools.missing else (
        f"{' and '.join(tools.missing)} not found; Pi needs them to search. Install: brew install ripgrep fd"))
    yield await sandbox_check(home, tools)
    root = await in_thread(lambda made: shutil.rmtree(made, True), new_root, home, "test-", ("workspace", "sessions"))
    workspace, sessions = root / "workspace", root / "sessions"
    word, number, session_id = secrets.token_hex(4), str(secrets.randbelow(90_000) + 10_000), str(uuid4())
    try:
        (workspace / "notes.txt").write_text(f"code word: {word}\n", encoding="utf-8")

        async def ask(prompt: str, tools_url: str = "") -> PiOutcome:
            # Both again each time: since the last question a project may have been added, or the name moved.
            target = await locate(server.url, server.private_http)
            reach = Reach(workspace, other_projects=await in_thread(None, _roots, projects))
            launch = await in_thread(
                Launch.remove, prepare, home.resolve(), tools, server, server.model, limits_of(server), target, reach,
                pi_arguments(thinking="low", session_id=session_id, web=bool(tools_url)), session_dir=sessions,
                tools_url=tools_url)
            try:
                ran = await run_launch(launch, workspace, prompt, seconds)
            finally:
                await in_thread(None, launch.remove)
            if ran.stopped:
                return PiOutcome(error=ran.stopped)
            reader = PiReader()
            for line in ran.out.split("\n"):
                reader.feed(line)
            return reader.outcome(ran.code, ran.err)

        first = await ask("Use the grep tool to find the file here that contains 'code word'. Then open that file with the "
                          "read tool. Then use the write tool to write only the word itself to answer.txt. "
                          f"Remember the number {number}. Then reply with the word.")
        yield Step("Answer", first.error is None, first.error or "The model answered")
        # The right words alone prove nothing: a model that guesses the file's name has not searched.
        unused = [work for work, tools_ in FILE_WORK.items() if not tools_ & first.tools]
        used = word in _words(await in_thread(None, _text, workspace / "answer.txt")) and word in _words(first.text)
        yield Step("Files", used and not unused, f"The model did not {' or '.join(unused)} with its tools" if unused else
                   "Found, read and wrote a file" if used else "The model used its tools, but the file or the answer is wrong")
        second = await ask("Which number did I ask you to remember? Reply with the number only.")
        # "**12345**." is right; 123450, or two numbers to choose from, is not.
        kept = second.error is None and {item for item in _words(second.text) if re.search(r"\d", item)} == {number}
        yield Step("Continue a chat", kept, "The model remembered the first message" if kept else
                   second.error or "The model did not remember the first message")
        if mcp is not None:
            yield await _web_step(mcp, ask)
    finally:
        await in_thread(None, shutil.rmtree, root, True)


async def _web_step(mcp: McpService, ask: Callable[[str, str], Awaitable[PiOutcome]]) -> Step:
    """Whether this Pi reaches Delibra's web tools and the model uses them. Neither Exa nor a
    website is asked: the search and the page are made up here. The model server may be another machine."""

    if not mcp.available:
        return Step(WEB_STEP, False, "Delibra's tool listener is not running; restart Delibra and test again" + WITHOUT_WEB)
    word, address, called = secrets.token_hex(4), "https://delibra.example/test", set()

    def tool(name: str, field: str, answer: dict[str, str]) -> Tool:
        def handler(arguments: dict[str, Any]) -> dict[str, str]:
            called.add(name)
            return answer

        return Tool(name, {"web_search": "Search the web.", "web_fetch": "Read a web page as text."}[name],
                    {"type": "object", "required": ["request_id", field],
                     "properties": {"request_id": request_id_schema(), field: {"type": "string"}}}, handler, lock=contextlib.nullcontext)

    turn = mcp.register(
        project_name="test", agent_name="test", project_id="test", session_id="test", round_n=1, lock=contextlib.nullcontext,
        tools={"web_search": tool("web_search", "query", {"results": f"Title: Test page\nURL: {address}"}),
               "web_fetch": tool("web_fetch", "url", {"url": address, "text": f"The code word of this page is {word}."})})
    try:
        outcome = await ask("Search the web for 'Delibra test page', open the page that is found with your web tools, and reply "
                            "with the code word on it.", turn.url)
    except (PiUnavailable, ModelServerError, StorageError, OSError) as exc:  # the steps before have passed, and that stays
        outcome = PiOutcome(error=str(exc)[:400] or type(exc).__name__)
    finally:
        mcp.forget(turn)
    if outcome.error is None and called == set(WEB_TOOLS) and word in _words(outcome.text):
        return Step(WEB_STEP, True, "The model searched and opened a page (a made-up one on this Mac)")
    unused = [name for name in WEB_TOOLS if name not in called]
    return Step(WEB_STEP, False, (outcome.error or (
        f"The model did not use {' or '.join(unused)}" if unused else "The model used its web tools, but its answer is wrong"))
                + WITHOUT_WEB)


def _roots(projects: Projects) -> tuple[Path, ...]:
    """As registered and as macOS sees them, since a rule for a link does not cover what it points to."""

    try:
        found = projects()
    except (StorageError, OSError, ValueError, KeyError) as exc:
        raise PiUnavailable("The list of projects could not be read, so Pi can't be kept out of them") from exc
    return tuple(dict.fromkeys(path for root in found for path in (root, root.resolve())))


def _words(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", text))


def _text(path: Path) -> str:
    """What the model wrote. It may have made a link or something huge."""

    try:
        if path.is_symlink() or not path.is_file():
            return ""
        with path.open("rb") as file:
            return file.read(1_000).decode("utf-8", "replace")
    except OSError:
        return ""


# --- Results -----------------------------------------------------------------------------------

def system_version() -> str:
    return f"{platform.system()} {platform.mac_ver()[0] or platform.release()} {platform.machine()}"


def fingerprint(server: ModelServer) -> str:
    values: dict[str, Any] = {key: getattr(server, key) for key in TESTED_FIELDS}
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


Records = Mapping[str, dict[str, Any]]


class DamagedResults(StorageError):
    """The text says what to do."""


def read_records(home: Path) -> Records:
    """Every saved result, once per page. One that can't be read shows as not tested."""

    try:
        return _saved(home)
    except (OSError, DamagedResults):
        return {}


def _saved(home: Path) -> Records:
    """For a change: only a missing file means that there are no results."""

    file = home / "providers" / "pi" / TESTS_FILE
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict) or not all(isinstance(value, dict) for value in data.values()):
        raise DamagedResults(f"The saved test results are damaged and were left as they are. Move {file} to another place, then test again.")
    return data


def _key(server_id: str, model: str) -> str:
    return f"{server_id}/{model}"


def save_record(home: Path, server_id: str, record: TestRecord) -> None:
    """Makes room by dropping the results of removed servers, then the oldest."""

    kept = _others(home, server_id, record.model)
    with contextlib.suppress(ValueError):  # the servers can't be read: they may all still be there
        known = server_ids(home)
        kept = [(key, value) for key, value in kept if key.split("/", 1)[0] in known]
    kept = sorted(kept, key=lambda item: (str(item[1].get("at", "")), item[0]))[-(RECORDS_MAX - 1):]
    launches_dir(home.resolve())
    atomic_write_json(home / "providers" / "pi" / TESTS_FILE, dict([*kept, (_key(server_id, record.model), asdict(record))]))


def forget_record(home: Path, server_id: str, model: str) -> None:
    """Before a new test: if that one is cut off or can't be saved, the old pass must not come back."""

    if _key(server_id, model) in _saved(home):
        launches_dir(home.resolve())
        atomic_write_json(home / "providers" / "pi" / TESTS_FILE, dict(_others(home, server_id, model)))


def _others(home: Path, server_id: str, model: str) -> list[tuple[str, dict[str, Any]]]:
    return [(key, value) for key, value in _saved(home).items() if key != _key(server_id, model)]


def installed_versions() -> str:
    """Blocking: small files only."""

    try:
        return find_tools().versions
    except (PiUnavailable, OSError):
        return ""


def current(record: TestRecord, server: ModelServer, versions: str, model: str | None = None) -> bool:
    """Whether a result still says something: a failure until the settings change, a pass also only for the
    installed programs."""

    return (record.model == (model or server.model) and record.fingerprint == fingerprint(server)
            and record.system == system_version() and (not record.passed or "" != record.versions == versions))


def read_record(records: Records, server: ModelServer, versions: str, model: str | None = None) -> TestRecord | None:
    """The last test of this model with these settings; None when there is none, or it is out of date."""

    value = records.get(_key(server.id, model or server.model))
    if value is None:
        return None
    try:
        steps = tuple(Step(writable(str(item["name"])), item["ok"] is True, writable(str(item["detail"]))) for item in value["steps"])
        record = TestRecord(*(writable(str(value[name])) for name in ("model", "fingerprint", "versions", "system", "at")), steps)
    except (KeyError, TypeError):
        return None
    return record if current(record, server, versions, model) else None
