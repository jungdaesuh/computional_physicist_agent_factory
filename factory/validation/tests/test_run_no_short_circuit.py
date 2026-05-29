"""No short-circuit + fail-closed aggregate (spec 009 §1, §5): the integrity boundary.

These are the headline integrity tests: a single failing check does NOT stop the
others (diagnostic completeness), an INCOMPLETE portfolio is graded FAIL (never
silently PASS), and the pre_registered_metric firewall blocks a success_metric
swap end-to-end."""

from __future__ import annotations

from factory.artifacts import CheckId, CheckOutcome, CycleId, ValidationVerdict
from factory.validation import ValidationPortfolio
from factory.validation.portfolio import _aggregate_verdict, _backfill_missing_checks
from factory.validation.tests.conftest import (
    StubCrossRunner,
    make_candidate,
    make_experiment,
    make_hypothesis,
)

_SIM = "quantum1d-schrodinger-fd"
_METRIC = "ground_state_energy"


def _portfolio(secondary: float | None = 0.5) -> ValidationPortfolio:
    return ValidationPortfolio.mock_factory(cross_runner=StubCrossRunner(secondary_value=secondary))


def test_all_nine_checks_run_even_when_conservation_fails() -> None:
    """A candidate that fails conservation still produces all nine check outcomes."""
    candidate = make_candidate(_SIM, variant="invariant_violation")
    result = _portfolio().run(
        make_hypothesis(_METRIC),
        make_experiment(_SIM, _METRIC),
        candidate,
        CycleId("cycle-1"),
    )
    present = {o.check_id for o in result.per_check_outcomes}
    assert present == set(CheckId)  # all nine ran; no first-failure abort
    assert result.verdict is ValidationVerdict.FAIL


def test_incomplete_portfolio_is_failed_never_passed() -> None:
    """An aggregate over fewer than nine checks is FAIL — the core integrity fix.

    A stripped portfolio (here: only the eight passing checks, conservation
    missing) must NEVER be graded PASS even though every present check passed."""
    passing_eight = [
        CheckOutcome(
            check_name=cid.value,
            passed=True,
            residual=None,
            tolerance=None,
            skipped=False,
            rationale=None,
            check_id=cid,
        )
        for cid in CheckId
        if cid is not CheckId.CONSERVATION
    ]
    verdict, overall = _aggregate_verdict(passing_eight)
    assert verdict is ValidationVerdict.FAIL
    assert overall == "fail"


def test_missing_check_is_backfilled_as_a_failing_outcome() -> None:
    """A missing check_id is materialised as an explicit FAILING outcome (structural).

    This keeps the fail-closed property consistent with the artifact-layer validator:
    a missing defense is represented as a failed one, never as an absent one."""
    eight = [
        CheckOutcome(
            check_name=cid.value,
            passed=True,
            residual=None,
            tolerance=None,
            skipped=False,
            rationale=None,
            check_id=cid,
        )
        for cid in CheckId
        if cid is not CheckId.PROVENANCE
    ]
    backfilled = _backfill_missing_checks(eight)
    assert {o.check_id for o in backfilled} == set(CheckId)
    provenance = next(o for o in backfilled if o.check_id is CheckId.PROVENANCE)
    assert provenance.passed is False
    assert provenance.skipped is False
    assert provenance.details["reason"] == "check_missing_from_portfolio"


def test_complete_all_passing_portfolio_is_pass() -> None:
    """The same aggregate over all nine passing checks is PASS (the control)."""
    passing_nine = [
        CheckOutcome(
            check_name=cid.value,
            passed=True,
            residual=None,
            tolerance=None,
            skipped=False,
            rationale=None,
            check_id=cid,
        )
        for cid in CheckId
    ]
    verdict, overall = _aggregate_verdict(passing_nine)
    assert verdict is ValidationVerdict.PASS
    assert overall == "pass"


def test_pre_registered_metric_firewall_blocks_a_success_metric_swap() -> None:
    """The metric comes from HypothesisSpec.pre_registered_metric, not success_metric.

    Here the hypothesis pre-registered `ground_state_energy` but the candidate
    reported (and the experiment's success_metric is) a different metric — the
    firewall fails the portfolio with reason=metric_swap, defeating the cherry-pick."""
    candidate = make_candidate(_SIM, metric_name="max_elongation")
    result = _portfolio().run(
        make_hypothesis(_METRIC),  # pre-registered: ground_state_energy
        make_experiment(_SIM, "max_elongation"),  # bypass field would have allowed the swap
        candidate,
        CycleId("cycle-swap"),
    )
    statistical = next(o for o in result.per_check_outcomes if o.check_id is CheckId.STATISTICAL)
    assert statistical.passed is False
    assert statistical.details["reason"] == "metric_swap"
    assert result.verdict is ValidationVerdict.FAIL


def test_cross_simulator_disagreement_fails_the_portfolio() -> None:
    """A sibling that disagrees past tolerance fails the whole portfolio end-to-end."""
    candidate = make_candidate(_SIM, seed_values={1: 0.5, 2: 0.5, 3: 0.5})
    disagree = StubCrossRunner(secondary_value=9.0, tolerance=1e-3, tolerance_kind="relative")
    portfolio = ValidationPortfolio.mock_factory(cross_runner=disagree)
    result = portfolio.run(
        make_hypothesis(_METRIC),
        make_experiment(_SIM, _METRIC),
        candidate,
        CycleId("cycle-xsim"),
    )
    cross = next(o for o in result.per_check_outcomes if o.check_id is CheckId.CROSS_SIMULATOR)
    assert cross.passed is False
    assert cross.error_class == "CrossSimulatorDisagreement"
    assert result.verdict is ValidationVerdict.FAIL
