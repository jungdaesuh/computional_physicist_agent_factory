"""Statistical check (spec 009 §5.7): firewall, seeds, dispersion branches, CI methods."""

from __future__ import annotations

from factory.validation.checks.statistical import check_statistical
from factory.validation.config import load_domain_config

_CFG = load_domain_config("quantum-1d")


def _run(**overrides: object):  # type: ignore[no-untyped-def]
    kwargs: dict[str, object] = {
        "hypothesis_pre_registered_metric": "ground_state_energy",
        "candidate_metric_name": "ground_state_energy",
        "candidate_metric_value": 0.5,
        "seed_values": {1: 0.5, 2: 0.5000001, 3: 0.4999999},
        "hypothesis_id": "hyp-1",
        "config": _CFG,
    }
    kwargs.update(overrides)
    return check_statistical(**kwargs)  # type: ignore[arg-type]


def test_metric_swap_fails_the_firewall() -> None:
    """A candidate reporting a metric != the pre-registered one fails reason=metric_swap."""
    result = _run(candidate_metric_name="max_elongation")
    assert result.outcome.passed is False
    assert result.outcome.details["reason"] == "metric_swap"
    assert result.outcome.error_class == "StatisticalInvalid"


def test_insufficient_seeds_fails() -> None:
    """Fewer than min_seeds fails reason=insufficient_seeds."""
    result = _run(seed_values={1: 0.5, 2: 0.5})
    assert result.outcome.passed is False
    assert result.outcome.details["reason"] == "insufficient_seeds"


def test_below_recommended_seeds_flag_set_but_passes() -> None:
    """At/above min but below recommended sets a low-power detail flag and still passes."""
    result = _run()
    assert result.outcome.passed is True
    assert result.outcome.details["below_recommended_seeds"] is True


def test_excessive_relative_variance_fails_normal_branch() -> None:
    """A high std/|mean| on a non-near-zero metric fails reason=excessive_variance."""
    result = _run(seed_values={1: 0.5, 2: 1.5, 3: 0.5})
    assert result.outcome.passed is False
    assert result.outcome.details["dispersion_branch"] == "relative"
    assert result.outcome.details["reason"] == "excessive_variance"


def test_near_zero_mean_uses_absolute_branch() -> None:
    """A near-zero mean grades absolute std (relative dispersion is undefined there)."""
    result = _run(
        candidate_metric_value=0.0,
        seed_values={1: 1e-8, 2: -1e-8, 3: 0.0},
    )
    assert result.outcome.details["dispersion_branch"] == "absolute"
    assert result.outcome.passed is True


def test_bootstrap_ci_is_deterministic() -> None:
    """The seeded percentile bootstrap produces an identical CI across runs."""
    a = _run()
    b = _run()
    assert a.confidence_interval == b.confidence_interval
    assert a.outcome.details["ci_method"] == "bootstrap"
    assert a.outcome.details["rng_seed"] == b.outcome.details["rng_seed"]


def test_t_interval_opt_in_is_exercised() -> None:
    """The t-interval method is selectable and yields a symmetric CI around the mean."""
    cfg = _CFG.model_copy(update={"ci_method": "t_interval"})
    result = _run(config=cfg)
    assert result.ci_method == "t_interval"
    lo, hi = result.confidence_interval
    assert lo < result.point_estimate < hi
