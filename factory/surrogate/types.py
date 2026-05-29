# types.py — Module-local types for the surrogate module (spec 010 §3/§4).
#
# Shared cross-module artifacts (SurrogateProbeResult, ExperimentSpec) live in
# factory/artifacts/. These are the surrogate-INTERNAL contracts: the metadata
# card persisted as card.json, the narrow training-data query, the OOD diagnostic
# report, and the schema-pinned feature vector produced by features.extract_features.
#
# Persisted types are Pydantic models (frozen, extra="forbid") so they validate on
# load and round-trip as JSON — matching the repo's immutable-artifact convention
# and giving a loud failure when an on-disk card.json is corrupt or schema-drifted.

from __future__ import annotations

import logging
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from factory.artifacts import FEATURE_SCHEMA, ArtifactHash

logger = logging.getLogger("factory.surrogate.types")

# Pluggable surrogate backend kinds (spec 010 §2). Phase A ships a real
# random_forest end-to-end; mlp/gaussian_process are stubbed behind the same
# interface (factory.surrogate.models) and raise a loud not-yet-available error.
SurrogateKind = Literal["random_forest", "mlp", "gaussian_process"]

# OOD detector kinds (spec 010 §5.4). knn_pca is the Phase A default; the others
# are opt-in backstops.
OODDetectorKind = Literal["knn_pca", "mahalanobis", "isolation_forest"]

# Observable directionality (spec 010 §5.6) — whether a smaller or larger predicted
# value is "better" when comparing against the baseline at G3.
Directionality = Literal["lower_is_better", "higher_is_better"]


class FeatureVector(BaseModel):
    """A schema-pinned surrogate feature vector (spec 010 §5.1).

    The output of ``features.extract_features``. ``values`` arity is enforced to
    equal the ``FEATURE_SCHEMA`` dimension for ``schema_version`` so a wrong-arity
    vector can never be constructed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    values: tuple[float, ...]
    schema_version: int

    @model_validator(mode="after")
    def _validate_arity(self) -> FeatureVector:
        # SSOT: the only schema version this build knows is FEATURE_SCHEMA.version.
        if self.schema_version != FEATURE_SCHEMA.version:
            raise ValueError(
                f"feature vector schema_version {self.schema_version} != current "
                f"FEATURE_SCHEMA.version {FEATURE_SCHEMA.version}"
            )
        if len(self.values) != FEATURE_SCHEMA.dimension:
            raise ValueError(
                f"feature vector arity {len(self.values)} != FEATURE_SCHEMA "
                f"dimension {FEATURE_SCHEMA.dimension}"
            )
        return self


class TrainingDataQuery(BaseModel):
    """Narrow query parameter object passed to ``EvidenceLedgerReader.query_observable``.

    Spec 010 §3 contract: filters ledger rows to one observable + simulator family,
    requires complete provenance by default, and enforces a training-set floor.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    observable: str
    simulator_family: str | None = None
    min_provenance_complete: bool = True
    min_rows: int = Field(default=50, ge=1)
    max_rows: int | None = None


class SurrogateCard(BaseModel):
    """Frozen metadata for a trained surrogate; persisted as ``card.json`` (spec 010 §3).

    Carries the training-set hash (provenance anchor), held-out metrics, the OOD
    detector configuration (including the cached percentile that reproduces the
    cutoff), the per-observable directionality + margin used at the baseline gate,
    and the confidence floor above which a prediction escalates. Exactly one card
    per observable has ``active=true`` (the registry enforces this).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_id: str
    observable: str
    surrogate_kind: SurrogateKind
    training_set_hash: ArtifactHash
    n_training_examples: int = Field(ge=1)
    feature_schema_version: int
    trained_at: str  # ISO8601
    metrics: dict[str, float]  # held-out rmse, r2, calibration_error
    ood_detector_kind: OODDetectorKind
    ood_threshold_percentile: float = Field(ge=0.0, le=1.0)
    ood_pca_components: int = Field(ge=1, le=20)
    ood_knn_k: int = Field(ge=1)
    confidence_floor: float = Field(gt=0.0)
    directionality: Directionality
    baseline_margin_k: float = Field(default=2.0, ge=0.0)
    active: bool
    notes: str = ""


class OODReport(BaseModel):
    """Diagnostic output of ``SurrogateRegistry.ood_check`` (spec 010 §3).

    Runs only the OOD check (no value prediction); used by spec 003 for diagnostics
    and by the runbook's calibration step.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    observable: str
    model_id: str
    ood_flag: bool
    distance_metric: str  # e.g. "knn_k5_pca"
    distance_value: float
    threshold_distance: float
    nearest_training_indices: tuple[int, ...]


__all__ = [
    "Directionality",
    "FeatureVector",
    "OODDetectorKind",
    "OODReport",
    "SurrogateCard",
    "SurrogateKind",
    "TrainingDataQuery",
]
