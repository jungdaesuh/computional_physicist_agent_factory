# claim.py — Acceptance-vs-claim falsification (spec 009 §5.7, integrity boundary).
#
# The statistical check (§5.7) verifies the measured pre-registered metric is
# well-DETERMINED (enough seeds, low dispersion, a CI). This module adds the
# orthogonal question that makes the portfolio FALSIFY a hypothesis: is the measured
# value CONSISTENT with what the hypothesis CLAIMED? A `HypothesisSpec.falsifiable_
# claim` is the machine-checkable assertion under test:
#
#     FalsifiableClaim = {
#         metric: str, claimed_value: float, tolerance: float,
#         tolerance_kind: "absolute" | "relative",
#         direction: "equals" | "at_most" | "at_least",
#     }
#
# A claim is read here STRUCTURALLY (a `Protocol`), not by importing the artifact
# class. The sibling W9 wave owns `factory.artifacts.FalsifiableClaim`; this consumer
# codes against the documented contract so it works whether or not the field has
# landed on disk yet (the portfolio reads it fail-open via `getattr(..., None)`).
#
# This is an INTEGRITY boundary: a claim-contradiction is a genuine scientific
# FALSIFICATION, surfaced LOUD as `ClaimVerdict.consistent is False` with the full
# (claimed, measured, tolerance, verdict, reason) recorded — never an error, never
# silently absorbed.

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

ClaimDirection = Literal["equals", "at_most", "at_least"]
ClaimToleranceKind = Literal["absolute", "relative"]


@runtime_checkable
class FalsifiableClaimLike(Protocol):
    """The documented `FalsifiableClaim` contract, read-only (consumer-side SSOT).

    A structural type so the validation module never imports the artifact (the
    LLM-free / no-`factory.artifacts`-coupling-beyond-the-public-API boundary holds)
    and is robust to the W9 wave landing the field later. The five attributes mirror
    the machine-checkable assertion under test (spec 009 §5.7)."""

    @property
    def metric(self) -> str: ...
    @property
    def claimed_value(self) -> float: ...
    @property
    def tolerance(self) -> float: ...
    @property
    def tolerance_kind(self) -> ClaimToleranceKind: ...
    @property
    def direction(self) -> ClaimDirection: ...


@dataclass(frozen=True)
class ClaimVerdict:
    """The deterministic acceptance-vs-claim comparison, with the WHY for the report.

    `consistent is False` is a FALSIFICATION (the measured metric contradicts the
    hypothesis's claimed value under `direction` within `effective_tolerance`). All
    fields are recorded into the STATISTICAL `CheckOutcome.details` so the RunReport
    can explain exactly why the hypothesis was falsified."""

    consistent: bool
    direction: ClaimDirection
    tolerance_kind: ClaimToleranceKind
    claimed_value: float
    measured_value: float
    tolerance: float
    effective_tolerance: float  # absolute tolerance after kind + precision floor
    precision_floor_applied: bool
    ci_lower: float
    ci_upper: float
    reason: str  # "consistent" | "contradicts_<direction>"


def _absolute_tolerance(
    claim: FalsifiableClaimLike, precision_floor: float
) -> tuple[float, bool]:
    """Resolve the claim's tolerance to an ABSOLUTE band, floored at the precision floor.

    A relative tolerance is taken against the magnitude of the CLAIMED value (the
    fixed reference scale of the assertion), so the band is independent of the
    measured value. Returns ``(effective_absolute_tol, floor_applied)``."""
    if claim.tolerance_kind == "relative":
        prescribed = claim.tolerance * abs(claim.claimed_value)
    else:
        prescribed = claim.tolerance
    if precision_floor > prescribed:
        return precision_floor, True
    return prescribed, False


def evaluate_claim(
    claim: FalsifiableClaimLike,
    *,
    measured_value: float,
    ci_lower: float,
    ci_upper: float,
    precision_floor: float,
) -> ClaimVerdict:
    """Compare the measured metric against the claim per `direction` within tolerance.

    The comparison is CI-aware where the spec prescribes it (spec 009 §5.7):

    - ``equals``  — consistent iff the point estimate is within the band
      (``|measured - claimed| <= tol``) OR the claimed value lies inside the
      CI widened by the tolerance (``ci_lower - tol <= claimed <= ci_upper + tol``).
      A wide CI that brackets the claim is NOT a falsification; a tight measurement
      far from the claim IS.
    - ``at_most``  — the claim asserts ``metric <= claimed``; consistent iff
      ``measured <= claimed + tol`` (the bound widened by the tolerance).
    - ``at_least`` — the claim asserts ``metric >= claimed``; consistent iff
      ``measured >= claimed - tol``.

    Deterministic and total over the closed `direction` set. Never raises: an
    inconsistent verdict is a FALSIFICATION result, not an error."""
    tol, floored = _absolute_tolerance(claim, precision_floor)
    claimed = claim.claimed_value

    if claim.direction == "equals":
        within_point = abs(measured_value - claimed) <= tol
        within_ci = (ci_lower - tol) <= claimed <= (ci_upper + tol)
        consistent = within_point or within_ci
    elif claim.direction == "at_most":
        consistent = measured_value <= claimed + tol
    else:  # "at_least"
        consistent = measured_value >= claimed - tol

    reason = "consistent" if consistent else f"contradicts_{claim.direction}"
    return ClaimVerdict(
        consistent=consistent,
        direction=claim.direction,
        tolerance_kind=claim.tolerance_kind,
        claimed_value=claimed,
        measured_value=measured_value,
        tolerance=claim.tolerance,
        effective_tolerance=tol,
        precision_floor_applied=floored,
        ci_lower=ci_lower,
        ci_upper=ci_upper,
        reason=reason,
    )


__all__ = [
    "ClaimDirection",
    "ClaimToleranceKind",
    "ClaimVerdict",
    "FalsifiableClaimLike",
    "evaluate_claim",
]
