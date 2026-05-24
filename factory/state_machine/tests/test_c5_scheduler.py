"""C5 program-direction scheduler: cadence + the four chairman decisions (spec 003 §5.5, §7 #6).

``C5Scheduler.tick()`` runs the slow-cadence program-direction council only when its
cadence has elapsed, then applies the chairman decision to the ``DomainScope``:
  - ``approve`` / ``qualified`` -> apply the council's recommended domain shifts;
  - ``reject`` -> record only, no scope change;
  - ``no_consensus`` -> NO scope change AND emit ``factory.state_machine.c5_no_consensus``.

The live council call is injected as a ``council_runner`` (the same seam philosophy
as the gate dispatchers), so this runs with NO live LLM call. The clock is injected
for deterministic cadence. Assertions are on observable state: the scheduler's
resulting ``domain_scope``, whether a due tick returned a verdict, and the emitted
telemetry event on disk. One behavior per test (DAMP).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from factory.artifacts import (
    CouncilId,
    CouncilVerdict,
    DomainScope,
    SimulatorId,
    _ArtifactBase,
)
from factory.ledger import Ledger
from factory.state_machine.api import C5Context, C5CouncilRunner, C5Scheduler
from factory.state_machine.c5 import StrategyArchiveSummary

_CADENCE = timedelta(days=7)
# A strategy summary carrying an approved domain shift; parse_c5_cadence turns the
# "Allowed-domain-shift:" line into the DomainShift that approve/qualified apply.
_SHIFT_SUMMARIES = (
    StrategyArchiveSummary(
        strategy_sha="s1",
        summary_md="Allowed-domain-shift: new_domain | a productive lineage saturated",
    ),
)


def _finalize[T: _ArtifactBase](artifact: T) -> T:
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _base_scope() -> DomainScope:
    return _finalize(
        DomainScope(
            artifact_type="DomainScope",
            created_at=datetime.now(UTC),
            provenance_hash="0" * 64,
            parent_hashes=(),
            allowed_domains=("base_domain",),
            allowed_simulator_ids=(SimulatorId("sim_mock"),),
            expansion_criteria=(),
        )
    )


def _verdict(decision: str) -> CouncilVerdict:
    """A C5 CouncilVerdict carrying ``decision`` as its chairman decision."""
    # The Literal field accepts these four values; the call sites pass valid ones.
    return _finalize(
        CouncilVerdict(
            artifact_type="CouncilVerdict",
            created_at=datetime.now(UTC),
            provenance_hash="0" * 64,
            parent_hashes=(),
            council_id=CouncilId.C5_PROGRAM_DIRECTION,
            question="Should the domain scope change?",
            model_lineup=("mock-model",),
            persona_assignment={},
            chairman_model="mock-model",
            majority_view="...",
            preserved_dissents=(),
            chairman_decision=decision,  # type: ignore[arg-type]  # tests pass valid literals
            total_cost_usd=0.0,
            wall_clock_seconds=0.0,
            session_id="c5-session",
        )
    )


def _runner(decision: str) -> C5CouncilRunner:
    """A council_runner that ignores the context and returns a fixed-decision verdict."""

    def _run(context: C5Context) -> CouncilVerdict:
        del context  # the fixed-decision runner ignores the C5 context document
        return _verdict(decision)

    return _run


class _FixedClock:
    """A deterministic clock the scheduler reads; the test advances ``now``."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


def test_first_tick_runs_and_then_is_a_noop_until_cadence_elapses() -> None:
    """The first tick runs the council; a second tick before the cadence elapses is a
    no-op (returns None); advancing past the cadence lets it run again."""
    clock = _FixedClock(datetime(2026, 1, 1, tzinfo=UTC))
    scheduler = C5Scheduler(
        cadence=_CADENCE,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        domain_scope=_base_scope(),
        council_runner=_runner("reject"),
        strategy_summaries=_SHIFT_SUMMARIES,
        clock=clock,
    )

    assert scheduler.tick() is not None  # first tick always runs
    assert scheduler.tick() is None  # same instant: cadence not elapsed -> no-op

    clock.now = clock.now + timedelta(days=8)
    assert scheduler.tick() is not None  # cadence elapsed -> runs again


def test_approve_applies_the_recommended_domain_shift() -> None:
    """An ``approve`` decision folds the council's domain shift into the scope."""
    scheduler = C5Scheduler(
        cadence=_CADENCE,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        domain_scope=_base_scope(),
        council_runner=_runner("approve"),
        strategy_summaries=_SHIFT_SUMMARIES,
    )

    scheduler.tick()

    assert "new_domain" in scheduler.domain_scope.allowed_domains
    assert "base_domain" in scheduler.domain_scope.allowed_domains


def test_qualified_applies_the_recommended_domain_shift() -> None:
    """A ``qualified`` decision applies the recommendation (like approve, with the
    qualified caveat carried downstream) — the scope gains the shifted domain."""
    scheduler = C5Scheduler(
        cadence=_CADENCE,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        domain_scope=_base_scope(),
        council_runner=_runner("qualified"),
        strategy_summaries=_SHIFT_SUMMARIES,
    )

    scheduler.tick()

    assert "new_domain" in scheduler.domain_scope.allowed_domains


def test_reject_makes_no_scope_change() -> None:
    """A ``reject`` decision records the verdict but does not mutate the scope."""
    scope = _base_scope()
    scheduler = C5Scheduler(
        cadence=_CADENCE,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        domain_scope=scope,
        council_runner=_runner("reject"),
        strategy_summaries=_SHIFT_SUMMARIES,
    )

    scheduler.tick()

    assert scheduler.domain_scope.allowed_domains == scope.allowed_domains


def test_no_consensus_makes_no_scope_change_and_emits_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``no_consensus`` decision leaves the scope unchanged AND emits the
    factory.state_machine.c5_no_consensus telemetry event (spec §5.5)."""
    # The scheduler writes the no-consensus event under ./runs/_c5/cycle.jsonl; chdir
    # into the tmp dir so the emitted log lands there, not in the repo's runs/.
    monkeypatch.chdir(tmp_path)
    scope = _base_scope()
    scheduler = C5Scheduler(
        cadence=_CADENCE,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        domain_scope=scope,
        council_runner=_runner("no_consensus"),
        strategy_summaries=_SHIFT_SUMMARIES,
    )

    scheduler.tick()

    # No scope change.
    assert scheduler.domain_scope.allowed_domains == scope.allowed_domains
    # The c5_no_consensus event was emitted.
    log_path = tmp_path / "runs" / "_c5" / "cycle.jsonl"
    assert log_path.exists()
    lines = [line for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    events = [json.loads(line) for line in lines]
    assert [event["event"] for event in events] == ["factory.state_machine.c5_no_consensus"]
    assert events[0]["payload"]["session_id"] == "c5-session"


def test_no_runner_tick_is_a_cadence_advancing_noop() -> None:
    """With no council_runner injected, a due tick is a no-op (returns None) but still
    advances the cadence — mirroring the StateMachine dispatch seam (no dispatcher =>
    no work)."""
    clock = _FixedClock(datetime(2026, 1, 1, tzinfo=UTC))
    scope = _base_scope()
    scheduler = C5Scheduler(
        cadence=_CADENCE,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        domain_scope=scope,
        strategy_summaries=_SHIFT_SUMMARIES,
        clock=clock,
    )

    assert scheduler.tick() is None  # no runner -> no-op
    assert scheduler.domain_scope.allowed_domains == scope.allowed_domains
    # Cadence advanced: an immediate second tick is still a no-op (not "always runs").
    assert scheduler.tick() is None
