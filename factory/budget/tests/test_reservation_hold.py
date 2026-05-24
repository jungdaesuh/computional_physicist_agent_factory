# test_reservation_hold.py — Reservation hold, TTL expiry, and loud-load tests
#
# These tests target the production-readiness fixes for the Budget Tracker:
#   1. check_and_deduct holds the estimate (concurrent reservations cannot
#      jointly breach a cap) — the TOCTOU race the old record-only path allowed.
#   2. BudgetExhausted is a hard stop on a per-hypothesis / daily breach.
#   3. ReservationExpired is raised when a reservation is committed after its TTL.
#   4. Malformed budget config / state files fail LOUD (no silent fallback to
#      hardcoded defaults at this safety-control integrity boundary).

from __future__ import annotations

import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from factory.artifacts import HypothesisId
from factory.budget import (
    BudgetConfigError,
    BudgetExhausted,
    BudgetStateError,
    BudgetTracker,
    HypothesisCaps,
    ReservationExpired,
)
from factory.budget.api import Clock


class MockClock(Clock):
    """Adjustable clock so TTL expiry is deterministic without real sleeps."""

    def __init__(self, current_time: str) -> None:
        self._now = datetime.fromisoformat(current_time)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


def _make_tracker(tmp_path: Path, clock: Clock | None = None) -> BudgetTracker:
    """Builds an isolated tracker with all control files under tmp_path."""
    tracker = BudgetTracker(
        config_path=tmp_path / "budget.yaml",
        state_path=tmp_path / "state.json",
        ledger_path=tmp_path / "ledger.jsonl",
        clock=clock,
    )
    tracker._control_dir = tmp_path / "_control"
    tracker._halt_sentinel = tracker._control_dir / "HALT_AGGREGATE_CAP"
    return tracker


# --------------------------------------------------------------------------
# P0 — reservation actually holds headroom
# --------------------------------------------------------------------------


def test_reservation_holds_headroom_blocking_a_second_reserve(tmp_path: Path) -> None:
    """A held reservation reduces available headroom for the next check.

    This is the behavior the old record-only path lacked: the estimate was
    never deducted, so a second check passed against the same headroom.
    """
    tracker = _make_tracker(tmp_path)
    h_id = HypothesisId("H-hold")
    tracker.open_hypothesis(
        h_id, HypothesisCaps(dollars=10.0, tokens=100, wall_clock_seconds=100.0, iterations=10)
    )

    # First reservation holds $7 of the $10 hypothesis cap. It is NOT committed.
    first = tracker.check_and_deduct(h_id, "council", estimated_cost_usd=7.0)
    assert first.estimated_cost_usd == 7.0

    # Only $3 of headroom remains; a $5 reservation must be rejected even though
    # nothing has been recorded yet (proves the held estimate counts).
    with pytest.raises(BudgetExhausted) as excinfo:
        tracker.check_and_deduct(h_id, "council", estimated_cost_usd=5.0)
    assert excinfo.value.tier == "hypothesis"
    assert excinfo.value.surface == "dollars"

    # A $3 reservation still fits exactly alongside the held $7.
    second = tracker.check_and_deduct(h_id, "council", estimated_cost_usd=3.0)
    assert second.estimated_cost_usd == 3.0


def test_concurrent_reservations_cannot_both_exceed_cap(tmp_path: Path) -> None:
    """Under concurrent callers, the cap admits only as many holds as fit.

    Cap = $10, each reservation = $6. At most one can be held; a second held
    reservation would total $12 > $10. We fan out 8 threads that all reserve
    at once and assert exactly one succeeds and the rest raise BudgetExhausted —
    i.e. two reservations can never both clear the same headroom.
    """
    tracker = _make_tracker(tmp_path)
    h_id = HypothesisId("H-race")
    tracker.open_hypothesis(
        h_id, HypothesisCaps(dollars=10.0, tokens=1000, wall_clock_seconds=1000.0, iterations=100)
    )

    thread_count = 8
    barrier = threading.Barrier(thread_count)
    successes: list[str] = []
    exhausted: list[BudgetExhausted] = []
    results_lock = threading.Lock()

    def worker() -> None:
        barrier.wait()  # release all threads into check_and_deduct together
        try:
            res = tracker.check_and_deduct(h_id, "council", estimated_cost_usd=6.0)
        except BudgetExhausted as exc:
            with results_lock:
                exhausted.append(exc)
        else:
            with results_lock:
                successes.append(res.reservation_id)

    threads = [threading.Thread(target=worker) for _ in range(thread_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(successes) == 1, f"exactly one reservation should hold, got {len(successes)}"
    assert len(exhausted) == thread_count - 1
    assert all(e.tier == "hypothesis" for e in exhausted)

    # The single live reservation still holds $6; total held never exceeded the cap.
    remaining = tracker.remaining(h_id)
    assert remaining.hypothesis.dollars == 10.0  # remaining() reports recorded spend, none yet
    held = tracker._held_estimates(h_id)
    assert held.hyp_dollars == 6.0


def test_cancel_releases_held_headroom(tmp_path: Path) -> None:
    """Cancelling a reservation frees its held estimate for the next caller."""
    tracker = _make_tracker(tmp_path)
    h_id = HypothesisId("H-cancel")
    tracker.open_hypothesis(
        h_id, HypothesisCaps(dollars=10.0, tokens=100, wall_clock_seconds=100.0, iterations=10)
    )

    first = tracker.check_and_deduct(h_id, "council", estimated_cost_usd=8.0)
    with pytest.raises(BudgetExhausted):
        tracker.check_and_deduct(h_id, "council", estimated_cost_usd=8.0)

    first.cancel()
    # Headroom restored: the previously-rejected $8 reservation now fits.
    second = tracker.check_and_deduct(h_id, "council", estimated_cost_usd=8.0)
    assert second.estimated_cost_usd == 8.0


def test_commit_reconciles_estimate_to_actual(tmp_path: Path) -> None:
    """Committing replaces the held estimate with actual recorded spend."""
    tracker = _make_tracker(tmp_path)
    h_id = HypothesisId("H-commit")
    tracker.open_hypothesis(
        h_id, HypothesisCaps(dollars=10.0, tokens=100, wall_clock_seconds=100.0, iterations=10)
    )

    res = tracker.check_and_deduct(
        h_id, "council", estimated_cost_usd=7.0, estimated_tokens=70
    )
    # While held, headroom for a $5 reserve is gone.
    with pytest.raises(BudgetExhausted):
        tracker.check_and_deduct(h_id, "council", estimated_cost_usd=5.0)

    # Actual spend came in lower than the estimate.
    res.commit(actual_cost_usd=2.0, actual_tokens=20, wall_clock_seconds=1.0)

    # Held estimate released; recorded spend is the actual $2, freeing headroom.
    held = tracker._held_estimates(h_id)
    assert held.hyp_dollars == 0.0
    remaining = tracker.remaining(h_id)
    assert remaining.hypothesis.dollars == 8.0
    # The $5 reservation now fits against the reconciled $2 recorded spend.
    tracker.check_and_deduct(h_id, "council", estimated_cost_usd=5.0)


# --------------------------------------------------------------------------
# P0 — ReservationExpired on stale commit
# --------------------------------------------------------------------------


def test_stale_commit_after_ttl_raises_reservation_expired(tmp_path: Path) -> None:
    """A reservation committed after its TTL elapses raises ReservationExpired."""
    clock = MockClock("2026-05-23T12:00:00+00:00")
    tracker = _make_tracker(tmp_path, clock=clock)
    tracker._reservation_ttl_seconds = 300.0  # 5 minutes
    h_id = HypothesisId("H-ttl")
    tracker.open_hypothesis(
        h_id, HypothesisCaps(dollars=10.0, tokens=100, wall_clock_seconds=100.0, iterations=10)
    )

    res = tracker.check_and_deduct(h_id, "council", estimated_cost_usd=1.0)

    # Advance the clock past the TTL, then attempt to commit.
    clock.advance(301.0)
    with pytest.raises(ReservationExpired):
        res.commit(actual_cost_usd=1.0, actual_tokens=1, wall_clock_seconds=1.0)


def test_expired_reservation_stops_holding_headroom(tmp_path: Path) -> None:
    """An expired reservation no longer counts against subsequent checks."""
    clock = MockClock("2026-05-23T12:00:00+00:00")
    tracker = _make_tracker(tmp_path, clock=clock)
    tracker._reservation_ttl_seconds = 300.0
    h_id = HypothesisId("H-ttl-release")
    tracker.open_hypothesis(
        h_id, HypothesisCaps(dollars=10.0, tokens=100, wall_clock_seconds=100.0, iterations=10)
    )

    tracker.check_and_deduct(h_id, "council", estimated_cost_usd=9.0)
    # Immediately, the $9 hold blocks another $9 reserve.
    with pytest.raises(BudgetExhausted):
        tracker.check_and_deduct(h_id, "council", estimated_cost_usd=9.0)

    # After the TTL, the stale hold is pruned and headroom is reclaimed.
    clock.advance(301.0)
    res = tracker.check_and_deduct(h_id, "council", estimated_cost_usd=9.0)
    assert res.estimated_cost_usd == 9.0


def test_commit_within_ttl_succeeds(tmp_path: Path) -> None:
    """A reservation committed before its TTL elapses records normally."""
    clock = MockClock("2026-05-23T12:00:00+00:00")
    tracker = _make_tracker(tmp_path, clock=clock)
    tracker._reservation_ttl_seconds = 300.0
    h_id = HypothesisId("H-ttl-ok")
    tracker.open_hypothesis(
        h_id, HypothesisCaps(dollars=10.0, tokens=100, wall_clock_seconds=100.0, iterations=10)
    )

    res = tracker.check_and_deduct(h_id, "council", estimated_cost_usd=1.0)
    clock.advance(120.0)  # still within the 300s TTL
    res.commit(actual_cost_usd=1.0, actual_tokens=1, wall_clock_seconds=1.0)

    remaining = tracker.remaining(h_id)
    assert remaining.hypothesis.dollars == 9.0


# --------------------------------------------------------------------------
# P1 — loud config / state load failures (integrity boundary)
# --------------------------------------------------------------------------


def test_malformed_config_raises_loud_not_silent_default(tmp_path: Path) -> None:
    """A malformed budget.yaml raises BudgetConfigError instead of using defaults.

    Proves the old swallow-and-continue behavior is gone: previously this parsed
    to a non-mapping (or raised) and the tracker silently reverted to the in-code
    $500 aggregate / $100 daily defaults.
    """
    config_path = tmp_path / "budget.yaml"
    # Valid YAML, but a list — not the expected mapping of caps.
    config_path.write_text("- this is a list, not a caps mapping\n", encoding="utf-8")

    with pytest.raises(BudgetConfigError) as excinfo:
        BudgetTracker(
            config_path=config_path,
            state_path=tmp_path / "state.json",
            ledger_path=tmp_path / "ledger.jsonl",
        )
    # Message is actionable and names the file; no secret/state content leaked.
    assert str(config_path) in str(excinfo.value)


def test_unparseable_config_yaml_raises_loud(tmp_path: Path) -> None:
    """Invalid YAML in budget.yaml raises BudgetConfigError, not a silent default."""
    config_path = tmp_path / "budget.yaml"
    config_path.write_text("program: {aggregate_dollar_cap: : :}\n", encoding="utf-8")

    with pytest.raises(BudgetConfigError):
        BudgetTracker(
            config_path=config_path,
            state_path=tmp_path / "state.json",
            ledger_path=tmp_path / "ledger.jsonl",
        )


def test_valid_config_still_loads_caps(tmp_path: Path) -> None:
    """A well-formed config loads caps (including the reservation TTL)."""
    config_path = tmp_path / "budget.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "program": {"aggregate_dollar_cap": 250.0},
                "day": {"dollars": 50.0, "tokens": 1000, "wall_clock_seconds": 3600},
                "default_hypothesis": {
                    "dollars": 20.0,
                    "tokens": 500,
                    "wall_clock_seconds": 600,
                    "iterations": 4,
                },
                "reservation": {"ttl_seconds": 42.0},
            }
        ),
        encoding="utf-8",
    )

    tracker = BudgetTracker(
        config_path=config_path,
        state_path=tmp_path / "state.json",
        ledger_path=tmp_path / "ledger.jsonl",
    )
    assert tracker._aggregate_dollar_cap == 250.0
    assert tracker._day_cap_dollars == 50.0
    assert tracker._default_hyp_dollars == 20.0
    assert tracker._reservation_ttl_seconds == 42.0


def test_corrupt_state_raises_loud_not_silent_zero(tmp_path: Path) -> None:
    """A corrupt state.json raises BudgetStateError instead of resetting spend to 0.

    Proves the old behavior is gone: previously a malformed state file was caught
    and logged, silently dropping accrued spend and re-opening headroom.
    """
    state_path = tmp_path / "state.json"
    state_path.write_text("{ this is not valid json", encoding="utf-8")

    with pytest.raises(BudgetStateError) as excinfo:
        BudgetTracker(
            config_path=tmp_path / "budget.yaml",
            state_path=state_path,
            ledger_path=tmp_path / "ledger.jsonl",
            mock_mode=False,
        )
    assert str(state_path) in str(excinfo.value)


def test_state_missing_window_start_raises_loud(tmp_path: Path) -> None:
    """A state.json missing the day window_start is rejected loudly.

    Previously datetime.fromisoformat(None) raised inside the swallowed block and
    the tracker silently continued with default (zeroed) day totals.
    """
    state_path = tmp_path / "state.json"
    state_path.write_text('{"day": {"used": {"dollars": 5.0}}}', encoding="utf-8")

    with pytest.raises(BudgetStateError):
        BudgetTracker(
            config_path=tmp_path / "budget.yaml",
            state_path=state_path,
            ledger_path=tmp_path / "ledger.jsonl",
            mock_mode=False,
        )
