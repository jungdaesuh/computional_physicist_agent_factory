# test_live_dispatchers.py — Unit tests for the LIVE gate dispatch adapters (W2-B).
#
# These tests own ONLY this file (W2-D owns the rest of factory/state_machine/tests).
# They exercise factory.state_machine.gates in isolation with MOCKED collaborators —
# a fake Council, a fake Selector, an in-memory Ledger, the deterministic genver mock
# path, and the built-in fixture adapter — so NO live network/LLM call ever happens.
#
# What is asserted (the W2-B contract surface):
#   - the SSOT outcome-mapping tables (council/selector/surrogate/portfolio/genver);
#   - per-gate wiring: G0 relevance, G1 mints the fingerprinted HypothesisSpec,
#     G1.5 simulability, G2 qualified->qualified_track, G2.5 genver harness build,
#     G3 OOD escalation sets skip_surrogate, G4 RISK-7 fixture->inconclusive,
#     G5 C4-gated RunReport, G6 RISK-8 no-auto-pass;
#   - build_live_dispatchers returns a dispatcher for every Gate.
#
# Tests assert observable state (the returned GateOutcome, the persisted artifact's
# type/fields, the metadata flags) rather than mock call counts (DAMP, SOFTWARE_DESIGN).

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

import pytest

from factory.artifacts import (
    ArtifactHash,
    Budget,
    ControlDefinition,
    CouncilId,
    CouncilVerdict,
    CycleId,
    DomainScope,
    ExperimentSpec,
    FactoryControlEvent,
    FidelityTier,
    GapCandidate,
    GapType,
    HypothesisId,
    HypothesisSpec,
    RunReport,
    SimulatorId,
    ValidationResult,
    _ArtifactBase,
    load_artifact_verified,
    write_artifact_atomic,
)
from factory.budget import BudgetTracker
from factory.council import Council
from factory.genver import GenVerOutcome
from factory.ledger import Ledger
from factory.selector import SelectionResult, Selector
from factory.selector.api import Candidate, CostEstimate
from factory.state_machine.gates import (
    CouncilFactory,
    LiteratureRunner,
    LiveGateDeps,
    SelectorFactory,
    _enforce_fixture_safety,
    build_live_dispatchers,
    council_decision_to_outcome,
    genver_outcome_to_gate,
    portfolio_to_outcome,
    surrogate_to_outcome,
)
from factory.state_machine.literature import (
    LiteratureDiscoveryRequest,
    LiteratureDiscoveryResult,
)
from factory.state_machine.types import (
    Gate,
    GateConfig,
    GateContext,
    GateMetadataValue,
    GateOutcome,
    gap_hypothesis_fingerprint,
)

# Literal aliases mirroring the artifact field types, so test helpers stay literal-
# typed (mypy --strict rejects a bare str for these Literal fields).
_Decision = Literal["approve", "reject", "qualified", "no_consensus"]
_Verdict = Literal["pass", "fail", "inconclusive"]
_FailureMode = Literal[
    "ok", "no_suitable_simulator", "cross_simulator_map_empty", "all_over_budget"
]
_EventType = Literal["pause", "resume", "approve", "reject", "abort"]

_ZERO = "0" * 64


# ==========================================================================
# Test fakes (no network) — a Council and a Selector that return canned verdicts
# ==========================================================================


class _FakeCouncil:
    """A Council stand-in whose deliberate() returns a pre-scripted decision.

    Records the contexts it was called with so a test can confirm the budget
    keying (hypothesis_id present), but assertions are on observable outcomes.
    """

    def __init__(self, decisions: Sequence[_Decision]) -> None:
        self._decisions = list(decisions)
        self._calls = 0
        self.contexts: list[Mapping[str, object]] = []

    def deliberate(
        self,
        council_id: CouncilId,
        question: str,
        context: Mapping[str, object],
        parent_hashes: Sequence[ArtifactHash] = (),
        *,
        budget_tracker: object = None,
        cost_cap_usd: float | None = None,
    ) -> CouncilVerdict:
        del question, parent_hashes, budget_tracker, cost_cap_usd
        self.contexts.append(dict(context))
        decision = self._decisions[min(self._calls, len(self._decisions) - 1)]
        self._calls += 1
        return _verdict(council_id, decision)


def _council_factory(*decisions: _Decision) -> CouncilFactory:
    """A council_factory closure returning one shared _FakeCouncil for the cycle."""
    fake = _FakeCouncil(decisions)

    def _factory(_session_dir: Path) -> Council:
        # The fake duck-types Council.deliberate; it is the seam the adapters call.
        return cast(Council, fake)

    return _factory


class _FakeSelector:
    """A Selector stand-in whose select() returns a pre-built SelectionResult."""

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
        # The fake duck-types Selector.select; it is the seam the adapters call.
        return cast(Selector, fake)

    return _factory


def _deps(
    *,
    council_factory: CouncilFactory | None = None,
    selector_factory: SelectorFactory | None = None,
    literature_runner: LiteratureRunner | None = None,
    genver_mock_mode: bool = True,
) -> LiveGateDeps:
    """Build LiveGateDeps with mocked collaborators (genver runs in mock mode).

    Defaults supply harmless factories so a test only overrides what it exercises.
    The BudgetTracker is mock_mode (no config/state files touched).
    """
    return LiveGateDeps(
        council_factory=(
            council_factory if council_factory is not None else _council_factory("approve")
        ),
        selector_factory=(
            selector_factory
            if selector_factory is not None
            else _selector_factory(_selection("ok"))
        ),
        budget_tracker=BudgetTracker(mock_mode=True),
        cost_cap_usd=None,
        genver_client=None,
        genver_mock_mode=genver_mock_mode,
        literature_runner=(
            literature_runner
            if literature_runner is not None
            else _literature_runner(("structural_hole",))
        ),
    )


# ==========================================================================
# Artifact + context builders
# ==========================================================================


def _finalize[T: _ArtifactBase](artifact: T) -> T:
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _gap() -> GapCandidate:
    return _finalize(
        GapCandidate(
            artifact_type="GapCandidate",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO,
            parent_hashes=(),
            gap_type=GapType.STRUCTURAL_HOLE,
            rationale="A structural hole between two regimes.",
            source_papers=("W-1",),
            confidence=0.7,
            seed_query="stellarator transport",
        )
    )


def _hypothesis_spec(hypothesis_id: HypothesisId, *, qualified: bool = False) -> HypothesisSpec:
    return _finalize(
        HypothesisSpec(
            artifact_type="HypothesisSpec",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO,
            parent_hashes=(),
            hypothesis_id=hypothesis_id,
            parent_gap_hash=ArtifactHash(_ZERO),
            if_then="If X then Y improves.",
            measurable_metric="iota",
            expected_effect_size=1.0,
            expected_effect_unit="percent",
            confidence_interval=(0.5, 1.5),
            kill_criteria=("aspect_ratio > 10.0",),
            pre_registered_metric="iota",
            qualified_track=qualified,
        )
    )


def _experiment_spec(hypothesis_id: HypothesisId, simulator_id: str = "sim_a") -> ExperimentSpec:
    return _finalize(
        ExperimentSpec(
            artifact_type="ExperimentSpec",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO,
            parent_hashes=(),
            hypothesis_id=hypothesis_id,
            simulator_id=SimulatorId(simulator_id),
            control_definition=ControlDefinition(
                baseline_simulator_id=SimulatorId(simulator_id),
                baseline_config={"metric_value": 1.0, "solver_residual_norm": 1e-9, "scale": 1.0},
            ),
            fidelity_ladder=(
                FidelityTier(
                    name="dry_run",
                    kind="dry_run",
                    cost_estimate_usd=0.0,
                    expected_runtime_seconds=1.0,
                    kill_threshold=None,
                ),
                FidelityTier(
                    name="oracle",
                    kind="oracle",
                    cost_estimate_usd=0.0,
                    expected_runtime_seconds=5.0,
                    kill_threshold=None,
                ),
            ),
            seed_set=(12345,),
            success_metric="iota",
            kill_criteria=("aspect_ratio > 10.0",),
        )
    )


def _validation_result(hypothesis_id: HypothesisId, verdict: _Verdict) -> ValidationResult:
    return _finalize(
        ValidationResult(
            artifact_type="ValidationResult",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO,
            parent_hashes=(),
            hypothesis_id=hypothesis_id,
            experiment_spec_hash=ArtifactHash(_ZERO),
            per_check_outcomes=(),
            residuals={},
            tolerances={},
            cross_simulator_comparison=None,
            reweighted_for_missing_cross_sim=True,
            overall_verdict=verdict,
            input_hashes_used=(ArtifactHash(_ZERO),),
        )
    )


def _run_report(hypothesis_id: HypothesisId) -> RunReport:
    return _finalize(
        RunReport(
            artifact_type="RunReport",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO,
            parent_hashes=(),
            hypothesis_id=hypothesis_id,
            title="t",
            abstract="a",
            latex_source="l",
            figure_paths=(),
            bibtex="",
            embedded_council_verdict_hashes=(),
            g6_approved=False,
            g6_approver=None,
            g6_approved_at=None,
        )
    )


def _verdict(council_id: CouncilId, decision: _Decision) -> CouncilVerdict:
    return _finalize(
        CouncilVerdict(
            artifact_type="CouncilVerdict",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO,
            parent_hashes=(),
            council_id=council_id,
            question="q",
            model_lineup=(),
            persona_assignment={},
            chairman_model="m",
            majority_view="mv",
            preserved_dissents=(),
            chairman_decision=decision,
            total_cost_usd=0.5,
            wall_clock_seconds=1.0,
            session_id="sess-1",
        )
    )


def _candidate(simulator_id: str, *, over_budget: bool = False) -> Candidate:
    return Candidate(
        simulator_id=simulator_id,
        score=0.9,
        capability_match=1.0,
        license_ok=True,
        cost=CostEstimate(
            expected_runtime_seconds=1.0,
            expected_cost_usd=1.0,
            source="manifest",
            confidence="high",
        ),
        cross_simulator_partners=(),
        maintenance_freshness=1.0,
        over_budget=over_budget,
        flags=(),
        rationale_lines=(),
    )


def _selection(
    failure_mode: _FailureMode, *, candidates: tuple[Candidate, ...] = (), tmp: Path | None = None
) -> SelectionResult:
    return SelectionResult(
        hypothesis_id="hyp-x",
        catalog_version_hash="cv",
        weights_hash="wh",
        candidates=candidates,
        cross_simulator_available=False,
        ambiguous=False,
        failure_mode=failure_mode,
        trace_path=tmp / "trace.json" if tmp is not None else Path("trace.json"),
    )


def _literature_runner(gap_types: tuple[str, ...]) -> LiteratureRunner:
    def _run(_request: LiteratureDiscoveryRequest) -> LiteratureDiscoveryResult:
        return LiteratureDiscoveryResult(
            source_work_ids=("W-1",),
            promoted_work_ids=("W-1",),
            gap_types=gap_types,
            graph_summary={},
        )

    return _run


def _context(
    gate: Gate,
    run_dir: Path,
    ledger: Ledger,
    *,
    inputs: dict[str, ArtifactHash],
    metadata: dict[str, GateMetadataValue] | None = None,
    cycle_id: str = "cycle-test",
) -> GateContext:
    """Build a GateContext for one gate, with a minimal valid GateConfig."""
    config = GateConfig(
        gate_id=gate.value,
        timeout_seconds=0,
        implementing_module="factory.test",
        required_artifacts=(),
        output_artifact=None,
        extra={"council_id": "C1"},
    )
    return GateContext(
        gate=gate,
        cycle_id=CycleId(cycle_id),
        inputs=inputs,
        metadata=metadata or {},
        config=config,
        run_dir=run_dir,
        ledger=ledger,
        domain_scope=_domain_scope(),
        budget=_budget(),
        mock_mode=True,
    )


def _domain_scope() -> DomainScope:
    return _finalize(
        DomainScope(
            artifact_type="DomainScope",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO,
            parent_hashes=(),
            allowed_domains=("d",),
            allowed_simulator_ids=(SimulatorId("sim_a"),),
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
            hypothesis_id=HypothesisId("hyp-x"),
            dollar_cap=100.0,
            wall_clock_cap_seconds=3600.0,
            token_cap=1_000_000,
            iteration_cap=10,
        )
    )


def _write(run_dir: Path, artifact: _ArtifactBase) -> ArtifactHash:
    """Persist an input artifact into the cycle's artifacts/ dir (as the loop does)."""
    return ArtifactHash(write_artifact_atomic(run_dir / "artifacts", artifact))


def _ledger() -> Ledger:
    return Ledger(cycle_id=None, mock_mode=True)


def _load[T: _ArtifactBase](run_dir: Path, digest: ArtifactHash, expected: type[T]) -> T:
    return load_artifact_verified(run_dir / "artifacts" / f"{digest}.json", expected)


# ==========================================================================
# SSOT outcome-mapping tables
# ==========================================================================


def test_council_decision_mapping_is_exact() -> None:
    """approve->PASS, qualified->QUALIFIED, reject->FAIL, no_consensus->FAIL."""
    assert council_decision_to_outcome("approve") is GateOutcome.PASS
    assert council_decision_to_outcome("qualified") is GateOutcome.QUALIFIED
    assert council_decision_to_outcome("reject") is GateOutcome.FAIL
    assert council_decision_to_outcome("no_consensus") is GateOutcome.FAIL


def test_surrogate_mapping_is_exact() -> None:
    """pass->PASS, escalate->OOD_ESCALATION, fail->FAIL."""
    assert surrogate_to_outcome("pass") is GateOutcome.PASS
    assert surrogate_to_outcome("escalate") is GateOutcome.OOD_ESCALATION
    assert surrogate_to_outcome("fail") is GateOutcome.FAIL


def test_portfolio_mapping_is_exact() -> None:
    """pass->PASS, fail->FAIL, inconclusive->INCONCLUSIVE."""
    assert portfolio_to_outcome("pass") is GateOutcome.PASS
    assert portfolio_to_outcome("fail") is GateOutcome.FAIL
    assert portfolio_to_outcome("inconclusive") is GateOutcome.INCONCLUSIVE


def test_genver_outcome_mapping_is_total_and_correct() -> None:
    """Every GenVerOutcome maps; promoted->PASS, stage_failed->FAIL, the rest per W2-G."""
    expected = {
        GenVerOutcome.PROMOTED: GateOutcome.PASS,
        GenVerOutcome.PROMOTED_NO_CANDIDATES: GateOutcome.INCONCLUSIVE,
        GenVerOutcome.STOPPED_BY_AGENT: GateOutcome.PARKED,
        GenVerOutcome.COST_CAPPED: GateOutcome.INTRACTABLE,
        GenVerOutcome.INTRACTABLE_MAX_TURNS: GateOutcome.INTRACTABLE,
        GenVerOutcome.INTRACTABLE_TOOL_REJECTED: GateOutcome.INTRACTABLE,
        GenVerOutcome.INTRACTABLE_STAGE_FAILED: GateOutcome.FAIL,
        GenVerOutcome.INTRACTABLE_SANDBOX_FAILED: GateOutcome.INTRACTABLE,
    }
    # Total: every enum value is covered (a new value without a row fails here).
    assert {o: genver_outcome_to_gate(o) for o in GenVerOutcome} == expected


# ==========================================================================
# build_live_dispatchers coverage
# ==========================================================================


def test_build_live_dispatchers_covers_every_gate() -> None:
    """A dispatcher exists for each of the nine gates (TERMINATE excluded)."""
    dispatchers = build_live_dispatchers(_deps())
    orchestrated = {gate for gate in Gate if gate is not Gate.TERMINATE}
    assert set(dispatchers.keys()) == orchestrated
    assert len(dispatchers) == 9


# ==========================================================================
# G0 — literature relevance
# ==========================================================================


def test_g0_passes_when_gaps_are_found(tmp_path: Path) -> None:
    """A non-empty mining result -> PASS (no artifact emitted; G0 is a check)."""
    ledger = _ledger()
    gap = _gap()
    gap_hash = _write(tmp_path, gap)
    ctx = _context(Gate.G0_DOMAIN, tmp_path, ledger, inputs={"GapCandidate": gap_hash})
    dispatcher = build_live_dispatchers(
        _deps(literature_runner=_literature_runner(("structural_hole", "contradiction")))
    )[Gate.G0_DOMAIN]

    result = dispatcher(ctx)

    assert result.outcome is GateOutcome.PASS
    assert result.output_artifact_hash is None


def test_g0_fails_when_no_gaps_found(tmp_path: Path) -> None:
    """An empty mining result -> FAIL (routes to parked_for_scope_expansion)."""
    ledger = _ledger()
    gap_hash = _write(tmp_path, _gap())
    ctx = _context(Gate.G0_DOMAIN, tmp_path, ledger, inputs={"GapCandidate": gap_hash})
    dispatcher = build_live_dispatchers(
        _deps(literature_runner=_literature_runner(()))
    )[Gate.G0_DOMAIN]

    result = dispatcher(ctx)

    assert result.outcome is GateOutcome.FAIL


# ==========================================================================
# G1 — falsifiability: mint fingerprinted HypothesisSpec + council
# ==========================================================================


def test_g1_passes_and_mints_fingerprinted_hypothesis_spec(tmp_path: Path) -> None:
    """approve -> PASS emitting a HypothesisSpec whose id is the gap fingerprint."""
    ledger = _ledger()
    gap = _gap()
    gap_hash = _write(tmp_path, gap)
    ctx = _context(Gate.G1_FALSIFIABILITY, tmp_path, ledger, inputs={"GapCandidate": gap_hash})
    dispatcher = build_live_dispatchers(_deps(council_factory=_council_factory("approve")))[
        Gate.G1_FALSIFIABILITY
    ]

    result = dispatcher(ctx)

    assert result.outcome is GateOutcome.PASS
    assert result.output_artifact_hash is not None
    spec = _load(tmp_path, result.output_artifact_hash, HypothesisSpec)
    # SSOT: the minted id MUST equal gap_hypothesis_fingerprint(gap) so a prior
    # ledger entry is found on G0 re-entry (cross-module contract #4).
    assert spec.hypothesis_id == gap_hypothesis_fingerprint(gap)


def test_g1_fails_on_council_reject(tmp_path: Path) -> None:
    """reject -> FAIL and emits no HypothesisSpec (the candidate is discarded)."""
    ledger = _ledger()
    gap_hash = _write(tmp_path, _gap())
    ctx = _context(Gate.G1_FALSIFIABILITY, tmp_path, ledger, inputs={"GapCandidate": gap_hash})
    dispatcher = build_live_dispatchers(_deps(council_factory=_council_factory("reject")))[
        Gate.G1_FALSIFIABILITY
    ]

    result = dispatcher(ctx)

    assert result.outcome is GateOutcome.FAIL
    assert result.output_artifact_hash is None


def test_g1_threads_hypothesis_id_into_council_context(tmp_path: Path) -> None:
    """Budget keying: the council context carries the hypothesis_id (W1-C #2)."""
    ledger = _ledger()
    gap = _gap()
    gap_hash = _write(tmp_path, _gap())
    factory = _council_factory("approve")
    deps = _deps(council_factory=factory)
    ctx = _context(Gate.G1_FALSIFIABILITY, tmp_path, ledger, inputs={"GapCandidate": gap_hash})

    build_live_dispatchers(deps)[Gate.G1_FALSIFIABILITY](ctx)

    fake = cast(_FakeCouncil, factory(tmp_path))  # the same shared fake
    assert fake.contexts[0]["hypothesis_id"] == str(gap_hypothesis_fingerprint(gap))


# ==========================================================================
# G1.5 — simulability
# ==========================================================================


def test_g1_5_passes_when_a_simulator_exists(tmp_path: Path) -> None:
    """failure_mode ok -> PASS (a simulator family covers the metric)."""
    ledger = _ledger()
    spec = _hypothesis_spec(HypothesisId("hyp-a"))
    spec_hash = _write(tmp_path, spec)
    ctx = _context(
        Gate.G1_5_SIMULABILITY, tmp_path, ledger, inputs={"HypothesisSpec": spec_hash}
    )
    deps = _deps(selector_factory=_selector_factory(_selection("ok", tmp=tmp_path)))

    result = build_live_dispatchers(deps)[Gate.G1_5_SIMULABILITY](ctx)

    assert result.outcome is GateOutcome.PASS
    assert result.output_artifact_hash is None


def test_g1_5_fails_when_no_suitable_simulator(tmp_path: Path) -> None:
    """failure_mode no_suitable_simulator -> FAIL (parked_for_lack_of_tooling)."""
    ledger = _ledger()
    spec_hash = _write(tmp_path, _hypothesis_spec(HypothesisId("hyp-a")))
    ctx = _context(
        Gate.G1_5_SIMULABILITY, tmp_path, ledger, inputs={"HypothesisSpec": spec_hash}
    )
    deps = _deps(
        selector_factory=_selector_factory(_selection("no_suitable_simulator", tmp=tmp_path))
    )

    result = build_live_dispatchers(deps)[Gate.G1_5_SIMULABILITY](ctx)

    assert result.outcome is GateOutcome.FAIL


# ==========================================================================
# G2 — worthiness: qualified sets qualified_track on metadata + the artifact
# ==========================================================================


def test_g2_qualified_sets_qualified_track_metadata_and_artifact(tmp_path: Path) -> None:
    """qualified -> QUALIFIED, metadata[qualified_track]=True, re-stamped spec carries it."""
    ledger = _ledger()
    spec = _hypothesis_spec(HypothesisId("hyp-a"))
    spec_hash = _write(tmp_path, spec)
    ctx = _context(Gate.G2_WORTHINESS, tmp_path, ledger, inputs={"HypothesisSpec": spec_hash})
    deps = _deps(council_factory=_council_factory("qualified"))

    result = build_live_dispatchers(deps)[Gate.G2_WORTHINESS](ctx)

    assert result.outcome is GateOutcome.QUALIFIED
    assert result.metadata.get("qualified_track") is True
    assert result.output_artifact_hash is not None
    out_spec = _load(tmp_path, result.output_artifact_hash, HypothesisSpec)
    assert out_spec.qualified_track is True


def test_g2_approve_passes_without_qualified_track(tmp_path: Path) -> None:
    """approve -> PASS, qualified_track not set."""
    ledger = _ledger()
    spec_hash = _write(tmp_path, _hypothesis_spec(HypothesisId("hyp-a")))
    ctx = _context(Gate.G2_WORTHINESS, tmp_path, ledger, inputs={"HypothesisSpec": spec_hash})
    deps = _deps(council_factory=_council_factory("approve"))

    result = build_live_dispatchers(deps)[Gate.G2_WORTHINESS](ctx)

    assert result.outcome is GateOutcome.PASS
    assert "qualified_track" not in result.metadata


def test_g2_reject_fails(tmp_path: Path) -> None:
    """reject -> FAIL (discarded), no spec emitted."""
    ledger = _ledger()
    spec_hash = _write(tmp_path, _hypothesis_spec(HypothesisId("hyp-a")))
    ctx = _context(Gate.G2_WORTHINESS, tmp_path, ledger, inputs={"HypothesisSpec": spec_hash})
    deps = _deps(council_factory=_council_factory("reject"))

    result = build_live_dispatchers(deps)[Gate.G2_WORTHINESS](ctx)

    assert result.outcome is GateOutcome.FAIL
    assert result.output_artifact_hash is None


# ==========================================================================
# G2.5 — tractability: selector budget + genver harness build
# ==========================================================================


def test_g2_5_passes_with_selector_candidate_and_genver_harness(tmp_path: Path) -> None:
    """ok selection + genver PROMOTED (mock) -> PASS emitting an ExperimentSpec."""
    ledger = _ledger()
    spec = _hypothesis_spec(HypothesisId("hyp-a"))
    spec_hash = _write(tmp_path, spec)
    ctx = _context(
        Gate.G2_5_TRACTABILITY, tmp_path, ledger, inputs={"HypothesisSpec": spec_hash}
    )
    selection = _selection("ok", candidates=(_candidate("sim_a"),), tmp=tmp_path)
    deps = _deps(selector_factory=_selector_factory(selection), genver_mock_mode=True)

    result = build_live_dispatchers(deps)[Gate.G2_5_TRACTABILITY](ctx)

    assert result.outcome is GateOutcome.PASS
    assert result.output_artifact_hash is not None
    experiment = _load(tmp_path, result.output_artifact_hash, ExperimentSpec)
    assert str(experiment.simulator_id) == "sim_a"
    # genver wrote its harness under sandbox/000/.
    assert (tmp_path / "sandbox" / "000" / "harness.py").exists()


def test_g2_5_fails_when_all_over_budget(tmp_path: Path) -> None:
    """failure_mode all_over_budget -> FAIL (terminate_intractable), no genver run."""
    ledger = _ledger()
    spec_hash = _write(tmp_path, _hypothesis_spec(HypothesisId("hyp-a")))
    ctx = _context(
        Gate.G2_5_TRACTABILITY, tmp_path, ledger, inputs={"HypothesisSpec": spec_hash}
    )
    deps = _deps(selector_factory=_selector_factory(_selection("all_over_budget", tmp=tmp_path)))

    result = build_live_dispatchers(deps)[Gate.G2_5_TRACTABILITY](ctx)

    assert result.outcome is GateOutcome.FAIL
    assert not (tmp_path / "sandbox").exists()  # genver never ran


# ==========================================================================
# G3 — surrogate: cold-start escalation sets skip_surrogate
# ==========================================================================


def test_g3_cold_start_escalates_and_sets_skip_surrogate(tmp_path: Path) -> None:
    """No ledger training rows -> cold-start escalate -> OOD_ESCALATION + skip_surrogate."""
    ledger = _ledger()  # empty in-memory ledger: zero training rows
    experiment = _experiment_spec(HypothesisId("hyp-a"))
    spec_hash = _write(tmp_path, experiment)
    ctx = _context(Gate.G3_SURROGATE, tmp_path, ledger, inputs={"ExperimentSpec": spec_hash})

    result = build_live_dispatchers(_deps())[Gate.G3_SURROGATE](ctx)

    assert result.outcome is GateOutcome.OOD_ESCALATION
    assert result.metadata.get("skip_surrogate") is True
    assert result.output_artifact_hash is not None  # a SurrogateProbeResult was emitted


# ==========================================================================
# G4 — validation: RISK-7 fixture adapter is forced to inconclusive
# ==========================================================================


def test_g4_fixture_adapter_forced_inconclusive_never_pass(tmp_path: Path) -> None:
    """RISK-7: the built-in echo fixture (sim_a) must yield INCONCLUSIVE, never PASS."""
    ledger = _ledger()
    experiment = _experiment_spec(HypothesisId("hyp-a"), simulator_id="sim_a")
    spec_hash = _write(tmp_path, experiment)
    ctx = _context(Gate.G4_VALIDATION, tmp_path, ledger, inputs={"ExperimentSpec": spec_hash})

    result = build_live_dispatchers(_deps())[Gate.G4_VALIDATION](ctx)

    # sim_a is a ReferenceAdapter (echo fixture): a PASS would be meaningless, so the
    # verdict is forced to inconclusive even though the portfolio would grade pass.
    assert result.outcome is GateOutcome.INCONCLUSIVE
    assert result.output_artifact_hash is not None
    validation = _load(tmp_path, result.output_artifact_hash, ValidationResult)
    assert validation.overall_verdict == "inconclusive"


def test_enforce_fixture_safety_rewrites_pass_to_inconclusive() -> None:
    """RISK-7 unit: a fixture pass is rewritten to inconclusive (hash re-stamped)."""
    passing = _validation_result(HypothesisId("hyp-a"), "pass")
    forced = _enforce_fixture_safety(passing, simulator_is_fixture=True)
    assert forced.overall_verdict == "inconclusive"
    forced.verify_self()  # the re-stamped artifact is self-consistent


def test_enforce_fixture_safety_leaves_real_simulator_untouched() -> None:
    """A non-fixture pass is returned unchanged (same object identity)."""
    passing = _validation_result(HypothesisId("hyp-a"), "pass")
    assert _enforce_fixture_safety(passing, simulator_is_fixture=False) is passing


# ==========================================================================
# G5 — interpretation + peer review gated by C4
# ==========================================================================


def test_g5_passes_when_c4_approves_and_emits_run_report(tmp_path: Path) -> None:
    """C3 approve + C4 approve -> PASS emitting an unapproved RunReport draft."""
    ledger = _ledger()
    validation = _validation_result(HypothesisId("hyp-a"), "pass")
    val_hash = _write(tmp_path, validation)
    ctx = _context(
        Gate.G5_INTERPRETATION_AND_REVIEW, tmp_path, ledger, inputs={"ValidationResult": val_hash}
    )
    # Two deliberations: C3 interpretation then C4 peer review; both approve.
    deps = _deps(council_factory=_council_factory("approve", "approve"))

    result = build_live_dispatchers(deps)[Gate.G5_INTERPRETATION_AND_REVIEW](ctx)

    assert result.outcome is GateOutcome.PASS
    assert result.output_artifact_hash is not None
    report = _load(tmp_path, result.output_artifact_hash, RunReport)
    # The writer cannot self-grant G6 approval (that is G6's job).
    assert report.g6_approved is False


def test_g5_grounds_report_on_promoted_papers_when_available(tmp_path: Path) -> None:
    """When the cycle's PaperStore holds a promoted paper, the writer grounds the report.

    Proves the grounded path is real (not always falling back to the minimal draft):
    a complete entry.json (with DOI + citation-able fields) makes the writer emit a
    grounded BibTeX bibliography that the degraded path would not produce.
    """
    import json

    ledger = _ledger()
    run_dir = tmp_path / "cycle-g5"
    val_hash = _write(run_dir, _validation_result(HypothesisId("hyp-a"), "pass"))
    # Seed one promoted paper exactly as the spec-007 PaperStore writes it.
    paper_dir = run_dir / "papers" / "W_GROUND_1"
    paper_dir.mkdir(parents=True)
    (paper_dir / "entry.json").write_text(
        json.dumps(
            {
                "work_id": "W-GROUND-1",
                "title": "A Grounded Reference Paper",
                "abstract": "An archived local paper grounding the related-work section.",
                "authors": [{"name": "A. Researcher", "openalex_id": None, "orcid": None}],
                "publication_year": 2025,
                "doi": "10.1234/grounded",
                "bibtex": None,
            }
        ),
        encoding="utf-8",
    )
    ctx = _context(
        Gate.G5_INTERPRETATION_AND_REVIEW,
        run_dir,
        ledger,
        inputs={"ValidationResult": val_hash},
        cycle_id="cycle-g5",
    )
    deps = _deps(council_factory=_council_factory("approve", "approve"))

    result = build_live_dispatchers(deps)[Gate.G5_INTERPRETATION_AND_REVIEW](ctx)

    assert result.outcome is GateOutcome.PASS
    assert result.output_artifact_hash is not None
    report = _load(run_dir, result.output_artifact_hash, RunReport)
    # The grounded writer emitted a BibTeX entry keyed off the promoted paper's DOI;
    # the minimal-draft fallback would have left bibtex empty.
    assert "10.1234/grounded" in report.bibtex
    assert report.g6_approved is False


def test_g5_fails_when_c4_rejects(tmp_path: Path) -> None:
    """C3 approve but C4 reject -> FAIL (terminate_inconclusive), no report emitted."""
    ledger = _ledger()
    val_hash = _write(tmp_path, _validation_result(HypothesisId("hyp-a"), "pass"))
    ctx = _context(
        Gate.G5_INTERPRETATION_AND_REVIEW, tmp_path, ledger, inputs={"ValidationResult": val_hash}
    )
    deps = _deps(council_factory=_council_factory("approve", "reject"))

    result = build_live_dispatchers(deps)[Gate.G5_INTERPRETATION_AND_REVIEW](ctx)

    assert result.outcome is GateOutcome.FAIL
    assert result.output_artifact_hash is None


# ==========================================================================
# G6 — human approval: RISK-8 no auto-pass
# ==========================================================================


def _write_g6_event(runs_root: Path, cycle_id: str, event_type: _EventType) -> None:
    """Persist a G6 FactoryControlEvent as the operator's http layer would (RISK-8)."""
    events_dir = runs_root / "_control" / "events"
    events_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    event = FactoryControlEvent(
        artifact_type="FactoryControlEvent",
        created_at=now,
        provenance_hash=_ZERO,
        parent_hashes=(),
        event_type=event_type,
        target_id=cycle_id,
        reason=None,
        operator="alice",
        invoked_at=now,
    )
    event = event.model_copy(update={"provenance_hash": event.compute_hash()})
    (events_dir / f"{event_type}.json").write_text(
        event.model_dump_json(indent=2), encoding="utf-8"
    )


def test_g6_parks_when_no_decision_recorded(tmp_path: Path) -> None:
    """RISK-8: with no signed decision, G6 PARKS — it must NEVER auto-pass."""
    ledger = _ledger()
    run_dir = tmp_path / "cycle-g6"
    report_hash = _write(run_dir, _run_report(HypothesisId("hyp-a")))
    ctx = _context(
        Gate.G6_HUMAN_APPROVAL,
        run_dir,
        ledger,
        inputs={"RunReport": report_hash},
        cycle_id="cycle-g6",
    )

    result = build_live_dispatchers(_deps())[Gate.G6_HUMAN_APPROVAL](ctx)

    assert result.outcome is GateOutcome.PARKED


def test_g6_passes_on_signed_approval(tmp_path: Path) -> None:
    """A persisted approve event for this cycle -> PASS (published_external)."""
    ledger = _ledger()
    run_dir = tmp_path / "cycle-g6"
    report_hash = _write(run_dir, _run_report(HypothesisId("hyp-a")))
    _write_g6_event(tmp_path, "cycle-g6", "approve")
    ctx = _context(
        Gate.G6_HUMAN_APPROVAL,
        run_dir,
        ledger,
        inputs={"RunReport": report_hash},
        cycle_id="cycle-g6",
    )

    result = build_live_dispatchers(_deps())[Gate.G6_HUMAN_APPROVAL](ctx)

    assert result.outcome is GateOutcome.PASS


def test_g6_fails_on_signed_rejection(tmp_path: Path) -> None:
    """A persisted reject event for this cycle -> FAIL (published_internal_only)."""
    ledger = _ledger()
    run_dir = tmp_path / "cycle-g6"
    report_hash = _write(run_dir, _run_report(HypothesisId("hyp-a")))
    _write_g6_event(tmp_path, "cycle-g6", "reject")
    ctx = _context(
        Gate.G6_HUMAN_APPROVAL,
        run_dir,
        ledger,
        inputs={"RunReport": report_hash},
        cycle_id="cycle-g6",
    )

    result = build_live_dispatchers(_deps())[Gate.G6_HUMAN_APPROVAL](ctx)

    assert result.outcome is GateOutcome.FAIL


def test_g6_ignores_a_decision_for_a_different_cycle(tmp_path: Path) -> None:
    """A signed approval whose target_id is another cycle is NOT honored (PARKS)."""
    ledger = _ledger()
    run_dir = tmp_path / "cycle-g6"
    report_hash = _write(run_dir, _run_report(HypothesisId("hyp-a")))
    _write_g6_event(tmp_path, "some-other-cycle", "approve")
    ctx = _context(
        Gate.G6_HUMAN_APPROVAL,
        run_dir,
        ledger,
        inputs={"RunReport": report_hash},
        cycle_id="cycle-g6",
    )

    result = build_live_dispatchers(_deps())[Gate.G6_HUMAN_APPROVAL](ctx)

    assert result.outcome is GateOutcome.PARKED


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
