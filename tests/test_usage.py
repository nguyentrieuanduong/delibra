from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from random import Random

import pytest

import app.usage as usage_module
from app.config import Settings
from app.models import RateLimitObservation, RateLimitReading
from app.usage import USAGE_FORMAT, USAGE_PERSIST_MIN_SECONDS, UsageMonitor, quota_verdict


SETTINGS = Settings(home=Path("/tmp/delibra-usage-test"))
NOW = datetime(2026, 9, 7, 12, 0, tzinfo=timezone.utc)
RESET = NOW + timedelta(hours=2)


def observation(
    *,
    window: str = "five_hour",
    used_percent: float | None = 10.0,
    status: str = "unknown",
    resets_at: datetime | None = RESET,
    observed_at: datetime = NOW,
    provider: str = "codex",
) -> RateLimitObservation:
    return RateLimitObservation(
        provider=provider,
        account_key="default",
        window=window,
        used_percent=used_percent,
        status=status,
        resets_at=resets_at,
        observed_at=observed_at,
        source="codex_rollout_token_count",
    )


def monitor(settings: Settings | None = None, now: datetime = NOW) -> UsageMonitor:
    return UsageMonitor(
        settings=settings or SETTINGS,
        clock=lambda: now,
        persist=False,
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"used_percent": -0.1},
        {"used_percent": 100.1},
        {"used_percent": float("nan")},
        {"used_percent": float("inf")},
        # A valid JSON integer too large for a float must not overflow.
        {"used_percent": 10**400},
        {"used_percent": True},
        {"window": "monthly"},
        {"status": "throttled"},
        {"resets_at": "2026-09-07T14:00:00Z"},
        {"observed_at": datetime(2026, 9, 7, 12, 0)},
    ],
)
def test_malformed_observations_are_rejected(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        observation(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("cost", [10**400, float("nan"), float("inf"), -0.01])
def test_an_unusable_turn_cost_is_rejected_as_a_value_error(cost) -> None:
    from app.models import TurnUsage

    with pytest.raises(ValueError):
        TurnUsage(input_tokens=1, output_tokens=1, total_cost_usd=cost)


def test_remaining_percent_is_derived_and_never_stored() -> None:
    assert observation(used_percent=16.0).remaining_percent == pytest.approx(84.0)
    assert observation(used_percent=None).remaining_percent is None
    assert not hasattr(observation(), "_remaining_percent")


def test_round_trip_preserves_the_utc_instant() -> None:
    original = observation(used_percent=7.0, status="warning")

    assert RateLimitObservation.from_dict(original.to_dict()) == original


def test_a_reading_is_stamped_with_the_account_the_runner_knows() -> None:
    reading = RateLimitReading(
        window="five_hour",
        used_percent=None,
        status="rejected",
        resets_at=RESET,
        source="claude_rate_limit_event",
    )

    stamped = reading.observed(
        provider="claude", account_key="default", observed_at=NOW
    )

    assert stamped.provider == "claude"
    assert stamped.status == "rejected"
    assert stamped.observed_at == NOW


def test_an_older_arrival_cannot_lower_a_recorded_percentage() -> None:
    usage = monitor()
    usage.record(observation(used_percent=60.0, observed_at=NOW))

    usage.record(observation(used_percent=10.0, observed_at=NOW - timedelta(minutes=5)))

    assert usage.report("codex", "five_hour").used_percent == 60.0


def test_a_later_reset_replaces_the_entry_outright() -> None:
    usage = monitor()
    usage.record(observation(used_percent=95.0, status="rejected"))

    usage.record(
        observation(
            used_percent=1.0,
            resets_at=RESET + timedelta(hours=5),
            observed_at=NOW + timedelta(minutes=1),
        )
    )

    current = usage.report("codex", "five_hour")
    assert current.used_percent == 1.0
    assert current.status == "unknown"


def test_an_earlier_reset_is_discarded_however_recently_it_arrived() -> None:
    usage = monitor()
    usage.record(observation(used_percent=40.0))

    usage.record(
        observation(
            used_percent=99.0,
            resets_at=RESET - timedelta(minutes=30),
            observed_at=NOW + timedelta(minutes=10),
        )
    )

    assert usage.report("codex", "five_hour").used_percent == 40.0


def test_a_matching_reset_merges_conservatively() -> None:
    usage = monitor()
    usage.record(observation(used_percent=40.0, status="rejected"))

    usage.record(
        observation(
            used_percent=55.0,
            status="healthy",
            observed_at=NOW + timedelta(minutes=1),
        )
    )

    current = usage.report("codex", "five_hour")
    assert current.used_percent == 55.0
    assert current.status == "rejected"
    assert current.observed_at == NOW + timedelta(minutes=1)


def test_an_observation_without_a_reset_never_rewrites_a_live_expiry() -> None:
    usage = monitor()
    usage.record(observation(used_percent=40.0))

    usage.record(
        observation(
            used_percent=70.0,
            resets_at=None,
            observed_at=NOW + timedelta(minutes=1),
        )
    )

    current = usage.report("codex", "five_hour")
    assert current.resets_at == RESET
    assert current.used_percent == 70.0


def test_a_rejection_after_the_stored_window_closed_starts_a_fresh_entry() -> None:
    # Merging into an already-closed window would report the strongest signal
    # the monitor ever receives as `unknown`, so expiry is applied first.
    usage = monitor(now=RESET + timedelta(minutes=1))
    usage.record(observation(used_percent=40.0))

    usage.record(
        observation(
            used_percent=None,
            status="rejected",
            resets_at=None,
            observed_at=RESET + timedelta(minutes=1),
        )
    )

    current = usage.report("codex", "five_hour")
    assert current.status == "rejected"
    assert current.resets_at is None
    assert current.used_percent is None


def test_an_expired_window_reports_unknown() -> None:
    usage = monitor(now=RESET + timedelta(seconds=1))
    usage.record(observation(observed_at=RESET))

    assert usage.report("codex", "five_hour") is None


def test_a_stale_observation_reports_unknown() -> None:
    usage = monitor(now=NOW + timedelta(seconds=1801))
    usage.record(observation(resets_at=NOW + timedelta(days=2)))

    assert usage.report("codex", "five_hour") is None


def test_an_unobserved_window_reports_unknown() -> None:
    assert monitor().report("codex", "seven_day") is None


def test_windows_and_providers_never_share_an_entry() -> None:
    usage = monitor()
    usage.record(observation(used_percent=90.0, window="five_hour"))
    usage.record(observation(used_percent=10.0, window="seven_day"))
    usage.record(observation(used_percent=1.0, provider="claude"))

    assert usage.report("codex", "five_hour").used_percent == 90.0
    assert usage.report("codex", "seven_day").used_percent == 10.0
    assert usage.report("claude", "five_hour").used_percent == 1.0


@pytest.mark.parametrize(
    ("window", "used_percent", "expected"),
    [
        # modifications.md:4 states the thresholds as remaining capacity, so
        # exactly 20/8/3 remaining is not "less than" and must not fire.
        ("five_hour", 80.0, "ok"),
        ("five_hour", 80.1, "warning"),
        ("five_hour", 92.0, "warning"),
        ("five_hour", 92.1, "pause"),
        ("seven_day", 97.0, "ok"),
        ("seven_day", 97.1, "pause"),
        # The 20% warning is a five-hour rule; the weekly window only pauses.
        ("seven_day", 85.0, "ok"),
    ],
)
def test_percentage_thresholds_fire_strictly_below_the_remaining_limit(
    window: str, used_percent: float, expected: str
) -> None:
    assert quota_verdict(
        observation(window=window, used_percent=used_percent), settings=SETTINGS
    ) == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [("rejected", "pause"), ("warning", "warning"), ("healthy", "ok"), ("unknown", "unknown")],
)
def test_a_provider_without_percentages_is_judged_on_status_alone(
    status: str, expected: str
) -> None:
    # A reading with no percentage -- a status-only Claude event -- is judged on status alone.
    reported = observation(used_percent=None, status=status, provider="claude")

    assert quota_verdict(reported, settings=SETTINGS) == expected


def test_an_unknown_window_never_pauses() -> None:
    assert quota_verdict(None, settings=SETTINGS) == "unknown"


def test_merged_observations_survive_a_monitor_restart(tmp_path: Path) -> None:
    settings = Settings(home=tmp_path)
    first = UsageMonitor(settings=settings, clock=lambda: NOW)
    current = observation(used_percent=71.5, status="warning")

    first.record(current)
    reloaded = UsageMonitor(settings=settings, clock=lambda: NOW)

    assert reloaded.report("codex", "five_hour") == current
    usage_path = tmp_path / "usage.json"
    assert usage_path.stat().st_mode & 0o777 == 0o600


def test_generated_malformed_usage_files_never_seed_or_escape(
    tmp_path: Path,
) -> None:
    rng = Random(73419)
    usage_path = tmp_path / "usage.json"
    primitives: list[object] = [None, True, False, -1, 1.5, "quota", [], {}]
    malformed: list[object] = [
        None,
        [],
        {},
        {"format": "wrong", "observations": []},
        {"format": USAGE_FORMAT, "observations": "not-a-list"},
    ]
    malformed.extend(
        {
            "format": USAGE_FORMAT,
            "observations": [
                rng.choice(primitives),
                {f"unexpected-{rng.randrange(10_000)}": rng.choice(primitives)},
            ],
        }
        for _ in range(100)
    )

    for payload in malformed:
        usage_path.write_text(json.dumps(payload), encoding="utf-8")
        reloaded = UsageMonitor(settings=Settings(home=tmp_path), clock=lambda: NOW)
        assert reloaded.report("codex", "five_hour") is None


def test_symlinked_usage_state_is_never_followed(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text(
        json.dumps(
            {
                "format": USAGE_FORMAT,
                "observations": [observation(used_percent=99.0).to_dict()],
            }
        ),
        encoding="utf-8",
    )
    (home / "usage.json").symlink_to(outside)

    reloaded = UsageMonitor(settings=Settings(home=home), clock=lambda: NOW)

    assert reloaded.report("codex", "five_hour") is None
    before = outside.read_text(encoding="utf-8")
    assert reloaded.record(observation()) is not None
    assert reloaded.durability_degraded is True
    assert outside.read_text(encoding="utf-8") == before


def test_durability_flag_clears_after_the_next_successful_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_writer = usage_module.atomic_write_owned_json
    usage = UsageMonitor(settings=Settings(home=tmp_path), clock=lambda: NOW)

    def fail_usage_write(*_args, **_kwargs) -> None:
        raise OSError("read-only quota store")

    monkeypatch.setattr(usage_module, "atomic_write_owned_json", fail_usage_write)
    assert usage.record(observation()) is not None
    assert usage.durability_degraded is True

    monkeypatch.setattr(usage_module, "atomic_write_owned_json", original_writer)
    assert usage.record(observation(observed_at=NOW + timedelta(seconds=1))) is None
    assert usage.durability_degraded is False


def test_restart_drops_a_persisted_observation_that_became_stale(
    tmp_path: Path,
) -> None:
    settings = Settings(home=tmp_path)
    UsageMonitor(settings=settings, clock=lambda: NOW).record(
        observation(resets_at=NOW + timedelta(days=1))
    )

    reloaded = UsageMonitor(
        settings=settings,
        clock=lambda: NOW + timedelta(seconds=settings.usage_staleness_seconds + 1),
    )

    assert reloaded.report("codex", "five_hour") is None


def _written(home: Path) -> list[float | None]:
    """The percentages ``usage.json`` holds right now, read straight off disk."""

    path = home / "usage.json"
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    return [item["used_percent"] for item in raw["observations"]]


@pytest.mark.asyncio
async def test_a_reading_inside_the_write_gap_waits_for_one_trailing_write(
    tmp_path: Path,
) -> None:
    # Claude records both windows within milliseconds of each other; the file
    # takes the first at once and both together after the gap, never more often.
    # The gap is measured on an injected clock that stays still, so a CPU stall
    # between the calls cannot end it early (a loaded suite once wrote 52 at once);
    # the test then waits for the trailing write itself, not a fixed time.
    usage = UsageMonitor(
        settings=Settings(home=tmp_path), clock=lambda: NOW, persist_min_seconds=0.05,
        monotonic=lambda: 100.0,
    )

    assert usage.record(observation(window="five_hour", used_percent=93.0)) is None
    assert usage.record(observation(window="seven_day", used_percent=52.0)) is None
    assert usage.record(observation(window="seven_day", used_percent=53.0)) is None

    assert _written(tmp_path) == [93.0]
    # Memory is never throttled: the badge and Auto read the newest state.
    assert usage.report("codex", "seven_day").used_percent == 53.0
    deadline = asyncio.get_running_loop().time() + 10
    while _written(tmp_path) == [93.0] and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    assert _written(tmp_path) == [93.0, 53.0]


@pytest.mark.asyncio
async def test_a_reading_after_the_write_gap_is_written_at_once(tmp_path: Path) -> None:
    tick = [100.0]
    usage = UsageMonitor(
        settings=Settings(home=tmp_path), clock=lambda: NOW, monotonic=lambda: tick[0]
    )

    usage.record(observation(window="five_hour", used_percent=10.0))
    tick[0] += USAGE_PERSIST_MIN_SECONDS
    usage.record(observation(window="seven_day", used_percent=20.0))

    assert _written(tmp_path) == [10.0, 20.0]


@pytest.mark.asyncio
async def test_flush_writes_what_the_gap_held_back(tmp_path: Path) -> None:
    settings = Settings(home=tmp_path)
    usage = UsageMonitor(settings=settings, clock=lambda: NOW)
    usage.record(observation(window="five_hour", used_percent=93.0))
    usage.record(observation(window="seven_day", used_percent=52.0))
    assert _written(tmp_path) == [93.0]

    assert usage.flush() is None
    await asyncio.sleep(0)

    reloaded = UsageMonitor(settings=settings, clock=lambda: NOW)
    assert reloaded.report("codex", "seven_day").used_percent == 52.0
    # Nothing is left pending, so a second flush writes nothing.
    (tmp_path / "usage.json").unlink()
    assert usage.flush() is None
    assert not (tmp_path / "usage.json").exists()


@pytest.mark.asyncio
async def test_a_failed_trailing_write_marks_the_state_undurable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = UsageMonitor(
        settings=Settings(home=tmp_path), clock=lambda: NOW, persist_min_seconds=0.05
    )
    usage.record(observation(window="five_hour"))

    def fail_usage_write(*_args, **_kwargs) -> None:
        raise OSError("read-only quota store")

    monkeypatch.setattr(usage_module, "atomic_write_owned_json", fail_usage_write)
    # Deferred, so there is no run left to hand the warning to; the badge
    # shows the durability notice instead.
    assert usage.record(observation(window="seven_day")) is None
    await asyncio.sleep(0.2)

    assert usage.durability_degraded is True


@pytest.mark.asyncio
async def test_shutdown_writes_a_reading_the_gap_held_back(tmp_path: Path) -> None:
    from app.main import create_app

    settings = Settings(home=tmp_path / "home")
    app = create_app(
        settings_override=settings,
        provider_commands={"claude": "/missing/claude", "codex": "/missing/codex"},
    )

    # The app's monitor runs on the real clock, so the readings must be live.
    now = datetime.now(timezone.utc)
    live = {"observed_at": now, "resets_at": now + timedelta(hours=2)}

    async with app.router.lifespan_context(app):
        app.state.usage_monitor.record(observation(window="five_hour", used_percent=93.0, **live))
        app.state.usage_monitor.record(observation(window="seven_day", used_percent=52.0, **live))
        assert _written(settings.home) == [93.0]

    assert _written(settings.home) == [93.0, 52.0]


def test_the_monitor_signals_only_a_change_the_badge_can_show() -> None:
    usage = monitor()
    signals: list[None] = []
    usage.on_change = lambda: signals.append(None)

    usage.record(observation(used_percent=40.0))
    # Same figure, observed later: nothing on the badge moves.
    usage.record(observation(used_percent=40.0, observed_at=NOW + timedelta(seconds=5)))
    # An older reading the merge discards.
    usage.record(observation(used_percent=90.0, observed_at=NOW - timedelta(seconds=5)))
    assert len(signals) == 1

    usage.record(observation(used_percent=41.0, observed_at=NOW + timedelta(seconds=6)))
    usage.record(
        observation(used_percent=41.0, status="warning", observed_at=NOW + timedelta(seconds=7))
    )
    usage.record(observation(window="seven_day", used_percent=10.0))
    assert len(signals) == 4


def test_a_failing_listener_never_fails_the_recording_run() -> None:
    usage = monitor()

    def broken() -> None:
        raise RuntimeError("listener bug")

    usage.on_change = broken

    assert usage.record(observation()) is None
    assert usage.report("codex", "five_hour") is not None
