"""Project registration, naming, and registry removal routes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
import logging
import math
import secrets
from pathlib import Path
import shutil

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.agent_defaults import EFFORT_LEVELS

from app.coding import (
    CHECK_MODEL_DEFAULT_KEY,
    CHECK_MODEL_DEFAULT_VERSION,
    CodingEnvState,
    CodingPolicy,
    CodingPolicyError,
    DockerPolicy,
    DownloadPolicy,
    download_excludes,
    normalize_git_exclude,
    normalize_guidance_paths,
    normalize_network_allowlist,
    normalize_skill_paths,
    preset_guidance_lists,
    private_resolution_warnings,
    version_at_least,
)
from app import browser_env, converter_env, converter_formats as cf
from app.converter_models import models_state
from app.image_view import human_size
from app.project_git import default_git_exclude, ensure_local_excludes
from app.project_list import DEFAULT_SORT, SORTS, list_projects
from app.code_execution import (
    folder_conflict,
    global_code_roots,
    normalize_code_roots,
    normalize_env_folder,
    project_code_reason,
    project_has_code_execution,
)
from app.routes.guards import code_local_only, require_local_for_project
from app.coding_env import ENV_TOOL_CHOICES, EnvTool, prepare_env, server_environment
from app.docker_backend import (
    LIMA_HOST_LOOPBACK_VERSION, DockerInUse, DockerUnavailable, dotted, instance_name, shown_reason,
)
from app.download_store import written_folders
from app.global_instruction import GlobalInstructionError, read_global_instruction
from app.models import DockerBackendState, Project, holds_native_chat
from app.platform_support import capabilities, code_execution_refusal, converter_refusal, docker_refusal
from app.notes import NoteStore, chat_note_store
from app.project_reset import CLEAR_SCOPES, PartialClearError, clear_project
from app.restore import list_archives, recover as recover_restore
from app.remove_build_runs import remove_build_runs_locked
from app.project_routing import request_project
from app.prompts import CATALOGUE, PromptError, checked_template, display_prompts, pass_template, prompt_cards
from app.routes.settings import prompt_preview_response
from app.questions import QuestionStore
from app.security import (
    CODING_ONLY_HERE,
    PROMPT_ONLY_HERE,
    is_loopback_client,
    require_loopback_client,
    validate_field,
)
from app.storage import (
    ConflictError,
    NotFoundError,
    ProjectStore,
    StorageError,
    normalize_project_name,
    normalize_writable_roots,
    utc_now,
)
from app.urls import project_url
from app.views import project_card


router = APIRouter()
RESET_SCOPES = frozenset({"questions", "notes", "context", "all", *CLEAR_SCOPES})
PROJECT_TABS = (
    ("general", "General"),
    ("prompts", "Prompts"),
    ("coding", "Code execution"),
    ("agents", "Agents"),
    ("reset", "Reset"),
)
PROJECT_TAB_NAMES = frozenset(key for key, _label in PROJECT_TABS)


def sentence(text: str) -> str:
    """Pop-up text starts with a capital (user standard); messages start lower-case."""

    return text[:1].upper() + text[1:]


def nothing_saved(reason: str) -> str:
    """The page alert for a refused settings form (user standard: capitalised)."""

    return f"Nothing was saved: {sentence(reason)}"


def refusal_reason(exc: HTTPException | StorageError) -> tuple[str, int]:
    """A refusal's text and status: a conflict (an Auto run, a busy agent or
    VM) answers 409, a validation refusal 422."""

    if isinstance(exc, HTTPException):
        return str(exc.detail), exc.status_code
    return str(exc), 409 if isinstance(exc, ConflictError) else 422


def settings_tab_url(project_name: str, tab: str) -> str:
    """General keeps the old /settings URL, so existing links land on it."""

    return project_url(project_name, "/settings" if tab == "general" else f"/settings/{tab}")


LOCKED_ON_TAB: dict[str, tuple[str, str] | None] = {
    "general": None,
    "prompts": None,
    "coding": ("coding on/off and Docker", "are"),
    "agents": ("editing and deleting agents", "are"),
    "reset": ("resets", "are"),
}


def _settings_lock_context(store: ProjectStore, tab: str) -> dict[str, object]:
    auto_id = store.active_auto_run_id()
    number: int | None = None
    if auto_id is not None:
        try:
            number = store.load_auto_run(auto_id).number
        except StorageError:
            number = None
    locked = LOCKED_ON_TAB[tab]
    return {
        "lock_active": auto_id is not None,
        "lock_line": (
            f"Auto run #{number} is active: {locked[0]} {locked[1]} locked until it ends."
            if auto_id is not None and locked is not None and number is not None
            else (
                f"An Auto run is active: {locked[0]} {locked[1]} locked until it ends."
                if auto_id is not None and locked is not None
                else None
            )
        ),
    }


def _project_path(value: str) -> Path:
    value = validate_field(value, "Path", maximum=4_096)
    candidate = Path(value)
    if not candidate.is_absolute():
        raise HTTPException(status_code=422, detail="Project path must be absolute")
    return candidate


def _writable_roots_field(value: str) -> list[str]:
    validated = validate_field(
        value,
        "Writable roots",
        maximum=65_536,
        allow_empty=True,
    )
    return normalize_writable_roots(
        [line.strip() for line in validated.splitlines() if line.strip()]
    )


def _reject_running_sessions(store: ProjectStore) -> None:
    sessions = store.list_sessions()
    if any(session.status == "running" for session in sessions):
        raise ConflictError("project has a running agent")


def _reject_in_memory_work(request: Request, project_id: str) -> None:
    if request.app.state.manager.has_active_project(project_id):
        raise ConflictError("project has active agent work")
    if request.app.state.auto_manager.has_active_project(project_id):
        raise ConflictError("project has active Auto work")


LOGGER = logging.getLogger(__name__)


def _start_env_creation(app, project_id: str, token: str, tool: EnvTool, folder: str | None) -> None:
    tasks = app.state.coding_env_tasks
    task = asyncio.create_task(
        _create_env(app, project_id, token, tool, folder), name=f"delibra-coding-env-{project_id}"
    )
    tasks[project_id] = task

    def forget(done: asyncio.Task) -> None:
        if tasks.get(project_id) is done:
            tasks.pop(project_id, None)

    task.add_done_callback(forget)


async def _save_env_result(app, project_id: str, token: str, result: CodingEnvState) -> None:
    # `token` is the `updated_at` of the "creating" state this task owns: a
    # late task must never overwrite a newer attempt.
    async with app.state.locks.registry_project_sessions(project_id):
        store = ProjectStore(app.state.registry.get(project_id))
        current = store.coding_policy().env
        if current.status == "creating" and current.updated_at == token:
            if result.status == "ready":
                # The folder may have changed: .git/info/exclude names it before the
                # environment shows as ready (R1-R5).
                await _refresh_local_excludes(store.project, replace(store.coding_policy(), env=result))
            store.set_coding_env(result)


def _env_tool(value: str) -> EnvTool:
    if value not in ENV_TOOL_CHOICES:
        raise StorageError("Create with: choose conda, uv or venv")
    return value


async def _create_env(app, project_id: str, token: str, tool: EnvTool, folder: str | None) -> None:
    store = ProjectStore(app.state.registry.get(project_id))
    # The creating state's folder: the one typed, or the one recorded before (R1-C3).
    previous = store.coding_policy().env.dir
    try:
        result = await prepare_env(
            store.project_path, environ=server_environment(), tool=tool, folder=folder,
            previous_dir=previous,
            # Never granted as base-interpreter reads (R1-C1).
            forbidden_reads=(
                app.state.settings.home,
                *(Path(item.path).resolve() for item in app.state.registry.list_projects()
                  if item.id != project_id),
            ),
        )
    except asyncio.CancelledError:
        await _save_env_result(
            app, project_id, token,
            CodingEnvState(
                status="error",
                error="Environment creation was cancelled; retry to continue",
                updated_at=utc_now(),
                dir=previous,
            ),
        )
        raise
    except Exception as exc:  # recorded for the user; never leave "creating"
        LOGGER.exception("Coding environment creation failed for project %s", project_id)
        result = CodingEnvState(
            status="error", error=f"Environment creation failed: {exc}", updated_at=utc_now(),
            dir=previous,
        )
    await _save_env_result(app, project_id, token, result)


def recover_interrupted_docker(store: ProjectStore, controller) -> None:
    """A "preparing"/"deleting" state at startup means the server died mid-way."""

    docker = store.coding_policy().docker
    if docker.status not in ("preparing", "deleting"):
        return
    if docker.status == "deleting" and docker.backend == "local":
        # Deleting a local project's leftover VM was interrupted: local
        # Docker stays, and the VM name stays so Delete can be retried.
        store.set_coding_docker(replace(docker, status="ready", updated_at=utc_now()))
        return
    preparing = docker.status == "preparing"
    store.set_coding_docker(
        DockerPolicy.failed(
            "Docker preparation was interrupted; retry to continue"
            if preparing
            else "Docker VM deletion was interrupted; delete again to continue",
            # `limactl create` may have run: keep the disk deletable.
            instance=docker.lima_instance or controller.existing_instance(store.project.id),
            updated_at=utc_now(),
            enabled=docker.enabled and preparing,
        )
    )


def _docker_without_vm(docker: DockerPolicy) -> DockerPolicy:
    """The record once the project's VM is gone: a local backend stays."""

    if docker.backend == "local" and docker.status == "ready":
        return replace(docker, lima_instance=None, updated_at=utc_now())
    return DockerPolicy(updated_at=utc_now())


def _reconcile_docker(store: ProjectStore, controller) -> None:
    """An adopted manifest's Docker record matches the canonical disk (P4).

    Its VM may have been deleted while the project was not registered (an
    orphan Delete): the record then says `absent`, not `ready` without a VM.
    """

    recover_interrupted_docker(store, controller)
    docker = store.coding_policy().docker
    if docker.lima_instance is not None and (
        # A manifest can be edited: only the project's own VM is kept (review S-L1).
        docker.lima_instance != instance_name(store.project.id)
        or controller.existing_instance(store.project.id) is None
    ):
        store.set_coding_docker(_docker_without_vm(docker))


def _require_no_docker_preparation(app, project_id: str, docker: DockerPolicy | None) -> None:
    """Refuse while the VM may be half made or half deleted (P4).

    The task covers a first preparation whose state cannot be read (the
    folder moved); `docker` is None when the manifest cannot be read.
    """

    task = app.state.coding_docker_tasks.get(project_id)
    if (task is not None and not task.done()) or (docker is not None and docker.status == "preparing"):
        raise ConflictError("Docker is preparing; wait for it to finish")
    if docker is not None and docker.status == "deleting":
        raise ConflictError("Docker is deleting; wait for it to finish")


VM_BUSY = "the Docker VM is busy: a turn is using it, or it is starting or stopping; try again shortly"


def _require_vm_unused(controller, instance: str) -> None:
    """Before any write: a turn holds the VM, or is cold-starting it (review M1)."""

    if controller.busy(instance):
        raise ConflictError(VM_BUSY)


def _log_other_vm(project_id: str, stored: str | None, canonical: str) -> None:
    if stored is not None and stored != canonical:
        # Only the project's own VM is ever deleted: a manifest can be edited.
        LOGGER.warning(
            "Project %s's manifest names Docker VM %s, not its own %s; that VM is left alone",
            project_id, stored, canonical,
        )


async def _settle_restore_locked(request: Request, path: Path) -> None:
    """Undo or finish an interrupted restore in a folder that is about to be opened, before anything
    of it is read and before its access is reset. The caller holds the registry lock."""

    path = path.resolve()
    if any(Path(item.path) == path for item in request.app.state.registry.list_projects()):
        return  # refused right after this, and it may be in the middle of a restore
    try:
        await asyncio.to_thread(recover_restore, path / ".delibra")
    except OSError as exc:
        raise StorageError(f"An interrupted restore in this folder could not be undone: {exc}") from exc


def _registration_check(app, loopback: bool):
    """Before an adopted project is listed (R3-S3-1: a failure registers nothing)."""

    def check(project) -> None:
        store = ProjectStore(project)
        if not loopback:
            # The manifest may have been written by an agent (R2-S2-1).
            store.reset_code_execution()
        _reconcile_docker(store, app.state.docker_controller)

    return check


@router.post("/projects")
async def register_project(
    request: Request,
    name: str = Form(...),
    path: str = Form(...),
):
    try:
        name = normalize_project_name(name)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    candidate = _project_path(path)
    async with request.app.state.locks.registry_lock:
        await _settle_restore_locked(request, candidate)
        project = request.app.state.registry.register(
            name, candidate, before_save=_registration_check(request.app, is_loopback_client(request)),
        )
    return RedirectResponse(project_url(project.name, "/chat"), status_code=303)


@router.post("/projects/{project_id}/rebind")
async def rebind_project(
    request: Request,
    project_id: str,
    path: str = Form(...),
):
    candidate_path = _project_path(path)
    project = request_project(request, project_id)
    resolved_project_id = project.id
    registry = request.app.state.registry
    async with request.app.state.locks.registry_lock:
        await _settle_restore_locked(request, candidate_path)
    candidate = registry.preview_rebind(resolved_project_id, candidate_path)
    candidate_store = ProjectStore(candidate)
    session_ids = [session.id for session in candidate_store.list_sessions()]
    async with request.app.state.locks.registry_project_sessions(
        resolved_project_id,
        session_ids,
    ):
        _reject_in_memory_work(request, resolved_project_id)
        # A chat lease taken before the locks shares the old path (review LL5).
        if request.app.state.docker_controller.busy(instance_name(resolved_project_id)):
            raise ConflictError(VM_BUSY)
        candidate = registry.preview_rebind(resolved_project_id, candidate_path)
        candidate_store = ProjectStore(candidate)
        candidate_store.clear_native_session_ids_for_relocation()
        candidate_store.migrate_session_directories()
        for session in candidate_store.list_sessions():
            candidate_store.reconcile_session(session.id)
        auto_migration = candidate_store.migrate_auto_run_directories()
        request.app.state.auto_manager.reconcile_store_locked(
            candidate_store,
            auto_migration.readable_records,
        )
        if not is_loopback_client(request):
            # The manifest at the new path may have been written by an agent (R2-S2-1).
            candidate_store.reset_code_execution()
        rebound = registry.rebind(resolved_project_id, candidate_path)
    return RedirectResponse(
        project_url(rebound.name, "/chat"),
        status_code=303,
    )


async def render_index(
    request: Request,
    *,
    q: str = "",
    sort: str = DEFAULT_SORT,
    page: str = "1",
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    """The project list; a refused form (unregister) passes its error back."""

    registry = request.app.state.registry
    try:
        number = int(page)
    except ValueError:
        number = 1
    # stat calls per project: off the event loop.
    listing = await asyncio.to_thread(list_projects, registry.list_projects(), q, sort, number)
    controller = request.app.state.docker_controller

    def vm_disk(project_id: str) -> str | None:
        # The unregister confirmation names what goes with the project (P4).
        instance = controller.existing_instance(project_id)
        return None if instance is None else human_size(controller.disk_usage(instance))

    disks = await asyncio.to_thread(lambda: [vm_disk(item.project.id) for item in listing.projects])
    cards = [
        {**project_card(item.project, request.app.state.restore_gate.reason(item.project.id)), "registered": item.registered, "activity": item.activity,
         "vm_disk": disk}
        for item, disk in zip(listing.projects, disks, strict=True)
    ]
    # A history-cache miss asks for the whole page even though it is an htmx request.
    partial = (
        error is None
        and request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-History-Restore-Request") != "true"
    )
    response = request.app.state.templates.TemplateResponse(
        request=request,
        name="_project_list.html" if partial else "index.html",
        context={
            "listing": listing,
            "sorts": SORTS,
            "project_cards": cards,
            "health": request.app.state.health,
            "error": error,
        },
        status_code=status_code,
    )
    response.headers["Vary"] = "HX-Request"
    return response


@router.post("/projects/{project_id}/unregister")
async def unregister_project(request: Request, project_id: str):
    """The project's VM goes with it (P4): reserved in the registry write that
    unregisters, deleted outside the lock, and listed as an orphan if that fails.
    A refusal pops up over the project list (review round 1, M2)."""

    try:
        return await _unregister_project(request, project_id)
    except NotFoundError:
        raise
    except (StorageError, HTTPException) as exc:
        reason, status = refusal_reason(exc)
        return await render_index(request, error=f"Could not unregister: {sentence(reason)}", status_code=status)


async def _unregister_project(request: Request, project_id: str):
    project = request_project(request, project_id)
    resolved_project_id = project.id
    controller = request.app.state.docker_controller
    async with request.app.state.locks.registry_project_sessions(resolved_project_id):
        project = request.app.state.registry.get(resolved_project_id)
        try:
            store = ProjectStore(project)
        except StorageError:
            store = None
        docker = None
        if store is not None:
            try:
                active_id = store.active_auto_run_id()
                if active_id is not None:
                    store.load_auto_run(active_id)
                docker = store.coding_policy().docker
            except StorageError:
                store, docker = None, None
            else:
                if active_id is not None:
                    raise ConflictError("project has an active Auto run")
                _reject_running_sessions(store)
        if store is None:
            _reject_in_memory_work(request, resolved_project_id)
        _require_no_docker_preparation(request.app, resolved_project_id, docker)
        # The canonical disk decides, not the manifest: it may be unreadable.
        vm = controller.existing_instance(resolved_project_id)
        if vm is not None:
            require_loopback_client(request, "Only this machine can delete a project's Docker VM")
            _require_vm_unused(controller, vm)
        claim = secrets.token_hex(8) if vm is not None else None
        request.app.state.registry.unregister(resolved_project_id, vm_claim=claim)
    if vm is not None:
        _log_other_vm(resolved_project_id, docker.lima_instance if docker else None, vm)
        deleted = False
        try:
            await controller.delete(vm)
            deleted = True
        except DockerUnavailable as exc:
            # The project is unregistered either way; the global settings list the VM.
            LOGGER.warning("Docker VM %s of unregistered project %s was not deleted: %s",
                           vm, resolved_project_id, exc)
        finally:
            # Any other failure, or a cancel, must not leave it "deleting" (review L2).
            async with request.app.state.locks.registry_lock:
                if deleted and store is not None:
                    # Re-registering the folder then shows no VM. The deleting
                    # entry keeps any registration out until finish_orphan.
                    try:
                        store.set_coding_docker(_docker_without_vm(store.coding_policy().docker))
                    except StorageError as exc:
                        LOGGER.warning("Project %s's Docker record was not cleared: %s", resolved_project_id, exc)
                request.app.state.registry.finish_orphan(vm, claim, deleted=deleted)
    return RedirectResponse("/", status_code=303)


@router.post("/projects/{project_id}/auto-migration/retry")
async def retry_auto_migration(request: Request, project_id: str):
    project = request_project(request, project_id)
    resolved_project_id = project.id
    store = ProjectStore(project)
    session_ids = [session.id for session in store.list_sessions()]
    async with request.app.state.locks.registry_project_sessions(
        resolved_project_id,
        session_ids,
    ):
        project = request.app.state.registry.get(resolved_project_id)
        store = ProjectStore(project)
        current_session_ids = [session.id for session in store.list_sessions()]
        if set(current_session_ids) != set(session_ids):
            raise ConflictError("project sessions changed during Auto migration retry")
        _reject_in_memory_work(request, resolved_project_id)
        status = store.migrate_auto_run_directories()
        request.app.state.auto_manager.reconcile_store_locked(
            store,
            status.readable_records,
        )
        await remove_build_runs_locked(store, request.app.state.settings.auto_questions_view_limit)
    return RedirectResponse(
        settings_tab_url(project.name, "general"),
        status_code=303,
    )


@router.post("/projects/{project_id}/reset")
async def reset_project(request: Request, project_id: str, scope: str = Form(...)):
    """Refresh (questions, notes, context, or all three) or clear and reset."""

    if scope not in RESET_SCOPES:
        raise StorageError("unknown reset scope")
    project = request_project(request, project_id)
    resolved_project_id = project.id
    session_ids = [session.id for session in ProjectStore(project).list_sessions()]
    controller = request.app.state.docker_controller
    vm = deleting = local = None
    try:
        async with request.app.state.locks.registry_project_sessions(
            resolved_project_id, session_ids
        ):
            _reject_in_memory_work(request, resolved_project_id)
            project = request.app.state.registry.get(resolved_project_id)
            store = ProjectStore(project)
            store.require_auto_inactive()
            if sorted(session.id for session in store.list_sessions()) != sorted(session_ids):
                raise ConflictError("agents changed while clearing; try again")
            if scope == "full":
                # The full level deletes the project's VM too (P4).
                docker = store.coding_policy().docker
                _require_no_docker_preparation(request.app, resolved_project_id, docker)
                vm = controller.existing_instance(resolved_project_id)
                if vm is not None:
                    require_loopback_client(request, "Only this machine can delete a project's Docker VM")
                    # Before anything is cleared (review M1).
                    _require_vm_unused(controller, vm)
                    _log_other_vm(resolved_project_id, docker.lima_instance, vm)
            if scope in CLEAR_SCOPES:
                # In-memory checks stay on the event loop; zipping goes off it.
                request.app.state.manager.require_all_quiescent_locked(
                    store, resolved_project_id
                )
                await asyncio.to_thread(
                    clear_project,
                    store,
                    scope,
                    view_limit=request.app.state.settings.auto_questions_view_limit,
                )
                if vm is not None:
                    deleting = utc_now()
                    # Read after the reset: its idle time is the default again.
                    docker = store.coding_policy().docker
                    # A local backend outlives the leftover VM, as Delete Docker VM keeps it (review L7).
                    local = docker if docker.backend == "local" and docker.status == "ready" else None
                    store.set_coding_docker(
                        replace(local, status="deleting", updated_at=deleting)
                        if local is not None
                        else DockerPolicy(status="deleting", lima_instance=vm, updated_at=deleting)
                    )
            else:
                # Context first: it has the strictest checks (every agent idle), so a
                # refusal happens before any store is written.
                if scope in {"context", "all"}:
                    request.app.state.manager.clear_contexts_locked(store, resolved_project_id)
                if scope in {"questions", "all"}:
                    QuestionStore(
                        store.root, request.app.state.settings.auto_questions_view_limit
                    ).dismiss_all()
                if scope in {"notes", "all"}:
                    NoteStore(store.root).clear()
                    for session in store.list_sessions():
                        chat_note_store(store, session.id).clear()
    except NotFoundError:
        raise
    except PartialClearError as exc:
        return await render_project_settings(
            request, project, tab="reset", error=str(exc), status_code=500
        )
    except StorageError as exc:
        message = str(exc)
        lead = "Nothing was cleared" if scope in CLEAR_SCOPES else "Could not clear"
        return await render_project_settings(
            request,
            project,
            tab="reset",
            error=f"{lead}: {sentence(message)}",
            status_code=409 if isinstance(exc, ConflictError) else 422,
        )
    if deleting is not None:
        failure = await _finish_docker_delete(request.app, resolved_project_id, vm, deleting, local, docker)
        if failure is not None:
            return await render_project_settings(
                request, project, tab="reset", error=f"Docker VM deletion failed: {sentence(str(failure))}",
                status_code=409 if isinstance(failure, DockerInUse) else 500,
            )
    return RedirectResponse(settings_tab_url(project.name, "reset"), status_code=303)


async def _finish_docker_delete(
    app, project_id: str, instance: str, token: str, local: DockerPolicy | None, previous: DockerPolicy
) -> DockerUnavailable | None:
    """Delete the VM outside the locks, then record the end state if the
    "deleting" state is still this request's. Returns the failure, if any.

    `previous` is the record before "deleting": a turn that took the VM in
    the meantime leaves it as it was (review M1)."""

    try:
        await app.state.docker_controller.delete(instance)
        result = _docker_without_vm(local) if local is not None else DockerPolicy(updated_at=utc_now())
        failure = None
    except DockerInUse as exc:
        failure = exc
        result = previous
    except DockerUnavailable as exc:
        failure = exc
        result = (
            replace(local, updated_at=utc_now())
            if local is not None
            # Kept deletable: Delete Docker VM retries.
            else DockerPolicy.failed(f"Docker VM deletion failed: {shown_reason(exc)}",
                                     instance=instance, updated_at=utc_now(), enabled=False)
        )
    async with app.state.locks.registry_project_sessions(project_id):
        store = ProjectStore(app.state.registry.get(project_id))
        current = store.coding_policy().docker
        if current.status == "deleting" and current.updated_at == token:
            store.set_coding_docker(result)
    return failure


@router.post("/projects/{project_id}/prompts/{prompt_id}")
async def save_project_prompt(
    request: Request,
    project_id: str,
    prompt_id: str,
    template: str = Form(""),
    action: str = Form("save"),
):
    # Allowed LAN clients may edit project prompts (user decision 2026-11-16).
    if prompt_id not in CATALOGUE or action not in ("save", "use_global"):
        raise HTTPException(status_code=404, detail="Unknown prompt")
    if not CATALOGUE[prompt_id].lan_editable:
        require_loopback_client(request, PROMPT_ONLY_HERE)
    project = request_project(request, project_id)
    # Every LAN-editable prompt reaches code-execution turns too (discussion turns,
    # the skills note, Pass, Compact): this machine only while an agent has the flag.
    require_local_for_project(request, ProjectStore(project))
    resolved_project_id = project.id
    try:
        text = checked_template(prompt_id, template) if action == "save" else None
        async with request.app.state.locks.registry_project_sessions(resolved_project_id):
            project = request.app.state.registry.get(resolved_project_id)
            ProjectStore(project).set_prompt_override(prompt_id, text)
    except NotFoundError:
        raise
    except (PromptError, StorageError) as exc:
        return await render_refusal(request, project, "prompts", exc, {f"prompt:{prompt_id}": template})
    return RedirectResponse(
        settings_tab_url(project.name, "prompts") + f"#prompt-{prompt_id}", status_code=303
    )


@router.post("/projects/{project_id}/prompts/{prompt_id}/preview", response_class=HTMLResponse)
async def preview_project_prompt(request: Request, project_id: str, prompt_id: str, template: str = Form("")):
    if prompt_id in CATALOGUE and not CATALOGUE[prompt_id].lan_editable:
        require_loopback_client(request, PROMPT_ONLY_HERE)
    request_project(request, project_id)
    return prompt_preview_response(request, prompt_id, template)


@router.post("/projects/{project_id}/writable-roots")
async def save_writable_roots(
    request: Request,
    project_id: str,
    writable_roots: str = Form(""),
    create_missing_writable_roots: bool = Form(False),
):
    # What every agent may write: this machine only, like the other agent-capability
    # settings (user decision 2026-11-18).
    require_loopback_client(request)
    project = request_project(request, project_id)
    resolved_project_id = project.id
    try:
        # Next turn (design 2026-11-15/16): turns read these when they start.
        async with request.app.state.locks.registry_project_sessions(resolved_project_id):
            project = request.app.state.registry.get(resolved_project_id)
            store = ProjectStore(project)
            store.set_writable_roots(
                _writable_roots_field(writable_roots),
                create_missing=create_missing_writable_roots,
            )
    except (ConflictError, NotFoundError):
        raise  # A conflict or a gone project keep their 409/404.
    except StorageError as exc:
        message = str(exc)
        return await render_project_settings(
            request,
            project,
            error=nothing_saved(message),
            writable_roots_text=writable_roots,
            create_missing_writable_roots=create_missing_writable_roots,
            status_code=422,
        )
    return RedirectResponse(
        settings_tab_url(project.name, "general"),
        status_code=303,
    )


async def _refresh_local_excludes(project: Project, policy: CodingPolicy) -> None:
    """Keep .git/info/exclude in step with coding mode and the download folders."""

    try:
        try:
            used_folders = written_folders(ProjectStore(project).root, policy.downloads.folder)
        except StorageError:
            # Only `git status` noise: build commits fail closed on their own.
            used_folders = set()
        await ensure_local_excludes(
            ProjectStore(project).project_path,
            policy.git_exclude,
            trailing=download_excludes(policy, used_folders),
            env_dir=policy.env.dir,
        )
    except (OSError, StorageError):
        LOGGER.warning(
            "Could not update .git/info/exclude for project %s", project.id, exc_info=True
        )


async def _save_coding_part(
    request: Request,
    project_id: str,
    change: Callable[[CodingPolicy], CodingPolicy],
    *,
    locked: bool,
    typed: dict[str, str],
    refresh_excludes: bool,
    tab: str = "coding",
    env_tool: str = "auto",
    env_folder: str = "",
) -> Response:
    """Save one form of the coding policy: replace its fields, keep every other saved field."""

    project = request_project(request, project_id)
    resolved_project_id = project.id
    try:
        async with request.app.state.locks.registry_project_sessions(resolved_project_id):
            project = request.app.state.registry.get(resolved_project_id)
            store = ProjectStore(project)
            if locked:
                _reject_in_memory_work(request, resolved_project_id)
                store.require_auto_inactive()
            current = store.coding_policy()
            tool = _env_tool(env_tool)
            folder = normalize_env_folder(env_folder)
            try:
                updated = change(current)
            except CodingPolicyError as exc:
                raise StorageError(str(exc)) from exc
            token = None
            # Ubuntu U1 (review B-F1): no form starts an environment where code execution cannot run.
            if updated.enabled and current.env.status == "absent" and capabilities().code_execution:
                token = utc_now()
                updated.env = CodingEnvState(
                    status="creating", updated_at=token, dir=folder or current.env.dir
                )
            # Downloads never land in the environment, whichever form moved a folder.
            conflict = folder_conflict(updated)
            if conflict is not None:
                raise StorageError(conflict)
            store.replace_coding_policy(updated)
            if token is not None:
                _start_env_creation(request.app, resolved_project_id, token, tool, folder)
            if refresh_excludes and updated.enabled:
                # Under the project lock that build commits also take: they read
                # this file, and these saves are allowed while Auto runs.
                await _refresh_local_excludes(project, updated)
    except NotFoundError:
        raise  # A gone project keeps its 404.
    except StorageError as exc:
        # A locked form saved just before the 5-second lock poll noticed Auto
        # starting gets the same pop-up, with 409 (ConflictError) instead of 422.
        return await render_refusal(request, project, tab, exc, typed)
    return RedirectResponse(settings_tab_url(project.name, tab), status_code=303)


@router.post("/projects/{project_id}/coding")
async def save_coding_mode(
    request: Request,
    project_id: str,
    enabled: bool = Form(False),
    # Used only when no environment exists yet ("auto": conda, else uv, else venv).
    env_tool: str = Form("auto"),
    # Empty: detect .venv, venv or envs, else create one.
    env_folder: str = Form(""),
):
    require_loopback_client(request, CODING_ONLY_HERE)
    sent = await request.form()
    # Only what was submitted comes back: the environment form shows the
    # recorded folder otherwise (R1-U3).
    typed = {"enabled": "true" if enabled else ""} | {
        key: str(sent[key]) for key in ("env_tool", "env_folder") if key in sent
    }
    def change(current: CodingPolicy) -> CodingPolicy:
        # Ubuntu U1: switching on is refused where code execution cannot run; off stays allowed.
        refusal = code_execution_refusal() if enabled else None
        if refusal is not None:
            raise StorageError(refusal)
        return replace(current, enabled=enabled)

    return await _save_coding_part(
        request, project_id, change,
        locked=True, refresh_excludes=True, typed=typed,
        env_tool=env_tool, env_folder=env_folder,
    )


def _global_code_roots_or_none(home: Path) -> list[str] | None:
    """The global list for the project tab's box; None when config.json holds an
    invalid one (the Settings page names the problem)."""

    try:
        return global_code_roots(home)
    except (StorageError, ValueError):
        return None


@router.post("/projects/{project_id}/code-roots")
async def save_code_roots(
    request: Request,
    project_id: str,
    code_roots: str = Form(""),
    action: str = Form("save"),
):
    """Save this project's own default roots for code execution, or Reset to
    global (null: the project follows the global list, later edits included)."""

    require_loopback_client(request, CODING_ONLY_HERE)
    if action not in ("save", "reset"):
        raise HTTPException(status_code=422, detail="Unknown action")
    lines = [line.strip() for line in code_roots.splitlines() if line.strip()]
    home = request.app.state.settings.home

    def change(current: CodingPolicy) -> CodingPolicy:
        if action == "reset":
            return replace(current, code_roots=None)
        roots = normalize_code_roots(lines)
        # Inside the save, so an invalid global list pops up like any refusal (R1-U4).
        global_roots = global_code_roots(home)
        # The global list saved unchanged keeps following it (documented choice).
        following = current.code_roots is None and roots == global_roots
        return replace(current, code_roots=None if following else roots)

    return await _save_coding_part(
        request, project_id, change, locked=False,
        typed={"code_roots": code_roots}, refresh_excludes=False,
    )


@router.post("/projects/{project_id}/coding/git-exclude")
async def save_git_exclude(
    request: Request,
    project_id: str,
    git_exclude: str | None = Form(None),
    git_exclude_preset: str = Form(""),
):
    require_loopback_client(request)
    sent = await request.form()

    def change(current: CodingPolicy) -> CodingPolicy:
        if git_exclude_preset == "default":
            exclude = None
        elif "git_exclude" not in sent:
            exclude = current.git_exclude
        else:
            lines = (git_exclude or "").splitlines()
            # Unchanged from the default: keep following Delibra's list.
            exclude = None if lines == default_git_exclude() else lines
        return replace(
            current,
            git_exclude=None if exclude is None else normalize_git_exclude(exclude),
        )

    # Never locked (user decision 2026-11-16): the save and a build commit both take
    # the project lock, so the next commit simply reads the new exclude block.
    return await _save_coding_part(
        request, project_id, change, locked=False,
        typed={"git_exclude": git_exclude or ""} if "git_exclude" in sent else {},
        refresh_excludes=True,
    )


@router.post("/projects/{project_id}/coding/guidance")
async def save_coding_guidance(
    request: Request,
    project_id: str,
    guidance_files: str | None = Form(None),
    guidance_skills: str | None = Form(None),
    guidance_preset: str = Form(""),
):
    require_loopback_client(request)
    sent = await request.form()
    typed = {
        key: value or ""
        for key, value in (("guidance_files", guidance_files), ("guidance_skills", guidance_skills))
        if key in sent
    }
    # Off the event loop and before the lock: each file is opened one
    # component at a time, which must not hold the project's sessions.
    preset_guidance: tuple[list[str], list[str]] | None = None
    preset_error: str | None = None
    if guidance_preset:
        preset = next(
            (item for item in request.app.state.settings.guidance_presets
             if item.name == guidance_preset),
            None,
        )
        if preset is None:
            preset_error = f"Unknown guidance preset {guidance_preset!r}; guidance was not changed"
        else:
            try:
                preset_guidance = await asyncio.to_thread(preset_guidance_lists, preset)
            except CodingPolicyError as exc:
                preset_error = f"{exc}; guidance was not changed"

    def change(current: CodingPolicy) -> CodingPolicy:
        if preset_error is not None:
            raise StorageError(preset_error)
        if preset_guidance is not None:
            files, skills = preset_guidance
        else:
            files = (
                [line for line in (guidance_files or "").splitlines() if line.strip()]
                if "guidance_files" in sent
                else current.guidance_files
            )
            skills = (
                [line for line in (guidance_skills or "").splitlines() if line.strip()]
                if "guidance_skills" in sent
                else current.guidance_skills
            )
        return replace(
            current,
            guidance_files=normalize_guidance_paths(files),
            guidance_skills=normalize_skill_paths(skills),
        )

    # Never locked (user decision 2026-11-16): skills reach a running run from its
    # next turn, guidance files from its next run.
    return await _save_coding_part(
        request, project_id, change, locked=False, typed=typed, refresh_excludes=False
    )


@router.post("/projects/{project_id}/coding/network")
async def save_coding_network(
    request: Request,
    project_id: str,
    network_allowlist: str | None = Form(None),
):
    require_loopback_client(request)
    # An emptied box arrives as None, so presence is read from the form itself.
    sent = await request.form()
    if "network_allowlist" not in sent:
        # A form without the box keeps the saved list (and its warnings).
        return await _save_coding_part(
            request, project_id, lambda current: current, locked=False,
            typed={}, refresh_excludes=False,
        )
    text = network_allowlist or ""
    lines = text.splitlines() if text.strip() else []
    try:
        hosts = normalize_network_allowlist(lines)
    except CodingPolicyError as exc:
        hosts, host_error = None, str(exc)
    else:
        host_error = None
    warnings: list[str] = []
    if hosts is not None:
        # DNS before the lock, with a budget: a slow resolver must not hold
        # the project's sessions. Timing out only replaces the warning.
        try:
            warnings = await asyncio.wait_for(
                asyncio.to_thread(private_resolution_warnings, hosts), timeout=5
            )
        except TimeoutError:
            warnings = ["Could not check where the listed hosts resolve (DNS timed out)"]

    def change(current: CodingPolicy) -> CodingPolicy:
        if host_error is not None:
            raise StorageError(host_error)
        return replace(current, network_allowlist=hosts, network_warnings=warnings)

    return await _save_coding_part(
        request, project_id, change, locked=False,
        typed={"network_allowlist": text}, refresh_excludes=False,
    )


DOWNLOAD_TEXT_FIELDS = (
    ("downloads_approval", "approval"),
    ("downloads_check_provider", "check_provider"),
    ("downloads_check_model", "check_model"),
)


@router.post("/projects/{project_id}/download-settings")
async def save_download_settings(
    request: Request,
    project_id: str,
    downloads_folder: str = Form(...),
    downloads_enabled: bool = Form(False),
    downloads_model_check: bool = Form(False),
    downloads_browser_retry: bool = Form(False),
    downloads_page_capture: bool = Form(False),
):
    require_loopback_client(request)
    sent = await request.form()
    # Text and select fields missing from the form keep their saved values;
    # checkboxes are read as sent (an unticked box sends nothing).
    sent_text = {
        field: str(sent[field]) for field, _key in DOWNLOAD_TEXT_FIELDS if field in sent
    }

    def change(current: CodingPolicy) -> CodingPolicy:
        saved = current.downloads.to_dict()
        values = {key: sent_text.get(field, saved[key]) for field, key in DOWNLOAD_TEXT_FIELDS}
        return replace(current, downloads=DownloadPolicy.from_dict({
            **values,
            "enabled": downloads_enabled,
            "folder": downloads_folder,
            "model_check": downloads_model_check,
            "browser_retry": downloads_browser_retry,
            "page_capture": downloads_page_capture,
            "convert": saved["convert"],  # the Document conversion form's own setting
            "check_model": str(values["check_model"]).strip(),
            # What the form sends is a choice, never the old default (Task 2c).
            CHECK_MODEL_DEFAULT_KEY: CHECK_MODEL_DEFAULT_VERSION,
        }))

    return await _save_coding_part(
        request, project_id, change, locked=False,
        typed={
            **sent_text,
            "downloads_folder": downloads_folder,
            "downloads_enabled": "true" if downloads_enabled else "",
            "downloads_model_check": "true" if downloads_model_check else "",
            "downloads_browser_retry": "true" if downloads_browser_retry else "",
            "downloads_page_capture": "true" if downloads_page_capture else "",
        },
        refresh_excludes=True,
        tab="general",
    )


@router.post("/projects/{project_id}/conversion-settings")
async def save_conversion_settings(
    request: Request,
    project_id: str,
    downloads_convert: bool = Form(False),
):
    """Document conversion has its own form; it changes nothing the Downloads form saves."""

    require_loopback_client(request)

    def change(current: CodingPolicy) -> CodingPolicy:
        refusal = (
            converter_refusal()
            if downloads_convert else None
        )
        if refusal is not None:
            raise StorageError(refusal)
        return replace(current, downloads=replace(current.downloads, convert=downloads_convert))

    return await _save_coding_part(
        request, project_id, change, locked=False,
        typed={"downloads_convert": "true" if downloads_convert else ""},
        refresh_excludes=True,  # the converted folder is excluded while conversion is on
        tab="general",
    )


@router.post("/projects/{project_id}/coding/env")
@router.post("/projects/{project_id}/coding/env/retry")
async def prepare_coding_env(
    request: Request,
    project_id: str,
    env_tool: str = Form("auto"),
    env_folder: str = Form(""),
):
    """Prepare the environment again: in the edited Environment folder (adopt or
    create there), or, with the field cleared, by detecting .venv, venv, envs."""

    require_loopback_client(request)
    project = request_project(request, project_id)
    resolved_project_id = project.id
    try:
        refusal = code_execution_refusal()
        if refusal is not None:
            raise StorageError(refusal)
        tool = _env_tool(env_tool)
        folder = normalize_env_folder(env_folder)
        async with request.app.state.locks.registry_project_sessions(resolved_project_id):
            _reject_in_memory_work(request, resolved_project_id)
            project = request.app.state.registry.get(resolved_project_id)
            store = ProjectStore(project)
            store.require_auto_inactive()
            policy = store.coding_policy()
            if not policy.enabled:
                raise StorageError("Allow code execution in this project first")
            if policy.env.status not in ("ready", "error"):
                raise ConflictError("The Python environment is being prepared; wait for it to finish")
            if policy.env.status == "error" and folder in (None, policy.env.dir):
                await _remove_partial_env(store, policy)
            token = utc_now()
            creating = CodingEnvState(
                status="creating", updated_at=token, dir=folder or policy.env.dir
            )
            conflict = folder_conflict(replace(policy, env=creating))
            if conflict is not None:
                raise StorageError(conflict)
            store.set_coding_env(creating)
            _start_env_creation(request.app, resolved_project_id, token, tool, folder)
    except NotFoundError:
        raise
    except StorageError as exc:
        return await render_refusal(
            request, project, "coding", exc, {"env_tool": env_tool, "env_folder": env_folder}
        )
    return RedirectResponse(settings_tab_url(project.name, "coding"), status_code=303)


async def _remove_partial_env(store: ProjectStore, policy: CodingPolicy) -> None:
    """The only deletion in coding mode (D§1): a partial env the failed attempt
    created. rmtree never follows links."""

    envs = store.project_path / policy.env.dir
    partial = (envs.exists() or envs.is_symlink()) and not (envs / "bin" / "python").exists()
    if not partial:
        return
    if not policy.env.created_by_delibra:
        raise StorageError(f"{envs} was not created by Delibra; fix or remove it yourself")
    if envs.is_symlink() or not envs.is_dir() or (envs / "bin").is_symlink():
        raise StorageError(f"{envs} is not a plain directory; Delibra will not delete it")
    await asyncio.to_thread(shutil.rmtree, envs)


def _start_docker_preparation(app, project_id: str, token: str) -> None:
    tasks = app.state.coding_docker_tasks
    task = asyncio.create_task(
        _prepare_docker(app, project_id, token), name=f"delibra-coding-docker-{project_id}"
    )
    tasks[project_id] = task

    def forget(done: asyncio.Task) -> None:
        if tasks.get(project_id) is done:
            tasks.pop(project_id, None)

    task.add_done_callback(forget)


async def _save_docker_result(app, project_id: str, token: str, result: DockerPolicy) -> None:
    # `token` is the `updated_at` of the "preparing" state this task owns.
    async with app.state.locks.registry_project_sessions(project_id):
        store = ProjectStore(app.state.registry.get(project_id))
        current = store.coding_policy().docker
        if current.status == "preparing" and current.updated_at == token:
            result.enabled = current.enabled  # a toggle during preparation wins
            store.set_coding_docker(result)


async def record_docker_backend(app, project_id: str, state: DockerBackendState) -> None:
    """Lima 2.3 amendment: the stored policy follows the Lima that started the VM."""

    async with app.state.locks.registry_project_sessions(project_id):
        try:
            store = ProjectStore(app.state.registry.get(project_id))
        except NotFoundError:
            return  # unregistered since the turn started (review L8)
        current = store.coding_policy().docker
        if current.backend != "lima" or current.status != "ready" or current.lima_instance != state.instance:
            return
        if (current.lima_version, current.host_loopback_closed) == (state.lima_version, state.host_loopback_closed):
            return
        store.set_coding_docker(replace(
            current, lima_version=state.lima_version,
            host_loopback_closed=state.host_loopback_closed, updated_at=utc_now(),
        ))


async def _prepare_docker(app, project_id: str, token: str) -> None:
    store = ProjectStore(app.state.registry.get(project_id))
    controller = app.state.docker_controller
    try:
        result = await controller.prepare_lima(project_id, store.project_path)
    except asyncio.CancelledError:
        # `limactl create` may already have made a disk: keep it deletable.
        await _save_docker_result(
            app, project_id, token,
            DockerPolicy.failed("Docker preparation was cancelled; retry to continue",
                                instance=controller.existing_instance(project_id), updated_at=utc_now()),
        )
        raise
    except Exception as exc:  # recorded for the user; never leave "preparing"
        LOGGER.exception("Docker preparation failed for project %s", project_id)
        result = DockerPolicy.failed(f"Docker preparation failed: {exc}",
                                     instance=controller.existing_instance(project_id), updated_at=utc_now())
    await _save_docker_result(app, project_id, token, result)


def _docker_mutation(request: Request, project_id: str) -> str:
    """Loopback guard and project resolution shared by every Docker route."""

    require_loopback_client(request)
    return request_project(request, project_id).id


async def _docker_platform_refusal(request: Request, project_id: str) -> Response | None:
    """Ubuntu U1: enabling or preparing Docker where this OS has no Docker backend gets
    the settings pop-up; switching off and Delete VM stay allowed."""

    refusal = docker_refusal()
    if refusal is None:
        return None
    return await render_refusal(request, request_project(request, project_id), "coding", StorageError(refusal))


def _locked_docker_store(request: Request, resolved_project_id: str) -> ProjectStore:
    _reject_in_memory_work(request, resolved_project_id)
    store = ProjectStore(request.app.state.registry.get(resolved_project_id))
    store.require_auto_inactive()
    if not store.coding_policy().enabled:
        raise StorageError("Enable coding before Docker")
    return store


def _begin_preparation(request: Request, store: ProjectStore, resolved_project_id: str) -> None:
    token = utc_now()
    previous = store.coding_policy().docker
    store.set_coding_docker(
        DockerPolicy(enabled=True, status="preparing", lima_instance=previous.lima_instance, updated_at=token)
    )
    _start_docker_preparation(request.app, resolved_project_id, token)


@router.post("/projects/{project_id}/coding/docker")
async def save_docker(request: Request, project_id: str, enabled: bool = Form(False)):
    resolved = _docker_mutation(request, project_id)
    if enabled and (refused := await _docker_platform_refusal(request, resolved)) is not None:
        return refused
    async with request.app.state.locks.registry_project_sessions(resolved):
        store = _locked_docker_store(request, resolved)
        docker = store.coding_policy().docker
        if enabled and docker.status == "absent":
            _begin_preparation(request, store, resolved)
        else:
            docker.enabled = enabled
            store.set_coding_docker(docker)
        name = store.project.name
    return RedirectResponse(settings_tab_url(name, "coding"), status_code=303)


@router.post("/projects/{project_id}/coding/docker/retry")
async def retry_docker(request: Request, project_id: str):
    resolved = _docker_mutation(request, project_id)
    if (refused := await _docker_platform_refusal(request, resolved)) is not None:
        return refused
    async with request.app.state.locks.registry_project_sessions(resolved):
        store = _locked_docker_store(request, resolved)
        if store.coding_policy().docker.status != "error":
            raise ConflictError("Docker is not in an error state")
        _begin_preparation(request, store, resolved)
        name = store.project.name
    return RedirectResponse(settings_tab_url(name, "coding"), status_code=303)


@router.post("/projects/{project_id}/coding/docker/lima")
async def switch_docker_to_lima(request: Request, project_id: str):
    resolved = _docker_mutation(request, project_id)
    if (refused := await _docker_platform_refusal(request, resolved)) is not None:
        return refused
    status = await request.app.state.docker_controller.lima_status()
    if not status.available:
        raise StorageError(f"Lima is unavailable: {status.reason}")
    async with request.app.state.locks.registry_project_sessions(resolved):
        store = _locked_docker_store(request, resolved)
        if store.coding_policy().docker.backend != "local":
            raise ConflictError("This project does not use local Docker")
        _begin_preparation(request, store, resolved)
        name = store.project.name
    return RedirectResponse(settings_tab_url(name, "coding"), status_code=303)


@router.post("/projects/{project_id}/coding/docker/local")
async def use_local_docker(request: Request, project_id: str, acknowledge: bool = Form(False)):
    resolved = _docker_mutation(request, project_id)
    if (refused := await _docker_platform_refusal(request, resolved)) is not None:
        return refused
    if not acknowledge:
        raise StorageError("Tick the acknowledgement: local Docker is not isolated")
    controller = request.app.state.docker_controller
    status = await controller.lima_status()
    # Eligibility is decided on this snapshot; the save below requires the
    # same state, so a Retry/prepare that lands during adoption wins.
    checked = ProjectStore(request.app.state.registry.get(resolved)).coding_policy().docker
    if status.available and checked.status != "error":
        raise ConflictError("Lima is available; Delibra uses it instead of local Docker")
    if checked.status in ("preparing", "deleting"):
        raise ConflictError(f"Docker is {checked.status}; wait for it to finish")
    try:
        adopted = await controller.adopt_local()
    except DockerUnavailable as exc:
        raise StorageError(f"Local Docker is unavailable: {exc}") from exc
    # Lima may have become usable while adoption ran: decide again.
    if (await controller.lima_status()).available and checked.status != "error":
        raise ConflictError("Lima is available; Delibra uses it instead of local Docker")
    async with request.app.state.locks.registry_project_sessions(resolved):
        store = _locked_docker_store(request, resolved)
        current = store.coding_policy().docker
        if current.to_dict() != checked.to_dict():
            raise ConflictError("Docker settings changed while local Docker was checked; try again")
        adopted.lima_instance = current.lima_instance  # Delete VM stays possible
        store.set_coding_docker(adopted)
        name = store.project.name
    return RedirectResponse(settings_tab_url(name, "coding"), status_code=303)


@router.post("/projects/{project_id}/coding/docker/idle")
async def save_docker_idle_minutes(request: Request, project_id: str, idle_minutes: str = Form("")):
    resolved = _docker_mutation(request, project_id)
    try:
        minutes = int(idle_minutes.strip())
    except ValueError:
        minutes = None
    refusal = None
    async with request.app.state.locks.registry_project_sessions(resolved):
        store = ProjectStore(request.app.state.registry.get(resolved))
        try:
            store.set_docker_idle_minutes(minutes)
        except CodingPolicyError as exc:
            refusal = exc
        else:
            # A turn already holding the VM ends with the new time (review L5).
            request.app.state.docker_controller.set_idle_minutes(
                instance_name(resolved), store.coding_policy().docker.idle_minutes
            )
    if refusal is not None:  # rendered outside the locks (review L3)
        return await render_refusal(
            request, store.project, "coding", StorageError(str(refusal)), {"idle_minutes": idle_minutes}
        )
    return RedirectResponse(settings_tab_url(store.project.name, "coding"), status_code=303)


@router.post("/projects/{project_id}/coding/docker/stop")
async def stop_docker_vm(request: Request, project_id: str):
    """Stop now: the project's VM, when no turn uses it (P4)."""

    resolved = _docker_mutation(request, project_id)
    project = request.app.state.registry.get(resolved)
    try:
        await request.app.state.docker_controller.stop_now(instance_name(project.id))
    except DockerUnavailable as exc:
        return await render_refusal(request, project, "coding", ConflictError(str(exc)))
    return RedirectResponse(settings_tab_url(project.name, "coding"), status_code=303)


@router.post("/projects/{project_id}/coding/docker/delete")
async def delete_docker_vm(request: Request, project_id: str):
    """Mark "deleting" under the lock, run limactl outside it, then finish.

    The repository never waits on a subprocess under the project locks
    (create() runs git preflight before them); a delete can take 60 s.
    """

    resolved = _docker_mutation(request, project_id)
    try:
        return await _delete_docker_vm(request, resolved)
    except NotFoundError:
        raise
    except StorageError as exc:  # pops up over the tab (review round 1, M2)
        reason, status = refusal_reason(exc)
        try:
            return await render_project_settings(
                request, request.app.state.registry.get(resolved), tab="coding",
                error=f"Could not delete the Docker VM: {sentence(reason)}", status_code=status,
            )
        except StorageError:
            raise exc from None  # the tab cannot be read (the folder moved)


async def _delete_docker_vm(request: Request, resolved: str):
    controller = request.app.state.docker_controller
    # Only the project's own VM, whatever the manifest names (P4).
    instance = instance_name(resolved)
    async with request.app.state.locks.registry_project_sessions(resolved):
        _require_no_docker_preparation(request.app, resolved, None)
        store = ProjectStore(request.app.state.registry.get(resolved))
        # A later Docker turn of an active run would lose its VM.
        store.require_auto_inactive()
        docker = store.coding_policy().docker
        _require_no_docker_preparation(request.app, resolved, docker)
        if docker.lima_instance is None and controller.existing_instance(resolved) is None:
            raise StorageError("This project has no Docker VM")
        # Turns without code execution never use the VM: only a lease, or
        # one being taken, refuses.
        _require_vm_unused(controller, instance)
        _log_other_vm(resolved, docker.lima_instance, instance)
        token = utc_now()
        # A local backend outlives its leftover VM, which no run uses. It is
        # kept through "deleting" so a restart can restore it (startup recovery).
        local = docker if docker.backend == "local" and docker.status == "ready" else None
        store.set_coding_docker(
            replace(local, status="deleting", updated_at=token)
            if local is not None
            else DockerPolicy(status="deleting", lima_instance=instance, updated_at=token)
        )
        name = store.project.name
    failure = await _finish_docker_delete(request.app, resolved, instance, token, local, docker)
    if isinstance(failure, DockerInUse):
        raise ConflictError(str(failure))
    if failure is not None:
        return await render_project_settings(
            request, request.app.state.registry.get(resolved), tab="coding",
            error=f"Docker VM deletion failed: {sentence(str(failure))}", status_code=500,
        )
    return RedirectResponse(settings_tab_url(name, "coding"), status_code=303)


@router.post("/projects/{project_id}/turn-timeout")
async def save_turn_timeout(
    request: Request,
    project_id: str,
    turn_timeout_seconds: str = Form(""),
):
    project = request_project(request, project_id)
    # A longer default is more shell time for agents with code execution (review round 2).
    require_local_for_project(request, ProjectStore(project))
    resolved_project_id = project.id
    text = turn_timeout_seconds.strip()
    # Not a number, or longer than any limit (int() refuses over 4300 digits):
    # let the store's check word the refusal like any bad value.
    seconds: object = int(text) if text.isdecimal() and len(text) <= 18 else text
    try:
        async with request.app.state.locks.registry_project_sessions(
            resolved_project_id
        ):
            project = request.app.state.registry.get(resolved_project_id)
            ProjectStore(project).set_turn_timeout_seconds(
                seconds,
                maximum=request.app.state.settings.max_run_timeout,
            )
    except NotFoundError:
        raise
    except StorageError as exc:
        return await render_refusal(
            request, project, "general", exc, {"turn_timeout_seconds": turn_timeout_seconds}
        )
    return RedirectResponse(
        settings_tab_url(project.name, "general"),
        status_code=303,
    )


@router.post("/projects/{project_id}/global-instruction")
async def save_global_instruction_use(
    request: Request,
    project_id: str,
    use_global_instruction: bool = Form(False),
):
    project = request_project(request, project_id)
    resolved_project_id = project.id
    async with request.app.state.locks.registry_project_sessions(resolved_project_id):
        project = request.app.state.registry.get(resolved_project_id)
        # An unticked checkbox sends nothing; FastAPI refuses a non-boolean
        # value with 422, as for the other checkbox routes here.
        ProjectStore(project).set_use_global_instruction(use_global_instruction)
    return RedirectResponse(settings_tab_url(project.name, "general"), status_code=303)


async def _docker_vm_view(controller, project_id: str, docker: DockerPolicy) -> dict[str, object] | None:
    """The Lima VM's state, disk use and upgrade hint for the Code execution tab.

    Only the project's own VM, named by the record or found on disk (review
    S-L1, L4): Delete Docker VM deletes that one whatever the record says."""

    instance = instance_name(project_id)
    if docker.lima_instance != instance and controller.existing_instance(project_id) is None:
        return None
    state = controller.state(instance)
    disk = await asyncio.to_thread(controller.disk_usage, instance)
    upgrade = (
        docker.backend == "lima" and docker.status == "ready" and docker.lima_version is not None
        and not version_at_least(dotted(LIMA_HOST_LOOPBACK_VERSION), docker.lima_version)
    )
    return {
        "state": state,
        "minutes_left": None if state.seconds_left is None else math.ceil(state.seconds_left / 60),
        "disk": human_size(disk),
        "upgrade_hint": upgrade,
    }


async def render_project_settings(
    request: Request,
    project: Project,
    *,
    tab: str = "general",
    error: str | None = None,
    chat_skills_text: str | None = None,
    writable_roots_text: str | None = None,
    create_missing_writable_roots: bool | None = None,
    typed: dict[str, str] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    """The project settings page; a refused form passes its text and error back."""

    store = ProjectStore(project)
    sessions = store.list_sessions()
    migration = store.session_migration_status()
    migration_issue_lists: dict[str, list[str]] = {}
    for issue in migration.issues:
        migration_issue_lists.setdefault(issue.session_id, []).append(issue.message)
    migration_issues = {
        session_id: tuple(messages)
        for session_id, messages in migration_issue_lists.items()
    }
    auto_migration_issues = store.auto_migration_status().issues + store.build_removal_issues()
    configured_turn_timeout = store.configured_turn_timeout_seconds()
    coding = store.coding_policy()
    selected = converter_env.current_state().selected
    light_formats = cf.label(selected.formats) if selected and selected.formats else None
    docker_lima = (
        await request.app.state.docker_controller.lima_status()
        if coding.docker.enabled
        else None
    )
    docker_vm = await _docker_vm_view(request.app.state.docker_controller, project.id, coding.docker)
    effective_turn_timeout = store.effective_turn_timeout_seconds(
        request.app.state.settings.run_timeout,
        maximum=request.app.state.settings.max_run_timeout,
    )
    archives = list_archives(store.root) if tab == "reset" else []
    restored = request.query_params.get("restored")
    prompt_cards_view: list[dict[str, object]] = []
    if tab == "prompts":
        prompts, problem = display_prompts(request.app.state.settings.home, store)
        error = error or problem
        typed_prompts = {
            key.removeprefix("prompt:"): value
            for key, value in (typed or {}).items() if key.startswith("prompt:")
        }
        # Stable sort: this project's overrides first, catalogue order otherwise.
        prompt_cards_view = sorted(
            prompt_cards(prompts, typed=typed_prompts), key=lambda card: card["source"] != "project"
        )
    try:
        global_text = await asyncio.to_thread(
            read_global_instruction, request.app.state.settings.home
        )
    except GlobalInstructionError as exc:
        global_instruction_state = str(exc)
    else:
        global_instruction_state = "set" if global_text else "empty"
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="project.html",
        context={
            "project": project,
            "sessions": sessions,
            "health": request.app.state.health,
            "effort_levels": EFFORT_LEVELS,
            "auto_active": store.active_auto_run_id() is not None,
            "browser_ready": browser_env.installed(request.app.state.settings.home) is not None,
            "browser_outdated": browser_env.pack_info(request.app.state.settings.home) is not None,
            "legacy_session_ids": frozenset(migration.legacy_session_ids),
            "migration_issues": migration_issues,
            "auto_migration_issues": auto_migration_issues,
            "retired_runs_to_stop": store.retired_runs_to_stop(),
            "pass_prompt_template": pass_template(request.app.state.settings.home, store),
            "archives": archives,
            "archives_here": is_loopback_client(request),
            "restored": restored if any(a.name == restored and a.before_restore for a in archives) else None,
            "writable_roots_text": (
                writable_roots_text
                if writable_roots_text is not None
                else "\n".join(store.effective_writable_roots())
            ),
            "create_missing_writable_roots": (
                create_missing_writable_roots
                if create_missing_writable_roots is not None
                else store.create_missing_writable_roots()
            ),
            "coding": coding,
            "git_exclude_lines": (
                coding.git_exclude if coding.git_exclude is not None else default_git_exclude()
            ),
            "coding_local": is_loopback_client(request),
            "code_reason": project_code_reason(store),
            # LAN-editable prompts lock for the network while an agent has code
            # execution, unless the LAN opt-in lets this client run them.
            "project_code_execution": code_local_only(request, project_has_code_execution(store)),
            "global_code_roots": _global_code_roots_or_none(request.app.state.settings.home),
            "light_formats": light_formats,
            "converter_models": None if light_formats else models_state(request.app.state.settings.home),
            "guidance_presets": request.app.state.settings.guidance_presets,
            "docker_lima": docker_lima,
            "docker_vm": docker_vm,
            "turn_timeout_seconds": effective_turn_timeout,
            "configured_turn_timeout_seconds": configured_turn_timeout,
            "turn_timeout_inherited": configured_turn_timeout is None,
            "max_turn_timeout_seconds": (
                request.app.state.settings.max_run_timeout
            ),
            "chat_skills_text": (
                chat_skills_text
                if chat_skills_text is not None
                else "\n".join(store.chat_skills())
            ),
            "use_global_instruction": store.use_global_instruction(),
            "global_instruction_state": global_instruction_state,
            # Saving a setting that feeds the chat system part asks first (2026-11-19).
            "ongoing_chats": holds_native_chat(sessions),
            # Whether chat skills are on as saved: only switching them on or off asks.
            "chat_skills_on": bool(store.chat_skills()),
            "error": error,
            "tab": tab,
            "tab_label": dict(PROJECT_TABS)[tab],
            "settings_tabs": [
                (key, label, settings_tab_url(project.name, key)) for key, label in PROJECT_TABS
            ],
            "typed": typed or {},
            "prompt_cards": prompt_cards_view,
            **_settings_lock_context(store, tab),
        },
        status_code=status_code,
    )


async def render_refusal(
    request: Request,
    project: Project,
    tab: str,
    exc: HTTPException | StorageError | PromptError,
    typed: dict[str, str] | None = None,
) -> HTMLResponse:
    """A refused settings form: its tab again, the pop-up, and what was typed.

    A conflict (an Auto run or busy agent) answers 409, a validation refusal 422.
    """

    reason, status = refusal_reason(exc)
    return await render_project_settings(
        request, project, tab=tab, error=nothing_saved(reason), typed=typed, status_code=status
    )


@router.get("/projects/{project_id}/settings", response_class=HTMLResponse)
async def project_settings(request: Request, project_id: str) -> HTMLResponse:
    return await render_project_settings(request, request_project(request, project_id))


@router.get("/projects/{project_id}/settings-lock", response_class=HTMLResponse)
async def settings_lock(request: Request, project_id: str, tab: str = "general") -> HTMLResponse:
    if tab not in PROJECT_TAB_NAMES:
        raise HTTPException(status_code=404, detail="Unknown settings tab")
    project = request_project(request, project_id)
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_settings_lock.html",
        context={"project": project, "tab": tab, **_settings_lock_context(ProjectStore(project), tab)},
    )


@router.get("/projects/{project_id}/settings/{tab}", response_class=HTMLResponse)
async def project_settings_tab(request: Request, project_id: str, tab: str) -> HTMLResponse:
    if tab not in PROJECT_TAB_NAMES:
        raise HTTPException(status_code=404, detail="Unknown settings tab")
    return await render_project_settings(request, request_project(request, project_id), tab=tab)


@router.post("/projects/{project_id}/chat-skills")
async def save_chat_skills(
    request: Request,
    project_id: str,
    chat_skills: str = Form(""),
    chat_preset: str = Form(""),
):
    require_loopback_client(request)
    project = request_project(request, project_id)
    resolved_project_id = project.id
    lines = [line for line in chat_skills.splitlines() if line.strip()]
    try:
        # Off the event loop and before the lock, as save_coding does. A preset
        # button copies that preset's skills list (user request 2026-11-02).
        if chat_preset:
            preset = next(
                (
                    item
                    for item in request.app.state.settings.guidance_presets
                    if item.name == chat_preset
                ),
                None,
            )
            if preset is None:
                raise StorageError(
                    f"Unknown guidance preset {chat_preset!r}; the chat skills were not changed"
                )
            paths = (await asyncio.to_thread(preset_guidance_lists, preset))[1]
        else:
            paths = await asyncio.to_thread(normalize_skill_paths, lines)
        # Next turn (design 2026-11-15/16): turns read these when they start.
        async with request.app.state.locks.registry_project_sessions(resolved_project_id):
            project = request.app.state.registry.get(resolved_project_id)
            store = ProjectStore(project)
            store.set_chat_skills(paths)
    except (CodingPolicyError, StorageError) as exc:
        message = str(exc)
        return await render_project_settings(
            request,
            project,
            error=nothing_saved(message),
            chat_skills_text=chat_skills,
            status_code=422,
        )
    return RedirectResponse(settings_tab_url(project.name, "general"), status_code=303)
