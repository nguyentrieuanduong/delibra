"""Where the converter's Python lives (install packs design 2026-12-11, PK-D4/D5/D6).

The converter pack (Docling, torch, Magika, pypdf, xlrd) is its own venv, never Delibra's.
An install reserves a new generation (exclusive mkdir, ownership marker first), builds it in
place, checks it, writes pack.json, then points `current` at it (an atomic symlink swap).
Locations: the checkout's envs-converter/, then $DELIBRA_HOME/envs/converter/. Only real
directories marked as Delibra's are ever followed or removed; a symlinked location and the
matrix's DELIBRA_CONVERTER_ENV are read-only. Steps hold their generation's `.in-use` shared,
so an update never removes a generation a conversion still runs from. Stdlib plus
app.storage: the server never imports a converter package (acceptance 8).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
import contextlib
from dataclasses import dataclass
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import uuid

from app import converter_formats as cf

Formats = tuple[str, ...] | None
REPO = Path(__file__).resolve().parents[1]
LOCK_NAME = "requirements-converter.lock"
CHECKOUT_DIR = "envs-converter"
HOME_DIR = ("envs", "converter")
OVERRIDE_ENV = "DELIBRA_CONVERTER_ENV"
CURRENT = "current"
INSTALL_LOCK = ".install.lock"
IN_USE = ".in-use"
OWNER = ".delibra-owned"
OWNER_TEXT = "delibra-converter-pack\n"
PACK_JSON = "pack.json"
FORMAT = "delibra-converter-pack/1"
GEN_PREFIX = "gen-"
NOT_INSTALLED = ("The converter pack is not installed. For Full run scripts/setup_env.sh --pack converter, "
                 "or Settings → Converter → Install")
OUT_OF_DATE = ("The converter pack is out of date: run scripts/setup_env.sh --pack converter, "
               "or Settings → Converter → Update")
BUSY = "a converter install is already running"
READ_ONLY = "DELIBRA_CONVERTER_ENV is set: that converter pack is read-only here"
UNSAFE = ("no safe place for the converter pack: envs-converter/ and $DELIBRA_HOME/envs/converter/ "
          "are linked or hold a 'current' that is not Delibra's")
_DOCLING_PIN = re.compile(r"^docling==([0-9][0-9A-Za-z.!+-]*)(?:\s*;.*)?$", re.MULTILINE)
HOLD_RETRY_SECONDS = 0.2
LOGGER = logging.getLogger(__name__)


class InstallBusy(Exception):
    pass


class InstallFailed(Exception):
    pass


class PackGone(Exception):
    """The generation was removed between selection and use."""


class Interrupted(KeyboardInterrupt):
    """Ctrl-C or Cancel during an install; `published` says whether the new pack went live."""

    def __init__(self, published: bool) -> None:
        super().__init__(published)
        self.published = published


@dataclass(frozen=True)
class Selected:
    python: str
    generation: Path | None  # None: the main environment (PK-D5 fallback)
    location: str  # "checkout", "home", "override" or "main environment"
    formats: Formats = None


@dataclass(frozen=True)
class PackState:
    selected: Selected | None
    reason: str | None
    stale: bool = False
    preferred_formats: Formats = None


def _python_minor() -> str:
    return "%d.%d" % sys.version_info[:2]


def locations(home: Path, repo: Path = REPO) -> tuple[Path, Path]:
    return repo / CHECKOUT_DIR, home.joinpath(*HOME_DIR)


def _labelled(home: Path, repo: Path) -> list[tuple[str, Path]]:
    override = os.environ.get(OVERRIDE_ENV)
    if override:
        return [("override", Path(override))]
    checkout, home_location = locations(home, repo)
    return [("checkout", checkout), ("home", home_location)]


def _no_link_below(base: Path, location: Path) -> bool:
    """No component from below `base` down to `location` is a symlink (missing ones are fine)."""

    path = base
    for part in location.relative_to(base).parts:
        path = path / part
        try:
            if not stat.S_ISDIR(os.lstat(path).st_mode):
                return False
        except FileNotFoundError:
            return True
    return True


def _pointer_ok(location: Path) -> bool:
    """`current` is absent, or a symlink to a bare gen-* name (Delibra's pointer)."""

    try:
        mode = os.lstat(location / CURRENT).st_mode
    except FileNotFoundError:
        return True
    if not stat.S_ISLNK(mode):
        return False
    name = os.readlink(location / CURRENT)
    return "/" not in name and name.startswith(GEN_PREFIX)


def _safe(base: Path, location: Path) -> bool:
    """The one check before any write (re-review PK-1)."""

    try:
        return _no_link_below(base, location) and _pointer_ok(location)
    except OSError:
        return False


def _mutable(home: Path, repo: Path) -> list[Path]:
    """Locations Delibra may change: never the override, never a linked or foreign one."""

    if os.environ.get(OVERRIDE_ENV):
        return []
    checkout, home_location = locations(home, repo)
    return [location for base, location in ((repo, checkout), (home, home_location)) if _safe(base, location)]


_sha_cache: dict[Path, tuple[int, int, str]] = {}


def lock_sha256(lock: Path) -> str:
    """Cached by (mtime_ns, size): refresh runs on every converter question."""

    info = os.stat(lock)
    cached = _sha_cache.get(lock)
    if cached is not None and cached[:2] == (info.st_mtime_ns, info.st_size):
        return cached[2]
    digest = hashlib.sha256(lock.read_bytes()).hexdigest()
    _sha_cache[lock] = (info.st_mtime_ns, info.st_size, digest)
    return digest


def docling_pin(lock: Path) -> str | None:
    try:
        match = _DOCLING_PIN.search(lock.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return None
    return match.group(1) if match else None


def _regular(path: Path | str, parent: int | None = None) -> int:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"expected regular file: {path}")
    return fd


def _small_file(path: Path | str, limit: int = 4096, *, parent: int | None = None) -> bytes:
    with os.fdopen(_regular(path, parent), "rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise OSError(f"oversized pack metadata: {path}")
    return data


def _owned(generation: Path) -> bool:
    """A real directory (not a link) with Delibra's marker as a regular file."""

    try:
        if not stat.S_ISDIR(os.lstat(generation).st_mode):
            return False
        return _small_file(generation / OWNER) == OWNER_TEXT.encode()
    except OSError:
        return False


def _current_generation(location: Path) -> Path | None:
    """`current`'s target when it is an owned generation directly inside this location."""

    try:
        name = os.readlink(location / CURRENT)
    except OSError:
        return None
    if "/" in name or not name.startswith(GEN_PREFIX):
        return None
    target = location / name
    return target if _owned(target) else None


def has_managed_pack(home: Path) -> bool:
    """Include owned generations that no longer match the lock or Python version."""
    return any(_current_generation(location) is not None for _, location in _labelled(home, REPO))


def _manifest(generation: Path) -> dict | None:
    try:
        data = json.loads(_small_file(generation / PACK_JSON))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) and data.get("format") == FORMAT else None


_state: PackState | None = None
_main_env_ok = False
_main_pin: tuple[str, ...] | None = None


def full_pins(lock: Path) -> tuple[str, ...] | None:
    names = ("docling", "pypdf", "pycryptodome")
    try:
        pins = dict(re.findall(r"^([a-z0-9-]+)==([^;\s]+)$",
                           lock.read_text(encoding="utf-8"), re.MULTILINE))
    except OSError:
        return None
    return tuple(pins[n] for n in names) if all(n in pins for n in names) else None



def manifest_formats(data: dict) -> Formats:
    if "formats" not in data:
        return None
    value = data["formats"]
    if not isinstance(value, list) or not all(isinstance(k, str) for k in value):
        raise ValueError("Invalid converter formats")
    ordered = cf.parse(",".join(value))
    if list(ordered) != value:
        raise ValueError("Invalid converter format list")
    return ordered


def refresh(home: Path, *, repo: Path | None = None, main_env_ok: bool | None = None) -> PackState:
    """Select the converter interpreter now (cheap: readlinks and small reads)."""

    global _state
    repo = REPO if repo is None else repo
    lock = repo / LOCK_NAME
    try:
        sha = lock_sha256(lock) if lock.is_file() else None
    except OSError:
        sha = None
    stale = False
    preferred = None
    for label, location in _labelled(home, repo):
        generation = _current_generation(location)
        if generation is None:
            continue
        data = _manifest(generation)
        python = generation / "bin" / "python"
        try:
            formats = manifest_formats(data or {})
            if data and not stale:
                preferred = formats
            expected = sha if formats is None else hashlib.sha256(cf.snapshot(repo, formats)).hexdigest()
        except (OSError, ValueError):
            stale = True
            continue
        if (expected and data and data.get("lock_sha256") == expected and data.get("python") == _python_minor()
                and python.is_file() and os.access(python, os.X_OK)):
            try:
                os.close(_regular(generation / IN_USE))
            except OSError:
                stale = True
                continue
            _state = PackState(Selected(str(python), generation, label, formats), None)
            return _state
        stale = stale or data is not None
    ok = _main_env_ok if main_env_ok is None else main_env_ok
    if main_env_ok is None and _main_pin is not None:
        ok = bool(sha) and full_pins(lock) == _main_pin
        stale = stale or (not ok and bool(_main_pin) and docling_pin(lock) == _main_pin[0])
    if ok:
        _state = PackState(Selected(sys.executable, None, "main environment"), None)
    else:
        reason = OUT_OF_DATE if stale else NOT_INSTALLED
        if preferred:
            reason = ("The converter pack is out of date. Run scripts/setup_env.sh --pack converter --formats "
                      + ",".join(preferred))
        _state = PackState(None, reason, stale, preferred)
    return _state


def default_home() -> Path:
    return Path(os.environ.get("DELIBRA_HOME", str(Path.home() / ".delibra"))).expanduser()


_home: Path | None = None


def configure(home: Path) -> None:
    """The server's home, set once in create_app (re-review PK-4)."""

    global _home
    _home = home


def current_state() -> PackState:
    """Selected afresh on every question (re-review PK-4): a CLI install or removal is seen by
    the next capability check, turn policy or step without a visit to Settings."""

    return refresh(_home if _home is not None else default_home())


def ready() -> bool:
    return current_state().selected is not None


async def probe_main_env(python: str | None = None, *, repo: Path | None = None) -> bool:
    """PK-D5: the main environment still holds the pinned Docling (installs made before the
    split). Asked in a child so this process never imports it. Server start and CLI status."""

    global _main_env_ok, _main_pin
    lock = (REPO if repo is None else repo) / LOCK_NAME
    pin = full_pins(lock)
    _main_env_ok = False
    _main_pin = None
    if pin is None:
        return False
    code = ("import importlib.metadata as m\n"
            "try: print(m.version('docling'))\n"
            "except m.PackageNotFoundError: exit()\n"
            "try:\n import Crypto.Cipher.AES\n print(m.version('pypdf'), m.version('pycryptodome'))\n"
            "except Exception: pass\n")
    try:
        process = await asyncio.create_subprocess_exec(
            python or sys.executable, "-I", "-c", code, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL)
        stdout, _ = await asyncio.wait_for(process.communicate(), 30)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        return False
    except OSError:
        return False
    _main_pin = tuple(stdout.decode("utf-8", "replace").split()) if process.returncode == 0 else None
    _main_env_ok = _main_pin == pin
    return _main_env_ok


def install_location(home: Path, repo: Path = REPO) -> Path:
    """PK-D4: the checkout when it is safe and writable, else home when safe, else refuse."""

    checkout, home_location = locations(home, repo)
    if _safe(repo, checkout) and os.access(checkout if checkout.exists() else repo, os.W_OK | os.X_OK):
        return checkout
    if _safe(home, home_location):
        return home_location
    raise InstallFailed(UNSAFE)


@contextlib.contextmanager
def install_lock(location: Path) -> Iterator[int]:
    """One install or removal at a time per location, across the script and the button."""

    location.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _directory(location) as parent:
        fd = os.open(INSTALL_LOCK, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise InstallBusy(BUSY) from None
            yield parent
        finally:
            os.close(fd)


def write_at(parent: int, name: str, data: bytes) -> None:
    """Atomically publish a small metadata file within an already opened directory."""
    temp = f".{uuid.uuid4().hex}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=parent)


def reserve(location: Path, sha: str, parent: int | None = None) -> Path:
    """A new, never-reused generation directory, marked as Delibra's before anything else."""
    from datetime import UTC, datetime

    if parent is None:
        with _directory(location) as fd:
            return reserve(location, sha, fd)
    while True:
        generation = location / f"{GEN_PREFIX}{sha[:8]}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
        try:
            os.mkdir(generation.name, 0o700, dir_fd=parent)
            break
        except FileExistsError:
            continue
    with _directory(generation.name, parent) as child:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        with os.fdopen(os.open(OWNER, flags, 0o600, dir_fd=child), "wb") as marker:
            marker.write(OWNER_TEXT.encode())
        os.close(os.open(IN_USE, flags, 0o600, dir_fd=child))
    return generation


@contextlib.contextmanager
def _directory(path: Path | str, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def switch(location: Path, generation: Path, *, parent: int | None = None) -> None:
    if not _pointer_ok(location):
        raise InstallFailed(UNSAFE)
    if parent is None:
        with _directory(location) as fd:
            switch(location, generation, parent=fd)
        return
    temp = f".current-{uuid.uuid4().hex}"
    os.symlink(generation.name, temp, dir_fd=parent)
    try:
        os.replace(temp, CURRENT, src_dir_fd=parent, dst_dir_fd=parent)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=parent)


def remove_old(location: Path, parent: int | None = None) -> None:
    """Under the location lock, skip current, held, malformed and substituted entries."""
    if parent is None:
        with _directory(location) as fd:
            remove_old(location, fd)
        return
    try:
        keep = os.readlink(CURRENT, dir_fd=parent)
    except FileNotFoundError:
        keep = None
    for name in os.listdir(parent):
        if name == keep or not name.startswith(GEN_PREFIX):
            continue
        try:
            with _directory(name, parent) as directory, contextlib.ExitStack() as stack:
                if _small_file(OWNER, parent=directory) != OWNER_TEXT.encode():
                    continue
                try:
                    hold_fd = _regular(IN_USE, directory)
                except FileNotFoundError:
                    pass  # reservation interrupted before any step could use it
                else:
                    stack.callback(os.close, hold_fd)
                    fcntl.flock(hold_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not os.path.samestat(os.stat(name, dir_fd=parent, follow_symlinks=False), os.fstat(directory)):
                    continue
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(PACK_JSON, dir_fd=directory)
                shutil.rmtree(name, dir_fd=parent)
        except (BlockingIOError, FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            LOGGER.warning("could not clean converter generation %s", name)


def cleanup(home: Path, repo: Path = REPO) -> None:
    """Startup: remove unused and unfinished owned generations where no install runs."""

    for location in _mutable(home, repo):
        if not location.is_dir():
            continue
        try:
            with install_lock(location) as parent:
                remove_old(location, parent)
        except InstallBusy:
            continue
        except OSError:
            LOGGER.warning("could not clean the converter packs in %s", location, exc_info=True)


@contextlib.asynccontextmanager
async def hold(selected: Selected | None) -> AsyncIterator[None]:
    """Keep this generation from cleanup while a step runs from it."""

    if selected is None or selected.generation is None:
        yield
        return
    try:  # created at reservation: never created here (review PK-4)
        fd = _regular(selected.generation / IN_USE)
    except OSError:
        raise PackGone(NOT_INSTALLED) from None
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:  # cleanup is removing it right now
                await asyncio.sleep(HOLD_RETRY_SECONDS)
        if not (selected.generation / PACK_JSON).is_file():
            raise PackGone(NOT_INSTALLED)
        yield
    finally:
        os.close(fd)


@contextlib.asynccontextmanager
async def use(home: Path | None = None) -> AsyncIterator[Selected | None]:
    """Select now and hold it; if cleanup took it meanwhile, select once more."""

    if home is None:
        home = _home or default_home()
        if _home is None and refresh(home).selected is None:
            await probe_main_env()
    stack = contextlib.AsyncExitStack()
    selected = refresh(home).selected
    try:
        await stack.enter_async_context(hold(selected))
    except PackGone:
        selected = refresh(home).selected
        await stack.enter_async_context(hold(selected))
    async with stack:
        yield selected


IMPORT_CHECK = "import docling, magika, pypdf, xlrd, Crypto.Cipher.AES"
READINESS_DOCX = Path(__file__).with_name("converter") / "selftest.docx"
READINESS_PDF = Path(__file__).with_name("converter") / "selftest.pdf"
READINESS_DOCX_MARK = b"Delibra readiness check"
READINESS_PDF_MARK = b"checks that the PDF models load"
IMPORT_SECONDS = 600
_step_parent: int | None = None
_step_file: Path | None = None  # set by main() for the Settings job (re-review PK-3)


def _record_step(pid: int | None) -> None:
    """Tell the Settings job which process group a readiness step runs in (None: it ended), so
    a forced cancel can still stop it when this installer no longer answers."""

    if _step_file is None:
        return
    from app.storage import atomic_write_bytes

    if pid is None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(_step_file if _step_parent is None else _step_file.name, dir_fd=_step_parent)
        return
    import psutil

    try:
        created = psutil.Process(pid).create_time()
    except psutil.Error:
        return
    data = json.dumps({"pid": pid, "create_time": created}).encode()
    if _step_parent is None:
        atomic_write_bytes(_step_file, data)
    else:
        write_at(_step_parent, _step_file.name, data)


def import_problem(python: str, *, formats: Formats = None) -> str | None:
    """The pack's packages import (a child; HOME and TMPDIR in a temp folder because
    Docling's import writes Hugging Face files under HOME)."""

    import subprocess

    check = IMPORT_CHECK if formats is None else "import " + ",".join(cf.IMPORTS[k] for k in formats)
    with tempfile.TemporaryDirectory(prefix="delibra-readiness-") as scratch:
        env = {"PATH": "/usr/bin:/bin", "HOME": scratch, "TMPDIR": scratch,
               "HF_HUB_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        try:
            result = subprocess.run([python, "-I", "-c", check], env=env, capture_output=True,
                                    text=True, timeout=IMPORT_SECONDS, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"the converter pack could not start: {exc}"
    if result.returncode != 0:
        tail = (result.stderr.strip().splitlines() or ["no error output"])[-1]
        return f"the converter pack does not import: {tail[:300]}"
    return None


MARKS = {"pdf": READINESS_PDF_MARK, "docx": READINESS_DOCX_MARK,
         "xls": b"Delibra converter fixture", "xlsx": b"Delibra smoke sample",
         "pptx": b"Revenue grew in every region"}
def fixtures(formats):
    if formats is None:
        return ((READINESS_DOCX, READINESS_DOCX_MARK), (READINESS_PDF, READINESS_PDF_MARK))
    return tuple((READINESS_PDF.with_suffix("." + kind), MARKS[kind])
                 for key in formats for kind in cf.KINDS[key])

def readiness_cases(formats):
    for fixture, mark in fixtures(formats):
        yield fixture, mark, formats
    if formats is None or "pdf" in formats:
        yield READINESS_PDF.with_name("selftest-aes.pdf"), READINESS_PDF_MARK, ("pdf",)


async def fixture_problem(python: str, home: Path, *, formats: Formats = None) -> str | None:
    """Where the converter can run here, convert a Word file (Docling, no models) and a PDF
    with no models (the pypdf path) with this interpreter. Elsewhere, the import check only.
    Cancelled (Ctrl-C, Settings Cancel), convert_file kills its worker group first."""

    from hashlib import sha256

    from app import doc_convert, platform_support

    if platform_support.current_system().startswith("linux"):
        await platform_support.sandbox_problem()
    if not platform_support.converter_host_ready():
        LOGGER.info("converter readiness: import check only (the converter cannot run here)")
        return None
    home.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="converter-readiness-", dir=home))
    try:
        for fixture, mark, case_formats in readiness_cases(formats):
            source = work / fixture.name
            shutil.copyfile(fixture, source)
            result = await doc_convert.convert_file(
                source, display_path=fixture.name, source_sha256=sha256(source.read_bytes()).hexdigest(),
                scratch_root=work / "scratch", models_dir=None, python=python, on_step=_record_step, formats=case_formats)
            if (result.state != "converted" or mark not in (result.markdown or b"")
                    or (fixture.suffix == ".pdf" and (doc_convert.NO_MODELS if case_formats is None else "no OCR")
                        not in (result.reason or ""))):
                return f"readiness check failed on {fixture.name}: {result.reason or 'no expected text'}"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return None


def _check_ready(python: str, home: Path, *, formats: Formats = None) -> str | None:
    return import_problem(python, formats=formats) or asyncio.run(fixture_problem(python, home, formats=formats))


def install(home: Path, *, tool: str, base_python: str | None = None, repo: Path = REPO,
            run=None, readiness=None, formats: Formats = None) -> Path:
    """Reserve, build in place, check, publish. Until `current` names the new generation, any
    failure or interrupt removes it and leaves `current` as it was."""

    import subprocess

    from app.storage import utc_now

    if os.environ.get(OVERRIDE_ENV):
        raise InstallFailed(READ_ONLY)
    run = run or subprocess.run
    readiness = readiness or (lambda py, root: _check_ready(py, root, formats=formats))
    base_python = base_python or getattr(sys, "_base_executable", sys.executable)
    lock = repo / LOCK_NAME

    def read_contents() -> bytes:
        try:
            return lock.read_bytes() if formats is None else cf.snapshot(repo, formats)
        except ValueError as exc:
            raise InstallFailed(str(exc)) from exc

    contents = read_contents()
    sha = hashlib.sha256(contents).hexdigest()
    location = install_location(home, repo)
    with install_lock(location) as parent, contextlib.ExitStack() as stack:
        if location not in _mutable(home, repo):
            raise InstallFailed(UNSAFE)
        remove_old(location, parent)
        generation = reserve(location, sha, parent)
        directory = stack.enter_context(_directory(generation.name, parent))
        python = generation / "bin" / "python"

        def unchanged() -> bool:
            try:
                return (location in _mutable(home, repo) and os.path.samefile(location, parent)
                        and os.path.samefile(generation, directory) and _owned(generation))
            except OSError:
                return False

        def check() -> None:
            if not unchanged():
                raise InstallFailed(UNSAFE)

        try:
            with tempfile.TemporaryDirectory(prefix="delibra-lock-") as scratch:
                snapshot = Path(scratch) / LOCK_NAME
                snapshot.write_bytes(contents)
                check()
                if tool == "uv":
                    run(["uv", "venv", "--allow-existing", "--python", base_python, str(generation)], check=True)
                    check()
                    run(["uv", "pip", "sync", "--python", str(python), str(snapshot)], check=True)
                else:
                    run([base_python, "-m", "venv", str(generation)], check=True)
                    check()
                    run([str(python), "-m", "pip", "install", "--disable-pip-version-check", "-r", str(snapshot)],
                        check=True)
            check()
            problem = readiness(str(python), home)
            if problem is not None:
                raise InstallFailed(problem)
            check()
            version = run([str(python), "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                          check=True, capture_output=True, text=True)
            check()
            if read_contents() != contents:
                raise InstallFailed("the converter lock changed during installation; try again")
            data = {"format": FORMAT, "lock_sha256": sha, "python": version.stdout.strip(),
                    "ready_at": utc_now()}
            if formats is not None:
                data["formats"] = list(formats)
            # Unpublished until the pointer switches. Never follow an existing manifest.
            fd = os.open(PACK_JSON, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream)
                stream.flush()
                os.fsync(stream.fileno())
            check()
            if location != repo / CHECKOUT_DIR:
                selected = refresh(home, repo=repo, main_env_ok=False).selected
                if selected and selected.location == "checkout":
                    raise InstallFailed("A checkout converter would override this home installation")
            check()
            switch(location, generation, parent=parent)
            if unchanged():
                remove_old(location, parent)
        except BaseException as exc:
            published = False
            try:
                published = os.readlink(CURRENT, dir_fd=parent) == generation.name
            except FileNotFoundError:
                pass
            except OSError:
                raise InstallFailed(UNSAFE) from exc
            if not published and unchanged():
                shutil.rmtree(generation.name, dir_fd=parent, ignore_errors=True)
            if isinstance(exc, KeyboardInterrupt):
                raise Interrupted(published) from None
            raise
    return generation


def remove(home: Path, repo: Path = REPO) -> None:
    """Settings → Converter → Remove: every lock first, then unpoint and remove."""

    targets = [location for location in _mutable(home, repo) if location.is_dir() and os.access(location, os.W_OK | os.X_OK)]
    with contextlib.ExitStack() as stack:
        parents = {path: stack.enter_context(install_lock(path)) for path in targets}
        if set(targets) - set(_mutable(home, repo)):  # re-checked under every lock
            raise InstallFailed(UNSAFE)
        for location, parent in parents.items():
            if not os.path.samefile(location, parent) or not _pointer_ok(location):
                raise InstallFailed(UNSAFE)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(CURRENT, dir_fd=parent)
            remove_old(location, parent)


def _bind_sandbox_policy(home: Path, policy: str | None) -> None:
    from app import config, platform_support

    # Settings passes a snapshot so an edit to config.json only takes effect after restart.
    if policy is None:
        platform_support.configure_sandbox_off(
            config.unsandboxed_providers(home), config.unsandboxed_converter(home),
            config.unsandboxed_images(home))
        return
    data = json.loads(policy)
    # A policy without "images" comes from an installer started before U4: sandboxed images.
    if (not isinstance(data, dict) or data.get("providers") not in ([], ["codex"])
            or type(data.get("converter")) is not bool or type(data.get("images", False)) is not bool):
        raise ValueError("invalid installer sandbox policy")
    platform_support.configure_sandbox_off(tuple(data["providers"]), data["converter"], data.get("images", False))


def main(argv: list[str] | None = None) -> int:
    import argparse
    import subprocess

    parser = argparse.ArgumentParser(prog="python -m app.converter_env")
    commands = parser.add_subparsers(dest="command", required=True)
    install_cmd = commands.add_parser("install")
    install_cmd.add_argument("--tool", choices=("pip", "uv"), default="pip")
    install_cmd.add_argument("--home", type=Path)  # the Settings job passes the server's home
    install_cmd.add_argument("--step-file", type=Path)  # the Settings job: where readiness records its step
    install_cmd.add_argument("--step-dir-fd", type=int, help=argparse.SUPPRESS)
    install_cmd.add_argument("--sandbox-policy", help=argparse.SUPPRESS)
    install_cmd.add_argument("--formats", action="append", type=cf.parse)
    commands.add_parser("status")
    args = parser.parse_args(argv)
    if args.command == "install":
        if args.formats and len(args.formats) > 1:
            parser.error("Pass --formats once")
        formats = args.formats[0] if args.formats else None
    home = (getattr(args, "home", None) or default_home()).resolve()
    try:
        _bind_sandbox_policy(home, getattr(args, "sandbox_policy", None))
    except ValueError as exc:
        print(f"converter_env: {exc}", file=sys.stderr)
        return 1
    global _step_file, _step_parent
    _step_parent = getattr(args, "step_dir_fd", None)
    _step_file = getattr(args, "step_file", None)
    if args.command == "status":
        asyncio.run(probe_main_env())
        state = refresh(home)
        suffix = ""
        if state.selected and state.selected.formats:
            suffix = f" [lightweight={','.join(state.selected.formats)}]"
        print(f"{state.selected.location}: {state.selected.python}{suffix}" if state.selected else state.reason)
        return 0 if state.selected else 1
    try:
        generation = install(home, tool=args.tool, formats=formats)
    except InstallBusy:
        print(f"converter_env: {BUSY}", file=sys.stderr)
        return 1
    except Interrupted as stop:
        if stop.published:
            print("converter_env: interrupted after the new converter pack went live; it is in use", file=sys.stderr)
            return 0
        print("converter_env: install cancelled; the previous converter pack is unchanged", file=sys.stderr)
        return 130
    except (InstallFailed, subprocess.CalledProcessError, OSError) as exc:
        print(f"converter_env: install failed: {exc}", file=sys.stderr)
        return 1
    print(f"converter_env: converter pack ready at {generation}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
