# training.py — In-memory real-model training for the live G3 probe (spec 010 §5.2).
#
# The persistent train()/predict() lifecycle (operator-approved, on-disk cards)
# lives in factory.surrogate.api.SurrogateRegistry. THIS module is the in-memory
# fit/predict the G3 gate uses each cycle: it takes the ledger rows currently
# available for the observable, fits a REAL backend (default scikit-learn random
# forest, via factory.surrogate.models) plus the mandatory PCA + leave-one-out kNN
# OOD detector, and answers a single candidate. No constant/toy predictions — this
# is a real fit/predict over the FEATURE_SCHEMA feature space.
#
# `TrainingExample` is the narrow transport row (features + target) the gate builds
# from each ledger row via the SSOT extractor; its arity is validated against
# FEATURE_SCHEMA at construction so the historical 3-vs-4 mismatch is impossible.

from __future__ import annotations

import logging

import numpy as np
from pydantic import BaseModel, ConfigDict, model_validator

from factory.artifacts import FEATURE_SCHEMA
from factory.surrogate.models import FloatArray, SurrogateBackend, build_backend
from factory.surrogate.ood import OODDetector, fit_ood_detector
from factory.surrogate.types import SurrogateKind

logger = logging.getLogger("factory.surrogate.training")


class TrainingExample(BaseModel):
    """One supervised surrogate training row (FEATURE_SCHEMA-pinned features + target)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    features: tuple[float, ...]
    target: float

    @model_validator(mode="after")
    def _validate_arity(self) -> TrainingExample:
        # Boundary check: a row whose arity disagrees with the SSOT schema is
        # rejected here, never silently fit (spec 010 §5.1).
        FEATURE_SCHEMA.validate_vector(self.features)
        return self


class SurrogatePrediction(BaseModel):
    """A single prediction: value, calibrated sigma, and the OOD score."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    predicted_value: float
    sigma: float
    ood_distance: float
    ood_flag: bool
    nearest_training_indices: tuple[int, ...]


class InMemorySurrogate:
    """A fitted backend + OOD detector held in memory for one G3 cycle.

    Not a Pydantic model: it owns a live sklearn estimator. Constructed by
    ``train_surrogate``; answers ``predict`` for a single candidate feature vector.
    """

    def __init__(
        self,
        *,
        kind: SurrogateKind,
        backend: SurrogateBackend,
        detector: OODDetector,
        n_examples: int,
    ) -> None:
        self.kind = kind
        self._backend = backend
        self._detector = detector
        self.n_examples = n_examples

    @property
    def model_id(self) -> str:
        """Stable label for the in-memory model (kind + detector geometry)."""
        return f"{self.kind}-pca{self._detector.pca_components}-k{self._detector.knn_k}"

    @property
    def ood_threshold_distance(self) -> float:
        return self._detector.threshold_distance

    def predict(self, features: tuple[float, ...]) -> SurrogatePrediction:
        """Predict value + uncertainty + OOD verdict for one candidate row."""
        validated = FEATURE_SCHEMA.validate_vector(features)
        x: FloatArray = np.array([validated], dtype=np.float64)
        distance, nearest = self._detector.score(validated)
        y_pred, sigma = self._backend.predict_with_uncertainty(x)
        return SurrogatePrediction(
            predicted_value=y_pred,
            sigma=sigma,
            ood_distance=distance,
            ood_flag=self._detector.is_ood(distance),
            nearest_training_indices=nearest,
        )


def train_surrogate(
    examples: tuple[TrainingExample, ...],
    *,
    kind: SurrogateKind = "random_forest",
    ood_knn_k: int = 5,
    ood_percentile: float = 0.95,
) -> InMemorySurrogate:
    """Fit a real backend + OOD detector on ``examples`` (spec 010 §5.2, in-memory).

    Deterministic given the rows (the backend pins its random_state). Raises if no
    rows are supplied — the cold-start decision is the caller's (the probe escalates
    below the minimum-history floor before ever calling this).
    """
    if not examples:
        raise ValueError("at least one TrainingExample is required")

    feature_rows = np.array([example.features for example in examples], dtype=np.float64)
    targets = np.array([example.target for example in examples], dtype=np.float64)

    backend = build_backend(kind)
    backend.fit(feature_rows, targets)
    detector = fit_ood_detector(feature_rows, knn_k=ood_knn_k, percentile=ood_percentile)
    return InMemorySurrogate(
        kind=kind, backend=backend, detector=detector, n_examples=len(examples)
    )


__all__ = [
    "InMemorySurrogate",
    "SurrogatePrediction",
    "TrainingExample",
    "train_surrogate",
]
