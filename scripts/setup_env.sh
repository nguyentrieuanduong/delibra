#!/usr/bin/env bash
# Build or update Delibra's Python environment from the selected pack locks.
#
# Usage: scripts/setup_env.sh [--tool conda|pip|uv] [--python 3.12|3.13|3.14] [--pack core|converter|browser|dev|all] [--formats pdf,word,excel,pptx] [ENV_PATH]
#   --pack    core (default), dev (core + test tools), converter (core + converter in a separate environment),
#             browser (core + the hidden browser in $DELIBRA_HOME/envs/browser; macOS), all (core + converter + dev).
#   --tool    conda, pip or uv. Default: the found environment's kind (conda; for a
#             venv, uv when installed, else pip); for a new environment, pip.
#   --python  3.12, 3.13 or 3.14. Default: the found environment's version; else 3.12.
#   ENV_PATH  Default: the first environment found among this repository's envs/,
#             .venv/ and venv/, then the active one ($VIRTUAL_ENV, or $CONDA_PREFIX
#             unless it is conda's base); else a new envs/.
# An existing environment is updated in place: nothing is removed, its Python
# version and kind never change, but the packages pinned by the selected locks are set
# to exactly the locked versions (an installed newer version is replaced).
# The base environment of the conda on PATH is never used (another installation's
# base is not detected). When a found environment is not envs/, envs becomes a
# link to it (refused if envs already exists), so the documented envs/bin/python
# commands work.
set -euo pipefail

tool=""
pack="core"
formats=""
formats_seen=0
python=""
env_path=""
script="${BASH_SOURCE[0]}"
case "$script" in
    */*) script_dir="${script%/*}" ;;
    *) script_dir="." ;;
esac
repo="$(cd "$script_dir/.." && pwd)"
usage='Usage: scripts/setup_env.sh [--tool conda|pip|uv] [--python 3.12|3.13|3.14] [--pack core|converter|browser|dev|all] [--formats pdf,word,excel,pptx] [ENV_PATH]'

fail() {
    printf 'setup_env: %s\n' "$1" >&2
    exit 1
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --tool)
            [ "$#" -ge 2 ] || fail "--tool needs a value (conda, pip or uv)"
            tool="$2"
            shift 2
            ;;
        --tool=*)
            tool="${1#--tool=}"
            shift
            ;;
        --formats|--formats=*)
            [ "$formats_seen" = 0 ] || fail "pass --formats only once"
            formats_seen=1
            if [ "$1" = --formats ]; then
                [ "$#" -ge 2 ] || fail "--formats needs a value"
                formats="$2"
                shift 2
            else
                formats="${1#--formats=}"
                shift
            fi
            ;;
        --pack)
            [ "$#" -ge 2 ] || fail "--pack needs a value (core, converter, browser, dev or all)"
            pack="$2"
            shift 2
            ;;
        --pack=*)
            pack="${1#--pack=}"
            shift
            ;;
        --python)
            [ "$#" -ge 2 ] || fail "--python needs a value (3.12, 3.13 or 3.14)"
            python="$2"
            shift 2
            ;;
        --python=*)
            python="${1#--python=}"
            shift
            ;;
        -h|--help)
            printf '%s\n' "$usage"
            exit 0
            ;;
        -*)
            fail "unknown option '$1'"
            ;;
        *)
            env_path="$1"
            shift
            ;;
    esac
done

if [ "$formats_seen" = 1 ]; then
    [ "$pack" = converter ] || fail "--formats requires --pack converter"
    [[ "$formats" =~ ^(pdf|word|excel|pptx)(,(pdf|word|excel|pptx))*$ ]] || fail "invalid formats"
    for key in pdf word excel pptx; do
        case ",$formats," in *",$key,$key,"*|*",$key,"*",$key,"*) fail "duplicate format" ;; esac
    done
fi
case "$pack" in
    core|converter|browser|dev|all) ;;
    *) fail "unknown pack '$pack' (use core, converter, browser, dev or all)" ;;
esac

case "$tool" in
    ""|conda|pip|uv) ;;
    *) fail "unknown tool '$tool' (use conda, pip or uv)" ;;
esac
case "$python" in
    ""|3.12|3.13|3.14) ;;
    *) fail "unsupported Python '$python' (use 3.12, 3.13 or 3.14)" ;;
esac

# Without trailing slashes: `[ -L envs/ ]` follows the link, so a dangling one would pass.
while [ "${env_path%/}" != "$env_path" ] && [ "$env_path" != "/" ]; do
    env_path="${env_path%/}"
done

need() {
    command -v "$1" > /dev/null 2>&1 || fail "$1 not found; install it or choose another --tool"
}

# conda, venv, or nothing for a folder that is no environment.
kind_of() {
    if [ -d "$1/conda-meta" ]; then
        printf 'conda'
    elif [ -f "$1/pyvenv.cfg" ]; then
        printf 'venv'
    fi
}

found=""
if [ -z "$env_path" ]; then
    for candidate in "$repo/envs" "$repo/.venv" "$repo/venv"; do
        if [ -n "$(kind_of "$candidate")" ]; then
            found="$candidate"
            break
        fi
    done
    if [ -z "$found" ] && [ -n "${VIRTUAL_ENV:-}" ] && [ -n "$(kind_of "$VIRTUAL_ENV")" ]; then
        found="$VIRTUAL_ENV"
    fi
    if [ -z "$found" ] && [ -n "${CONDA_PREFIX:-}" ] && [ "${CONDA_DEFAULT_ENV:-}" != "base" ] \
        && [ -n "$(kind_of "$CONDA_PREFIX")" ]; then
        found="$CONDA_PREFIX"
    fi
    env_path="${found:-$repo/envs}"
    [ -z "$found" ] || printf 'setup_env: found the environment at %s\n' "$found"
fi
kind="$(kind_of "$env_path")"
# A link whose target is gone (say, to a .venv since deleted): no tool may build through it.
if [ -L "$env_path" ] && [ ! -e "$env_path" ]; then
    fail "$env_path is a link to a missing environment; remove it or recreate its target"
fi

if [ -z "$tool" ]; then
    case "$kind" in
        conda) tool="conda" ;;
        venv) if command -v uv > /dev/null 2>&1; then tool="uv"; else tool="pip"; fi ;;
        *) tool="pip" ;;
    esac
fi

# A missing or empty path is fine; otherwise it must be this tool's kind of env.
check_kind() {
    local marker="$1" want="$2"
    [ -e "$env_path" ] || return 0
    [ -d "$env_path" ] || fail "$env_path is not a $want environment"
    [ -e "$env_path/$marker" ] && return 0
    shopt -s nullglob dotglob
    local contents=("$env_path"/*)
    shopt -u nullglob dotglob
    [ "${#contents[@]}" -eq 0 ] || fail "$env_path is not a $want environment; choose another path or tool"
}

case "$tool" in
    conda) need conda; check_kind conda-meta conda ;;
    pip) check_kind pyvenv.cfg venv ;;
    uv) need uv; check_kind pyvenv.cfg venv ;;
esac

# An existing environment keeps its Python: it must run and be supported.
if [ -n "$kind" ]; then
    [ -x "$env_path/bin/python" ] || fail "$env_path is an environment whose bin/python cannot run; repair or remove it"
    have="$("$env_path/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" \
        || fail "could not run $env_path/bin/python"
    case "$have" in
        3.12|3.13|3.14) ;;
        *) fail "$env_path has Python $have; Delibra needs 3.12, 3.13 or 3.14" ;;
    esac
    [ -z "$python" ] || [ "$python" = "$have" ] \
        || fail "$env_path has Python $have, not $python; choose another path or --python $have"
    python="$have"
fi
python="${python:-3.12}"

# Never the PATH conda's base, however it was reached (a link, an explicit path, the active env).
if [ "$kind" = "conda" ]; then
    base="$(conda info --base 2>/dev/null)" || base=""
    [ -n "$base" ] || fail "could not ask conda for its base environment"
    # -ef compares the file system identity (device and inode), so a link, a
    # case-only spelling on a case-insensitive volume, or .. never hides the base.
    if [ "$env_path" -ef "$base" ]; then
        fail "$env_path is conda's base environment; Delibra never installs into it"
    fi
fi

# A found environment other than envs/ gets an envs link; check that before installing.
link=""
if [ -n "$found" ] && [ "$found" != "$repo/envs" ]; then
    if [ -e "$repo/envs" ] || [ -L "$repo/envs" ]; then
        fail "$repo/envs exists but is not the environment found at $found; move envs away, or pass the environment's path as ENV_PATH"
    fi
    link="yes"
fi

# Claim the envs link before changing anything; remove it if the main environment fails.
link_made=""
finished=""
cleanup() {
    [ -n "$finished" ] || [ -z "$link_made" ] || rm -f "$repo/envs"
}
trap cleanup EXIT
if [ -n "$link" ]; then
    case "$found" in
        "$repo"/*) target="${found#"$repo"/}" ;;
        *) target="$found" ;;
    esac
    ln -s "$target" "$repo/envs" 2>/dev/null || fail "could not create the envs link in $repo; is the checkout writable?"
    link_made="yes"
    printf 'setup_env: linked envs -> %s, so envs/bin/python works\n' "$target"
fi

# pip inside an existing environment (venv without uv, conda other than 3.12): add it if missing.
ensure_pip() {
    "$env_path/bin/python" -m pip --version > /dev/null 2>&1 && return 0
    "$env_path/bin/python" -m ensurepip --upgrade \
        || fail "$env_path has no pip and ensurepip is unavailable; install pip into it first"
}

[ -z "$kind" ] || printf 'setup_env: updating %s in place with the exact versions in requirements-core.lock\n' "$env_path"

locks=("$repo/requirements-core.lock")
case "$pack" in dev|all) locks+=("$repo/requirements-dev.lock") ;; esac
for lock in "${locks[@]}"; do
    [ -f "$lock" ] || fail "${lock##*/} not found in $repo"
done
requirement_args=()
for lock in "${locks[@]}"; do requirement_args+=(-r "$lock"); done

case "$tool" in
    conda)
        if [ "$python" = "3.12" ]; then
            if [ -n "$kind" ]; then
                conda env update -p "$env_path" -f "$repo/environment.yml"
            else
                conda env create -p "$env_path" -f "$repo/environment.yml"
            fi
            if [ "${#locks[@]}" -eq 2 ]; then
                conda run -p "$env_path" python -m pip install -r "$repo/requirements-dev.lock"
            fi
        else
            # environment.yml pins 3.12; other versions: conda's Python and pip, same lock.
            if [ -n "$kind" ]; then
                ensure_pip
            else
                conda create -y -p "$env_path" "python=$python" pip
            fi
            conda run -p "$env_path" python -m pip install "${requirement_args[@]}"
        fi
        ;;
    pip)
        if [ -z "$kind" ]; then
            need "python$python"
            "python$python" -m venv "$env_path"
        else
            ensure_pip
        fi
        "$env_path/bin/python" -m pip install "${requirement_args[@]}"
        ;;
    uv)
        if [ -z "$kind" ]; then
            uv venv "$env_path" --python "$python"
            uv pip sync --python "$env_path/bin/python" "${locks[@]}"
        else
            uv pip install --python "$env_path/bin/python" "${requirement_args[@]}"  # adds, never removes
        fi
        ;;
esac

# The optional converter can fail independently of the ready main environment.
finished="yes"
case "$pack" in
    converter|all)
        converter_tool="pip"
        [ "$tool" != "uv" ] || converter_tool="uv"
        env_abs="$(cd "$env_path" && pwd)"  # before cd "$repo": a relative ENV_PATH stays the same env
        if [ "$formats_seen" = 0 ]; then
            printf 'setup_env: installing the converter pack (about 400 MB download)\n'
        fi
        cmd=("$env_abs/bin/python" -m app.converter_env install --tool "$converter_tool")
        if [ "$formats_seen" = 1 ]; then
            cmd+=(--formats "$formats")
        fi
        (cd "$repo" && "${cmd[@]}") || fail "the converter pack was not installed but the core environment is ready"
        ;;
    browser)
        env_abs="$(cd "$env_path" && pwd)"
        printf 'setup_env: installing the browser pack (about 350 MB on disk)\n'
        (cd "$repo" && "$env_abs/bin/python" -m app.browser_env install) \
            || fail "the browser pack was not installed but the core environment is ready"
        ;;
esac

printf 'setup_env: %s environment (Python %s) ready at %s\n' "$tool" "$python" "$env_path"
