"""Public-API behavioral tests for ``factory.surrogate.api``.

The api surface re-exports the OOD calibration/classification helpers and the
training entrypoint that callers must reach through ``factory.surrogate.api``.
These assert observable outputs and the input-validation contract.
"""

from __future__ import annotations

import pytest

from factory.surrogate.api import (
    OODCalibration,
    OODClassification,
    TrainingExample,
    calibrate_ood_threshold,
    classify_ood,
    describe_contract,
    train_knn_surrogate,
)


def test_calibrate_then_classify_round_trips_through_public_api() -> None:
    """A distance at the calibrated boundary is in-distribution; beyond it is OOD."""
    calibration = calibrate_ood_threshold((0.1, 0.2, 0.3, 0.4, 0.5), percentile=95.0)
    assert isinstance(calibration, OODCalibration)
    # Sorted ascending and retained for percentile scoring.
    assert calibration.calibration_distances == (0.1, 0.2, 0.3, 0.4, 0.5)

    inside = classify_ood(calibration.threshold, calibration)
    outside = classify_ood(calibration.threshold + 1.0, calibration)

    assert isinstance(inside, OODClassification)
    assert inside.is_ood is False  # exactly at threshold is not OOD (strict >)
    assert outside.is_ood is True
    assert outside.percentile == 100.0  # exceeds every calibration distance


def test_calibrate_ood_threshold_rejects_empty_calibration_set() -> None:
    """Calibration is meaningless without distances and must fail loudly."""
    with pytest.raises(ValueError, match="must not be empty"):
        calibrate_ood_threshold((), percentile=95.0)


def test_classify_ood_rejects_non_finite_distance() -> None:
    """A non-finite query distance is an integrity violation, not silently absorbed."""
    calibration = calibrate_ood_threshold((1.0, 2.0, 3.0), percentile=90.0)
    with pytest.raises(ValueError, match="finite"):
        classify_ood(float("inf"), calibration)


def test_train_knn_surrogate_is_deterministic_for_identical_inputs() -> None:
    """Two trainings on the same rows yield equal models (deterministic surrogate)."""
    examples = (
        TrainingExample(features=(0.0, 1.0), target=0.0),
        TrainingExample(features=(1.0, 0.0), target=1.0),
        TrainingExample(features=(2.0, 1.0), target=2.0),
    )
    first = train_knn_surrogate(examples, k=2)
    second = train_knn_surrogate(examples, k=2)

    assert first == second
    # Predicting at a training point recovers its target through the public model.
    assert first.predict((1.0, 0.0)).predicted_value == 1.0


def test_describe_contract_declares_the_surrogate_probe_output() -> None:
    """The public contract names SurrogateProbeResult as the produced G3 artifact."""
    contract = describe_contract()
    assert contract.module_name == "surrogate"
    assert contract.produces("SurrogateProbeResult")
