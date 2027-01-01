"""FastAPI application factory and local single-process lifecycle."""

from __future__ import annotations

from collections.abc import Callable
import asyncio
import functools
import os
import shutil
from contextlib import asynccontextmanager
from dataclasses import replace
import logging
from pathlib import Path
import re
import shlex
import sys
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import converter_env, converter_install, pi_sandbox, pi_turns, platform_support
from app.agent_defaults import defaults_json, read_agent_defaults
from app.agents.claude import ClaudeAdapter
from app.agents.codex import CodexAdapter
from app.agents.pi import PiAdapter
from app.auto import AutoManager
from app.converter_models import mark_interrupted
from app.download_manager import DownloadManager
from app.download_store import DownloadRecord
from app.coding import CodingEnvState, build_capable, cli_newer_than_verified
from app.config import Settings, read_config_file, write_config_file
from app.docker_backend import DockerController
from app.platform_support import capabilities, codex_creation_warning, converter_sentence, ocr_problem, sandbox_problem
from app.health import checking_health, probe_all
from app.image_view import ImageService, human_size
from app.log_setup import LOG_DIRNAME, LOG_FILENAME, install_logging
from app.markdown import render_markdown
from app.mcp_endpoint import McpService
from app.web_pages import Web
from app.notices import Notices
from app.quota_notices import QuotaNotices
from app.project_list import DEFAULT_SORT
from app.remove_build_runs import remove_build_runs_locked
from app.restore import recover as recover_restore
from app.restore_gate import RestoreGate
from app.project_routing import CanonicalProjectMiddleware, request_project
from app.routes.auto import router as auto_router
from app.routes.chat import router as chat_router
from app.routes.files import router as files_router
from app.project_docker import record_docker_backend, recover_interrupted_docker
from app.routes.project_docker import router as project_docker_router
from app.routes.projects import render_index
from app.routes.projects import router as projects_router
from app.routes.notes import router as notes_router
from app.routes.picker import router as picker_router
from app.routes.model_servers import install as install_model_servers, router as model_servers_router
from app.routes.settings import router as settings_router
from app.routes.conversions import router as conversions_router
from app.routes.downloads import router as downloads_router
from app.routes.events import router as events_router
from app.routes.questions import router as questions_router
from app.routes.requests import agent_grants_view, project_grants_view
from app.routes.requests import router as requests_router
from app.routes.restore import router as restore_router
from app.routes.runs import router as runs_router
from app.routes.sessions import router as sessions_router
from app.routes.usage import router as usage_router
from app.routes.workflow_library import router as workflow_library_router
from app.routes.workflows import router as workflows_router
from app.routes.guards import code_local_only
from app.workflow_manager import WorkflowManager
from app.runner import AdapterFactory, CodeExecutionLocalOnly, RunManager
from app.security import (
    AccessHolder,
    AccessPolicy,
    LocalSecurityMiddleware,
    is_loopback_client,
    normalize_allowed_client,
)
from app.storage import (
    ConflictError,
    LockCoordinator,
    NotFoundError,
    ProjectStore,
    RegistryStore,
    StorageError,
    utc_now,
)
from app.timefmt import clock_duration, utc_stamp, utc_stamp_range
from app.urls import project_url, static_url
from app.events import EventHub
from app.usage import UsageMonitor


LOGGER = logging.getLogger(__name__)
APP_ROOT = Path(__file__).resolve().parent


SETTINGS_LOCK_POLL = re.compile(r"/projects/[^/]+/settings-lock")


class QuietPollFilter(logging.Filter):
    """Drop uvicorn access lines for the settings lock poll (every 5 s per open tab) and
    for the private MCP listener (a turn's URL stays out of the log).

    The poll: only a successful GET of exactly that path. uvicorn logs (client, method,
    path with query, HTTP version, status); every other request is kept.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not (isinstance(args, tuple) and len(args) == 5):
            return True
        _client, method, full_path, _version, status = args
        path = str(full_path).split("?", 1)[0]
        if path.startswith("/mcp/"):
            # The private MCP listener's lines (the main app has no /mcp routes): a turn's
            # URL stays out of the log.
            return False
        if "/conversions/" in path and path.rstrip("/").endswith("/unlock"):
            record.args = (_client, method, path, _version, status)
        quiet = (
            method == "GET"
            and isinstance(status, int)
            and status < 400
            and SETTINGS_LOCK_POLL.fullmatch(path) is not None
        )
        return not quiet


def _recover_interrupted_env(store: ProjectStore) -> None:
    """A "creating" state at startup means the server died mid-creation."""

    current = store.coding_policy().env
    if current.status == "creating":
        store.set_coding_env(
            CodingEnvState(
                status="error",
                error="Environment creation was interrupted; retry to continue",
                # Whether a leftover folder is Delibra's is unknowable now,
                # so Retry must never delete it.
                created_by_delibra=False,
                updated_at=utc_now(),
                dir=current.dir,  # the folder it was preparing (R1-C3)
            )
        )


def resolve_commands(commands: dict[str, str]) -> dict[str, str]:
    """Each CLI by absolute path, found once on the server's own PATH (R1-S1).

    A bare name would be looked up on the child's PATH at every spawn. A name
    not found now stays as given (the health check reports it); each turn then
    looks it up on the server's own PATH and refuses if it is still missing
    (`RunManager._resolved`).
    """

    return {
        name: command if os.path.isabs(command) else shutil.which(command) or command
        for name, command in commands.items()
    }


LOCAL_ONLY_CLIENTS = ("127.0.0.1",)


def _enforce_local_only(settings: Settings, notes: list[str]) -> Settings:
    """Sandbox-off design D9: the file and memory say what is enforced (review SO-3); the
    middleware enforces it whatever they say. Warnings go to `notes`, logged by the lifespan
    once logging is installed (re-review SO-3)."""

    data = read_config_file(settings.home)
    old_clients, old_hosts = data.get("allowed_clients", []), data.get("allowed_hosts", [])
    if old_clients != list(LOCAL_ONLY_CLIENTS) or data.get("allowed_hosts") != []:
        data["allowed_clients"], data["allowed_hosts"] = list(LOCAL_ONLY_CLIENTS), []
        settings.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_config_file(settings.home, data)
        notes.append("Access lists rewritten to this machine only; previous "
                     f"allowed_clients={old_clients} allowed_hosts={old_hosts}")
    notes.append("The sandbox is off (config.json): only this machine can use Delibra")
    for variable in ("DELIBRA_ALLOWED_CLIENTS", "DELIBRA_ALLOWED_HOSTS"):
        if variable in os.environ:
            notes.append(f"{variable} is overridden: the sandbox is off, so only this machine can use Delibra")
    if settings.unsandboxed_providers:
        notes.append("Codex runs without a sandbox (config.json unsandboxed_providers): its shell can "
                     "read and write anything this user can and has network access")
    if settings.unsandboxed_converter:
        notes.append("The document converter runs without a sandbox (config.json unsandboxed_converter)")
    if settings.unsandboxed_images:
        notes.append("Images are converted without a sandbox (config.json unsandboxed_images)")
    clients = tuple(normalize_allowed_client(item) for item in LOCAL_ONLY_CLIENTS)
    return replace(settings, allowed_clients=clients, allowed_hosts=())


def create_app(
    *,
    settings_override: Settings | None = None,
    provider_commands: dict[str, str] | None = None,
    adapter_factory_override: AdapterFactory | None = None,
    docker_controller_override: DockerController | None = None,
) -> FastAPI:
    # Read when the app is built, never at import: a malformed operator config
    # must fail the server that would have used it, not every import of this
    # package.
    app_settings = settings_override or Settings.from_env()
    platform_support.configure_sandbox_off(
        app_settings.unsandboxed_providers, app_settings.unsandboxed_converter, app_settings.unsandboxed_images)
    startup_notes: list[str] = []
    if platform_support.any_sandbox_off():
        app_settings = _enforce_local_only(app_settings, startup_notes)
    elif app_settings.unsandboxed_providers or app_settings.unsandboxed_converter or app_settings.unsandboxed_images:
        startup_notes.append("config.json unsandboxed_providers/unsandboxed_converter/unsandboxed_images are "
                             "ignored on macOS (its sandbox always works)")
    converter_env.configure(app_settings.home)
    commands = resolve_commands(provider_commands or {"claude": "claude", "codex": "codex"})

    def built_in_adapter(config):
        if config.agent == "claude":
            return ClaudeAdapter(commands["claude"])
        if config.agent == "codex":
            return CodexAdapter(commands["codex"])
        if config.agent == "pi":
            return PiAdapter()
        raise ValueError(f"unknown agent: {config.agent}")

    adapter_factory = adapter_factory_override or built_in_adapter
    # Once per process: create_app may run more than once (tests, reloads).
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, QuietPollFilter) for item in access.filters):
        access.addFilter(QuietPollFilter())

    templates = Jinja2Templates(directory=APP_ROOT / "templates")
    templates.env.filters["md"] = render_markdown
    templates.env.filters["utc_stamp"] = utc_stamp
    templates.env.filters["human_size"] = human_size
    templates.env.filters["utc_stamp_range"] = utc_stamp_range
    templates.env.filters["clock"] = clock_duration
    templates.env.globals["project_url"] = project_url
    # New agents start from their type's default (Settings → Agents); empty = CLI default.
    templates.env.globals["agent_defaults"] = lambda: read_agent_defaults(app_settings.home)
    templates.env.globals["agent_defaults_json"] = lambda: defaults_json(read_agent_defaults(app_settings.home))
    templates.env.filters["model_label"] = functools.partial(pi_turns.model_label, app_settings.home)
    templates.env.globals["pi_choices"] = functools.partial(pi_turns.pi_choices, app_settings.home)
    templates.env.globals["moved_server"] = functools.partial(pi_turns.moved, app_settings.home)
    templates.env.globals["agent_choice"] = pi_turns.agent_choice
    templates.env.globals["static_url"] = static_url
    # Ubuntu U1: a callable, so each render reads the OS (tests switch it).
    templates.env.globals["converter_sentence"] = converter_sentence
    templates.env.globals["codex_creation_warning"] = codex_creation_warning
    templates.env.globals["platform"] = capabilities
    templates.env.globals["sandbox_off"] = platform_support.provider_sandbox_off
    templates.env.globals["converter_sandbox_off"] = platform_support.converter_sandbox_off
    templates.env.globals["images_sandbox_off"] = platform_support.images_sandbox_off
    templates.env.globals["is_loopback_client"] = is_loopback_client
    templates.env.globals["code_local_only"] = code_local_only
    templates.env.globals["agent_grants_view"] = agent_grants_view
    templates.env.globals["project_grants_view"] = project_grants_view
    templates.env.globals["build_capable"] = build_capable
    templates.env.globals["cli_newer_than_verified"] = cli_newer_than_verified
    # The exact command a user can paste when a VM did not stop.
    templates.env.globals["docker_lima_home"] = shlex.quote(str(app_settings.home / "lima"))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # RegistryStore creates the home at 0700 before the log directory goes inside it.
        registry = RegistryStore(app_settings.home)
        uninstall_logging = install_logging(app_settings.home, app_settings.log_level)
        try:
            for note in startup_notes:
                LOGGER.warning("%s", note)
            LOGGER.info(
                "Delibra started: home %s, log %s",
                app_settings.home, app_settings.home / LOG_DIRNAME / LOG_FILENAME,
            )
            if sys.platform.startswith("linux"):
                # Ubuntu U3: the converter capability reads this probe's cached result, so
                # Settings, the models POST and the download policy see it from the first
                # request (a cancelled probe stays uncached; the next conversion retries).
                await sandbox_problem()
                await ocr_problem()  # Settings warns when Tesseract is missing (U3 A1.4)
            locks = LockCoordinator()
            # One account-wide quota view: it can change because of a run in any
            # project, so every component reads the same instance.
            usage_monitor = UsageMonitor(settings=app_settings)
            # The page channel (`GET /events`): quota is account-wide, so a
            # change reaches every open page, in every project.
            events = EventHub()
            mcp = McpService()
            app.state.mcp = mcp  # before start: the outermost cleanup must see it (R2 Q2)
            await mcp.start()
            notices = Notices(app_settings.home, registry, events, app.state.restore_gate)
            app.state.notices = notices
            manager = RunManager(
                registry=registry,
                locks=locks,
                settings=app_settings,
                adapter_factory=adapter_factory,
                usage_monitor=usage_monitor,
                # The account quota read is a Codex CLI invocation like any other,
                # so it resolves through the same command.
                codex_executable=commands["codex"],
                provider_commands=commands,
            )
            docker_controller = docker_controller_override or DockerController(app_settings)
            await converter_env.probe_main_env()
            converter_env.cleanup(app_settings.home)
            await asyncio.to_thread(pi_sandbox.sweep, app_settings.home)
            converter_install.mark_interrupted(app_settings.home)
            mark_interrupted(app_settings.home)  # a models download cut by the last stop
            download_manager = DownloadManager(app_settings, commands, events=events)
            manager.downloads = download_manager  # chat replies request downloads too
            manager.mcp = mcp  # MCP step 2: chat replies request them through Delibra's tools too
            manager.events = events
            manager.pi = pi_turns.PiTurns(app_settings.home, registry, unsaved=app.state.model_server_test.result,
                                          tools_up=lambda: mcp.available)
            manager.web = Web(app_settings.home)
            manager.docker = docker_controller  # P4: chat replies lease Docker too
            auto_manager = AutoManager(
                registry=registry,
                locks=locks,
                settings=app_settings,
                runner=manager,
                provider_commands=commands,
                docker=docker_controller,
                downloads=download_manager,
                mcp=mcp,
            )
            workflow_manager = WorkflowManager(
                registry=registry, locks=locks, settings=app_settings, runner=manager, events=events)
            download_manager.saving = workflow_manager.pool.saving

            def still_stopped(entry) -> bool:
                return (workflow_manager if entry["workflow"] else auto_manager).stopped_by_quota(entry)

            quota_notices = QuotaNotices(notices, usage_monitor, app_settings, still_stopped,
                                         closed=app.state.restore_gate.reason)
            app.state.quota_notices = quota_notices

            def stopped_by_user(project_id: str) -> Callable[[DownloadRecord], bool]:
                store = ProjectStore(registry.get(project_id))  # one for all: it reads the agents' folders once
                return lambda record: (
                    auto_manager.stopped_by_user(store, record.auto_run) if record.auto_run else
                    workflow_manager.stopped_by_user(store, record.agent, record.round_n))

            download_manager.stopped_by_user = stopped_by_user
            for reporter in (manager, download_manager, auto_manager, workflow_manager):
                reporter.notices = notices
            auto_manager.quota_notices = workflow_manager.quota_notices = quota_notices

            def quota_changed() -> None:
                events.publish("usage")
                quota_notices.check_low()

            usage_monitor.on_change = quota_changed
            app.state.workflow_manager = workflow_manager
            app.state.registry = registry
            app.state.locks = locks
            app.state.manager = manager
            app.state.auto_manager = auto_manager
            app.state.download_manager = download_manager
            app.state.image_service.documents_busy = download_manager.converting
            app.state.docker_controller = docker_controller
            docker_controller.on_cold_start = functools.partial(record_docker_backend, app)
            app.state.usage_monitor = usage_monitor
            app.state.events = events
            app.state.health = checking_health(commands)

            async def refresh_health() -> None:
                try:
                    app.state.health = await probe_all(commands)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception("Background CLI health probe failed")

            health_task = asyncio.create_task(
                refresh_health(),
                name="delibra-health-probe",
            )
            try:
                # An orphan Delete the server died in: listed again, deletable.
                registry.recover_orphans()
            except StorageError:
                LOGGER.exception("Orphaned Docker VM recovery failed")
            for project in registry.list_projects():
                try:
                    # Before anything opens the store, which would recreate its folders.
                    await asyncio.to_thread(recover_restore, Path(project.path) / ".delibra")
                except (OSError, StorageError) as exc:
                    LOGGER.exception("Interrupted restore could not be settled for project %s", project.id)
                    app.state.restore_gate.block(project.id, str(exc))
                    continue
                try:
                    ProjectStore(project).sync_manifest_name(project.name)
                except StorageError:
                    LOGGER.exception(
                        "Project name carrier synchronization failed for project %s",
                        project.id,
                    )
                try:
                    store = ProjectStore(project)
                    _recover_interrupted_env(store)
                    recover_interrupted_docker(store, docker_controller)
                    download_manager.recover(store.root)
                    migration = store.migrate_session_directories()
                    if migration.issues:
                        LOGGER.warning(
                            "Agent directory migration needs input for project %s: %s",
                            project.id,
                            ", ".join(issue.session_id for issue in migration.issues),
                        )
                    for session in store.list_all_sessions():
                        store.reconcile_session(session.id)
                    workflow_manager.recover(store)
                    auto_migration = await auto_manager.reconcile_project(project.id)
                    session_ids = [session.id for session in store.list_sessions()]
                    async with locks.project_sessions(project.id, session_ids):
                        removal = await remove_build_runs_locked(store, app_settings.auto_questions_view_limit)
                    if removal.removed:
                        LOGGER.info("Removed %d build runs from project %s", removal.removed, project.id)
                    if removal.unresolved:
                        LOGGER.warning("Build removal needs input for project %s: %s", project.id, ", ".join(removal.unresolved))
                    if auto_migration.issues:
                        LOGGER.warning(
                            "Auto directory migration needs input for project %s: %s",
                            project.id,
                            ", ".join(
                                issue.child for issue in auto_migration.issues
                            ),
                        )
                except ConflictError as exc:
                    LOGGER.warning("Startup migration deferred for project %s: %s", project.id, exc)
                except StorageError:
                    LOGGER.exception("Startup reconciliation failed for project %s", project.id)
            await asyncio.to_thread(manager.pi.sweep)
            await asyncio.to_thread(shutil.rmtree, app_settings.home / "build-tmp", ignore_errors=True)
            await asyncio.to_thread(shutil.rmtree, app_settings.home / "browser-tmp", ignore_errors=True)
            # A crash can leave VMs running; no build run is active yet, and
            # stop_all skips any VM a fresh run acquires meanwhile.
            docker_recovery = asyncio.create_task(
                docker_controller.stop_all(), name="delibra-docker-recovery"
            )
            quota_watch = asyncio.create_task(quota_notices.watch(), name="delibra-quota-notices")
            try:
                yield
            finally:
                quota_watch.cancel()
                await asyncio.gather(quota_watch, return_exceptions=True)
                health_task.cancel()
                try:
                    await asyncio.wait_for(health_task, timeout=2)
                except asyncio.CancelledError:
                    pass
                except TimeoutError:
                    LOGGER.error("CLI health probe did not stop within the shutdown bound")
                await asyncio.gather(*app.state.restore_tasks, return_exceptions=True)
                env_tasks = list(app.state.coding_env_tasks.values())
                for task in env_tasks:
                    task.cancel()
                await asyncio.gather(*env_tasks, return_exceptions=True)
                docker_tasks = [docker_recovery, *app.state.coding_docker_tasks.values()]
                for task in docker_tasks:
                    task.cancel()
                await asyncio.gather(*docker_tasks, return_exceptions=True)
                browser_task = app.state.browser_pack_task
                if browser_task is not None:
                    browser_task.cancel()
                    await asyncio.gather(browser_task, return_exceptions=True)
                    app.state.browser_pack_task = None
                await app.state.model_server_test.stop()
                pack_task = app.state.converter_pack_task
                if pack_task is not None:
                    await app.state.converter_pack_job.cancel(shutdown=True)
                    await asyncio.gather(pack_task, return_exceptions=True)
                    app.state.converter_pack_job = app.state.converter_pack_task = None
                models_task = app.state.converter_models_task
                if models_task is not None:
                    models_task.cancel()  # the next start marks it interrupted
                    await asyncio.gather(models_task, return_exceptions=True)
                    # Never carried into another lifespan's event loop (Python 3.14 refuses it).
                    app.state.converter_models_task = None
                # Checks and downloads stop first, so no settling turn holds Auto's
                # shutdown (and a finished turn records before Auto interrupts);
                # Auto's cancelled turns then harvest the spool, and the second
                # call stops whatever that started.
                try:
                    await download_manager.shutdown()
                    await workflow_manager.shutdown()
                    await auto_manager.shutdown()
                    await download_manager.shutdown()
                    await manager.shutdown()
                    await mcp.stop()
                finally:
                    # Last, so every run has recorded its quota readings; and
                    # even when a step above failed.
                    usage_monitor.flush()
        finally:
            # Every path, including a failed startup (R1 Q2); stop() is idempotent.
            if app.state.mcp is not None:
                await app.state.mcp.stop()
                app.state.mcp = None
            LOGGER.info("Delibra stopped")
            uninstall_logging()

    app = FastAPI(lifespan=lifespan)
    app.add_middleware(CanonicalProjectMiddleware)
    access = AccessHolder(
        AccessPolicy.build(app_settings.allowed_hosts, app_settings.allowed_clients)
    )
    app.add_middleware(
        LocalSecurityMiddleware,
        body_limit=app_settings.request_body_limit,
        access=access,
    )
    app.mount("/static", StaticFiles(directory=APP_ROOT / "static"), name="static")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> FileResponse:
        return FileResponse(APP_ROOT / "static" / "favicon.ico", media_type="image/x-icon")
    app.state.settings = app_settings
    app.state.access = access
    app.state.global_settings_lock = asyncio.Lock()
    app.state.registry = None
    app.state.locks = None
    app.state.manager = None
    app.state.auto_manager = None
    app.state.restore_tasks = set()

    def restore_ended(project_id: str) -> None:
        for kind in ("transfers", "notes", "workflow"):  # what the project's open pages skipped meanwhile
            app.state.events.publish(kind, project_id)
        app.state.events.publish("notices")  # held back meanwhile; a finished restore has dropped its own
        app.state.quota_notices.wake()

    app.state.restore_gate = RestoreGate(restore_ended)
    app.state.workflow_manager = None
    app.state.download_manager = None
    app.state.converter_pack_job = app.state.converter_pack_task = None
    app.state.converter_models_task = None
    # Every converter models action (check, update, choose, remove) takes this lock.
    app.state.converter_models_lock = asyncio.Lock()
    app.state.usage_monitor = None
    app.state.events = app.state.notices = app.state.quota_notices = None
    app.state.mcp = None
    app.state.templates = templates
    app.state.health = []
    app.state.coding_env_tasks = {}
    app.state.browser_pack_task = app.state.browser_pack_error = None
    install_model_servers(app)
    app.state.coding_docker_tasks = {}
    app.state.docker_controller = None
    app.state.image_service = ImageService(
        cache_root=app_settings.image_cache_root,
        scratch_root=app_settings.image_scratch_root,
        max_bytes=app_settings.image_max_bytes,
        cache_bytes=app_settings.image_cache_bytes,
        home=app_settings.home,
    )
    app.include_router(projects_router)
    app.include_router(project_docker_router)
    app.include_router(restore_router)
    app.include_router(auto_router)
    app.include_router(workflow_library_router)
    app.include_router(workflows_router)
    app.include_router(chat_router)
    app.include_router(files_router)
    app.include_router(sessions_router)
    app.include_router(runs_router)
    app.include_router(usage_router)
    app.include_router(questions_router)
    app.include_router(requests_router)
    app.include_router(downloads_router)
    app.include_router(events_router)
    app.include_router(conversions_router)
    app.include_router(notes_router)
    app.include_router(model_servers_router)
    app.include_router(settings_router)
    app.include_router(picker_router)

    @app.exception_handler(NotFoundError)
    async def not_found(_: Request, exc: NotFoundError):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(ConflictError)
    async def conflict(_: Request, exc: ConflictError):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(CodeExecutionLocalOnly)
    async def code_execution_local_only(_: Request, exc: CodeExecutionLocalOnly):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(StorageError)
    async def storage_error(_: Request, exc: StorageError):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request, q: str = "", sort: str = DEFAULT_SORT, page: str = "1"):
        return await render_index(request, q=q, sort=sort, page=page)

    @app.get("/projects/{project_id}")
    async def project_primary(request: Request, project_id: str):
        project = request_project(request, project_id)
        return RedirectResponse(project_url(project.name, "/chat"), status_code=303)

    return app


app = create_app()
