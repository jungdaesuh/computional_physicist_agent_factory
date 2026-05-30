"""DomainScope expansion-criteria grammar + evaluation (spec 003 §5.5, calibration-pending).

Asserts OBSERVABLE behavior of the pure parse/evaluate functions: a structured criterion
parses to its typed kind/comparator/threshold and evaluates met/not-met against
``ExpansionSignals``; a free-text line is a ``note`` whose evaluation is ``met=None`` (NOT
silently True); a malformed STRUCTURED line raises at the parse boundary. One behavior per
test (DAMP).
"""

from __future__ import annotations

import pytest

from factory.state_machine.expansion_criteria import (
    CriterionEvaluation,
    ExpansionCriteriaParseError,
    ExpansionSignals,
    evaluate_expansion_criteria,
    parse_expansion_criteria,
)


def _evaluate(line: str, signals: ExpansionSignals) -> CriterionEvaluation:
    """Parse one line and evaluate it; return the single CriterionEvaluation."""
    evaluations = evaluate_expansion_criteria(parse_expansion_criteria((line,)), signals)
    assert len(evaluations) == 1
    return evaluations[0]


def test_max_saturated_clusters_criterion_is_met_when_count_at_or_below_threshold() -> None:
    """``max_saturated_clusters:<=2`` is MET when the observed saturated count is <= 2."""
    evaluation = _evaluate(
        "max_saturated_clusters:<=2",
        ExpansionSignals(saturated_cluster_count=2, feasible_finding_count=0),
    )
    assert evaluation.criterion.kind == "max_saturated_clusters"
    assert evaluation.criterion.comparator == "<="
    assert evaluation.criterion.threshold == 2.0
    assert evaluation.met is True
    assert evaluation.observed == 2.0


def test_max_saturated_clusters_criterion_is_not_met_when_count_exceeds_threshold() -> None:
    """``max_saturated_clusters:<=2`` is NOT met when the observed saturated count is 3."""
    evaluation = _evaluate(
        "max_saturated_clusters:<=2",
        ExpansionSignals(saturated_cluster_count=3, feasible_finding_count=0),
    )
    assert evaluation.met is False
    assert evaluation.observed == 3.0


def test_min_feasible_findings_criterion_reads_the_feasible_signal() -> None:
    """``min_feasible_findings:>=5`` gates on ``feasible_finding_count`` (>= comparator)."""
    met = _evaluate(
        "min_feasible_findings:>=5",
        ExpansionSignals(saturated_cluster_count=99, feasible_finding_count=5),
    )
    assert met.criterion.kind == "min_feasible_findings"
    assert met.met is True
    not_met = _evaluate(
        "min_feasible_findings:>=5",
        ExpansionSignals(saturated_cluster_count=0, feasible_finding_count=4),
    )
    assert not_met.met is False


def test_cross_sim_coverage_criterion_reads_coverage_signal() -> None:
    """``min_cross_sim_observables:>=1`` is a STRUCTURED kind reading the coverage floor.

    Proves the SPEC §11 Phase B kind (T3): the line parses to the structured kind (NOT a
    note) and gates on the cross-sim coverage floor — met when the floor is at/above the
    threshold, not-met below it. Against the OLD code (which lacked this kind), the same
    line was an unrecognized leading token and parsed as a ``note`` with ``met=None`` — so
    ``kind == "min_cross_sim_observables"`` and a boolean ``met`` both fail pre-T3.
    """
    met = _evaluate(
        "min_cross_sim_observables:>=1",
        ExpansionSignals(
            saturated_cluster_count=0, feasible_finding_count=0, cross_sim_observable_floor=1
        ),
    )
    assert met.criterion.kind == "min_cross_sim_observables"
    assert met.criterion.comparator == ">="
    assert met.criterion.threshold == 1.0
    assert met.met is True
    assert met.observed == 1.0

    not_met = _evaluate(
        "min_cross_sim_observables:>=1",
        ExpansionSignals(
            saturated_cluster_count=0, feasible_finding_count=0, cross_sim_observable_floor=0
        ),
    )
    assert not_met.met is False
    assert not_met.observed == 0.0


def test_cross_sim_coverage_criterion_is_unevaluable_when_floor_is_unmeasured() -> None:
    """An unmeasured floor (``cross_sim_observable_floor=None``) yields ``met=None``, not a pass.

    When no catalog coverage seam is wired (the default), the floor is None and the
    structured ``min_cross_sim_observables`` criterion must NOT silently pass or fail — it
    is unevaluable this tick (tri-state None), exactly like a note. ``observed`` is None.
    """
    evaluation = _evaluate(
        "min_cross_sim_observables:>=1",
        ExpansionSignals(saturated_cluster_count=0, feasible_finding_count=0),
    )
    assert evaluation.criterion.kind == "min_cross_sim_observables"
    assert evaluation.met is None
    assert evaluation.observed is None


def test_free_text_line_is_a_note_that_does_not_gate() -> None:
    """A line that is not a structured predicate is a ``note`` with ``met=None``.

    ``met=None`` (NOT silently True/False) is the contract: a human note never gates the
    scope decision; the council reads it as context only (SPEC.md §1.1).
    """
    evaluation = _evaluate(
        "expand once a cross-domain analytical benchmark exists",
        ExpansionSignals(saturated_cluster_count=0, feasible_finding_count=0),
    )
    assert evaluation.criterion.kind == "note"
    assert evaluation.met is None
    assert evaluation.observed is None


def test_unrecognized_kind_token_is_a_note_not_an_error() -> None:
    """A free-text line that merely starts with a non-kind token stays a note.

    ``proven_analytical_benchmark`` (the existing fixture criterion) is not a recognized
    structured kind, so it parses as a note rather than raising.
    """
    evaluation = _evaluate(
        "proven_analytical_benchmark",
        ExpansionSignals(saturated_cluster_count=0, feasible_finding_count=0),
    )
    assert evaluation.criterion.kind == "note"
    assert evaluation.met is None


def test_malformed_structured_criterion_raises_at_the_parse_boundary() -> None:
    """A recognized kind with a non-numeric threshold raises ``ExpansionCriteriaParseError``.

    Loud at the parse boundary: a criterion the operator plainly intended to gate scope
    must never silently degrade to an inert note.
    """
    with pytest.raises(ExpansionCriteriaParseError):
        parse_expansion_criteria(("max_saturated_clusters:<=not_a_number",))


def test_structured_criterion_missing_comparator_raises() -> None:
    """A recognized kind with no recognized comparator raises (it is a broken predicate)."""
    with pytest.raises(ExpansionCriteriaParseError):
        parse_expansion_criteria(("min_feasible_findings:5",))


def test_non_finite_threshold_raises() -> None:
    """A recognized kind with a non-finite threshold (inf/nan) raises — never gates on it."""
    with pytest.raises(ExpansionCriteriaParseError):
        parse_expansion_criteria(("max_saturated_clusters:<=inf",))


def test_evaluation_preserves_order_and_mixes_structured_and_notes() -> None:
    """A criteria tuple evaluates in order, mixing structured (met bool) and notes (None)."""
    criteria = parse_expansion_criteria(
        ("max_saturated_clusters:<=1", "a human note", "min_feasible_findings:>=2")
    )
    evaluations = evaluate_expansion_criteria(
        criteria, ExpansionSignals(saturated_cluster_count=0, feasible_finding_count=2)
    )
    assert [e.met for e in evaluations] == [True, None, True]
