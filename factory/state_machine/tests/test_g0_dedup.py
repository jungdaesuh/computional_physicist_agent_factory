"""G0 dedup pre-check: the three branches of evaluate_triggers (spec 003 §5.6, §7 #7).

Before the G0 body runs, the orchestrator consults the Evidence Ledger keyed by the
gap's hypothesis fingerprint (``gap_hypothesis_fingerprint``) and routes per §5.6:

  - prior entry exists AND a relitigation trigger is satisfied -> run G0 with
    ``metadata["skip_dedup"] = True`` (re-litigation is allowed; the cycle proceeds);
  - prior entry exists but NO trigger satisfied -> short-circuit to
    ``terminate_dedup_skip`` (an identical prior, no re-run; zero gates run);
  - no prior entry -> normal cycle.

The two predicates are computed from the REAL Ledger: ``prior_entry_exists`` from
``Ledger.get_by_id(fingerprint)``, ``any_currently_satisfied`` from
``Ledger.evaluate_triggers(prior_hashes)``. In Phase A every registered trigger
check returns False, so the "satisfied" branch is exercised by registering a
check that returns True (simulating the external signal being met) in the ledger's
audited check registry — the same registry the real evaluation consults, not a stub
of the state machine. Assertions are on observable cycle outcomes: did the cycle
short-circuit, what terminal it reached, and (for the satisfied branch) the
``skip_dedup`` flag the G0 body actually received.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

import factory.ledger.queries as ledger_queries
from factory.artifacts import (
    Budget,
    DomainScope,
    EvidenceLedgerEntry,
    EvidenceResult,
    GapCandidate,
    ProvenanceBlock,
    RelitigationTrigger,
    UncertaintyBlock,
    _ArtifactBase,
)
from factory.ledger import Ledger
from factory.state_machine.api import (
    Gate,
    GateMetadataValue,
    GateOutcome,
    StateMachine,
    TerminalState,
    gap_hypothesis_fingerprint,
)
from factory.state_machine.mock import build_mock_dispatchers
from factory.state_machine.types import GateContext, GateResult

# A registered Phase-A trigger check (returns False today): used for the
# prior+unsatisfied branch verbatim.
_REGISTERED_UNSATISFIED_CHECK = "factory.ledger.triggers.simulator_version_changed"


def _finalize[T: _ArtifactBase](artifact: T) -> T:
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _prior_entry(gap: GapCandidate, check_fn: str) -> EvidenceLedgerEntry:
    """A minimal prior EvidenceLedgerEntry keyed by the gap's fingerprint.

    Carries one relitigation trigger whose ``check_fn`` decides the satisfied vs.
    unsatisfied branch. The fingerprint MUST match ``gap_hypothesis_fingerprint(gap)``
    or ``get_by_id`` would not find it on G0 re-entry.
    """
    fingerprint = gap_hypothesis_fingerprint(gap)
    entry = EvidenceLedgerEntry(
        artifact_type="EvidenceLedgerEntry",
        created_at=datetime.now(UTC),
        provenance_hash="0" * 64,
        parent_hashes=(gap.provenance_hash,),
        hypothesis_id=fingerprint,
        result=EvidenceResult.INCONCLUSIVE,
        terminal_state=TerminalState.PARKED_FOR_LACK_OF_TOOLING.value,
        provenance=ProvenanceBlock(
            code_hash="0" * 64,
            env_hash="0" * 64,
            input_hash=gap.provenance_hash,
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
        relitigate_if=(
            RelitigationTrigger(
                condition="a simulator was added that supports this hypothesis",
                check_fn=check_fn,
                last_evaluated_at=None,
                currently_satisfied=False,
            ),
        ),
        council_verdict_hashes=(),
        run_report_hash=None,
    )
    return _finalize(entry)


class _MetadataCapturingG0:
    """A G0 dispatcher that records the metadata it was handed, then passes.

    Used to observe that the orchestrator set ``skip_dedup`` on the G0 body's context
    (the satisfied-branch contract). It records into ``captured`` and otherwise mimics
    the mock G0 (a pure check that emits no artifact and passes).
    """

    def __init__(self, captured: dict[str, GateMetadataValue]) -> None:
        self._captured = captured

    def __call__(self, context: GateContext) -> GateResult:
        self._captured.update(context.metadata)
        return GateResult(
            gate=Gate.G0_DOMAIN,
            outcome=GateOutcome.PASS,
            output_artifact_hash=None,
            duration_s=0.0,
            cost_usd=0.0,
            notes="captured G0",
            metadata={},
            next_step=Gate.TERMINATE,
        )


def _manifest(run_dir: Path) -> dict[str, object]:
    raw = json.loads((run_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return {str(key): value for key, value in raw.items()}


def test_no_prior_entry_runs_a_normal_cycle(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
) -> None:
    """An empty ledger (no prior for the fingerprint) -> the cycle runs G0..G6
    normally and does NOT dedup-skip."""
    run_dir = tmp_path / "cycle-noprior"
    machine = StateMachine(
        cycle_id="cycle-noprior",  # type: ignore[arg-type]  # CycleId is a NewType[str]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=ledger,
        mock_mode=True,
    )

    entry = machine.run_cycle(seed_gap)

    assert entry.terminal_state != TerminalState.DEDUP_SKIP.value
    assert len(_manifest(run_dir)["gate_sequence"]) == 9  # type: ignore[arg-type]


def test_prior_with_no_satisfied_trigger_short_circuits_to_dedup_skip(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
) -> None:
    """A prior entry whose only trigger is unsatisfied -> the cycle short-circuits to
    terminate_dedup_skip (inconclusive) with ZERO gates run (G0 body never executes)."""
    ledger.insert_entry(_prior_entry(seed_gap, _REGISTERED_UNSATISFIED_CHECK))
    run_dir = tmp_path / "cycle-dedup"
    machine = StateMachine(
        cycle_id="cycle-dedup",  # type: ignore[arg-type]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=ledger,
        mock_mode=True,
    )

    entry = machine.run_cycle(seed_gap)

    assert entry.terminal_state == TerminalState.DEDUP_SKIP.value
    assert entry.result is EvidenceResult.INCONCLUSIVE
    # No gate ran: the dedup pre-check fired before the G0 body.
    assert _manifest(run_dir)["gate_sequence"] == []


def test_prior_with_satisfied_trigger_runs_g0_with_skip_dedup(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A prior entry whose trigger IS satisfied -> the cycle runs the G0 body with
    metadata[skip_dedup]=True and proceeds (does not dedup-skip)."""
    satisfied_check = "factory.ledger.triggers.test_external_signal_met"

    def _always_satisfied(_entry_hash: str, _cycle_id: str, _artifact_root: Path) -> bool:
        """A trigger check standing in for an external signal that is now met."""
        return True

    # Register the True-returning check in the ledger's audited registry so the REAL
    # evaluate_triggers reports it satisfied (auto-reverted by monkeypatch).
    monkeypatch.setitem(ledger_queries._TRIGGER_CHECKS, satisfied_check, _always_satisfied)  # noqa: SLF001

    ledger.insert_entry(_prior_entry(seed_gap, satisfied_check))

    # Capture the metadata the G0 body receives; mock the rest of the gates.
    captured: dict[str, GateMetadataValue] = {}
    dispatchers = dict(build_mock_dispatchers())
    dispatchers[Gate.G0_DOMAIN] = _MetadataCapturingG0(captured)

    run_dir = tmp_path / "cycle-relitigate"
    machine = StateMachine(
        cycle_id="cycle-relitigate",  # type: ignore[arg-type]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=ledger,
        dispatchers=dispatchers,
    )

    entry = machine.run_cycle(seed_gap)

    # The G0 body ran and saw skip_dedup=True (re-litigation allowed).
    assert captured.get("skip_dedup") is True
    # The cycle proceeded to a normal terminal rather than dedup-skipping.
    assert entry.terminal_state != TerminalState.DEDUP_SKIP.value
    assert len(_manifest(run_dir)["gate_sequence"]) == 9  # type: ignore[arg-type]
