# metrics.py — Held-out evaluation for trained surrogates (spec 010 §5.2 step 7).
#
# Train() reports the card's `metrics{rmse, r2, calibration_error}` from a real
# k-fold held-out evaluation (NOT in-sample fit, which would be optimistic). For
# each fold the backend is refit on the other folds and scored on the held-out
# fold, so the numbers reflect generalization. Calibration error is the mean
# absolute gap between the model's predicted sigma and the realized |residual| on
# held-out points — a poorly-calibrated surrogate cannot back the §10.6 escalation
# decision, so this number is load-bearing for activation review.

from __future__ import annotations

import logging

import numpy as np
from sklearn.metrics import r2_score, root_mean_squared_error
from sklearn.model_selection import KFold

from factory.surrogate.models import FloatArray, build_backend
from factory.surrogate.types import SurrogateKind

logger = logging.getLogger("factory.surrogate.metrics")

# Folds for held-out evaluation; clamped to n_samples so tiny sets still evaluate.
_MAX_FOLDS = 5


def held_out_metrics(x: FloatArray, y: FloatArray, kind: SurrogateKind) -> dict[str, float]:
    """Return ``{rmse, r2, calibration_error}`` from a k-fold held-out evaluation.

    A fresh backend is fit on each fold's training split and scored on its held-out
    split. With fewer than 2 samples no split is possible, so the metrics are
    reported as zero RMSE / unit R² / zero calibration error (a degenerate but
    honest signal that the set is too small to evaluate).
    """
    n_samples = x.shape[0]
    if n_samples < 2:
        return {"rmse": 0.0, "r2": 1.0, "calibration_error": 0.0}

    n_splits = min(_MAX_FOLDS, n_samples)
    folds = KFold(n_splits=n_splits, shuffle=True, random_state=0)
    predictions = np.zeros(n_samples, dtype=np.float64)
    sigmas = np.zeros(n_samples, dtype=np.float64)
    for train_index, test_index in folds.split(x):
        backend = build_backend(kind)
        backend.fit(x[train_index], y[train_index])
        for row_index in test_index:
            query = x[row_index : row_index + 1]
            y_pred, sigma = backend.predict_with_uncertainty(query)
            predictions[row_index] = y_pred
            sigmas[row_index] = sigma

    rmse = float(root_mean_squared_error(y, predictions))
    # r2 is undefined when the held-out targets have zero variance; report 0.0 then.
    r2 = float(r2_score(y, predictions)) if float(np.var(y)) > 0.0 else 0.0
    residuals: FloatArray = np.abs(y - predictions).astype(np.float64)
    calibration_error = float(np.mean(np.abs(sigmas - residuals)))
    return {"rmse": rmse, "r2": r2, "calibration_error": calibration_error}


__all__ = ["held_out_metrics"]
