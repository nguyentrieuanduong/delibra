"""environment.yml and scripts/setup_env.sh: the pinned set and the tool checks (no env is built here)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "setup_env.sh"


def run(*args: str, path: str = "/usr/bin:/bin", cwd: Path = REPO) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["/bin/bash", str(SCRIPT), *args], capture_output=True, text=True,
                          env={"PATH": path, "HOME": str(cwd)}, cwd=cwd, timeout=30)


def test_the_conda_environment_installs_the_locked_pins() -> None:
    text = (REPO / "environment.yml").read_text(encoding="utf-8")
    assert "python=3.12" in text and "- pip" in text
    assert "-r requirements-core.lock" in text
    assert "OpenMP" in text  # why conda NumPy and pip PyTorch need care


def test_an_unknown_tool_is_refused(tmp_path) -> None:
    result = run("--tool", "poetry", str(tmp_path / "env"))
    assert result.returncode != 0
    assert "unknown tool 'poetry' (use conda, pip or uv)" in result.stderr
    assert not (tmp_path / "env").exists()


@pytest.mark.parametrize("tool, missing", [("uv", "uv"), ("conda", "conda"), ("pip", "python3.12")])
def test_a_missing_tool_fails_clearly_and_creates_nothing(tmp_path, tool, missing) -> None:
    empty = tmp_path / "bin"
    empty.mkdir()
    result = subprocess.run(["/bin/bash", str(SCRIPT), "--tool", tool, str(tmp_path / "env")],
                            capture_output=True, text=True, env={"PATH": str(empty)}, cwd=REPO, timeout=30)
    assert result.returncode != 0
    assert f"{missing} not found" in result.stderr
    assert not (tmp_path / "env").exists()


def fake_tools(tmp_path: Path) -> str:
    """conda, uv and python3.12 stand-ins that only record how they were called."""

    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    for name in ("conda", "uv", "python3.12", "python3.13", "python3.14"):
        tool = bin_dir / name
        tool.write_text(f'#!/bin/sh\necho "{name} $*" >> "{tmp_path}/calls.txt"\n'
                        + ('[ "$1 $2" = "info --base" ] && echo "${FAKE_CONDA_BASE:-/nonexistent-conda-base}"\n'
                           'exit 0\n' if name == "conda" else ""))
        tool.chmod(0o755)
    return f"{bin_dir}:/usr/bin:/bin"


@pytest.mark.parametrize("tool, marker", [("pip", "conda-meta"), ("uv", "conda-meta"), ("conda", "pyvenv.cfg")])
def test_an_env_of_another_kind_is_never_overwritten(tmp_path, tool, marker) -> None:
    env = tmp_path / "env"
    env.mkdir()
    (env / marker).mkdir() if marker == "conda-meta" else (env / marker).write_text("home = x\n")
    result = run("--tool", tool, str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode != 0
    assert f"{env} is not a {'conda' if tool == 'conda' else 'venv'} environment" in result.stderr
    assert not (tmp_path / "calls.txt").exists()


def test_a_non_empty_folder_that_is_no_env_is_refused(tmp_path) -> None:
    env = tmp_path / "env"
    env.mkdir()
    (env / "notes.txt").write_text("mine")
    result = run("--tool", "pip", str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode != 0 and "is not a venv environment" in result.stderr
    assert (env / "notes.txt").read_text() == "mine"


def test_the_default_env_path_is_the_repos_envs_folder(tmp_path) -> None:
    # A copy of the repository, so the developer's own envs/ never matters; run from elsewhere.
    repo = make_repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    result = run_repo(repo, "--tool", "uv", path=fake_tools(tmp_path), cwd=elsewhere)
    assert result.returncode == 0, result.stderr
    assert f"uv venv {repo / 'envs'} --python 3.12" in (tmp_path / "calls.txt").read_text()
    assert not (elsewhere / "envs").exists()


def test_a_conda_update_only_adds_packages(tmp_path) -> None:
    env = tmp_path / "env"
    (env / "conda-meta").mkdir(parents=True)
    fake_python(env, "3.12", tmp_path)
    result = run("--tool", "conda", str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls.txt").read_text()
    assert f"conda env update -p {env} -f" in calls and "--prune" not in calls


def make_repo(tmp_path: Path) -> Path:
    """A throwaway copy of the files setup_env.sh reads."""

    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, repo / "scripts" / "setup_env.sh")
    for name in ("requirements-core.lock", "requirements-dev.lock", "environment.yml"):
        shutil.copy2(REPO / name, repo / name)
    return repo


def run_repo(repo: Path, *args: str, path: str, cwd: Path, extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = {"PATH": path, "HOME": str(cwd), **(extra or {})}
    return subprocess.run(["/bin/bash", str(repo / "scripts" / "setup_env.sh"), *args], capture_output=True,
                          text=True, env=env, cwd=cwd, timeout=30)


def fake_python(env: Path, version: str, tmp_path: Path) -> None:
    """bin/python that reports `version` for the version probe and records anything else."""

    (env / "bin").mkdir(parents=True, exist_ok=True)
    python = env / "bin" / "python"
    python.write_text(f'#!/bin/sh\nif [ "$1" = -c ]; then echo {version}; exit 0; fi\n'
                      f'if [ "$1 $2 $3" = "-m pip --version" ]; then [ -e "{env}/nopip" ] && exit 1; exit 0; fi\n'
                      f'echo "envpython $0 $*" >> "{tmp_path}/calls.txt"\n')
    python.chmod(0o755)


def make_venv(env: Path, version: str, tmp_path: Path) -> Path:
    env.mkdir(parents=True, exist_ok=True)
    (env / "pyvenv.cfg").write_text("home = x\n")
    fake_python(env, version, tmp_path)
    return env


def test_an_unsupported_python_is_refused(tmp_path) -> None:
    result = run("--tool", "uv", "--python", "3.11", str(tmp_path / "env"), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode != 0
    assert "unsupported Python '3.11' (use 3.12, 3.13 or 3.14)" in result.stderr
    assert not (tmp_path / "calls.txt").exists() and not (tmp_path / "env").exists()


@pytest.mark.parametrize("version", ["3.13", "3.14"])
def test_uv_builds_the_chosen_python(tmp_path, version) -> None:
    env = tmp_path / "env"
    result = run("--tool", "uv", "--python", version, str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert f"uv venv {env} --python {version}" in (tmp_path / "calls.txt").read_text()


@pytest.mark.parametrize("version", ["3.13", "3.14"])
def test_pip_builds_the_chosen_python(tmp_path, version) -> None:
    env = tmp_path / "env"
    # The fake python3.X makes no venv, so the later pip step fails; only the call matters.
    run("--tool", "pip", f"--python={version}", str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    assert f"python{version} -m venv {env}" in (tmp_path / "calls.txt").read_text()


def test_the_default_is_still_python_3_12(tmp_path) -> None:
    env = tmp_path / "env"
    result = run("--tool", "uv", str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert f"uv venv {env} --python 3.12" in (tmp_path / "calls.txt").read_text()


def test_conda_with_another_python_uses_conda_python_and_the_lock(tmp_path) -> None:
    env = tmp_path / "env"
    result = run("--tool", "conda", "--python", "3.13", str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    calls = (tmp_path / "calls.txt").read_text()
    assert result.returncode == 0, result.stderr
    assert f"conda create -y -p {env} python=3.13 pip" in calls
    assert f"conda run -p {env} python -m pip install -r {REPO / 'requirements-core.lock'}" in calls
    assert "environment.yml" not in calls  # it pins 3.12


def test_an_existing_env_of_another_python_is_never_touched(tmp_path) -> None:
    env = make_venv(tmp_path / "env", "3.12", tmp_path)
    result = run("--tool", "uv", "--python", "3.13", str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode != 0
    assert f"{env} has Python 3.12, not 3.13; choose another path or --python 3.12" in result.stderr
    assert not (tmp_path / "calls.txt").exists()


def test_a_marked_env_whose_python_cannot_run_is_never_touched(tmp_path) -> None:
    env = tmp_path / "env"
    (env / "bin").mkdir(parents=True)
    (env / "pyvenv.cfg").write_text("home = x\n")
    (env / "bin" / "python").symlink_to(tmp_path / "gone" / "python3.12")  # dangling
    result = run("--tool", "pip", "--python", "3.13", str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode != 0
    assert f"{env} is an environment whose bin/python cannot run; repair or remove it" in result.stderr
    assert not (tmp_path / "calls.txt").exists()


def test_an_existing_env_with_an_unsupported_python_is_refused(tmp_path) -> None:
    env = make_venv(tmp_path / "env", "3.11", tmp_path)
    result = run("--tool", "pip", str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode != 0
    assert f"{env} has Python 3.11; Delibra needs 3.12, 3.13 or 3.14" in result.stderr
    assert not (tmp_path / "calls.txt").exists()


def test_a_users_dot_venv_is_found_kept_and_linked_as_envs(tmp_path) -> None:
    repo = make_repo(tmp_path)
    venv = make_venv(repo / ".venv", "3.13", tmp_path)
    result = run_repo(repo, path=fake_tools(tmp_path), cwd=tmp_path)
    calls = (tmp_path / "calls.txt").read_text()
    assert result.returncode == 0, result.stderr
    assert f"found the environment at {venv}" in result.stdout
    # uv is installed, so the venv is updated with uv; packages are only added, never synced away.
    assert f"uv pip install --python {venv}/bin/python -r {repo / 'requirements-core.lock'}" in calls
    assert "uv venv" not in calls and "uv pip sync" not in calls
    assert (repo / "envs").is_symlink() and os.readlink(repo / "envs") == ".venv"
    assert "Python 3.13" in result.stdout


def test_an_existing_venv_without_uv_is_updated_with_its_own_pip(tmp_path) -> None:
    repo = make_repo(tmp_path)
    venv = make_venv(repo / "venv", "3.14", tmp_path)
    tools = fake_tools(tmp_path)
    (tmp_path / "fakebin" / "uv").unlink()
    result = run_repo(repo, path=tools, cwd=tmp_path)
    calls = (tmp_path / "calls.txt").read_text()
    assert result.returncode == 0, result.stderr
    assert f"envpython {venv}/bin/python -m pip install -r {repo / 'requirements-core.lock'}" in calls
    assert "-m venv" not in calls


def test_envs_is_preferred_over_dot_venv_and_never_relinked(tmp_path) -> None:
    repo = make_repo(tmp_path)
    (repo / "envs" / "conda-meta").mkdir(parents=True)
    fake_python(repo / "envs", "3.12", tmp_path)
    make_venv(repo / ".venv", "3.13", tmp_path)
    result = run_repo(repo, path=fake_tools(tmp_path), cwd=tmp_path)
    calls = (tmp_path / "calls.txt").read_text()
    assert result.returncode == 0, result.stderr
    assert f"conda env update -p {repo / 'envs'} -f {repo / 'environment.yml'}" in calls
    assert not (repo / "envs").is_symlink()


def test_the_active_virtualenv_is_used_and_linked(tmp_path) -> None:
    repo = make_repo(tmp_path)
    active = make_venv(tmp_path / "mine", "3.13", tmp_path)
    result = run_repo(repo, path=fake_tools(tmp_path), cwd=tmp_path, extra={"VIRTUAL_ENV": str(active)})
    assert result.returncode == 0, result.stderr
    assert f"uv pip install --python {active}/bin/python" in (tmp_path / "calls.txt").read_text()
    assert os.readlink(repo / "envs") == str(active)


def test_conda_base_is_never_adopted(tmp_path) -> None:
    repo = make_repo(tmp_path)
    base = tmp_path / "miniconda"
    (base / "conda-meta").mkdir(parents=True)
    fake_python(base, "3.12", tmp_path)
    result = run_repo(repo, path=fake_tools(tmp_path), cwd=tmp_path,
                      extra={"CONDA_PREFIX": str(base), "CONDA_DEFAULT_ENV": "base"})
    calls = (tmp_path / "calls.txt").read_text()
    assert result.returncode != 0  # pip tool: the fake python3.12 makes no venv, so pip cannot run
    assert f"python3.12 -m venv {repo / 'envs'}" in calls
    assert str(base) not in calls


def test_an_explicit_env_path_is_never_linked(tmp_path) -> None:
    repo = make_repo(tmp_path)
    venv = make_venv(tmp_path / "elsewhere", "3.13", tmp_path)
    result = run_repo(repo, "--tool", "uv", str(venv), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert not (repo / "envs").exists() and not (repo / "envs").is_symlink()


def installer_calls(tmp_path: Path) -> list[str]:
    calls = tmp_path / "calls.txt"
    lines = calls.read_text().splitlines() if calls.exists() else []
    return [line for line in lines if "info --base" not in line]


@pytest.mark.parametrize("occupied", ["dangling-link", "plain-folder"])
def test_a_found_env_is_refused_when_envs_is_occupied(tmp_path, occupied) -> None:
    repo = make_repo(tmp_path)
    if occupied == "dangling-link":
        (repo / "envs").symlink_to(tmp_path / "gone")
    else:
        (repo / "envs").mkdir()
    active = make_venv(tmp_path / "mine", "3.13", tmp_path)
    result = run_repo(repo, path=fake_tools(tmp_path), cwd=tmp_path, extra={"VIRTUAL_ENV": str(active)})
    assert result.returncode != 0
    assert f"{repo / 'envs'} exists but is not the environment found at {active}" in result.stderr
    assert installer_calls(tmp_path) == []


def test_conda_base_reached_through_an_envs_link_is_refused(tmp_path) -> None:
    repo = make_repo(tmp_path)
    base = tmp_path / "miniconda"
    (base / "conda-meta").mkdir(parents=True)
    fake_python(base, "3.12", tmp_path)
    (repo / "envs").symlink_to(base)
    result = run_repo(repo, path=fake_tools(tmp_path), cwd=tmp_path, extra={"FAKE_CONDA_BASE": str(base)})
    assert result.returncode != 0
    assert "is conda's base environment; Delibra never installs into it" in result.stderr
    assert installer_calls(tmp_path) == []


def test_conda_base_given_as_env_path_is_refused(tmp_path) -> None:
    base = tmp_path / "miniconda"
    (base / "conda-meta").mkdir(parents=True)
    fake_python(base, "3.12", tmp_path)
    result = subprocess.run(["/bin/bash", str(SCRIPT), "--tool", "conda", str(base)], capture_output=True, text=True,
                            env={"PATH": fake_tools(tmp_path), "HOME": str(tmp_path), "FAKE_CONDA_BASE": str(base)},
                            cwd=tmp_path, timeout=30)
    assert result.returncode != 0
    assert "is conda's base environment" in result.stderr
    assert installer_calls(tmp_path) == []


def test_a_venv_without_pip_gets_pip_from_ensurepip_when_uv_is_missing(tmp_path) -> None:
    venv = make_venv(tmp_path / "env", "3.13", tmp_path)
    (venv / "nopip").write_text("")
    result = run("--tool", "pip", str(venv), path=fake_tools(tmp_path), cwd=tmp_path)
    calls = installer_calls(tmp_path)
    assert result.returncode == 0, result.stderr
    assert calls[:2] == [f"envpython {venv}/bin/python -m ensurepip --upgrade",
                         f"envpython {venv}/bin/python -m pip install -r {REPO / 'requirements-core.lock'}"]


def test_an_existing_conda_313_env_without_pip_gets_pip_first(tmp_path) -> None:
    env = tmp_path / "env"
    (env / "conda-meta").mkdir(parents=True)
    fake_python(env, "3.13", tmp_path)
    (env / "nopip").write_text("")
    result = run("--tool", "conda", str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    calls = installer_calls(tmp_path)
    assert result.returncode == 0, result.stderr
    assert calls == [f"envpython {env}/bin/python -m ensurepip --upgrade",
                     f"conda run -p {env} python -m pip install -r {REPO / 'requirements-core.lock'}"]


def test_an_existing_env_is_told_that_locked_versions_replace_installed_ones(tmp_path) -> None:
    venv = make_venv(tmp_path / "env", "3.13", tmp_path)
    result = run("--tool", "uv", str(venv), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert f"updating {venv} in place with the exact versions in requirements-core.lock" in result.stdout


def test_conda_base_spelled_with_other_capitals_is_refused(tmp_path) -> None:
    # Platform-bound: needs a case-insensitive volume (the macOS default), else it skips.
    base = tmp_path / "Miniconda"
    (base / "conda-meta").mkdir(parents=True)
    fake_python(base, "3.12", tmp_path)
    alias = tmp_path / "MINICONDA"
    if not alias.exists():
        pytest.skip("this temp volume is case-sensitive")
    result = subprocess.run(["/bin/bash", str(SCRIPT), "--tool", "conda", str(alias)], capture_output=True, text=True,
                            env={"PATH": fake_tools(tmp_path), "HOME": str(tmp_path), "FAKE_CONDA_BASE": str(base)},
                            cwd=tmp_path, timeout=30)
    assert result.returncode != 0
    assert "is conda's base environment" in result.stderr
    assert installer_calls(tmp_path) == []


def test_an_uncreatable_envs_link_stops_before_any_install(tmp_path) -> None:
    repo = make_repo(tmp_path)
    active = make_venv(tmp_path / "mine", "3.13", tmp_path)
    repo.chmod(0o555)  # a read-only checkout: envs cannot be created
    try:
        result = run_repo(repo, path=fake_tools(tmp_path), cwd=tmp_path, extra={"VIRTUAL_ENV": str(active)})
    finally:
        repo.chmod(0o755)
    assert result.returncode != 0
    assert "could not create the envs link" in result.stderr
    assert installer_calls(tmp_path) == []


def test_a_failed_install_removes_only_the_link_it_made(tmp_path) -> None:
    repo = make_repo(tmp_path)
    venv = make_venv(repo / ".venv", "3.13", tmp_path)
    tools = fake_tools(tmp_path)
    (tmp_path / "fakebin" / "uv").write_text("#!/bin/sh\nexit 3\n")  # the install fails
    result = run_repo(repo, path=tools, cwd=tmp_path)
    assert result.returncode != 0
    assert not (repo / "envs").exists() and not (repo / "envs").is_symlink()
    assert (venv / "pyvenv.cfg").exists()


def test_a_non_base_env_with_conda_installed_is_updated_in_place(tmp_path) -> None:
    # The conda package ships condabin/, so condabin/ alone never marks a base installation.
    env = tmp_path / "miniconda" / "envs" / "tools"
    (env / "conda-meta").mkdir(parents=True)
    (env / "condabin").mkdir()
    fake_python(env, "3.12", tmp_path)
    result = run("--tool", "conda", str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert f"conda env update -p {env} -f" in (tmp_path / "calls.txt").read_text()


@pytest.mark.parametrize("tool", ["pip", "uv", "conda"])
def test_a_dangling_envs_link_is_refused_with_a_clear_message(tmp_path, tool) -> None:
    # For example a link this script made to a .venv the user later deleted.
    repo = make_repo(tmp_path)
    (repo / "envs").symlink_to(".venv")
    result = run_repo(repo, "--tool", tool, path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode != 0
    assert f"{repo / 'envs'} is a link to a missing environment; remove it or recreate its target" in result.stderr
    assert installer_calls(tmp_path) == []
    assert (repo / "envs").is_symlink()


@pytest.mark.parametrize("spelling", ["plain", "trailing-slash", "two-slashes"])
def test_a_dangling_env_path_is_refused_however_it_is_spelled(tmp_path, spelling) -> None:
    link = tmp_path / "env"
    link.symlink_to(tmp_path / "gone")
    given = {"plain": str(link), "trailing-slash": f"{link}/", "two-slashes": f"{link}//"}[spelling]
    result = run("--tool", "uv", given, path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode != 0
    assert f"{link} is a link to a missing environment; remove it or recreate its target" in result.stderr
    assert installer_calls(tmp_path) == []
    assert not (tmp_path / "gone").exists()


def fake_venv(tmp_path: Path) -> Path:
    env = tmp_path / "env"
    (env / "bin").mkdir(parents=True)
    (env / "pyvenv.cfg").write_text("home = /usr/bin\n")
    python = env / "bin" / "python"
    python.write_text(f'#!/bin/sh\n[ "$1" = "-c" ] && {{ echo 3.12; exit 0; }}\necho "envpython $0 $*" >> "{tmp_path}/calls.txt"\n')
    python.chmod(0o755)
    return env


def test_the_default_installs_the_core_lock_only(tmp_path) -> None:
    env = fake_venv(tmp_path)
    result = run("--tool", "pip", str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls.txt").read_text()
    assert "requirements-core.lock" in calls and "requirements-dev.lock" not in calls
    assert "app.converter_env" not in calls


@pytest.mark.parametrize("pack, dev, converter", [("dev", True, False), ("converter", False, True), ("all", True, True)])
def test_each_pack_option_installs_its_parts(tmp_path, pack, dev, converter) -> None:
    env = fake_venv(tmp_path)
    result = run("--tool", "pip", "--pack", pack, str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls.txt").read_text()
    assert "requirements-core.lock" in calls
    assert ("requirements-dev.lock" in calls) is dev
    assert ("-m app.converter_env install --tool pip" in calls) is converter


def test_a_relative_env_path_still_names_that_env_for_the_converter_step(tmp_path) -> None:
    fake_venv(tmp_path)
    result = run("--tool", "pip", "--pack", "converter", "env", path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert f"envpython {tmp_path}/env/bin/python -m app.converter_env install" in (tmp_path / "calls.txt").read_text()


def test_conda_with_the_dev_pack_also_installs_the_dev_lock(tmp_path) -> None:
    result = run("--tool", "conda", "--pack", "dev", str(tmp_path / "env"), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls.txt").read_text()
    assert "conda env create" in calls and "requirements-dev.lock" in calls


def test_an_unknown_pack_is_refused(tmp_path) -> None:
    result = run("--pack", "gpu", str(tmp_path / "env"))
    assert result.returncode != 0 and "unknown pack 'gpu' (use core, converter, browser, dev or all)" in result.stderr


def test_converter_failure_preserves_the_new_core_link(tmp_path):
    repo = make_repo(tmp_path)
    venv = make_venv(repo / ".venv", "3.12", tmp_path)
    python = venv / "bin/python"
    with python.open("a") as script:
        script.write('[ "$2" != app.converter_env ] || exit 1\n')
    result = run_repo(repo, "--tool", "uv", "--pack=converter", path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode == 1
    assert "the core environment is ready" in result.stderr
    assert "-m app.converter_env install --tool uv" in (tmp_path / "calls.txt").read_text()
    assert (repo / "envs/bin/python").samefile(python)


@pytest.mark.parametrize("source", ["missing", "home", "checkout", "light"])
def test_pre_push_passes_a_home_pack_to_isolated_pytest(tmp_path, source):
    import sys

    from tests.test_converter_env import make_generation, make_repo as pack_repo, sha_of

    repo = pack_repo(tmp_path, lock="pypdf==7.1.0\n")  # no legacy Docling fallback
    git = tmp_path / "git"
    git.write_text("#!/bin/sh\npwd\n")
    git.chmod(0o755)
    home = tmp_path / "custom home"
    pack = home / "envs" / "converter"
    if source == "light":
        import json, hashlib
        from app.converter_formats import snapshot
        (repo / "requirements-converter-pdf.lock").write_text("pypdf==7.1.0\n")
        gen = make_generation(pack, "gen-light", hashlib.sha256(snapshot(repo, ("pdf",))).hexdigest())
        path = gen / "pack.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), formats=["pdf"])))
    elif source != "missing":
        make_generation(pack if source == "home" else repo / "envs-converter", "gen-test", sha_of(repo))
    python = repo / "envs/bin/python"
    python.parent.mkdir(parents=True)
    # Run the real status command against the disposable checkout. Stub the browser and pytest.
    python.write_text("""#!/bin/sh
case "$*" in
  '-m app.converter_env status')
    exec "$TEST_PYTHON" -c 'from pathlib import Path
from app import converter_env as ce
ce.REPO = Path.cwd()
raise SystemExit(ce.main(["status"]))' ;;
  '-m pytest -q') echo "${DELIBRA_CONVERTER_ENV-unset}" > called ;;
esac
""")
    python.chmod(0o755)
    env = dict(os.environ, DELIBRA_HOME=str(home), TEST_PYTHON=sys.executable, PYTHONPATH=str(REPO))
    env["PATH"] = f"{tmp_path}:{env['PATH']}"
    env.pop("DELIBRA_CONVERTER_ENV", None)
    result = subprocess.run(["/bin/sh", str(REPO / "scripts/pre-push")], cwd=repo, env=env,
                            capture_output=True, text=True, timeout=30)
    if source == "light":
        assert result.returncode == 1 and "Full" in result.stderr
        assert not (repo / "called").exists()
    elif source == "missing":
        assert result.returncode == 1 and "--pack all" in result.stderr
        assert not (repo / "called").exists()
    else:
        assert result.returncode == 0, result.stderr
        assert (repo / "called").read_text().strip() == (str(pack) if source == "home" else "unset")

def test_formats_go_only_to_the_converter(tmp_path):
    env = fake_venv(tmp_path)
    result = run("--tool", "pip", "--pack", "converter", "--formats", "pdf,excel",
                 str(env), path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls.txt").read_text().splitlines()
    assert [s for s in calls if "--formats" in s] == [
        f"envpython {env}/bin/python -m app.converter_env install --tool pip --formats pdf,excel"]


@pytest.mark.parametrize("options", [
    ["--formats"], ["--formats="], ["--formats", "pdf,word,pdf"], ["--formats=pdf,pdf"],
    ["--formats", "pdf", "--formats=word"], ["--formats=,excel"], ["--formats=foo"],
    ["--pack=all", "--formats=pdf"], ["--pack=core", "--formats=pdf"]])
def test_invalid_formats_do_nothing(tmp_path, options):
    target = tmp_path / "missing"
    result = run("--tool", "pip", str(target), "--pack", "converter", *options,
                 path=fake_tools(tmp_path), cwd=tmp_path)
    assert result.returncode and not target.exists() and not (tmp_path / "calls.txt").exists()
