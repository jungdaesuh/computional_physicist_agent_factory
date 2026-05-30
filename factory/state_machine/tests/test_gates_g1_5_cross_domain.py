# test_gates_g1_5_cross_domain.py — G1.5 cross-domain scope enforcement (SPEC §11 Phase C)
#
# Self-contained (owns ONLY this file; does not import the concurrently-edited
# test_live_dispatchers.py). Exercises the REAL _run_g1_5 dispatcher via
# build_live_dispatchers with a fake Selector, asserting observable GateOutcomes:
#
#   - a cross-domain hypothesis (source_domain != target_domain) with BOTH domains in
#     the cycle's DomainScope reaches the selector and PASSes;
#   - the SAME hypothesis with the source domain OUT of scope is PARKED *before* the
#     selector runs (proven by a selector that WOULD return "ok"), routed to the
#     existing terminate_parked_for_scope_expansion terminal (GateOutcome.PARKED);
#   - a same-domain hypothesis (source_domain None) is never touched by the cross-domain
#     guard and PASSes;
# plus selector-level unit coverage of the domain_scope_allows_domain SSOT.
#
# The G1.5 `parked` route -> terminate_parked_for_scope_expansion is fixed in
# config/state_machine/gate_routes.yaml, so a PARKED outcome here lands on that EXISTING
# terminal with no new terminal/event introduced.

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from factory.artifacts import (
    ArtifactHash,
    Budget,
    CycleId,
    DomainScope,
    HypothesisId,
    HypothesisSpec,
    _ArtifactBase,
    write_artifact_atomic,
)
from factory.budget import BudgetTracker
from factory.council import Council
from factory.ledger import Ledger
from factory.selector import SelectionResult, Selector
from factory.selector.api import domain_scope_allows_domain
from factory.state_machine.gates import (
    CouncilFactory,
    LiveGateDeps,
    SelectorFactory,
    build_live_dispatchers,
)
from factory.state_machine.types import (
    Gate,
    GateConfig,
    GateContext,
    GateOutcome,
)

_ZERO = "0" * 64


# ==========================================================================
# Fakes (no network): a Council and a Selector returning canned results
# ==========================================================================


class _FakeCouncil:
    """A Council stand-in (unused by G1.5, required only to satisfy LiveGateDeps)."""

    def deliberate(self, *args: object, **kwargs: object) -> object:  # pragma: no cover
        del args, kwargs
        raise AssertionError("G1.5 must not deliberate")


def _council_factory() -> CouncilFactory:
    def _factory(_session_dir: Path) -> Council:
        return cast(Council, _FakeCouncil())

    return _factory


class _FakeSelector:
    """Returns a pre-built SelectionResult regardless of scope.

    Used to PROVE the cross-domain guard short-circuits BEFORE selection: even when this
    selector would return failure_mode="ok" (a simulator covers the metric), an
    out-of-scope cross-domain hypothesis must still PARK.
    """

    def __init__(self, result: SelectionResult) -> None:
        self._result = result

    def select(
        self,
        hypothesis_spec: HypothesisSpec,
        budget_dollar_cap: float | None = None,
        domain_scope: DomainScope | None = None,
    ) -> SelectionResult:
        del hypothesis_spec, budget_dollar_cap, domain_scope
        return self._result


def _selector_factory(result: SelectionResult) -> SelectorFactory:
    fake = _FakeSelector(result)

    def _factory() -> Selector:
        return cast(Selector, fake)

    return _factory


def _ok_selection() -> SelectionResult:
    return SelectionResult(
        hypothesis_id="hyp-x",
        catalog_version_hash="cv",
        weights_hash="wh",
        candidates=(),
        cross_simulator_available=False,
        ambiguous=False,
        failure_mode="ok",
        trace_path=Path("trace.json"),
    )


def _deps() -> LiveGateDeps:
    return LiveGateDeps(
        council_factory=_council_factory(),
        selector_factory=_selector_factory(_ok_selection()),
        budget_tracker=BudgetTracker(mock_mode=True),
        cost_cap_usd=None,
        genver_client=None,
        genver_mock_mode=True,
    )


# ==========================================================================
# Artifact + context builders
# ==========================================================================


def _finalize[T: _ArtifactBase](artifact: T) -> T:
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _spec(
    *, source_domain: str | None, target_domain: str | None
) -> HypothesisSpec:
    return _finalize(
        HypothesisSpec(
            artifact_type="HypothesisSpec",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO,
            parent_hashes=(),
            hypothesis_id=HypothesisId("hyp-cd"),
            parent_gap_hash=ArtifactHash(_ZERO),
            if_then="If the MD scheme transfers to plasma then iota improves.",
            measurable_metric="iota",
            expected_effect_size=1.0,
            expected_effect_unit="percent",
            confidence_interval=(0.5, 1.5),
            kill_criteria=("iota regresses below baseline",),
            pre_registered_metric="iota",
            source_domain=source_domain,
            target_domain=target_domain,
        )
    )


def _domain_scope(allowed_domains: tuple[str, ...]) -> DomainScope:
    return _finalize(
        DomainScope(
            artifact_type="DomainScope",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO,
            parent_hashes=(),
            allowed_domains=allowed_domains,
            allowed_simulator_ids=(),
            expansion_criteria=(),
        )
    )


def _budget() -> Budget:
    return _finalize(
        Budget(
            artifact_type="Budget",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO,
            parent_hashes=(),
            hypothesis_id=HypothesisId("hyp-cd"),
            dollar_cap=100.0,
            wall_clock_cap_seconds=3600.0,
            token_cap=1_000_000,
            iteration_cap=10,
        )
    )


def _context(
    run_dir: Path, ledger: Ledger, scope: DomainScope, spec_hash: ArtifactHash
) -> GateContext:
    config = GateConfig(
        gate_id=Gate.G1_5_SIMULABILITY.value,
        timeout_seconds=0,
        implementing_module="factory.test",
        required_artifacts=(),
        output_artifact=None,
        extra={"council_id": "C1"},
    )
    return GateContext(
        gate=Gate.G1_5_SIMULABILITY,
        cycle_id=CycleId("cycle-cd"),
        inputs={"HypothesisSpec": spec_hash},
        metadata={},
        config=config,
        run_dir=run_dir,
        ledger=ledger,
        domain_scope=scope,
        budget=_budget(),
        mock_mode=True,
    )


def _write(run_dir: Path, artifact: _ArtifactBase) -> ArtifactHash:
    return ArtifactHash(write_artifact_atomic(run_dir / "artifacts", artifact))


def _run_g1_5(run_dir: Path, scope: DomainScope, spec: HypothesisSpec) -> object:
    ledger = Ledger(cycle_id=None, mock_mode=True)
    spec_hash = _write(run_dir, spec)
    ctx = _context(run_dir, ledger, scope, spec_hash)
    return build_live_dispatchers(_deps())[Gate.G1_5_SIMULABILITY](ctx)


# ==========================================================================
# G1.5 cross-domain enforcement
# ==========================================================================


def test_cross_domain_both_in_scope_passes(tmp_path: Path) -> None:
    """source != target, BOTH domains in DomainScope -> reaches the selector -> PASS."""
    scope = _domain_scope(("molecular_dynamics", "plasma"))
    spec = _spec(source_domain="molecular_dynamics", target_domain="plasma")

    result = _run_g1_5(tmp_path, scope, spec)

    assert result.outcome is GateOutcome.PASS  # type: ignore[attr-defined]


def test_cross_domain_source_out_of_scope_parks(tmp_path: Path) -> None:
    """source domain OUT of scope -> PARKED for scope expansion, even though the selector
    WOULD find a simulator (the guard short-circuits before selection)."""
    scope = _domain_scope(("plasma",))  # target in scope, source (MD) is NOT
    spec = _spec(source_domain="molecular_dynamics", target_domain="plasma")

    result = _run_g1_5(tmp_path, scope, spec)

    assert result.outcome is GateOutcome.PARKED  # type: ignore[attr-defined]
    notes = result.notes  # type: ignore[attr-defined]
    assert "cross-domain" in notes
    assert "out of DomainScope" in notes
    assert "molecular_dynamics" in notes


def test_cross_domain_target_out_of_scope_parks(tmp_path: Path) -> None:
    """target domain OUT of scope (source in scope) -> PARKED for scope expansion."""
    scope = _domain_scope(("molecular_dynamics",))  # source in scope, target (plasma) is NOT
    spec = _spec(source_domain="molecular_dynamics", target_domain="plasma")

    result = _run_g1_5(tmp_path, scope, spec)

    assert result.outcome is GateOutcome.PARKED  # type: ignore[attr-defined]
    assert "plasma" in result.notes  # type: ignore[attr-defined]


def test_same_domain_hypothesis_bypasses_cross_domain_guard(tmp_path: Path) -> None:
    """source_domain None (a same-domain hypothesis) is NOT gated by the cross-domain
    check: it reaches the selector and PASSes (target may be anything in/out of scope)."""
    scope = _domain_scope(("plasma",))
    spec = _spec(source_domain=None, target_domain="plasma")

    result = _run_g1_5(tmp_path, scope, spec)

    assert result.outcome is GateOutcome.PASS  # type: ignore[attr-defined]


def test_source_equals_target_is_not_cross_domain(tmp_path: Path) -> None:
    """source == target is the degenerate (same-domain) case: not gated -> PASS.

    Guards against a false-positive park when G1 stamps target_domain and a parent gap's
    source_domain happen to coincide."""
    scope = _domain_scope(("plasma",))
    spec = _spec(source_domain="plasma", target_domain="plasma")

    result = _run_g1_5(tmp_path, scope, spec)

    assert result.outcome is GateOutcome.PASS  # type: ignore[attr-defined]


# ==========================================================================
# Selector SSOT: domain_scope_allows_domain
# ==========================================================================


def test_domain_scope_allows_domain_matches_and_rejects() -> None:
    """The single-domain membership SSOT admits an in-scope domain and rejects an
    out-of-scope one, reusing the canonical label matcher."""
    scope = _domain_scope(("plasma", "mhd_equilibrium"))
    assert domain_scope_allows_domain(scope, "plasma") is True
    # Family-style / separator-insensitive match via domain_label_matches.
    assert domain_scope_allows_domain(scope, "mhd-equilibrium") is True
    assert domain_scope_allows_domain(scope, "molecular_dynamics") is False


def test_domain_scope_allows_domain_empty_scope_admits_any() -> None:
    """An empty allowed_domains is unrestricted-by-domain (mirrors allows_entry)."""
    scope = _domain_scope(())
    assert domain_scope_allows_domain(scope, "molecular_dynamics") is True
