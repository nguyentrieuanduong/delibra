"""The bubblewrap command for one converter step on Linux (Ubuntu U3 design 2026-12-10).

Only what the step needs exists inside: /usr read-only, the measured system files, the Python
install, the worker, the models, the staged source, and the scratch folder, the one writable
place, bound last. No network, its own PID namespace, no nested user namespaces, killed with
its parent. app.doc_convert runs it under the size-limit shim and watches scratch.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

BWRAP = "/usr/bin/bwrap"
FLAGS = ("--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent", "--new-session")
MERGED_USR_LINKS = ("/bin", "/lib", "/lib64", "/sbin")
# Measured with scripts/measure_converter_sandbox_linux.py; each entry says why it is needed.
# Empty: the smoke set (Office, text PDF, Tesseract scan, .doc) converted without
# /etc/ld.so.cache, the only candidate (U3 A2.4, ubuntu-dev 2026-12-10); the loader then
# searches /usr/lib itself.
SYSTEM_FILES: tuple[str, ...] = ()
SYSTEM_DIRS: tuple[str, ...] = ()


@dataclass(frozen=True)
class Binds:
    out: Path
    source: Path
    prefix: Path
    base_prefix: Path
    worker_dir: Path
    models: Path


def _usr_links(root: Path) -> list[str]:
    """Ubuntu's /bin, /lib, /sbin are links into /usr: recreate them; bind a real folder."""

    args: list[str] = []
    for name in MERGED_USR_LINKS:
        path = root / name.lstrip("/")
        if path.is_symlink():
            args += ["--symlink", os.readlink(path), name]
        elif path.is_dir():
            args += ["--ro-bind", name, name]
    return args


def argv(bwrap: str, binds: Binds, command: list[str], *, root: Path = Path("/")) -> list[str]:
    args = [bwrap, *FLAGS, "--ro-bind", "/usr", "/usr", *_usr_links(root)]
    for path in (*SYSTEM_FILES, *SYSTEM_DIRS):
        args += ["--ro-bind-try", path, path]
    args += ["--proc", "/proc", "--dev", "/dev"]
    read_only = (binds.prefix, binds.base_prefix, binds.worker_dir, binds.models, binds.source)
    for path in dict.fromkeys(read_only):  # once each; /usr may come twice
        args += ["--ro-bind", str(path), str(path)]
    # bwrap builds / and /dev on tmpfs the sandboxed user can write (~half the RAM each,
    # outside the scratch budget; measured 2026-12-10): read-only once everything is mounted.
    return [*args, "--bind", str(binds.out), str(binds.out), "--remount-ro", "/dev", "--remount-ro", "/",
            "--chdir", str(binds.out), "--", *command]
