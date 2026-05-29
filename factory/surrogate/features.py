# features.py — SSOT feature extraction (spec 010 §5.1; FEATURE_SCHEMA owner).
#
# THE single canonical mapping `ExperimentSpec -> FeatureVector`. Three modules
# must build identically-shaped, identically-ordered vectors or the G3 surrogate
# is incoherent:
#   - factory.ledger        builds TRAINING rows  (it calls extract_features on the
#                           candidate ExperimentSpec backing each EvidenceLedgerEntry)
#   - factory.surrogate     fits/queries the MODEL (training + inference vectors)
#   - factory.state_machine builds the INFERENCE vector at the G3 gate
#
# This module is the ONE owner of that mapping. The ledger wave (spec 012) and the
# G3 gate (spec 003) import `extract_features` from here instead of reimplementing
# it — that permanently resolves the historical 3-vs-4 dimension mismatch (the
# ledger used to fabricate a constant 3-tuple (0.5,0.2,0.1); the gate built a
# 4-tuple). The arity is pinned to `FEATURE_SCHEMA.dimension` and every produced
# vector passes `FEATURE_SCHEMA.validate_vector` at this boundary, so a vector of
# the wrong arity is rejected loudly here, not silently fit downstream.
#
# Changing the schema (adding/removing/reordering a field) bumps FEATURE_SCHEMA.version,
# which invalidates every persisted surrogate (a v1 model cannot score a v2 vector).

from __future__ import annotations

import logging

from factory.artifacts import FEATURE_SCHEMA, ExperimentSpec, FeatureSchema
from factory.surrogate.types import FeatureVector

logger = logging.getLogger("factory.surrogate.features")


def _numeric(
    baseline_config: dict[str, str | int | float | bool], key: str, default: float
) -> float:
    """Read a numeric scalar from ``baseline_config``; ``default`` when absent/non-numeric.

    ``bool`` is excluded explicitly (it is an ``int`` subclass in Python but is a
    flag, not a measurement) so a stray boolean knob never leaks into the vector.
    """
    value = baseline_config.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value)


def extract_features(
    candidate: ExperimentSpec,
    *,
    schema: FeatureSchema = FEATURE_SCHEMA,
) -> FeatureVector:
    """Canonical, versioned ``ExperimentSpec -> FeatureVector`` mapping (SSOT).

    Produces the ordered dim-``schema.dimension`` vector every consumer (ledger
    training-row construction, surrogate fit/inference, the G3 gate) must build.
    The order is FEATURE_SCHEMA.fields exactly:

        0 metric_value         candidate's primary observable / objective value
        1 solver_residual_norm final solver residual (numerical-convergence signal)
        2 scale                problem-scale knob from the control baseline_config
        3 seed_count           number of seeds in the experiment's seed_set

    The first three are read from ``control_definition.baseline_config`` (the
    candidate's numeric knobs); ``seed_count`` is the cardinality of ``seed_set``.
    The values are validated against ``schema`` (arity check) at this boundary, so
    a schema/extractor drift fails loudly here rather than silently mis-fitting.

    Args:
        candidate: the ExperimentSpec to featurize.
        schema: the feature schema to validate against (defaults to the SSOT
            FEATURE_SCHEMA; injectable for forward-compat / tests).

    Returns:
        A FeatureVector whose ``values`` arity equals ``schema.dimension`` and whose
        ``schema_version`` records the schema that produced it.

    Raises:
        FeatureSchemaDimensionError: if the assembled vector's arity disagrees with
            ``schema.dimension`` (an extractor-vs-schema contract violation).
    """
    config = candidate.control_definition.baseline_config
    values = (
        _numeric(config, "metric_value", 1.0),
        _numeric(config, "solver_residual_norm", 0.0),
        _numeric(config, "scale", 1.0),
        float(len(candidate.seed_set)),
    )
    # Boundary check: turns a silent dimension mismatch into a loud, attributable
    # failure right where the vector is built (spec 010 §5.1).
    validated = schema.validate_vector(values)
    return FeatureVector(values=validated, schema_version=schema.version)


__all__ = ["extract_features"]
