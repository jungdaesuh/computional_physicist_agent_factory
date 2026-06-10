"""Tests for the SurrogateRegistry lifecycle (spec 010 §3/§4/§5).

Cover the full persistent path: operator-token-guarded training, on-disk card +
model persistence, active-card selection, predict with the baseline gate, ood_check,
TrainingSetTooSmall / NoTrainedSurrogate / ModelLoadFailed, training_set_hash
stability, and the retrain-proposal trigger.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.artifacts import FEATURE_SCHEMA
from factory.surrogate.api import SurrogateRegistry
from factory.surrogate.errors import (
    ModelLoadFailed,
    NoTrainedSurrogate,
    TrainingSetTooSmall,
)
from factory.surrogate.tests.conftest import (
    StubLedgerReader,
    make_experiment_spec,
    make_ledger_rows,
)
from factory.surrogate.types import SurrogateCard, SurrogateKind, TrainingDataQuery

_TOKEN = "operator-approved-2026"


def _registry(tmp_path: Path, *, n_rows: int = 60) -> SurrogateRegistry:
    reader = StubLedgerReader(make_ledger_rows(n_rows))
    return SurrogateRegistry(store_root=tmp_path / "surrogates", evidence_ledger_handle=reader)


def _train(registry: SurrogateRegistry, *, min_rows: int = 50) -> SurrogateCard:
    return registry.train(
        observable="iota",
        kind="random_forest",
        query=TrainingDataQuery(observable="iota", min_rows=min_rows),
        operator_approval_token=_TOKEN,
    )


def test_train_persists_card_model_detector_and_schema(tmp_path: Path) -> None:
    """train() lays down the full spec-010 §4 store layout for the new model."""
    registry = _registry(tmp_path)
    card = _train(registry)

    model_dir = tmp_path / "surrogates" / "iota" / card.model_id
    for name in ("model.bin", "ood_detector.bin", "card.json", "training_set_hash.txt"):
        assert (model_dir / name).exists(), name
    assert (model_dir / "feature_schema.json").exists()
    assert card.feature_schema_version == FEATURE_SCHEMA.version
    assert card.surrogate_kind == "random_forest"
    assert set(card.metrics) == {"rmse", "r2", "calibration_error"}
    assert card.active is False  # not activated until calibration review


def test_train_requires_operator_token(tmp_path: Path) -> None:
    """Phase A guard: an empty operator token is rejected (no silent retrain)."""
    registry = _registry(tmp_path)
    with pytest.raises(PermissionError, match="operator_approval_token"):
        registry.train(
            observable="iota",
            kind="random_forest",
            query=TrainingDataQuery(observable="iota", min_rows=50),
            operator_approval_token="   ",
        )


def test_train_raises_when_too_few_rows(tmp_path: Path) -> None:
    """Fewer matching rows than min_rows raises TrainingSetTooSmall."""
    registry = _registry(tmp_path, n_rows=10)
    with pytest.raises(TrainingSetTooSmall, match="min_rows"):
        _train(registry, min_rows=50)


def test_predict_requires_active_card(tmp_path: Path) -> None:
    """predict() before activation raises NoTrainedSurrogate (no active model)."""
    registry = _registry(tmp_path)
    _train(registry)  # trained but not activated
    with pytest.raises(NoTrainedSurrogate, match="active surrogate"):
        registry.predict("iota", make_experiment_spec(), baseline_value=1.0)


def test_predict_after_activation_gates_against_baseline(tmp_path: Path) -> None:
    """An activated surrogate predicts and gates pass/fail against the baseline."""
    registry = _registry(tmp_path)
    card = _train(registry)
    registry.activate("iota", card.model_id)

    # metric=1.0 -> predicted ~2.0. Baseline 1.0 higher_is_better -> pass.
    better = registry.predict(
        "iota", make_experiment_spec(metric_value=1.0), baseline_value=1.0
    )
    assert better.pass_vs_baseline == "pass"
    assert better.training_set_hash == card.training_set_hash
    better.verify_self()

    # Worse-than-baseline candidate (high baseline) must NOT pass.
    worse = registry.predict(
        "iota", make_experiment_spec(metric_value=1.0), baseline_value=5.0
    )
    assert worse.pass_vs_baseline == "fail"


def test_predict_flags_ood_and_escalates(tmp_path: Path) -> None:
    """An OOD candidate is flagged and escalates (never a pass)."""
    registry = _registry(tmp_path)
    card = _train(registry)
    registry.activate("iota", card.model_id)
    result = registry.predict(
        "iota",
        make_experiment_spec(metric_value=500.0, solver_residual_norm=80.0, scale=90.0),
        baseline_value=1.0,
    )
    assert result.ood_flag is True
    assert result.pass_vs_baseline == "escalate"


@pytest.mark.parametrize("kind", ("mlp", "gaussian_process"))
def test_mlp_and_gp_train_persist_predict_and_escalate_ood(
    tmp_path: Path, kind: SurrogateKind
) -> None:
    """The MLP/GP backends train end-to-end and the G3 OOD path still escalates.

    Exercises the full registry path for the new backends: train (incl. held-out
    metrics over the kind), joblib persistence as model.bin, activation, an
    in-distribution predict, and an OOD candidate that must escalate (never pass).
    """
    registry = _registry(tmp_path)
    card = registry.train(
        observable="iota",
        kind=kind,
        query=TrainingDataQuery(observable="iota", min_rows=50),
        operator_approval_token=_TOKEN,
    )
    assert card.surrogate_kind == kind
    assert (tmp_path / "surrogates" / "iota" / card.model_id / "model.bin").exists()
    registry.activate("iota", card.model_id)

    in_dist = registry.predict(
        "iota", make_experiment_spec(metric_value=1.0), baseline_value=1.0
    )
    assert in_dist.ood_flag is False

    ood = registry.predict(
        "iota",
        make_experiment_spec(metric_value=500.0, solver_residual_norm=80.0, scale=90.0),
        baseline_value=1.0,
    )
    assert ood.ood_flag is True
    assert ood.pass_vs_baseline == "escalate"


def test_ood_check_returns_report(tmp_path: Path) -> None:
    """ood_check() runs only the OOD check and returns a populated OODReport."""
    registry = _registry(tmp_path)
    card = _train(registry)
    registry.activate("iota", card.model_id)
    report = registry.ood_check("iota", make_experiment_spec(metric_value=1.0))
    assert report.model_id == card.model_id
    assert report.distance_metric.startswith("knn_k")
    assert report.threshold_distance > 0.0
    assert report.ood_flag is False


def test_activation_keeps_single_active_card(tmp_path: Path) -> None:
    """Retraining + activating a second model deactivates the first (one active)."""
    registry = _registry(tmp_path)
    first = _train(registry)
    registry.activate("iota", first.model_id)
    # Retrain with different rows -> different training_set_hash -> different model_id.
    reader2 = StubLedgerReader(make_ledger_rows(70, seed=99))
    registry2 = SurrogateRegistry(
        store_root=tmp_path / "surrogates", evidence_ledger_handle=reader2
    )
    second = registry2.train(
        observable="iota",
        kind="random_forest",
        query=TrainingDataQuery(observable="iota", min_rows=50),
        operator_approval_token=_TOKEN,
    )
    assert second.model_id != first.model_id
    registry2.activate("iota", second.model_id)

    actives = [c for c in registry2.list_models("iota") if c.active]
    assert len(actives) == 1
    assert actives[0].model_id == second.model_id


def test_training_set_hash_is_order_independent(tmp_path: Path) -> None:
    """The same rows in a different order produce the same training_set_hash."""
    rows = make_ledger_rows(60)
    forward = SurrogateRegistry(
        store_root=tmp_path / "a", evidence_ledger_handle=StubLedgerReader(rows)
    )
    backward = SurrogateRegistry(
        store_root=tmp_path / "b", evidence_ledger_handle=StubLedgerReader(tuple(reversed(rows)))
    )
    card_a = _train(forward)
    card_b = _train(backward)
    assert card_a.training_set_hash == card_b.training_set_hash


def test_corrupt_card_raises_model_load_failed(tmp_path: Path) -> None:
    """A corrupt on-disk card.json halts loudly (no silent fallback)."""
    registry = _registry(tmp_path)
    card = _train(registry)
    registry.activate("iota", card.model_id)
    card_path = tmp_path / "surrogates" / "iota" / card.model_id / "card.json"
    card_path.write_text("{ not valid json", encoding="utf-8")
    with pytest.raises(ModelLoadFailed, match="card"):
        registry.predict("iota", make_experiment_spec(), baseline_value=1.0)


def test_retrain_proposed_trigger(tmp_path: Path) -> None:
    """Retrain is proposed when no surrogate exists or enough new rows accrue."""
    registry = _registry(tmp_path)
    # No active card yet -> always propose.
    assert registry.retrain_proposed("iota", new_row_count=0) is True
    card = _train(registry)
    registry.activate("iota", card.model_id)
    assert registry.retrain_proposed("iota", new_row_count=5) is False
    assert registry.retrain_proposed("iota", new_row_count=25) is True


def test_mock_registry_predict_without_active_raises() -> None:
    """The deterministic mock registry has no models -> NoTrainedSurrogate."""
    registry = SurrogateRegistry.mock_registry()
    with pytest.raises(NoTrainedSurrogate):
        registry.predict("nonexistent", make_experiment_spec(), baseline_value=1.0)
