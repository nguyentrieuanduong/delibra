"""Environment-driven application configuration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import unicodedata


MIB = 1024 * 1024
CONFIG_FILENAME = "config.json"
GUIDANCE_PRESET_MAX = 32
GUIDANCE_PRESET_FILES_MAX = 32
GUIDANCE_PRESET_SKILLS_MAX = 512
GUIDANCE_PRESET_NAME_MAX = 40
PRESET_FILE_PATH_MAX = 4096


@dataclass(frozen=True)
class GuidancePreset:
    """Named, fixed lists kept as written (``~/`` unexpanded): ``files`` are
    pasted into every build turn, ``skills`` are copied for agents to read."""

    name: str
    files: tuple[str, ...]
    skills: tuple[str, ...] = ()

    def to_json(self) -> dict[str, object]:
        data: dict[str, object] = {"files": list(self.files)}
        if self.skills:
            data["skills"] = list(self.skills)
        return data


def expand_home(entry: str) -> Path:
    """A preset path made absolute; a leading ``~/`` is this user's home."""

    return Path.home() / entry[2:] if entry.startswith("~/") else Path(entry)


# Controls, format characters such as U+202E (which reverses how the rest of
# a line is shown) and line separators; spaces stay, since real file names
# use them (macOS screenshots put U+202F before "PM").
_INVISIBLE_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def _has_control(value: str) -> bool:
    return any(unicodedata.category(character) in _INVISIBLE_CATEGORIES for character in value)


def check_preset_file(entry: object) -> str:
    """One preset entry: an absolute or ``~/`` path to a ``.md`` file, as written."""

    if (
        type(entry) is not str
        or not entry.startswith(("/", "~/"))
        or not entry.lower().endswith(".md")
        or len(entry) > PRESET_FILE_PATH_MAX
        or _has_control(entry)
    ):
        raise ValueError(f"{entry!r} must be an absolute or ~/ path to a .md file")
    return entry


def _preset_list(name: str, key: str, entries: object, limit: int) -> tuple[str, ...]:
    if not isinstance(entries, list):
        raise ValueError(f"guidance preset {name!r} {key} must be a list of paths")
    if len(entries) > limit:
        raise ValueError(f"guidance preset {name!r} lists more than {limit} {key}")
    kept: list[str] = []
    for entry in entries:
        try:
            check_preset_file(entry)
        except ValueError as exc:
            raise ValueError(f"guidance preset {name!r}: {exc}") from None
        if entry in kept:
            raise ValueError(f"guidance preset {name!r} lists {entry!r} twice")
        kept.append(entry)
    return tuple(kept)


def parse_guidance_presets(raw: object) -> tuple[GuidancePreset, ...]:
    """Validate ``guidance_presets`` as config.json stores it.

    Files are not required to exist: that is checked when a preset is
    saved or applied, so a skill folder on an unmounted disk cannot stop
    Delibra.
    """

    if not isinstance(raw, dict):
        raise ValueError("guidance_presets must map a name to a preset object")
    if len(raw) > GUIDANCE_PRESET_MAX:
        raise ValueError(f"guidance_presets allows at most {GUIDANCE_PRESET_MAX} presets")
    presets: list[GuidancePreset] = []
    for name, body in raw.items():
        if (
            not name
            or name != name.strip()
            or len(name) > GUIDANCE_PRESET_NAME_MAX
            or not name.isprintable()
        ):
            raise ValueError(
                f"guidance preset name {name!r} must be 1-{GUIDANCE_PRESET_NAME_MAX} "
                "printable characters without surrounding spaces"
            )
        if not isinstance(body, dict) or not set(body) <= {"files", "skills"}:
            raise ValueError(
                f"guidance preset {name!r} must be an object with files and skills lists"
            )
        lists = {
            key: _preset_list(name, key, body.get(key, []), limit)
            for key, limit in (
                ("files", GUIDANCE_PRESET_FILES_MAX),
                ("skills", GUIDANCE_PRESET_SKILLS_MAX),
            )
        }
        if not lists["files"] and not lists["skills"]:
            raise ValueError(f"guidance preset {name!r} must list at least one file")
        presets.append(GuidancePreset(name, lists["files"], lists["skills"]))
    return tuple(presets)


def _integer(
    name: str,
    default: int,
    *,
    minimum: int = 1,
    maximum: int | None = None,
) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = int(raw)
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be at most {maximum}")
    return value


def read_config_file(home: Path) -> dict:
    """``<home>/config.json`` as an object; empty when the file is absent.

    Every failure raises rather than falling back to the restrictive default: an
    access rule that silently ignores what an operator wrote is the one
    misconfiguration that looks like it worked.
    """

    path = home / CONFIG_FILENAME
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path} is not readable JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def write_config_file(home: Path, data: dict) -> None:
    """Replace ``<home>/config.json`` atomically, mode 0600, keys in the given order."""

    # Imported here: storage imports this module, and config stays the leaf.
    from app.storage import atomic_write_bytes

    encoded = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    atomic_write_bytes(home / CONFIG_FILENAME, encoded)


# Converter settings in config.json: a bad or missing value falls back to the default, so a
# conversion never fails on a setting; a save is validated, then replaced atomically.
def _read_setting[T](home: Path, key: str, ok: Callable[[object], bool], default: T) -> T:
    try:
        value = read_config_file(home).get(key)
    except ValueError:
        return default
    return value if ok(value) else default


def _save_setting(home: Path, key: str, value: object, ok: Callable[[object], bool], refused: str) -> None:
    if not ok(value):
        raise ValueError(refused[:1].upper() + refused[1:])
    data = read_config_file(home)
    data[key] = value
    write_config_file(home, data)


# The document converter's Docling PDF step may take at most this long (U3 A1.5; both OSes).
CONVERSION_MINUTES_KEY = "longest_conversion_minutes"
CONVERSION_MINUTES_DEFAULT = 30  # the fixed cap before U3 (doc_convert.MAX_SECONDS)
CONVERSION_MINUTES_MIN = 5
CONVERSION_MINUTES_MAX = 480
CONVERSION_MINUTES_REFUSED = (
    f"longest conversion must be a whole number of minutes from {CONVERSION_MINUTES_MIN} to {CONVERSION_MINUTES_MAX}"
)


def _conversion_minutes_ok(value: object) -> bool:
    return (type(value) is int  # not bool, not float
            and CONVERSION_MINUTES_MIN <= value <= CONVERSION_MINUTES_MAX)


def read_longest_conversion_minutes(home: Path) -> int:
    """The saved limit; the default when absent, out of range or config.json is unreadable
    (a conversion never fails on this; the Settings page shows what applies)."""

    return _read_setting(home, CONVERSION_MINUTES_KEY, _conversion_minutes_ok, CONVERSION_MINUTES_DEFAULT)


def longest_conversion_seconds(home: Path) -> int:
    return read_longest_conversion_minutes(home) * 60


def save_longest_conversion_minutes(home: Path, minutes: object) -> None:
    """Validate, then replace the config.json entry atomically (other keys kept)."""

    _save_setting(home, CONVERSION_MINUTES_KEY, minutes, _conversion_minutes_ok, CONVERSION_MINUTES_REFUSED)


# How many workflow turns (CLI processes) may run at once (workflow design, R8).
WORKFLOW_POOLS_KEY = "workflow_pools"
WORKFLOW_POOLS_DEFAULT = {"global": 2, "project": 1}
WORKFLOW_POOL_MAX = 16
WORKFLOW_POOLS_REFUSED = (
    f"workflow limits must be whole numbers from 1 to {WORKFLOW_POOL_MAX}, and a project's limit cannot be above "
    "the limit for all projects"
)


def _workflow_pools_ok(value: object) -> bool:
    return (isinstance(value, dict) and set(value) == set(WORKFLOW_POOLS_DEFAULT)
            and all(type(item) is int and 1 <= item <= WORKFLOW_POOL_MAX for item in value.values())
            and value["project"] <= value["global"])


def read_workflow_pools(home: Path) -> tuple[int, int]:
    """(all projects, one project); the defaults when absent, invalid or unreadable."""

    pools = _read_setting(home, WORKFLOW_POOLS_KEY, _workflow_pools_ok, WORKFLOW_POOLS_DEFAULT)
    return pools["global"], pools["project"]


def save_workflow_pools(home: Path, total: object, project: object) -> None:
    _save_setting(home, WORKFLOW_POOLS_KEY, {"global": total, "project": project}, _workflow_pools_ok,
                  WORKFLOW_POOLS_REFUSED)


# Which channel agents' requests use, per provider (MCP design, amendment 2026-12-17 M4).
REQUEST_CHANNELS_KEY = "request_channels"
REQUEST_CHANNEL_PROVIDERS = ("claude", "codex")
REQUEST_CHANNEL_VALUES = ("files", "mcp")
REQUEST_CHANNELS_DEFAULT = {"claude": "files", "codex": "mcp"}
REQUEST_CHANNELS_REFUSED = "request channels must be files or mcp, for claude and codex"


def _request_channels_ok(value: object) -> bool:
    return (isinstance(value, dict) and set(value) <= set(REQUEST_CHANNEL_PROVIDERS)
            and all(item in REQUEST_CHANNEL_VALUES for item in value.values()))


def read_request_channels(home: Path) -> dict[str, str]:
    """The saved choice over the defaults; the defaults when absent, invalid or unreadable."""

    return {**REQUEST_CHANNELS_DEFAULT, **_read_setting(home, REQUEST_CHANNELS_KEY, _request_channels_ok, {})}


def save_request_channels(home: Path, channels: dict[str, str]) -> None:
    _save_setting(home, REQUEST_CHANNELS_KEY, dict(channels), _request_channels_ok, REQUEST_CHANNELS_REFUSED)


# Who reads a web page first for a Pi agent; the other one is asked when that fails (PW, user 2027-01-01).
WEB_PAGES_KEY = "web_pages_first"
WEB_PAGES_FIRST = {"direct": "This Mac first, then Exa", "exa": "Exa first, then this Mac"}
WEB_PAGES_REFUSED = "choose who reads web pages first: this Mac or Exa"


def _web_pages_ok(value: object) -> bool:
    return isinstance(value, str) and value in WEB_PAGES_FIRST


def read_web_pages_first(home: Path) -> str:
    return _read_setting(home, WEB_PAGES_KEY, _web_pages_ok, "direct")


def save_web_pages_first(home: Path, first: object) -> None:
    _save_setting(home, WEB_PAGES_KEY, first, _web_pages_ok, WEB_PAGES_REFUSED)


# The converter's memory cap (U3 A2.2, user decision M4): config.json only, no Settings field.
# Measured peaks with batches of 1 stay under the default (AGENTS.md "Known figures").
CONVERTER_MEMORY_KEY = "converter_memory_limit_gib"
CONVERTER_MEMORY_DEFAULT_GIB = 4
CONVERTER_MEMORY_MIN_GIB = 2  # one PDF page alone peaks near 1.2 GiB
CONVERTER_MEMORY_MAX_GIB = 256


def read_converter_memory_limit_bytes(home: Path) -> int:
    """The saved cap in bytes; the default when absent, not a whole number of GiB in range,
    or config.json is unreadable (a conversion never fails on this)."""

    def ok(value: object) -> bool:
        return type(value) is int and CONVERTER_MEMORY_MIN_GIB <= value <= CONVERTER_MEMORY_MAX_GIB

    return _read_setting(home, CONVERTER_MEMORY_KEY, ok, CONVERTER_MEMORY_DEFAULT_GIB) * 1024**3


# Which device Docling's PDF layout and table models run on (U3 A2.3, user decision M2):
# Settings → Converter, both OSes, default CPU (less memory). "gpu" is Docling's "auto" (MPS)
# on macOS; Linux's torch wheels are CPU-only, so Linux always runs on the CPU.
CONVERTER_DEVICE_KEY = "converter_device"
CONVERTER_DEVICES = ("cpu", "gpu")
CONVERTER_DEVICE_DEFAULT = "cpu"
CONVERTER_DEVICE_REFUSED = "converter device must be CPU or GPU"


def _device_ok(value: object) -> bool:
    return value in CONVERTER_DEVICES


def read_converter_device(home: Path) -> str:
    """The saved device; the default when absent, unknown or config.json is unreadable."""

    return _read_setting(home, CONVERTER_DEVICE_KEY, _device_ok, CONVERTER_DEVICE_DEFAULT)


def save_converter_device(home: Path, device: object) -> None:
    """Validate, then replace the config.json entry atomically (other keys kept)."""

    _save_setting(home, CONVERTER_DEVICE_KEY, device, _device_ok, CONVERTER_DEVICE_REFUSED)


def _config_file_list(home: Path, key: str) -> list[str]:
    """Read one string list from ``<home>/config.json``, if that file exists."""

    entries = read_config_file(home).get(key, [])
    if not isinstance(entries, list) or any(
        type(item) is not str for item in entries
    ):
        raise ValueError(f"{home / CONFIG_FILENAME} {key} must be a list of strings")
    return entries


UNSANDBOXED_PROVIDERS_KEY = "unsandboxed_providers"
UNSANDBOXED_CONVERTER_KEY = "unsandboxed_converter"
UNSANDBOXED_IMAGES_KEY = "unsandboxed_images"
SANDBOX_SWITCH_PROVIDERS = ("codex",)  # Claude's research turns have no shell (design D6)


def unsandboxed_providers(home: Path) -> tuple[str, ...]:
    """Providers whose sandbox is off on Linux (sandbox-off design); empty by default."""

    where = f"{home / CONFIG_FILENAME} {UNSANDBOXED_PROVIDERS_KEY}"
    value = read_config_file(home).get(UNSANDBOXED_PROVIDERS_KEY, [])
    if not isinstance(value, list) or any(type(item) is not str for item in value):
        raise ValueError(f"{where} must be a list of provider names")
    seen: list[str] = []
    for name in value:
        if name == "claude":
            raise ValueError(f"{where}: 'claude' needs no sandbox switch (its research turns have no shell)")
        if name not in SANDBOX_SWITCH_PROVIDERS:
            raise ValueError(f"{where}: unknown provider {name!r} (use codex)")
        if name in seen:
            raise ValueError(f"{where} lists {name!r} twice")
        seen.append(name)
    return tuple(seen)


def unsandboxed_converter(home: Path) -> bool:
    value = read_config_file(home).get(UNSANDBOXED_CONVERTER_KEY, False)
    if type(value) is not bool:
        raise ValueError(f"{home / CONFIG_FILENAME} {UNSANDBOXED_CONVERTER_KEY} must be true or false")
    return value


def unsandboxed_images(home: Path) -> bool:
    """Ubuntu U4 (D6): image conversion without bubblewrap; Linux only, local-only."""

    value = read_config_file(home).get(UNSANDBOXED_IMAGES_KEY, False)
    if type(value) is not bool:
        raise ValueError(f"{home / CONFIG_FILENAME} {UNSANDBOXED_IMAGES_KEY} must be true or false")
    return value


def _guidance_presets(home: Path) -> tuple[GuidancePreset, ...]:
    data = read_config_file(home)
    if "guidance_presets" not in data:
        return ()
    try:
        return parse_guidance_presets(data["guidance_presets"])
    except ValueError as exc:
        raise ValueError(f"{home / CONFIG_FILENAME} {exc}") from exc


def _access_list(home: Path, *, variable: str, key: str) -> list[str]:
    raw = os.environ.get(variable)
    if raw is None:
        # A blank entry in a JSON list is garbage an operator typed, not a
        # separator artifact, so only the split path drops empties.
        return _config_file_list(home, key)
    # The variable replaces the file rather than adding to it, so one command
    # line fully describes what a given run will accept.
    return [entry for entry in raw.split(",") if entry.strip()]


def _allowed_hosts(home: Path) -> tuple[str, ...]:
    from app.security import normalize_allowed_host

    return tuple(
        normalize_allowed_host(entry)
        for entry in _access_list(
            home,
            variable="DELIBRA_ALLOWED_HOSTS",
            key="allowed_hosts",
        )
    )


def _allowed_clients(home: Path) -> tuple[str, ...]:
    from app.security import normalize_allowed_client

    return tuple(
        normalize_allowed_client(entry)
        for entry in _access_list(
            home,
            variable="DELIBRA_ALLOWED_CLIENTS",
            key="allowed_clients",
        )
    )


@dataclass(frozen=True)
class Settings:
    home: Path
    run_timeout: int = 900
    max_run_timeout: int = 14_400
    stdout_line_limit: int = 12 * MIB
    captured_output_limit: int = 10 * MIB
    stderr_tail_limit: int = 8 * 1024
    replay_limit: int = 5 * MIB
    stateless_history_limit: int = 2 * MIB
    stateless_round_limit: int = 20
    request_body_limit: int = 2 * MIB
    # Host authorities and CIDR ranges accepted beyond localhost and loopback
    # addresses, which are always accepted. Empty accepts only those Host
    # values even when the server binds 0.0.0.0; peer access is separate.
    allowed_hosts: tuple[str, ...] = ()
    # Non-loopback peer addresses and CIDR ranges permitted to connect. Loopback
    # is always accepted. Empty leaves non-loopback access to the bind address.
    allowed_clients: tuple[str, ...] = ()
    # Named guidance sets for Settings -> Coding; config.json or the Settings page only.
    guidance_presets: tuple[GuidancePreset, ...] = ()
    unsandboxed_providers: tuple[str, ...] = ()
    unsandboxed_converter: bool = False
    unsandboxed_images: bool = False
    # DELIBRA_LOG_LEVEL as given; app/log_setup.py resolves it, falling back to INFO.
    log_level: str | None = None
    file_view_limit: int = 512 * 1024
    image_max_bytes: int = 150_000_000
    image_cache_bytes: int = 1_000_000_000
    auto_resume_drain_seconds: int = 30
    auto_turn_retries: int = 2
    auto_retry_backoff_seconds: int = 5
    # Quota thresholds are stated as *remaining* capacity, matching
    # modifications.md:4; policy compares them strictly.
    usage_warn_remaining_percent: int = 20
    usage_pause_remaining_percent: int = 8
    usage_weekly_pause_remaining_percent: int = 3
    # The badge's idle interval, and the tighter one it switches to while any
    # live window sits below the warning threshold.
    usage_poll_seconds: int = 1800
    usage_low_quota_poll_seconds: int = 300
    usage_staleness_seconds: int = 1800
    # Reading the account's live quota costs a `codex app-server` subprocess and
    # 1-2 seconds, so it is bounded at both ends: one handshake may not hang,
    # and a badge poll may not respawn the process a minute.
    codex_app_server_timeout_seconds: int = 15
    codex_quota_refresh_seconds: int = 300
    codex_rollout_scan_limit: int = 200
    codex_rollout_read_limit: int = 4 * MIB
    # Compaction reads every unretired round at once, and its summary is
    # mandatory in every later prompt, so both ends are bounded explicitly.
    compact_input_limit: int = 2 * MIB
    compact_output_limit: int = 256 * 1024
    # Auto compaction has its own budgets: it summarizes the Auto record's own
    # material into a prompt section, not a session's staged history.
    auto_compact_input_limit: int = 2 * MIB
    auto_compact_output_limit: int = 256 * 1024
    auto_compact_min_output: int = 4 * 1024
    auto_compact_max_failures: int = 3
    # A percentage of the Auto prompt's *byte* budget, never of a provider
    # token window; a per-run policy overrides it.
    auto_context_trigger_percent: int = 70
    # The agent-facing questions view (app/questions.py); over it, the oldest
    # questions leave the view but stay in the history.
    auto_questions_view_limit: int = 96 * 1024

    def __post_init__(self) -> None:
        # Imported here and not at module scope: security pulls in storage and
        # models, and config is the leaf every one of them may import.
        from app.security import normalize_allowed_client, normalize_allowed_host

        for entry in self.allowed_hosts:
            normalize_allowed_host(entry)
        for entry in self.allowed_clients:
            normalize_allowed_client(entry)
        if self.max_run_timeout < self.run_timeout:
            raise ValueError(
                "DELIBRA_MAX_RUN_TIMEOUT must be at least DELIBRA_RUN_TIMEOUT"
            )
        if self.usage_pause_remaining_percent >= self.usage_warn_remaining_percent:
            raise ValueError(
                "DELIBRA_USAGE_PAUSE_REMAINING_PERCENT must be below "
                "DELIBRA_USAGE_WARN_REMAINING_PERCENT"
            )
        if self.usage_low_quota_poll_seconds > self.usage_poll_seconds:
            raise ValueError(
                "DELIBRA_USAGE_LOW_QUOTA_POLL_SECONDS must not exceed "
                "DELIBRA_USAGE_POLL_SECONDS"
            )

    @property
    def codex_home(self) -> Path:
        return self.home / "codex-home"

    @property
    def code_tmp_root(self) -> Path:
        return self.home / "code-tmp"

    @property
    def image_cache_root(self) -> Path:
        return self.home / "cache" / "images"

    @property
    def image_scratch_root(self) -> Path:
        return self.home / "image-scratch"

    @property
    def effective_compact_output_limit(self) -> int:
        """The largest summary that can still be staged into every later turn.

        The summary is charged before any round and is never dropped, so it may
        claim at most half the stateless budget. Clamped rather than validated
        on construction: lowering only ``stateless_history_limit`` is a
        reasonable thing to do, and it should not refuse to start.
        """

        return max(1, min(self.compact_output_limit, self.stateless_history_limit // 2))

    @property
    def effective_auto_compact_output_limit(self) -> int:
        """The largest Auto summary that can still be a mandatory prompt section.

        Clamped for the same reason as ``effective_compact_output_limit``: the
        cross-field invariant is real, but lowering only the prompt limit must
        not refuse to start the app. The per-attempt ``max_summary`` in 7e is
        tighter still, because it also charges topic, preparations and framing.
        """

        return max(
            1,
            min(self.auto_compact_output_limit, self.stateless_history_limit // 2),
        )

    @property
    def effective_auto_compact_min_output(self) -> int:
        """The smallest summary worth paying a provider for.

        Never above the budget it is compared against: that combination would
        skip every compaction while reporting "no headroom", blaming the run's
        content for a configuration mistake.
        """

        return min(
            self.auto_compact_min_output,
            self.effective_auto_compact_output_limit,
        )

    @property
    def effective_auto_compact_input_limit(self) -> int:
        """How much unretired material one compaction may read.

        Bounded by the prompt limit: reading more than a prompt could ever hold
        cannot help, since the summary must fit that same budget afterwards.
        """

        return max(
            1,
            min(self.auto_compact_input_limit, self.stateless_history_limit),
        )

    @classmethod
    def from_env(cls) -> "Settings":
        home = Path(
            os.environ.get("DELIBRA_HOME", str(Path.home() / ".delibra"))
        ).expanduser()
        from app import platform_support

        providers = unsandboxed_providers(home)
        converter = unsandboxed_converter(home)
        images = unsandboxed_images(home)
        # Superseded access lists and environment overrides must not prevent local-only startup.
        local_only = (bool(providers) or converter or images) and platform_support.current_system().startswith("linux")
        return cls(
            home=home,
            allowed_hosts=() if local_only else _allowed_hosts(home),
            allowed_clients=("127.0.0.1/32",) if local_only else _allowed_clients(home),
            guidance_presets=_guidance_presets(home),
            unsandboxed_providers=providers,
            unsandboxed_converter=converter,
            unsandboxed_images=images,
            log_level=os.environ.get("DELIBRA_LOG_LEVEL") or None,
            run_timeout=_integer("DELIBRA_RUN_TIMEOUT", 900),
            max_run_timeout=_integer("DELIBRA_MAX_RUN_TIMEOUT", 14_400),
            stdout_line_limit=_integer("DELIBRA_STDOUT_LINE_LIMIT", 12 * MIB),
            captured_output_limit=_integer("DELIBRA_OUTPUT_LIMIT", 10 * MIB),
            stderr_tail_limit=_integer("DELIBRA_STDERR_TAIL_LIMIT", 8 * 1024),
            replay_limit=_integer("DELIBRA_REPLAY_LIMIT", 5 * MIB),
            stateless_history_limit=_integer(
                "DELIBRA_STATELESS_HISTORY_LIMIT", 2 * MIB
            ),
            stateless_round_limit=_integer("DELIBRA_STATELESS_ROUND_LIMIT", 20),
            request_body_limit=_integer("DELIBRA_REQUEST_BODY_LIMIT", 2 * MIB),
            file_view_limit=_integer("DELIBRA_FILE_VIEW_LIMIT", 512 * 1024),
            image_max_bytes=_integer("DELIBRA_IMAGE_MAX_BYTES", 150_000_000),
            image_cache_bytes=_integer("DELIBRA_IMAGE_CACHE_BYTES", 1_000_000_000),
            auto_resume_drain_seconds=_integer(
                "DELIBRA_AUTO_RESUME_DRAIN_SECONDS",
                30,
                minimum=1,
                maximum=300,
            ),
            # Zero disables retry, so this is the one setting whose minimum is 0.
            auto_turn_retries=_integer(
                "DELIBRA_AUTO_TURN_RETRIES",
                2,
                minimum=0,
                maximum=10,
            ),
            auto_retry_backoff_seconds=_integer(
                "DELIBRA_AUTO_RETRY_BACKOFF_SECONDS",
                5,
                minimum=1,
                maximum=300,
            ),
            usage_warn_remaining_percent=_integer(
                "DELIBRA_USAGE_WARN_REMAINING_PERCENT",
                20,
                minimum=0,
                maximum=100,
            ),
            usage_pause_remaining_percent=_integer(
                "DELIBRA_USAGE_PAUSE_REMAINING_PERCENT",
                8,
                minimum=0,
                maximum=100,
            ),
            usage_weekly_pause_remaining_percent=_integer(
                "DELIBRA_USAGE_WEEKLY_PAUSE_REMAINING_PERCENT",
                3,
                minimum=0,
                maximum=100,
            ),
            usage_poll_seconds=_integer(
                "DELIBRA_USAGE_POLL_SECONDS",
                1_800,
                minimum=10,
                maximum=3_600,
            ),
            usage_low_quota_poll_seconds=_integer(
                "DELIBRA_USAGE_LOW_QUOTA_POLL_SECONDS",
                300,
                minimum=10,
                maximum=3_600,
            ),
            usage_staleness_seconds=_integer(
                "DELIBRA_USAGE_STALENESS_SECONDS",
                1800,
                minimum=60,
                maximum=86_400,
            ),
            codex_app_server_timeout_seconds=_integer(
                "DELIBRA_CODEX_APP_SERVER_TIMEOUT_SECONDS",
                15,
                minimum=1,
                maximum=120,
            ),
            codex_quota_refresh_seconds=_integer(
                "DELIBRA_CODEX_QUOTA_REFRESH_SECONDS",
                300,
                minimum=30,
                maximum=3_600,
            ),
            codex_rollout_scan_limit=_integer(
                "DELIBRA_CODEX_ROLLOUT_SCAN_LIMIT",
                200,
                minimum=1,
                maximum=5_000,
            ),
            codex_rollout_read_limit=_integer(
                "DELIBRA_CODEX_ROLLOUT_READ_LIMIT",
                4 * MIB,
                minimum=64 * 1024,
                maximum=64 * MIB,
            ),
            compact_input_limit=_integer(
                "DELIBRA_COMPACT_INPUT_LIMIT",
                2 * MIB,
                minimum=1,
                maximum=64 * MIB,
            ),
            compact_output_limit=_integer(
                "DELIBRA_COMPACT_OUTPUT_LIMIT",
                256 * 1024,
                minimum=1,
                maximum=64 * MIB,
            ),
            auto_compact_input_limit=_integer(
                "DELIBRA_AUTO_COMPACT_INPUT_LIMIT",
                2 * MIB,
                minimum=1,
                maximum=64 * MIB,
            ),
            auto_compact_output_limit=_integer(
                "DELIBRA_AUTO_COMPACT_OUTPUT_LIMIT",
                256 * 1024,
                minimum=1,
                maximum=64 * MIB,
            ),
            auto_compact_min_output=_integer(
                "DELIBRA_AUTO_COMPACT_MIN_OUTPUT",
                4 * 1024,
                minimum=1,
                maximum=64 * MIB,
            ),
            auto_compact_max_failures=_integer(
                "DELIBRA_AUTO_COMPACT_MAX_FAILURES",
                3,
                minimum=1,
                maximum=10,
            ),
            auto_context_trigger_percent=_integer(
                "DELIBRA_AUTO_CONTEXT_TRIGGER_PERCENT",
                70,
                minimum=10,
                maximum=95,
            ),
            auto_questions_view_limit=_integer(
                "DELIBRA_AUTO_QUESTIONS_LIMIT",
                96 * 1024,
                minimum=8 * 1024,
                maximum=MIB,
            ),
        )
