# ood.py — Mandatory OOD detector: PCA + leave-one-out kNN (spec 010 §5.4).
#
# This is the central defense against SPEC.md §10.6 (a surrogate confidently
# extrapolating into a region it has no training support for). It is fit ONCE at
# train time, persisted alongside the model, and NEVER recomputes its threshold at
# predict time — the prior implementation recomputed a non-commensurable
# nearest-neighbour-min threshold on every predict, breaking the false-positive
# guarantee. Here the load-bearing cutoff is cached as `threshold_distance`.
#
# Pipeline (spec 010 §5.4, in order):
#   a. Fit PCA on the training matrix; retain the top components covering >=0.95
#      cumulative variance, capped at 20. All scoring happens in this reduced space
#      (Mahalanobis-style metrics degrade in the ~80-dim raw boundary-coefficient
#      space; PCA keeps the detector well-behaved at d<=20).
#   b. Project X -> X_pca.
#   c. Fit a kNN index on X_pca (default k=5).
#   d. Compute training leave-one-out kNN distances: for each training point, the
#      mean distance to its k nearest among the OTHER n-1 points. Cache
#      threshold_distance = quantile(loo_distances, percentile).
#
# Commensurability (the prior bug): a fresh candidate is scored as the mean
# distance to its k nearest among ALL n training points; a training point under LOO
# is scored against the other n-1. Both are "mean distance to k nearest training
# points that are not the query itself", so the candidate score and the calibration
# distribution live on the same scale -> pinning the cutoff at the p-th training
# percentile hardcodes the in-distribution false-positive rate at 1 - p.

from __future__ import annotations

import logging

import numpy as np
import numpy.typing as npt
from pydantic import BaseModel, ConfigDict, Field
from sklearn.decomposition import PCA
from sklearn.neighbors import NearestNeighbors

logger = logging.getLogger("factory.surrogate.ood")

FloatArray = npt.NDArray[np.float64]

# Spec 010 §5.4: retain components covering >=0.95 cumulative variance, cap at 20.
_PCA_VARIANCE_TARGET = 0.95
_PCA_MAX_COMPONENTS = 20
# Phase A default k for the knn_pca detector (spec 010 §5.4).
_DEFAULT_KNN_K = 5
# Phase A canonical percentile -> false-positive rate 1 - p = 5% (spec 010 §5.4).
_DEFAULT_PERCENTILE = 0.95


def _select_pca_components(x: FloatArray) -> int:
    """Number of PCA components covering >=0.95 cumulative variance, capped at 20.

    Bounded below by 1 and above by both ``_PCA_MAX_COMPONENTS`` and the feature
    rank available (``min(n_samples, n_features)``) so PCA never over-requests.
    """
    n_samples, n_features = int(x.shape[0]), int(x.shape[1])
    max_rank = min(n_samples, n_features)
    cap = min(_PCA_MAX_COMPONENTS, max_rank)
    if cap <= 1:
        return 1
    probe = PCA(n_components=cap, random_state=0)
    probe.fit(x)
    cumulative: FloatArray = np.cumsum(probe.explained_variance_ratio_).astype(np.float64)
    # First index whose cumulative variance meets the target (+1 -> count).
    meeting = np.argmax(cumulative >= _PCA_VARIANCE_TARGET)
    if cumulative[meeting] < _PCA_VARIANCE_TARGET:
        # Target never reached within the cap; keep the full cap.
        return cap
    return int(meeting) + 1


def _quantile(values: FloatArray, percentile: float) -> float:
    """Linear-interpolated quantile at ``percentile`` in [0, 1] (numpy convention)."""
    return float(np.quantile(values, percentile))


class OODDetector(BaseModel):
    """A fitted PCA + leave-one-out-kNN OOD detector (spec 010 §5.4).

    Holds everything needed to score a fresh candidate at predict time WITHOUT
    refitting or recomputing the threshold: the PCA basis (mean + components), the
    projected training cloud, the neighbour count, and the cached cutoff. Pydantic
    so it round-trips inside the persisted detector blob and validates on load.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    detector_kind: str = "knn_pca"
    knn_k: int = Field(ge=1)
    percentile: float = Field(ge=0.0, le=1.0)
    pca_components: int = Field(ge=1, le=_PCA_MAX_COMPONENTS)
    pca_mean: tuple[float, ...]
    pca_basis: tuple[tuple[float, ...], ...]  # (n_components, n_features)
    projected_training: tuple[tuple[float, ...], ...]  # (n_samples, n_components)
    threshold_distance: float

    @property
    def distance_metric(self) -> str:
        """Human-readable metric label, e.g. ``knn_k5_pca`` (spec 010 §3 OODReport)."""
        return f"knn_k{self.knn_k}_pca"

    def _project(self, x: FloatArray) -> FloatArray:
        """Project raw feature rows into the cached PCA space."""
        mean = np.array(self.pca_mean, dtype=np.float64)
        basis = np.array(self.pca_basis, dtype=np.float64)  # (n_components, n_features)
        return ((x - mean) @ basis.T).astype(np.float64)

    def score(self, features: tuple[float, ...]) -> tuple[float, tuple[int, ...]]:
        """Score one candidate: (mean distance to k nearest training pts, indices).

        Commensurable with the LOO calibration distribution: both measure the mean
        distance to the k nearest training points other than the query itself.
        """
        projected_training = np.array(self.projected_training, dtype=np.float64)
        query = self._project(np.array([features], dtype=np.float64))
        k = min(self.knn_k, projected_training.shape[0])
        finder = NearestNeighbors(n_neighbors=k)
        finder.fit(projected_training)
        distances, indices = finder.kneighbors(query)
        mean_distance = float(distances[0].mean())
        nearest = tuple(int(i) for i in indices[0])
        return mean_distance, nearest

    def is_ood(self, distance: float) -> bool:
        """A candidate is OOD iff its score strictly exceeds the cached cutoff."""
        return distance > self.threshold_distance


def fit_ood_detector(
    x: FloatArray,
    *,
    knn_k: int = _DEFAULT_KNN_K,
    percentile: float = _DEFAULT_PERCENTILE,
) -> OODDetector:
    """Fit the PCA + leave-one-out-kNN OOD detector and cache its threshold.

    Args:
        x: training feature matrix, shape (n_samples, n_features).
        knn_k: neighbour count for the kNN detector (Phase A default 5).
        percentile: training percentile for the cutoff (Phase A default 0.95 ->
            in-distribution false-positive rate 1 - p = 5%).

    Returns:
        A fitted OODDetector whose ``threshold_distance`` is the ``percentile``-th
        quantile of the training leave-one-out kNN distance distribution.
    """
    if x.ndim != 2:
        raise ValueError("OOD training matrix must be 2-D (n_samples, n_features)")
    n_samples = x.shape[0]
    if n_samples < 2:
        raise ValueError("OOD detector needs at least 2 training rows")
    if not 0.0 <= percentile <= 1.0:
        raise ValueError("percentile must be in [0, 1]")

    n_components = _select_pca_components(x)
    pca = PCA(n_components=n_components, random_state=0)
    projected: FloatArray = pca.fit_transform(x).astype(np.float64)

    # Leave-one-out kNN distances: query k+1 neighbours (the first is the point
    # itself at distance 0), drop it, and average the remaining k. Cap k at n-1 so
    # every point has enough distinct neighbours.
    effective_k = min(knn_k, n_samples - 1)
    finder = NearestNeighbors(n_neighbors=effective_k + 1)
    finder.fit(projected)
    distances, _indices = finder.kneighbors(projected)
    loo_distances: FloatArray = distances[:, 1:].mean(axis=1).astype(np.float64)
    threshold = _quantile(loo_distances, percentile)

    return OODDetector(
        detector_kind="knn_pca",
        knn_k=effective_k,
        percentile=percentile,
        pca_components=n_components,
        pca_mean=tuple(float(v) for v in pca.mean_),
        pca_basis=tuple(tuple(float(v) for v in row) for row in pca.components_),
        projected_training=tuple(tuple(float(v) for v in row) for row in projected),
        threshold_distance=threshold,
    )


__all__ = [
    "FloatArray",
    "OODDetector",
    "fit_ood_detector",
]
