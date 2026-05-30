# test_api.py — Unit tests for the BudgetTracker API
#
# Verifies three-tier cap enforcement, aggregate halts, daily resets,
# and checksum ledger integrity.

import hashlib
import json
from datetime import datetime
from pathlib import Path

import pytest

from factory.artifacts import HypothesisId
from factory.budget import (
    AggregateCapTriggered,
    BudgetConfigError,
    BudgetExhausted,
    BudgetLedgerCorrupted,
    BudgetTracker,
    HypothesisCaps,
)
from factory.budget.api import Clock


class MockClock(Clock):
    """Adjustable clock for daily reset tests."""

    def __init__(self, current_time: str) -> None:
        self._now = datetime.fromisoformat(current_time)

    def now(self) -> datetime:
        return self._now

    def advance(self, hours: float) -> None:
        from datetime import timedelta

        self._now += timedelta(hours=hours)


def test_phase_b_budget_defaults_load_from_config() -> None:
    """Phase B runs default to the overnight aggregate and per-hypothesis caps."""
    tracker = BudgetTracker(mock_mode=True)
    hypothesis_id = HypothesisId("phase-b-defaults")

    budget = tracker.open_hypothesis(hypothesis_id)
    remaining = tracker.remaining(hypothesis_id)

    assert budget.dollar_cap == 100.0
    assert remaining.aggregate.dollars == 500.0


def test_three_tier_enforcement(tmp_path: Path) -> None:
    """Verifies that per-hypothesis, daily, and aggregate limits are checked."""
    tracker = BudgetTracker(
        config_path=tmp_path / "budget.yaml",
        state_path=tmp_path / "state.json",
        ledger_path=tmp_path / "ledger.jsonl",
    )
    tracker._control_dir = tmp_path / "_control"
    tracker._halt_sentinel = tracker._control_dir / "HALT_AGGREGATE_CAP"

    # Configure low caps
    tracker._aggregate_dollar_cap = 5.0
    tracker._day_cap_dollars = 3.0

    h_id = HypothesisId("H-1")
    tracker.open_hypothesis(
        h_id, HypothesisCaps(dollars=2.0, tokens=10, wall_clock_seconds=10.0, iterations=2)
    )

    # 1. Deduct within caps
    res = tracker.check_and_deduct(h_id, "test", estimated_cost_usd=1.0)
    res.commit(actual_cost_usd=1.0, actual_tokens=1, wall_clock_seconds=1.0)

    # 2. Exceed hypothesis cap
    with pytest.raises(BudgetExhausted) as excinfo:
        tracker.check_and_deduct(h_id, "test", estimated_cost_usd=1.5)
    assert excinfo.value.tier == "hypothesis"

    # 3. Exceed day cap (increase hypothesis cap to allow but day cap should stop it)
    tracker._hypotheses_caps[h_id] = HypothesisCaps(
        dollars=10.0, tokens=100, wall_clock_seconds=100.0, iterations=10
    )
    with pytest.raises(BudgetExhausted) as excinfo:
        tracker.check_and_deduct(h_id, "test", estimated_cost_usd=2.5)
    assert excinfo.value.tier == "day"

    # 4. Exceed aggregate cap
    with pytest.raises(AggregateCapTriggered):
        tracker.check_and_deduct(h_id, "test", estimated_cost_usd=4.5)


def test_aggregate_kill_switch(tmp_path: Path) -> None:
    """Verifies that aggregate cap breach creates the sentinel halt file."""
    tracker = BudgetTracker(
        config_path=tmp_path / "budget.yaml",
        state_path=tmp_path / "state.json",
        ledger_path=tmp_path / "ledger.jsonl",
    )
    tracker._control_dir = tmp_path / "_control"
    tracker._halt_sentinel = tracker._control_dir / "HALT_AGGREGATE_CAP"
    tracker._aggregate_dollar_cap = 1.0

    h_id = HypothesisId("H-1")
    tracker.open_hypothesis(
        h_id, HypothesisCaps(dollars=10.0, tokens=100, wall_clock_seconds=100.0, iterations=10)
    )

    # Breaching cap on record should trigger halt
    tracker.record(
        h_id, "test", cost_usd=1.5, tokens=1, wall_clock_seconds=1.0, description="breach"
    )
    assert tracker._halt_sentinel.exists()

    # Subsequent checks should fail immediately
    with pytest.raises(AggregateCapTriggered):
        tracker.check_and_deduct(h_id, "test", estimated_cost_usd=0.1)

    # Raising cap and clearing halt should restore operation
    tracker.set_cap(aggregate_usd=5.0, clear_halt=True)
    assert not tracker._halt_sentinel.exists()
    tracker.check_and_deduct(h_id, "test", estimated_cost_usd=0.1)


def test_per_hypothesis_cap_above_aggregate_is_rejected(tmp_path: Path) -> None:
    """set_cap refuses to raise per-hyp above the aggregate cap (spec 013 §4.1).

    A $1500 per-hypothesis cap under a $500 aggregate is silently meaningless —
    the aggregate tier trips first — so the operator "may not silently raise it
    above the aggregate cap". The guard raises BudgetConfigError naming both
    values and leaves the per-hyp default UNCHANGED (fail-closed: no partial
    mutation on the integrity boundary). Against the old behavior this set_cap
    silently accepted the value, so this test would have failed (no raise).
    """
    tracker = BudgetTracker(
        config_path=tmp_path / "budget.yaml",
        state_path=tmp_path / "state.json",
        ledger_path=tmp_path / "ledger.jsonl",
    )
    tracker._aggregate_dollar_cap = 500.0
    before = tracker._default_hyp_dollars

    with pytest.raises(BudgetConfigError) as excinfo:
        tracker.set_cap(per_hypothesis_usd=1500.0)

    # The message must name both load-bearing values so the operator sees the
    # conflict, not just that "something" was rejected.
    msg = str(excinfo.value)
    assert "1500" in msg
    assert "500" in msg
    # Fail-closed: the rejected value was not applied.
    assert tracker._default_hyp_dollars == before

    # Setting per-hyp to exactly the aggregate is allowed (not strictly above).
    tracker.set_cap(per_hypothesis_usd=500.0)
    assert tracker._default_hyp_dollars == 500.0


def test_aggregate_then_per_hypothesis_above_1k_is_routine_and_spendable(tmp_path: Path) -> None:
    """Raising the aggregate first unlocks a routine >$1k per-hypothesis spend.

    This is the Phase C ">$1k per-hypothesis routine" proof and the converse of
    the rejection guard: once the aggregate is raised to $2000, a $1500 per-hyp
    cap is accepted, and a hypothesis opened against that default can actually
    spend past $1000 in one deduction with no spurious cap firing (neither
    per-hyp, nor aggregate). Both orderings are covered: setting both in a single
    set_cap call (aggregate applied before the per-hyp guard runs) also succeeds.
    """
    tracker = BudgetTracker(
        config_path=tmp_path / "budget.yaml",
        state_path=tmp_path / "state.json",
        ledger_path=tmp_path / "ledger.jsonl",
    )
    tracker._control_dir = tmp_path / "_control"
    tracker._halt_sentinel = tracker._control_dir / "HALT_AGGREGATE_CAP"
    # Day cap must not be the limiting tier for this >$1k proof.
    tracker._day_cap_dollars = 100_000.0

    # Ordering A: aggregate first, then per-hyp above $1k — accepted.
    tracker.set_cap(aggregate_usd=2000.0)
    tracker.set_cap(per_hypothesis_usd=1500.0)
    assert tracker._default_hyp_dollars == 1500.0

    # A hypothesis opened with no explicit caps inherits the $1500 default.
    h_id = HypothesisId("H-1k")
    budget = tracker.open_hypothesis(h_id)
    assert budget.dollar_cap == 1500.0

    # Spend $1200 in one shot: past $1000, under both the $1500 per-hyp cap and
    # the $2000 aggregate. No cap may fire.
    res = tracker.check_and_deduct(h_id, "council", estimated_cost_usd=1200.0)
    res.commit(actual_cost_usd=1200.0, actual_tokens=1, wall_clock_seconds=1.0)

    remaining = tracker.remaining(h_id)
    assert remaining.hypothesis.dollars == pytest.approx(300.0)  # 1500 - 1200
    assert remaining.aggregate.dollars == pytest.approx(800.0)  # 2000 - 1200
    assert not tracker._halt_sentinel.exists()

    # Ordering B: aggregate + per-hyp in a SINGLE call, both above $1k — accepted
    # because the aggregate is applied before the per-hyp guard evaluates.
    tracker.set_cap(aggregate_usd=5000.0, per_hypothesis_usd=4000.0)
    assert tracker._default_hyp_dollars == 4000.0
    assert tracker._aggregate_dollar_cap == 5000.0


def test_daily_reset(tmp_path: Path) -> None:
    """Verifies daily reset occurs when clock crosses midnight."""
    clock = MockClock("2026-05-23T20:00:00+00:00")
    tracker = BudgetTracker(
        config_path=tmp_path / "budget.yaml",
        state_path=tmp_path / "state.json",
        ledger_path=tmp_path / "ledger.jsonl",
        clock=clock,
    )
    tracker._day_cap_dollars = 10.0

    h_id = HypothesisId("H-1")
    tracker.open_hypothesis(
        h_id, HypothesisCaps(dollars=100.0, tokens=100, wall_clock_seconds=100.0, iterations=10)
    )

    # Spend dollars
    tracker.record(
        h_id, "test", cost_usd=8.0, tokens=1, wall_clock_seconds=1.0, description="spend"
    )
    assert tracker._day_used_dollars == 8.0

    # Advance clock past midnight
    clock.advance(5.0)  # past 2026-05-24T01:00:00

    # Trigger interaction to check lazy reset
    rem = tracker.remaining(h_id)
    assert tracker._day_used_dollars == 0.0
    assert rem.day.dollars == 10.0


def test_ledger_corruption(tmp_path: Path) -> None:
    """Verifies that a tampered ledger file raises BudgetLedgerCorrupted."""
    ledger_file = tmp_path / "corrupt.jsonl"

    # Write a valid record
    entry = {
        "ledger_entry_id": "123",
        "ts": "2026-05-23T12:00:00Z",
        "hypothesis_id": "H-1",
        "module": "test",
        "cost_usd": 1.0,
        "tokens": 10,
        "wall_clock_seconds": 1.0,
        "description": "test",
    }
    # Compute checksum
    payload = {k: v for k, v in entry.items() if k != "checksum"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    entry["checksum"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    with open(ledger_file, "w", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")

    # Now load and it should succeed
    BudgetTracker(
        config_path=tmp_path / "budget.yaml",
        state_path=tmp_path / "state.json",
        ledger_path=ledger_file,
        mock_mode=False,
    )

    # Let's corrupt the checksum in the file
    entry["checksum"] = "badchecksum"
    with open(ledger_file, "w", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")

    # Re-instantiating should raise corruption error
    with pytest.raises(BudgetLedgerCorrupted):
        BudgetTracker(
            config_path=tmp_path / "budget.yaml",
            state_path=tmp_path / "state.json",
            ledger_path=ledger_file,
            mock_mode=False,
        )


def test_iteration_cap_hard_stops_runaway_loop(tmp_path: Path) -> None:
    """The per-hypothesis iteration cap (spec 013 §5.1) hard-stops a runaway loop.

    This is the budget-side proof of the surface that genver's per-turn
    record_iteration call enforces (factory/genver/agent.py): once the configured
    iteration_cap is reached, the next record_iteration raises BudgetExhausted with
    tier='hypothesis'/surface='iterations' rather than letting the loop run forever.
    """
    tracker = BudgetTracker(
        config_path=tmp_path / "budget.yaml",
        state_path=tmp_path / "state.json",
        ledger_path=tmp_path / "ledger.jsonl",
    )
    cap = 5
    h_id = HypothesisId("H-iter")
    tracker.open_hypothesis(
        h_id, HypothesisCaps(dollars=100.0, tokens=10_000, wall_clock_seconds=1e9, iterations=cap)
    )

    # A runaway generator-verifier loop: keep recording iterations until the cap
    # trips. It MUST stop at exactly `cap` increments, not spin past it.
    completed = 0
    with pytest.raises(BudgetExhausted) as excinfo:
        for _ in range(cap + 100):
            tracker.record_iteration(h_id)
            completed += 1

    assert completed == cap
    assert excinfo.value.tier == "hypothesis"
    assert excinfo.value.surface == "iterations"
    # The counter is pinned at the cap; the breaching increment was not applied.
    assert tracker.remaining(h_id).hypothesis.iterations == 0
    assert tracker._hypotheses_used_iterations[h_id] == cap


def test_breakdown_includes_in_memory_entries_under_mock_mode() -> None:
    """breakdown_by_module merges in-memory unflushed entries (spec 013 §5.6).

    Under mock_mode nothing is written to disk, so a disk-only scan would always
    report an empty breakdown. The in-memory ledger is the SSOT, so cost recorded
    this session is attributed by module even with no ledger file on disk.
    """
    tracker = BudgetTracker(mock_mode=True)
    h_id = HypothesisId("H-mem")
    tracker.open_hypothesis(
        h_id, HypothesisCaps(dollars=100.0, tokens=10_000, wall_clock_seconds=1e9, iterations=10)
    )

    tracker.record(
        h_id, "council", cost_usd=1.50, tokens=100, wall_clock_seconds=2.0, description="a"
    )
    tracker.record(
        h_id, "genver", cost_usd=0.25, tokens=50, wall_clock_seconds=1.0, description="b"
    )
    tracker.record(
        h_id, "council", cost_usd=0.75, tokens=30, wall_clock_seconds=1.0, description="c"
    )

    # mock_mode writes no ledger file: the breakdown must still see the entries.
    assert not tracker._ledger_path.exists()
    breakdown = tracker.breakdown_by_module()
    assert breakdown.by_module == {"council": 2.25, "genver": 0.25}
    assert breakdown.total_usd == 2.5


def test_daily_reset_uses_24h_window_and_emits_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Day reset keys off the [midnight, +24h) window and emits day_reset (§5.4).

    A within-window advance does NOT reset; crossing _day_window_end does, zeroing
    the day totals, re-anchoring the window to the latest UTC midnight, and emitting
    a factory.budget.day_reset audit event.
    """
    from factory.budget import api as budget_api

    captured: list[tuple[str, dict[str, object], str]] = []

    def _capture(event: str, payload: dict[str, object], level: str = "info") -> None:
        captured.append((event, payload, level))

    monkeypatch.setattr(budget_api, "emit_event", _capture)

    clock = MockClock("2026-05-23T20:00:00+00:00")
    tracker = BudgetTracker(
        config_path=tmp_path / "budget.yaml",
        state_path=tmp_path / "state.json",
        ledger_path=tmp_path / "ledger.jsonl",
        clock=clock,
    )
    tracker._day_cap_dollars = 10.0
    h_id = HypothesisId("H-1")
    tracker.open_hypothesis(
        h_id, HypothesisCaps(dollars=100.0, tokens=100, wall_clock_seconds=100.0, iterations=10)
    )
    tracker.record(h_id, "test", cost_usd=8.0, tokens=1, wall_clock_seconds=1.0, description="x")
    assert tracker._day_used_dollars == 8.0

    # 1. Advance 3h to 2026-05-23T23:00 — still inside [00:00, +24h): NO reset.
    clock.advance(3.0)
    tracker.remaining(h_id)
    assert tracker._day_used_dollars == 8.0
    assert not any(evt == "factory.budget.day_reset" for evt, _, _ in captured)

    # 2. Advance another 3h to 2026-05-24T02:00 — past _day_window_end: reset fires.
    clock.advance(3.0)
    rem = tracker.remaining(h_id)
    assert tracker._day_used_dollars == 0.0
    assert rem.day.dollars == 10.0
    # Window re-anchored to the latest UTC midnight (2026-05-24T00:00) + 24h.
    assert tracker._day_window_start == datetime.fromisoformat("2026-05-24T00:00:00+00:00")
    assert tracker._day_window_end == datetime.fromisoformat("2026-05-25T00:00:00+00:00")

    reset_events = [payload for evt, payload, _ in captured if evt == "factory.budget.day_reset"]
    assert len(reset_events) == 1
    assert reset_events[0]["window_start"] == "2026-05-24T00:00:00+00:00"
    assert reset_events[0]["window_end"] == "2026-05-25T00:00:00+00:00"
