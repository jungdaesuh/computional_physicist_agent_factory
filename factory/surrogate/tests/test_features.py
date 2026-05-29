"""Tests for the SSOT feature extractor (spec 010 §5.1).

The extractor is the single canonical ExperimentSpec -> FeatureVector mapping that
the ledger (training rows) and the G3 gate (inference) both import. These assert it
produces a valid dim-4 FEATURE_SCHEMA vector in the canonical field order and is
deterministic.
"""

from __future__ import annotations

from factory.artifacts import FEATURE_SCHEMA
from factory.surrogate.features import extract_features
from factory.surrogate.tests.conftest import make_experiment_spec


def test_extractor_produces_valid_dim4_vector_from_experiment_spec() -> None:
    """An ExperimentSpec maps to a FEATURE_SCHEMA-valid dim-4 vector (the VERIFY case)."""
    spec = make_experiment_spec(
        metric_value=2.5, solver_residual_norm=1e-6, scale=3.0, seed_count=7
    )
    vector = extract_features(spec)

    assert vector.schema_version == FEATURE_SCHEMA.version
    assert len(vector.values) == FEATURE_SCHEMA.dimension == 4
    # Canonical order: metric_value, solver_residual_norm, scale, seed_count.
    assert vector.values == (2.5, 1e-6, 3.0, 7.0)
    # The boundary check accepts the assembled vector.
    assert FEATURE_SCHEMA.validate_vector(vector.values) == vector.values


def test_extractor_reads_seed_count_from_seed_set() -> None:
    """seed_count (field 3) tracks the seed_set cardinality, not a config knob."""
    assert extract_features(make_experiment_spec(seed_count=2)).values[3] == 2.0
    assert extract_features(make_experiment_spec(seed_count=7)).values[3] == 7.0


def test_extractor_defaults_missing_numeric_knob() -> None:
    """An absent baseline_config knob falls back to its documented default."""
    spec = make_experiment_spec(metric_value=2.0, scale=3.0)
    # Rebuild with `scale` removed from the config to exercise the default path.
    stripped_config = dict(spec.control_definition.baseline_config)
    del stripped_config["scale"]
    stripped = spec.model_copy(
        update={
            "control_definition": spec.control_definition.model_copy(
                update={"baseline_config": stripped_config}
            )
        }
    )
    vector = extract_features(stripped)
    assert vector.values[0] == 2.0  # metric_value preserved
    assert vector.values[2] == 1.0  # scale defaulted to 1.0


def test_extractor_is_deterministic() -> None:
    """The same spec always yields the same vector (deterministic featurizer)."""
    spec = make_experiment_spec(metric_value=0.7, scale=1.3, seed_count=5)
    assert extract_features(spec) == extract_features(spec)
