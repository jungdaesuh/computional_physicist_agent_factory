"""Skip-surrogate propagation: G3 ood_escalation -> G4 oracle-only (spec 003 §5.2, §7 #9).

When the G3 surrogate flags an out-of-distribution candidate it emits
``OOD_ESCALATION`` and stamps ``metadata["skip_surrogate"] = True`` on its
``GateResult``. The route table still sends G3 -> G4 (ood_escalation is a forward
edge), and G4 reads ``skip_surrogate`` to bypass the surrogate-only fast path and run
oracle-only.

Two contract-faithful dispatchers (a G3 that escalates + sets the flag, a G4 that
reads it and records whether it went oracle-only) are wired into the REAL
orchestrator with the other gates mocked. Assertions are on the OBSERVABLE
propagation the state machine owns:
  - G3's recorded outcome is OOD_ESCALATION and its route-resolved successor is G4;
  - the cross-gate metadata G4 received carries skip_surrogate=True, so G4 ran
    oracle-only.

A control test confirms a plain G3 PASS does NOT set skip_surrogate, so G4 runs its
normal surrogate-inclusive path — proving the flag tracks the escalation.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from factory.artifacts import (
    ArtifactHash,
    Budget,
    DomainScope,
    GapCandidate,
    HypothesisId,
    SurrogateProbeResult,
    UncertaintyBlock,
    ValidationResult,
    _ArtifactBase,
    write_artifact_atomic,
)
from factory.ledger import Ledger
from factory.state_machine.api import Gate, GateOutcome, StateMachine
from factory.state_machine.mock import build_mock_dispatchers
from factory.state_machine.types import GateContext, GateResult


def _finalize[T: _ArtifactBase](artifact: T) -> T:
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _surrogate_probe(
    hypothesis_id: HypothesisId, parent: ArtifactHash, *, escalate: bool
) -> SurrogateProbeResult:
    return _finalize(
        SurrogateProbeResult(
            artifact_type="SurrogateProbeResult",
            created_at=datetime.now(UTC),
            provenance_hash="0" * 64,
            parent_hashes=(parent,),
            hypothesis_id=hypothesis_id,
            experiment_spec_hash=parent,
            predicted_value=1.0,
            uncertainty=UncertaintyBlock(
                metric_name="mock_metric",
                point_estimate=1.0,
                ci_lower=0.9,
                ci_upper=1.1,
                ci_method="t_interval",
                n_seeds=5,
            ),
            ood_flag=escalate,
            ood_distance_percentile=0.95 if escalate else 0.1,
            pass_vs_baseline="escalate" if escalate else "pass",
            surrogate_model_id="mock-knn",
            feature_vector_hash="0" * 64,
        )
    )


def _validation_result(hypothesis_id: HypothesisId, parent: ArtifactHash) -> ValidationResult:
    return _finalize(
        ValidationResult(
            artifact_type="ValidationResult",
            created_at=datetime.now(UTC),
            provenance_hash="0" * 64,
            parent_hashes=(parent,),
            hypothesis_id=hypothesis_id,
            experiment_spec_hash=parent,
            per_check_outcomes=(),
            residuals={"mock_metric": 0.0},
            tolerances={"mock_metric": 1e-3},
            cross_simulator_comparison=None,
            reweighted_for_missing_cross_sim=True,
            overall_verdict="pass",
            input_hashes_used=(),
        )
    )


class _EscalatingG3:
    """A G3 dispatcher that flags OOD: emits OOD_ESCALATION and stamps
    skip_surrogate=True on the GateResult metadata (spec §5.2 G3 contract)."""

    def __call__(self, context: GateContext) -> GateResult:
        experiment_hash = context.inputs["ExperimentSpec"]
        probe = _surrogate_probe(
            HypothesisId("hyp-mock"), ArtifactHash(experiment_hash), escalate=True
        )
        output_hash = ArtifactHash(write_artifact_atomic(context.run_dir / "artifacts", probe))
        return GateResult(
            gate=Gate.G3_SURROGATE,
            outcome=GateOutcome.OOD_ESCALATION,
            output_artifact_hash=output_hash,
            duration_s=0.0,
            cost_usd=0.0,
            notes="G3 OOD escalation",
            metadata={"skip_surrogate": True},
            next_step=Gate.TERMINATE,
        )


@dataclass
class _PathRecordingG4:
    """A G4 dispatcher that reads skip_surrogate and records whether it ran
    oracle-only, then emits a passing ValidationResult. ``observed`` captures the
    metadata channel for the test to assert."""

    observed: dict[str, bool] = field(default_factory=dict)

    def __call__(self, context: GateContext) -> GateResult:
        skip_surrogate = bool(context.metadata.get("skip_surrogate"))
        self.observed["metadata_skip_surrogate"] = skip_surrogate
        self.observed["oracle_only"] = skip_surrogate
        experiment_hash = context.inputs["ExperimentSpec"]
        validation = _validation_result(HypothesisId("hyp-mock"), ArtifactHash(experiment_hash))
        output_hash = ArtifactHash(
            write_artifact_atomic(context.run_dir / "artifacts", validation)
        )
        return GateResult(
            gate=Gate.G4_VALIDATION,
            outcome=GateOutcome.PASS,
            output_artifact_hash=output_hash,
            duration_s=0.0,
            cost_usd=0.0,
            notes="G4 oracle-only" if skip_surrogate else "G4 standard portfolio",
            metadata={},
            next_step=Gate.TERMINATE,
        )


def _manifest_record(run_dir: Path, gate: Gate) -> dict[str, object]:
    manifest = json.loads((run_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    for record in manifest["gate_sequence"]:
        if record["gate"] == gate.value:
            return dict(record)
    raise AssertionError(f"gate {gate.value} absent from gate_sequence")


def test_g3_ood_escalation_propagates_skip_surrogate_to_g4(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
) -> None:
    """G3 ood_escalation -> OOD_ESCALATION routed to G4; G4 receives skip_surrogate=True
    on the cross-gate metadata and runs oracle-only."""
    recorder = _PathRecordingG4()
    dispatchers = dict(build_mock_dispatchers())
    dispatchers[Gate.G3_SURROGATE] = _EscalatingG3()
    dispatchers[Gate.G4_VALIDATION] = recorder

    run_dir = tmp_path / "cycle-ood"
    machine = StateMachine(
        cycle_id="cycle-ood",  # type: ignore[arg-type]  # CycleId is a NewType[str]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=ledger,
        dispatchers=dispatchers,
    )
    machine.run_cycle(seed_gap)

    # G3 escalated and the route table still advances to G4.
    g3_record = _manifest_record(run_dir, Gate.G3_SURROGATE)
    assert g3_record["outcome"] == GateOutcome.OOD_ESCALATION.value
    assert g3_record["next_step"] == Gate.G4_VALIDATION.value

    # G4 read skip_surrogate and ran oracle-only.
    assert recorder.observed["metadata_skip_surrogate"] is True
    assert recorder.observed["oracle_only"] is True


def test_g3_pass_does_not_set_skip_surrogate(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
) -> None:
    """Control: a plain G3 PASS (the default mock scenario) leaves skip_surrogate
    unset, so G4 runs its normal surrogate-inclusive portfolio."""
    recorder = _PathRecordingG4()
    dispatchers = dict(build_mock_dispatchers())  # default: G3 passes
    dispatchers[Gate.G4_VALIDATION] = recorder

    machine = StateMachine(
        cycle_id="cycle-pass",  # type: ignore[arg-type]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=tmp_path / "cycle-pass",
        ledger=ledger,
        dispatchers=dispatchers,
    )
    machine.run_cycle(seed_gap)

    assert recorder.observed["metadata_skip_surrogate"] is False
    assert recorder.observed["oracle_only"] is False
