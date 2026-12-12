"""scripts/test_matrix.sh with a fake uv: arguments, folders, results (no Python is installed)."""

from __future__ import annotations

from pathlib import Path
import subprocess

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "test_matrix.sh"


def fake_uv(tmp_path: Path) -> Path:
    """uv that records calls; `uv venv … <dir>` copies a fake bin/python into <dir>,
    which records its own call and fails when its venv is the one named in FAIL_VERSION."""

    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.txt"
    python = tmp_path / "fake-python"
    python.write_text(
        "#!/bin/sh\n"
        f'echo "python $0 $* DELIBRA_CONVERTER_ENV=$DELIBRA_CONVERTER_ENV" >> "{calls}"\n'
        '[ "$1" = -m ] || exit 0\ncase "$0" in *"venv-$FAIL_VERSION/"*) exit 1 ;; esac\n'
    )
    python.chmod(0o755)
    uv = bin_dir / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        f'echo "uv $* cache=$UV_CACHE_DIR pythons=$UV_PYTHON_INSTALL_DIR" >> "{calls}"\n'
        'if [ "$1" = venv ]; then\n'
        "  for last; do :; done\n"
        '  mkdir -p "$last/bin"\n'
        f'  cp "{python}" "$last/bin/python"\n'
        "fi\n"
    )
    uv.chmod(0o755)
    return bin_dir


def run(tmp_path: Path, *args: str, path: str | None = None, fail_version: str = "none") -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": path if path is not None else f"{fake_uv(tmp_path)}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "DELIBRA_MATRIX_DIR": str(tmp_path / "matrix"),
        "FAIL_VERSION": fail_version,
    }
    return subprocess.run(["/bin/bash", str(SCRIPT), *args], capture_output=True, text=True,
                          env=env, cwd=tmp_path, timeout=60)


def test_every_supported_python_runs_in_its_own_venv_without_touching_home(tmp_path) -> None:
    result = run(tmp_path)
    calls = (tmp_path / "calls.txt").read_text()
    matrix = tmp_path / "matrix"
    assert result.returncode == 0, result.stderr
    for version in ("3.12", "3.13", "3.14"):
        assert f"uv python install --no-bin {version} cache={matrix}/cache pythons={matrix}/pythons" in calls
        assert f"uv venv --clear --python {version} {matrix}/venv-{version}" in calls
        assert f"uv pip sync --python {matrix}/venv-{version}/bin/python {REPO}/requirements-core.lock {REPO}/requirements-dev.lock" in calls
        prefix = f"{matrix}/converter-{version}."
        conv = next(line.split("DELIBRA_CONVERTER_ENV=")[1] for line in calls.splitlines()
                    if f"-m pytest -q DELIBRA_CONVERTER_ENV={prefix}" in line)
        assert f"uv pip sync --python {conv}/gen-matrix/bin/python {REPO}/requirements-converter.lock" in calls
        assert not Path(conv).exists()
        assert f"python {matrix}/venv-{version}/bin/python -m pytest -q" in calls
        assert f"test_matrix: {version}: PASS" in result.stdout
    assert not (tmp_path / ".local").exists()


def test_a_failing_version_fails_the_run_but_the_others_still_run(tmp_path) -> None:
    result = run(tmp_path, fail_version="3.13")
    assert result.returncode == 1
    assert "test_matrix: 3.13: FAIL (pytest exit 1)" in result.stdout
    assert "test_matrix: 3.12: PASS" in result.stdout and "test_matrix: 3.14: PASS" in result.stdout


def test_chosen_versions_and_pytest_arguments_pass_through(tmp_path) -> None:
    result = run(tmp_path, "3.14", "--", "-x", "-k", "setup_env")
    calls = (tmp_path / "calls.txt").read_text()
    assert result.returncode == 0, result.stderr
    assert "-m pytest -x -k setup_env" in calls
    assert "3.12" not in calls and "3.13" not in calls


def test_an_unsupported_python_is_refused_before_anything_runs(tmp_path) -> None:
    result = run(tmp_path, "3.11")
    assert result.returncode == 2
    assert "unsupported Python '3.11' (use 3.12, 3.13 or 3.14)" in result.stderr
    assert not (tmp_path / "calls.txt").exists()


def test_a_missing_uv_fails_clearly(tmp_path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    result = run(tmp_path, path=f"{empty}:/usr/bin:/bin")
    assert result.returncode == 2
    assert "uv not found" in result.stderr


def test_a_relative_matrix_dir_is_resolved_where_the_script_was_started(tmp_path) -> None:
    caller = tmp_path / "caller"
    caller.mkdir()
    env = {"PATH": f"{fake_uv(tmp_path)}:/usr/bin:/bin", "HOME": str(tmp_path),
           "DELIBRA_MATRIX_DIR": "rel", "FAIL_VERSION": "none"}
    result = subprocess.run(["/bin/bash", str(SCRIPT), "3.12"], capture_output=True, text=True,
                            env=env, cwd=caller, timeout=60)
    assert result.returncode == 0, result.stderr
    assert f"python {caller}/rel/venv-3.12/bin/python -m pytest -q" in (tmp_path / "calls.txt").read_text()

def test_matrix_leaves_existing_converter_alone(tmp_path):
    keep = tmp_path / "matrix" / "converter-3.12" / "keep.txt"
    keep.parent.mkdir(parents=True)
    keep.write_text("keep")
    result = run(tmp_path, "3.12")
    assert result.returncode == 0, result.stderr
    assert keep.read_text() == "keep"
