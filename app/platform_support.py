"""What this operating system can do (Ubuntu support design 2026-12-05).

macOS is the main platform and has every capability. Linux starts with none of the
platform-bound features; each Ubuntu phase (U2-U5) turns one on after its own evidence.
Research turns off macOS pass `research_admission` before a round is allocated: on Linux the
evidence qualifies one Ubuntu release, machine and CLI version range; Codex also needs a
working bubblewrap sandbox unless explicitly opted out for research (Claude uses one only for code execution, not on Linux yet).
"""

from __future__ import annotations

import asyncio
import functools
import json
import platform
import shutil
import sys
import threading
from dataclasses import dataclass, replace
from pathlib import Path

from app import converter_env
from app.coding import DownloadPolicy, cli_version_compatible
from app.converter_bwrap import BWRAP
from app.health import terminate_process_group

# (provider, Ubuntu VERSION_ID, machine) -> the CLI version the U1 evidence ran on. Accepted:
# that version or a newer release of the same major (cli_version_compatible). Filled only from
# spike/FINDINGS.md "Ubuntu U1 qualification", each gap a recorded user decision (fail closed).
LINUX_RESEARCH_QUALIFIED: dict[tuple[str, str, str], str] = {
    # spike/FINDINGS.md "Ubuntu U1 qualification", 2026-12-09: Tier 1 and Tier 2 research,
    # the 25-row evidence matrix, chat and Auto end to end all PASS on Ubuntu 24.04 aarch64.
    ("claude", "24.04", "aarch64"): "2.1.337 (Claude Code)",
    # Accepted risk (user decision 2026-12-09): Codex's bubblewrap sandbox cannot refuse a new
    # nested .git/.delibra (KNOWN-ISSUE rows); its other boundary rows pass in the model-free
    # replay, and its model turns skip writes they can see are refused (INCONCLUSIVE rows).
    ("codex", "24.04", "aarch64"): "codex-cli 0.174.0",
}
# (Ubuntu VERSION_ID, machine) where the converter's bubblewrap sandbox passed the U3 evidence
# (spike/FINDINGS.md "Ubuntu U3 converter (2026-12-10)", verdict PASS). Elsewhere it stays off.
LINUX_CONVERTER_QUALIFIED: frozenset[tuple[str, str]] = frozenset({("24.04", "aarch64")})
BWRAP_PROBE = ("bwrap", "--ro-bind", "/", "/", "--unshare-user", "--unshare-net", "--", "/bin/true")
# Must fail where Ubuntu restricts user namespaces: a program bubblewrap runs creating its own.
# A fresh /proc as Codex's sandbox has: through the read-only host /proc the uid_map write
# fails under any profile ("Read-only file system"), which would hide a weak one.
ESCAPE_PROBE = ("bwrap", "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev", "--unshare-user",
                "--unshare-pid", "--unshare-net", "--", "unshare", "--user", "--map-root-user", "/bin/true")
USERNS_RESTRICT = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
PROBE_SECONDS = 10.0
BWRAP_BLOCKED = (
    "bubblewrap cannot create a sandbox. Install it (sudo apt-get install bubblewrap); on Ubuntu 24.04 "
    "also enable Ubuntu's bwrap-userns-restrict AppArmor profile once per machine (README, Platforms)"
)
BWRAP_WEAK = (
    "bubblewrap's AppArmor profile lets the programs it sandboxes create user namespaces. Remove "
    "an unconfined profile such as /etc/apparmor.d/bwrap and enable Ubuntu's bwrap-userns-restrict "
    "instead (README, Platforms), then restart Delibra"
)


# Linux OCR (U3 Amendment A1): the system Tesseract with Vietnamese and English data. Without
# it the converter still runs: PDFs go through Docling with OCR off (user decision 2026-12-10).
TESSERACT = "/usr/bin/tesseract"
OCR_LANGUAGES = frozenset({"vie", "eng"})
TESSERACT_MISSING = (
    "Tesseract with Vietnamese and English is not installed, so scanned PDF pages are not read. "
    "Install it: sudo apt-get install tesseract-ocr tesseract-ocr-vie (README, Platforms), then restart Delibra"
)


@dataclass(frozen=True)
class Capabilities:
    os_name: str
    code_execution: bool
    document_converter: bool
    image_conversion: bool
    docker_lima: bool
    docker_local: bool
    research_providers: frozenset[str]


MACOS = Capabilities("macOS", True, True, True, True, True, frozenset({"claude", "codex"}))


def current_system() -> str:
    """A seam for tests: sys.platform, which the rest of Delibra already branches on."""

    return sys.platform


_policy_lock = threading.Lock()
_sandbox_policy: tuple[frozenset[str], bool, bool] | None = None  # (providers, converter, images), bound once
POLICY_CONFLICT = "the sandbox policy is already set differently in this process; restart Delibra"


def configure_sandbox_off(providers: tuple[str, ...], converter: bool, images: bool = False) -> None:
    """From config.json at startup (sandbox-off design). Process-wide and bound once (review
    SO-2 and its re-review): the argv, the converter wrapper and the local-only middleware read
    the same policy, and nothing in this process can change it while work is admitted. Ubuntu U4:
    `images` is config.json unsandboxed_images, bound with the rest."""

    global _sandbox_policy
    policy = (frozenset(providers), converter, images)
    with _policy_lock:
        if _sandbox_policy is not None and _sandbox_policy != policy:
            raise RuntimeError(POLICY_CONFLICT)
        _sandbox_policy = policy


def _policy() -> tuple[frozenset[str], bool, bool]:
    return _sandbox_policy if _sandbox_policy is not None else (frozenset(), False, False)


def provider_sandbox_off(provider: str) -> bool:
    return current_system().startswith("linux") and provider in _policy()[0]


def converter_sandbox_off() -> bool:
    return current_system().startswith("linux") and _policy()[1]


def images_sandbox_off() -> bool:
    return current_system().startswith("linux") and _policy()[2]


def any_sandbox_off() -> bool:
    providers, converter, images = _policy()
    return current_system().startswith("linux") and (bool(providers) or converter or images)


def sandbox_policy_json() -> str:
    """For the Settings pack installer (re-review SO-2): the policy this server runs under."""

    providers, converter, images = _policy()
    return json.dumps({"providers": sorted(providers), "converter": converter, "images": images})


def capabilities(system: str | None = None) -> Capabilities:
    system = current_system() if system is None else system
    if system == "darwin":
        return replace(MACOS, document_converter=converter_env.ready())
    if system.startswith("linux"):
        providers = frozenset(provider for provider, _release, _machine in LINUX_RESEARCH_QUALIFIED)
        return Capabilities("Linux", False, converter_host_ready(system) and converter_env.ready(),
                            image_conversion_ready(system), False, False, providers)
    return Capabilities(platform.system() or system, False, False, False, False, False, frozenset())


def converter_bwrap_present() -> bool:
    """The converter runs converter_bwrap.BWRAP only, while the shared probe (as Codex does)
    runs `bwrap` from PATH: a host with only another bwrap keeps the converter off (review S1-1)."""

    return Path(BWRAP).is_file()


def _refusal(flag: bool, feature: str) -> str | None:
    return None if flag else f"{feature} is not available on {capabilities().os_name} yet"


# Ubuntu U1: the refusal text for a platform-bound action this OS cannot do, else None.
def code_execution_refusal() -> str | None:
    return _refusal(capabilities().code_execution, "Code execution")


def converter_refusal() -> str | None:
    if not converter_host_ready():
        return _refusal(False, "The document converter")
    return None if converter_env.ready() else converter_env.current_state().reason


def converter_sentence() -> str:
    """Settings → Converter and project General: why conversion is off, or how it runs."""

    refusal = converter_refusal()
    if refusal is not None:
        return refusal
    if converter_sandbox_off():
        return ("Documents are converted without a sandbox (config.json unsandboxed_converter): "
                "no network or file restrictions.")
    return "Documents are converted in a sandbox with no network."


def docker_refusal() -> str | None:
    caps = capabilities()
    return _refusal(caps.docker_lima or caps.docker_local, "Docker")


def turn_download_policy(saved: DownloadPolicy) -> DownloadPolicy:
    """What a turn uses: the saved policy, with conversion off where the converter cannot run.
    The manifest keeps the saved value (settings stay editable there, user decision 2026-12-09)."""

    if saved.convert and not capabilities().document_converter:
        return replace(saved, convert=False)
    return saved


@dataclass(frozen=True)
class Host:
    os_id: str
    version_id: str
    machine: str


def read_host(os_release: Path = Path("/etc/os-release")) -> Host:
    values: dict[str, str] = {}
    try:
        for line in os_release.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep:
                values[key.strip()] = value.strip().strip('"')
    except (OSError, ValueError):  # UnicodeDecodeError too: names no host, never raises
        pass
    return Host(values.get("ID", ""), values.get("VERSION_ID", ""), platform.machine())


@functools.cache
def _cached_host() -> Host:
    """/etc/os-release and the machine do not change while Delibra runs."""

    return read_host()


def linux_converter_qualified(host: Host | None = None) -> bool:
    host = _cached_host() if host is None else host
    return host.os_id == "ubuntu" and (host.version_id, host.machine) in LINUX_CONVERTER_QUALIFIED


_sandbox_state: str | None = None  # "ok" or the refusal; None until probed


CODEX_SANDBOX_HELP = (
    "Use Claude or fix bubblewrap (README, Platforms). To run Codex without a sandbox, "
    "add or update this field in ~/.delibra/config.json (or $DELIBRA_HOME/config.json), "
    "then restart Delibra.\n\n"
    '"unsandboxed_providers": ["codex"]\n\n'
    "Codex will have full access to your files and network. Delibra will replace the access lists "
    "and allow connections only from this machine."
)


def codex_creation_warning() -> str:
    """Use the startup probe. Creation never runs a CLI or changes admission."""
    if not current_system().startswith("linux") or _sandbox_state not in (BWRAP_BLOCKED, BWRAP_WEAK):
        return ""
    if provider_sandbox_off("codex"):
        return ""
    host = _cached_host()
    if host.os_id != "ubuntu" or ("codex", host.version_id, host.machine) not in LINUX_RESEARCH_QUALIFIED:
        return ""
    return "You can create this agent, but Codex cannot run because the sandbox check failed.\n\n" + CODEX_SANDBOX_HELP


def sandbox_ready() -> bool:
    """The cached bwrap probe passed (sync; a probe not run yet counts as not ready)."""

    return _sandbox_state == "ok"


async def _probe(argv: tuple[str, ...]) -> bool:
    """True when argv exits 0 within PROBE_SECONDS. A hung or cancelled probe never
    outlives it (its whole process group is killed)."""

    process: asyncio.subprocess.Process | None = None
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True)
        return await asyncio.wait_for(process.wait(), PROBE_SECONDS) == 0
    except asyncio.CancelledError:
        if process is not None:
            await terminate_process_group(process)
        raise
    except (OSError, TimeoutError):
        if process is not None:
            await terminate_process_group(process)
        return False


def _userns_restricted() -> bool:
    try:
        return USERNS_RESTRICT.read_text(encoding="ascii").strip() == "1"
    except (OSError, ValueError):
        return False


async def sandbox_problem() -> str | None:
    """None when bubblewrap can sandbox Codex here, else the refusal. Fails when bwrap
    cannot create user and network namespaces (Ubuntu's AppArmor block), and when Ubuntu's
    restriction is on yet a program inside bubblewrap may still create a user namespace
    (an unconfined bwrap profile). Cached for the process; a cancelled probe is not cached."""

    global _sandbox_state
    if _sandbox_state is None:
        if shutil.which("bwrap") is None or not await _probe(BWRAP_PROBE):
            _sandbox_state = BWRAP_BLOCKED
        elif _userns_restricted() and await _probe(ESCAPE_PROBE):
            _sandbox_state = BWRAP_WEAK
        else:
            _sandbox_state = "ok"
    return None if _sandbox_state == "ok" else _sandbox_state


_ocr_state: str | None = None  # "ok" or TESSERACT_MISSING; None until probed


async def _tesseract_languages() -> frozenset[str]:
    """The languages `tesseract --list-langs` names; empty when it is missing or fails.
    A hung or cancelled probe never outlives it (its process group is killed)."""

    process: asyncio.subprocess.Process | None = None
    try:
        process = await asyncio.create_subprocess_exec(
            TESSERACT, "--list-langs", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
        stdout, _ = await asyncio.wait_for(process.communicate(), PROBE_SECONDS)
    except asyncio.CancelledError:
        if process is not None:
            await terminate_process_group(process)
        raise
    except (OSError, TimeoutError):
        if process is not None:
            await terminate_process_group(process)
        return frozenset()
    if process.returncode != 0:
        return frozenset()
    lines = stdout.decode("utf-8", "replace").splitlines()[1:]  # the first line is a heading
    return frozenset(line.strip() for line in lines)


async def ocr_problem() -> str | None:
    """None when Tesseract can read Vietnamese and English here, else TESSERACT_MISSING.
    Cached for the process; a cancelled probe is not cached."""

    global _ocr_state
    if _ocr_state is None:
        _ocr_state = "ok" if OCR_LANGUAGES <= await _tesseract_languages() else TESSERACT_MISSING
    return None if _ocr_state == "ok" else _ocr_state


def ocr_warning() -> str | None:
    """The probe's refusal for pages to show (sync; nothing before the probe has run)."""

    return None if _ocr_state in (None, "ok") else _ocr_state


def private_folders_unguarded(provider: str) -> bool:
    """Codex on Linux: its sandbox cannot refuse a new nested .git/.delibra or moving one
    aside (accepted risk, user decision 2026-12-09), so Delibra checks after the turn."""

    return provider == "codex" and current_system().startswith("linux")


def admission_needed() -> bool:
    """macOS is the main platform; every other system passes `research_admission`."""

    return current_system() != "darwin"


async def research_admission(provider: str, cli_version: str | None, *, purpose: str = "research") -> str | None:
    """None when this provider may run a research turn on this system, else the reason."""

    system = current_system()
    if system == "darwin":
        return None
    if system.startswith("linux"):
        return await linux_research_admission(
            provider, cli_version, purpose=purpose
        )
    return (f"{_label(provider)} is not qualified on this system: Delibra runs on macOS and Ubuntu "
            f"(found {capabilities().os_name})")


PI_NEEDS_MACOS = "Pi agents are not available on this system yet; they need macOS"


def pi_refusal() -> str | None:
    return None if current_system() == "darwin" else PI_NEEDS_MACOS


def _label(provider: str) -> str:
    return {"claude": "Claude", "codex": "Codex", "pi": "Pi"}.get(provider, provider)


async def linux_research_admission(
    provider: str, cli_version: str | None, *, host: Host | None = None, purpose: str = "research",
) -> str | None:
    """None when this provider may run a research turn on this Linux host, else the reason."""

    host = read_host() if host is None else host
    prefix = f"{_label(provider)} is not qualified on this system: "
    if host.os_id != "ubuntu":
        return prefix + f"Delibra supports Ubuntu on Linux (found {host.os_id or 'an unknown system'})"
    verified = LINUX_RESEARCH_QUALIFIED.get((provider, host.version_id, host.machine))
    if verified is None:
        return prefix + f"no evidence for Ubuntu {host.version_id} on {host.machine}"
    if not cli_version_compatible(verified, cli_version):
        return prefix + f"CLI {cli_version or '(version probe failed)'} is not {verified} or a newer release of that major"
    # Codex sandboxes even research turns with bubblewrap. Claude uses bwrap (and socat)
    # only for code execution, which Linux does not have yet (user decision 2026-12-09).
    sandbox_off = purpose == "research" and provider_sandbox_off(provider)
    if provider != "claude" and not sandbox_off and (problem := await sandbox_problem()) is not None:
        return prefix + problem + ("\n\n" + CODEX_SANDBOX_HELP if provider == "codex" and purpose == "research" else "")
    return None


def converter_host_ready(system: str | None = None) -> bool:
    """Everything the converter needs except the pack: macOS, or a qualified Linux host with a
    working bubblewrap sandbox or the explicit converter opt-out."""

    system = current_system() if system is None else system
    if system == "darwin":
        return True
    if system.startswith("linux"):
        return linux_converter_qualified() and (
            converter_sandbox_off() or (sandbox_ready() and converter_bwrap_present())
        )
    return False


# Ubuntu U4: the libvips CLI the image viewer runs on Linux (installed by the user; optional).
VIPS_TOOLS = ("/usr/bin/vips", "/usr/bin/vipsheader", "/usr/bin/vipsthumbnail")
VIPS_INSTALL = "sudo apt-get install --no-install-recommends libvips-tools libheif-plugin-libde265"
LIBVIPS_MISSING = "Converting {label} on Linux needs libvips: " + VIPS_INSTALL + " (README, Platforms)."


def vips_present() -> bool:
    return all(Path(tool).is_file() for tool in VIPS_TOOLS)


def image_host_ready(system: str | None = None) -> bool:
    """U4: macOS, or a qualified Linux with bubblewrap or the explicit image opt-out.
    Independent of the converter pack and of unsandboxed_converter (design D6)."""

    system = current_system() if system is None else system
    if system == "darwin":
        return True
    if system.startswith("linux"):
        return linux_converter_qualified() and (
            images_sandbox_off() or (sandbox_ready() and converter_bwrap_present()))
    return False


def image_conversion_ready(system: str | None = None) -> bool:
    system = current_system() if system is None else system
    return image_host_ready(system) and (system == "darwin" or vips_present())
