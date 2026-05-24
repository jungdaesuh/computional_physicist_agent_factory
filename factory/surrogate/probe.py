# probe.py — G3 surrogate probe orchestration (spec 010)
#
# Given a candidate feature vector and whatever training rows the Evidence Ledger
# currently holds for the target observable, this runs the cheap surrogate screen:
#   - cold start (insufficient history): the candidate is out-of-distribution by
#     definition, so the probe escalates directly to the G4 oracle (spec 010 fact 3);
#   - otherwise: train the deterministic kNN surrogate, predict, and use a calibrated
#     OOD threshold to decide pass / fail / escalate.
# The public output is a SurrogateProbeResult artifact consumed by the state machine.

from __future__ import annotations

import datetime
import hashlib
import math
from datetime import UTC
from typing import Literal

from factory.artifacts import (
    ArtifactHash,
    HypothesisId,
    SurrogateProbeResult,
    UncertaintyBlock,
)
from factory.surrogate.ood import calibrate_ood_threshold, classify_ood
from factory.surrogate.training import TrainingExample, train_knn_surrogate

_ZERO_HASH = "0" * 64

# Minimum history before a surrogate is trusted instead of cold-start escalation.
_MIN_TRAINING_ROWS = 5
# Posterior-variance ceiling above which an in-distribution prediction still escalates.
_MAX_CONFIDENT_VARIANCE = 0.25
# Empirical percentile for the OOD distance threshold.
_OOD_PERCENTILE = 95.0


def run_surrogate_probe(
    *,
    hypothesis_id: HypothesisId,
    experiment_spec_hash: ArtifactHash,
    success_metric: str,
    feature_vector: tuple[float, ...],
    training_examples: tuple[TrainingExample, ...],
) -> SurrogateProbeResult:
    """Run the G3 surrogate screen and emit a SurrogateProbeResult.

    Args:
        hypothesis_id: Parent hypothesis under test.
        experiment_spec_hash: Provenance hash of the candidate ExperimentSpec.
        success_metric: Observable the surrogate predicts.
        feature_vector: Numeric features describing the candidate.
        training_examples: Ledger-sourced (features, target) rows for this observable.

    Returns:
        A SurrogateProbeResult whose ``pass_vs_baseline`` is ``escalate`` on cold
        start or OOD, else ``pass`` for a confident in-distribution prediction.
    """
    feature_hash = hashlib.sha256(
        ",".join(repr(x) for x in feature_vector).encode("utf-8")
    ).hexdigest()

    # Cold start: not enough history to trust a cheap prediction → go to the oracle.
    if len(training_examples) < _MIN_TRAINING_ROWS:
        return _escalate(
            hypothesis_id=hypothesis_id,
            experiment_spec_hash=experiment_spec_hash,
            success_metric=success_metric,
            feature_hash=feature_hash,
            reason_model_id="cold-start-knn",
            n_rows=len(training_examples),
        )

    model = train_knn_surrogate(training_examples)
    prediction = model.predict(feature_vector)

    # Calibrate OOD from each training point's nearest-neighbour distance.
    calibration_distances = _nearest_neighbour_distances(model.projected_features)
    query_distance = (
        sum(prediction.neighbor_distances) / len(prediction.neighbor_distances)
        if prediction.neighbor_distances
        else 0.0
    )
    calibration = calibrate_ood_threshold(calibration_distances, percentile=_OOD_PERCENTILE)
    classification = classify_ood(query_distance, calibration)

    std = prediction.posterior_variance**0.5
    uncertainty = UncertaintyBlock(
        metric_name=success_metric,
        point_estimate=prediction.predicted_value,
        ci_lower=prediction.predicted_value - 1.96 * std,
        ci_upper=prediction.predicted_value + 1.96 * std,
        ci_method="t_interval",
        n_seeds=len(prediction.neighbor_distances),
    )

    decision: Literal["pass", "fail", "escalate"]
    if classification.is_ood or prediction.posterior_variance > _MAX_CONFIDENT_VARIANCE:
        decision = "escalate"
    else:
        decision = "pass"

    result = SurrogateProbeResult(
        artifact_type="SurrogateProbeResult",
        created_at=datetime.datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(experiment_spec_hash,),
        hypothesis_id=hypothesis_id,
        experiment_spec_hash=experiment_spec_hash,
        predicted_value=prediction.predicted_value,
        uncertainty=uncertainty,
        ood_flag=classification.is_ood,
        ood_distance_percentile=classification.percentile,
        pass_vs_baseline=decision,
        surrogate_model_id=f"knn-k{model.k}-pca{model.pca_dimension}",
        feature_vector_hash=feature_hash,
    )
    return result.model_copy(update={"provenance_hash": result.compute_hash()})


def _escalate(
    *,
    hypothesis_id: HypothesisId,
    experiment_spec_hash: ArtifactHash,
    success_metric: str,
    feature_hash: str,
    reason_model_id: str,
    n_rows: int,
) -> SurrogateProbeResult:
    result = SurrogateProbeResult(
        artifact_type="SurrogateProbeResult",
        created_at=datetime.datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(experiment_spec_hash,),
        hypothesis_id=hypothesis_id,
        experiment_spec_hash=experiment_spec_hash,
        predicted_value=0.0,
        uncertainty=UncertaintyBlock(
            metric_name=success_metric,
            point_estimate=0.0,
            ci_lower=0.0,
            ci_upper=0.0,
            ci_method="t_interval",
            n_seeds=n_rows,
        ),
        ood_flag=True,
        ood_distance_percentile=100.0,
        pass_vs_baseline="escalate",
        surrogate_model_id=reason_model_id,
        feature_vector_hash=feature_hash,
    )
    return result.model_copy(update={"provenance_hash": result.compute_hash()})


def _nearest_neighbour_distances(
    projected_features: tuple[tuple[float, ...], ...],
) -> tuple[float, ...]:
    """Distance from each training point to its nearest distinct neighbour."""
    distances: list[float] = []
    for i, point in enumerate(projected_features):
        nearest = min(
            (
                _euclidean(point, other)
                for j, other in enumerate(projected_features)
                if j != i
            ),
            default=0.0,
        )
        distances.append(nearest)
    return tuple(distances) if distances else (0.0,)


def _euclidean(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    return math.sqrt(sum((a - b) ** 2 for a, b in zip(left, right, strict=True)))


__all__ = ["run_surrogate_probe"]
