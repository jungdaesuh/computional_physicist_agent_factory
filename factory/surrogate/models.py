# models.py — Pluggable surrogate backends (spec 010 §2; spec §4 G3).
#
# The cheap-probe ladder's G3 stage needs a REAL fit/predict model family, not the
# prior hand-rolled pure-Python kNN. This module defines a single backend
# interface (SurrogateBackend) behind which three real backends ship: a
# scikit-learn RandomForestRegressor (the `default_backend()`), a Gaussian-process
# regressor, and a deep ensemble of MLP regressors. All three share the same fit /
# predict_with_uncertainty contract so the registry persists any of them as model.bin.
#
# Determinism: every backend is constructed with a fixed `random_state` (or, for the
# MLP ensemble, a fixed family of seeds) so a given (training matrix, kind) always
# yields the same fitted model and predictions.
#
# Uncertainty: `predict_with_uncertainty` returns (y_pred, sigma). Each backend
# produces a genuine epistemic spread the predict pipeline thresholds against
# `card.confidence_floor`:
#   - random forest: across-tree std of the per-tree predictions.
#   - gaussian process: the posterior std from `predict(x, return_std=True)`.
#   - mlp: across-member std of an N-member deep ensemble.

from __future__ import annotations

import logging
from typing import Protocol, runtime_checkable

import numpy as np
import numpy.typing as npt
from sklearn.ensemble import RandomForestRegressor
from sklearn.gaussian_process import GaussianProcessRegressor
from sklearn.gaussian_process.kernels import RBF, ConstantKernel, WhiteKernel
from sklearn.neural_network import MLPRegressor

from factory.surrogate.types import SurrogateKind

logger = logging.getLogger("factory.surrogate.models")

# Fixed seed for every backend so fit/predict is reproducible (spec 010 constraint).
_RANDOM_STATE = 0
# Phase A forest size — small (training sets are 10^2–10^3) but enough trees that
# the across-tree variance is a meaningful uncertainty estimate.
_N_ESTIMATORS = 200
# Deep-ensemble size for the MLP backend (Lakshminarayanan et al. 2017). Five
# members is the standard small-ensemble size: enough for a meaningful across-member
# std at Phase-A data sizes (10^2–10^3 points), cheap enough to fit serially.
_MLP_ENSEMBLE_SIZE = 5
# Hidden topology for each MLP member — a modest two-layer net, ample capacity for
# the dim-4 FEATURE_SCHEMA feature space without overfitting Phase-A-sized sets.
_MLP_HIDDEN_LAYER_SIZES = (64, 64)
# Iteration ceiling per MLP member; the L-BFGS solver converges well within this on
# Phase-A sets, and the cap keeps fit cost bounded and deterministic.
_MLP_MAX_ITER = 2000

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
    """Deep-ensemble MLP backend (spec 010 §2; high-dimensional feature vectors).

    Fits ``_MLP_ENSEMBLE_SIZE`` independent ``MLPRegressor`` members, each with a
    distinct fixed seed derived from ``_RANDOM_STATE``. The prediction is the mean
    across members and sigma is the across-member standard deviation — the ensemble's
    epistemic disagreement, which shrinks where the members agree (dense training
    support) and widens where they diverge. Deterministic given the seed family.
    """

    kind: SurrogateKind = "mlp"

    def __init__(self) -> None:
        # Distinct, deterministic seeds so members disagree by initialization rather
        # than collapsing to one identical fit (which would yield sigma == 0).
        self._members: tuple[MLPRegressor, ...] = tuple(
            MLPRegressor(
                hidden_layer_sizes=_MLP_HIDDEN_LAYER_SIZES,
                solver="lbfgs",  # batch solver -> deterministic, good on small sets
                max_iter=_MLP_MAX_ITER,
                random_state=_RANDOM_STATE + member_index,
            )
            for member_index in range(_MLP_ENSEMBLE_SIZE)
        )
        self._fitted: bool = False

    def fit(self, x: FloatArray, y: FloatArray) -> None:
        for member in self._members:
            member.fit(x, y)
        self._fitted = True

    def predict_with_uncertainty(self, x: FloatArray) -> tuple[float, float]:
        if not self._fitted:
            raise RuntimeError("MLPBackend.predict before fit")
        per_member = np.array(
            [float(member.predict(x)[0]) for member in self._members],
            dtype=np.float64,
        )
        y_pred = float(np.mean(per_member))
        sigma = float(np.std(per_member))
        return y_pred, sigma


class GaussianProcessBackend:
    """Gaussian-process backend (spec 010 §2; best-calibrated uncertainty, small data).

    Wraps ``GaussianProcessRegressor`` with a ConstantKernel * RBF + WhiteKernel
    composite: the RBF learns the signal length-scale, the WhiteKernel absorbs
    observation noise, and ``normalize_y`` centers non-zero-mean targets. The
    posterior standard deviation from ``predict(x, return_std=True)`` is a genuine
    calibrated epistemic sigma — small near training points, large far from them.
    Deterministic given ``_RANDOM_STATE``.
    """

    kind: SurrogateKind = "gaussian_process"

    def __init__(self) -> None:
        kernel = (
            ConstantKernel(constant_value=1.0) * RBF(length_scale=1.0)
            + WhiteKernel(noise_level=1.0)
        )
        self._gp: GaussianProcessRegressor = GaussianProcessRegressor(
            kernel=kernel,
            normalize_y=True,
            random_state=_RANDOM_STATE,
        )
        self._fitted: bool = False

    def fit(self, x: FloatArray, y: FloatArray) -> None:
        self._gp.fit(x, y)
        self._fitted = True

    def predict_with_uncertainty(self, x: FloatArray) -> tuple[float, float]:
        if not self._fitted:
            raise RuntimeError("GaussianProcessBackend.predict before fit")
        mean, std = self._gp.predict(x, return_std=True)
        return float(mean[0]), float(std[0])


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
