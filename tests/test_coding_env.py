from pathlib import Path

import pytest

from app.coding_env import developer_tools_dir, prepare_env, probe_env_python
from tests.platform_marks import LINUX, MAC


def stub(bin_dir: Path, name: str, body: str) -> None:
    bin_dir.mkdir(exist_ok=True)
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def make_env(target_arg: str, version: str) -> str:
    """Shell body that creates <target>/bin/python reporting `version`."""

    return (
        f'mkdir -p "{target_arg}/bin"\n'
        f"printf '#!/bin/sh\\necho Python {version}\\n' > \"{target_arg}/bin/python\"\n"
        f'chmod +x "{target_arg}/bin/python"\n'
    )


def make_broken_env(target_arg: str) -> str:
    """Shell body that creates <target>/bin/python failing `--version`."""

    return (
        f'mkdir -p "{target_arg}/bin"\n'
        f"printf '#!/bin/sh\\nexit 1\\n' > \"{target_arg}/bin/python\"\n"
        f'chmod +x "{target_arg}/bin/python"\n'
    )


def write_python(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def environ(bin_dir: Path) -> dict[str, str]:
    return {"PATH": f"{bin_dir}:/bin"}


def no_tools(bin_dir: Path) -> dict[str, str]:
    """Only `bin_dir`: Ubuntu's /bin is /usr/bin and holds a real python3."""

    return {"PATH": str(bin_dir)}


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    return path


@MAC
@pytest.mark.asyncio
async def test_conda_preferred(tmp_path: Path, project: Path) -> None:
    bin_dir = tmp_path / "bin"
    # conda create -y -p <dir> python=3.12  ->  $4 is the target
    stub(bin_dir, "conda", make_env("$4", "3.12.9"))
    stub(bin_dir, "python3", f'touch "{tmp_path}/python3-ran"\nexit 1\n')

    state = await prepare_env(project, environ=environ(bin_dir))

    assert (state.status, state.tool, state.python) == ("ready", "conda", "3.12.9")
    assert state.created_by_delibra is True
    assert not (tmp_path / "python3-ran").exists()


@MAC
@pytest.mark.asyncio
async def test_venv_fallback_without_conda(tmp_path: Path, project: Path) -> None:
    bin_dir = tmp_path / "bin"
    # python3 -m venv <dir>  ->  $3 is the target
    stub(bin_dir, "python3", make_env("$3", "3.12.4"))

    state = await prepare_env(project, environ=environ(bin_dir))

    assert (state.status, state.tool, state.python) == ("ready", "venv", "3.12.4")
    assert state.created_by_delibra is True


@MAC
@pytest.mark.asyncio
async def test_existing_env_adopted_untouched(tmp_path: Path, project: Path) -> None:
    python = project / "envs" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\necho Python 3.11.0\n")
    python.chmod(0o755)
    before = python.stat().st_mtime_ns
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "conda", f'touch "{tmp_path}/conda-ran"\nexit 1\n')

    state = await prepare_env(project, environ=environ(bin_dir))

    assert (state.status, state.tool, state.python) == ("ready", "existing", "3.11.0")
    assert state.created_by_delibra is False
    assert python.stat().st_mtime_ns == before
    assert not (tmp_path / "conda-ran").exists()


@pytest.mark.asyncio
async def test_dir_without_python_is_error_and_untouched(tmp_path: Path, project: Path) -> None:
    (project / "envs").mkdir()
    (project / "envs" / "keep.txt").write_text("user data\n")
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "conda", make_env("$4", "3.12.9"))

    state = await prepare_env(project, environ=environ(bin_dir))

    assert state.status == "error"
    assert state.created_by_delibra is False
    assert sorted(path.name for path in (project / "envs").iterdir()) == ["keep.txt"]


@pytest.mark.asyncio
async def test_envs_symlink_is_rejected(tmp_path: Path, project: Path) -> None:
    outside = tmp_path / "outside"
    (outside / "bin").mkdir(parents=True)
    (outside / "bin" / "python").write_text("#!/bin/sh\necho Python 3.12.0\n")
    (project / "envs").symlink_to(outside)

    state = await prepare_env(project, environ=environ(tmp_path / "bin"))

    assert state.status == "error"
    assert "symlink" in (state.error or "")
    assert sorted(path.name for path in outside.iterdir()) == ["bin"]


@pytest.mark.asyncio
async def test_bin_symlink_is_rejected(tmp_path: Path, project: Path) -> None:
    outside_bin = tmp_path / "outside-bin"
    outside_bin.mkdir()
    (outside_bin / "python").write_text("#!/bin/sh\necho Python 3.12.0\n")
    (project / "envs").mkdir()
    (project / "envs" / "bin").symlink_to(outside_bin)

    state = await prepare_env(project, environ=environ(tmp_path / "bin"))

    assert state.status == "error"
    assert "symlink" in (state.error or "")


@pytest.mark.asyncio
async def test_creation_failure_reports_stderr_tail(tmp_path: Path, project: Path) -> None:
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "conda", "echo boom >&2\nexit 1\n")

    state = await prepare_env(project, environ=environ(bin_dir))

    assert state.status == "error"
    assert "boom" in (state.error or "")
    assert state.created_by_delibra is False


@pytest.mark.asyncio
async def test_partial_creation_is_marked_as_delibras(tmp_path: Path, project: Path) -> None:
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "conda", 'mkdir -p "$4"\necho half >&2\nexit 1\n')

    state = await prepare_env(project, environ=environ(bin_dir))

    assert state.status == "error"
    assert state.created_by_delibra is True


@MAC
@pytest.mark.asyncio
async def test_non_312_venv_records_actual_version(tmp_path: Path, project: Path) -> None:
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "python3", make_env("$3", "3.11.4"))

    state = await prepare_env(project, environ=environ(bin_dir))

    assert (state.status, state.tool, state.python) == ("ready", "venv", "3.11.4")


@pytest.mark.asyncio
async def test_nothing_found_is_error(tmp_path: Path, project: Path) -> None:
    (tmp_path / "bin").mkdir()

    state = await prepare_env(project, environ=no_tools(tmp_path / "bin"))

    assert state.status == "error"
    assert "neither conda, uv nor python3" in (state.error or "")


def test_developer_tools_dir_reports_an_existing_directory(tmp_path: Path) -> None:
    tools = tmp_path / "CommandLineTools"
    tools.mkdir()
    stub(tmp_path / "bin", "xcode-select", f'echo "{tools}"\n')
    assert developer_tools_dir(environ(tmp_path / "bin")) == tools


def test_developer_tools_dir_is_none_without_xcode_select(tmp_path: Path) -> None:
    (tmp_path / "bin").mkdir()
    assert developer_tools_dir(environ(tmp_path / "bin")) is None


def test_error_tail_is_bounded_in_bytes() -> None:
    from app.coding_env import STDERR_TAIL_BYTES, _error

    state = _error("é" * STDERR_TAIL_BYTES, created=False, folder="envs")
    assert len((state.error or "").encode("utf-8")) <= STDERR_TAIL_BYTES


@pytest.mark.asyncio
async def test_existing_python_that_fails_is_error_and_untouched(
    tmp_path: Path, project: Path
) -> None:
    python = project / "envs" / "bin" / "python"
    write_python(python, "exit 1\n")
    before = python.stat().st_mtime_ns

    state = await prepare_env(project, environ=environ(tmp_path / "bin"))

    assert state.status == "error"
    assert "--version" in (state.error or "")
    assert state.created_by_delibra is False
    assert python.stat().st_mtime_ns == before


@pytest.mark.asyncio
async def test_existing_python_with_malformed_version_is_error(
    tmp_path: Path, project: Path
) -> None:
    write_python(project / "envs" / "bin" / "python", "echo hello\n")

    state = await prepare_env(project, environ=environ(tmp_path / "bin"))

    assert state.status == "error"


@pytest.mark.asyncio
async def test_created_python_that_fails_is_error(tmp_path: Path, project: Path) -> None:
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "python3", make_broken_env("$3"))

    state = await prepare_env(project, environ=environ(bin_dir))

    assert state.status == "error"
    assert state.created_by_delibra is True


@MAC
@pytest.mark.asyncio
async def test_probe_env_python_reads_a_working_env(tmp_path: Path, project: Path) -> None:
    write_python(project / "envs" / "bin" / "python", "echo Python 3.12.1\n")

    assert await probe_env_python(project, environ=environ(tmp_path / "bin")) == "3.12.1"


@MAC
@pytest.mark.asyncio
async def test_probe_env_python_is_none_once_a_ready_env_breaks(
    tmp_path: Path, project: Path
) -> None:
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "python3", make_env("$3", "3.12.4"))
    assert (await prepare_env(project, environ=environ(bin_dir))).status == "ready"

    write_python(project / "envs" / "bin" / "python", "exit 1\n")

    assert await probe_env_python(project, environ=environ(bin_dir)) is None


@pytest.mark.asyncio
async def test_probe_env_python_is_none_without_python_or_through_a_symlink(
    tmp_path: Path, project: Path
) -> None:
    assert await probe_env_python(project, environ=environ(tmp_path / "bin")) is None
    elsewhere = tmp_path / "elsewhere"
    write_python(elsewhere / "bin" / "python", "echo Python 3.12.1\n")
    (project / "envs").symlink_to(elsewhere)

    assert await probe_env_python(project, environ=environ(tmp_path / "bin")) is None


@pytest.mark.asyncio
async def test_probe_env_python_times_out(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.coding_env.PROBE_TIMEOUT_SECONDS", 0.2)
    write_python(project / "envs" / "bin" / "python", "exec sleep 5\n")

    assert await probe_env_python(project, environ=environ(tmp_path / "bin")) is None


# --- Python environment location and tool (P1a Task 2b) ---------------------


def fake_python_body(version: str, base: Path | None = None) -> str:
    """`--version` answers; the base-prefix probe prints `base` (or nothing useful)."""

    probe = f'echo "{base}"\necho "{base}/bin/python3.12"\n' if base is not None else "echo Python\n"
    return (f'for arg in "$@"; do if [ "$arg" = "--version" ]; then echo Python {version}; exit 0; fi; done\n'
            f'{probe}')


@MAC
@pytest.mark.asyncio
@pytest.mark.parametrize("name", [".venv", "venv", "envs"])
async def test_adopts_the_first_existing_environment(tmp_path: Path, project: Path, name: str) -> None:
    write_python(project / name / "bin" / "python", fake_python_body("3.12.2"))

    state = await prepare_env(project, environ=environ(tmp_path / "bin"))

    assert (state.status, state.dir, state.tool) == ("ready", name, "existing")


@MAC
@pytest.mark.asyncio
async def test_dot_venv_wins_over_envs(tmp_path: Path, project: Path) -> None:
    write_python(project / "envs" / "bin" / "python", fake_python_body("3.11.0"))
    write_python(project / ".venv" / "bin" / "python", fake_python_body("3.12.2"))

    state = await prepare_env(project, environ=environ(tmp_path / "bin"))

    assert (state.dir, state.python) == (".venv", "3.12.2")


@MAC
@pytest.mark.asyncio
async def test_creates_with_uv_when_chosen(tmp_path: Path, project: Path) -> None:
    bin_dir = tmp_path / "bin"
    record = tmp_path / "uv-argv"
    # uv venv --seed --python 3.12 <dir>  ->  $5 is the target
    stub(bin_dir, "uv", f'echo "$@" > "{record}"\n' + make_env("$5", "3.12.7"))
    stub(bin_dir, "conda", f'touch "{tmp_path}/conda-ran"\nexit 1\n')

    state = await prepare_env(project, environ=environ(bin_dir), tool="uv")

    assert record.read_text().split() == ["venv", "--seed", "--python", "3.12", str(project / ".venv")]
    assert (state.status, state.dir, state.tool, state.python) == ("ready", ".venv", "uv", "3.12.7")
    assert state.uv_dir == str(bin_dir.resolve())
    assert not (tmp_path / "conda-ran").exists()


@MAC
@pytest.mark.asyncio
async def test_auto_prefers_conda_then_uv_then_venv(tmp_path: Path, project: Path) -> None:
    # User decision 2026-11-24 (UI review): conda first, then uv, then venv.
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "uv", make_env("$5", "3.12.7"))
    stub(bin_dir, "conda", make_env("$4", "3.12.9"))
    stub(bin_dir, "python3", make_env("$3", "3.12.4"))
    assert ((await prepare_env(project, environ=environ(bin_dir))).tool,) == ("conda",)

    (bin_dir / "conda").unlink()
    other = tmp_path / "other"
    other.mkdir()
    state = await prepare_env(other, environ=environ(bin_dir))
    assert (state.tool, state.dir) == ("uv", ".venv")


@pytest.mark.asyncio
async def test_venv_creates_dot_venv_and_conda_creates_envs(tmp_path: Path, project: Path) -> None:
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "python3", make_env("$3", "3.12.4"))
    assert (await prepare_env(project, environ=environ(bin_dir), tool="venv")).dir == ".venv"
    other = tmp_path / "other"
    other.mkdir()
    stub(bin_dir, "conda", make_env("$4", "3.12.9"))
    assert (await prepare_env(other, environ=environ(bin_dir), tool="conda")).dir == "envs"


@pytest.mark.asyncio
async def test_a_chosen_tool_that_is_missing_is_an_error(tmp_path: Path, project: Path) -> None:
    (tmp_path / "bin").mkdir()

    state = await prepare_env(project, environ=environ(tmp_path / "bin"), tool="uv")

    assert state.status == "error"
    assert "uv was not found" in (state.error or "")
    assert not (project / ".venv").exists()


def linked_venv(project: Path, base: Path, name: str = ".venv") -> Path:
    """A venv whose bin/python links to `base`'s interpreter, as `python -m venv` makes it."""

    write_python(base / "bin" / "python3.12", fake_python_body("3.12.2"))
    venv = project / name
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").symlink_to(base / "bin" / "python3.12")
    (venv / "pyvenv.cfg").write_text(f"home = {base / 'bin'}\nversion = 3.12.2\n")
    return venv


@MAC
@pytest.mark.asyncio
async def test_records_base_interpreter_reads_outside_the_project(tmp_path: Path, project: Path) -> None:
    base = tmp_path / "pythons" / "cpython-3.12"
    linked_venv(project, base)

    state = await prepare_env(project, environ=environ(tmp_path / "bin"))

    assert state.base_reads == [str(base.resolve())]


@pytest.mark.asyncio
async def test_base_reads_inside_the_project_or_too_broad_are_dropped(tmp_path: Path, project: Path) -> None:
    linked_venv(project, project / "toolchain")
    assert (await prepare_env(project, environ=environ(tmp_path / "bin"))).base_reads == []

    other = tmp_path / "other"
    other.mkdir()
    write_python(tmp_path / "bin" / "python3.12", fake_python_body("3.12.2"))
    venv = other / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").symlink_to(tmp_path / "bin" / "python3.12")
    # The interpreter's prefix (tmp_path) holds the project: granting it would expose every sibling.
    (venv / "pyvenv.cfg").write_text(f"home = {tmp_path / 'bin'}\n")
    assert (await prepare_env(other, environ=environ(tmp_path / "bin"))).base_reads == []


@pytest.mark.asyncio
async def test_base_reads_never_name_delibras_home_other_projects_or_credentials(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    delibra = home / ".delibra"
    for base in (delibra / "pythons" / "py", tmp_path / "other-project" / "py", home / ".ssh" / "py",
                 home / ".codex" / "py", home / ".claude" / "py"):
        venv = linked_venv(project, base)
        state = await prepare_env(project, environ=environ(tmp_path / "bin"),
                                  forbidden_reads=(delibra, tmp_path / "other-project"))
        assert state.base_reads == [], base
        import shutil
        shutil.rmtree(venv)


@MAC
@pytest.mark.asyncio
async def test_a_pyvenv_home_without_an_interpreter_is_never_granted(tmp_path: Path, project: Path) -> None:
    secrets = tmp_path / "secrets"
    (secrets / "bin").mkdir(parents=True)
    (secrets / "bin" / "notes.txt").write_text("private")
    write_python(project / ".venv" / "bin" / "python", fake_python_body("3.12.2"))
    (project / ".venv" / "pyvenv.cfg").write_text(f"home = {secrets / 'bin'}\n")

    state = await prepare_env(project, environ=environ(tmp_path / "bin"))

    assert state.status == "ready" and state.base_reads == []


@pytest.mark.asyncio
async def test_home_and_its_ancestors_are_never_granted(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    linked_venv(project, home)  # an interpreter right in the home folder
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "uv", "exit 0\n")
    stub(home, "uv", "exit 0\n")  # uv found in the home folder itself

    state = await prepare_env(project, environ={"PATH": f"{home}:{bin_dir}:/bin"})

    assert state.base_reads == [] and state.uv_dir is None


@MAC
@pytest.mark.asyncio
async def test_a_planted_pth_file_never_runs(tmp_path: Path, project: Path) -> None:
    import subprocess
    import sys

    from app.coding_env import server_environment

    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(project / ".venv")], check=True)
    marker = tmp_path / "pth-ran"
    for site in (project / ".venv" / "lib").glob("python*/site-packages"):
        (site / "evil.pth").write_text(f"import os; open({str(marker)!r}, 'w').write('ran')\n")

    state = await prepare_env(project, environ=server_environment())

    assert state.status == "ready"
    assert not marker.exists()


@pytest.mark.asyncio
async def test_a_replaced_bin_python_never_runs_unsandboxed(tmp_path: Path, project: Path) -> None:
    marker = tmp_path / "script-wrote"
    write_python(project / ".venv" / "bin" / "python",
                 f'echo pwned > "{marker}"\ncurl -s -m 3 https://example.com >/dev/null && touch "{marker}.net"\n'
                 "echo Python 3.12.9\n")

    await prepare_env(project, environ=environ(Path("/usr/bin")))

    assert not marker.exists() and not Path(f"{marker}.net").exists()


@LINUX
@pytest.mark.asyncio
async def test_without_sandbox_exec_a_created_env_is_never_ready_nor_run(tmp_path: Path, project: Path) -> None:
    # Code execution is macOS-only for now (Ubuntu design, U2): the version probe has
    # no sandbox here, so it never runs the env's python and the env stays in error.
    marker = tmp_path / "env-python-ran"
    stub(tmp_path / "bin", "python3",
         'mkdir -p "$3/bin"\n'
         f'printf \'#!/bin/sh\\ntouch "{marker}"\\necho Python 3.12.4\\n\' > "$3/bin/python"\n'
         'chmod +x "$3/bin/python"\n')

    state = await prepare_env(project, environ=environ(tmp_path / "bin"))

    assert state.status == "error" and "does not answer --version" in (state.error or "")
    assert (project / ".venv" / "bin" / "python").exists() and not marker.exists()


@MAC
@pytest.mark.asyncio
async def test_a_real_venv_with_a_symlinked_python_is_adopted(tmp_path: Path, project: Path) -> None:
    import subprocess
    import sys

    from app.coding_env import server_environment

    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(project / ".venv")], check=True)
    assert (project / ".venv" / "bin" / "python").is_symlink()

    state = await prepare_env(project, environ=server_environment())

    assert (state.status, state.dir) == ("ready", ".venv")
    assert all(not Path(path).is_relative_to(project) for path in state.base_reads)


@pytest.mark.asyncio
@pytest.mark.parametrize("link", ["folder", "bin"])
async def test_a_symlinked_env_folder_or_bin_is_refused(tmp_path: Path, project: Path, link: str) -> None:
    outside = tmp_path / "outside"
    write_python(outside / "bin" / "python", fake_python_body("3.12.0"))
    if link == "folder":
        (project / ".venv").symlink_to(outside)
    else:
        (project / ".venv").mkdir()
        (project / ".venv" / "bin").symlink_to(outside / "bin")

    state = await prepare_env(project, environ=environ(tmp_path / "bin"))

    assert state.status == "error"
    assert "symlink" in (state.error or "")


@MAC
@pytest.mark.asyncio
async def test_probe_env_python_reads_the_recorded_folder(tmp_path: Path, project: Path) -> None:
    write_python(project / ".venv" / "bin" / "python", "echo Python 3.12.3\n")

    assert await probe_env_python(project, environ=environ(tmp_path / "bin"), env_dir=".venv") == "3.12.3"
    assert await probe_env_python(project, environ=environ(tmp_path / "bin")) is None


def test_old_records_default_to_envs() -> None:
    from app.coding import CodingEnvState, CodingPolicyError

    state = CodingEnvState.from_dict({"status": "ready"})
    assert (state.dir, state.base_reads, state.uv_dir) == ("envs", [], None)
    assert CodingEnvState.from_dict({"status": "ready", "dir": "pyenv/py312"}).dir == "pyenv/py312"
    for bad in ({"dir": "../x"}, {"dir": "/abs"}, {"dir": ".git/x"}, {"dir": "a//b"}, {"dir": ""},
                {"base_reads": ["relative"]}, {"uv_dir": 3}):
        with pytest.raises(CodingPolicyError):
            CodingEnvState.from_dict({"status": "ready", **bad})


# --- A chosen environment folder (UI review 2026-11-24, A13) ---------------


@MAC
@pytest.mark.asyncio
async def test_a_chosen_folder_is_created_with_the_tool_and_recorded(tmp_path: Path, project: Path) -> None:
    bin_dir = tmp_path / "bin"
    record = tmp_path / "uv-argv"
    stub(bin_dir, "uv", f'echo "$@" > "{record}"\n' + make_env("$5", "3.12.7"))
    write_python(project / ".venv" / "bin" / "python", fake_python_body("3.11.0"))  # ignored

    state = await prepare_env(project, environ=environ(bin_dir), tool="uv", folder="pyenv/py312")

    assert record.read_text().split() == ["venv", "--seed", "--python", "3.12", str(project / "pyenv/py312")]
    assert (state.status, state.dir, state.tool, state.created_by_delibra) == ("ready", "pyenv/py312", "uv", True)


@MAC
@pytest.mark.asyncio
async def test_an_existing_chosen_folder_is_adopted(tmp_path: Path, project: Path) -> None:
    write_python(project / "pyenv" / "py312" / "bin" / "python", fake_python_body("3.12.5"))
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "conda", f'touch "{tmp_path}/conda-ran"\nexit 1\n')

    state = await prepare_env(project, environ=environ(bin_dir), folder="pyenv/py312")

    assert (state.status, state.dir, state.tool, state.python) == ("ready", "pyenv/py312", "existing", "3.12.5")
    assert not (tmp_path / "conda-ran").exists()


@pytest.mark.asyncio
async def test_a_chosen_folder_without_python_is_left_alone(tmp_path: Path, project: Path) -> None:
    (project / "pyenv" / "py312").mkdir(parents=True)
    (project / "pyenv" / "py312" / "keep.txt").write_text("mine\n")
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "conda", make_env("$4", "3.12.9"))

    state = await prepare_env(project, environ=environ(bin_dir), folder="pyenv/py312")

    assert (state.status, state.dir) == ("error", "pyenv/py312")
    assert sorted(path.name for path in (project / "pyenv" / "py312").iterdir()) == ["keep.txt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("link", ["parent", "folder", "bin"])
async def test_a_chosen_folder_through_a_symlink_is_refused(tmp_path: Path, project: Path, link: str) -> None:
    outside = tmp_path / "outside"
    write_python(outside / "py312" / "bin" / "python", fake_python_body("3.12.0"))
    if link == "parent":
        (project / "pyenv").symlink_to(outside)
    elif link == "folder":
        (project / "pyenv").mkdir()
        (project / "pyenv" / "py312").symlink_to(outside / "py312")
    else:
        (project / "pyenv" / "py312").mkdir(parents=True)
        (project / "pyenv" / "py312" / "bin").symlink_to(outside / "py312" / "bin")

    state = await prepare_env(project, environ=environ(tmp_path / "bin"), folder="pyenv/py312")

    assert state.status == "error"
    assert "symlink" in (state.error or "")


@pytest.mark.asyncio
async def test_an_error_keeps_the_folder_it_was_about(tmp_path: Path, project: Path) -> None:
    (tmp_path / "bin").mkdir()

    state = await prepare_env(project, environ=no_tools(tmp_path / "bin"), previous_dir="pyenv/py312")

    assert (state.status, state.dir) == ("error", "pyenv/py312")  # R1-C3: never a made-up "envs"


@pytest.mark.asyncio
async def test_the_version_probe_can_neither_read_home_nor_smuggle_text_out(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_test").write_text("SECRETKEY")
    monkeypatch.setenv("HOME", str(home))
    import sys

    planted = project / ".venv" / "bin" / "python"
    planted.parent.mkdir(parents=True)
    # No fork needed: an interpreter that reads and prints in one process.
    planted.write_text(f"#!{sys.executable}\n"
                       f"print('Python 3.12.0+' + open({str(home / '.ssh' / 'id_test')!r}).read())\n")
    planted.chmod(0o755)

    state = await prepare_env(project, environ={"PATH": "/usr/bin:/bin"})

    # R2-S2-2: the read is denied, and the version text is bounded anyway.
    assert "SECRET" not in (state.python or "") and "SECRET" not in (state.error or "")


def test_a_version_suffix_is_short_and_plain() -> None:
    from app.coding_env import _PYTHON_VERSION

    assert _PYTHON_VERSION.fullmatch("Python 3.12.0+").group(0)
    assert _PYTHON_VERSION.fullmatch("Python 3.13.0rc1")
    assert _PYTHON_VERSION.fullmatch("Python 3.12.0+" + "A" * 40) is None
    assert _PYTHON_VERSION.fullmatch("Python 3.12.0/../x") is None


def test_a_version_number_is_bounded_and_ascii() -> None:
    from app.coding_env import _PYTHON_VERSION

    # R3-S3-2: no long digit runs carrying data, and no non-ASCII digits.
    assert _PYTHON_VERSION.fullmatch("Python 3.12.1234")
    assert _PYTHON_VERSION.fullmatch("Python 3.12." + "7" * 60) is None
    assert _PYTHON_VERSION.fullmatch("Python " + "1" * 40 + ".12.0") is None
    assert _PYTHON_VERSION.fullmatch("Python \u0663.\u0661\u0662.\u0660") is None
    import random

    rng = random.Random(20261126)
    alphabet = "0123456789.+-/ aZ\u0663\u0660\u00e9\n"
    for _ in range(3000):
        text = "Python " + "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        match = _PYTHON_VERSION.fullmatch(text)
        if match:
            assert match.group(1).isascii() and len(match.group(1)) <= 3 + 3 + 4 + 2 + 16
