#!/usr/bin/env bash
# Run the Python test suite on every supported Python (3.12, 3.13, 3.14) with uv.
#
# Usage: scripts/test_matrix.sh [VERSION ...] [-- PYTEST_ARGS ...]
#   VERSION      3.12, 3.13 or 3.14 (default: all three)
#   PYTEST_ARGS  passed to pytest (default: -q)
# Everything goes under DELIBRA_MATRIX_DIR (default: tmp/python-matrix in this
# repository, git-ignored): uv's cache, the uv-managed Pythons and one venv per
# version. --no-bin keeps uv from linking python3.X into ~/.local/bin.
# Run it whenever requirements.lock changes.
set -euo pipefail

script="${BASH_SOURCE[0]}"
case "$script" in
    */*) script_dir="${script%/*}" ;;
    *) script_dir="." ;;
esac
repo="$(cd "$script_dir/.." && pwd)"

fail() {
    printf 'test_matrix: %s\n' "$1" >&2
    exit 2
}

versions=()
pytest_args=()
while [ "$#" -gt 0 ]; do
    case "$1" in
        --)
            shift
            pytest_args=("$@")
            break
            ;;
        -h|--help)
            printf 'Usage: scripts/test_matrix.sh [VERSION ...] [-- PYTEST_ARGS ...]\n'
            exit 0
            ;;
        3.12|3.13|3.14)
            versions+=("$1")
            shift
            ;;
        *)
            fail "unsupported Python '$1' (use 3.12, 3.13 or 3.14)"
            ;;
    esac
done
[ "${#versions[@]}" -gt 0 ] || versions=(3.12 3.13 3.14)
[ "${#pytest_args[@]}" -gt 0 ] || pytest_args=(-q)

command -v uv > /dev/null 2>&1 || fail "uv not found; install it or put it on PATH"
matrix="${DELIBRA_MATRIX_DIR:-$repo/tmp/python-matrix}"
mkdir -p "$matrix"
matrix="$(cd "$matrix" && pwd)"  # absolute: pytest runs from the repository
export UV_CACHE_DIR="$matrix/cache" UV_PYTHON_INSTALL_DIR="$matrix/pythons"

status=0
results=()
for version in "${versions[@]}"; do
    venv="$matrix/venv-$version"
    uv python install --no-bin "$version"
    uv venv --clear --python "$version" "$venv"
    uv pip sync --python "$venv/bin/python" "$repo/requirements.lock"
    if (cd "$repo" && "$venv/bin/python" -m pytest "${pytest_args[@]}"); then
        results+=("$version: PASS")
    else
        code=$?
        results+=("$version: FAIL (pytest exit $code)")
        status=1
    fi
done
for line in "${results[@]}"; do
    printf 'test_matrix: %s\n' "$line"
done
exit "$status"
