# statistical.py — Check 7: statistical validity + acceptance-vs-claim (spec 009 §5.7).
#
# The cherry-pick firewall + low-power defense + the FALSIFICATION test. In order:
#   1. METRIC IDENTITY: candidate.pre_registered_metric_name == hypothesis
#      pre_registered_metric (read from the PARENT HypothesisSpec, NEVER
#      ExperimentSpec.success_metric). Mismatch -> StatisticalInvalid(metric_swap).
#   2. SEED COUNT: len(seed_values) >= min_seeds; below recommended -> a detail flag.
#   3. DISPERSION: near-zero branch (|mean| < near_zero_threshold -> |std| vs
#      max_absolute_std) vs normal branch (std/|mean| vs max_relative_std).
#   4. 95% CI: percentile bootstrap (default, seeded by hypothesis_id+check) or
#      t-interval opt-in. Stored in the result's pre_registered_metric_uncertainty.
#   5. ACCEPTANCE-VS-CLAIM (additive, fail-closed only when a claim is present):
#      if HypothesisSpec.falsifiable_claim is set and names THIS metric, compare the
#      measured value + CI against the CLAIMED value per `direction` within
#      `tolerance` (§5.7, claim.py). An INCONSISTENT verdict FAILS the check (->
#      aggregate FALSIFIED). The (claimed, measured, tolerance, verdict, reason) is
#      recorded so the RunReport can explain WHY the hypothesis was falsified.
# No multiple-testing: no p-value, no other-metric branch.

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass

from factory.artifacts import CheckId, CheckOutcome
from factory.validation.checks.claim import (
    ClaimVerdict,
    FalsifiableClaimLike,
    evaluate_claim,
)
from factory.validation.checks.common import DetailValue, make_outcome, rng_seed
from factory.validation.config import PortfolioConfig

_CHECK_NAME = "statistical_ci"
_Z_95 = 1.959963984540054  # two-sided 95% normal quantile
# Student-t 97.5% quantiles for small n (df = n-1); df>=30 falls back to the normal z.
_T_975: dict[int, float] = {
    1: 12.706204736432095,
    2: 4.302652729911275,
    3: 3.182446305284263,
    4: 2.7764451051977987,
    5: 2.5705818366147395,
    6: 2.4469118487916806,
    7: 2.3646242510102993,
    8: 2.3060041350333704,
    9: 2.2621571627409915,
    10: 2.2281388519649385,
}


@dataclass(frozen=True)
class StatisticalResult:
    """The check outcome plus the CI the result artifact mirrors (SSOT surface)."""

    outcome: CheckOutcome
    metric_name: str
    point_estimate: float
    confidence_interval: tuple[float, float]
    ci_method: str


def check_statistical(
    *,
    hypothesis_pre_registered_metric: str,
    candidate_metric_name: str,
    candidate_metric_value: float,
    seed_values: dict[int, float],
    hypothesis_id: str,
    config: PortfolioConfig,
    falsifiable_claim: FalsifiableClaimLike | None = None,
) -> StatisticalResult:
    """Run the statistical sub-checks + the acceptance-vs-claim falsification.

    `falsifiable_claim` is the optional machine-checkable assertion from the parent
    HypothesisSpec (read fail-open by the portfolio). When None, behaviour is
    EXACTLY today's statistical check (the claim test is purely additive). When set
    and naming this metric, the measured value + CI are compared against the claimed
    value per `direction` within `tolerance`; an inconsistent verdict FAILS the
    check (-> aggregate FALSIFIED), recording the full comparison for the report."""
    started = time.perf_counter()
    details: dict[str, DetailValue] = {
        "hypothesis_pre_registered_metric": hypothesis_pre_registered_metric,
        "candidate_metric_name": candidate_metric_name,
        "seed_count": len(seed_values),
        "min_seeds": config.min_seeds,
    }

    # 1. Metric identity (the cherry-pick firewall).
    if candidate_metric_name != hypothesis_pre_registered_metric:
        details["reason"] = "metric_swap"
        return _build(
            started,
            passed=False,
            details=details,
            metric_name=candidate_metric_name,
            point=candidate_metric_value,
            ci=(candidate_metric_value, candidate_metric_value),
            ci_method=config.ci_method,
        )

    # 2. Seed count.
    if len(seed_values) < config.min_seeds:
        details["reason"] = "insufficient_seeds"
        return _build(
            started,
            passed=False,
            details=details,
            metric_name=candidate_metric_name,
            point=candidate_metric_value,
            ci=(candidate_metric_value, candidate_metric_value),
            ci_method=config.ci_method,
        )
    details["below_recommended_seeds"] = len(seed_values) < config.recommended_seeds

    samples = [seed_values[seed] for seed in sorted(seed_values)]
    mean = statistics.fmean(samples)
    std = statistics.stdev(samples) if len(samples) > 1 else 0.0
    details["mean"] = mean
    details["std"] = std

    # 3. Dispersion (near-zero vs normal branch).
    dispersion_passed, dispersion, branch, reason = _dispersion(mean, std, config)
    details["dispersion_branch"] = branch
    details["dispersion"] = dispersion
    if not dispersion_passed:
        details["reason"] = reason

    # 4. 95% CI (always computed; the only uncertainty C3 may cite).
    ci, seed_used = _confidence_interval(samples, mean, std, hypothesis_id, config)
    details["ci_lower"] = ci[0]
    details["ci_upper"] = ci[1]
    details["ci_method"] = config.ci_method
    if config.ci_method == "bootstrap":
        details["rng_seed"] = seed_used

    # 5. Acceptance-vs-claim falsification (additive; fail-closed only on a present,
    #    matching, CONTRADICTED claim). The measured point estimate is the seed-
    #    ensemble mean (the same value the result mirrors), compared against the
    #    CLAIMED value with the CI per §5.7.
    claim_consistent = _grade_claim(
        falsifiable_claim,
        metric_name=candidate_metric_name,
        measured=mean,
        ci=ci,
        config=config,
        details=details,
    )
    passed = dispersion_passed and claim_consistent
    if dispersion_passed and not claim_consistent:
        details["reason"] = "claim_falsified"

    return _build(
        started,
        passed=passed,
        details=details,
        metric_name=candidate_metric_name,
        point=mean,
        ci=ci,
        ci_method=config.ci_method,
    )


def _grade_claim(
    claim: FalsifiableClaimLike | None,
    *,
    metric_name: str,
    measured: float,
    ci: tuple[float, float],
    config: PortfolioConfig,
    details: dict[str, DetailValue],
) -> bool:
    """Run the acceptance-vs-claim comparison; record the WHY. Returns consistency.

    No claim -> vacuously consistent (today's behaviour, no detail keys added). A
    claim on a DIFFERENT metric is not applicable to this measurement (recorded as
    `claim_metric_mismatch`, non-gating — the §5.7 firewall already owns reported-
    metric identity). A matching claim is graded by `evaluate_claim`; an inconsistent
    verdict is a FALSIFICATION and gates the check FAIL."""
    if claim is None:
        return True
    details["claim_present"] = True
    details["claim_metric"] = claim.metric
    if claim.metric != metric_name:
        details["claim_applicable"] = False
        details["claim_reason"] = "claim_metric_mismatch"
        return True
    details["claim_applicable"] = True
    verdict = evaluate_claim(
        claim,
        measured_value=measured,
        ci_lower=ci[0],
        ci_upper=ci[1],
        precision_floor=config.precision_floor,
    )
    _record_claim(verdict, details)
    return verdict.consistent


def _record_claim(verdict: ClaimVerdict, details: dict[str, DetailValue]) -> None:
    """Mirror the ClaimVerdict into the CheckOutcome details (the report's WHY)."""
    details["claim_consistent"] = verdict.consistent
    details["claim_direction"] = verdict.direction
    details["claim_tolerance_kind"] = verdict.tolerance_kind
    details["claimed_value"] = verdict.claimed_value
    details["claim_measured_value"] = verdict.measured_value
    details["claim_tolerance"] = verdict.tolerance
    details["claim_effective_tolerance"] = verdict.effective_tolerance
    details["claim_precision_floor_applied"] = verdict.precision_floor_applied
    details["claim_reason"] = verdict.reason


def _dispersion(
    mean: float, std: float, config: PortfolioConfig
) -> tuple[bool, float, str, str]:
    """Return (passed, dispersion, branch, fail_reason)."""
    if abs(mean) < config.near_zero_threshold:
        dispersion = abs(std)
        passed = dispersion <= config.max_absolute_std
        return passed, dispersion, "absolute", "excessive_variance_absolute"
    dispersion = std / abs(mean)
    passed = dispersion <= config.max_relative_std
    return passed, dispersion, "relative", "excessive_variance"


def _confidence_interval(
    samples: list[float],
    mean: float,
    std: float,
    hypothesis_id: str,
    config: PortfolioConfig,
) -> tuple[tuple[float, float], int]:
    """Percentile bootstrap (default, seeded) or parametric t-interval (opt-in)."""
    if config.ci_method == "t_interval":
        return _t_interval(samples, mean, std), 0
    return _bootstrap_interval(samples, hypothesis_id, config)


def _t_interval(samples: list[float], mean: float, std: float) -> tuple[float, float]:
    n = len(samples)
    if n < 2:
        return (mean, mean)
    df = n - 1
    quantile = _T_975.get(df, _Z_95)
    half_width = quantile * std / (n**0.5)
    return (mean - half_width, mean + half_width)


def _bootstrap_interval(
    samples: list[float], hypothesis_id: str, config: PortfolioConfig
) -> tuple[tuple[float, float], int]:
    """Deterministic percentile bootstrap seeded by hypothesis_id + check name."""
    import random

    seed = rng_seed(hypothesis_id, _CHECK_NAME)
    rng = random.Random(seed)
    n = len(samples)
    resample_means: list[float] = []
    for _ in range(config.bootstrap_resamples):
        draw = [samples[rng.randrange(n)] for _ in range(n)]
        resample_means.append(sum(draw) / n)
    resample_means.sort()
    lo_index = max(0, int(0.025 * config.bootstrap_resamples))
    hi_index = min(config.bootstrap_resamples - 1, int(0.975 * config.bootstrap_resamples))
    return (resample_means[lo_index], resample_means[hi_index]), seed


def _build(
    started: float,
    *,
    passed: bool,
    details: dict[str, DetailValue],
    metric_name: str,
    point: float,
    ci: tuple[float, float],
    ci_method: str,
) -> StatisticalResult:
    outcome = make_outcome(
        check_id=CheckId.STATISTICAL,
        passed=passed,
        duration_seconds=time.perf_counter() - started,
        observed=point,
        confidence_interval=ci,
        details=details,
        error_class=None if passed else "StatisticalInvalid",
    )
    return StatisticalResult(
        outcome=outcome,
        metric_name=metric_name,
        point_estimate=point,
        confidence_interval=ci,
        ci_method=ci_method,
    )


__all__ = ["StatisticalResult", "check_statistical"]
