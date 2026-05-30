# expansion_criteria.py — DomainScope.expansion_criteria grammar + evaluator (spec 003 §5.5).
#
# DomainScope.expansion_criteria is a ``tuple[str, ...]`` of human-authored lines
# (NO artifact schema change — the field stays a string tuple). Some of those lines
# are STRUCTURED gating predicates over ledger-derived signals; the rest are free-text
# operator notes. This module is the SSOT for that grammar and its evaluation.
#
# CALIBRATION-PENDING (docs/specs/003-state-machine.md §9 "C5 expansion criteria
# semantics ... Needs calibration"): the recognized kinds and their thresholds are NOT
# a final policy. This module formalizes the GRAMMAR (so a structured criterion parses
# loudly and a note never gates) and the EVALUATION (so the C5 council sees an
# informational met/not-met signal). It is deliberately NOT an auto-decision: per
# SPEC.md §1.1 the C5 Council is the judgment gate and is never overruled by a
# mechanical evaluation. ``evaluate_expansion_criteria`` returns ``met`` as a tri-state
# (True / False / None) — None for a note or an unevaluable criterion, NEVER silently
# coerced to True.
#
# Grammar (one criterion per line):
#   "<kind>:<comparator><threshold>"
#     kind       ∈ {"max_saturated_clusters", "min_feasible_findings"}
#     comparator ∈ {"<=", ">="}
#     threshold  is a finite number (int/float)
# A line that does not match this shape is an unstructured ``note`` criterion (it does
# NOT gate). A line whose ``kind`` IS recognized but whose comparator/threshold is
# malformed raises ``ExpansionCriteriaParseError`` — loud at the parse boundary, because
# a structured criterion the operator clearly intended must not silently degrade to a
# note. The two kinds are tied to the two ledger signals C5 already computes
# (saturated-cluster count, feasible-finding count); more kinds are YAGNI until a
# matching ledger signal exists.

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from factory.state_machine.errors import GateError

# The criterion kinds tied to an AVAILABLE ledger signal (see ExpansionSignals). A
# ``note`` is the open kind for any line that does not parse as a structured predicate.
CriterionKind = Literal["max_saturated_clusters", "min_feasible_findings", "note"]
Comparator = Literal["<=", ">="]

# The structured kinds as a typed tuple (SSOT). Iterating it to match a line's leading
# token narrows ``kind`` to the exact ``CriterionKind`` Literal member — no str->Any cast.
_STRUCTURED_KINDS: tuple[CriterionKind, ...] = ("max_saturated_clusters", "min_feasible_findings")
_COMPARATORS: tuple[Comparator, ...] = ("<=", ">=")


class ExpansionCriteriaParseError(GateError):
    """A structured expansion-criterion line was malformed (spec 003 §5.5).

    Raised only when a line's leading token IS a recognized structured ``kind`` but the
    comparator/threshold tail does not parse (e.g. ``max_saturated_clusters:<=abc``). A
    line whose leading token is not a recognized kind is NOT an error — it is a free-text
    operator ``note`` (``ExpansionCriterion(kind="note", ...)``). Loud here because a
    criterion the operator plainly intended to gate scope must never silently become an
    inert note. Rooted at ``GateError`` so the operator's one ``FactoryError`` catch sees it.
    """


@dataclass(frozen=True, slots=True)
class ExpansionCriterion:
    """One parsed DomainScope expansion criterion (the grammar's atom).

    A STRUCTURED criterion carries a recognized ``kind`` plus the ``comparator`` and
    ``threshold`` it gates on. A free-text ``note`` carries ``kind == "note"`` with
    ``comparator`` and ``threshold`` both None; it never gates (its evaluation is
    ``met=None``). ``raw`` is the original line, preserved verbatim for the C5 context
    document and for round-tripping back into the string-tuple field.
    """

    kind: CriterionKind
    raw: str
    comparator: Comparator | None = None
    threshold: float | None = None


@dataclass(frozen=True, slots=True)
class ExpansionSignals:
    """The ledger-derived facts the expansion-criteria evaluator reads (spec 003 §5.5).

    A frozen snapshot the C5 scheduler assembles from the ledger before deliberation:
    ``saturated_cluster_count`` is ``len(Ledger.saturated_hypothesis_clusters(...))`` (the
    count of gap-clusters measured saturated under the scheduler's calibration-pending
    thresholds); ``feasible_finding_count`` is the number of non-stale ledger entries that
    reached the PASSED terminal (published internal/external) — the supply of usable findings
    in the current scope. Both gate the two structured criterion kinds.
    """

    saturated_cluster_count: int
    feasible_finding_count: int


@dataclass(frozen=True, slots=True)
class CriterionEvaluation:
    """The evaluation of one ExpansionCriterion against ExpansionSignals (informational).

    ``met`` is tri-state: True / False for an evaluated structured criterion, and None
    for a ``note`` or an otherwise unevaluable criterion (NEVER silently True).
    ``observed`` is the signal value the comparator was applied to (None for a note).
    ``detail`` is a one-line human explanation for the C5 context document. This is an
    informational signal for the council — it is not a decision (SPEC.md §1.1).
    """

    criterion: ExpansionCriterion
    met: bool | None
    observed: float | None
    detail: str


def parse_expansion_criteria(raw: tuple[str, ...]) -> tuple[ExpansionCriterion, ...]:
    """Parse DomainScope.expansion_criteria strings into typed criteria (spec 003 §5.5).

    Each line is parsed independently into one ``ExpansionCriterion``. A line matching
    ``<kind>:<comparator><threshold>`` for a recognized structured ``kind`` yields a
    structured criterion; any other line yields a ``note`` criterion (it does not gate).
    A line whose leading token IS a recognized kind but whose tail is malformed raises
    ``ExpansionCriteriaParseError`` — never silently demoted to a note. Pure + total over
    free text; loud only on a malformed structured line.
    """
    return tuple(_parse_line(line) for line in raw)


def _parse_line(raw: str) -> ExpansionCriterion:
    """Parse one expansion-criterion line (see ``parse_expansion_criteria``)."""
    head, separator, tail = raw.partition(":")
    token = head.strip()
    structured_kind = next((kind for kind in _STRUCTURED_KINDS if kind == token), None)
    if separator == "" or structured_kind is None:
        # No "kind:" prefix, or an unrecognized leading token: a free-text operator
        # note. Notes never gate; their evaluation is met=None.
        return ExpansionCriterion(kind="note", raw=raw)

    comparator, threshold = _parse_predicate(structured_kind, tail.strip(), raw)
    return ExpansionCriterion(
        kind=structured_kind,
        raw=raw,
        comparator=comparator,
        threshold=threshold,
    )


def _parse_predicate(kind: str, body: str, raw: str) -> tuple[Comparator, float]:
    """Split a structured criterion body into (comparator, threshold); loud on malformed.

    ``body`` is the text after ``<kind>:``. It must start with a recognized comparator
    (``<=`` / ``>=``) followed by a finite number. A recognized kind with a bad body is a
    deliberate-but-broken criterion -> ``ExpansionCriteriaParseError`` (never a silent note).
    """
    for comparator in _COMPARATORS:
        if body.startswith(comparator):
            number_text = body[len(comparator):].strip()
            threshold = _parse_finite_number(number_text, kind, raw)
            return comparator, threshold
    raise ExpansionCriteriaParseError(
        f"expansion criterion {raw!r} has kind {kind!r} but no recognized comparator "
        f"({' / '.join(_COMPARATORS)}) at the start of {body!r}"
    )


def _parse_finite_number(text: str, kind: str, raw: str) -> float:
    """Parse a finite threshold number; ``ExpansionCriteriaParseError`` on non-finite/garbage."""
    try:
        value = float(text)
    except ValueError as exc:
        raise ExpansionCriteriaParseError(
            f"expansion criterion {raw!r} (kind {kind!r}) has a non-numeric threshold {text!r}"
        ) from exc
    if not math.isfinite(value):
        raise ExpansionCriteriaParseError(
            f"expansion criterion {raw!r} (kind {kind!r}) has a non-finite threshold {text!r}"
        )
    return value


def evaluate_expansion_criteria(
    criteria: tuple[ExpansionCriterion, ...],
    signals: ExpansionSignals,
) -> tuple[CriterionEvaluation, ...]:
    """Evaluate parsed criteria against ledger signals (pure; informational, not a decision).

    Returns one ``CriterionEvaluation`` per criterion, preserving order. A structured
    criterion is compared against its bound signal (``max_saturated_clusters`` ->
    ``saturated_cluster_count``; ``min_feasible_findings`` -> ``feasible_finding_count``)
    and yields ``met=True/False``. A ``note`` yields ``met=None`` (it does not gate). The
    result feeds the C5 context document so the council sees which thresholds the current
    ledger state meets — the council still judges (SPEC.md §1.1). Calibration-pending per
    spec 003 §9.
    """
    return tuple(_evaluate_one(criterion, signals) for criterion in criteria)


def _evaluate_one(
    criterion: ExpansionCriterion, signals: ExpansionSignals
) -> CriterionEvaluation:
    """Evaluate one criterion (see ``evaluate_expansion_criteria``)."""
    if criterion.kind == "note":
        return CriterionEvaluation(
            criterion=criterion,
            met=None,
            observed=None,
            detail=f"note (not a gating criterion): {criterion.raw!r}",
        )

    observed = _signal_for_kind(criterion.kind, signals)
    # A structured criterion always carries a comparator + threshold (the parser
    # guarantees it); the assert documents that invariant for the type checker.
    assert criterion.comparator is not None and criterion.threshold is not None
    met = _compare(observed, criterion.comparator, criterion.threshold)
    return CriterionEvaluation(
        criterion=criterion,
        met=met,
        observed=float(observed),
        detail=(
            f"{criterion.kind} observed={observed} {criterion.comparator} "
            f"{criterion.threshold} -> {'met' if met else 'not met'}"
        ),
    )


def _signal_for_kind(kind: CriterionKind, signals: ExpansionSignals) -> int:
    """Map a structured criterion kind to the ledger signal it gates on (SSOT)."""
    if kind == "max_saturated_clusters":
        return signals.saturated_cluster_count
    if kind == "min_feasible_findings":
        return signals.feasible_finding_count
    # "note" is handled before this is reached; a new structured kind without a signal
    # mapping is a code bug, surfaced loudly rather than silently treated as unmet.
    raise ExpansionCriteriaParseError(f"no ledger signal mapped for criterion kind {kind!r}")


def _compare(observed: float, comparator: Comparator, threshold: float) -> bool:
    """Apply a comparator to ``(observed, threshold)`` (the only two comparators in grammar)."""
    if comparator == "<=":
        return observed <= threshold
    return observed >= threshold


__all__ = [
    "Comparator",
    "CriterionEvaluation",
    "CriterionKind",
    "ExpansionCriteriaParseError",
    "ExpansionCriterion",
    "ExpansionSignals",
    "evaluate_expansion_criteria",
    "parse_expansion_criteria",
]
