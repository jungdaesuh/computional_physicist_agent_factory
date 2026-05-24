"""Qualified-track propagation: G2 qualified -> G2.5 intensifies (spec 003 §5.2, §7 #8).

When the G2 worthiness council issues ``qualified`` (passed with caveats), the gate
emits ``QUALIFIED`` and stamps ``qualified_track=True`` BOTH on its ``GateResult``
metadata and on the ``HypothesisSpec`` artifact it re-emits. The route table still
sends G2 -> G2.5 (qualified is a forward edge, not a failure), and G2.5 reads the
flag to run an intensified validation profile.

This wires two contract-faithful dispatchers (a G2 that emits the qualified spec +
metadata, a G2.5 that reads them and records whether it intensified) into the REAL
orchestrator, with the other gates mocked. It asserts the OBSERVABLE propagation the
state machine owns:
  - G2's recorded outcome is QUALIFIED and its route-resolved successor is G2.5;
  - the HypothesisSpec G2.5 received carries qualified_track=True (artifact channel);
  - the cross-gate metadata G2.5 received carries qualified_track=True (metadata
    channel) — so G2.5 ran its intensified path.

A control test confirms a plain ``approve`` (PASS) does NOT set qualified_track, so
the flag genuinely tracks the qualified outcome rather than being always-on.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from factory.artifacts import (
    ArtifactHash,
    Budget,
    ControlDefinition,
    DomainScope,
    ExperimentSpec,
    FidelityTier,
    GapCandidate,
    HypothesisId,
    HypothesisSpec,
    SimulatorId,
    _ArtifactBase,
    load_artifact_verified,
    write_artifact_atomic,
)
from factory.ledger import Ledger
from factory.state_machine.api import Gate, GateOutcome, StateMachine
from factory.state_machine.mock import build_mock_dispatchers
from factory.state_machine.types import GateContext, GateResult


def _finalize[T: _ArtifactBase](artifact: T) -> T:
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _hypothesis_spec(
    hypothesis_id: HypothesisId, parent: ArtifactHash, *, qualified_track: bool
) -> HypothesisSpec:
    return _finalize(
        HypothesisSpec(
            artifact_type="HypothesisSpec",
            created_at=datetime.now(UTC),
            provenance_hash="0" * 64,
            parent_hashes=(parent,),
            hypothesis_id=hypothesis_id,
            parent_gap_hash=parent,
            if_then="If the mock condition holds then the mock metric improves.",
            measurable_metric="mock_metric",
            expected_effect_size=1.0,
            expected_effect_unit="dimensionless",
            confidence_interval=(0.5, 1.5),
            kill_criteria=("mock_metric regresses below baseline",),
            pre_registered_metric="mock_metric",
            qualified_track=qualified_track,
        )
    )


def _experiment_spec(hypothesis_id: HypothesisId, parent: ArtifactHash) -> ExperimentSpec:
    return _finalize(
        ExperimentSpec(
            artifact_type="ExperimentSpec",
            created_at=datetime.now(UTC),
            provenance_hash="0" * 64,
            parent_hashes=(parent,),
            hypothesis_id=hypothesis_id,
            simulator_id=SimulatorId("sim_mock"),
            control_definition=ControlDefinition(
                baseline_simulator_id=SimulatorId("sim_mock"),
                baseline_config={"scale": 1.0},
            ),
            fidelity_ladder=(
                FidelityTier(
                    name="oracle",
                    kind="oracle",
                    cost_estimate_usd=0.0,
                    expected_runtime_seconds=1.0,
                    kill_threshold=None,
                ),
            ),
            seed_set=(0,),
            success_metric="mock_metric",
            kill_criteria=("mock_metric regresses below baseline",),
        )
    )


def _load_hypothesis_spec(context: GateContext) -> HypothesisSpec:
    spec_hash = context.inputs["HypothesisSpec"]
    return load_artifact_verified(
        context.run_dir / "artifacts" / f"{spec_hash}.json", HypothesisSpec
    )


class _QualifyingG2:
    """A G2 dispatcher that issues QUALIFIED and stamps qualified_track on both
    channels — the artifact (re-emitted HypothesisSpec) and the GateResult metadata.
    Models the spec §5.2 G2 contract for a council ``qualified`` decision."""

    def __call__(self, context: GateContext) -> GateResult:
        upstream = _load_hypothesis_spec(context)
        qualified = _hypothesis_spec(
            upstream.hypothesis_id, upstream.parent_gap_hash, qualified_track=True
        )
        output_hash = ArtifactHash(
            write_artifact_atomic(context.run_dir / "artifacts", qualified)
        )
        return GateResult(
            gate=Gate.G2_WORTHINESS,
            outcome=GateOutcome.QUALIFIED,
            output_artifact_hash=output_hash,
            duration_s=0.0,
            cost_usd=0.0,
            notes="G2 qualified",
            metadata={"qualified_track": True},
            next_step=Gate.TERMINATE,
        )


@dataclass
class _IntensityRecordingG25:
    """A G2.5 dispatcher that reads the qualified_track signal and records whether it
    intensified, then emits an ExperimentSpec. ``observed`` captures both propagation
    channels for the test to assert."""

    observed: dict[str, bool] = field(default_factory=dict)

    def __call__(self, context: GateContext) -> GateResult:
        spec = _load_hypothesis_spec(context)
        self.observed["artifact_qualified_track"] = spec.qualified_track
        self.observed["metadata_qualified_track"] = bool(context.metadata.get("qualified_track"))
        self.observed["intensified"] = spec.qualified_track
        experiment = _experiment_spec(spec.hypothesis_id, spec.provenance_hash)
        output_hash = ArtifactHash(
            write_artifact_atomic(context.run_dir / "artifacts", experiment)
        )
        return GateResult(
            gate=Gate.G2_5_TRACTABILITY,
            outcome=GateOutcome.PASS,
            output_artifact_hash=output_hash,
            duration_s=0.0,
            cost_usd=0.0,
            notes="G2.5 intensified" if spec.qualified_track else "G2.5 standard",
            metadata={},
            next_step=Gate.TERMINATE,
        )


def _manifest_record(run_dir: Path, gate: Gate) -> dict[str, object]:
    manifest = json.loads((run_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    for record in manifest["gate_sequence"]:
        if record["gate"] == gate.value:
            return dict(record)
    raise AssertionError(f"gate {gate.value} absent from gate_sequence")


def test_g2_qualified_propagates_qualified_track_to_g2_5(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
) -> None:
    """G2 qualified -> QUALIFIED routed to G2.5; G2.5 receives qualified_track=True on
    both the HypothesisSpec and the cross-gate metadata, and runs intensified."""
    recorder = _IntensityRecordingG25()
    dispatchers = dict(build_mock_dispatchers())
    dispatchers[Gate.G2_WORTHINESS] = _QualifyingG2()
    dispatchers[Gate.G2_5_TRACTABILITY] = recorder

    run_dir = tmp_path / "cycle-qualified"
    machine = StateMachine(
        cycle_id="cycle-qualified",  # type: ignore[arg-type]  # CycleId is a NewType[str]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=ledger,
        dispatchers=dispatchers,
    )
    machine.run_cycle(seed_gap)

    # G2 emitted QUALIFIED and the route table still advances to G2.5.
    g2_record = _manifest_record(run_dir, Gate.G2_WORTHINESS)
    assert g2_record["outcome"] == GateOutcome.QUALIFIED.value
    assert g2_record["next_step"] == Gate.G2_5_TRACTABILITY.value

    # G2.5 read the flag on BOTH channels and intensified.
    assert recorder.observed["artifact_qualified_track"] is True
    assert recorder.observed["metadata_qualified_track"] is True
    assert recorder.observed["intensified"] is True


def test_g2_approve_does_not_set_qualified_track(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
) -> None:
    """Control: a plain G2 PASS (the default mock scenario) leaves qualified_track
    unset, so G2.5 runs the standard (non-intensified) profile."""
    recorder = _IntensityRecordingG25()
    dispatchers = dict(build_mock_dispatchers())  # default: G2 passes (approve)
    dispatchers[Gate.G2_5_TRACTABILITY] = recorder

    machine = StateMachine(
        cycle_id="cycle-approve",  # type: ignore[arg-type]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=tmp_path / "cycle-approve",
        ledger=ledger,
        dispatchers=dispatchers,
    )
    machine.run_cycle(seed_gap)

    assert recorder.observed["artifact_qualified_track"] is False
    assert recorder.observed["metadata_qualified_track"] is False
    assert recorder.observed["intensified"] is False
