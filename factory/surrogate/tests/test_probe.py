"""Tests for the G3 surrogate probe (spec 010 §5.3/§5.6).

The probe is the function the state machine calls at G3. These assert the baseline
gate (a worse-than-baseline candidate is NOT a pass), OOD escalation, cold-start
escalation, the missing-baseline defensive escalate, and determinism — all over the
real RF backend + LOO-kNN OOD detector.
"""

from __future__ import annotations

from factory.artifacts import HypothesisId, SurrogateProbeResult
from factory.surrogate.probe import run_surrogate_probe
from factory.surrogate.tests.conftest import learnable_examples

_ZERO_HASH = "0" * 64


def _probe(
    *,
    feature_vector: tuple[float, ...],
    baseline_value: float | None,
    directionality: str = "higher_is_better",
    n: int = 60,
) -> SurrogateProbeResult:
    return run_surrogate_probe(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        success_metric="iota",
        feature_vector=feature_vector,
        training_examples=learnable_examples(n),
        baseline_value=baseline_value,
        directionality=directionality,  # type: ignore[arg-type]
    )


def test_cold_start_escalates() -> None:
    """Fewer than the minimum rows -> cold-start escalation (no model trained)."""
    result = run_surrogate_probe(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        success_metric="iota",
        feature_vector=(1.0, 0.0, 1.0, 4.0),
        training_examples=learnable_examples(3),
        baseline_value=1.0,
    )
    assert result.pass_vs_baseline == "escalate"
    assert result.ood_flag is True
    assert result.surrogate_model_id == "cold-start"
    result.verify_self()


def test_better_than_baseline_passes() -> None:
    """metric=1.0 predicts ~2.0; with baseline 1.0 and higher_is_better -> pass."""
    result = _probe(feature_vector=(1.0, 0.0, 1.0, 4.0), baseline_value=1.0)
    assert result.predicted_value > 1.0
    assert result.ood_flag is False
    assert result.pass_vs_baseline == "pass"
    assert result.baseline_value == 1.0
    result.verify_self()


def test_worse_than_baseline_does_not_pass() -> None:
    """A candidate predicted worse than baseline must NOT pass (spec G3) -> fail."""
    # metric=1.0 -> predicted ~2.0. With a high baseline of 5.0 (higher_is_better),
    # the prediction cannot beat it -> fail, never pass.
    result = _probe(feature_vector=(1.0, 0.0, 1.0, 4.0), baseline_value=5.0)
    assert result.predicted_value < 5.0
    assert result.pass_vs_baseline == "fail"  # NOT "pass": worse-than-baseline is killed
    result.verify_self()


def test_lower_is_better_directionality() -> None:
    """With lower_is_better, a prediction ABOVE baseline fails; below passes."""
    # predicted ~2.0; baseline 0.5 lower_is_better -> 2.0 is worse -> fail.
    worse = _probe(
        feature_vector=(1.0, 0.0, 1.0, 4.0),
        baseline_value=0.5,
        directionality="lower_is_better",
    )
    assert worse.pass_vs_baseline == "fail"
    # predicted ~2.0; baseline 10.0 lower_is_better -> 2.0 strictly beats -> pass.
    better = _probe(
        feature_vector=(1.0, 0.0, 1.0, 4.0),
        baseline_value=10.0,
        directionality="lower_is_better",
    )
    assert better.pass_vs_baseline == "pass"


def test_missing_baseline_escalates() -> None:
    """Without a baseline the surrogate cannot certify 'beats baseline' -> escalate."""
    result = _probe(feature_vector=(1.0, 0.0, 1.0, 4.0), baseline_value=None)
    assert result.pass_vs_baseline == "escalate"
    assert result.ood_flag is False  # not OOD — escalation is the defensive path


def test_ood_candidate_never_passes() -> None:
    """A candidate far outside the training cloud is OOD and escalates (never pass)."""
    result = _probe(feature_vector=(500.0, 80.0, 90.0, 4.0), baseline_value=1.0)
    assert result.ood_flag is True
    assert result.pass_vs_baseline == "escalate"  # OOD NEVER earns a pass (§10.6)


def test_probe_is_deterministic() -> None:
    """Identical inputs produce an identical decision + prediction (seeded backend)."""
    first = _probe(feature_vector=(1.0, 0.0, 1.0, 4.0), baseline_value=1.0)
    second = _probe(feature_vector=(1.0, 0.0, 1.0, 4.0), baseline_value=1.0)
    assert first.predicted_value == second.predicted_value
    assert first.pass_vs_baseline == second.pass_vs_baseline
