# probe.py — G3 surrogate probe orchestration (spec 010 §5.3).
#
# Given a candidate's FEATURE_SCHEMA feature vector and whatever training rows the
# Evidence Ledger currently holds for the observable, this runs the cheap G3 screen
# and emits a SurrogateProbeResult consumed by the state machine:
#   - cold start (insufficient history): the candidate has no trustworthy support,
#     so the probe escalates directly to the G4 oracle (spec 010 fact 3);
#   - otherwise: fit a REAL backend (default scikit-learn random forest) + the
#     mandatory PCA + leave-one-out kNN OOD detector, predict value + calibrated
#     uncertainty, and gate pass / fail / escalate. OOD or low-confidence -> escalate
#     (never a pass); else compare the prediction (with a k-sigma margin) against the
#     baseline in the observable's direction -> pass iff it strictly beats baseline.
#
# The feature vector is validated against FEATURE_SCHEMA at the boundary: the
# historical 3-vs-4 dimension mismatch is now impossible (the ledger training rows
# and this candidate are both built by the SSOT extractor, dim 4), and any future
# drift fails loudly here instead of silently mis-fitting.

from __future__ import annotations

import datetime
import hashlib
import logging
from datetime import UTC
from typing import Literal

from factory.artifacts import (
    FEATURE_SCHEMA,
    ArtifactHash,
    HypothesisId,
    SurrogateProbeResult,
    UncertaintyBlock,
)
from factory.surrogate.events import (
    EVENT_ESCALATION,
    EVENT_PREDICT,
    emit_event,
)
from factory.surrogate.training import TrainingExample, train_surrogate
from factory.surrogate.types import Directionality

logger = logging.getLogger("factory.surrogate.probe")

_ZERO_HASH = "0" * 64

# Minimum history before a surrogate is trusted instead of cold-start escalation.
# Below this the candidate routes straight to the oracle (spec 010 fact 3).
_MIN_TRAINING_ROWS = 5
# Posterior-sigma ceiling above which an in-distribution prediction still escalates
# (carried as confidence_too_low). Per-observable cards override this in the
# persistent registry; the live probe uses a conservative default.
_DEFAULT_CONFIDENCE_FLOOR = 1.0
# k-sigma margin for the baseline comparison (spec 010 §5.6).
_DEFAULT_MARGIN_K = 2.0


def _beats_baseline(
    *,
    predicted: float,
    sigma: float,
    baseline: float,
    directionality: Directionality,
    margin_k: float,
) -> bool:
    """Whether the prediction with a k-sigma margin strictly beats baseline (spec §5.6)."""
    if directionality == "higher_is_better":
        return predicted - margin_k * sigma > baseline
    return predicted + margin_k * sigma < baseline


def run_surrogate_probe(
    *,
    hypothesis_id: HypothesisId,
    experiment_spec_hash: ArtifactHash,
    success_metric: str,
    feature_vector: tuple[float, ...],
    training_examples: tuple[TrainingExample, ...],
    baseline_value: float | None = None,
    directionality: Directionality = "higher_is_better",
    confidence_floor: float = _DEFAULT_CONFIDENCE_FLOOR,
    margin_k: float = _DEFAULT_MARGIN_K,
) -> SurrogateProbeResult:
    """Run the G3 surrogate screen and emit a SurrogateProbeResult.

    Args:
        hypothesis_id: parent hypothesis under test.
        experiment_spec_hash: provenance hash of the candidate ExperimentSpec.
        success_metric: observable the surrogate predicts.
        feature_vector: the candidate's FEATURE_SCHEMA feature vector (dim 4).
        training_examples: ledger-sourced (features, target) rows for this observable.
        baseline_value: the relevant baseline to beat; ``None`` -> escalate
            (the surrogate cannot certify "beats baseline" without one — spec §5.3).
        directionality: whether lower or higher predicted values are better.
        confidence_floor: sigma above which the prediction escalates.
        margin_k: k-sigma margin for the baseline comparison.

    Returns:
        A SurrogateProbeResult whose ``pass_vs_baseline`` is ``escalate`` on cold
        start / OOD / low-confidence / missing-baseline, ``fail`` when the prediction
        does not beat the baseline, else ``pass``.
    """
    # Boundary check: wrong-arity vectors fail loudly here (permanent 3-vs-4 fix).
    FEATURE_SCHEMA.validate_vector(feature_vector)
    feature_hash = hashlib.sha256(
        ",".join(repr(x) for x in feature_vector).encode("utf-8")
    ).hexdigest()

    # Cold start: not enough history to trust a cheap prediction -> oracle.
    if len(training_examples) < _MIN_TRAINING_ROWS:
        emit_event(
            EVENT_ESCALATION,
            {
                "observable": success_metric,
                "model_id": "cold-start",
                "ood_flag": True,
                "confidence_too_low": False,
            },
        )
        return _escalate_cold_start(
            hypothesis_id=hypothesis_id,
            experiment_spec_hash=experiment_spec_hash,
            success_metric=success_metric,
            feature_hash=feature_hash,
            baseline_value=baseline_value,
            n_rows=len(training_examples),
        )

    surrogate = train_surrogate(training_examples, kind="random_forest")
    prediction = surrogate.predict(feature_vector)
    confidence_too_low = prediction.sigma > confidence_floor

    decision: Literal["pass", "fail", "escalate"]
    if prediction.ood_flag or confidence_too_low:
        decision = "escalate"
    elif baseline_value is None:
        # No baseline -> cannot certify "beats baseline" -> escalate (spec §5.3 step 7).
        decision = "escalate"
    elif _beats_baseline(
        predicted=prediction.predicted_value,
        sigma=prediction.sigma,
        baseline=baseline_value,
        directionality=directionality,
        margin_k=margin_k,
    ):
        decision = "pass"
    else:
        decision = "fail"

    if decision == "escalate":
        emit_event(
            EVENT_ESCALATION,
            {
                "observable": success_metric,
                "model_id": surrogate.model_id,
                "ood_flag": prediction.ood_flag,
                "confidence_too_low": confidence_too_low,
            },
        )
    emit_event(
        EVENT_PREDICT,
        {
            "observable": success_metric,
            "model_id": surrogate.model_id,
            "ood_flag": prediction.ood_flag,
            "predicted_value": prediction.predicted_value,
            "uncertainty": prediction.sigma,
        },
    )

    ood_percentile = 100.0 if prediction.ood_flag else 0.0
    uncertainty = UncertaintyBlock(
        metric_name=success_metric,
        point_estimate=prediction.predicted_value,
        ci_lower=prediction.predicted_value - 1.96 * prediction.sigma,
        ci_upper=prediction.predicted_value + 1.96 * prediction.sigma,
        ci_method="t_interval",
        n_seeds=surrogate.n_examples,
    )
    result = SurrogateProbeResult(
        artifact_type="SurrogateProbeResult",
        created_at=datetime.datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(experiment_spec_hash,),
        hypothesis_id=hypothesis_id,
        experiment_spec_hash=experiment_spec_hash,
        predicted_value=prediction.predicted_value,
        uncertainty=uncertainty,
        ood_flag=prediction.ood_flag,
        ood_distance_percentile=ood_percentile,
        pass_vs_baseline=decision,
        surrogate_model_id=surrogate.model_id,
        feature_vector_hash=feature_hash,
        baseline_value=baseline_value,
        confidence_too_low=confidence_too_low,
    )
    return result.model_copy(update={"provenance_hash": result.compute_hash()})


def _escalate_cold_start(
    *,
    hypothesis_id: HypothesisId,
    experiment_spec_hash: ArtifactHash,
    success_metric: str,
    feature_hash: str,
    baseline_value: float | None,
    n_rows: int,
) -> SurrogateProbeResult:
    """Build the cold-start escalation result (no model trained)."""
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
        surrogate_model_id="cold-start",
        feature_vector_hash=feature_hash,
        baseline_value=baseline_value,
        confidence_too_low=False,
    )
    return result.model_copy(update={"provenance_hash": result.compute_hash()})


__all__ = ["run_surrogate_probe"]
