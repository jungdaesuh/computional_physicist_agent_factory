# common.py — Shared primitives for the nine deterministic G4 checks (spec 009 §5).
#
# Provides: the finite-precision floor (FIX_PLAN §15.7), a deterministic RNG-seed
# helper (§5.10), a typed read of a RunArtifacts diagnostic that raises LOUD on a
# missing/ill-typed key (integrity boundary — never a silent default), and the
# `CheckOutcome` factory that stamps both the thin and rich SSOT fields.

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Literal

from factory.adapter import RunArtifacts
from factory.artifacts import CheckId, CheckOutcome, CheckResult, ProvenanceBlock

DetailValue = str | int | float | bool
ToleranceKind = Literal["absolute", "relative", "mixed"]


def effective_tolerance(prescribed: float, precision_floor: float) -> tuple[float, bool]:
    """Floor a prescribed tolerance at the precision floor (§5, FIX_PLAN §15.7).

    Returns ``(effective_tol, floor_applied)`` where ``floor_applied`` is True
    when the floor raised the prescribed value. ``CheckOutcome.tolerance`` records
    the effective value; ``details["precision_floor_applied"]`` records the flag."""
    if precision_floor > prescribed:
        return precision_floor, True
    return prescribed, False


def rng_seed(hypothesis_id: str, check_name: str) -> int:
    """Deterministic 64-bit RNG seed from ``hypothesis_id`` + check name (§5.10).

    The same inputs always yield the same seed, so a seeded check (e.g. the
    bootstrap CI) re-runs bit-identically. Recorded in ``details["rng_seed"]``."""
    digest = hashlib.sha256(f"{hypothesis_id}:{check_name}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def require_diagnostic_float(
    artifacts: RunArtifacts, key: str, *, check: str
) -> float:
    """Read a numeric ``diagnostics[key]`` or raise LOUD (integrity boundary).

    The adapter contract (W2 §3.1) promises these keys; a missing one is an
    adapter bug surfaced as a check failure, never a silent skip. The caller
    decides which error class to raise — this helper raises ``KeyError`` /
    ``TypeError`` carrying the offending key so the caller can re-raise."""
    if key not in artifacts.diagnostics:
        raise KeyError(f"{check}: required diagnostic {key!r} absent from RunArtifacts")
    value = artifacts.diagnostics[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{check}: diagnostic {key!r} must be numeric, got {value!r}")
    return float(value)


def diagnostic_mapping(
    artifacts: RunArtifacts, key: str, *, check: str
) -> Mapping[str, float]:
    """Read a ``diagnostics[key]`` dict[str,float] or raise LOUD."""
    if key not in artifacts.diagnostics:
        raise KeyError(f"{check}: required diagnostic {key!r} absent from RunArtifacts")
    value = artifacts.diagnostics[key]
    if not isinstance(value, Mapping):
        raise TypeError(f"{check}: diagnostic {key!r} must be a mapping, got {value!r}")
    coerced: dict[str, float] = {}
    for sub_key, sub_value in value.items():
        if isinstance(sub_value, bool) or not isinstance(sub_value, (int, float)):
            raise TypeError(
                f"{check}: diagnostic {key!r}[{sub_key!r}] must be numeric, got {sub_value!r}"
            )
        coerced[str(sub_key)] = float(sub_value)
    return coerced


def make_outcome(
    *,
    check_id: CheckId,
    passed: bool,
    duration_seconds: float,
    skipped: bool = False,
    skipped_reason: str | None = None,
    residual: float | None = None,
    tolerance: float | None = None,
    tolerance_kind: ToleranceKind | None = None,
    tolerance_relative: float | None = None,
    tolerance_absolute: float | None = None,
    observed: float | None = None,
    expected: float | None = None,
    threshold: float | None = None,
    confidence_interval: tuple[float, float] | None = None,
    details: Mapping[str, DetailValue] | None = None,
    provenance: ProvenanceBlock | None = None,
    error_class: str | None = None,
    rationale: str | None = None,
) -> CheckOutcome:
    """Build a rich `CheckOutcome` stamping both the thin and SSOT-rich fields.

    `outcome` is derived from `passed`/`skipped`; `check_name` mirrors the
    `check_id` literal so the thin consumers keep working."""
    result = None if skipped else (CheckResult.PASS if passed else CheckResult.FAIL)
    return CheckOutcome(
        check_name=check_id.value,
        passed=passed,
        residual=residual,
        tolerance=tolerance,
        skipped=skipped,
        rationale=rationale,
        check_id=check_id,
        outcome=result,
        skipped_reason=skipped_reason,
        tolerance_kind=tolerance_kind,
        tolerance_relative=tolerance_relative,
        tolerance_absolute=tolerance_absolute,
        observed=observed,
        expected=expected,
        threshold=threshold,
        confidence_interval=confidence_interval,
        details=dict(details or {}),
        provenance=provenance,
        error_class=error_class,
        duration_seconds=duration_seconds,
    )


__all__ = [
    "DetailValue",
    "ToleranceKind",
    "diagnostic_mapping",
    "effective_tolerance",
    "make_outcome",
    "require_diagnostic_float",
    "rng_seed",
]
