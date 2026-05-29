# Surrogate Module (Spec 010)

The cheap-probe substrate behind gate **G3**. Given an `ExperimentSpec` candidate, a
trained surrogate predicts the target observable plus a calibrated uncertainty, a
**mandatory OOD detector** decides whether the prediction is trustworthy, and the
prediction is gated against a baseline. OOD / low-confidence / worse-than-baseline
candidates never earn a pass — they escalate to the G4 oracle.

## What this module owns

- **SSOT feature extractor** (`features.extract_features`): the single canonical
  `ExperimentSpec -> FeatureVector` mapping (dim = `FEATURE_SCHEMA.dimension`). The
  ledger (training rows) and the G3 gate (inference) import THIS function — no
  reimplementation anywhere. This permanently resolves the historical 3-vs-4
  dimension mismatch.
- **Pluggable model family** (`models.py`): a `SurrogateBackend` interface with a real
  scikit-learn `RandomForestRegressor` (default) wired end-to-end; MLP / GP stubbed
  behind the same interface.
- **PCA + leave-one-out kNN OOD detector** (`ood.py`): the cutoff is the p-th
  percentile of the training LOO-kNN distance distribution, cached at train time
  (FPR = 1 − p).
- **`SurrogateRegistry`** (`api.py`): `train` (operator-token-guarded), `predict`,
  `ood_check`, `list_models`, `activate`, `mock_registry`, with per-observable
  metadata cards persisted under `surrogates/<observable>/<model_id>/`.

## Quick Start

```bash
# Train (requires a populated EvidenceLedger and an operator-approval token):
python -m factory.surrogate train --observable max_elongation --kind random_forest \
    --query-min-rows 50 --operator-approval-token <token>

# Predict against a baseline:
python -m factory.surrogate predict --observable max_elongation \
    --candidate path/to/experiment_spec.json --baseline-value 1.2

# OOD-only diagnostic:
python -m factory.surrogate ood-check --observable max_elongation \
    --candidate path/to/experiment_spec.json
```

`SurrogateRegistry.mock_registry()` returns a deterministic fixture registry for
offline dev; `MockSurrogateModel` (`mock.py`) is a configurable predict surface.

## Typical Usage

See `tests/test_surrogate_typical_usage.py` for the module-boundary contract.
