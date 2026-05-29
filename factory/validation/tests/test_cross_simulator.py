"""Cross-simulator check (spec 009 §5.8): agreement, disagreement, kinds, unavailability."""

from __future__ import annotations

from factory.validation.checks.cross_simulator import check_cross_simulator
from factory.validation.config import load_domain_config
from factory.validation.tests.conftest import StubCrossRunner

_CFG = load_domain_config("plasma-fieldline")


def _check(runner: StubCrossRunner, primary: float = 1.0):  # type: ignore[no-untyped-def]
    return check_cross_simulator(
        runner=runner,
        primary_simulator_id="fieldline-biotsavart",
        observable="rotational_transform",
        primary_value=primary,
        equivalence_map_version="map-v1",
        config=_CFG,
    )


def test_agreement_within_relative_tolerance_passes() -> None:
    """A sibling value within the relative tolerance records a passing comparison."""
    runner = StubCrossRunner(secondary_value=1.0001, tolerance=1e-2, tolerance_kind="relative")
    result = _check(runner)
    assert result.outcome.passed is True
    assert result.comparison.secondary_simulator_id == "stub-secondary"
    assert result.comparison.agreement is True
    assert result.comparison.equivalence_map_version == "map-v1"


def test_relative_disagreement_fails() -> None:
    """A sibling value beyond the relative tolerance fails CrossSimulatorDisagreement."""
    runner = StubCrossRunner(secondary_value=1.5, tolerance=1e-2, tolerance_kind="relative")
    result = _check(runner)
    assert result.outcome.passed is False
    assert result.outcome.error_class == "CrossSimulatorDisagreement"
    assert result.comparison.agreement is False


def test_absolute_kind_uses_absolute_bound() -> None:
    """An absolute tolerance grades |primary - secondary| directly."""
    runner = StubCrossRunner(secondary_value=1.0 + 5e-6, tolerance=1e-5, tolerance_kind="absolute")
    result = _check(runner)
    assert result.outcome.passed is True
    assert result.comparison.tolerance_kind == "absolute"


def test_mixed_kind_uses_asme_max_rule() -> None:
    """Mixed = max(relative*|primary|, absolute); the looser bound dominates (ASME V&V 20)."""
    # primary=1.0; rel*|primary| = 1e-3, abs = 1e-2 -> bound is max = 1e-2; delta 5e-3 passes.
    runner = StubCrossRunner(
        secondary_value=1.005,
        tolerance=1e-2,
        tolerance_kind="mixed",
        tolerance_relative=1e-3,
        tolerance_absolute=1e-2,
    )
    result = _check(runner)
    assert result.outcome.passed is True
    assert result.comparison.tolerance_kind == "mixed"


def test_no_secondary_records_unavailable_and_skips_when_not_required() -> None:
    """No sibling + require=False records unavailable and skips (reweight happens elsewhere)."""
    runner = StubCrossRunner(available=False)
    result = _check(runner)
    assert result.secondary_available is False
    assert result.comparison.secondary_simulator_id is None
    assert result.outcome.skipped is True


def test_no_secondary_when_required_fails() -> None:
    """No sibling + require_cross_simulator=True fails reason=secondary_unavailable_and_required."""
    required_cfg = _CFG.model_copy(update={"require_cross_simulator": True})
    result = check_cross_simulator(
        runner=StubCrossRunner(available=False),
        primary_simulator_id="fieldline-biotsavart",
        observable="rotational_transform",
        primary_value=1.0,
        equivalence_map_version="map-v1",
        config=required_cfg,
    )
    assert result.outcome.passed is False
    assert result.outcome.details["reason"] == "secondary_unavailable_and_required"
