"""Code execution per agent (design 2026-11-24): default roots and effective scope."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from app.coding import CodingPolicy, CodingPolicyError, normalize_network_allowlist
from app.config import read_config_file, write_config_file
from app.models import CheckBlock, SessionConfig
from app.nested_private import CheckFailure
from app.project_git import GitReserved, ReservedPath, git_reserved
from app.prompts import CODE_REQUESTS, Prompts
from app.storage import (
    RESERVED_SHARED_ROOTS,
    ConflictError,
    ProjectStore,
    StorageError,
    merge_writable_roots,
    normalize_code_grants,
    normalize_writable_roots,
    path_overlaps,
    resolve_project_entry,
    utc_now,
    writable_root_parts,
)

BUILT_IN_DEFAULT_ROOTS = (
    "tmp", "spike", "tests", "docs", ".plans", "build", "dist", "out", "config", "app",
    "scripts", "tools", "graphify-out", "data", "outputs", "figures", "notebooks",
    "analysis", ".gitignore", "THIRD_PARTY_NOTICES.md", "Makefile", "pyproject.toml",
    "requirements.txt", "requirements-dev.txt", "requirements.lock", "pytest.ini",
    "recommends.md", "implements.md", "modifications.md",
)
# Never a default root: these change how tools, CI or agents behave, so each
# needs an agent request the user approves (P2). Compared case-insensitively.
REQUEST_ONLY = frozenset({
    ".env", ".envrc", ".github", ".vscode", ".idea", ".devcontainer",
    ".pre-commit-config.yaml", "pip.conf", ".npmrc", ".pypirc", ".claude", ".codex",
    ".mcp.json", "claude.md", "agents.md", "gemini.md", ".cursor",
    # Git hook managers: what they hold runs as the user on their commits.
    ".husky", ".githooks",
})
# Name prefixes, casefolded: `.env.local`; lefthook's lefthook.yml, .lefthook.toml,
# lefthook-local.yml, .lefthook/ and .lefthook-local/ (scripts); simple-git-hooks'
# simple-git-hooks.json and .simple-git-hooks.cjs.
REQUEST_ONLY_PREFIXES = (".env.", "lefthook.", "lefthook-local.", ".lefthook", "simple-git-hooks.",
                         ".simple-git-hooks.")
CONFIG_KEY = "code_execution_roots"
GIT_UNREADABLE = ("The repository's git configuration could not be read, so its hooks folder and included "
                  "config files are unknown; write requests wait for you instead of being approved automatically")
# Spike outcomes (P1a Task 5.5, spike/FINDINGS.md 2026-11-24): both CLIs enforce a
# single-file write grant, and Codex accepts `exec resume` with the permission profile.
FILE_ROOTS_SUPPORTED = {"claude": True, "codex": True}
CODEX_RESUME_WITH_PROFILE = True
# P2 Task 0 (spike/FINDINGS.md 2026-12-02): a native resume applies a grown sandbox
# (one more write root) on both CLIs, so a chat continuation keeps the session.
CLAUDE_RESUME_NEW_SANDBOX = True
CODEX_RESUME_NEW_SANDBOX = True
RESUME_NEW_SANDBOX = {"claude": CLAUDE_RESUME_NEW_SANDBOX, "codex": CODEX_RESUME_NEW_SANDBOX}
# Guidance files sit beside the code-execution skills, read by the agent, never
# pasted into the system prompt (a changed one may not apply on native resume).
GUIDANCE_DIR = "guidance"


def files_supported(agent: str) -> bool:
    return FILE_ROOTS_SUPPORTED.get(agent, False)


def guidance_entries(files: Sequence[tuple[str, bytes]]) -> list[tuple[str, bytes]]:
    """Skills-folder destinations for guidance files, numbered so names never clash."""

    return [
        (f"{GUIDANCE_DIR}/{number:02d}-{Path(path).name}", body)
        for number, (path, body) in enumerate(files, 1)
    ]


def guidance_note(folder: Path) -> str:
    return f"Read the files in {folder} before acting; they are guidance from the user."


def _request_only_name(name: str) -> bool:
    folded = name.casefold()
    return folded in REQUEST_ONLY or folded.startswith(REQUEST_ONLY_PREFIXES)


def request_only(relative_path: str) -> bool:
    return _request_only_name(writable_root_parts(relative_path)[0])


def sensitive_name(relative_path: str) -> str | None:
    """The request-only name anywhere in the path (casefolded), or None. Only flags and
    highlights use it; what is grantable follows `request_only` (first component)."""

    for part in relative_path.split("/"):
        if _request_only_name(part):
            return part.casefold()
    return None


def normalize_code_roots(values: object) -> list[str]:
    roots = normalize_writable_roots(values)
    for root in roots:
        if writable_root_parts(root)[0].casefold() in RESERVED_SHARED_ROOTS:
            raise StorageError(f"{root!r} can never be writable")
        if request_only(root):
            raise StorageError(f"{root!r} needs an agent request; it cannot be a default root")
    return roots


def normalize_env_folder(value: str) -> str | None:
    """The Environment folder field: None (empty) means detect; otherwise a
    project-relative path under the writable-roots rules, never request-only."""

    text = value.strip()
    if not text:
        return None
    if text.startswith(("/", "~")):
        raise StorageError("Environment folder must be relative to the project")
    folder = "/".join(writable_root_parts(text))
    if request_only(folder):
        raise StorageError(f"{folder!r} cannot be the environment folder")
    return folder


def _inside(path: str, folder: str) -> bool:
    path, folder = path.casefold(), folder.casefold()
    return path == folder or path.startswith(folder + "/")


def folder_conflict(policy: CodingPolicy) -> str | None:
    """Downloads (and their converted Markdown) never go into the environment
    folder, and the environment never sits inside the download folder."""

    env, downloads = policy.env.dir, policy.downloads.folder
    if _inside(downloads, env) or _inside(env, downloads):
        return f"the download folder {downloads!r} and the environment folder {env!r} must not overlap"
    return None


LAN_CONFIG_KEY = "lan_code_execution"


def lan_code_execution_allowed(home: Path) -> bool:
    """Whether allowed LAN clients may run agents with code execution (R1-LAN-OPTIN).
    Off unless config.json holds exactly `true`; an unreadable file means off."""

    try:
        return read_config_file(home).get(LAN_CONFIG_KEY) is True
    except ValueError:
        return False


def set_lan_code_execution(home: Path, enabled: bool) -> None:
    data = read_config_file(home)
    data[LAN_CONFIG_KEY] = enabled
    write_config_file(home, data)


def global_code_roots(home: Path) -> list[str]:
    values = read_config_file(home).get(CONFIG_KEY)
    return normalize_code_roots(list(BUILT_IN_DEFAULT_ROOTS) if values is None else values)


def set_global_code_roots(home: Path, values: object) -> list[str]:
    roots = normalize_code_roots(values)
    data = read_config_file(home)
    data[CONFIG_KEY] = roots
    write_config_file(home, data)
    return roots


def reset_global_code_roots(home: Path) -> None:
    """Back to the built-in list: the key is removed (absent means built-in)."""

    data = read_config_file(home)
    if data.pop(CONFIG_KEY, None) is not None:
        write_config_file(home, data)


def global_code_roots_view(home: Path) -> tuple[str, bool]:
    """(the list as text, whether it is the user's own) for the Settings page."""

    custom = read_config_file(home).get(CONFIG_KEY) is not None
    return "\n".join(global_code_roots(home)), custom


class AgentBlocked(ConflictError):
    """The agent's turns are refused until the user clears its folder check (fail closed)."""

    def __init__(self, name: str, block: CheckBlock, *, code_execution: bool) -> None:
        super().__init__(check_block_message(name, block, code_execution=code_execution))
        self.block = block
        self.pause_reason = check_block_pause(name, block, code_execution=code_execution)


def check_block_message(name: str, block: CheckBlock, *, code_execution: bool) -> str:
    what = "Code execution" if code_execution else "Turns"
    others = f" and {block.others} more" if block.others else ""
    return (f"{what} blocked for {name}: Delibra could not finish checking {block.root}{others} "
            f"({block.reason}). Look there for new .git or .delibra entries and folders git would "
            "open as a repository, then allow turns again in the agent's settings on this machine.")


def check_block_pause(name: str, block: CheckBlock, *, code_execution: bool) -> str:
    """An Auto run's pause reason; the run's status names the details and the control."""

    what = "code execution" if code_execution else "turns"
    others = f" and {block.others} more" if block.others else ""
    return f"paused: {name}'s {what} blocked: Delibra could not finish checking {block.root}{others}"


def block_from_failures(failures: Sequence[CheckFailure]) -> CheckBlock:
    first = failures[0]
    return CheckBlock(first.root, first.reason, utc_now(), others=len(failures) - 1)


class CodeExecutionLocalOnly(StorageError):
    """A network client asked for a turn of an agent with code execution (403)."""


@dataclass(frozen=True)
class CodeScope:
    dirs: tuple[Path, ...]
    files: tuple[Path, ...]
    missing: tuple[str, ...]
    # Default roots and grants not granted this turn, each with its reason (a
    # symlink, for example); the turn shows them as warnings.
    skipped: tuple[str, ...] = ()
    # Whole warnings for the turn: an explicit root left out, git unreadable.
    warnings: tuple[str, ...] = ()


def _reserved_note(reserved_path: ReservedPath) -> str:
    return f"holds {reserved_path.reason} ({reserved_path.path}); never writable"


def code_scope(
    store: ProjectStore, config: SessionConfig, global_roots: list[str], *, reserved: GitReserved | None = None,
) -> CodeScope:
    """Project and agent roots (directories, as for every agent) plus the
    code-execution defaults that exist now; missing defaults are only listed.
    Nothing that holds what git runs as the user (`reserved`; read here when None,
    blocking) is writable: an explicit root over it is left out with a warning."""

    if reserved is None:
        reserved = git_reserved(store.project_path)
    override = store.code_roots_override()
    defaults = global_roots if override is None else override
    dirs: list[Path] = []
    warnings: list[str] = []
    if reserved.unreadable is not None:
        warnings.append(f"{GIT_UNREADABLE} ({reserved.unreadable})")
    for path in store.resolve_session_writable_roots(config.id):
        relative = path.relative_to(store.project_path).as_posix() if path.is_relative_to(store.project_path) else None
        found = reserved.overlapping(relative) if relative is not None else None
        if found is not None:
            # User decision (review round 2): skipped for code execution, the turn still runs.
            warnings.append(f"Writable root {relative} is not writable in code-execution turns: "
                            f"it {_reserved_note(found)}")
            continue
        dirs.append(path)
    files: list[Path] = []
    missing: list[str] = []
    covered = [path.as_posix() for path in dirs]
    skipped: list[str] = []
    for relative in merge_writable_roots(defaults, []):
        if writable_root_parts(relative)[0].casefold() in RESERVED_SHARED_ROOTS or request_only(relative):
            continue  # defence in depth: a hand-edited list never grants these (R1-R9)
        if (found := reserved.overlapping(relative)) is not None:
            skipped.append(f"{relative}: {_reserved_note(found)}")
            continue
        try:
            found = resolve_project_entry(store.project_path, relative)
        except StorageError as exc:
            # A default root is skipped like a missing one; an explicit project
            # or agent root still refuses the turn (user decision, review round 1).
            skipped.append(f"{relative}: {exc}")
            continue
        if found is None:
            missing.append(relative)
            continue
        path, kind = found
        text = path.as_posix()
        if any(text == root or text.startswith(root + "/") for root in covered):
            continue
        (dirs if kind == "dir" else files).append(path)
    # Always writable, so `pip install` works (design, Python environment).
    policy = store.coding_policy()
    env = resolve_project_entry(store.project_path, policy.env.dir)
    if env is not None and env[1] == "dir" and env[0] not in dirs:
        dirs.append(env[0])
    for relative in [*policy.code_grants, *config.code_grants]:
        _add_grant(store.project_path, relative, config.agent, dirs, files, missing, skipped, reserved)
    return CodeScope(tuple(sorted(set(dirs))), tuple(sorted(set(files))), tuple(missing), tuple(skipped),
                     tuple(warnings))


def _add_grant(
    project: Path, relative: str, agent: str,
    dirs: list[Path], files: list[Path], missing: list[str], skipped: list[str], reserved: GitReserved,
) -> None:
    """An approved grant (P2): never created here (approval created it); one that is
    gone is only listed, and a hand-edited one that could never be granted is skipped."""

    try:
        normalize_code_grants([relative], reserved=reserved.folders)
        found = resolve_project_entry(project, relative)
    except StorageError as exc:
        skipped.append(f"{relative}: {exc}")
        return
    if found is None:
        missing.append(relative)
        return
    path, kind = found
    if any(path == root or root in path.parents for root in dirs):
        return
    if kind == "file" and not files_supported(agent):
        skipped.append(f"{relative}: single files cannot be granted to {agent} agents")
        return
    (dirs if kind == "dir" else files).append(path)


def effective_hosts(policy: CodingPolicy, config: SessionConfig) -> list[str]:
    """The project network list, then the agent's approved hosts (P2), each once.
    A hand-edited host that the list rules refuse is left out."""

    hosts = list(policy.network_allowlist)
    for host in config.code_hosts:
        try:
            valid = normalize_network_allowlist([host])[0]
        except CodingPolicyError:
            continue
        if valid not in hosts:
            hosts.append(valid)
    return hosts


def code_execution_reason(store: ProjectStore, config: SessionConfig) -> str | None:
    """Why this agent's code execution is not in effect; None when it is (CLI checked elsewhere)."""

    return project_code_reason(store)


def project_code_reason(store: ProjectStore) -> str | None:
    """The project's part of the reason: its switch and its environment."""

    policy = store.coding_policy()
    if not policy.enabled:
        return "the project does not allow code execution"
    if policy.env.status != "ready":
        return "the Python environment is not ready"
    return None


def render_code_execution_note(
    prompts: Prompts, *, project: Path, env: Path, scope: CodeScope, hosts: Sequence[str],
    request_spool: Path, requests_view: Path, commit_spool: Path, commit_results: Path,
) -> str:
    """The Code execution note with every path absolute: the turn's cwd is the
    workspace, so a project-relative name would point inside it (Codex review B1)."""

    roots = ", ".join(str(path) for path in (*scope.dirs, *scope.files))
    return prompts.render(
        "code_execution",
        project=str(project),
        env=str(env),
        roots=roots or "nothing else",
        hosts=", ".join(hosts) or "no hosts",
        requests=CODE_REQUESTS.format(request_spool=request_spool, requests_view=requests_view,
                                      commit_spool=commit_spool, commit_results=commit_results),
    )


def agents_have_code_execution(store: ProjectStore, session_ids: Iterable[str]) -> bool:
    """Whether any of these agents has the code execution flag (deleted ones are skipped)."""

    wanted = set(session_ids)
    return any(session.code_execution for session in store.list_sessions() if session.id in wanted)


def project_has_code_execution(store: ProjectStore) -> bool:
    return any(session.code_execution for session in store.list_sessions())


def code_execution_in_effect(store: ProjectStore, config: SessionConfig) -> bool:
    """The agent's flag, with the project switch on and the environment ready."""

    return config.code_execution and code_execution_reason(store, config) is None
