# symmetry_holdout.py — Check 5: held-out symmetry tests (spec 009 §5.5).
#
# The defense against invariant hacking (SPEC.md §10.3). The adapter ships the
# candidate observable under a held-out symmetry transform
# (`diagnostics["symmetry_holdout_observable"]`, W2.5 made these REAL transforms).
# The held-out fixtures live under `fixtures/symmetry/<domain>/*.yaml` — OUTSIDE
# any code-gen-visible path — and each declares which observable the transform
# must preserve and its tolerance. A true symmetry leaves the observable invariant:
# the check fails if |primary - transformed| exceeds the floored tolerance for ANY
# loaded case. Do NOT loosen the tolerance to make a candidate pass (the trap).

from __future__ import annotations

import time
from pathlib import Path

import yaml

from factory.adapter import RunArtifacts
from factory.artifacts import CheckId, CheckOutcome
from factory.validation.checks.common import (
    DetailValue,
    effective_tolerance,
    make_outcome,
    require_diagnostic_float,
)
from factory.validation.config import PortfolioConfig
from factory.validation.errors import SymmetryHeldOutFailed

_OBSERVABLE_KEY = "symmetry_holdout_observable"


def check_symmetry_holdout(
    artifacts: RunArtifacts,
    config: PortfolioConfig,
    *,
    primary_value: float,
    reweighted: bool = False,
) -> CheckOutcome:
    """Assert the held-out symmetry transform leaves the observable invariant.

    `primary_value` is the candidate's pre-registered metric (the value the
    symmetry must preserve). `reweighted` halves the tolerance when cross-sim was
    missing (§5.8.3)."""
    started = time.perf_counter()
    fixture_dir = config.symmetry_fixture_dir()
    cases = _load_cases(fixture_dir, config.symmetry_case_count)
    if not cases:
        # A required defense with no fixtures is a LOUD failure, not a silent skip.
        raise SymmetryHeldOutFailed(
            f"no held-out symmetry fixtures for domain {config.domain!r} under {fixture_dir}; "
            "the anti-invariant-hacking defense cannot run"
        )

    transformed = require_diagnostic_float(artifacts, _OBSERVABLE_KEY, check="symmetry_holdout")
    base_tol = config.symmetry_tolerance / 2.0 if reweighted else config.symmetry_tolerance
    eff_tol, floored = effective_tolerance(base_tol, config.precision_floor)

    details: dict[str, DetailValue] = {
        "cases_run": len(cases),
        "fixture_path": str(fixture_dir),
        "transformed_observable": transformed,
        "primary_value": primary_value,
        "tolerance": eff_tol,
        "reweighted_for_missing_cross_sim": reweighted,
        "precision_floor_applied": floored,
    }
    all_passed = True
    worst_residual = 0.0
    failed_cases: list[str] = []

    for case in cases:
        # The held-out fixture names which observable value the transform preserves;
        # default is the candidate's own primary value (an invariance test).
        baseline = case.expected_invariant if case.expected_invariant is not None else primary_value
        residual = abs(transformed - baseline)
        passed = residual <= eff_tol
        all_passed = all_passed and passed
        worst_residual = max(worst_residual, residual)
        if not passed:
            failed_cases.append(case.name)
        details[f"{case.name}.residual"] = residual
        details[f"{case.name}.transform_fn"] = case.transform_fn
        details[f"{case.name}.passed"] = passed

    if failed_cases:
        details["cases_failed"] = ",".join(sorted(failed_cases))

    return make_outcome(
        check_id=CheckId.SYMMETRY_HOLDOUT,
        passed=all_passed,
        duration_seconds=time.perf_counter() - started,
        residual=worst_residual,
        tolerance=eff_tol,
        tolerance_kind="absolute",
        observed=transformed,
        threshold=eff_tol,
        details=details,
        error_class=None if all_passed else "SymmetryHeldOutFailed",
    )


class _SymmetryCase:
    """One deterministic held-out symmetry case parsed from a fixture file.

    `transform_fn` is the SYMBOLIC NAME of the symmetry the trusted solver applies when
    it computes ``diagnostics["symmetry_holdout_observable"]`` (e.g. "reflect_x") — it
    is recorded in the outcome details for audit, NOT an importable callable the
    validator resolves (the transform lives in the trusted adapter, not here).
    `expected_invariant` is the value the transform must preserve; None means the
    candidate's own primary value (an invariance test)."""

    __slots__ = ("name", "transform_fn", "expected_invariant")

    def __init__(self, name: str, transform_fn: str, expected_invariant: float | None) -> None:
        self.name = name
        self.transform_fn = transform_fn
        self.expected_invariant = expected_invariant


def _load_cases(fixture_dir: Path, limit: int) -> list[_SymmetryCase]:
    """Load up to `limit` held-out cases in deterministic (sorted) filename order."""
    if not fixture_dir.is_dir():
        return []
    cases: list[_SymmetryCase] = []
    for path in sorted(fixture_dir.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise SymmetryHeldOutFailed(f"symmetry fixture {path} must be a YAML mapping")
        name = str(raw.get("name", path.stem))
        transform_fn = str(raw["transform_fn"])
        expected = raw.get("expected_invariant")
        expected_invariant = None if expected is None else float(expected)
        cases.append(_SymmetryCase(name, transform_fn, expected_invariant))
        if len(cases) >= limit:
            break
    return cases


__all__ = ["check_symmetry_holdout"]
