"""A provider token count too large to be real reads as unknown, and never raises.

An integer past Python's 4300-digit limit can be neither printed nor saved as
JSON, and sums of counts just under it cross it, so the bound is far lower:
`TOKEN_COUNT_LIMIT` (2**53), above which no real count lies.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from app.agents.claude import ClaudeAdapter
from app.agents.codex import CodexAdapter
from app.models import (
    TOKEN_COUNT_LIMIT,
    ContextObservation,
    ContextReading,
    TurnUsage,
    total_turn_usage,
)

HUGE = 10**4298  # one digit-limit step below what str() refuses


@pytest.mark.parametrize("count", [TOKEN_COUNT_LIMIT + 1, HUGE])
def test_a_count_past_the_limit_is_unknown(count: int) -> None:
    usage = TurnUsage(input_tokens=count, output_tokens=3)
    reading = ContextReading(
        used_tokens=count, context_window=count, numerator_source="claude_final_assistant"
    )

    assert (usage.input_tokens, usage.output_tokens) == (None, 3)
    assert (reading.used_tokens, reading.context_window) == (None, None)
    json.dumps(usage.to_dict())  # saves


def test_the_limit_itself_is_a_count() -> None:
    assert TurnUsage(input_tokens=TOKEN_COUNT_LIMIT).input_tokens == TOKEN_COUNT_LIMIT


@pytest.mark.parametrize("bad", [-1, True, 1.5, "12"])
def test_a_count_that_is_not_one_still_raises(bad) -> None:
    with pytest.raises(ValueError):
        TurnUsage(input_tokens=bad)


def test_an_auto_total_past_the_limit_is_unknown() -> None:
    total = total_turn_usage(
        [
            TurnUsage(input_tokens=TOKEN_COUNT_LIMIT, output_tokens=1),
            TurnUsage(input_tokens=1, output_tokens=1),
        ]
    )

    assert (total.input_tokens, total.output_tokens) == (None, 2)


def test_claude_occupancy_whose_sum_passes_the_limit_is_unknown_and_the_turn_completes() -> None:
    adapter = ClaudeAdapter()
    assistant = {
        "type": "assistant",
        "message": {
            "model": "claude-sonnet-5",
            "content": [{"type": "text", "text": "hi"}],
            "usage": {
                "input_tokens": TOKEN_COUNT_LIMIT,
                "cache_read_input_tokens": 1,
                "cache_creation_input_tokens": 0,
                "output_tokens": 1,
            },
        },
    }
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "hi",
        "session_id": "s",
        "usage": {"input_tokens": HUGE, "output_tokens": 1},
    }

    events = adapter.parse_line(json.dumps(assistant)) + adapter.parse_line(json.dumps(result))

    kinds = [event.kind for event in events]
    assert "result" in kinds
    for event in events:
        if event.context is not None:
            assert event.context.used_tokens is None
        if event.usage is not None:
            assert event.usage.input_tokens is None


def test_codex_occupancy_whose_sum_passes_the_limit_is_unknown() -> None:
    line = json.dumps(
        {
            "type": "turn.completed",
            "usage": {"input_tokens": TOKEN_COUNT_LIMIT, "output_tokens": TOKEN_COUNT_LIMIT},
        }
    )

    events = CodexAdapter().parse_line(line)

    [billing] = [event.usage for event in events if event.kind == "turn_usage"]
    assert billing.input_tokens == TOKEN_COUNT_LIMIT
    for event in events:
        if event.kind == "context_usage":
            assert event.context.used_tokens is None


def _project_with_saved_observation(tmp_path: Path, used_tokens: int):
    from app.config import Settings
    from app.main import create_app
    from app.models import SessionConfig
    from app.storage import ProjectStore, RegistryStore

    settings = Settings(home=tmp_path / "home")
    (tmp_path / "project").mkdir()
    project = RegistryStore(settings.home).register("Counts", tmp_path / "project")
    store = ProjectStore(project)
    session = SessionConfig(
        id="a" * 32, name="Alpha", agent="claude", model="claude-sonnet-5", effort="low",
        role_instructions="", cli_session_id=None, status="idle",
        created_at="2026-12-10T00:00:00Z",
    )
    store.create_session(session)
    config = store.load_session(session.id)
    config.context_observation = ContextObservation(
        used_tokens=7, context_window=1, numerator_source="claude_final_assistant",
        resolved_model="claude-sonnet-5", round_n=1, observed_at="2026-12-10T00:00:01Z",
    )
    store.save_session(config)
    # As a build before the limit saved it: write the raw count into the file.
    path = next(store.root.rglob("config.json"))
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["context_observation"]["used_tokens"] == 7
    raw["context_observation"]["used_tokens"] = used_tokens
    path.write_text(json.dumps(raw), encoding="utf-8")
    app = create_app(
        settings_override=settings,
        provider_commands={"claude": "/missing/claude", "codex": "/missing/codex"},
    )
    return app, project, store, session


@pytest.mark.parametrize("used_tokens", [10**20, HUGE])
def test_a_session_saved_with_a_huge_count_still_loads_and_renders(
    tmp_path: Path, used_tokens: int
) -> None:
    app, project, store, session = _project_with_saved_observation(tmp_path, used_tokens)

    assert store.load_session(session.id).context_observation.used_tokens is None
    with TestClient(app, base_url="http://localhost") as client:
        prefix = f"/projects/{quote(project.name, safe='')}"
        assert client.get(f"{prefix}/chat").status_code == 200
        assert client.get(prefix).status_code == 200


def test_an_auto_cost_total_past_a_float_is_unknown() -> None:
    # Each 1.7e308 is a finite cost a provider may report; their sum is not.
    total = total_turn_usage(
        [TurnUsage(input_tokens=1, total_cost_usd=1.7e308)] * 2
        + [TurnUsage(input_tokens=1, total_cost_usd=0.5)]
    )

    assert (total.input_tokens, total.total_cost_usd) == (3, None)
