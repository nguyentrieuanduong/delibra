from __future__ import annotations

import asyncio
import json
import re
import shutil
import socket
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

from app.coding import DockerPolicy
from app.config import Settings
from app.docker_backend import (
    CLOSED_LOOPBACK_CURL_EXITS,
    DockerController,
    DockerInUse,
    DockerStopFailed,
    DockerUnavailable,
    VmState,
    find_host_docker_cli,
    instance_name,
    lima_config,
    parse_lima_version,
    require_user_socket,
    socket_path,
    write_cli_config,
)


def test_lima_versions_parse_only_stable_releases() -> None:
    assert parse_lima_version("limactl version 2.2.1\n") == (2, 2, 1)
    assert parse_lima_version("limactl version 2.3.0-beta.1") is None
    assert parse_lima_version("garbage") is None


def test_instance_names_are_stable_short_and_prefixed() -> None:
    name = instance_name("a" * 32)
    assert name == instance_name("a" * 32)
    assert re.fullmatch(r"delibra-[0-9a-f]{10}", name)
    assert name != instance_name("b" * 32)


def test_lima_config_shares_only_the_project_read_only() -> None:
    text = lima_config(Path("/Users/me/my project"), close_host_loopback=False)
    config = json.loads(text)
    assert config["vmType"] == "vz"
    assert config["base"] == ["template:_images/ubuntu-lts"]
    assert config["mounts"] == [{"location": "/Users/me/my project", "writable": False}]
    assert config["ssh"] == {"forwardAgent": False, "loadDotSSHPubKeys": False, "forwardX11": False}
    assert config["propagateProxyEnv"] is False
    assert config["portForwards"][0] == {
        "guestSocket": "/run/user/{{.UID}}/docker.sock",
        "hostSocket": "{{.Dir}}/sock/docker.sock",
    }
    assert all(rule["ignore"] is True for rule in config["portForwards"][1:])
    assert "networkOpts" not in config
    assert "get.docker.com" not in text
    assert "download.docker.com" in text


def test_lima_config_closes_host_loopback_when_lima_can() -> None:
    config = json.loads(lima_config(Path("/p"), close_host_loopback=True))
    assert config["networkOpts"] == {"hostLoopback": False}


def _executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_host_docker_cli_resolves_desktop_style_symlinks(tmp_path) -> None:
    real = _executable(tmp_path / "Docker.app" / "bin" / "docker")
    plugins = tmp_path / "Docker.app" / "cli-plugins"
    home = tmp_path / "home"
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "docker").symlink_to(real)
    (home / ".docker" / "cli-plugins").mkdir(parents=True)
    for name in ("docker-compose", "docker-buildx"):
        _executable(plugins / name)
        (home / ".docker" / "cli-plugins" / name).symlink_to(plugins / name)

    cli = find_host_docker_cli(
        {"PATH": str(tmp_path / "bin"), "HOME": str(home)}, system_plugin_dirs=()
    )

    assert cli.executable == real.resolve()
    assert cli.plugin_dirs == (plugins.resolve(),)
    assert cli.read_roots == (real.resolve().parent, plugins.resolve())
    access = cli.access(Path("/s.sock"))
    assert (access.socket, access.plugin_dirs) == (Path("/s.sock"), (plugins.resolve(),))
    # Codex cannot read /usr/local/bin, so the real directory joins PATH (S4).
    assert access.bin_dir == real.resolve().parent


@pytest.mark.parametrize("target", ["home", "inside_home", "ancestor"])
def test_host_docker_cli_never_grants_home_or_its_ancestors(tmp_path, target) -> None:
    home = (tmp_path / "home").resolve()
    real_docker = _executable(tmp_path / "Docker.app" / "bin" / "docker")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "docker").symlink_to(real_docker)
    real_dir = {"home": home, "inside_home": home / "tools", "ancestor": tmp_path}[target]
    compose = _executable(real_dir / "docker-compose")
    (home / ".docker" / "cli-plugins").mkdir(parents=True)
    (home / ".docker" / "cli-plugins" / "docker-compose").symlink_to(compose)

    with pytest.raises(DockerUnavailable, match="may not read"):
        find_host_docker_cli({"PATH": str(tmp_path / "bin"), "HOME": str(home)}, system_plugin_dirs=())


def test_host_docker_cli_refuses_a_docker_binary_inside_home(tmp_path) -> None:
    home = tmp_path / "home"
    docker = _executable(home / "bin" / "docker")
    _executable(home / ".docker" / "cli-plugins" / "docker-compose")

    with pytest.raises(DockerUnavailable, match="may not read"):
        find_host_docker_cli({"PATH": str(docker.parent), "HOME": str(home)}, system_plugin_dirs=())


def test_host_docker_cli_accepts_dockers_own_dirs_in_home(tmp_path) -> None:
    home = (tmp_path / "home").resolve()
    docker = _executable(home / ".docker" / "bin" / "docker")
    _executable(home / ".docker" / "cli-plugins" / "docker-compose")

    cli = find_host_docker_cli({"PATH": str(docker.parent), "HOME": str(home)}, system_plugin_dirs=())

    assert cli.read_roots == (home / ".docker" / "bin", home / ".docker" / "cli-plugins")


def test_host_docker_cli_requires_docker_and_compose(tmp_path) -> None:
    _executable(tmp_path / "bin" / "docker")
    with pytest.raises(DockerUnavailable, match="compose"):
        find_host_docker_cli({"PATH": str(tmp_path / "bin"), "HOME": str(tmp_path)}, system_plugin_dirs=())
    with pytest.raises(DockerUnavailable, match="docker CLI"):
        find_host_docker_cli({"PATH": str(tmp_path / "none"), "HOME": str(tmp_path)}, system_plugin_dirs=())


def test_cli_config_lists_only_the_plugin_dirs(tmp_path) -> None:
    write_cli_config(tmp_path / "docker", (Path("/a"), Path("/b")))
    # An auths entry stops the CLI picking the Keychain helper (S3, 2026-10-21).
    assert json.loads((tmp_path / "docker" / "config.json").read_text()) == {
        "auths": {"delibra.invalid": {}},
        "cliPluginsExtraDirs": ["/a", "/b"],
    }
    assert (tmp_path / "docker").stat().st_mode & 0o777 == 0o700


def test_only_a_users_own_socket_is_accepted(tmp_path) -> None:
    with pytest.raises(DockerUnavailable, match="unavailable"):
        require_user_socket(tmp_path / "missing.sock")
    (tmp_path / "file").write_text("x")
    with pytest.raises(DockerUnavailable, match="not a socket"):
        require_user_socket(tmp_path / "file")
    path = Path("/tmp") / f"dlb-{id(tmp_path)}.sock"
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    try:
        require_user_socket(path)
    finally:
        listener.close()
        path.unlink()


def test_lima_version_parsing_survives_arbitrary_text() -> None:
    # Generated inputs (TDD rule 3: the parser reads limactl output).
    import random

    rng = random.Random(20261021)
    alphabet = "0123456789.-+ limactlversionbeta\n"
    for _ in range(5_000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 32)))
        parsed = parse_lima_version(text)
        assert parsed is None or (len(parsed) == 3 and text.strip().startswith("limactl version "))


def bind_socket(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    listener.close()


class FakeLima:
    """Answers limactl/docker argv like Lima 2.x, without a VM."""

    def __init__(self, home: Path, project: Path, *, version: str = "2.2.1", vm_types=("vz",)) -> None:
        self.home, self.project, self.version, self.vm_types = home, project, version, vm_types
        self.calls: list[list[str]] = []
        self.environs: list[dict[str, str]] = []
        self.instances: dict[str, str] = {}
        self.configs: dict[str, dict] = {}
        self.findmnt = f"{project} virtiofs ro,relatime\n"
        self.findmnt_after: str | None = None  # what findmnt says once probed
        self.findmnt_calls = 0
        # Measured on Lima 2.2.1 (ro diagnostic, 2026-10-21): the owner meets the
        # guest's ro mount; root after a remount meets VZ's host-side refusal.
        self.owner_error = "Read-only file system"
        self.root_error = "Permission denied"
        self.root_writes = False
        self.loopback_reachable = True  # Lima 2.2.1 reaches host loopback (S5, 2026-10-21)
        self.loopback_exit = 7  # curl exit when it does not
        self.forwarded = False
        self.start_code = 0
        self.stop_code = 0
        self.listener = None
        self.containers: list[str] = []
        self.guest_docker = "29.9.2"
        self.removed: list[str] = []
        self.order: list[str] = []
        # Set to hold `limactl start`/`stop` until a test releases it.
        self.start_gate: asyncio.Event | None = None
        self.stop_gate: asyncio.Event | None = None

    async def __call__(self, argv, environ, timeout):
        self.calls.append(list(argv))
        self.environs.append(dict(environ))
        if Path(argv[0]).name == "docker":
            if "ps" in argv:
                return 0, "".join(f"{item}\n" for item in self.containers), ""
            if "rm" in argv:
                self.order.append("rm")
                self.removed.extend(argv[argv.index("--force") + 1:])
                self.containers = []
                return 0, "", ""
            return 0, f"{self.guest_docker}\n", ""
        command = argv[1]
        if command == "--version":
            return 0, f"limactl version {self.version}\n", ""
        if command == "info":
            return 0, json.dumps({"vmTypes": list(self.vm_types)}), ""
        if command == "list":
            return 0, "".join(json.dumps({"name": n, "status": s}) + "\n" for n, s in self.instances.items()), ""
        if command == "create":
            name = argv[argv.index("--name") + 1]
            (self.home / "lima" / name).mkdir(parents=True)
            self.instances[name] = "Stopped"
            self.configs[name] = json.loads(Path(argv[-1]).read_text())
            return 0, "", ""
        if command == "edit":
            return 0, "", ""
        if command == "start":
            if self.start_gate is not None:
                await self.start_gate.wait()
            if self.start_code:
                self.instances[argv[-1]] = "Running"
                return self.start_code, "", "boot failed"
            bind_socket(self.home / "lima" / argv[-1] / "sock" / "docker.sock")
            self.instances[argv[-1]] = "Running"
            return 0, "", ""
        if command == "stop":
            if self.stop_gate is not None:
                await self.stop_gate.wait()
            if self.stop_code:
                return self.stop_code, "", "stop timed out"
            self.instances[argv[-1]] = "Stopped"
            return 0, "", ""
        if command == "delete":
            shutil.rmtree(self.home / "lima" / argv[-1])
            self.instances.pop(argv[-1], None)
            return 0, "", ""
        if command == "shell":
            return await self.guest(argv[argv.index("--workdir") + 3:])
        raise AssertionError(argv)

    async def guest(self, guest: list[str]):
        if guest[0] == "findmnt":
            self.order.append("findmnt")
            self.findmnt_calls += 1
            if self.findmnt_calls > 1 and self.findmnt_after is not None:
                return 0, self.findmnt_after, ""
            return 0, self.findmnt, ""
        if guest[0] == "touch":
            return 1, "", f"touch: cannot touch '{guest[1]}': {self.owner_error}"
        if guest[0] == "sudo":
            target = re.search(r"touch (\S+);", guest[3]).group(1)
            if self.root_writes:
                Path(target).touch()
                return 0, "", ""
            return 1, "", f"touch: cannot touch '{target}': {self.root_error}"
        if guest[0] == "curl" and "host.lima.internal" in guest[-1]:
            if not self.loopback_reachable:
                return self.loopback_exit, "", ""
            port = int(guest[-1].rstrip("/").rsplit(":", 1)[1])
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            return 52, "", ""
        if guest[:2] == ["sh", "-c"]:
            port = int(guest[2].split("http.server ")[1].split()[0])
            if self.forwarded:
                self.listener = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", port)
            return 0, "4242\n", ""
        if guest[0] == "curl":
            return 0, "", ""
        if guest[0] == "kill":
            if self.listener is not None:
                self.listener.close()
                await self.listener.wait_closed()
            return 0, "", ""
        raise AssertionError(guest)


@pytest.fixture
def short_home():
    # Unix socket paths must fit in 103 bytes; pytest's tmp_path does not.
    path = Path(tempfile.mkdtemp(prefix="dlb-", dir="/tmp")).resolve()
    yield path
    shutil.rmtree(path, ignore_errors=True)


def controller_for(home: Path, *, version: str = "2.2.1", vm_types=("vz",), limactl: bool = True, clock=None):
    project = home / "project"
    project.mkdir(exist_ok=True)
    bin_dir = home / "bin"
    _executable(bin_dir / "docker")
    if limactl:
        _executable(bin_dir / "limactl")
    _executable(home / "user" / ".docker" / "cli-plugins" / "docker-compose")
    fake = FakeLima(home, project, version=version, vm_types=vm_types)
    environ = {"PATH": str(bin_dir), "HOME": str(home / "user")}
    timing = {} if clock is None else {"sleep": clock.sleep, "clock": clock.monotonic}
    controller = DockerController(
        Settings(home=home), run=fake, environ=lambda: dict(environ), forward_settle_seconds=0, **timing
    )
    return controller, fake, project


@pytest.mark.asyncio
async def test_prepare_creates_the_vm_in_delibras_own_lima_home(short_home) -> None:
    controller, fake, project = controller_for(short_home)

    policy = await controller.prepare_lima("a" * 32, project)

    name = instance_name("a" * 32)
    assert (policy.status, policy.backend, policy.lima_instance) == ("ready", "lima", name)
    assert (policy.lima_version, policy.docker_version, policy.host_loopback_closed) == ("2.2.1", "29.9.2", False)
    assert fake.instances == {name: "Stopped"}
    assert fake.configs[name]["mounts"] == [{"location": str(project), "writable": False}]
    assert "networkOpts" not in fake.configs[name]
    lima_homes = {env.get("LIMA_HOME") for argv, env in zip(fake.calls, fake.environs) if Path(argv[0]).name == "limactl"}
    assert lima_homes == {str(short_home / "lima")}
    assert (short_home / "lima").stat().st_mode & 0o777 == 0o700


@pytest.mark.asyncio
async def test_lima_2_2_records_that_host_loopback_is_open(short_home) -> None:
    controller, fake, project = controller_for(short_home)
    fake.loopback_reachable = True

    policy = await controller.prepare_lima("a" * 32, project)

    assert (policy.status, policy.host_loopback_closed) == ("ready", False)


@pytest.mark.asyncio
async def test_lima_2_3_closes_host_loopback_or_refuses(short_home) -> None:
    controller, fake, project = controller_for(short_home, version="2.3.0")
    fake.loopback_reachable = True

    policy = await controller.prepare_lima("a" * 32, project)

    assert fake.configs[instance_name("a" * 32)]["networkOpts"] == {"hostLoopback": False}
    assert policy.status == "error"
    assert "still reached" in (policy.error or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("curl_exit", [7, 28])
async def test_lima_2_2_never_records_host_loopback_closed(short_home, curl_exit) -> None:
    controller, fake, project = controller_for(short_home)
    fake.loopback_reachable = False
    fake.loopback_exit = curl_exit

    policy = await controller.prepare_lima("a" * 32, project)

    assert policy.status == "error"
    assert policy.host_loopback_closed is None
    assert "did not reach its own listener" in (policy.error or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("curl_exit", sorted(CLOSED_LOOPBACK_CURL_EXITS))
async def test_lima_2_3_records_host_loopback_closed_when_nothing_arrives(short_home, curl_exit) -> None:
    controller, fake, project = controller_for(short_home, version="2.3.0")
    fake.loopback_reachable = False
    fake.loopback_exit = curl_exit

    policy = await controller.prepare_lima("a" * 32, project)

    assert (policy.status, policy.host_loopback_closed) == ("ready", True)


@pytest.mark.asyncio
async def test_lima_2_3_any_unrecorded_curl_exit_fails_closed(short_home) -> None:
    # 6 (cannot resolve) is never a "closed" answer, so the loop is never empty.
    others = [code for code in (6, 7, 28, 35) if code not in CLOSED_LOOPBACK_CURL_EXITS]
    for index, curl_exit in enumerate(others):
        controller, fake, project = controller_for(short_home, version="2.3.0")
        fake.loopback_reachable = False
        fake.loopback_exit = curl_exit

        policy = await controller.prepare_lima(f"{index:x}" * 32, project)

        assert policy.status == "error", curl_exit
        assert "did not run" in (policy.error or ""), curl_exit


@pytest.mark.asyncio
async def test_lima_2_3_loopback_probe_that_did_not_run_fails_closed(short_home) -> None:
    controller, fake, project = controller_for(short_home, version="2.3.0")
    fake.loopback_reachable = False
    fake.loopback_exit = 6  # curl could not resolve host.lima.internal

    policy = await controller.prepare_lima("a" * 32, project)

    assert policy.status == "error"
    assert "did not run" in (policy.error or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version", "vm_types", "limactl", "reason"),
    [
        ("2.2.0", ("vz",), True, "older than 2.2.1"),
        ("2.3.0-beta.1", ("vz",), True, "stable Lima version"),
        ("2.2.1", ("qemu",), True, "no vz"),
        ("2.2.1", ("vz",), False, "not on PATH"),
    ],
)
async def test_unavailable_lima_is_an_error_never_a_fallback(short_home, version, vm_types, limactl, reason) -> None:
    controller, fake, project = controller_for(short_home, version=version, vm_types=vm_types, limactl=limactl)

    policy = await controller.prepare_lima("a" * 32, project)

    assert (policy.status, policy.backend) == ("error", None)
    assert reason in (policy.error or "")
    assert fake.instances == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "breach",
    ["home_share", "writable_share", "owner_not_erofs", "root_writes", "ro_not_restored", "forwarded"],
)
async def test_a_failed_probe_fails_closed_and_stops_the_vm(short_home, breach) -> None:
    controller, fake, project = controller_for(short_home)
    if breach == "home_share":
        fake.findmnt += f"{short_home / 'user'} virtiofs ro,relatime\n"
    elif breach == "writable_share":
        fake.findmnt = f"{project} virtiofs rw,relatime\n"
    elif breach == "owner_not_erofs":
        fake.owner_error = "Permission denied"
    elif breach == "root_writes":
        fake.root_writes = True
    elif breach == "ro_not_restored":
        fake.findmnt_after = f"{project} virtiofs rw,relatime\n"
    else:
        fake.forwarded = True

    policy = await controller.prepare_lima("a" * 32, project)

    assert policy.status == "error"
    assert policy.lima_instance == instance_name("a" * 32)  # Delete VM stays possible
    assert set(fake.instances.values()) == {"Stopped"}
    assert not list(project.glob(".delibra-ro-probe-*"))  # a written marker is removed


@pytest.mark.asyncio
async def test_a_cold_lease_reshares_starts_and_probes(short_home) -> None:
    controller, fake, project, _clock = leased_controller(short_home)
    policy = await controller.prepare_lima("a" * 32, project)
    fake.calls.clear()

    access, state = await controller.lease("a" * 32, project, policy, owner="p:s1:1")

    name = instance_name("a" * 32)
    assert access.socket == socket_path(short_home / "lima", name)
    assert (state.backend, state.instance, state.lima_version) == ("lima", name, "2.2.1")
    assert ["edit", "--tty=false", "--mount-only", str(project), name] in [
        call[1:] for call in fake.calls
    ]
    assert fake.instances[name] == "Running"


@pytest.mark.asyncio
async def test_a_vm_that_will_not_stop_stays_held_and_is_reported(short_home) -> None:
    controller, fake, project, clock = leased_controller(short_home)
    policy = await controller.prepare_lima("a" * 32, project)
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    name = instance_name("a" * 32)
    fake.stop_code = 1  # both `stop` and `stop --force` fail; list still says Running

    await controller.release("p:s1:1")
    await clock.advance(minutes=10)

    assert fake.instances[name] == "Running"
    failed = await controller.prepare_lima("a" * 32, project)
    assert failed.status == "error" and "did not stop" in (failed.error or "")

    fake.stop_code = 0
    await controller.stop_all(include_held=True)
    assert fake.instances[name] == "Stopped"


@pytest.mark.asyncio
async def test_a_failed_start_stops_the_vm_and_refuses(short_home) -> None:
    controller, fake, project = controller_for(short_home)
    policy = await controller.prepare_lima("a" * 32, project)
    fake.start_code = 1

    with pytest.raises(DockerUnavailable, match="boot failed"):
        await controller.lease("a" * 32, project, policy, owner="p:s1:1")

    assert fake.instances[instance_name("a" * 32)] == "Stopped"
    assert controller.leased(instance_name("a" * 32)) == 0


@pytest.mark.asyncio
async def test_a_failed_lease_whose_vm_will_not_stop_says_so(short_home) -> None:
    controller, fake, project = controller_for(short_home)
    policy = await controller.prepare_lima("a" * 32, project)
    fake.forwarded = True  # a probe fails after the start
    fake.stop_code = 1  # and the VM will not stop

    with pytest.raises(DockerStopFailed, match="did not stop"):
        await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    assert fake.instances[instance_name("a" * 32)] == "Running"


@pytest.mark.asyncio
async def test_no_container_outlives_a_stopped_vm(short_home) -> None:
    controller, fake, project, clock = leased_controller(short_home)
    policy = await controller.prepare_lima("a" * 32, project)
    left_over = "a" * 64  # e.g. started with --restart=always before the last stop
    fake.containers = [left_over]
    fake.order.clear()

    await controller.lease("a" * 32, project, policy, owner="p:s1:1")

    assert fake.removed == [left_over]
    assert fake.order[0] == "rm"  # before any probe, and so before any turn
    fake.containers = ["b" * 64]
    await controller.release("p:s1:1")
    await clock.advance(minutes=10)
    assert fake.removed == [left_over, "b" * 64]


@pytest.mark.asyncio
async def test_a_container_listing_that_is_not_ids_fails_closed(short_home) -> None:
    controller, fake, project = controller_for(short_home)
    policy = await controller.prepare_lima("a" * 32, project)
    fake.containers = ["--help"]

    with pytest.raises(DockerUnavailable, match="listing the VM's containers"):
        await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    assert fake.instances[instance_name("a" * 32)] == "Stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("guest_docker", "accepted"),
    [("29.9.2", True), ("29.10.0", True), ("30.0.0", True), ("29.0.0", False), ("30.0.0-rc.1", False)],
)
async def test_guest_docker_is_a_stable_release_at_least_the_verified_one(short_home, guest_docker, accepted) -> None:
    controller, fake, project = controller_for(short_home)
    fake.guest_docker = guest_docker

    policy = await controller.prepare_lima("a" * 32, project)

    assert (policy.status == "ready") is accepted
    if not accepted:
        assert "re-run spike S5" in (policy.error or "")


@pytest.mark.asyncio
async def test_a_retry_without_lima_keeps_the_vm_deletable(short_home) -> None:
    controller, _fake, project = controller_for(short_home)
    await controller.prepare_lima("a" * 32, project)
    (short_home / "bin" / "limactl").unlink()

    policy = await controller.prepare_lima("a" * 32, project)

    assert policy.status == "error"
    assert policy.lima_instance == instance_name("a" * 32)


@pytest.mark.asyncio
async def test_a_lease_refuses_a_missing_vm(short_home) -> None:
    controller, _fake, project = controller_for(short_home)
    policy = DockerPolicy(enabled=True, backend="lima", status="ready", lima_instance=instance_name("a" * 32))

    with pytest.raises(DockerUnavailable, match="VM is missing"):
        await controller.lease("a" * 32, project, policy, owner="p:s1:1")


@pytest.mark.asyncio
async def test_stop_all_skips_a_vm_a_turn_holds_unless_shutting_down(short_home) -> None:
    controller, fake, project = controller_for(short_home)
    policy = await controller.prepare_lima("a" * 32, project)
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    stale = "delibra-ffffffffff"
    fake.instances[stale] = "Running"

    await controller.stop_all()

    assert fake.instances == {instance_name("a" * 32): "Running", stale: "Stopped"}
    await controller.stop_all(include_held=True)
    assert set(fake.instances.values()) == {"Stopped"}


@pytest.mark.asyncio
async def test_stop_all_without_a_lima_home_runs_nothing(short_home) -> None:
    controller, fake, _project = controller_for(short_home)

    await controller.stop_all()

    assert fake.calls == []


@pytest.mark.asyncio
async def test_adopting_local_docker_needs_a_users_unix_socket(short_home) -> None:
    controller, fake, _project = controller_for(short_home)
    endpoint = short_home / "desktop.sock"
    bind_socket(endpoint)
    inspect = {"answer": json.dumps(f"unix://{endpoint}")}
    original = fake.__call__

    async def run(argv, environ, timeout):
        if argv[1:3] == ["context", "inspect"]:
            return 0, inspect["answer"], ""
        return await original(argv, environ, timeout)

    controller._run = run
    policy = await controller.adopt_local()
    assert (policy.status, policy.backend, policy.local_endpoint) == ("ready", "local", str(endpoint))
    assert policy.local_acknowledged_at is not None

    inspect["answer"] = json.dumps("tcp://192.168.1.9:2375")
    with pytest.raises(DockerUnavailable, match="only a unix socket"):
        await controller.adopt_local()


@pytest.mark.asyncio
async def test_backend_refusal_never_falls_back_to_local(short_home) -> None:
    controller, _fake, project = controller_for(short_home, limactl=False)
    policy = DockerPolicy(enabled=True, backend="lima", status="ready", lima_instance=instance_name("a" * 32))

    refusal = await controller.backend_refusal(policy)

    assert refusal is not None and "will not fall back to local Docker" in refusal
    assert await controller.backend_refusal(DockerPolicy()) is None
    assert "not ready" in (await controller.backend_refusal(DockerPolicy(enabled=True, status="error")) or "")


@pytest.mark.asyncio
async def test_delete_removes_the_vm_and_refuses_a_held_one(short_home) -> None:
    controller, fake, project = controller_for(short_home)
    policy = await controller.prepare_lima("a" * 32, project)
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    name = instance_name("a" * 32)

    with pytest.raises(DockerUnavailable, match="in use"):
        await controller.delete(name)
    await controller.release("p:s1:1")
    fake.stop_code = 1  # a VM that will not stop is never deleted under it
    with pytest.raises(DockerUnavailable, match="did not stop"):
        await controller.delete(name)
    fake.stop_code = 0
    await controller.stop_all(include_held=True)
    await controller.delete(name)

    assert not (short_home / "lima" / name).exists()
    assert name not in fake.instances


@pytest.mark.asyncio
async def test_root_may_be_refused_with_either_host_or_guest_error(short_home) -> None:
    controller, fake, project = controller_for(short_home)
    fake.root_error = "Read-only file system"  # remount refused: the guest's ro still holds

    policy = await controller.prepare_lima("a" * 32, project)

    assert policy.status == "ready"


class FakeClock:
    """Monotonic time and sleep that move only when a test advances them."""

    def __init__(self) -> None:
        self.now = 0.0
        self._waiters: list[tuple[float, asyncio.Future]] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        future = asyncio.get_running_loop().create_future()
        self._waiters.append((self.now + seconds, future))
        await future

    async def advance(self, *, minutes: float = 0, seconds: float = 0) -> None:
        self.now += minutes * 60 + seconds
        for deadline, future in list(self._waiters):
            if deadline <= self.now:
                self._waiters.remove((deadline, future))
                if not future.done():
                    future.set_result(None)
        await settle()


async def settle() -> None:
    # The fakes answer without real I/O, so a few loop turns finish a woken stop.
    for _ in range(50):
        await asyncio.sleep(0)


def leased_controller(home: Path, **kwargs):
    clock = FakeClock()
    controller, fake, project = controller_for(home, clock=clock, **kwargs)
    return controller, fake, project, clock


def count(fake: FakeLima, command: str) -> int:
    """limactl subcommands (start/stop/delete) or docker ones (ps = one container sweep)."""

    return sum(
        1 for argv in fake.calls
        if (Path(argv[0]).name == "limactl" and argv[1] == command)
        or (Path(argv[0]).name == "docker" and command in argv[1:] and command == "ps")
    )


def probes(fake: FakeLima) -> int:
    return sum(1 for argv in fake.calls if any("host.lima.internal" in part for part in argv))


async def prepared(controller, project):
    policy = await controller.prepare_lima("a" * 32, project)
    assert policy.status == "ready"
    return policy


@pytest.mark.asyncio
async def test_two_leases_share_one_start_and_idle_stop(short_home) -> None:
    controller, fake, project, clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    fake.calls.clear()
    name = instance_name("a" * 32)

    first, _state = await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    second, _state = await controller.lease("a" * 32, project, policy, owner="p:s2:1")

    assert first.socket == second.socket == socket_path(short_home / "lima", name)
    assert (count(fake, "start"), probes(fake)) == (1, 1)
    assert controller.state(name) == VmState("running", leases=2)
    await controller.release("p:s1:1")
    await controller.release("p:s2:1")
    assert count(fake, "stop") == 0
    assert controller.state(name) == VmState("running", seconds_left=600)
    await clock.advance(minutes=9)
    assert count(fake, "stop") == 0
    assert controller.state(name) == VmState("running", seconds_left=60)
    await clock.advance(minutes=1)
    assert count(fake, "stop") == 1 and fake.instances[name] == "Stopped"
    assert count(fake, "ps") == 2  # one sweep at the cold start, one at the idle stop
    assert controller.state(name) == VmState("stopped")


@pytest.mark.asyncio
async def test_a_lease_in_the_idle_window_cancels_the_stop(short_home) -> None:
    controller, fake, project, clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    fake.calls.clear()
    name = instance_name("a" * 32)
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    await controller.release("p:s1:1")
    await clock.advance(minutes=5)
    fake.containers = ["c" * 64]  # a service the first turn left running

    await controller.lease("a" * 32, project, policy, owner="p:s1:2")
    await clock.advance(minutes=30)

    assert (count(fake, "start"), count(fake, "stop")) == (1, 0)
    assert fake.containers == ["c" * 64]  # containers live between turns
    await controller.release("p:s1:2")
    await clock.advance(minutes=10)
    assert count(fake, "stop") == 1 and fake.instances[name] == "Stopped"
    assert fake.removed == ["c" * 64]  # and are removed at the idle stop


@pytest.mark.asyncio
async def test_a_lease_during_the_idle_stop_waits_then_cold_starts(short_home) -> None:
    controller, fake, project, clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    fake.calls.clear()
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    await controller.release("p:s1:1")
    gate = asyncio.Event()
    original = fake.__call__

    async def slow_stop(argv, environ, timeout):
        if Path(argv[0]).name == "limactl" and argv[1] == "stop":
            await gate.wait()
        return await original(argv, environ, timeout)

    controller._run = slow_stop
    await clock.advance(minutes=10)  # the idle stop now waits inside `limactl stop`
    leasing = asyncio.create_task(controller.lease("a" * 32, project, policy, owner="p:s1:2"))
    await settle()
    assert not leasing.done()

    gate.set()
    await leasing

    assert (count(fake, "stop"), count(fake, "start")) == (1, 2)
    assert controller.state(instance_name("a" * 32)) == VmState("running", leases=1)


@pytest.mark.asyncio
async def test_failed_idle_stop_is_reported(short_home) -> None:
    controller, fake, project, clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    name = instance_name("a" * 32)
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    await controller.release("p:s1:1")
    fake.stop_code = 1  # both `stop` and `stop --force` fail; list still says Running

    await clock.advance(minutes=10)

    state = controller.state(name)
    assert state.status == "stop_failed"
    assert f"limactl stop --force {name}" in (state.command or "")
    fake.stop_code = 0
    await controller.stop_all(include_held=True)
    assert controller.state(name) == VmState("stopped")


@pytest.mark.asyncio
async def test_local_docker_leases_never_start_or_stop(short_home) -> None:
    controller, fake, _project, clock = leased_controller(short_home)
    endpoint = short_home / "desktop.sock"
    bind_socket(endpoint)
    policy = DockerPolicy(enabled=True, backend="local", status="ready", local_endpoint=str(endpoint))

    access, state = await controller.lease("a" * 32, short_home / "project", policy, owner="p:s1:1")
    await controller.release("p:s1:1")
    await clock.advance(minutes=60)

    assert (access.socket, state.backend) == (endpoint, "local")
    assert not [argv for argv in fake.calls if Path(argv[0]).name == "limactl"]


@pytest.mark.asyncio
async def test_delete_refused_while_leased(short_home) -> None:
    controller, fake, project, _clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    name = instance_name("a" * 32)
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")

    with pytest.raises(DockerUnavailable, match="in use"):
        await controller.delete(name)

    assert controller.leased(name) == 1
    assert (short_home / "lima" / name).is_dir()


@pytest.mark.asyncio
async def test_delete_inside_the_idle_window_cancels_the_timer(short_home) -> None:
    controller, fake, project, clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    name = instance_name("a" * 32)
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    await controller.release("p:s1:1")  # idle timer pending

    await controller.delete(name)  # must not refuse

    assert not (short_home / "lima" / name).exists()
    fake.calls.clear()
    await clock.advance(minutes=30)
    assert count(fake, "stop") == 0  # the cancelled timer never fires
    assert controller.state(name) == VmState("stopped")


@pytest.mark.asyncio
async def test_a_releases_of_an_unknown_owner_changes_nothing(short_home) -> None:
    controller, fake, project, clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    name = instance_name("a" * 32)
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")

    await controller.release("p:s9:9")
    await controller.release("p:s9:9")
    await clock.advance(minutes=30)

    assert controller.state(name) == VmState("running", leases=1)


@pytest.mark.asyncio
async def test_a_cold_start_reports_the_lima_that_started_it(short_home) -> None:
    controller, fake, project, _clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    seen = []

    async def record(project_id, state):
        seen.append((project_id, state.lima_version, state.host_loopback_closed))

    controller.on_cold_start = record
    fake.version = "2.3.0"
    fake.loopback_reachable = False
    fake.loopback_exit = next(iter(CLOSED_LOOPBACK_CURL_EXITS))
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    await controller.lease("a" * 32, project, policy, owner="p:s2:1")  # warm: no second report
    await controller.wait_background()

    assert seen == [("a" * 32, "2.3.0", True)]


@pytest.mark.asyncio
async def test_a_failing_cold_start_report_never_fails_the_lease(short_home) -> None:
    controller, _fake, project, _clock = leased_controller(short_home)
    policy = await prepared(controller, project)

    async def broken(project_id, state):
        raise RuntimeError("disk full")

    controller.on_cold_start = broken
    access, _state = await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    await controller.wait_background()

    assert access.socket.name == "docker.sock"


def edits(fake: FakeLima) -> list[str]:
    """The share path of every `limactl edit --mount-only`."""

    return [argv[argv.index("--mount-only") + 1] for argv in fake.calls if "--mount-only" in argv]


@pytest.mark.asyncio
async def test_a_warm_vm_with_another_project_root_is_cold_started_on_the_new_root(short_home) -> None:
    controller, fake, root_a, _clock = leased_controller(short_home)
    policy = await prepared(controller, root_a)
    root_b = short_home / "moved"
    root_b.mkdir()
    fake.calls.clear()
    await controller.lease("a" * 32, root_a, policy, owner="p:s1:1")
    await controller.release("p:s1:1")  # idle, VM still running on root_a
    fake.findmnt = f"{root_b} virtiofs ro,relatime\n"  # the guest now shares the new path

    await controller.lease("a" * 32, root_b, policy, owner="p:s1:2")  # project was rebound

    assert (count(fake, "stop"), count(fake, "start")) == (1, 2)
    assert edits(fake)[-1] == str(root_b)  # _reshare ran before the new start
    assert controller.state(instance_name("a" * 32)) == VmState("running", leases=1)


@pytest.mark.asyncio
async def test_a_root_change_while_another_turn_holds_the_vm_is_refused(short_home) -> None:
    controller, fake, root_a, _clock = leased_controller(short_home)
    policy = await prepared(controller, root_a)
    await controller.lease("a" * 32, root_a, policy, owner="p:s1:1")
    fake.calls.clear()

    with pytest.raises(DockerUnavailable, match="the project moved"):
        await controller.lease("a" * 32, short_home / "moved", policy, owner="p:s2:1")

    assert controller.leased(instance_name("a" * 32)) == 1
    assert count(fake, "stop") == 0


def test_disk_usage_counts_allocated_blocks_without_following_links(short_home) -> None:
    controller, _fake, _project = controller_for(short_home)
    vm = short_home / "lima" / "delibra-0123456789"
    vm.mkdir(parents=True)
    with (vm / "diffdisk").open("wb") as disk:
        disk.truncate(10**9)  # a sparse 1 GB disk
        disk.write(b"x" * 4096)
    outside = short_home / "outside"
    outside.write_bytes(b"y" * 2_000_000)
    (vm / "link").symlink_to(outside)
    (vm / "dirlink").symlink_to(short_home, target_is_directory=True)

    used = controller.disk_usage("delibra-0123456789")

    assert 0 < used < 10**6
    assert controller.disk_usage("delibra-ffffffffff") == 0  # no VM folder


@pytest.mark.asyncio
async def test_stop_now_stops_an_unused_vm_and_refuses_a_leased_one(short_home) -> None:
    controller, fake, project, clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    name = instance_name("a" * 32)
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")

    with pytest.raises(DockerUnavailable, match="in use"):
        await controller.stop_now(name)
    await controller.release("p:s1:1")
    await controller.stop_now(name)

    assert fake.instances[name] == "Stopped"
    assert controller.state(name) == VmState("stopped")
    fake.calls.clear()
    await clock.advance(minutes=30)
    assert count(fake, "stop") == 0  # the idle timer was cancelled


@pytest.mark.asyncio
async def test_the_idle_stop_follows_the_projects_setting(short_home) -> None:
    controller, fake, project, clock = leased_controller(short_home)
    policy = replace(await prepared(controller, project), idle_minutes=5)
    name = instance_name("a" * 32)
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    await controller.release("p:s1:1")

    assert controller.state(name) == VmState("running", seconds_left=300)
    await clock.advance(minutes=5)
    assert fake.instances[name] == "Stopped"


@pytest.mark.asyncio
async def test_a_failed_cold_start_is_shown_until_the_next_start_succeeds(short_home) -> None:
    controller, fake, project, _clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    name = instance_name("a" * 32)
    fake.start_code = 1

    with pytest.raises(DockerUnavailable):
        await controller.lease("a" * 32, project, policy, owner="p:s1:1")

    failed = controller.state(name)
    assert failed.status == "stopped" and failed.start_error and "start" in failed.start_error
    fake.start_code = 0
    await controller.lease("a" * 32, project, policy, owner="p:s1:2")
    assert controller.state(name) == VmState("running", leases=1)


@pytest.mark.asyncio
async def test_a_failed_cold_start_whose_vm_will_not_stop_shows_stop_failed(short_home) -> None:
    # Review round 1, LM1: the tab must say the VM may run, and offer the command.
    controller, fake, project, _clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    name = instance_name("a" * 32)
    fake.forwarded = True  # a probe fails after the start
    fake.stop_code = 1  # and the VM will not stop

    with pytest.raises(DockerStopFailed):
        await controller.lease("a" * 32, project, policy, owner="p:s1:1")

    state = controller.state(name)
    assert state.status == "stop_failed" and "limactl stop --force" in (state.command or "")
    fake.stop_code = 0
    await controller.stop_all(include_held=True)
    stopped = controller.state(name)
    assert stopped.status == "stopped" and stopped.start_error
    assert "LIMA_HOME" not in stopped.start_error  # the command never reaches the start error


@pytest.mark.asyncio
async def test_a_running_vm_that_will_not_stop_before_a_reshare_shows_stop_failed(short_home) -> None:
    controller, fake, project, _clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    name = instance_name("a" * 32)
    fake.instances[name] = "Running"  # left running, not warm
    fake.stop_code = 1

    with pytest.raises(DockerUnavailable, match="did not stop"):
        await controller.lease("a" * 32, project, policy, owner="p:s1:1")

    assert controller.state(name).status == "stop_failed"
    assert "LIMA_HOME" not in (controller._start_errors.get(name) or "")


@pytest.mark.asyncio
async def test_a_delete_whose_stop_fails_forgets_the_warm_vm(short_home) -> None:
    # LL4: a later lease must verify the VM again, not reuse it as warm.
    controller, fake, project, _clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    name = instance_name("a" * 32)
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    await controller.release("p:s1:1")
    fake.stop_code = 1

    with pytest.raises(DockerUnavailable, match="did not stop"):
        await controller.delete(name)

    assert controller.state(name).status == "stop_failed"
    fake.stop_code = 0
    fake.calls.clear()
    await controller.lease("a" * 32, project, policy, owner="p:s1:2")
    assert count(fake, "start") == 1


@pytest.mark.asyncio
async def test_a_vm_being_stopped_reads_stopping(short_home) -> None:
    # LL3/L6: never "stops in None min".
    controller, fake, project, _clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    name = instance_name("a" * 32)
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")
    await controller.release("p:s1:1")
    fake.stop_gate = asyncio.Event()

    stopping = asyncio.create_task(controller.stop_now(name))
    await settle()
    assert controller.state(name) == VmState("stopping")
    fake.stop_gate.set()
    await stopping
    assert controller.state(name) == VmState("stopped")


@pytest.mark.asyncio
async def test_a_lease_refuses_a_vm_that_is_not_the_projects_own(short_home) -> None:
    # S-L1: a manifest can be edited; only the canonical VM is ever leased.
    controller, fake, project, _clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    other = replace(policy, lima_instance=instance_name("b" * 32))

    with pytest.raises(DockerUnavailable, match="not this project's"):
        await controller.lease("a" * 32, project, other, owner="p:s1:1")

    assert controller.leased(instance_name("b" * 32)) == 0


@pytest.mark.asyncio
async def test_a_cold_start_in_progress_makes_the_vm_busy(short_home) -> None:
    # M1: the instance lock is held before the owner is added.
    controller, fake, project, _clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    name = instance_name("a" * 32)
    assert not controller.busy(name)
    fake.start_gate = asyncio.Event()

    leasing = asyncio.create_task(controller.lease("a" * 32, project, policy, owner="p:s1:1"))
    await settle()
    assert controller.leased(name) == 0 and controller.busy(name)
    deleting = asyncio.create_task(controller.delete(name))
    fake.start_gate.set()
    await leasing
    with pytest.raises(DockerInUse):
        await deleting
    assert controller.busy(name)
    await controller.release("p:s1:1")
    assert not controller.busy(name)
    assert (short_home / "lima" / name).is_dir()


@pytest.mark.asyncio
async def test_a_saved_idle_time_reaches_a_turn_already_running(short_home) -> None:
    # L5: the lease captured 10 minutes; the save during the turn wins.
    controller, fake, project, _clock = leased_controller(short_home)
    policy = await prepared(controller, project)
    name = instance_name("a" * 32)
    await controller.lease("a" * 32, project, policy, owner="p:s1:1")

    controller.set_idle_minutes(name, 5)
    await controller.release("p:s1:1")

    assert controller.state(name) == VmState("running", seconds_left=300)


@pytest.mark.asyncio
async def test_a_preparation_whose_vm_will_not_stop_stores_no_stop_command(short_home) -> None:
    # Review round 2: the stored error reaches LAN viewers; the command stays on the VM line.
    controller, fake, project, _clock = leased_controller(short_home)
    fake.stop_code = 1

    policy = await controller.prepare_lima("a" * 32, project)

    assert policy.status == "error" and "LIMA_HOME" not in (policy.error or "")
    assert "did not stop" in (policy.error or "")
    assert controller.state(instance_name("a" * 32)).status == "stop_failed"
