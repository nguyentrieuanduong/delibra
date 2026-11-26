"""Create or adopt a project's Python environment outside any agent sandbox."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Literal, Sequence

from app.coding import ENV_CANDIDATES, CodingEnvState
from app.storage import StorageError, ensure_project_subdirectory, utc_now

CREATE_TIMEOUT_SECONDS = 900
PROBE_TIMEOUT_SECONDS = 10
STDERR_TAIL_BYTES = 4_000
SERVER_ENV_KEYS = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TERM", "CONDA_EXE")
# Bounded and plain (R2-S2-2): the version is stored where agents can read it.
_PYTHON_VERSION = re.compile(r"Python (\d{1,3}\.\d{1,3}\.\d{1,4}[0-9A-Za-z.+]{0,16})", re.ASCII)
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
# R1-C1/S3: bin/python is agent-writable (a planted script, .pth files), so the one
# probe that runs it does so under sandbox-exec: no writes, network, forks, Apple
# events, launchd jobs or mach lookups, and Python with -I -S (no site, no .pth).
_PROBE_PROFILE = (
    "(version 1)(allow default)(deny network*)"
    '(deny file-write*)(allow file-write* (literal "/dev/null"))'
    "(deny process-fork)(deny lsopen)(deny appleevent-send)"
    "(deny process-info* (target others))(deny signal (target others))"
    "(deny user-preference-write)(deny job-creation)(deny file-mount)"
    "(deny mach-register)(deny mach-lookup)(deny distributed-notification-post)"
)
# Never granted as a base-interpreter read, nor anything inside them.
_PRIVATE_HOME_DIRS = (".ssh", ".codex", ".claude", ".gnupg", ".aws", ".config/gh")
EnvTool = Literal["auto", "uv", "conda", "venv"]
ENV_TOOL_CHOICES: tuple[EnvTool, ...] = ("auto", "uv", "conda", "venv")


def server_environment() -> dict[str, str]:
    """The server's own variables that env creation and env probes run with."""

    return {key: os.environ[key] for key in SERVER_ENV_KEYS if key in os.environ}


async def _run(
    argv: list[str], environ: dict[str, str], timeout: float = CREATE_TIMEOUT_SECONDS
) -> tuple[int, str, str]:
    process = await asyncio.create_subprocess_exec(
        *argv,
        env=environ,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.CancelledError:
        process.kill()
        await process.communicate()
        raise
    except TimeoutError:
        process.kill()
        await process.communicate()
        return 124, "", "environment creation timed out"
    return (
        process.returncode or 0,
        out.decode("utf-8", "replace"),
        err.decode("utf-8", "replace"),
    )


def _sbpl(path: Path) -> str:
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _probe_profile(readable: Sequence[Path]) -> str:
    """No file contents under the home folder except the environment and its
    granted base interpreter (R2-S2-2): a planted bin/python reads nothing private."""

    home = Path(os.path.realpath(Path.home()))
    allowed = " ".join(f"(subpath {_sbpl(Path(os.path.realpath(path)))})" for path in readable)
    return (
        _PROBE_PROFILE
        + f"(deny file-read-data (subpath {_sbpl(home)}))"
        + (f"(allow file-read-data {allowed})" if allowed else "")
    )


async def _python_version(
    python: Path,
    environ: dict[str, str],
    timeout: float = CREATE_TIMEOUT_SECONDS,
    *,
    readable: Sequence[Path] = (),
) -> str | None:
    """`python --version`'s version number, run sandboxed; None unless it ran and
    printed one (or sandbox-exec is missing: the probe never runs unsandboxed).
    `readable`: the environment and its base folders, the only home reads."""

    if not os.path.exists(SANDBOX_EXEC):
        return None
    code, out, err = await _run(
        [SANDBOX_EXEC, "-p", _probe_profile(readable), str(python), "-I", "-S", "--version"], environ, timeout
    )
    match = _PYTHON_VERSION.fullmatch((out or err).strip())
    return match.group(1) if code == 0 and match else None


async def _probe_version(
    env_dir: Path,
    project_root: Path,
    environ: dict[str, str],
    forbidden: Sequence[Path],
    timeout: float = CREATE_TIMEOUT_SECONDS,
) -> str | None:
    """The environment's bin/python version, with the environment and its granted
    base folders as the only home reads (computed first, without running anything)."""

    bases = [Path(item) for item in _base_reads(env_dir, project_root, forbidden)]
    return await _python_version(env_dir / "bin" / "python", environ, timeout, readable=(env_dir, *bases))


def _error(message: str, *, created: bool, folder: str) -> CodingEnvState:
    return CodingEnvState(
        status="error",
        error=message.encode("utf-8")[-STDERR_TAIL_BYTES:].decode("utf-8", "ignore"),
        created_by_delibra=created,
        updated_at=utc_now(),
        dir=folder,
    )


def _grantable_read(path: Path, project_root: Path, forbidden: Sequence[Path] = ()) -> bool:
    """A directory the sandbox may read without exposing the project's
    surroundings: not inside the project (already readable), not the home
    folder, Delibra's home, another project or a credentials folder, and no
    ancestor of any of them."""

    home = Path(os.path.realpath(Path.home()))
    project = Path(os.path.realpath(project_root))
    private = [project, home, *(Path(os.path.realpath(item)) for item in forbidden),
               *(home / name for name in _PRIVATE_HOME_DIRS)]
    return (
        path.is_absolute()
        and path.is_dir()
        and not path.is_relative_to(project)
        and not any(item.is_relative_to(path) for item in private)
        and not any(path.is_relative_to(item) for item in private[2:])
    )


def checked_grants(
    state: CodingEnvState, project_root: Path, forbidden: Sequence[Path]
) -> tuple[tuple[Path, ...], Path | None, tuple[str, ...]]:
    """The stored base reads and uv folder that still pass the grant rules, at
    every turn (R2-S2-1): a planted or stale manifest never widens the sandbox.
    Returns (base reads, uv folder, warnings for what was dropped)."""

    reads: list[Path] = []
    dropped: list[str] = []
    for item in state.base_reads:
        path = Path(item)
        if _grantable_read(path, project_root, forbidden) and _holds_interpreter(path):
            reads.append(path)
        else:
            dropped.append(item)
    uv_dir = None
    if state.uv_dir is not None:
        if _grantable_read(Path(state.uv_dir), project_root, forbidden):
            uv_dir = Path(state.uv_dir)
        else:
            dropped.append(state.uv_dir)
    warnings = tuple(f"Environment read not granted: {item} (prepare the environment again)" for item in dropped)
    return tuple(reads), uv_dir, warnings


def _holds_interpreter(path: Path) -> bool:
    try:
        return any(name.startswith("python") for name in os.listdir(path / "bin"))
    except OSError:
        return False


def _base_reads(env_dir: Path, project_root: Path, forbidden: Sequence[Path]) -> list[str]:
    """The base interpreter's prefixes a venv links to, read without running
    anything (R1-C1): pyvenv.cfg's `home` and the real path of bin/python.
    Both are agent-writable, so only folders holding an interpreter pass."""

    found = {Path(os.path.realpath(env_dir / "bin" / "python")).parent.parent}
    try:
        config = (env_dir / "pyvenv.cfg").read_text(encoding="utf-8", errors="replace")
    except OSError:
        config = ""
    for line in config.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "home" and value.strip():
            found.add(Path(os.path.realpath(value.strip())).parent)
    return sorted(
        str(path) for path in found
        if _grantable_read(path, project_root, forbidden) and _holds_interpreter(path)
    )


def _uv_dir(environ: dict[str, str], project_root: Path, forbidden: Sequence[Path]) -> str | None:
    found = shutil.which("uv", path=environ.get("PATH"))
    if found is None:
        return None
    directory = Path(os.path.realpath(found)).parent
    return str(directory) if _grantable_read(directory, project_root, forbidden) else None


async def _ready(
    project_root: Path, folder: str, tool: str, version: str, *, created: bool,
    environ: dict[str, str], forbidden: Sequence[Path],
) -> CodingEnvState:
    return CodingEnvState(
        status="ready",
        tool=tool,
        python=version,
        created_by_delibra=created,
        updated_at=utc_now(),
        dir=folder,
        base_reads=_base_reads(project_root / folder, project_root, forbidden),
        uv_dir=_uv_dir(environ, project_root, forbidden),
    )


def _symlinked(project_root: Path, folder: str) -> bool:
    """Any folder on the way, the folder itself or its bin is a symlink."""

    path = project_root
    for part in (*folder.split("/"), "bin"):
        path = path / part
        if path.is_symlink():
            return True
    return False


async def _adopt(
    project_root: Path, environ: dict[str, str], candidates: tuple[str, ...], forbidden: Sequence[Path]
) -> CodingEnvState | None:
    """The first candidate folder with bin/python, or an error for one Delibra must not touch."""

    for folder in candidates:
        target = project_root / folder
        if _symlinked(project_root, folder):
            return _error("coding environment symlinks are not allowed", created=False, folder=folder)
        # bin/python itself may be a symlink, as every venv's is; running it checks it.
        python = target / "bin" / "python"
        if python.exists():
            version = await _probe_version(target, project_root, environ, forbidden)
            if version is None:
                return _error(
                    f"{python} does not answer --version; Delibra will not modify it",
                    created=False, folder=folder,
                )
            return await _ready(
                project_root, folder, "existing", version, created=False, environ=environ, forbidden=forbidden
            )
    for folder in candidates:
        target = project_root / folder
        if target.exists():
            return _error(
                f"{target} exists without bin/python; Delibra will not modify it",
                created=False, folder=folder,
            )
    return None


def _creation(
    project_root: Path, environ: dict[str, str], tool: EnvTool, folder: str | None
) -> tuple[str, str, list[str]] | str:
    """(tool, folder, argv) for the chosen or first available tool (conda, uv,
    venv), or why none can run. Without a chosen folder conda uses `envs`, the
    others `.venv`."""

    search = environ.get("PATH")
    uv = shutil.which("uv", path=search)
    conda = environ.get("CONDA_EXE") or shutil.which("conda", path=search)
    base = shutil.which("python3.12", path=search) or shutil.which("python3", path=search)
    if tool == "auto":
        if uv is None and conda is None and base is None:
            return "neither conda, uv nor python3 was found on PATH"
        tool = "conda" if conda else "uv" if uv else "venv"
    if tool == "uv":
        if uv is None:
            return "uv was not found on PATH"
        target = folder or ".venv"
        return "uv", target, [uv, "venv", "--seed", "--python", "3.12", str(project_root / target)]
    if tool == "conda":
        if conda is None:
            return "conda was not found on PATH"
        target = folder or "envs"
        return "conda", target, [conda, "create", "-y", "-p", str(project_root / target), "python=3.12"]
    if base is None:
        return "python3 was not found on PATH"
    target = folder or ".venv"
    return "venv", target, [base, "-m", "venv", str(project_root / target)]


async def prepare_env(
    project_root: Path,
    *,
    environ: dict[str, str],
    tool: EnvTool = "auto",
    folder: str | None = None,
    forbidden_reads: Sequence[Path] = (),
    previous_dir: str = "envs",
) -> CodingEnvState:
    """Adopt `folder` (a validated project-relative path) or, without one, the
    first of .venv, venv, envs; otherwise create the environment with `tool`."""

    adopted = await _adopt(
        project_root, environ, ENV_CANDIDATES if folder is None else (folder,), forbidden_reads
    )
    if adopted is not None:
        return adopted
    plan = _creation(project_root, environ, tool, folder)
    if isinstance(plan, str):
        return _error(plan, created=False, folder=folder or previous_dir)
    chosen, folder, argv = plan
    target = project_root / folder
    python = target / "bin" / "python"
    parent = "/".join(folder.split("/")[:-1])
    if parent:
        try:
            # Symlink-free, one level at a time (the writable-roots rule).
            ensure_project_subdirectory(project_root, parent)
        except StorageError as exc:
            return _error(str(exc), created=False, folder=folder)
    code, _out, err = await _run(argv, environ)
    created = target.exists()
    if code != 0 or not python.exists():
        return _error(err or f"{chosen} exited with status {code}", created=created, folder=folder)
    version = await _probe_version(target, project_root, environ, forbidden_reads)
    if version is None:
        return _error(
            f"{chosen} created {python}, but it does not answer --version", created=True, folder=folder
        )
    return await _ready(
        project_root, folder, chosen, version, created=True, environ=environ, forbidden=forbidden_reads
    )


async def probe_env_python(
    project_root: Path, *, environ: dict[str, str], env_dir: str = "envs"
) -> str | None:
    """Re-read the environment's bin/python version when a run starts; None if it fails.

    A saved "ready" only records what setup saw: a venv whose base Python
    was removed, or an env edited by hand, can stop working later.
    """

    target = project_root / env_dir
    python = target / "bin" / "python"
    if target.is_symlink() or (target / "bin").is_symlink() or not python.exists():
        return None
    return await _probe_version(target, project_root, environ, (), PROBE_TIMEOUT_SECONDS)


def developer_tools_dir(environ: dict[str, str]) -> Path | None:
    """The active macOS developer directory, which /usr/bin/git shims into.

    None when xcode-select is absent (not macOS) or names no directory.
    """

    selector = shutil.which("xcode-select", path=environ.get("PATH"))
    if selector is None:
        return None
    try:
        completed = subprocess.run(
            [selector, "-p"],
            env=environ,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    path = Path(completed.stdout.strip())
    if completed.returncode != 0 or not path.is_absolute() or not path.is_dir():
        return None
    return path
