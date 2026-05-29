# limiting_case.py — Check 6: limiting cases (spec 009 §5.6).
#
# The adapter ships the candidate's observable in the analytic limit
# (`diagnostics["limiting_case_observable"]`, W2 §3.1). For each configured
# `LimitingCaseSpec`, the analytic answer is computed by resolving
# `expected_observable_fn` (a bounded `factory.validation.*` callable) on the
# observable's reference scale; the check fails if |observed - expected| exceeds
# the floored tolerance. Per-case observable/expected/tolerance/spec-path land in
# details so triage is one read away (runbook §2.3.5).

from __future__ import annotations

import time

from factory.adapter import RunArtifacts
from factory.artifacts import CheckId, CheckOutcome
from factory.validation.checks.common import (
    DetailValue,
    effective_tolerance,
    make_outcome,
    require_diagnostic_float,
)
from factory.validation.config import PortfolioConfig
from factory.validation.dotted import resolve_observable_fn

_OBSERVABLE_KEY = "limiting_case_observable"


def check_limiting_cases(
    artifacts: RunArtifacts,
    config: PortfolioConfig,
    *,
    reference: float,
) -> CheckOutcome:
    """Compare the candidate's limit observable against each analytic answer."""
    started = time.perf_counter()

    if not config.limiting_cases:
        return make_outcome(
            check_id=CheckId.LIMITING_CASE,
            passed=True,
            skipped=True,
            skipped_reason="no_limiting_cases_configured_for_domain",
            duration_seconds=time.perf_counter() - started,
            details={},
        )

    observed = require_diagnostic_float(artifacts, _OBSERVABLE_KEY, check="limiting_case")
    details: dict[str, DetailValue] = {"observed": observed}
    all_passed = True
    worst_error = 0.0
    any_floor = False

    for case in config.limiting_cases:
        eff_tol, floored = effective_tolerance(case.tolerance, config.precision_floor)
        any_floor = any_floor or floored
        expected = resolve_observable_fn(case.expected_observable_fn)(reference)
        error = abs(observed - expected)
        passed = error <= eff_tol
        all_passed = all_passed and passed
        worst_error = max(worst_error, error)
        details[f"{case.name}.expected"] = expected
        details[f"{case.name}.error"] = error
        details[f"{case.name}.tolerance"] = eff_tol
        details[f"{case.name}.transform_fn"] = case.transform_fn
        details[f"{case.name}.passed"] = passed

    details["precision_floor_applied"] = any_floor
    return make_outcome(
        check_id=CheckId.LIMITING_CASE,
        passed=all_passed,
        duration_seconds=time.perf_counter() - started,
        residual=worst_error,
        observed=observed,
        details=details,
        error_class=None if all_passed else "LimitingCaseFailed",
    )


__all__ = ["check_limiting_cases"]
