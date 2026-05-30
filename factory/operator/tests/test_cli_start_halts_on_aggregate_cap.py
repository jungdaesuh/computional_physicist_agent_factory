"""Safety regression: the operator multi-cycle loop STOPS on the aggregate-cap halt.

The program-wide aggregate dollar cap is the single largest cost-escalation defense
(spec 013 §5.5 / SPEC §10 #7). When the ``BudgetTracker`` trips it, it writes the durable
``runs/_control/HALT_AGGREGATE_CAP`` sentinel and every subsequent reservation re-raises.
The state machine routes only the CYCLE that tripped it to INTRACTABLE — it has no
authority over the loop above it. Without the operator's between-cycle halt probe the loop
would start the NEXT cycle, which re-trips the sentinel-backed cap and burns as intractable
too: every remaining cycle wasted.

These tests prove the OBSERVABLE behavior: drive a 3-cycle launch, trip the aggregate on
cycle 1 (by writing the sentinel from inside the stubbed cycle driver, exactly as the
tracker would mid-cycle), and assert cycles 2-3 NEVER run and a loud ``factory_halt``
record is emitted. They fail against the old behavior (no probe → all 3 cycles run).

The sentinel is written through ``live._aggregate_halt_sentinel_path`` so the test exercises
the SAME path contract the operator loop probes (the file-based control SSOT shared with the
BudgetTracker), not a hand-rolled literal.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import factory.operator.cli as operator_cli
from factory.artifacts import CycleId, EvidenceLedgerEntry
from factory.operator import live
from factory.operator.live import DiscoveryBounds
from factory.state_machine.api import C5CadenceResult


class _NoopScheduler:
    """A C5Scheduler stand-in whose tick is a no-op (keeps the loop offline)."""

    def tick(self) -> C5CadenceResult | None:
        return None


def _passed_entry() -> EvidenceLedgerEntry:
    """A minimal PASSED terminal entry the stubbed cycle driver returns."""
    from datetime import UTC, datetime

    from factory.artifacts import (
        EvidenceResult,
        HypothesisId,
        ProvenanceBlock,
        UncertaintyBlock,
    )

    entry = EvidenceLedgerEntry(
        artifact_type="EvidenceLedgerEntry",
        created_at=datetime.now(UTC),
        provenance_hash="0" * 64,
        parent_hashes=(),
        hypothesis_id=HypothesisId("hyp-halt-test"),
        result=EvidenceResult.PASSED,
        terminal_state="terminate_published_external",
        provenance=ProvenanceBlock(
            code_hash="0" * 64,
            env_hash="0" * 64,
            input_hash="0" * 64,
            seed=None,
            simulator_id=None,
            simulator_version=None,
            container_sha=None,
        ),
        uncertainty=UncertaintyBlock(
            metric_name="terminal",
            point_estimate=0.0,
            ci_lower=0.0,
            ci_upper=0.0,
            ci_method="t_interval",
            n_seeds=0,
        ),
        relitigate_if=(),
        council_verdict_hashes=(),
        run_report_hash=None,
    )
    return entry.model_copy(update={"provenance_hash": entry.compute_hash()})


def test_live_loop_stops_after_aggregate_halt(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Live: cycle 1 trips the aggregate cap → cycles 2-3 never run + factory_halt emitted."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.delenv("FACTORY_MOCK", raising=False)
    sentinel = live._aggregate_halt_sentinel_path(mock_mode=False)

    ran: list[str] = []

    def fake_run_live_cycle(
        seed_query: str,  # noqa: ARG001 — signature must match the patched callable
        cycle_id: CycleId,
        *,
        discovery: DiscoveryBounds,  # noqa: ARG001 — signature must match the patched callable
    ) -> EvidenceLedgerEntry:
        ran.append(str(cycle_id))
        # The FIRST cycle trips the program-wide aggregate cap: the tracker writes the
        # halt sentinel mid-cycle. The loop's next-iteration probe must observe it.
        if len(ran) == 1:
            sentinel.parent.mkdir(parents=True, exist_ok=True)
            sentinel.write_text("HALTED: aggregate_cap_reached\n", encoding="utf-8")
        return _passed_entry()

    def fake_build_c5_scheduler(*, mock_mode: bool) -> _NoopScheduler:  # noqa: ARG001
        return _NoopScheduler()

    monkeypatch.setattr(operator_cli, "run_live_cycle", fake_run_live_cycle)
    monkeypatch.setattr(operator_cli, "build_c5_scheduler", fake_build_c5_scheduler)

    code = operator_cli.main(
        ("start", "--seed", "stellarator coil", "--cycles", "3", "--format", "json")
    )
    assert code == 0

    # Only ONE cycle ran — the halt stopped the loop before cycles 2 and 3.
    assert len(ran) == 1

    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    events = [r["event"] for r in records]
    # Exactly one cycle completed, then the loud halt record, and NO second cycle.
    assert events.count("cycle_complete") == 1
    assert {"event": "factory_halt", "reason": "aggregate_cap_reached"} in records
    # The halt record precedes the terminal stop, and there is never a 2nd cycle_complete.
    assert events.index("factory_halt") < events.index("factory_stop")


def test_mock_loop_stops_after_aggregate_halt(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Mock: cycle 1 trips the aggregate cap → cycles 2-3 never run + factory_halt emitted.

    The mock loop honors the SAME file-based control contract (the sentinel under the
    isolated ``runs/_mock`` workspace), so a mock acceptance run cannot keep spending
    after the program halt either.
    """
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    sentinel = live._aggregate_halt_sentinel_path(mock_mode=True)

    ran: list[str] = []

    def fake_run_mock_cycle(
        cycle_id: CycleId,
        *,
        seed_query: str = "mock seed",  # noqa: ARG001 — signature must match patched callable
    ) -> EvidenceLedgerEntry:
        ran.append(str(cycle_id))
        if len(ran) == 1:
            sentinel.parent.mkdir(parents=True, exist_ok=True)
            sentinel.write_text("HALTED: aggregate_cap_reached\n", encoding="utf-8")
        return _passed_entry()

    monkeypatch.setattr(operator_cli, "run_mock_cycle", fake_run_mock_cycle)

    code = operator_cli.main(
        ("start", "--mock-mode", "--cycles", "3", "--format", "json")
    )
    assert code == 0

    assert len(ran) == 1

    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    events = [r["event"] for r in records]
    assert events.count("cycle_complete") == 1
    assert {"event": "factory_halt", "reason": "aggregate_cap_reached"} in records
    assert events.index("factory_halt") < events.index("factory_stop")


def test_clean_run_with_no_halt_runs_all_cycles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Control: with NO halt sentinel, all 3 mock cycles run (the probe is not over-eager).

    Guards against a false-positive halt that would silently truncate a healthy run — the
    probe must stop the loop ONLY when the sentinel is actually present.
    """
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    ran: list[str] = []

    def fake_run_mock_cycle(
        cycle_id: CycleId,
        *,
        seed_query: str = "mock seed",  # noqa: ARG001 — signature must match patched callable
    ) -> EvidenceLedgerEntry:
        ran.append(str(cycle_id))
        return _passed_entry()

    monkeypatch.setattr(operator_cli, "run_mock_cycle", fake_run_mock_cycle)
    assert operator_cli.main(("start", "--mock-mode", "--cycles", "3")) == 0
    assert len(ran) == 3
