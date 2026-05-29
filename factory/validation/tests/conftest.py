# conftest.py — shared fixtures/builders for the validation portfolio tests.
#
# Provides: real RunArtifacts loaded from the committed adapter fixtures (the 6
# real sims), HypothesisSpec / ExperimentSpec builders, a CandidateRunOutput
# builder, and a deterministic cross-simulator runner stub. DAMP over DRY: builders
# expose intent; per-test overrides stay explicit.

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from pathlib import Path

from factory.adapter import RunArtifacts
from factory.artifacts import (
    ControlDefinition,
    ExperimentSpec,
    FidelityTier,
    HypothesisId,
    HypothesisSpec,
    SimulatorId,
)
from factory.artifacts.specifications import FalsifiableClaim
from factory.validation.candidate import CandidateRunOutput, candidate_from_artifacts
from factory.validation.checks.cross_simulator import SecondaryRun

# `FalsifiableClaim` is imported from its canonical definition module above: the
# public `factory.artifacts` re-export is landed by a later step of the sibling W9
# wave, but the frozen model itself is stable on disk here.

_ZERO = "0" * 64
_ADAPTER_FIXTURES = Path(__file__).resolve().parents[2] / "adapter" / "fixtures"

# simulator_id -> pre-registered (shared) observable for each of the 6 real sims.
SIM_METRICS: dict[str, str] = {
    "quantum1d-schrodinger-fd": "ground_state_energy",
    "quantum1d-schrodinger-numerov": "ground_state_energy",
    "classical-orbit-rk": "orbital_energy_drift",
    "classical-orbit-symplectic": "orbital_energy_drift",
    "fieldline-biotsavart": "rotational_transform",
    "fieldline-quadrature": "rotational_transform",
}


def load_artifacts(simulator_id: str, variant: str = "passing") -> RunArtifacts:
    """Load a committed adapter fixture (passing / invariant_violation / runtime_failure)."""
    path = _ADAPTER_FIXTURES / simulator_id / f"{variant}.json"
    return RunArtifacts.model_validate(json.loads(path.read_text(encoding="utf-8")))


def make_hypothesis(
    pre_registered_metric: str,
    *,
    hypothesis_id: str = "hyp-1",
    falsifiable_claim: FalsifiableClaim | None = None,
) -> HypothesisSpec:
    """A HypothesisSpec carrying the pre-registered metric (the firewall anchor).

    `falsifiable_claim` is the optional machine-checkable assertion the acceptance-
    vs-claim check tests the measured metric against; default None keeps the legacy
    free-text-only shape (no claim-mismatch check)."""
    return HypothesisSpec(
        artifact_type="HypothesisSpec",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO,
        hypothesis_id=HypothesisId(hypothesis_id),
        parent_gap_hash=_ZERO,
        if_then="if the design then the metric improves",
        measurable_metric=pre_registered_metric,
        expected_effect_size=1.0,
        expected_effect_unit="unit",
        confidence_interval=(0.0, 1.0),
        kill_criteria=("metric below floor",),
        pre_registered_metric=pre_registered_metric,
        falsifiable_claim=falsifiable_claim,
    )


def make_experiment(
    simulator_id: str, success_metric: str, *, hypothesis_id: str = "hyp-1"
) -> ExperimentSpec:
    """An ExperimentSpec for one simulator (success_metric is the bypass field)."""
    return ExperimentSpec(
        artifact_type="ExperimentSpec",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO,
        hypothesis_id=HypothesisId(hypothesis_id),
        simulator_id=SimulatorId(simulator_id),
        control_definition=ControlDefinition(
            baseline_simulator_id=SimulatorId(simulator_id),
            baseline_config={},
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
        seed_set=(7,),
        success_metric=success_metric,
        kill_criteria=("metric below floor",),
    )


def make_candidate(
    simulator_id: str,
    *,
    variant: str = "passing",
    metric_name: str | None = None,
    seed_values: dict[int, float] | None = None,
    context_paths: tuple[Path, ...] = (),
    code_hash: str = "sha256:codehash",
    env_hash: str = "sha256:envhash",
) -> CandidateRunOutput:
    """Build a CandidateRunOutput from a committed adapter fixture.

    `metric_name` defaults to the sim's pre-registered metric; override it to
    exercise the cherry-pick firewall (a metric swap)."""
    artifacts = load_artifacts(simulator_id, variant)
    pre_reg = SIM_METRICS[simulator_id]
    value = float(artifacts.observables[pre_reg])
    seeds = seed_values or {1: value, 2: value, 3: value}
    candidate = candidate_from_artifacts(
        artifacts,
        hypothesis_id=HypothesisId("hyp-1"),
        primary_simulator_id=simulator_id,
        pre_registered_metric_name=pre_reg,
        seed_values=seeds,
        code_hash=code_hash,
        env_hash=env_hash,
        candidate_context_paths=context_paths,
    )
    # A metric swap (cherry-pick) is modelled by renaming the REPORTED metric while
    # the underlying value/run are real — the firewall must reject it.
    if metric_name is not None and metric_name != pre_reg:
        return dataclasses.replace(candidate, pre_registered_metric_name=metric_name)
    return candidate


class StubCrossRunner:
    """Deterministic cross-simulator runner; configurable agreement/availability."""

    def __init__(
        self,
        *,
        secondary_value: float | None = None,
        tolerance: float = 1.0,
        tolerance_kind: str = "relative",
        tolerance_relative: float | None = None,
        tolerance_absolute: float | None = None,
        secondary_id: str = "stub-secondary",
        available: bool = True,
    ) -> None:
        self._secondary_value = secondary_value
        self._tolerance = tolerance
        self._tolerance_kind = tolerance_kind
        self._tolerance_relative = tolerance_relative
        self._tolerance_absolute = tolerance_absolute
        self._secondary_id = secondary_id
        self._available = available

    def run_secondary(self, *, primary_simulator_id: str, observable: str) -> SecondaryRun | None:
        del primary_simulator_id, observable
        if not self._available or self._secondary_value is None:
            return None
        kind = (
            self._tolerance_kind
            if self._tolerance_kind in ("absolute", "relative", "mixed")
            else "relative"
        )
        return SecondaryRun(
            secondary_simulator_id=self._secondary_id,
            secondary_value=self._secondary_value,
            tolerance=self._tolerance,
            tolerance_kind=kind,  # type: ignore[arg-type]
            tolerance_relative=self._tolerance_relative,
            tolerance_absolute=self._tolerance_absolute,
        )
