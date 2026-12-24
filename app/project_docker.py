"""A project's Docker record: preparing, deleting and recovering its VM (core restructure, RS-D6)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import logging
import math

from app.coding import DockerPolicy, version_at_least
from app.docker_backend import (
    LIMA_HOST_LOOPBACK_VERSION, DockerInUse, DockerUnavailable, dotted, instance_name, shown_reason,
)
from app.image_view import human_size
from app.models import DockerBackendState
from app.storage import ConflictError, NotFoundError, ProjectStore, utc_now

LOGGER = logging.getLogger(__name__)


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


def docker_without_vm(docker: DockerPolicy) -> DockerPolicy:
    """The record once the project's VM is gone: a local backend stays."""

    if docker.backend == "local" and docker.status == "ready":
        return replace(docker, lima_instance=None, updated_at=utc_now())
    return DockerPolicy(updated_at=utc_now())


def reconcile_docker(store: ProjectStore, controller) -> None:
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
        store.set_coding_docker(docker_without_vm(docker))


def require_no_docker_preparation(app, project_id: str, docker: DockerPolicy | None) -> None:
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


def require_vm_unused(controller, instance: str) -> None:
    """Before any write: a turn holds the VM, or is cold-starting it (review M1)."""

    if controller.busy(instance):
        raise ConflictError(VM_BUSY)


def log_other_vm(project_id: str, stored: str | None, canonical: str) -> None:
    if stored is not None and stored != canonical:
        # Only the project's own VM is ever deleted: a manifest can be edited.
        LOGGER.warning(
            "Project %s's manifest names Docker VM %s, not its own %s; that VM is left alone",
            project_id, stored, canonical,
        )


async def finish_docker_delete(
    app, project_id: str, instance: str, token: str, local: DockerPolicy | None, previous: DockerPolicy
) -> DockerUnavailable | None:
    """Delete the VM outside the locks, then record the end state if the
    "deleting" state is still this request's. Returns the failure, if any.

    `previous` is the record before "deleting": a turn that took the VM in
    the meantime leaves it as it was (review M1)."""

    try:
        await app.state.docker_controller.delete(instance)
        result = docker_without_vm(local) if local is not None else DockerPolicy(updated_at=utc_now())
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


def start_docker_preparation(app, project_id: str, token: str) -> None:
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


async def docker_vm_view(controller, project_id: str, docker: DockerPolicy) -> dict[str, object] | None:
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
