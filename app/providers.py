"""Where the providers behave differently outside their adapters (core restructure, RS-D3).

Behaviour only. Verified versions, defaults and saved settings stay with the code that uses
them. This module imports nothing from the app, so every layer may use it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType


@dataclass(frozen=True)
class ProviderTraits:
    # A turn on Delibra's tools runs without the CLI's own isolation switch: nothing is written
    # before the CLI's start-up report shows it loaded nothing else, and a session whose
    # report was never seen is not resumed. Its files setting also ends a resumed tools chat.
    checks_tools_start: bool = False
    # Extra environment of a turn on Delibra's tools.
    tools_environment: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    # The CLI sources a file before each shell command (CLAUDE_ENV_FILE).
    shell_env_file: bool = False
    # The CLI runs in a home and login of Delibra's own (CODEX_HOME).
    own_home: bool = False
    # Quota and context use are read from the account and that home, not from the turn's output.
    usage_from_home: bool = False
    # Research turns have a shell too, not only turns with code execution.
    research_shell: bool = False
    # It runs on a model server of the user's, inside a sandbox that Delibra writes for each launch: a turn waits for a
    # place on that server, and starts only with a passed test. It repeats failed requests itself, and it has no quota
    # or login, so none of its errors is repeated by Delibra or stops a run for quota.
    model_server: bool = False


PROVIDERS: Mapping[str, ProviderTraits] = MappingProxyType({
    "claude": ProviderTraits(
        checks_tools_start=True,
        # Spike 2026-12-09: without --safe-mode, auto memory loads the user's real memory
        # folder, and --setting-sources "" does not stop it.
        tools_environment=MappingProxyType({"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}),
        shell_env_file=True,
    ),
    "codex": ProviderTraits(own_home=True, usage_from_home=True, research_shell=True),
    "pi": ProviderTraits(model_server=True),
})
_NO_TRAITS = ProviderTraits()


def traits(provider: str) -> ProviderTraits:
    """A name without an entry has none of these behaviours; a new provider must add its own entry."""

    return PROVIDERS.get(provider, _NO_TRAITS)
