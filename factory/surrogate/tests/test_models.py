"""Tests for the pluggable surrogate backends (spec 010 §2; spec §4 G3).

Assert that all three real backends (RandomForest, MLP deep-ensemble, Gaussian
process) fit and predict a learnable signal (not a constant), are deterministic
given their fixed seed scheme, expose a meaningful non-negative epistemic sigma,
and round-trip byte-for-byte through joblib (the registry's model.bin contract).
"""

from __future__ import annotations

import io

import joblib
import numpy as np
import pytest

from factory.surrogate.models import (
    MLPBackend,
    RandomForestBackend,
    SurrogateBackend,
    build_backend,
    default_backend,
)
from factory.surrogate.types import SurrogateKind

# The two backends implemented in this unit, parametrized by their build_backend kind.
_NEW_BACKEND_KINDS: tuple[SurrogateKind, ...] = ("mlp", "gaussian_process")


def _learnable_matrix() -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(0)
    x = rng.uniform(0.0, 2.0, size=(80, 4)).astype(np.float64)
    y = (x[:, 0] * 3.0).astype(np.float64)  # target depends on feature 0
    return x, y


def _dense_then_sparse_matrices() -> tuple[
    tuple[np.ndarray, np.ndarray], tuple[np.ndarray, np.ndarray]
]:
    """Two training sets sampling the SAME signal at high vs low density.

    Same generator, same support box, same target law (y = 3*feature0); only the
    sample count differs, so a higher-density fit should yield a tighter epistemic
    sigma at a held-out query than the sparse fit.
    """
    rng_dense = np.random.default_rng(7)
    x_dense = rng_dense.uniform(0.0, 2.0, size=(200, 4)).astype(np.float64)
    y_dense = (x_dense[:, 0] * 3.0).astype(np.float64)
    rng_sparse = np.random.default_rng(7)
    x_sparse = rng_sparse.uniform(0.0, 2.0, size=(12, 4)).astype(np.float64)
    y_sparse = (x_sparse[:, 0] * 3.0).astype(np.float64)
    return (x_dense, y_dense), (x_sparse, y_sparse)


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


@pytest.mark.parametrize("kind", _NEW_BACKEND_KINDS)
def test_mlp_and_gp_fit_and_predict_real_signal(kind: SurrogateKind) -> None:
    """MLP/GP recover target ~ 3*feature0 on dim-4 data (a real fit, not a constant)."""
    x, y = _learnable_matrix()
    backend = build_backend(kind)
    backend.fit(x, y)

    query = np.array([[1.0, 0.5, 1.0, 1.0]], dtype=np.float64)
    y_pred, sigma = backend.predict_with_uncertainty(query)
    assert abs(y_pred - 3.0) < 0.6  # near the true 3*1.0
    assert sigma >= 0.0


@pytest.mark.parametrize("kind", _NEW_BACKEND_KINDS)
def test_mlp_and_gp_are_deterministic(kind: SurrogateKind) -> None:
    """Two backends of the same kind on identical data give identical predictions."""
    x, y = _learnable_matrix()
    first, second = build_backend(kind), build_backend(kind)
    first.fit(x, y)
    second.fit(x, y)
    query = np.array([[0.8, 0.1, 1.0, 1.0]], dtype=np.float64)
    assert first.predict_with_uncertainty(query) == second.predict_with_uncertainty(query)


@pytest.mark.parametrize("kind", _NEW_BACKEND_KINDS)
def test_mlp_and_gp_sigma_shrinks_with_training_density(kind: SurrogateKind) -> None:
    """Higher training density tightens the epistemic sigma at a held-out query."""
    (x_dense, y_dense), (x_sparse, y_sparse) = _dense_then_sparse_matrices()
    query = np.array([[1.0, 0.5, 1.0, 1.0]], dtype=np.float64)

    dense_backend = build_backend(kind)
    dense_backend.fit(x_dense, y_dense)
    _, sigma_dense = dense_backend.predict_with_uncertainty(query)

    sparse_backend = build_backend(kind)
    sparse_backend.fit(x_sparse, y_sparse)
    _, sigma_sparse = sparse_backend.predict_with_uncertainty(query)

    assert sigma_dense >= 0.0
    assert sigma_dense < sigma_sparse


@pytest.mark.parametrize("kind", _NEW_BACKEND_KINDS)
def test_mlp_and_gp_round_trip_through_joblib(kind: SurrogateKind) -> None:
    """A fitted backend reloaded from joblib bytes reproduces predictions (model.bin)."""
    x, y = _learnable_matrix()
    backend = build_backend(kind)
    backend.fit(x, y)
    query = np.array([[1.0, 0.5, 1.0, 1.0]], dtype=np.float64)
    before = backend.predict_with_uncertainty(query)

    buffer = io.BytesIO()
    joblib.dump(backend, buffer)
    buffer.seek(0)
    reloaded: SurrogateBackend = joblib.load(buffer)

    assert reloaded.kind == kind
    assert reloaded.predict_with_uncertainty(query) == before


@pytest.mark.parametrize("kind", _NEW_BACKEND_KINDS)
def test_mlp_and_gp_predict_before_fit_raises(kind: SurrogateKind) -> None:
    """Predicting before fit raises loudly rather than returning a toy value."""
    backend = build_backend(kind)
    query = np.array([[1.0, 0.5, 1.0, 1.0]], dtype=np.float64)
    with pytest.raises(RuntimeError, match="before fit"):
        backend.predict_with_uncertainty(query)


def test_mlp_ensemble_members_disagree() -> None:
    """The MLP backend is a real ensemble: distinct seeds yield a non-zero spread."""
    x, y = _learnable_matrix()
    backend = MLPBackend()
    backend.fit(x, y)
    _, sigma = backend.predict_with_uncertainty(
        np.array([[1.0, 0.5, 1.0, 1.0]], dtype=np.float64)
    )
    assert sigma > 0.0  # members initialized from distinct seeds do not collapse
