"""The 3-vs-4 dimension mismatch is permanently resolved (spec 010 §5.1).

The historical P0 defect: the ledger fabricated a constant 3-tuple while the G3 gate
built a 4-tuple, so the surrogate crashed the moment real ledger history arrived.
These tests pin the SSOT: the extractor and every training row produce exactly
FEATURE_SCHEMA.dimension (4) values, and a wrong-arity vector is rejected LOUDLY at
the boundary rather than silently fit.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from factory.artifacts import FEATURE_SCHEMA
from factory.artifacts.feature_vector import FeatureSchemaDimensionError
from factory.surrogate.features import extract_features
from factory.surrogate.probe import run_surrogate_probe
from factory.surrogate.tests.conftest import learnable_examples, make_experiment_spec
from factory.surrogate.training import TrainingExample


def test_extractor_and_schema_agree_on_dimension_four() -> None:
    """The one schema fixes the arity to 4; the extractor honours it."""
    assert FEATURE_SCHEMA.dimension == 4
    vector = extract_features(make_experiment_spec())
    assert len(vector.values) == 4


def test_training_row_rejects_wrong_arity() -> None:
    """A 3-tuple training row (the old fabricated shape) is rejected at construction."""
    # validate_vector raises FeatureSchemaDimensionError inside the pydantic
    # validator, surfaced as a loud ValidationError naming the arity mismatch.
    with pytest.raises(ValidationError, match="arity 3"):
        TrainingExample(features=(0.5, 0.2, 0.1), target=1.0)


def test_probe_rejects_wrong_arity_candidate_vector() -> None:
    """A wrong-arity candidate vector fails loudly at the probe boundary, not silently."""
    with pytest.raises(FeatureSchemaDimensionError):
        run_surrogate_probe(
            hypothesis_id=make_experiment_spec().hypothesis_id,
            experiment_spec_hash="0" * 64,
            success_metric="iota",
            feature_vector=(0.5, 0.2, 0.1),  # the old 3-tuple
            training_examples=learnable_examples(60),
            baseline_value=1.0,
        )


def test_extracted_candidate_and_training_rows_share_arity() -> None:
    """Inference and training vectors are the same width -> they can be fit together."""
    candidate = extract_features(make_experiment_spec(metric_value=1.0))
    training = learnable_examples(5)
    assert all(len(row.features) == len(candidate.values) for row in training)
