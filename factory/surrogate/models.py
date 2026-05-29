# models.py — Pluggable surrogate backends (spec 010 §2; RF end-to-end).
#
# The cheap-probe ladder's G3 stage needs a REAL fit/predict model family, not the
# prior hand-rolled pure-Python kNN. This module defines a single backend
# interface (SurrogateBackend) behind which Phase A ships ONE real backend wired
# end-to-end — a scikit-learn RandomForestRegressor — and stubs MLP + GP so they
# can be added later without changing the registry. `default_backend()` returns RF.
#
# Determinism: every backend is constructed with a fixed `random_state` so a given
# (training matrix, kind) always yields the same fitted model and predictions.
#
# Uncertainty: `predict_with_uncertainty` returns (y_pred, sigma). For the random
# forest, sigma is the across-tree standard deviation of the per-tree predictions
# (the forest's epistemic spread) — a genuine calibrated-ish signal the predict
# pipeline thresholds against `card.confidence_floor`.

from __future__ import annotations

import logging
from typing import Protocol, runtime_checkable

import numpy as np
import numpy.typing as npt
from sklearn.ensemble import RandomForestRegressor

from factory.surrogate.types import SurrogateKind

logger = logging.getLogger("factory.surrogate.models")

# Fixed seed for every backend so fit/predict is reproducible (spec 010 constraint).
_RANDOM_STATE = 0
# Phase A forest size — small (training sets are 10^2–10^3) but enough trees that
# the across-tree variance is a meaningful uncertainty estimate.
_N_ESTIMATORS = 200

FloatArray = npt.NDArray[np.float64]


@runtime_checkable
class SurrogateBackend(Protocol):
    """The pluggable model interface (spec 010 §2).

    A backend is fit once at train time and then answers `predict_with_uncertainty`.
    Backends are joblib-serializable so the registry can persist them as model.bin.
    """

    kind: SurrogateKind

    def fit(self, x: FloatArray, y: FloatArray) -> None:
        """Fit the backend on the training matrix ``x`` and targets ``y``."""
        ...

    def predict_with_uncertainty(self, x: FloatArray) -> tuple[float, float]:
        """Return ``(y_pred, sigma)`` for a single feature row ``x`` of shape (1, d)."""
        ...


class RandomForestBackend:
    """scikit-learn RandomForestRegressor backend (Phase A default, real end-to-end).

    Uncertainty is the across-tree standard deviation of the per-tree predictions
    — the forest's epistemic spread. Deterministic given ``_RANDOM_STATE``.
    """

    kind: SurrogateKind = "random_forest"

    def __init__(self) -> None:
        self._forest: RandomForestRegressor = RandomForestRegressor(
            n_estimators=_N_ESTIMATORS,
            random_state=_RANDOM_STATE,
            n_jobs=1,  # single-threaded -> deterministic, thread-safe
            bootstrap=True,
        )
        self._fitted: bool = False

    def fit(self, x: FloatArray, y: FloatArray) -> None:
        self._forest.fit(x, y)
        self._fitted = True

    def predict_with_uncertainty(self, x: FloatArray) -> tuple[float, float]:
        if not self._fitted:
            raise RuntimeError("RandomForestBackend.predict before fit")
        # Per-tree predictions for the single query row -> mean is the forest
        # prediction, std is the epistemic uncertainty.
        per_tree = np.array(
            [float(estimator.predict(x)[0]) for estimator in self._forest.estimators_],
            dtype=np.float64,
        )
        y_pred = float(np.mean(per_tree))
        sigma = float(np.std(per_tree))
        return y_pred, sigma


class MLPBackend:
    """Multi-layer-perceptron backend — STUB behind the shared interface (Phase A).

    Reserved for high-dimensional feature vectors (spec 010 §2). Not wired in Phase
    A; constructing/fitting it raises loudly so a config never silently no-ops.
    """

    kind: SurrogateKind = "mlp"

    def fit(self, x: FloatArray, y: FloatArray) -> None:
        raise NotImplementedError(
            "mlp surrogate backend is a Phase B stub; use kind='random_forest'"
        )

    def predict_with_uncertainty(self, x: FloatArray) -> tuple[float, float]:
        raise NotImplementedError(
            "mlp surrogate backend is a Phase B stub; use kind='random_forest'"
        )


class GaussianProcessBackend:
    """Gaussian-process backend — STUB behind the shared interface (Phase A).

    Reserved for best-calibrated uncertainty at small data sizes (spec 010 §2). Not
    wired in Phase A; raises loudly rather than silently returning a toy prediction.
    """

    kind: SurrogateKind = "gaussian_process"

    def fit(self, x: FloatArray, y: FloatArray) -> None:
        raise NotImplementedError(
            "gaussian_process surrogate backend is a Phase B stub; use kind='random_forest'"
        )

    def predict_with_uncertainty(self, x: FloatArray) -> tuple[float, float]:
        raise NotImplementedError(
            "gaussian_process surrogate backend is a Phase B stub; use kind='random_forest'"
        )


def build_backend(kind: SurrogateKind) -> SurrogateBackend:
    """Construct an unfitted backend for ``kind`` (SSOT factory; loud on unknown)."""
    if kind == "random_forest":
        return RandomForestBackend()
    if kind == "mlp":
        return MLPBackend()
    if kind == "gaussian_process":
        return GaussianProcessBackend()
    raise ValueError(f"unknown surrogate kind: {kind!r}")


def default_backend() -> SurrogateBackend:
    """Return the Phase A default backend (random forest)."""
    return RandomForestBackend()


__all__ = [
    "FloatArray",
    "GaussianProcessBackend",
    "MLPBackend",
    "RandomForestBackend",
    "SurrogateBackend",
    "build_backend",
    "default_backend",
]
