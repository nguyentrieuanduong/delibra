"""Settings → Agents → Model servers: the user's own servers for Pi, from this machine only."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import pi_sessions
from app.model_servers import (
    CONTEXT_DEFAULT, ON_CHANGE, PARALLEL_MAX, QUOTAS, RETRIES_MAX, THINKING_FORMATS, TIMEOUT_MAX, ModelServer,
    ModelServerError, NameNotFound, checked, discover, limits_of, locate, new_id, parallel_limit, read_servers,
    remove_server, save_server,
)
from app.pi_check import Step
from app.pi_sandbox import in_thread
from app.pi_server_test import (
    DamagedResults, Projects, Records, TestRecord, current, fingerprint, forget_record, installed_versions, read_record, read_records, save_record,
    system_version, test_server,
)
from app.routes.settings import _require_local, _sentence, _settings_page
from app.storage import StorageError, utc_now

router = APIRouter()
LOGGER = logging.getLogger(__name__)
BUSY = "A model server is being tested; wait until it ends"
IN_USE = "An agent is using this model server; wait until its turn ends, or cancel it"
CHANGED = "model-server-test"  # the event other rows listen for
PAGE = "/settings/agents#model-servers-heading"


@dataclass
class ServerTest:
    """The one test that may run, and the results that could not be saved, by server."""

    server_id: str = ""
    unsaved: dict[str, tuple[TestRecord, str]] = field(default_factory=dict)
    task: asyncio.Task[None] | None = None
    starting: bool = False  # the old result is being removed

    @property
    def running(self) -> bool:
        return self.starting or (self.task is not None and not self.task.done())

    @property
    def testing(self) -> str:
        """The server under test, or nothing. Read it once per answer, and before the saved results: a test may
        end at any moment, and has saved its result by then."""

        return self.server_id if self.running else ""

    def result(self, server_id: str) -> TestRecord | None:
        """What Settings shows for a server when it could not be saved."""

        unsaved = self.unsaved.get(server_id)
        return unsaved[0] if unsaved is not None else None

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None


def context(request: Request, typed: dict[str, object] | None, note: str = "") -> dict[str, object]:
    """Blocking: small files only."""

    home, testing = request.app.state.settings.home, request.app.state.model_server_test.testing
    try:
        servers, problems = read_servers(home)
    except ValueError as exc:
        servers, problems = {}, [_sentence(str(exc))]
    typed_id = typed["id"] if typed is not None else None
    records, versions = read_records(home), installed_versions()
    rows = [{**_row(request, item, typed if item.id == typed_id else None, parallel_limit(servers, item.url)),
             **_test_view(request, item, testing, records, versions)}
            for item in servers.values()]
    blank = {"id": "", "url": "", "name": "", "model": "", "context": CONTEXT_DEFAULT, "output": 0, "reserve": 0,
             "thinking": "qwen-chat-template", "parallel": 1, "quota": "unmetered", "on_change": "ask", "retries": 1,
             "timeout": 0, "enabled": True, "private_http": True}
    # A server removed in another tab: what was typed can be saved again, as a new one.
    new = {**typed, "id": ""} if typed is not None and typed_id not in servers else blank
    return {
        "model_server_rows": rows, "model_server_new": {"values": new}, "model_server_open": new is not blank,
        "model_server_problems": problems, "model_server_note": note,
        "model_server_choices": {"thinking": THINKING_FORMATS, "quota": QUOTAS, "on_change": ON_CHANGE,
                                 "parallel_max": PARALLEL_MAX, "retries_max": RETRIES_MAX,
                                 "timeout_max": _timeout_max(request)},
    }


def _row(request: Request, server: ModelServer, typed: dict[str, object] | None, shared: int) -> dict[str, object]:
    limits, highest = limits_of(server), _timeout_max(request)
    return {"values": typed or {name: getattr(server, name) for name in _FIELDS}, "server": server, "open": typed is not None,
            "limits": limits, "parallel": shared, "timeout_cut": highest if server.timeout > highest else 0}


def _timeout_max(request: Request) -> int:
    """Delibra's own ceiling may be lower, also after the server was saved."""

    return min(TIMEOUT_MAX, request.app.state.settings.max_run_timeout)


def _test_view(request: Request, server: ModelServer, testing: str, records: Records, versions: str) -> dict[str, object]:
    test: ServerTest = request.app.state.model_server_test
    record, problem = read_record(records, server, versions), ""
    unsaved = test.unsaved.get(server.id)  # read once: a new test may take it away meanwhile
    if unsaved is not None and current(unsaved[0], server, versions):
        record, problem = unsaved
    return {"server": server, "record": record, "test_problem": problem,
            "testing": testing == server.id, "test_busy": bool(testing)}


_FIELDS = tuple(ModelServer.__dataclass_fields__)
_NUMBERS = {"context": "Context size", "output": "Output limit", "reserve": "Space kept free",
            "parallel": "Parallel turns", "retries": "Retries", "timeout": "Turn time limit"}
_AUTOMATIC = ("output", "reserve", "timeout")  # empty: worked out by Delibra


def _typed(form) -> dict[str, object]:
    """The form as it was sent, so a refused save loses nothing."""

    typed: dict[str, object] = {name: str(form.get(name, "")).strip()[:1_000] for name in _FIELDS}
    typed["enabled"], typed["private_http"] = "enabled" in form, "private_http" in form
    return typed


def _server(typed: dict[str, object], timeout_max: int) -> ModelServer:
    values = dict(typed)
    for name, label in _NUMBERS.items():
        text = str(typed[name]).replace(",", "") or ("0" if name in _AUTOMATIC else "")
        if not (text.isascii() and text.isdigit() and len(text) <= 9):
            raise ModelServerError(f"{label} must be a whole number")
        values[name] = int(text)
    if values["timeout"] > timeout_max:
        raise ModelServerError(f"Turn time limit must be at most {timeout_max:,} seconds, Delibra's longest turn")
    values["id"] = typed["id"] or new_id()
    return checked(ModelServer(**values))


def _refused(request: Request, typed: dict[str, object] | None, message: str, status: int = 422) -> HTMLResponse:
    settings = request.app.state.settings
    return _settings_page(
        request, "agents", None, settings.allowed_clients, settings.allowed_hosts,
        error=f"Nothing was saved: {_sentence(message)}", status_code=status, model_server_typed=typed)


def _require_known(request: Request, server_id: str) -> ModelServer:
    server = read_servers(request.app.state.settings.home)[0].get(server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="This model server no longer exists")
    return server


@router.post("/settings/model-servers")
async def save_model_server(request: Request):
    _require_local(request)
    form = await request.form()
    typed = _typed(form)
    home = request.app.state.settings.home
    if form.get("action") == "read":
        return await _read_from_server(request, typed)
    try:
        server = _server(typed, _timeout_max(request))
        await _check_address(server)  # may wait for a name server, so not while other settings are locked
    except ModelServerError as exc:
        return _refused(request, typed, str(exc))
    async with request.app.state.global_settings_lock:
        try:
            if typed["id"] and server.id not in (await asyncio.to_thread(read_servers, home))[0]:
                raise ModelServerError("This model server was removed in the meantime")
            await asyncio.to_thread(save_server, home, server)
        except (ValueError, StorageError, OSError) as exc:
            return _refused(request, typed, str(exc))
        request.app.state.manager.pi.places.recheck()  # more turns at once may be allowed now
    return RedirectResponse(PAGE, status_code=303)


async def _check_address(server: ModelServer) -> None:
    try:
        await locate(server.url, server.private_http)
    except NameNotFound:
        if server.enabled:  # one that is off may be away; its name is looked up before every connection
            raise


async def _read_from_server(request: Request, typed: dict[str, object]) -> HTMLResponse:
    """Fills the model and the context size in the form; nothing is saved."""

    try:
        found = await discover(str(typed["url"]), bool(typed["private_http"]))
    except ModelServerError as exc:
        return _refused(request, typed, str(exc))
    chosen = next((item for item in found if item.model == typed["model"]), found[0])
    if chosen.context is not None:
        typed["context"] = chosen.context
    elif chosen.model != typed["model"]:
        typed["context"] = CONTEXT_DEFAULT  # the size in the form belonged to another model
    typed["model"] = chosen.model
    listed = ", ".join(item.model for item in found[:20])
    size = (f"Context size of {chosen.model}: {chosen.context:,}" if chosen.context else
            f"The server did not report a usable context size for {chosen.model}; check it yourself")
    settings = request.app.state.settings
    return _settings_page(request, "agents", None, settings.allowed_clients, settings.allowed_hosts,
                          model_server_typed=typed, model_server_note=f"Not saved yet. Models: {listed}. {size}.")


@router.post("/settings/model-servers/{server_id}/remove")
async def remove_model_server(request: Request, server_id: str):
    _require_local(request)
    async with request.app.state.global_settings_lock:
        test: ServerTest = request.app.state.model_server_test
        if test.running and test.server_id == server_id:
            return _refused(request, None, BUSY, 409)
        if request.app.state.manager.server_in_use(server_id):
            return _refused(request, None, IN_USE, 409)
        try:
            home = request.app.state.settings.home
            await asyncio.to_thread(remove_server, home, server_id)
            await asyncio.to_thread(pi_sessions.forget, home, server=server_id)
        except (ValueError, StorageError, OSError) as exc:
            return _refused(request, None, str(exc))
        request.app.state.manager.pi.places.recheck()  # another entry for its address may allow more turns at once
    return RedirectResponse(PAGE, status_code=303)


@router.post("/settings/model-servers/{server_id}/test", response_class=HTMLResponse)
async def start_model_server_test(request: Request, server_id: str):
    _require_local(request)
    test: ServerTest = request.app.state.model_server_test
    async with request.app.state.global_settings_lock:  # as for a removal, so that neither misses the other
        server = await asyncio.to_thread(_require_known, request, server_id)
        if test.running:
            raise HTTPException(status_code=409, detail=BUSY)
        test.server_id, test.starting = server_id, True
    try:
        # Before the answer says "Testing…": from then on, not even a crash may bring the old pass back.
        await in_thread(None, forget_record, request.app.state.settings.home, server.id, server.model)
        test.unsaved.pop(server_id, None)
        test.task = asyncio.create_task(_test(request.app, server), name="delibra-model-server-test")
    except (StorageError, OSError) as exc:
        LOGGER.exception("The old model server test result could not be removed")
        test.unsaved[server_id] = (_failed(server, "Nothing was tested"), str(exc) if isinstance(exc, DamagedResults) else (
            "The previous result could not be removed from Delibra's folder. Check its permissions and free space, then test again."))
    finally:
        test.starting = False
    answer = await _test_fragment(request, server)
    answer.headers["HX-Trigger-After-Swap"] = CHANGED
    return answer


@router.get("/settings/model-servers/{server_id}/test", response_class=HTMLResponse)
async def model_server_test(request: Request, server_id: str, polling: bool = False):
    """`polling`: the row being tested asks. The answer that ends its polling also renews the other rows' buttons."""

    _require_local(request)
    server = await asyncio.to_thread(_require_known, request, server_id)
    return await _test_fragment(request, server, polling)


async def _test_fragment(request: Request, server: ModelServer, polling: bool = False) -> HTMLResponse:
    home, testing = request.app.state.settings.home, request.app.state.model_server_test.testing
    view = await asyncio.to_thread(
        lambda: _test_view(request, server, testing, read_records(home), installed_versions()))
    answer = request.app.state.templates.TemplateResponse(
        request=request, name="_model_server_test.html", context={"row": view})
    if polling and not view["testing"]:
        answer.headers["HX-Trigger-After-Swap"] = CHANGED
    return answer


async def _test(app, server: ModelServer) -> None:
    home, test = app.state.settings.home, app.state.model_server_test

    def projects() -> tuple[Path, ...]:
        return tuple(Path(project.path) for project in app.state.registry.list_projects())

    try:
        record = await app.state.run_model_server_test(home, server, projects)
    except Exception as exc:  # shown on the page: the button must never seem to do nothing
        LOGGER.exception("Model server test failed")
        record = _failed(server, f"The test stopped: {type(exc).__name__}")
    try:
        await asyncio.to_thread(save_record, home, server.id, record)
    except (StorageError, OSError):
        LOGGER.exception("Model server test result could not be saved")
        test.unsaved[server.id] = (record, "This result could not be saved; it is lost when Delibra stops.")


def _failed(server: ModelServer, reason: str) -> TestRecord:
    return TestRecord(server.model, fingerprint(server), "", system_version(), utc_now(), (Step("Start", False, reason),))


def install(app) -> None:
    """App state; tests replace `run_model_server_test`."""

    async def run(home: Path, server: ModelServer, projects: Projects) -> TestRecord:
        return await test_server(home, server, projects, mcp=app.state.mcp)

    app.state.model_server_test = ServerTest()
    app.state.run_model_server_test = run
