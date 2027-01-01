"""Pi turns on the user's own model servers: which may run, on what, and in what order (design 2026-12-26 revision 5)."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from app import pi_sessions, platform_support
from app.model_servers import ModelServer, limits_of, locate, parallel_limit, read_servers
from app.models import SessionConfig
from app.pi_sandbox import Launch, PiTools, PiUnavailable, Reach, find_tools, in_thread, prepare
from app.pi_server_test import WEB_STEP, TestRecord, current, read_record, read_records
from app.storage import ConflictError, NotFoundError, ProjectStore, RegistryStore, StorageError

REMOVED = "removed server"
NO_LISTENER = "No web access in this turn: Delibra's tool listener is not running; restart Delibra"
LISTENER_LOST = "No web access in this turn: Delibra's tool listener stopped while this turn was prepared"


def known_servers(home: Path) -> dict[str, ModelServer]:
    """For pages: a damaged config.json shows as no servers here, and says why in Settings."""

    try:
        return read_servers(home)[0]
    except ValueError:
        return {}


def split_choice(choice: str) -> tuple[str, str]:
    """What an agent form sends: "claude", or "pi:<server id>"."""

    agent, _, server = choice.partition(":")
    return agent, server


def agent_choice(agent: str, server: str) -> str:
    return f"{agent}:{server}" if server else agent


def pi_choices(home: Path, selected: str) -> list[tuple[str, str]]:
    """The entries for Pi in an agent form's list. The saved one stays, also when its server is gone."""

    choices = {} if platform_support.pi_refusal() else {
        agent_choice("pi", item.id): f"Pi · {item.name}" for item in known_servers(home).values()}
    if split_choice(selected)[0] == "pi":
        choices.setdefault(selected, f"Pi · {REMOVED}")
    return list(choices.items())


def model_label(home: Path, model: str, agent: str = "", server: str = "") -> str:
    if agent != "pi":
        return model or "CLI default"
    if not server:  # what a run kept of an agent
        return model or "the server's model"
    known = known_servers(home).get(server)
    return f"{known.name} · {model or known.model}" if known is not None else " · ".join(filter(None, (REMOVED, model)))


class Unwanted(Exception):
    """The turn was cancelled while it waited."""


class Places:
    """How many turns each address gets at once, over all projects, in the order they came. One event loop owns this."""

    def __init__(self, limit: Callable[[str], int]) -> None:
        self._limit = limit  # read at every decision
        self.busy: dict[str, int] = {}
        self._waiting: dict[str, deque[asyncio.Future[None]]] = {}

    @asynccontextmanager
    async def place(self, url: str, unwanted: asyncio.Event, waits: Callable[[int], object]) -> AsyncIterator[None]:
        """`waits` is told how many turns are before this one, when there is no place yet."""

        turn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        line = self._waiting.setdefault(url, deque())
        line.append(turn)
        stop = asyncio.create_task(unwanted.wait())
        try:
            self.recheck()
            if not turn.done():
                waits(self.busy.get(url, 0) + line.index(turn))
            await asyncio.wait({turn, stop}, return_when=asyncio.FIRST_COMPLETED)
            if unwanted.is_set():
                raise Unwanted
            yield
        finally:
            stop.cancel()
            if turn.done():
                self.busy[url] -= 1
            else:
                line.remove(turn)
            self.recheck()

    def recheck(self) -> None:
        """Give out what is free. Also after a limit was changed."""

        for url, line in list(self._waiting.items()):
            while line and self.busy.get(url, 0) < self._limit(url):
                line.popleft().set_result(None)
                self.busy[url] = self.busy.get(url, 0) + 1
            if not line and not self.busy.get(url):
                del self._waiting[url]
                self.busy.pop(url, None)


@dataclass(frozen=True)
class ServerTurn:
    """The server and model of one turn, checked."""

    server: ModelServer
    model: str
    tools: PiTools
    web: bool = False  # the web tools are offered
    no_web: str = ""  # why not, for an agent that has web access


def moved(home: Path, server_id: str, approved: str) -> ModelServer | None:
    """The server, when its address is a new one that the user has to agree to for this chat or run."""

    server = known_servers(home).get(server_id)
    return server if server is not None and approved not in ("", server.url) and server.on_change == "ask" else None


def agreed(home: Path, server_id: str, approved: str, shown: str) -> str:
    """The new address, when it is still the one the user saw."""

    server = moved(home, server_id, approved)
    if server is None or server.url != shown:
        raise ConflictError("The address of this model server was changed again; reload the page")
    return server.url


def approve(config: SessionConfig, server: ModelServer, run_url: str = "") -> str:
    """The address that may get this chat: the one it had, or a new one the user agreed to for this server. `run_url`:
    the address that the Auto run of this turn may use. Agreeing to one for a chat says nothing about the run."""

    chat = "on the workflow page" if config.workflow is not None else "on the agent in Chat"
    for what, approved, where in (("the run", run_url, "under Continue Auto on that run"), ("this chat", config.server_url, chat)):
        if approved not in ("", server.url) and server.on_change == "ask":
            raise StorageError(
                f"{config.name}: the address of the model server \"{server.name}\" is now {server.url}; {what} went to "
                f"{approved}. To send it to the new address, press Continue here {where}, then try again. "
                "If you don't see it, reload the page.")
    return server.url


class PiTurns:
    """What the runner needs for a turn on a model server. `unsaved`: the test result Settings shows for a server when
    it could not be saved."""

    def __init__(self, home: Path, registry: RegistryStore, *, find: Callable[[], PiTools] = find_tools,
                 unsaved: Callable[[str], TestRecord | None] = lambda _server: None,
                 tools_up: Callable[[], bool] = lambda: False) -> None:
        self.home, self.places = home, Places(self._limit)
        self._registry, self._find, self._unsaved, self._tools_up = registry, find, unsaved, tools_up

    def _limit(self, url: str) -> int:
        return parallel_limit(known_servers(self.home), url)

    def ready(self, config: SessionConfig) -> ServerTurn:
        """Blocking, small files only. Whether this agent may have a turn now; the text of a refusal says what to do."""

        refused = platform_support.pi_refusal()
        if refused:
            raise StorageError(refused)
        try:
            server = read_servers(self.home)[0].get(config.server)
        except ValueError as exc:
            raise StorageError(f"The model servers could not be read: {exc}") from None
        if server is None:
            raise StorageError(f"{config.name}: its model server was removed, or its entry in config.json is not valid. "
                               "See Settings → Agents")
        if not server.enabled:
            raise StorageError(f"{config.name}: the model server \"{server.name}\" is switched off in Settings → Agents")
        model = config.model or server.model
        try:
            tools = self._find()
        except PiUnavailable as exc:
            raise StorageError(str(exc)) from None
        record = read_record(read_records(self.home), server, tools.versions, model)
        unsaved = self._unsaved(server.id)
        if unsaved is not None and current(unsaved, server, tools.versions, model):
            record = unsaved
        if record is None:
            raise StorageError(f"{config.name}: {model} on the model server \"{server.name}\" has not been tested with the "
                               "present settings and programs. Enter that model for the server in Settings → Agents, and "
                               "press Test server. Results of the server's other models are kept")
        if not record.passed:
            raise StorageError(f"{config.name}: the last test of {model} on the model server \"{server.name}\" failed. "
                               "See Settings → Agents")
        no_web = "" if not config.web_access else (
            f"No web access in this turn: {model} has not passed the step \"{WEB_STEP}\" on \"{server.name}\" with the installed "
            "programs. Press Test server in Settings → Agents" if not record.web else
            NO_LISTENER if not self._tools_up() else "")
        return ServerTurn(server, model, tools, config.web_access and not no_web, no_web)

    def sweep(self) -> None:
        """At startup: Pi's chats that no agent goes on with any more. Those of a project that can't be read stay."""

        def session_of(server: str, project: str, agent: str) -> str | None:
            try:
                config = ProjectStore(self._registry.get(project)).load_session(agent)
            except NotFoundError:
                return None
            return config.cli_session_id if config.server == server else None

        pi_sessions.sweep(self.home, session_of)

    def session_kept(self, config: SessionConfig, project: str, workspace: Path) -> bool:
        """Blocking. Whether Pi can go on in the chat's own session."""

        place = pi_sessions.folder(self.home, config.server, project, config.id)
        return pi_sessions.found(place, config.cli_session_id or "", workspace)

    async def launch(self, turn: ServerTurn, store: ProjectStore, config: SessionConfig, arguments: Sequence[str], *,
                     workspace: Path, writable: Sequence[Path], keep_session: bool, resume_id: str | None,
                     shown: Sequence[Path] = (), tools_url: str = "") -> Launch:
        """`shown`: files inside `.delibra` that this turn is told to read, besides those of every turn. Others are not
        opened: the names of a workflow turn come from a saved file."""

        target = await locate(turn.server.url, turn.server.private_http)

        def build() -> Launch:
            # Since the turn was let in, time has passed: a folder may be a link by now, or the chat's file gone.
            if (store.workspace_dir(config.id), store.resolve_session_writable_roots(config.id)) != (workspace, tuple(writable)):
                raise StorageError(f"{config.name}: the folders it may write were changed while the turn started; send it again")
            sessions = None
            if keep_session:
                sessions = pi_sessions.folder(self.home, turn.server.id, store.project.id, config.id)
                if resume_id is not None and not pi_sessions.found(sessions, resume_id, workspace):
                    raise StorageError(f"{config.name}: Pi's file of this chat was lost while the turn waited; send it again, "
                                       "and the chat goes on from its saved history")
                pi_sessions.keep_only(sessions, resume_id)
            # The rules name what was checked, never what a link made since then leads to.
            root = store.project_path.resolve()
            place, *roots = (root / path.relative_to(store.project_path) for path in (workspace, *writable))
            # `.delibra` is closed to Pi, but for what its prompts name. A link there would lead elsewhere.
            named = (*(store.root / name for name in ("notes.json", "questions.json", "skills")),
                     *(file for file in shown if file.is_file()))
            reach = Reach(
                place, store.project_path, self._others(store.project.id),
                read=tuple(file for file in named if store.root in file.parents and file.resolve() == file),
                write=tuple(roots), read_only=(place / "inputs",))
            return prepare(self.home.resolve(), turn.tools, turn.server, turn.model, limits_of(turn.server), target, reach,
                           arguments, session_dir=sessions, tools_url=tools_url)

        return await in_thread(Launch.remove, build)

    def _others(self, project_id: str) -> tuple[Path, ...]:
        """As registered and as macOS sees them, since a rule for a link does not cover what it points to."""

        roots = (Path(item.path) for item in self._registry.list_projects() if item.id != project_id)
        return tuple(dict.fromkeys(path for root in roots for path in (root, root.resolve())))
