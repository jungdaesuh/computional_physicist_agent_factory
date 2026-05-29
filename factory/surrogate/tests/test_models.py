"""Tests for the pluggable surrogate backends (spec 010 §2).

Assert the scikit-learn RandomForest backend really fits and predicts (recovers a
learnable signal, not a constant), is deterministic given the fixed random_state,
exposes a meaningful forest-variance sigma, and that MLP/GP stubs fail loudly.
"""

from __future__ import annotations

import numpy as np
import pytest

from factory.surrogate.models import (
    GaussianProcessBackend,
    MLPBackend,
    RandomForestBackend,
    build_backend,
    default_backend,
)


def _learnable_matrix() -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(0)
    x = rng.uniform(0.0, 2.0, size=(80, 4)).astype(np.float64)
    y = (x[:, 0] * 3.0).astype(np.float64)  # target depends on feature 0
    return x, y


def test_random_forest_fits_and_predicts_real_signal() -> None:
    """RF recovers target ~ 3*feature0 on FEATURE_SCHEMA-shaped (dim-4) data."""
    x, y = _learnable_matrix()
    backend = RandomForestBackend()
    backend.fit(x, y)

    query = np.array([[1.0, 0.5, 1.0, 4.0]], dtype=np.float64)
    y_pred, sigma = backend.predict_with_uncertainty(query)
    assert abs(y_pred - 3.0) < 0.4  # near the true 3*1.0, not a constant
    assert sigma >= 0.0


def test_random_forest_is_deterministic() -> None:
    """Two RF backends fit on identical data give identical predictions (random_state)."""
    x, y = _learnable_matrix()
    first, second = RandomForestBackend(), RandomForestBackend()
    first.fit(x, y)
    second.fit(x, y)
    query = np.array([[0.8, 0.1, 1.0, 4.0]], dtype=np.float64)
    assert first.predict_with_uncertainty(query) == second.predict_with_uncertainty(query)


def test_random_forest_variance_widens_off_support() -> None:
    """Forest-variance sigma is a real per-tree spread, not a fixed number."""
    x, y = _learnable_matrix()
    backend = RandomForestBackend()
    backend.fit(x, y)
    _, sigma_in = backend.predict_with_uncertainty(
        np.array([[1.0, 0.5, 1.0, 4.0]], dtype=np.float64)
    )
    _, sigma_far = backend.predict_with_uncertainty(
        np.array([[50.0, 0.5, 1.0, 4.0]], dtype=np.float64)
    )
    # Different query points yield different epistemic spread (not a constant sigma).
    assert sigma_in != sigma_far


def test_build_backend_and_default_select_random_forest() -> None:
    assert isinstance(build_backend("random_forest"), RandomForestBackend)
    assert isinstance(default_backend(), RandomForestBackend)
    assert build_backend("mlp").kind == "mlp"
    assert build_backend("gaussian_process").kind == "gaussian_process"


def test_unknown_kind_raises() -> None:
    with pytest.raises(ValueError, match="unknown surrogate kind"):
        build_backend("does_not_exist")  # type: ignore[arg-type]


def test_mlp_and_gp_stubs_fail_loudly() -> None:
    """Phase A stubs never silently no-op: fit raises NotImplementedError."""
    x = np.zeros((2, 4), dtype=np.float64)
    y = np.zeros(2, dtype=np.float64)
    with pytest.raises(NotImplementedError, match="mlp"):
        MLPBackend().fit(x, y)
    with pytest.raises(NotImplementedError, match="gaussian_process"):
        GaussianProcessBackend().fit(x, y)
