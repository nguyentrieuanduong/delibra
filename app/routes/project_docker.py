"""The Docker part of a project's Code execution settings (core restructure, RS-D6)."""

from __future__ import annotations

from dataclasses import replace

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response

from app.coding import CodingPolicyError, DockerPolicy
from app.docker_backend import DockerInUse, DockerUnavailable, instance_name
from app.platform_support import docker_refusal
from app.project_docker import (
    finish_docker_delete, log_other_vm, require_no_docker_preparation, require_vm_unused, start_docker_preparation,
)
from app.project_routing import request_project
from app.routes.projects import (
    refusal_reason, reject_in_memory_work, render_project_settings, render_refusal, sentence, settings_tab_url,
)
from app.security import require_loopback_client
from app.storage import ConflictError, NotFoundError, ProjectStore, StorageError, utc_now

router = APIRouter()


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
    reject_in_memory_work(request, resolved_project_id)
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
    start_docker_preparation(request.app, resolved_project_id, token)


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
        require_no_docker_preparation(request.app, resolved, None)
        store = ProjectStore(request.app.state.registry.get(resolved))
        # A later Docker turn of an active run would lose its VM.
        store.require_auto_inactive()
        docker = store.coding_policy().docker
        require_no_docker_preparation(request.app, resolved, docker)
        if docker.lima_instance is None and controller.existing_instance(resolved) is None:
            raise StorageError("This project has no Docker VM")
        # Turns without code execution never use the VM: only a lease, or
        # one being taken, refuses.
        require_vm_unused(controller, instance)
        log_other_vm(resolved, docker.lima_instance, instance)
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
    failure = await finish_docker_delete(request.app, resolved, instance, token, local, docker)
    if isinstance(failure, DockerInUse):
        raise ConflictError(str(failure))
    if failure is not None:
        return await render_project_settings(
            request, request.app.state.registry.get(resolved), tab="coding",
            error=f"Docker VM deletion failed: {sentence(str(failure))}", status_code=500,
        )
    return RedirectResponse(settings_tab_url(name, "coding"), status_code=303)
