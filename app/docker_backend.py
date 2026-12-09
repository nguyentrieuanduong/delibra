"""Docker for Auto build runs: a per-project Lima VM, or local Docker by opt-in.

Design: docs/specs/2026-10-21-auto-build-docker-design.md. Every limactl
call runs with LIMA_HOME=<DELIBRA_HOME>/lima, so the user's own ~/.lima
instances and _config overrides are never read or touched.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import socket
import stat
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from app.agents.base import DockerAccess
from app.coding import (
    DOCKER_IDLE_MINUTES_DEFAULT,
    LIMA_INSTANCE_PREFIX,
    DockerPolicy,
    lima_instance_name,
    version_at_least,
)
from app.coding_env import server_environment
from app.config import Settings
from app.models import DockerBackendState
from app.storage import atomic_write_text, ensure_owned_directory, utc_now

LIMA_MIN_VERSION = (2, 2, 1)
# networkOpts.hostLoopback (lima-vm/lima#5581) ships in the first stable 2.3.
LIMA_HOST_LOOPBACK_VERSION = (2, 3, 0)
# curl's exit when Lima >= 2.3 drops the guest's connection to this machine's
# loopback (spike S5 on Lima 2.3.1, spike/FINDINGS.md, 2026-12-08).
CLOSED_LOOPBACK_CURL_EXITS = frozenset({7})
# Guest Docker Engine verified by spike S5 (spike/FINDINGS.md, 2026-10-21);
# any stable release at or above it is accepted (user decision).
GUEST_DOCKER_VERIFIED = "29.9.2"
INSTANCE_PREFIX = LIMA_INSTANCE_PREFIX
# macOS sun_path is 104 bytes including the terminating NUL.
SUN_PATH_MAX = 103
ERROR_TAIL_BYTES = 4_000
SYSTEM_PLUGIN_DIRS = (
    Path("/opt/homebrew/lib/docker/cli-plugins"),
    Path("/usr/local/lib/docker/cli-plugins"),
    Path("/usr/local/libexec/docker/cli-plugins"),
    Path("/usr/libexec/docker/cli-plugins"),
)
# Docker's own CLI dirs under HOME hold executables only (Desktop's
# user-mode install, cli-plugins); nothing else under HOME is granted.
HOME_CLI_DIRS = (Path(".docker") / "bin", Path(".docker") / "cli-plugins")
PREPARE_TIMEOUT_SECONDS = 1_800
START_TIMEOUT_SECONDS = 180
STOP_TIMEOUT_SECONDS = 60
COMMAND_TIMEOUT_SECONDS = 30
SOCKET_WAIT_SECONDS = 30
FORWARD_SETTLE_SECONDS = 6.0
LOGGER = logging.getLogger(__name__)

Run = Callable[[list[str], dict[str, str], float], Awaitable[tuple[int, str, str]]]
_LIMA_VERSION = re.compile(r"limactl version (\d+)\.(\d+)\.(\d+)")
_CONTAINER_ID = re.compile(r"[0-9a-f]{12,64}")
# Docker's signed apt repository, never `curl get.docker.com | sh`.
SYSTEM_PROVISION = """#!/bin/bash
set -eux -o pipefail
command -v dockerd >/dev/null 2>&1 && exit 0
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl uidmap dbus-user-session
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
. /etc/os-release
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" > /etc/apt/sources.list.d/docker.list
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-ce-rootless-extras docker-buildx-plugin docker-compose-plugin
systemctl disable --now docker.service docker.socket containerd.service || true
systemctl mask docker.service docker.socket containerd.service || true
"""
USER_PROVISION = """#!/bin/bash
set -eux -o pipefail
systemctl --user start dbus
dockerd-rootless-setuptool.sh install
"""
READY_PROBE = """#!/bin/bash
set -eux -o pipefail
timeout 60s bash -c "until test -S /run/user/$(id -u)/docker.sock; do sleep 3; done"
"""


def setup_owner(project_id: str, session_id: str) -> str:
    """A lease owner unique to one turn setup (P4 plan, Global constraints)."""

    return f"{project_id}:{session_id}:setup-{secrets.token_hex(8)}"


@dataclass
class TurnLease:
    """One turn's Docker lease. The turn's setup releases it until the runner
    registers the turn (`transferred`); from then on the turn's finalize does."""

    owner: str
    access: DockerAccess
    state: DockerBackendState
    # The controller that granted it: every release goes back to it, whoever
    # releases (review round 1, LL6b).
    controller: DockerController = field(repr=False)
    # The project path the VM shares: a rebind during the setup moves the
    # project away from it (review round 2).
    project_root: Path
    transferred: bool = False

    async def release(self) -> None:
        await self.controller.release(self.owner)


class DockerUnavailable(Exception):
    """A backend cannot serve Docker; the message is shown to the user."""


class DockerStopFailed(DockerUnavailable):
    """The backend failed, and its VM then did not stop (design §7).

    `reason` is the failure without the stop command, for display to anyone.
    """

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def shown_reason(exc: DockerUnavailable) -> str:
    """The failure for any viewer: a stop command (with Delibra's LIMA_HOME)
    is shown only on this machine's Code execution tab (review S-L2)."""

    return exc.reason if isinstance(exc, DockerStopFailed) else str(exc)


class DockerInUse(DockerUnavailable):
    """A turn uses the VM, or is starting it (P4 review round 1, M1)."""


def tail(text: str) -> str:
    return text.encode("utf-8")[-ERROR_TAIL_BYTES:].decode("utf-8", "ignore").strip()


def parse_lima_version(text: str) -> tuple[int, int, int] | None:
    """`limactl --version` of a stable release; None for pre-releases."""

    match = _LIMA_VERSION.fullmatch(text.strip())
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def dotted(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


instance_name = lima_instance_name


def socket_path(lima_home: Path, instance: str) -> Path:
    return lima_home / instance / "sock" / "docker.sock"


def _require_verified_guest_docker(version: str) -> None:
    if not version_at_least(GUEST_DOCKER_VERIFIED, version):
        raise DockerUnavailable(
            f"the VM runs Docker {version}; Delibra needs a stable release of at least "
            f"{GUEST_DOCKER_VERIFIED}; re-run spike S5 before accepting it"
        )


def lima_config(project_root: Path, *, close_host_loopback: bool) -> str:
    """The instance's lima.yaml as JSON (a YAML subset): paths need no escaping."""

    config: dict[str, object] = {
        "minimumLimaVersion": "2.2.1",
        # Lima tries the dated, digest-checked image first; once Ubuntu
        # removes it, Lima falls back to the current release image of the
        # same LTS, checked only by HTTPS (design §3).
        "base": ["template:_images/ubuntu-lts"],
        "vmType": "vz",
        "mountType": "virtiofs",
        # Same path in the guest, so compose bind mounts resolve; VZ enforces
        # read-only on the host side (design §3).
        "mounts": [{"location": project_root.as_posix(), "writable": False}],
        "ssh": {"forwardAgent": False, "loadDotSSHPubKeys": False, "forwardX11": False},
        "propagateProxyEnv": False,
        "containerd": {"system": False, "user": False},
        "provision": [
            {"mode": "system", "script": SYSTEM_PROVISION},
            {"mode": "user", "script": USER_PROVISION},
        ],
        "probes": [{"script": READY_PROBE, "hint": "See /var/log/cloud-init-output.log in the guest"}],
        "portForwards": [
            {"guestSocket": "/run/user/{{.UID}}/docker.sock", "hostSocket": "{{.Dir}}/sock/docker.sock"},
            # No guest port reaches this machine's loopback.
            {"guestIP": "0.0.0.0", "guestIPMustBeZero": False, "proto": "any", "ignore": True},
            {"guestIP": "127.0.0.1", "proto": "any", "ignore": True},
        ],
    }
    if close_host_loopback:
        config["networkOpts"] = {"hostLoopback": False}
    return json.dumps(config, indent=2) + "\n"


@dataclass(frozen=True)
class HostDockerCli:
    executable: Path
    plugin_dirs: tuple[Path, ...]

    @property
    def read_roots(self) -> tuple[Path, ...]:
        roots = [self.executable.parent]
        roots.extend(path for path in self.plugin_dirs if path not in roots)
        return tuple(roots)

    def access(self, endpoint: Path) -> DockerAccess:
        return DockerAccess(
            socket=endpoint,
            cli_read_roots=self.read_roots,
            plugin_dirs=self.plugin_dirs,
            bin_dir=self.executable.parent,
        )


def _require_grantable(directory: Path, home: Path) -> Path:
    """A directory build turns may read: never HOME, an ancestor of it, or
    anything inside it but Docker's own CLI dirs (HOME holds credentials)."""

    home = home.resolve()
    inside = directory.is_relative_to(home) and directory not in {home / part for part in HOME_CLI_DIRS}
    if directory == home or directory in home.parents or inside:
        raise DockerUnavailable(
            f"the Docker CLI resolves into {directory}, which agents with code execution may not read; install "
            "Docker Desktop or `brew install docker docker-compose docker-buildx`"
        )
    return directory


def find_host_docker_cli(
    environ: dict[str, str],
    *,
    system_plugin_dirs: tuple[Path, ...] = SYSTEM_PLUGIN_DIRS,
) -> HostDockerCli:
    """The docker binary and plugin dirs, resolved past Desktop's symlinks.

    Build turns cannot read HOME, so the agents get the real directories.
    """

    found = shutil.which("docker", path=environ.get("PATH"))
    if found is None:
        raise DockerUnavailable(
            "the docker CLI is not on PATH; install Docker Desktop or "
            "`brew install docker docker-compose docker-buildx`"
        )
    home = Path(environ.get("HOME", "/nonexistent"))
    candidates = (home / ".docker" / "cli-plugins", *system_plugin_dirs)
    plugin_dirs: list[Path] = []
    has_compose = False
    for plugin in ("docker-compose", "docker-buildx"):
        for directory in candidates:
            if (directory / plugin).is_file():
                real = _require_grantable((directory / plugin).resolve().parent, home)
                if real not in plugin_dirs:
                    plugin_dirs.append(real)
                has_compose = has_compose or plugin == "docker-compose"
                break
    if not has_compose:
        raise DockerUnavailable(
            "the docker compose plugin was not found; install Docker Desktop or "
            "`brew install docker-compose`"
        )
    executable = Path(found).resolve()
    _require_grantable(executable.parent, home)
    return HostDockerCli(executable, tuple(plugin_dirs))


def write_cli_config(config_dir: Path, plugin_dirs: tuple[Path, ...]) -> None:
    """A private DOCKER_CONFIG: plugin dirs only, never a credential helper.

    A config with no auth settings makes the Docker CLI pick the platform
    helper (macOS Keychain, which the sandbox blocks; spike S3, 2026-10-21).
    One entry under the reserved .invalid domain keeps credentials in this
    file, so public pulls stay anonymous.
    """

    config_dir.mkdir(mode=0o700)
    config = {
        "auths": {"delibra.invalid": {}},
        "cliPluginsExtraDirs": [path.as_posix() for path in plugin_dirs],
    }
    (config_dir / "config.json").write_text(json.dumps(config) + "\n", encoding="utf-8")


def require_user_socket(path: Path) -> None:
    try:
        info = os.stat(path)
    except OSError as exc:
        raise DockerUnavailable(f"{path} is unavailable: {exc.strerror}") from exc
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise DockerUnavailable(f"{path} is not a socket owned by this user")


async def run_command(argv: list[str], environ: dict[str, str], timeout: float) -> tuple[int, str, str]:
    """Fixed argv, no shell; 124 on timeout, 127 when it cannot start."""

    try:
        process = await asyncio.create_subprocess_exec(
            *argv, env=environ, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return 127, "", f"{argv[0]}: {exc.strerror}"
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.CancelledError:
        process.kill()
        await process.communicate()
        raise
    except TimeoutError:
        process.kill()
        await process.communicate()
        return 124, "", f"{Path(argv[0]).name} {argv[1] if len(argv) > 1 else ''} timed out after {timeout:g} s"
    return process.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


@dataclass(frozen=True)
class LimaStatus:
    executable: str | None
    version: tuple[int, int, int] | None
    reason: str | None  # None: available

    @property
    def available(self) -> bool:
        return self.reason is None

    @property
    def closes_host_loopback(self) -> bool:
        return self.version is not None and self.version >= LIMA_HOST_LOOPBACK_VERSION

    @property
    def version_text(self) -> str | None:
        return dotted(self.version) if self.version is not None else None


def _failed(message: str, *, instance: str | None = None) -> DockerPolicy:
    return DockerPolicy.failed(tail(message), instance=instance, updated_at=utc_now())


def _is_socket(path: Path) -> bool:
    try:
        return stat.S_ISSOCK(os.stat(path).st_mode)
    except OSError:
        return False


def _free_loopback_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def _connects(host: str, port: int) -> bool:
    try:
        _reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 3)
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True


def _require_unwritten(marker: Path, writer: str) -> None:
    if marker.exists():
        marker.unlink()
        raise DockerUnavailable(f"{writer} could write the project share")


def _unescape_findmnt(value: str) -> str:
    return re.sub(r"\\x([0-9a-fA-F]{2})", lambda match: chr(int(match.group(1), 16)), value)


@dataclass(frozen=True)
class VmState:
    """What the Code execution tab shows about a project's VM."""

    status: Literal["running", "stopping", "stopped", "stop_failed"]
    leases: int = 0
    # Running with no lease: seconds until the idle stop.
    seconds_left: float | None = None
    # stop_failed: the command that stops it by hand.
    command: str | None = None
    # stopped: why the last cold start failed, until one succeeds (P4 4.0b).
    start_error: str | None = None


class DockerController:
    """Owns Delibra's Lima instances and checks the local Docker endpoint."""

    def __init__(
        self,
        settings: Settings,
        *,
        run: Run = run_command,
        environ: Callable[[], dict[str, str]] = server_environment,
        forward_settle_seconds: float = FORWARD_SETTLE_SECONDS,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self._run = run
        self._environ = environ
        self._settle = forward_settle_seconds
        self._sleep = sleep
        self._clock = clock
        # Instances that are (or may still be) running; startup recovery and
        # prepare leave them alone.
        self._running: set[str] = set()
        self._locks: dict[str, asyncio.Lock] = {}
        # P4 leases. Owners are opaque, unique per turn setup; a local Docker
        # lease maps to None (nothing to start or stop).
        self._leases: dict[str, set[str]] = {}
        self._owner_instance: dict[str, str | None] = {}
        # A VM whose cold start passed its probes, until it stops: the state a
        # warm lease returns.
        self._warm: dict[str, DockerBackendState] = {}
        # The project path each warm VM shares (Codex #3: a rebind moves it).
        self._bound_root: dict[str, Path] = {}
        self._idle: dict[str, asyncio.Task] = {}
        self._idle_deadline: dict[str, float] = {}
        self._idle_minutes: dict[str, int] = {}
        self._stop_failures: dict[str, str] = {}
        # In memory only: a transient failure never changes the stored policy.
        self._start_errors: dict[str, str] = {}
        # Lima 2.3 amendment: after a cold start the caller learns which Lima
        # started the VM. Fire and forget, so a lease never waits on project
        # locks its caller may already hold.
        self.on_cold_start: Callable[[str, DockerBackendState], Awaitable[None]] | None = None
        self._background: set[asyncio.Task] = set()

    def _report_cold_start(self, project_id: str, state: DockerBackendState) -> None:
        callback = self.on_cold_start
        if callback is None:
            return

        async def report() -> None:
            try:
                await callback(project_id, state)
            except Exception:
                LOGGER.exception("Could not record the Docker backend of project %s", project_id)

        task = asyncio.create_task(report(), name="delibra-docker-cold-start")
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def wait_background(self) -> None:
        await asyncio.gather(*self._background, return_exceptions=True)

    @property
    def lima_home(self) -> Path:
        return self.settings.home / "lima"

    def _instance_lock(self, instance: str) -> asyncio.Lock:
        return self._locks.setdefault(instance, asyncio.Lock())

    def _lima_environ(self) -> dict[str, str]:
        self.settings.home.mkdir(parents=True, exist_ok=True)
        ensure_owned_directory(self.lima_home, self.settings.home)
        os.chmod(self.lima_home, 0o700)
        environ = self._environ()
        environ["LIMA_HOME"] = str(self.lima_home)
        return environ

    async def _limactl(self, status: LimaStatus, args: list[str], timeout: float) -> tuple[int, str, str]:
        assert status.executable is not None
        return await self._run([status.executable, *args], self._lima_environ(), timeout)

    async def lima_status(self) -> LimaStatus:
        environ = self._lima_environ()
        executable = shutil.which("limactl", path=environ.get("PATH"))
        if executable is None:
            return LimaStatus(None, None, "limactl is not on PATH")
        code, out, err = await self._run([executable, "--version"], environ, COMMAND_TIMEOUT_SECONDS)
        version = parse_lima_version(out or err) if code == 0 else None
        if version is None:
            return LimaStatus(executable, None, f"no stable Lima version in {(out or err).strip()[:200]!r}")
        if version < LIMA_MIN_VERSION:
            return LimaStatus(executable, version, f"Lima {dotted(version)} is older than 2.2.1")
        code, out, _err = await self._run([executable, "info"], environ, COMMAND_TIMEOUT_SECONDS)
        try:
            vm_types = json.loads(out).get("vmTypes", []) if code == 0 else []
        except (ValueError, AttributeError):
            vm_types = []
        if "vz" not in vm_types:
            return LimaStatus(executable, version, "Lima reports no vz VM type on this Mac")
        longest = socket_path(self.lima_home, INSTANCE_PREFIX + "0" * 10)
        if len(os.fsencode(longest)) > SUN_PATH_MAX:
            return LimaStatus(executable, version, f"{longest} is too long for a socket; use a shorter DELIBRA_HOME")
        return LimaStatus(executable, version, None)

    async def _instance_state(self, status: LimaStatus, instance: str) -> str | None:
        """Lima's status for the instance; None if absent, "Unknown" if unlisted."""

        items = await self._instances(status)
        if items is None:
            return "Unknown"
        for item in items:
            if item.get("name") == instance:
                return str(item.get("status"))
        return None

    async def _instances(self, status: LimaStatus) -> list[dict] | None:
        """Delibra's instances; None when `limactl list` itself failed."""

        code, out, _err = await self._limactl(status, ["list", "--json"], COMMAND_TIMEOUT_SECONDS)
        if code != 0:
            return None
        items = []
        for line in out.splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and str(item.get("name", "")).startswith(INSTANCE_PREFIX):
                items.append(item)
        return items

    async def _create(self, status: LimaStatus, instance: str, project_root: Path) -> None:
        config_dir = ensure_owned_directory(self.settings.home / "lima-config", self.settings.home)
        config = config_dir / f"{instance}.yaml"
        atomic_write_text(config, lima_config(project_root, close_host_loopback=status.closes_host_loopback))
        code, _out, err = await self._limactl(
            status, ["create", "--tty=false", "--name", instance, str(config)], PREPARE_TIMEOUT_SECONDS
        )
        if code != 0:
            raise DockerUnavailable(f"limactl create failed: {tail(err)}")

    async def _reshare(self, status: LimaStatus, instance: str, project_root: Path) -> None:
        """Point the share at the project's current path (Rebind moves it)."""

        if await self._instance_state(status, instance) in ("Running", "Unknown"):
            if not await self._stop(status, instance):
                raise DockerStopFailed(
                    self._stop_failed(instance), "the VM did not stop before its share was updated"
                )
        args = ["edit", "--tty=false", "--mount-only", project_root.as_posix()]
        if status.closes_host_loopback:
            args += ["--set", ".networkOpts.hostLoopback = false"]
        code, _out, err = await self._limactl(status, [*args, instance], COMMAND_TIMEOUT_SECONDS)
        if code != 0:
            raise DockerUnavailable(f"limactl edit failed: {tail(err)}")

    async def _start(self, status: LimaStatus, instance: str, timeout: float) -> None:
        code, _out, err = await self._limactl(status, ["start", "--tty=false", instance], timeout)
        self._running.add(instance)  # a half-started VM must still be stopped
        if code != 0:
            raise DockerUnavailable(f"limactl start {instance} failed: {tail(err)}")

    def _stop_command(self, instance: str) -> str:
        return f"LIMA_HOME={self.lima_home} limactl stop --force {instance}"

    def _stop_failed(self, instance: str) -> str:
        return (
            f"the Docker VM {instance} did not stop and may still be running; stop it with "
            f"`{self._stop_command(instance)}`"
        )

    async def _stop(self, status: LimaStatus, instance: str) -> bool:
        """Stop a VM. True only once `limactl list` shows it is not running.

        A VM that may still run stays in `_running`: prepare and delete then
        refuse it, and shutdown's stop_all(include_held=True) retries it.
        """

        code, _out, err = await self._limactl(status, ["stop", "--tty=false", instance], STOP_TIMEOUT_SECONDS)
        if code != 0:
            code, _out, err = await self._limactl(
                status, ["stop", "--tty=false", "--force", instance], STOP_TIMEOUT_SECONDS
            )
        if await self._instance_state(status, instance) in ("Running", "Unknown"):
            self._running.add(instance)
            # The Code execution tab offers this command, on this machine only.
            self._stop_failures[instance] = self._stop_command(instance)
            LOGGER.error("Lima instance %s did not stop: %s", instance, tail(err))
            return False
        self._running.discard(instance)
        self._forget_warm(instance)
        self._stop_failures.pop(instance, None)
        return True

    async def _docker_version(self, cli: HostDockerCli, endpoint: Path) -> str:
        deadline = time.monotonic() + SOCKET_WAIT_SECONDS
        while not _is_socket(endpoint):
            if time.monotonic() > deadline:
                raise DockerUnavailable(f"the Docker socket {endpoint} did not appear")
            await asyncio.sleep(1)
        code, out, err = await self._run(
            [str(cli.executable), "--host", f"unix://{endpoint.as_posix()}", "version", "--format", "{{.Server.Version}}"],
            self._environ(), COMMAND_TIMEOUT_SECONDS,
        )
        if code != 0 or not out.strip():
            raise DockerUnavailable(f"docker version through {endpoint} failed: {tail(err)}")
        return out.strip()[:100]

    async def _remove_containers(self, cli: HostDockerCli, endpoint: Path) -> None:
        """Remove every container in the VM; images, volumes and caches stay.

        A container must not outlive its run: one with a restart policy
        would otherwise start at the next boot, before the probes, with the
        project and the network. Fails closed; only hex ids reach argv.
        """

        host = ["--host", f"unix://{endpoint.as_posix()}"]
        code, out, err = await self._run(
            [str(cli.executable), *host, "ps", "--all", "--quiet", "--no-trunc"],
            self._environ(), COMMAND_TIMEOUT_SECONDS,
        )
        ids = out.split()
        if code != 0 or not all(_CONTAINER_ID.fullmatch(item) for item in ids):
            raise DockerUnavailable(f"listing the VM's containers failed: {tail(err or out)}")
        if not ids:
            return
        code, _out, err = await self._run(
            [str(cli.executable), *host, "rm", "--force", *ids], self._environ(), STOP_TIMEOUT_SECONDS
        )
        if code != 0:
            raise DockerUnavailable(f"removing the VM's containers failed: {tail(err)}")

    async def _discard_containers(self, instance: str) -> None:
        """Release's best effort; the next acquire removes them again, fail-closed."""

        endpoint = socket_path(self.lima_home, instance)
        if not _is_socket(endpoint):
            return
        try:
            await self._remove_containers(find_host_docker_cli(self._environ()), endpoint)
        except DockerUnavailable as exc:
            LOGGER.warning("Could not remove the containers of %s: %s", instance, exc)

    async def _isolation_probes(self, status: LimaStatus, instance: str, project_root: Path) -> bool:
        """Design §4. Fails closed; returns whether host loopback is closed."""

        assert status.executable is not None
        shell = [status.executable, "shell", "--tty=false", "--workdir", "/", instance]
        environ = self._lima_environ()
        root = project_root.as_posix()
        await self._check_shares(shell, environ, root)
        marker = f".delibra-ro-probe-{secrets.token_hex(8)}"
        target = f"{root}/{marker}"
        # The files' owner, whom rootless containers run as, meets the guest's
        # read-only mount (ro diagnostic on Lima 2.2.1, 2026-10-21).
        code, _out, err = await self._run([*shell, "touch", target], environ, COMMAND_TIMEOUT_SECONDS)
        _require_unwritten(project_root / marker, "the guest user")
        if code == 0 or marker not in err or "Read-only file system" not in err:
            raise DockerUnavailable(f"the read-only probe did not run as expected: {tail(err)}")
        # Root can remount the share writable inside the guest, but VZ refuses
        # the write on the host side (Permission denied); the guest's read-only
        # mount is then restored, so containers keep a clear EROFS.
        script = (
            f"mount -o remount,rw {shlex.quote(root)} 2>/dev/null; touch {shlex.quote(target)}; "
            f"status=$?; mount -o remount,ro {shlex.quote(root)}; exit $status"
        )
        code, _out, err = await self._run([*shell, "sudo", "sh", "-c", script], environ, COMMAND_TIMEOUT_SECONDS)
        _require_unwritten(project_root / marker, "root in the VM")
        if code == 0 or marker not in err or not any(
            text in err for text in ("Permission denied", "Read-only file system")
        ):
            raise DockerUnavailable(f"the root read-only probe did not run as expected: {tail(err)}")
        await self._check_shares(shell, environ, root)
        closed = await self._host_loopback_closed(
            shell, environ, expect_closed=status.closes_host_loopback
        )
        await self._no_guest_port_forwarding(shell, environ)
        return closed

    async def _check_shares(self, shell: list[str], environ: dict[str, str], root: str) -> None:
        code, out, _err = await self._run(
            [*shell, "findmnt", "-rn", "-t", "virtiofs,9p,fuse.sshfs", "-o", "TARGET,FSTYPE,OPTIONS"],
            environ, COMMAND_TIMEOUT_SECONDS,
        )
        rows = [line.split(" ") for line in out.splitlines() if line.strip()]
        if (
            code != 0 or len(rows) != 1 or len(rows[0]) != 3
            or _unescape_findmnt(rows[0][0]) != root or rows[0][1] != "virtiofs"
            or "ro" not in rows[0][2].split(",")
        ):
            raise DockerUnavailable(f"the VM must share only the project, read-only; it shares {out.strip()[:500]!r}")

    async def _host_loopback_closed(
        self, shell: list[str], environ: dict[str, str], *, expect_closed: bool
    ) -> bool:
        """Whether the guest is cut off from this machine's 127.0.0.1. Fails closed.

        Lima < 2.3 cannot close it (lima#5574): there only a reached listener
        is a working probe, and the answer is always "open". On >= 2.3,
        "closed" needs no hit on our listener and the curl exit spike S5
        recorded on Lima 2.3.1 (`CLOSED_LOOPBACK_CURL_EXITS`).
        """

        hits: list[int] = []

        async def accept(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            hits.append(1)
            writer.close()

        server = await asyncio.start_server(accept, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            code, _out, err = await self._run(
                [*shell, "curl", "-s", "-m", "5", "-o", "/dev/null", f"http://host.lima.internal:{port}/"],
                environ, COMMAND_TIMEOUT_SECONDS,
            )
        finally:
            server.close()
            await server.wait_closed()
        # A hit, or a curl exit that means a TCP connection was made (0 ok,
        # 52 empty reply, 56 receive failure): the port is ours, so reached.
        reached = bool(hits) or code in (0, 52, 56)
        if not expect_closed:
            if reached:
                return False
            raise DockerUnavailable(
                f"the host-loopback probe did not reach its own listener (curl exit {code}): {tail(err)}"
            )
        if reached:
            raise DockerUnavailable(
                "Lima was told to close host loopback (hostLoopback: false), but the VM still reached it"
            )
        if code in CLOSED_LOOPBACK_CURL_EXITS:  # nothing arrived, and the exit S5 recorded
            return True
        raise DockerUnavailable(f"the host-loopback probe did not run (curl exit {code}): {tail(err)}")

    async def _no_guest_port_forwarding(self, shell: list[str], environ: dict[str, str]) -> None:
        port = _free_loopback_port()
        start = f"nohup python3 -m http.server {port} --bind 0.0.0.0 >/dev/null 2>&1 & echo $!"
        code, out, err = await self._run([*shell, "sh", "-c", start], environ, COMMAND_TIMEOUT_SECONDS)
        pid = out.strip()
        if code != 0 or not pid.isdigit():
            raise DockerUnavailable(f"the port-forwarding probe could not start a listener: {tail(err)}")
        try:
            await asyncio.sleep(self._settle)
            code, _out, _err = await self._run(
                [*shell, "curl", "-s", "-m", "3", "-o", "/dev/null", f"http://127.0.0.1:{port}/"],
                environ, COMMAND_TIMEOUT_SECONDS,
            )
            if code != 0:
                raise DockerUnavailable(f"the port-forwarding probe's listener is not serving (curl exit {code})")
            if await _connects("127.0.0.1", port):
                raise DockerUnavailable(f"a guest listener on port {port} was forwarded to this machine")
        finally:
            await self._run([*shell, "kill", pid], environ, COMMAND_TIMEOUT_SECONDS)

    async def prepare_lima(self, project_id: str, project_root: Path) -> DockerPolicy:
        """Create or re-share the VM, provision, probe, stop. Never raises."""

        instance = instance_name(project_id)
        status = await self.lima_status()
        if not status.available:
            return _failed(f"Lima is unavailable: {status.reason}", instance=self.existing_instance(project_id))
        try:
            if ":" in project_root.as_posix():
                raise DockerUnavailable("the project path contains ':', which limactl cannot mount")
            cli = find_host_docker_cli(self._environ())
            async with self._instance_lock(instance):
                if instance in self._running:
                    raise DockerUnavailable("the VM is in use by an agent, or did not stop")
                if (self.lima_home / instance).is_dir():
                    await self._reshare(status, instance, project_root)
                else:
                    await self._create(status, instance, project_root)
                stopped = False
                try:
                    await self._start(status, instance, PREPARE_TIMEOUT_SECONDS)
                    endpoint = socket_path(self.lima_home, instance)
                    version = await self._docker_version(cli, endpoint)
                    _require_verified_guest_docker(version)
                    await self._remove_containers(cli, endpoint)
                    closed = await self._isolation_probes(status, instance, project_root)
                finally:
                    stopped = await self._stop(status, instance)
                if not stopped:
                    raise DockerStopFailed(self._stop_failed(instance), "the VM did not stop after preparation")
        except DockerUnavailable as exc:
            # The stored error is shown to every viewer (review round 2).
            return _failed(shown_reason(exc), instance=instance if (self.lima_home / instance).is_dir() else None)
        return DockerPolicy(
            enabled=True, backend="lima", status="ready", lima_instance=instance,
            lima_version=status.version_text, host_loopback_closed=closed,
            docker_version=version, updated_at=utc_now(),
        )

    async def lease(
        self, project_id: str, project_root: Path, policy: DockerPolicy, *, owner: str
    ) -> tuple[DockerAccess, DockerBackendState]:
        """Docker for one turn: cold-start and verify a stopped VM, or share a
        running one (P4 design, Leases). Release with `release(owner)`."""

        if policy.status != "ready":
            raise DockerUnavailable(f"Docker is not ready for this project ({policy.status})")
        cli = find_host_docker_cli(self._environ())
        if policy.backend == "local" and policy.local_endpoint is not None:
            endpoint = Path(policy.local_endpoint)
            require_user_socket(endpoint)
            await self._docker_version(cli, endpoint)
            self._owner_instance[owner] = None
            return cli.access(endpoint), DockerBackendState(
                backend="local", instance=None, lima_version=None,
                host_loopback_closed=None, local_endpoint=endpoint.as_posix(),
            )
        if policy.backend != "lima" or policy.lima_instance is None:
            raise DockerUnavailable("Docker is not prepared for this project")
        instance = policy.lima_instance
        if instance != instance_name(project_id):
            # A manifest can be edited: only the project's own VM (review S-L1).
            raise DockerUnavailable("the stored Docker VM is not this project's; press Retry Docker in Settings")
        endpoint = socket_path(self.lima_home, instance)
        async with self._instance_lock(instance):
            warm = self._warm.get(instance)
            if warm is not None and self._bound_root.get(instance) != project_root:
                if self.leased(instance):
                    raise DockerUnavailable(
                        "the project moved while another turn uses its Docker VM; try again when it ends"
                    )
                self._cancel_idle(instance)
                if not await self._stop_unused(instance):
                    raise DockerStopFailed(
                        self._stop_failed(instance), "the VM did not stop before it moved to the project's new path"
                    )
                warm = None
            cold = warm is None
            if warm is None:
                try:
                    warm = await self._cold_start(cli, instance, project_root)
                except DockerUnavailable as exc:
                    # The stop command is shown only where `state` allows it.
                    self._start_errors[instance] = shown_reason(exc)
                    raise
                self._start_errors.pop(instance, None)
            self._cancel_idle(instance)
            self._leases.setdefault(instance, set()).add(owner)
            self._owner_instance[owner] = instance
            self._idle_minutes[instance] = policy.idle_minutes
        if cold:
            self._report_cold_start(project_id, warm)
        return cli.access(endpoint), warm

    async def _cold_start(self, cli: HostDockerCli, instance: str, project_root: Path) -> DockerBackendState:
        """Under the instance lock: re-share, start, verify (design §7, Acquire)."""

        status = await self.lima_status()
        if not status.available:
            raise DockerUnavailable(f"Lima is unavailable: {status.reason}")
        if not (self.lima_home / instance).is_dir():
            raise DockerUnavailable("the project's Lima VM is missing; press Retry Docker in Settings")
        await self._reshare(status, instance, project_root)
        endpoint = socket_path(self.lima_home, instance)
        try:
            await self._start(status, instance, START_TIMEOUT_SECONDS)
            _require_verified_guest_docker(await self._docker_version(cli, endpoint))
            await self._remove_containers(cli, endpoint)
            closed = await self._isolation_probes(status, instance, project_root)
        except BaseException as exc:
            if not await self._stop(status, instance):
                if isinstance(exc, DockerUnavailable):
                    raise DockerStopFailed(f"{exc}; {self._stop_failed(instance)}", str(exc)) from exc
            raise
        self._stop_failures.pop(instance, None)
        state = DockerBackendState(
            backend="lima", instance=instance, lima_version=status.version_text,
            host_loopback_closed=closed, local_endpoint=None,
        )
        self._warm[instance] = state
        self._bound_root[instance] = project_root
        return state

    async def release(self, owner: str) -> None:
        """End one turn's use. The last release starts the idle timer. Never raises."""

        instance = self._owner_instance.pop(owner, None)
        if instance is None:
            return
        owners = self._leases.get(instance, set())
        owners.discard(owner)
        if owners or instance not in self._warm:
            return
        minutes = self._idle_minutes.get(instance, DOCKER_IDLE_MINUTES_DEFAULT)
        self._cancel_idle(instance)
        deadline = self._clock() + minutes * 60
        self._idle_deadline[instance] = deadline
        self._idle[instance] = asyncio.create_task(
            self._idle_stop(instance, deadline), name=f"delibra-docker-idle-{instance}"
        )

    def leased(self, instance: str) -> int:
        return len(self._leases.get(instance, ()))

    def busy(self, instance: str) -> bool:
        """Leased, or locked: a cold start holds the lock before its owner is
        added (review round 1, M1); a stop or delete holds it too."""

        return bool(self.leased(instance)) or self._instance_lock(instance).locked()

    def set_idle_minutes(self, instance: str, minutes: int) -> None:
        """A saved idle time reaches turns already holding the VM (review L5)."""

        if instance in self._idle_minutes:
            self._idle_minutes[instance] = minutes

    def state(self, instance: str) -> VmState:
        if instance in self._stop_failures:
            return VmState("stop_failed", command=self._stop_failures[instance])
        if instance not in self._warm:
            return VmState("stopped", start_error=self._start_errors.get(instance))
        leases = self.leased(instance)
        if leases:
            return VmState("running", leases=leases)
        deadline = self._idle_deadline.get(instance)
        if deadline is None:
            # Warm, unused and no idle timer: an idle stop, Stop now, or a
            # rebind's stop is under way.
            return VmState("stopping")
        return VmState("running", seconds_left=max(0.0, deadline - self._clock()))

    async def stop_now(self, instance: str) -> None:
        """Stop now: the user's Stop button, for a VM no turn uses."""

        async with self._instance_lock(instance):
            if self.leased(instance):
                raise DockerUnavailable("the VM is in use by an agent")
            self._cancel_idle(instance)
            if not await self._stop_unused(instance):
                raise DockerStopFailed(self._stop_failed(instance), "the VM did not stop")

    def disk_usage(self, instance: str) -> int:
        """Bytes the VM's folder holds on disk: allocated blocks, so a sparse
        disk counts what it uses. Links are never followed. Blocking: call it
        off the event loop."""

        total = 0
        for folder, _dirs, files in os.walk(self.lima_home / instance):
            for name in files:
                try:
                    info = os.lstat(os.path.join(folder, name))
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    total += info.st_blocks * 512
        return total

    def _forget_warm(self, instance: str) -> None:
        self._warm.pop(instance, None)
        self._bound_root.pop(instance, None)

    def _cancel_idle(self, instance: str) -> asyncio.Task | None:
        self._idle_deadline.pop(instance, None)
        task = self._idle.pop(instance, None)
        if task is not None:
            task.cancel()
        return task

    async def _idle_stop(self, instance: str, deadline: float) -> None:
        await self._sleep(max(0.0, deadline - self._clock()))
        async with self._instance_lock(instance):
            if self._idle.get(instance) is not asyncio.current_task() or self.leased(instance):
                return
            self._idle.pop(instance, None)
            self._idle_deadline.pop(instance, None)
            await self._stop_unused(instance)

    async def _stop_unused(self, instance: str) -> bool:
        """Under the instance lock: remove containers and stop. Never raises."""

        try:
            status = await self.lima_status()
            if status.executable is None:
                raise DockerUnavailable("limactl is not on PATH")
            await self._discard_containers(instance)
            stopped = await self._stop(status, instance)
        except Exception:
            LOGGER.exception("Could not stop Lima instance %s", instance)
            stopped = False
        self._forget_warm(instance)
        if stopped:
            self._stop_failures.pop(instance, None)
        else:
            self._running.add(instance)
            self._stop_failures[instance] = self._stop_command(instance)
        return stopped

    async def adopt_local(self) -> DockerPolicy:
        """Resolve the current Docker context's unix socket (design §5)."""

        cli = find_host_docker_cli(self._environ())
        code, out, err = await self._run(
            [str(cli.executable), "context", "inspect", "--format", "{{json .Endpoints.docker.Host}}"],
            self._environ(), COMMAND_TIMEOUT_SECONDS,
        )
        if code != 0:
            raise DockerUnavailable(f"docker context inspect failed: {tail(err)}")
        try:
            host = json.loads(out)
        except ValueError:
            host = None
        if not isinstance(host, str) or not host.startswith("unix://"):
            raise DockerUnavailable(f"the current Docker context uses {host!r}; only a unix socket is supported")
        endpoint = Path(host.removeprefix("unix://")).resolve()
        require_user_socket(endpoint)
        version = await self._docker_version(cli, endpoint)
        now = utc_now()
        return DockerPolicy(
            enabled=True, backend="local", status="ready", local_endpoint=endpoint.as_posix(),
            local_acknowledged_at=now, docker_version=version, updated_at=now,
        )

    async def backend_refusal(self, policy: DockerPolicy) -> str | None:
        """Why a Docker build run cannot start or resume now; None if it can."""

        if not policy.enabled:
            return None
        if policy.status != "ready":
            return f"Docker is not ready for this project ({policy.status}); see Settings"
        try:
            find_host_docker_cli(self._environ())
            if policy.backend == "local":
                require_user_socket(Path(policy.local_endpoint or "/nonexistent"))
                return None
        except DockerUnavailable as exc:
            return f"Docker is unavailable: {exc}"
        status = await self.lima_status()
        if not status.available:
            return (
                f"Lima is unavailable ({status.reason}). This project uses the Lima backend, "
                "and Delibra will not fall back to local Docker; fix Lima, or choose local "
                "Docker in Settings."
            )
        if policy.lima_instance is None or not (self.lima_home / policy.lima_instance).is_dir():
            return "The project's Lima VM is missing; press Retry Docker in Settings"
        return None

    async def delete(self, instance: str) -> None:
        status = await self.lima_status()
        if status.executable is None:
            raise DockerUnavailable("limactl is not on PATH; the VM cannot be deleted")
        async with self._instance_lock(instance):
            if self.leased(instance):
                raise DockerInUse("the VM is in use by an agent")
            # Inside the idle window: the timer must never fire on a deleted VM
            # (Codex review round 2, B2).
            idle = self._cancel_idle(instance)
            if idle is not None:
                await asyncio.gather(idle, return_exceptions=True)
            if instance in self._running and not await self._stop(status, instance):
                self._forget_warm(instance)  # a later lease verifies it again
                raise DockerStopFailed(self._stop_failed(instance), "the VM did not stop, so it was not deleted")
            code, _out, err = await self._limactl(
                status, ["delete", "--tty=false", "--force", instance], STOP_TIMEOUT_SECONDS
            )
        if code != 0 and (self.lima_home / instance).exists():
            raise DockerUnavailable(f"limactl delete failed: {tail(err)}")
        (self.settings.home / "lima-config" / f"{instance}.yaml").unlink(missing_ok=True)
        self._start_errors.pop(instance, None)

    def existing_instance(self, project_id: str) -> str | None:
        """The project's VM name if its directory exists (it may hold a disk)."""

        name = instance_name(project_id)
        return name if (self.lima_home / name).is_dir() else None

    async def stop_all(self, *, include_held: bool = False) -> None:
        """Stop running Delibra VMs: at startup (unheld only) and shutdown (all)."""

        if include_held:
            await self.wait_background()
            for instance in list(self._idle):
                idle = self._cancel_idle(instance)
                if idle is not None:
                    await asyncio.gather(idle, return_exceptions=True)
        if not self.lima_home.is_dir():
            return
        try:
            status = await self.lima_status()
            if status.executable is None:
                return
            for item in await self._instances(status) or []:
                name = str(item["name"])
                if item.get("status") != "Running":
                    continue
                async with self._instance_lock(name):
                    if include_held or name not in self._running:
                        await self._stop(status, name)
        except Exception:
            LOGGER.exception("Could not stop Delibra's Lima instances")
