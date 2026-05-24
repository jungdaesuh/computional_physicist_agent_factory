"""Regression tests for the G3 surrogate probe orchestration."""

from __future__ import annotations

from factory.artifacts import HypothesisId
from factory.surrogate.probe import run_surrogate_probe
from factory.surrogate.training import TrainingExample

_ZERO_HASH = "0" * 64


def test_cold_start_escalates_to_oracle() -> None:
    """With insufficient ledger history the probe is OOD and escalates to G4."""
    result = run_surrogate_probe(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        success_metric="iota",
        feature_vector=(1.0, 0.0, 1.0, 1.0),
        training_examples=(),
    )
    assert result.pass_vs_baseline == "escalate"
    assert result.ood_flag is True
    assert result.surrogate_model_id == "cold-start-knn"
    assert result.feature_vector_hash  # non-empty content hash


def test_in_distribution_prediction_passes() -> None:
    """A query near a dense, low-variance training cluster passes the cheap screen."""
    examples = tuple(
        TrainingExample(features=(1.0 + i * 1e-4, 0.0, 1.0, 1.0), target=1.0)
        for i in range(8)
    )
    result = run_surrogate_probe(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        success_metric="iota",
        feature_vector=(1.0, 0.0, 1.0, 1.0),
        training_examples=examples,
    )
    assert result.pass_vs_baseline == "pass"
    assert result.ood_flag is False
    assert result.surrogate_model_id.startswith("knn-")


def test_one_below_minimum_history_still_cold_starts() -> None:
    """Four rows (one short of the five-row minimum) is still cold-start escalation."""
    examples = tuple(
        TrainingExample(features=(1.0 + i * 1e-4, 0.0, 1.0, 1.0), target=1.0) for i in range(4)
    )
    result = run_surrogate_probe(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        success_metric="iota",
        feature_vector=(1.0, 0.0, 1.0, 1.0),
        training_examples=examples,
    )
    assert result.pass_vs_baseline == "escalate"
    assert result.ood_flag is True
    assert result.surrogate_model_id == "cold-start-knn"
    # Cold start has no trained neighbours, so the uncertainty interval is degenerate.
    assert result.uncertainty.ci_lower == 0.0
    assert result.uncertainty.ci_upper == 0.0
    assert result.ood_distance_percentile == 100.0


def test_query_far_from_training_cluster_is_classified_ood_and_escalates() -> None:
    """A candidate far outside the trained support is OOD by distance and escalates to G4."""
    cluster = tuple(
        TrainingExample(features=(0.0 + i * 1e-3, 0.0, 0.0, 0.0), target=1.0) for i in range(8)
    )
    result = run_surrogate_probe(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        success_metric="iota",
        feature_vector=(100.0, 0.0, 0.0, 0.0),
        training_examples=cluster,
    )
    assert result.ood_flag is True
    assert result.ood_distance_percentile == 100.0
    assert result.pass_vs_baseline == "escalate"
    assert result.surrogate_model_id.startswith("knn-")  # a model WAS trained (not cold start)


def test_high_variance_neighbourhood_escalates_even_when_in_distribution() -> None:
    """An in-distribution query whose neighbours disagree escalates on posterior variance."""
    # Targets alternate sharply, so any local neighbourhood has high variance.
    examples = tuple(
        TrainingExample(features=(float(i), 0.0), target=10.0 if i % 2 == 0 else -10.0)
        for i in range(8)
    )
    result = run_surrogate_probe(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        success_metric="iota",
        feature_vector=(3.5, 0.0),  # interior point -> not flagged OOD by distance
        training_examples=examples,
    )
    assert result.ood_flag is False  # distinct from the OOD escalation path
    assert result.pass_vs_baseline == "escalate"
    # Wide neighbour disagreement widens the confidence interval well beyond zero.
    assert result.uncertainty.ci_upper - result.uncertainty.ci_lower > 1.0


def test_in_distribution_pass_emits_self_consistent_provenance_and_interval() -> None:
    """A passing probe records a kNN prediction, a finite CI, and a verifiable hash."""
    examples = tuple(
        TrainingExample(features=(1.0 + i * 1e-4, 0.0, 1.0, 1.0), target=2.0) for i in range(8)
    )
    result = run_surrogate_probe(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        success_metric="iota",
        feature_vector=(1.0, 0.0, 1.0, 1.0),
        training_examples=examples,
    )
    # Prediction recovers the constant target the cluster encodes.
    assert result.predicted_value == 2.0
    assert result.uncertainty.point_estimate == result.predicted_value
    assert result.uncertainty.ci_lower <= result.predicted_value <= result.uncertainty.ci_upper
    assert result.uncertainty.metric_name == "iota"
    # The artifact's provenance hash is internally consistent.
    result.verify_self()
