"""Create or adopt a project's Python environment outside any agent sandbox."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Literal

from app.coding import ENV_CANDIDATES, CodingEnvState
from app.storage import StorageError, ensure_project_subdirectory, utc_now

CREATE_TIMEOUT_SECONDS = 900
PROBE_TIMEOUT_SECONDS = 10
STDERR_TAIL_BYTES = 4_000
SERVER_ENV_KEYS = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TERM", "CONDA_EXE")
_PYTHON_VERSION = re.compile(r"Python (\d+\.\d+\.\d+\S*)")
_BASE_PROBE = "import sys, os; print(sys.base_prefix); print(os.path.realpath(sys.executable))"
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


async def _python_version(
    python: Path, environ: dict[str, str], timeout: float = CREATE_TIMEOUT_SECONDS
) -> str | None:
    """`python --version`'s version number; None unless it ran and printed one."""

    code, out, err = await _run([str(python), "--version"], environ, timeout)
    match = _PYTHON_VERSION.fullmatch((out or err).strip())
    return match.group(1) if code == 0 and match else None


def _error(message: str, *, created: bool, folder: str = "envs") -> CodingEnvState:
    return CodingEnvState(
        status="error",
        error=message.encode("utf-8")[-STDERR_TAIL_BYTES:].decode("utf-8", "ignore"),
        created_by_delibra=created,
        updated_at=utc_now(),
        dir=folder,
    )


def _grantable_read(path: Path, project_root: Path) -> bool:
    """A directory the sandbox may read without exposing the project's
    surroundings: not inside the project (already readable), not an ancestor
    of it, and not the home folder or one of its ancestors."""

    home = Path.home().resolve()
    project = project_root.resolve()
    return (
        path.is_absolute()
        and path.is_dir()
        and not path.is_relative_to(project)
        and not project.is_relative_to(path)
        and not home.is_relative_to(path)
    )


async def _base_reads(python: Path, project_root: Path, environ: dict[str, str]) -> list[str]:
    """The venv's base interpreter directories (base prefix and the real
    executable's prefix); none when the probe fails."""

    code, out, _err = await _run([str(python), "-I", "-c", _BASE_PROBE], environ, PROBE_TIMEOUT_SECONDS)
    lines = out.splitlines()
    if code != 0 or len(lines) != 2:
        return []
    prefix, executable = (Path(os.path.realpath(line.strip())) for line in lines)
    found = {prefix, executable.parent.parent}
    return sorted(str(path) for path in found if _grantable_read(path, project_root))


def _uv_dir(environ: dict[str, str], project_root: Path) -> str | None:
    found = shutil.which("uv", path=environ.get("PATH"))
    if found is None:
        return None
    directory = Path(os.path.realpath(found)).parent
    return str(directory) if _grantable_read(directory, project_root) else None


async def _ready(
    project_root: Path, folder: str, tool: str, version: str, *, created: bool, environ: dict[str, str]
) -> CodingEnvState:
    python = project_root / folder / "bin" / "python"
    return CodingEnvState(
        status="ready",
        tool=tool,
        python=version,
        created_by_delibra=created,
        updated_at=utc_now(),
        dir=folder,
        base_reads=await _base_reads(python, project_root, environ),
        uv_dir=_uv_dir(environ, project_root),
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
    project_root: Path, environ: dict[str, str], candidates: tuple[str, ...] = ENV_CANDIDATES
) -> CodingEnvState | None:
    """The first candidate folder with bin/python, or an error for one Delibra must not touch."""

    for folder in candidates:
        target = project_root / folder
        if _symlinked(project_root, folder):
            return _error("coding environment symlinks are not allowed", created=False, folder=folder)
        # bin/python itself may be a symlink, as every venv's is; running it checks it.
        python = target / "bin" / "python"
        if python.exists():
            version = await _python_version(python, environ)
            if version is None:
                return _error(
                    f"{python} does not answer --version; Delibra will not modify it",
                    created=False, folder=folder,
                )
            return await _ready(project_root, folder, "existing", version, created=False, environ=environ)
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
) -> CodingEnvState:
    """Adopt `folder` (a validated project-relative path) or, without one, the
    first of .venv, venv, envs; otherwise create the environment with `tool`."""

    adopted = await _adopt(project_root, environ, ENV_CANDIDATES if folder is None else (folder,))
    if adopted is not None:
        return adopted
    plan = _creation(project_root, environ, tool, folder)
    if isinstance(plan, str):
        return _error(plan, created=False, folder=folder or "envs")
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
    version = await _python_version(python, environ)
    if version is None:
        return _error(
            f"{chosen} created {python}, but it does not answer --version", created=True, folder=folder
        )
    return await _ready(project_root, folder, chosen, version, created=True, environ=environ)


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
    return await _python_version(python, environ, PROBE_TIMEOUT_SECONDS)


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
