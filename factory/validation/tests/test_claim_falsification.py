"""Acceptance-vs-claim falsification (spec 009 §5.7).

Proves the portfolio FALSIFIES a hypothesis whose measured metric contradicts its
machine-readable `falsifiable_claim`, while a claim the measurement satisfies passes
and a hypothesis carrying NO claim behaves exactly as before. Three layers:

1. `evaluate_claim` — the pure per-direction comparison (equals / at_most / at_least),
   CI-awareness, relative-tolerance scaling, and the precision floor.
2. `check_statistical` — the claim test composed onto the statistical check (a
   contradicted claim FAILS the check; a non-matching claim is non-gating).
3. The full `ValidationPortfolio` — the SAME real measurement is PASS under a true
   claim and FALSIFIED under a wrong one (verdict FAIL -> gate `falsified`).
"""

from __future__ import annotations

from factory.artifacts import CheckId, CheckOutcome, CycleId, ValidationResult, ValidationVerdict
from factory.artifacts.specifications import FalsifiableClaim
from factory.validation import ValidationPortfolio
from factory.validation.checks.claim import evaluate_claim
from factory.validation.checks.statistical import check_statistical
from factory.validation.config import load_domain_config
from factory.validation.tests.conftest import (
    StubCrossRunner,
    make_candidate,
    make_experiment,
    make_hypothesis,
)

_SIM = "quantum1d-schrodinger-fd"
_METRIC = "ground_state_energy"
_CFG = load_domain_config("quantum-1d")
# The passing quantum fixture measures ground_state_energy ~= 0.5.
_MEASURED = 0.5


def _claim(
    *,
    claimed_value: float,
    direction: str = "equals",
    tolerance: float = 0.05,
    tolerance_kind: str = "absolute",
    metric: str = _METRIC,
) -> FalsifiableClaim:
    return FalsifiableClaim(
        metric=metric,
        claimed_value=claimed_value,
        tolerance=tolerance,
        tolerance_kind=tolerance_kind,  # type: ignore[arg-type]
        direction=direction,  # type: ignore[arg-type]
    )


# --- Layer 1: the pure comparison function ---------------------------------


def test_equals_within_tolerance_is_consistent() -> None:
    """A point estimate inside the absolute band of an `equals` claim survives."""
    verdict = evaluate_claim(
        _claim(claimed_value=0.5),
        measured_value=0.5,
        ci_lower=0.4999,
        ci_upper=0.5001,
        precision_floor=1e-15,
    )
    assert verdict.consistent is True
    assert verdict.reason == "consistent"


def test_equals_far_with_tight_ci_is_falsified() -> None:
    """A tight measurement far from an `equals` claim is a FALSIFICATION."""
    verdict = evaluate_claim(
        _claim(claimed_value=0.9, tolerance=0.01),
        measured_value=0.5,
        ci_lower=0.4999,
        ci_upper=0.5001,
        precision_floor=1e-15,
    )
    assert verdict.consistent is False
    assert verdict.reason == "contradicts_equals"
    assert verdict.claimed_value == 0.9
    assert verdict.measured_value == 0.5


def test_equals_uses_ci_when_interval_brackets_the_claim() -> None:
    """A WIDE CI that brackets the claimed value keeps an `equals` claim consistent."""
    verdict = evaluate_claim(
        _claim(claimed_value=0.9, tolerance=0.01),
        measured_value=0.5,
        ci_lower=0.1,
        ci_upper=1.2,
        precision_floor=1e-15,
    )
    assert verdict.consistent is True


def test_at_most_bound_with_tolerance() -> None:
    """`at_most` is satisfied at/below the claimed bound (+tol), falsified above it."""
    within = evaluate_claim(
        _claim(claimed_value=0.6, direction="at_most", tolerance=0.0),
        measured_value=0.5,
        ci_lower=0.5,
        ci_upper=0.5,
        precision_floor=1e-15,
    )
    above = evaluate_claim(
        _claim(claimed_value=0.4, direction="at_most", tolerance=0.0),
        measured_value=0.5,
        ci_lower=0.5,
        ci_upper=0.5,
        precision_floor=1e-15,
    )
    assert within.consistent is True
    assert above.consistent is False
    assert above.reason == "contradicts_at_most"


def test_at_least_bound_with_tolerance() -> None:
    """`at_least` is satisfied at/above the claimed bound (-tol), falsified below it."""
    within = evaluate_claim(
        _claim(claimed_value=0.4, direction="at_least", tolerance=0.0),
        measured_value=0.5,
        ci_lower=0.5,
        ci_upper=0.5,
        precision_floor=1e-15,
    )
    below = evaluate_claim(
        _claim(claimed_value=0.6, direction="at_least", tolerance=0.0),
        measured_value=0.5,
        ci_lower=0.5,
        ci_upper=0.5,
        precision_floor=1e-15,
    )
    assert within.consistent is True
    assert below.consistent is False
    assert below.reason == "contradicts_at_least"


def test_relative_tolerance_scales_to_claimed_magnitude() -> None:
    """A relative tolerance bands the comparison at `tolerance * |claimed_value|`."""
    claim = _claim(claimed_value=100.0, tolerance=0.05, tolerance_kind="relative")
    near = evaluate_claim(
        claim, measured_value=104.0, ci_lower=104.0, ci_upper=104.0, precision_floor=1e-15
    )
    far = evaluate_claim(
        claim, measured_value=106.0, ci_lower=106.0, ci_upper=106.0, precision_floor=1e-15
    )
    assert near.effective_tolerance == 5.0
    assert near.consistent is True
    assert far.consistent is False


def test_precision_floor_raises_a_subprecision_tolerance() -> None:
    """A tolerance below the precision floor is raised to it and the flag is recorded."""
    verdict = evaluate_claim(
        _claim(claimed_value=0.5, tolerance=0.0),
        measured_value=0.5,
        ci_lower=0.5,
        ci_upper=0.5,
        precision_floor=1e-9,
    )
    assert verdict.effective_tolerance == 1e-9
    assert verdict.precision_floor_applied is True


# --- Layer 2: the statistical check composition ----------------------------


def _stat(claim: FalsifiableClaim | None):  # type: ignore[no-untyped-def]
    return check_statistical(
        hypothesis_pre_registered_metric=_METRIC,
        candidate_metric_name=_METRIC,
        candidate_metric_value=_MEASURED,
        seed_values={1: 0.5, 2: 0.5000001, 3: 0.4999999},
        hypothesis_id="hyp-1",
        config=_CFG,
        falsifiable_claim=claim,
    )


def test_no_claim_leaves_statistical_check_unchanged() -> None:
    """Backward-compat: a None claim adds no claim keys and passes on a clean ensemble."""
    result = _stat(None)
    assert result.outcome.passed is True
    assert "claim_present" not in result.outcome.details
    assert "claimed_value" not in result.outcome.details


def test_true_claim_passes_the_statistical_check() -> None:
    """A claim the measurement satisfies records the consistent verdict and passes."""
    result = _stat(_claim(claimed_value=0.5))
    assert result.outcome.passed is True
    assert result.outcome.details["claim_consistent"] is True
    assert result.outcome.details["claim_reason"] == "consistent"


def test_wrong_claim_falsifies_the_statistical_check() -> None:
    """A claim the SAME real measurement contradicts FAILS the check, loud + recorded."""
    result = _stat(_claim(claimed_value=0.9, tolerance=0.01))
    assert result.outcome.passed is False
    assert result.outcome.details["reason"] == "claim_falsified"
    assert result.outcome.details["claim_consistent"] is False
    assert result.outcome.details["claimed_value"] == 0.9
    assert result.outcome.details["claim_measured_value"] == result.point_estimate
    assert result.outcome.error_class == "StatisticalInvalid"


def test_claim_on_a_different_metric_is_not_applicable() -> None:
    """A claim naming another metric is non-gating (the firewall owns name identity)."""
    result = _stat(_claim(claimed_value=0.9, tolerance=0.01, metric="max_elongation"))
    assert result.outcome.passed is True
    assert result.outcome.details["claim_applicable"] is False
    assert result.outcome.details["claim_reason"] == "claim_metric_mismatch"


def test_metric_swap_short_circuits_before_the_claim() -> None:
    """The cherry-pick firewall fires first: a swapped metric never reaches the claim."""
    result = check_statistical(
        hypothesis_pre_registered_metric=_METRIC,
        candidate_metric_name="max_elongation",
        candidate_metric_value=_MEASURED,
        seed_values={1: 0.5, 2: 0.5, 3: 0.5},
        hypothesis_id="hyp-1",
        config=_CFG,
        falsifiable_claim=_claim(claimed_value=0.5),
    )
    assert result.outcome.passed is False
    assert result.outcome.details["reason"] == "metric_swap"


# --- Layer 3: the full portfolio (the core scientific function) ------------


def _run(claim: FalsifiableClaim | None) -> ValidationResult:
    candidate = make_candidate(_SIM, seed_values={1: 0.5, 2: 0.5000001, 3: 0.4999999})
    runner = StubCrossRunner(secondary_value=candidate.pre_registered_metric_value)
    portfolio = ValidationPortfolio.mock_factory(cross_runner=runner)
    return portfolio.run(
        make_hypothesis(_METRIC, falsifiable_claim=claim),
        make_experiment(_SIM, _METRIC),
        candidate,
        CycleId("cycle-claim"),
    )


def _statistical_outcome(result: ValidationResult) -> CheckOutcome:
    return next(o for o in result.per_check_outcomes if o.check_id is CheckId.STATISTICAL)


def test_portfolio_passes_a_hypothesis_claiming_the_true_value() -> None:
    """A hypothesis claiming the TRUE measured value (0.5) survives the full portfolio."""
    result = _run(_claim(claimed_value=0.5, tolerance=0.05))
    assert result.verdict is ValidationVerdict.PASS
    assert result.overall_verdict == "pass"
    assert _statistical_outcome(result).details["claim_consistent"] is True


def test_portfolio_falsifies_a_hypothesis_claiming_a_wrong_value() -> None:
    """A wrong claim (0.9) on the SAME real 0.5 measurement is FALSIFIED by the check."""
    result = _run(_claim(claimed_value=0.9, tolerance=0.01))
    assert result.verdict is ValidationVerdict.FAIL
    statistical = _statistical_outcome(result)
    assert statistical.passed is False
    assert statistical.details["claim_reason"] == "contradicts_equals"
    assert statistical.details["claimed_value"] == 0.9
    assert statistical.error_class == "StatisticalInvalid"
    # Every other physics check still ran (no short-circuit; diagnostic completeness).
    present = {o.check_id for o in result.per_check_outcomes}
    assert present == set(CheckId)


def test_portfolio_at_most_claim_pass_and_falsify() -> None:
    """`at_most`: 0.5 <= 0.6 survives; 0.5 <= 0.4 is FALSIFIED on the real measurement."""
    survives = _run(_claim(claimed_value=0.6, direction="at_most", tolerance=0.0))
    falsified = _run(_claim(claimed_value=0.4, direction="at_most", tolerance=0.0))
    assert survives.verdict is ValidationVerdict.PASS
    assert falsified.verdict is ValidationVerdict.FAIL
    assert _statistical_outcome(falsified).details["claim_reason"] == "contradicts_at_most"


def test_portfolio_at_least_claim_pass_and_falsify() -> None:
    """`at_least`: 0.5 >= 0.4 survives; 0.5 >= 0.6 is FALSIFIED on the real measurement."""
    survives = _run(_claim(claimed_value=0.4, direction="at_least", tolerance=0.0))
    falsified = _run(_claim(claimed_value=0.6, direction="at_least", tolerance=0.0))
    assert survives.verdict is ValidationVerdict.PASS
    assert falsified.verdict is ValidationVerdict.FAIL
    assert _statistical_outcome(falsified).details["claim_reason"] == "contradicts_at_least"


def test_portfolio_without_a_claim_is_unchanged() -> None:
    """No claim -> today's behavior: the same real candidate still PASSES the portfolio."""
    result = _run(None)
    assert result.verdict is ValidationVerdict.PASS
    statistical = _statistical_outcome(result)
    assert statistical.passed is True
    assert "claimed_value" not in statistical.details
