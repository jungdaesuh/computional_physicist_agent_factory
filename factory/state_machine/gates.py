# gates.py — The LIVE per-gate dispatch adapters (Wave 2, W2-B).
#
# This module is the ONE place (SSOT) where the orchestrator's generic dispatch
# seam (GateContext -> GateResult, defined in types.py / api.py by W2-A) is mapped
# onto the REAL implementing modules: literature + ledger (G0 dedup body), council
# (G1/G2/G5), selector (G1.5/G2.5), genver (G2.5/G4 harness), surrogate (G3),
# fidelity + adapter + validation (G4), and the operator's persisted G6 decision.
#
# Every spec-vs-reality signature mismatch (design §8 RISKS) is absorbed here, so
# the loop in api.py stays close to spec §5.1 and the implementing modules stay
# unaware of the state machine. The mapping from each module's native verdict to a
# GateOutcome lives in a single module-level table per concept (DRY); the wiring
# for each gate lives in exactly one adapter function.
#
# build_live_dispatchers(...) -> Mapping[Gate, GateDispatcher] is the public
# deliverable. The StateMachine NEVER imports this module: W2-E injects the result
# as StateMachine(..., dispatchers=build_live_dispatchers(...)) (the seam keeps the
# orchestrator free of the council/selector/genver import weight, and keeps this
# module — which legally imports genver/council/artifacts plus the unlayered
# surrogate/validation/fidelity/selector/catalog/ledger/literature/adapter — from
# ever pulling `operator`, which sits ABOVE state_machine in the layer contract).
#
# Collaborators that are NOT per-cycle (a Council factory, a Catalog, a
# BudgetTracker, the genver client) are closed over by the builder; everything
# per-cycle (ledger, budget, domain_scope, run_dir, inputs, metadata, gate config)
# arrives on the GateContext (W2-A contract §2.3). The collaborators are injected
# through LiveGateDeps so the whole surface is unit-testable with fakes and NEVER
# makes a live network call in tests.

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from factory.adapter import RunArtifacts
from factory.adapter import load as load_adapter
from factory.adapter.simulators.base import ReferenceAdapter
from factory.artifacts import (
    ArtifactHash,
    ControlDefinition,
    CouncilId,
    CouncilVerdict,
    ExperimentSpec,
    FactoryControlEvent,
    FidelityTier,
    GapCandidate,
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
from factory.fidelity import (
    FidelityDispatchResult,
    FidelityRunOutcome,
    FidelityTierResult,
    promote_tier_results,
    run_next_tier,
)
from factory.fidelity.scheduler import (
    FidelityDecisionAction,
    FidelityLadderScheduler,
    FidelityTierDecision,
)
from factory.genver import GenVerOutcome, GenVerPurpose, GenVerResult
from factory.genver import run as genver_run
from factory.ledger import Ledger
from factory.llm_client import DecisionClient
from factory.selector import SelectionResult, Selector
from factory.state_machine.errors import GateError
from factory.state_machine.literature import (
    LiteratureDiscoveryRequest,
    LiteratureDiscoveryResult,
    run_literature_discovery,
)
from factory.state_machine.types import (
    Gate,
    GateContext,
    GateDispatcher,
    GateMetadataValue,
    GateOutcome,
    GateResult,
    gap_hypothesis_fingerprint,
)
from factory.surrogate.probe import run_surrogate_probe
from factory.surrogate.training import TrainingExample
from factory.validation.portfolio import run_validation_portfolio

if TYPE_CHECKING:
    # Annotation-only: keeps the writer's transitive deps out of the module until a
    # cycle actually reaches G5 (where PaperRecord is imported at runtime), while
    # still giving mypy the precise grounded-record type for the G5 report helpers.
    from factory.writer.related import PaperRecord

logger = logging.getLogger("factory.state_machine.gates")


# ==========================================================================
# Outcome-mapping tables (SSOT — one table per implementing-module verdict)
# ==========================================================================

# council chairman_decision -> GateOutcome.
# `qualified` only differs from `approve` at G2 (it sets HypothesisSpec.qualified_track
# and routes through the qualified edge); at every other council gate the route table
# has no `qualified` key, so the G1/G5 adapters collapse qualified into approve/PASS or
# reject/FAIL explicitly (documented at each call site). `no_consensus` is a weak C4 at
# G5 -> FAIL (-> terminate_inconclusive per gate_routes.yaml).
_COUNCIL_DECISION_TO_OUTCOME: dict[str, GateOutcome] = {
    "approve": GateOutcome.PASS,
    "qualified": GateOutcome.QUALIFIED,
    "reject": GateOutcome.FAIL,
    "no_consensus": GateOutcome.FAIL,
}

# selector failure_mode -> GateOutcome at G1.5 (simulability: does ANY simulator
# family in scope cover the metric?). Only `no_suitable_simulator` is a tooling gap
# (-> FAIL -> terminate_parked_for_lack_of_tooling); every other mode means a simulator
# exists, so G1.5 PASSes (budget/cross-sim concerns are deferred to G2.5).
_SELECTOR_G1_5_FAILURE_TO_OUTCOME: dict[str, GateOutcome] = {
    "ok": GateOutcome.PASS,
    "no_suitable_simulator": GateOutcome.FAIL,
    "cross_simulator_map_empty": GateOutcome.PASS,
    "all_over_budget": GateOutcome.PASS,
}

# selector failure_mode -> GateOutcome at G2.5 (tractability: is it runnable within
# budget?). `all_over_budget` AND `no_suitable_simulator` both fail tractability
# (-> FAIL -> terminate_intractable per gate_routes.yaml). A cross-sim-only gap is
# tolerable (the portfolio reweights at G4), so it PASSes.
_SELECTOR_G2_5_FAILURE_TO_OUTCOME: dict[str, GateOutcome] = {
    "ok": GateOutcome.PASS,
    "no_suitable_simulator": GateOutcome.FAIL,
    "cross_simulator_map_empty": GateOutcome.PASS,
    "all_over_budget": GateOutcome.FAIL,
}

# surrogate pass_vs_baseline -> GateOutcome (spec §5.2). `escalate` carries the
# skip_surrogate flag forward so G4 runs oracle-only.
_SURROGATE_TO_OUTCOME: dict[str, GateOutcome] = {
    "pass": GateOutcome.PASS,
    "escalate": GateOutcome.OOD_ESCALATION,
    "fail": GateOutcome.FAIL,
}

# validation overall_verdict -> GateOutcome at G4 (spec §5.2).
_PORTFOLIO_TO_OUTCOME: dict[str, GateOutcome] = {
    "pass": GateOutcome.PASS,
    "fail": GateOutcome.FAIL,
    "inconclusive": GateOutcome.INCONCLUSIVE,
}

# GenVerOutcome -> GateOutcome (W2-G contract §3 — W2-B owns this total mapping;
# genver may not import state_machine). Used at G2.5 (BUILD_HARNESS) to decide
# whether a runnable, verified harness exists before the expensive ExperimentSpec is
# committed. `promoted` is the only success; `promoted_no_candidates` is a non-result
# (-> INCONCLUSIVE); cost/turn/tool/sandbox intractabilities -> INTRACTABLE;
# `intractable_stage_failed` means the harness cannot run at all, which at G2.5 is a
# tractability FAIL (-> terminate_intractable, same terminal as INTRACTABLE's route).
# `stopped_by_agent` is reserved (the current tool surface never emits it) -> PARKED.
_GENVER_OUTCOME_TO_GATE: dict[GenVerOutcome, GateOutcome] = {
    GenVerOutcome.PROMOTED: GateOutcome.PASS,
    GenVerOutcome.PROMOTED_NO_CANDIDATES: GateOutcome.INCONCLUSIVE,
    GenVerOutcome.STOPPED_BY_AGENT: GateOutcome.PARKED,
    GenVerOutcome.COST_CAPPED: GateOutcome.INTRACTABLE,
    GenVerOutcome.INTRACTABLE_MAX_TURNS: GateOutcome.INTRACTABLE,
    GenVerOutcome.INTRACTABLE_TOOL_REJECTED: GateOutcome.INTRACTABLE,
    GenVerOutcome.INTRACTABLE_STAGE_FAILED: GateOutcome.FAIL,
    GenVerOutcome.INTRACTABLE_SANDBOX_FAILED: GateOutcome.INTRACTABLE,
}


def council_decision_to_outcome(decision: str) -> GateOutcome:
    """Map a council chairman_decision to its GateOutcome (SSOT; loud on unknown)."""
    return _COUNCIL_DECISION_TO_OUTCOME[decision]


def surrogate_to_outcome(pass_vs_baseline: str) -> GateOutcome:
    """Map a surrogate pass_vs_baseline to its GateOutcome (SSOT; loud on unknown)."""
    return _SURROGATE_TO_OUTCOME[pass_vs_baseline]


def portfolio_to_outcome(overall_verdict: str) -> GateOutcome:
    """Map a validation overall_verdict to its GateOutcome (SSOT; loud on unknown)."""
    return _PORTFOLIO_TO_OUTCOME[overall_verdict]


def genver_outcome_to_gate(outcome: GenVerOutcome) -> GateOutcome:
    """Map a GenVerOutcome to its GateOutcome (W2-G contract §3; total, loud on gap)."""
    return _GENVER_OUTCOME_TO_GATE[outcome]


# ==========================================================================
# Live collaborators (closed over by the builder; everything per-cycle is on ctx)
# ==========================================================================

# A Council is built per-cycle against the cycle's councils/ dir, so the builder
# closes over a *factory* (session_dir -> Council) rather than a Council instance.
CouncilFactory = Callable[[Path], Council]
# Selector is cheap to build but depends on a Catalog; the builder closes over a
# factory so a fake Selector/Catalog can be injected in tests.
SelectorFactory = Callable[[], Selector]
# Literature discovery is injected as a single callable so G0 is mockable without an
# OpenAlex client; the default runs the real spec-007 body.
LiteratureRunner = Callable[[LiteratureDiscoveryRequest], LiteratureDiscoveryResult]


@dataclass(frozen=True, slots=True)
class LiveGateDeps:
    """Cross-cycle collaborators the live gate adapters close over.

    Everything here is NOT per-cycle (those values arrive on the GateContext). The
    collaborators are factories/handles so the dispatchers stay pure functions of
    (ctx, deps) and the whole surface is unit-testable with fakes — no live network
    call originates in tests.

    Attributes:
        council_factory: Builds a Council bound to a session_dir (the cycle's
            councils/ directory). Injected so a fake council can drive the outcome
            mapping without an OpenRouter client.
        selector_factory: Builds the simulator Selector (over a Catalog). Injected
            for the same reason.
        budget_tracker: The per-program BudgetTracker. Passed into every
            Council.deliberate and genver.run, keyed by hypothesis_id (W1-C #2 /
            W2-G §1). Its hard CAP errors (BudgetExhausted / AggregateCapTriggered /
            ReservationExpired) propagate UNCAUGHT — the run loop routes them to
            terminate_intractable.
        cost_cap_usd: Soft per-deliberation / per-genver-run ceiling (W1-C / W2-G).
        genver_client: The DecisionClient genver drives its agent with. None +
            genver_mock_mode=False makes genver raise (it never silently goes live);
            tests pass a fake client or set genver_mock_mode=True.
        genver_mock_mode: Run genver deterministically (no LLM, no real subprocess).
        literature_runner: Runs the G0 discovery body; defaults to the real spec-007
            entrypoint.
        literature_request_overrides: Optional bounded-discovery knobs threaded into
            the G0 LiteratureDiscoveryRequest (depth/branch/etc.); empty uses the
            request defaults.
    """

    council_factory: CouncilFactory
    selector_factory: SelectorFactory
    budget_tracker: BudgetTracker
    cost_cap_usd: float | None = None
    genver_client: DecisionClient | None = None
    genver_mock_mode: bool = False
    literature_runner: LiteratureRunner = run_literature_discovery
    literature_request_overrides: Mapping[str, GateMetadataValue] = field(default_factory=dict)


# ==========================================================================
# Shared adapter helpers (input resolution, persistence, council call)
# ==========================================================================


def _artifacts_dir(ctx: GateContext) -> Path:
    """The cycle's content-addressed artifacts directory."""
    return ctx.run_dir / "artifacts"


def _load_input[T: _ArtifactBase](ctx: GateContext, type_name: str, expected: type[T]) -> T:
    """Load+verify one required input artifact by its artifact-type name.

    The orchestrator already guaranteed every ``config.required_artifacts`` entry is
    present in ``ctx.inputs`` (it raises ArtifactNotFound otherwise), so the lookup
    is total for required inputs. Loads through the integrity boundary
    (``load_artifact_verified``) so a tampered upstream artifact is caught loudly.
    """
    digest = ctx.inputs[type_name]
    path = _artifacts_dir(ctx) / f"{digest}.json"
    return load_artifact_verified(path, expected)


def _persist(ctx: GateContext, artifact: _ArtifactBase) -> ArtifactHash:
    """Persist a dispatcher output artifact atomically; return its provenance hash.

    The orchestrator owns INDEX.json/MANIFEST — this only writes the artifact file
    (W2-A contract §2.2). Auxiliary artifacts (e.g. a CouncilVerdict beside a
    HypothesisSpec) are written the same way; the orchestrator scans the dir to
    collect every CouncilVerdict into the terminal ledger entry.
    """
    return ArtifactHash(write_artifact_atomic(_artifacts_dir(ctx), artifact))


def _council_id(ctx: GateContext) -> CouncilId:
    """Resolve the council id for this gate from its config ``extra['council_id']``."""
    raw = ctx.config.extra.get("council_id")
    if not isinstance(raw, str):
        raise KeyError(
            f"gate {ctx.gate.value} config is missing a string extra['council_id']"
        )
    return CouncilId(raw)


def _deliberate(
    ctx: GateContext,
    deps: LiveGateDeps,
    *,
    council_id: CouncilId,
    question: str,
    hypothesis_id: HypothesisId,
    parent_hashes: Sequence[ArtifactHash] = (),
) -> CouncilVerdict:
    """Run one council deliberation with budget + cost-cap wired in (W1-C contract).

    The Council is built against the cycle's councils/ dir. ``context`` carries the
    ``hypothesis_id`` so the BudgetTracker keys spend per hypothesis (W1-C #2);
    ``budget_tracker`` + ``cost_cap_usd`` are passed to ``deliberate`` so the live
    council can never spend uncapped. Budget CAP errors propagate UNCAUGHT (the run
    loop maps them to terminate_intractable); only domain rejections come back as a
    verdict the adapter maps to FAIL.
    """
    council = deps.council_factory(ctx.run_dir / "councils")
    return council.deliberate(
        council_id=council_id,
        question=question,
        context={"hypothesis_id": str(hypothesis_id), "gate": ctx.gate.value},
        parent_hashes=parent_hashes,
        budget_tracker=deps.budget_tracker,
        cost_cap_usd=deps.cost_cap_usd,
    )


def _terminate_result(
    ctx: GateContext,
    outcome: GateOutcome,
    *,
    output_artifact_hash: ArtifactHash | None,
    cost_usd: float,
    notes: str,
    metadata: dict[str, GateMetadataValue] | None = None,
) -> GateResult:
    """Build a GateResult. ``next_step`` is a placeholder; the orchestrator overrides.

    Routing is SSOT in gate_routes.yaml (W2-A resolves next_step from the outcome),
    so the dispatcher sets ``next_step`` to the TERMINATE sentinel for clarity, as the
    mock does. ``duration_s`` is left to the orchestrator's timing wall (the gate
    body does not self-measure wall clock); cost is the real LLM/genver spend.
    """
    return GateResult(
        gate=ctx.gate,
        outcome=outcome,
        output_artifact_hash=output_artifact_hash,
        duration_s=0.0,
        cost_usd=cost_usd,
        notes=notes,
        metadata=metadata if metadata is not None else {},
        next_step=Gate.TERMINATE,
    )


# ==========================================================================
# G0 — literature gap body (dedup pre-check lives in StateMachine.run_cycle)
# ==========================================================================


def _run_g0(ctx: GateContext, deps: LiveGateDeps) -> GateResult:
    """G0 domain gate: mine the literature around the seed gap.

    The dedup pre-check (spec §5.6) already ran in StateMachine.run_cycle via the
    fingerprint, so this body only runs the discovery: it traverses OpenAlex around
    the gap's seed query and mines gap candidates. A relevant gap (≥1 mined gap type)
    PASSes (-> G1); an empty mining result FAILs (-> terminate_parked_for_scope_expansion).
    The cycle's seed GapCandidate is the input; G0 emits no artifact (it is a check).
    """
    gap = _load_input(ctx, "GapCandidate", GapCandidate)
    overrides = deps.literature_request_overrides
    request = LiteratureDiscoveryRequest(
        seed_query=gap.seed_query,
        graph_db_path=ctx.run_dir / "graph.sqlite",
        paper_store_root=ctx.run_dir / "papers",
        mock_mode=ctx.mock_mode,
        max_depth=_int_override(overrides, "max_depth", 2),
        branch_factor=_int_override(overrides, "branch_factor", 10),
        max_nodes=_int_override(overrides, "max_nodes", 500),
        max_pages=_int_override(overrides, "max_pages", 5),
        wall_clock_seconds=_float_override(overrides, "wall_clock_seconds", 120.0),
        promote_top_k=_int_override(overrides, "promote_top_k", 3),
    )
    discovery = deps.literature_runner(request)
    relevant = len(discovery.gap_types) > 0
    outcome = GateOutcome.PASS if relevant else GateOutcome.FAIL
    notes = (
        f"literature discovery: {len(discovery.source_work_ids)} works, "
        f"{len(discovery.promoted_work_ids)} promoted, gap_types={discovery.gap_types}"
    )
    return _terminate_result(
        ctx, outcome, output_artifact_hash=None, cost_usd=0.0, notes=notes
    )


# ==========================================================================
# G1 — falsifiability: mint HypothesisSpec from the gap + council deliberation
# ==========================================================================


def _run_g1(ctx: GateContext, deps: LiveGateDeps) -> GateResult:
    """G1 falsifiability gate: produce a HypothesisSpec, then deliberate on it.

    The HypothesisSpec's hypothesis_id is minted from
    ``gap_hypothesis_fingerprint(gap)`` — the SSOT mapping the G0 dedup pre-check
    also uses (W2-A contract #4), so a prior cycle's ledger entry is found on
    re-entry. The council (C1, falsifiability question) then approves or rejects:
    approve/qualified -> PASS emitting the HypothesisSpec; reject/no_consensus ->
    FAIL (-> terminate_discarded). On a PASS, the HypothesisSpec is the gate output
    threaded into G1.5; the CouncilVerdict is persisted as an auxiliary artifact.
    """
    gap = _load_input(ctx, "GapCandidate", GapCandidate)
    hypothesis_id = gap_hypothesis_fingerprint(gap)
    spec = _build_hypothesis_spec(gap, hypothesis_id)

    verdict = _deliberate(
        ctx,
        deps,
        council_id=_council_id(ctx),
        question=(
            f"Is hypothesis {hypothesis_id} falsifiable as stated? "
            f"if_then: {spec.if_then}; kill_criteria: {spec.kill_criteria}"
        ),
        hypothesis_id=hypothesis_id,
        parent_hashes=(gap.provenance_hash,),
    )
    verdict_hash = _persist(ctx, verdict)

    # G1 has no `qualified` route key (only PASS/FAIL); a qualified falsifiability
    # verdict is still falsifiable, so it advances as PASS. Reject/no_consensus FAIL.
    approved = verdict.chairman_decision in ("approve", "qualified")
    if not approved:
        return _terminate_result(
            ctx,
            GateOutcome.FAIL,
            output_artifact_hash=None,
            cost_usd=verdict.total_cost_usd,
            notes=f"C1 falsifiability rejected: {verdict.chairman_decision}",
        )
    spec_hash = _persist(ctx, spec)
    return _terminate_result(
        ctx,
        GateOutcome.PASS,
        output_artifact_hash=spec_hash,
        cost_usd=verdict.total_cost_usd,
        notes=f"C1 falsifiability {verdict.chairman_decision}; verdict={verdict_hash[:12]}",
    )


# ==========================================================================
# G1.5 — simulability: does ANY simulator in scope cover the metric? (RISK-4)
# ==========================================================================


def _run_g1_5(ctx: GateContext, deps: LiveGateDeps) -> GateResult:
    """G1.5 simulability gate: relaxed-budget selector run keyed on tooling existence.

    A selector run with NO budget cap (relaxed) answers "does any simulator family in
    the DomainScope cover the metric?". ``failure_mode == no_suitable_simulator`` ->
    FAIL (-> terminate_parked_for_lack_of_tooling, RISK-4); any other mode means a
    simulator exists -> PASS (budget/tractability is G2.5's job). A pure check gate:
    no artifact emitted.
    """
    spec = _load_input(ctx, "HypothesisSpec", HypothesisSpec)
    selector = deps.selector_factory()
    result = selector.select(spec, budget_dollar_cap=None, domain_scope=ctx.domain_scope)
    outcome = _SELECTOR_G1_5_FAILURE_TO_OUTCOME[result.failure_mode]
    return _terminate_result(
        ctx,
        outcome,
        output_artifact_hash=None,
        cost_usd=0.0,
        notes=_selector_notes("G1.5 simulability", result),
    )


# ==========================================================================
# G2 — worthiness: council deliberation; qualified sets qualified_track (RISK)
# ==========================================================================


def _run_g2(ctx: GateContext, deps: LiveGateDeps) -> GateResult:
    """G2 worthiness gate: C1 deliberation; the only gate that honors `qualified`.

    approve -> PASS; qualified -> QUALIFIED (routes through the qualified edge AND
    sets ``metadata['qualified_track']=True`` so G2.5 intensifies, plus re-emits the
    HypothesisSpec with ``qualified_track=True`` so the flag is durable on the
    artifact); reject/no_consensus -> FAIL (-> terminate_discarded). The (possibly
    re-stamped) HypothesisSpec is the gate output threaded into G2.5.
    """
    spec = _load_input(ctx, "HypothesisSpec", HypothesisSpec)
    hypothesis_id = spec.hypothesis_id
    verdict = _deliberate(
        ctx,
        deps,
        council_id=_council_id(ctx),
        question=(
            f"Is hypothesis {hypothesis_id} worthy of expensive optimization? "
            f"if_then: {spec.if_then}"
        ),
        hypothesis_id=hypothesis_id,
        parent_hashes=(spec.provenance_hash,),
    )
    _persist(ctx, verdict)
    outcome = council_decision_to_outcome(verdict.chairman_decision)

    if outcome is GateOutcome.FAIL:
        return _terminate_result(
            ctx,
            GateOutcome.FAIL,
            output_artifact_hash=None,
            cost_usd=verdict.total_cost_usd,
            notes=f"C1 worthiness rejected: {verdict.chairman_decision}",
        )

    metadata: dict[str, GateMetadataValue] = {}
    out_spec = spec
    if outcome is GateOutcome.QUALIFIED:
        metadata["qualified_track"] = True
        # Re-stamp the HypothesisSpec so qualified_track is durable on the artifact
        # threaded forward (G2.5 reads it to intensify the tractability probe).
        out_spec = _restamp(spec.model_copy(update={"qualified_track": True}))
    spec_hash = _persist(ctx, out_spec)
    return _terminate_result(
        ctx,
        outcome,
        output_artifact_hash=spec_hash,
        cost_usd=verdict.total_cost_usd,
        notes=f"C1 worthiness {verdict.chairman_decision}",
        metadata=metadata,
    )


# ==========================================================================
# G2.5 — tractability: budget-bounded selector + genver harness build (RISK-2/4)
# ==========================================================================


def _run_g2_5(ctx: GateContext, deps: LiveGateDeps) -> GateResult:
    """G2.5 tractability gate: budget-bounded selection + genver harness build.

    Two questions, one gate (RISK-4 split): (1) a budget-capped selector run — if
    ``failure_mode == all_over_budget`` (or no simulator at all), FAIL ->
    terminate_intractable; (2) genver builds + verifies the experiment harness into
    ``sandbox/NNN/`` (RISK-2). An intractable GenVerOutcome FAILs the gate. On
    success the picked simulator + control + fidelity ladder become the emitted
    ExperimentSpec threaded into G3/G4. ``qualified_track`` (from G2) intensifies the
    budget cap (a qualified hypothesis gets a tighter tractability bar).
    """
    spec = _load_input(ctx, "HypothesisSpec", HypothesisSpec)
    qualified = bool(ctx.metadata.get("qualified_track", False))
    budget_cap = _g2_5_budget_cap(ctx.budget.dollar_cap, qualified=qualified)

    selector = deps.selector_factory()
    selection = selector.select(spec, budget_dollar_cap=budget_cap, domain_scope=ctx.domain_scope)
    selector_outcome = _SELECTOR_G2_5_FAILURE_TO_OUTCOME[selection.failure_mode]
    if selector_outcome is GateOutcome.FAIL:
        return _terminate_result(
            ctx,
            GateOutcome.FAIL,
            output_artifact_hash=None,
            cost_usd=0.0,
            notes=_selector_notes("G2.5 tractability", selection),
        )

    simulator_id = _top_candidate_id(selection)
    if simulator_id is None:
        # `ok`/cross-sim modes with no concrete candidate cannot yield a runnable
        # ExperimentSpec -> intractable (no harness can be built). FAIL, not crash.
        return _terminate_result(
            ctx,
            GateOutcome.FAIL,
            output_artifact_hash=None,
            cost_usd=0.0,
            notes=f"G2.5 selector returned no concrete candidate (mode={selection.failure_mode})",
        )

    experiment_spec = _restamp(
        _build_experiment_spec(spec, simulator_id), parents=(spec.provenance_hash,)
    )

    # genver builds + verifies the harness into sandbox/NNN/ (RISK-2). Budget CAP
    # errors raised inside genver.run propagate UNCAUGHT (W2-G §1) -> run loop ->
    # terminate_intractable. Normal failures are encoded in result.outcome.
    sandbox_dir = _next_sandbox_dir(ctx)
    genver_result = genver_run(
        experiment_spec,
        sandbox_dir,
        hypothesis_spec=spec,
        client=deps.genver_client,
        budget_tracker=deps.budget_tracker,
        cost_cap_usd=deps.cost_cap_usd,
        mock_mode=deps.genver_mock_mode,
        purpose=GenVerPurpose.BUILD_HARNESS,
    )
    _verify_genver_result(genver_result)
    genver_outcome = genver_outcome_to_gate(genver_result.outcome)
    if genver_outcome is not GateOutcome.PASS:
        return _terminate_result(
            ctx,
            genver_outcome,
            output_artifact_hash=None,
            cost_usd=genver_result.cost_usd,
            notes=(
                f"G2.5 genver harness build {genver_result.outcome.value}: "
                f"{genver_result.diagnostic}"
            ),
        )

    spec_hash = _persist(ctx, experiment_spec)
    return _terminate_result(
        ctx,
        GateOutcome.PASS,
        output_artifact_hash=spec_hash,
        cost_usd=genver_result.cost_usd,
        notes=(
            f"G2.5 tractable: simulator={simulator_id}, "
            f"harness={genver_result.sandbox_relpath} ({genver_result.outcome.value})"
        ),
    )


# ==========================================================================
# G3 — surrogate screen over ledger training data
# ==========================================================================


def _run_g3(ctx: GateContext, _deps: LiveGateDeps) -> GateResult:
    """G3 surrogate gate: cheap kNN screen over the Evidence Ledger's training rows.

    Training rows come from ``EvidenceLedgerReader.query_observable`` keyed on the
    success metric; a cold start (<5 rows) escalates by design (spec 010). pass ->
    PASS; escalate -> OOD_ESCALATION (sets ``metadata['skip_surrogate']=True`` so G4
    runs oracle-only); fail -> FAIL (-> terminate_falsified). Emits the
    SurrogateProbeResult threaded into G4.
    """
    experiment_spec = _load_input(ctx, "ExperimentSpec", ExperimentSpec)
    training = _query_training_examples(ctx.ledger, experiment_spec.success_metric)
    probe = run_surrogate_probe(
        hypothesis_id=experiment_spec.hypothesis_id,
        experiment_spec_hash=experiment_spec.provenance_hash,
        success_metric=experiment_spec.success_metric,
        feature_vector=_candidate_feature_vector(experiment_spec),
        training_examples=training,
    )
    probe_hash = _persist(ctx, probe)
    outcome = surrogate_to_outcome(probe.pass_vs_baseline)

    metadata: dict[str, GateMetadataValue] = {}
    if outcome is GateOutcome.OOD_ESCALATION:
        metadata["skip_surrogate"] = True
    return _terminate_result(
        ctx,
        outcome,
        output_artifact_hash=probe_hash,
        cost_usd=0.0,
        notes=(
            f"G3 surrogate {probe.pass_vs_baseline} "
            f"(ood={probe.ood_flag}, rows={len(training)}, model={probe.surrogate_model_id})"
        ),
        metadata=metadata,
    )


# ==========================================================================
# G4 — validation: fidelity ladder -> adapter execution -> portfolio (RISK-3/7)
# ==========================================================================


def _run_g4(ctx: GateContext, _deps: LiveGateDeps) -> GateResult:
    """G4 validation gate: walk the fidelity ladder, run the harness, grade it.

    Loops ``fidelity.run_next_tier`` (RISK-3: free function + accumulating results)
    until the scheduler returns COMPLETE/STOP. The ORACLE-tier dispatcher runs the
    genver-promoted harness via ``adapter.load(sim).run(spec, sandbox)`` and feeds
    the resulting RunArtifacts to ``run_validation_portfolio``. Portfolio
    pass -> PASS, fail -> FAIL, inconclusive -> INCONCLUSIVE.

    RISK-7 (safety): if the selected simulator is a fixture/echo adapter (a
    ReferenceAdapter — the only thing registered today, which merely echoes its
    inputs), the verdict is FORCED to ``inconclusive`` — a PASS on fixture data is
    scientifically meaningless, so the cycle ends terminate_inconclusive, NEVER
    terminate_published_*.
    """
    experiment_spec = _load_input(ctx, "ExperimentSpec", ExperimentSpec)

    runner = _OracleTierRunner(ctx, experiment_spec)
    scheduler = FidelityLadderScheduler(experiment_spec)
    results: tuple[FidelityTierResult, ...] = ()

    # Loop the ladder until the scheduler stops dispatching (COMPLETE/STOP). A tier
    # that fails its kill threshold yields action=STOP with result=None on the next
    # decision, so the loop terminates; promote_tier_results accumulates immutably.
    while True:
        outcome: FidelityRunOutcome = run_next_tier(scheduler, results, runner.dispatch)
        results = promote_tier_results(results, outcome.result)
        if outcome.decision.action is not FidelityDecisionAction.DISPATCH:
            break
        if outcome.result is not None and not outcome.result.passed_kill_threshold:
            # The dispatched tier failed its kill threshold: the ladder is killed
            # (the next decision would be STOP). Stop here without another dispatch.
            break

    validation = runner.validation
    ladder_killed = any(not r.passed_kill_threshold for r in results)

    if validation is None:
        # The ladder never reached the oracle tier (e.g. a cheap tier killed it, or
        # the ladder has no dispatchable oracle): no portfolio verdict exists, so the
        # candidate is falsified if a tier was killed, else inconclusive.
        verdict = GateOutcome.FAIL if ladder_killed else GateOutcome.INCONCLUSIVE
        return _terminate_result(
            ctx,
            verdict,
            output_artifact_hash=None,
            cost_usd=runner.cost_usd,
            notes=f"G4 ladder produced no portfolio verdict (killed={ladder_killed})",
        )

    effective = _enforce_fixture_safety(validation, runner.simulator_is_fixture)
    validation_hash = _persist(ctx, effective)
    gate_outcome = portfolio_to_outcome(effective.overall_verdict)
    return _terminate_result(
        ctx,
        gate_outcome,
        output_artifact_hash=validation_hash,
        cost_usd=runner.cost_usd,
        notes=(
            f"G4 portfolio {effective.overall_verdict} "
            f"(fixture={runner.simulator_is_fixture}, tiers={len(results)})"
        ),
    )


class _OracleTierRunner:
    """The G4 fidelity TierDispatcher: runs the harness adapter at the ORACLE tier.

    Cheap (non-oracle) tiers are scored from the experiment's expected effect size
    (a deterministic, harness-free placeholder) so the ladder can advance; the
    ORACLE tier executes the real (genver-promoted) harness via the registered
    adapter and runs the validation portfolio over its RunArtifacts. The portfolio
    ValidationResult and whether the simulator is a fixture (RISK-7) are captured for
    the G4 body to grade. State is confined to this one dispatch object.
    """

    def __init__(self, ctx: GateContext, experiment_spec: ExperimentSpec) -> None:
        self._ctx = ctx
        self._spec = experiment_spec
        self.validation: ValidationResult | None = None
        self.simulator_is_fixture: bool = False
        self.cost_usd: float = 0.0

    def dispatch(self, decision: FidelityTierDecision) -> FidelityDispatchResult:
        """Run one fidelity tier and return its observed metric + an output ref."""
        if decision.tier_kind != "oracle":
            # Cheap tier: a harness-free deterministic metric so the scheduler can
            # promote toward the oracle. No simulator is executed here.
            metric = self._spec.control_definition.baseline_config.get("metric_value", 1.0)
            metric_value = float(metric) if isinstance(metric, (int, float)) else 1.0
            return FidelityDispatchResult(
                metric_value=metric_value, output_ref=f"tier:{decision.tier_name}"
            )
        return self._run_oracle()

    def _run_oracle(self) -> FidelityDispatchResult:
        """Execute the promoted harness adapter and grade it with the portfolio."""
        simulator_id = self._spec.simulator_id
        adapter = load_adapter(str(simulator_id), mock_mode=self._ctx.mock_mode)
        # RISK-7: a ReferenceAdapter is the built-in echo fixture; record it so the
        # G4 body forces the portfolio verdict to inconclusive (never a fake PASS).
        self.simulator_is_fixture = isinstance(adapter, ReferenceAdapter)

        sandbox = self._ctx.run_dir / "sandbox" / "g4" / str(simulator_id)
        run_artifacts: RunArtifacts = adapter.run(self._spec, sandbox)
        self.cost_usd += run_artifacts.cost_usd

        # Cross-simulator validation is treated as unavailable: the second reference
        # adapter is a fixed-offset fixture, not an independent oracle, so the
        # portfolio reweights onto the remaining checks (secondary=None).
        validation = run_validation_portfolio(
            hypothesis_id=self._spec.hypothesis_id,
            experiment_spec_hash=self._spec.provenance_hash,
            primary=run_artifacts,
            success_metric=self._spec.success_metric,
            secondary=None,
        )
        self.validation = validation
        metric = run_artifacts.observables.get(self._spec.success_metric, 0.0)
        return FidelityDispatchResult(
            metric_value=float(metric),
            output_ref=str(run_artifacts.sandbox_paths.get("run_artifacts", sandbox)),
        )


# ==========================================================================
# G5 — interpretation (C3) + peer review (C4) + RunReport draft
# ==========================================================================


def _run_g5(ctx: GateContext, deps: LiveGateDeps) -> GateResult:
    """G5 interpretation + peer-review gate: C3 then C4, plus a RunReport draft.

    Runs C3 (interpretation: does the validation support a finding?) then C4 (peer
    review). The C4 verdict gates the outcome: approve -> PASS (-> G6);
    reject/no_consensus -> FAIL (-> terminate_inconclusive). On a PASS the writer
    compiles an UNAPPROVED RunReport draft (it cannot self-grant G6 approval — that
    is G6's job), emitted as the gate output threaded into G6. Both CouncilVerdicts
    are persisted as auxiliary artifacts for the terminal ledger entry.
    """
    validation = _load_input(ctx, "ValidationResult", ValidationResult)
    hypothesis_id = validation.hypothesis_id

    interpretation = _deliberate(
        ctx,
        deps,
        council_id=CouncilId.C3_INTERPRETATION,
        question=(
            f"Does the validation for {hypothesis_id} (verdict={validation.overall_verdict}) "
            "support a publishable finding?"
        ),
        hypothesis_id=hypothesis_id,
        parent_hashes=(validation.provenance_hash,),
    )
    interp_hash = _persist(ctx, interpretation)

    peer_review = _deliberate(
        ctx,
        deps,
        council_id=CouncilId.C4_PEER_REVIEW,
        question=f"Peer review: is the finding for {hypothesis_id} sound and well-supported?",
        hypothesis_id=hypothesis_id,
        parent_hashes=(validation.provenance_hash, interp_hash),
    )
    review_hash = _persist(ctx, peer_review)

    # C4 is the gating council; approve -> PASS, reject/no_consensus -> FAIL. C4 has
    # no `qualified` route at G5, so a qualified peer review collapses to approve.
    approved = peer_review.chairman_decision in ("approve", "qualified")
    total_cost = interpretation.total_cost_usd + peer_review.total_cost_usd
    if not approved:
        return _terminate_result(
            ctx,
            GateOutcome.FAIL,
            output_artifact_hash=None,
            cost_usd=total_cost,
            notes=f"C4 peer review rejected: {peer_review.chairman_decision}",
        )

    report = _build_run_report_draft(
        ctx, hypothesis_id, verdict_hashes=(interp_hash, review_hash)
    )
    report_hash = _persist(ctx, report)
    return _terminate_result(
        ctx,
        GateOutcome.PASS,
        output_artifact_hash=report_hash,
        cost_usd=total_cost,
        notes=(
            f"C3 {interpretation.chairman_decision} + C4 {peer_review.chairman_decision}; "
            f"report={report_hash[:12]}"
        ),
    )


# ==========================================================================
# G6 — human approval: read the operator's persisted decision (RISK-8)
# ==========================================================================


def _run_g6(ctx: GateContext, _deps: LiveGateDeps) -> GateResult:
    """G6 human-approval gate: read the operator's persisted signed decision (RISK-8).

    NEVER auto-passes. Reads the persisted G6 FactoryControlEvent (event_type
    approve/reject, target_id == cycle_id) that the operator's http layer wrote
    (cross-module contract #5). A signed approval -> PASS (->
    terminate_published_external); a rejection -> FAIL (->
    terminate_published_internal_only); NO decision yet -> PARKED (the cycle awaits
    human action; the run loop has no `parked` route at G6, so the orchestrator
    surfaces it as awaiting — it is explicitly NOT a pass). A pure check gate:
    no artifact emitted.
    """
    _load_input(ctx, "RunReport", RunReport)  # require the report exists + verifies
    decision = _latest_g6_decision(ctx.run_dir, str(ctx.cycle_id))
    if decision is None:
        return _terminate_result(
            ctx,
            GateOutcome.PARKED,
            output_artifact_hash=None,
            cost_usd=0.0,
            notes="G6 awaiting operator decision (no signed approve/reject event found)",
        )
    outcome = GateOutcome.PASS if decision.event_type == "approve" else GateOutcome.FAIL
    return _terminate_result(
        ctx,
        outcome,
        output_artifact_hash=None,
        cost_usd=0.0,
        notes=f"G6 operator decision: {decision.event_type} by {decision.operator}",
    )


# ==========================================================================
# Builder
# ==========================================================================

# The fixed dispatch table: each Gate -> the (ctx, deps) -> GateResult body. Kept as
# a single module constant so build_live_dispatchers cannot accidentally omit a gate
# (the post-construction assertion below proves coverage of every orchestrated Gate).
_GATE_BODIES: dict[Gate, Callable[[GateContext, LiveGateDeps], GateResult]] = {
    Gate.G0_DOMAIN: _run_g0,
    Gate.G1_FALSIFIABILITY: _run_g1,
    Gate.G1_5_SIMULABILITY: _run_g1_5,
    Gate.G2_WORTHINESS: _run_g2,
    Gate.G2_5_TRACTABILITY: _run_g2_5,
    Gate.G3_SURROGATE: _run_g3,
    Gate.G4_VALIDATION: _run_g4,
    Gate.G5_INTERPRETATION_AND_REVIEW: _run_g5,
    Gate.G6_HUMAN_APPROVAL: _run_g6,
}


def build_live_dispatchers(deps: LiveGateDeps) -> Mapping[Gate, GateDispatcher]:
    """Build the live GateDispatcher for every orchestrated gate (the W2-B deliverable).

    Returns a mapping the operator (W2-E) injects as
    ``StateMachine(..., dispatchers=build_live_dispatchers(deps))``. Each dispatcher
    closes over ``deps`` (the cross-cycle collaborators) and reads everything
    per-cycle from the GateContext (W2-A contract §2.3). The returned mapping covers
    exactly the nine orchestrated gates (the TERMINATE sentinel is not a dispatch
    target); the assertion guarantees no gate is silently missing.

    Args:
        deps: The cross-cycle collaborators (council/selector factories, budget
            tracker, genver client/mode, literature runner). All injectable so the
            live dispatchers are unit-testable without any network call.

    Returns:
        An immutable ``{Gate: GateDispatcher}`` mapping for G0..G6.
    """
    logger.info(
        "build_live_dispatchers(genver_mock_mode=%s, has_genver_client=%s, cost_cap_usd=%s)",
        deps.genver_mock_mode,
        deps.genver_client is not None,
        deps.cost_cap_usd,
    )
    dispatchers: dict[Gate, GateDispatcher] = {
        gate: _bind(body, deps) for gate, body in _GATE_BODIES.items()
    }
    orchestrated = {gate for gate in Gate if gate is not Gate.TERMINATE}
    missing = orchestrated - dispatchers.keys()
    if missing:  # pragma: no cover - guards against a future Gate added without a body
        raise GateError(
            f"build_live_dispatchers is missing a dispatcher for: "
            f"{sorted(g.value for g in missing)}"
        )
    return dispatchers


def _bind(
    body: Callable[[GateContext, LiveGateDeps], GateResult], deps: LiveGateDeps
) -> GateDispatcher:
    """Close one gate body over ``deps`` to satisfy the GateDispatcher protocol."""

    def _dispatch(context: GateContext) -> GateResult:
        return body(context, deps)

    return _dispatch


# ==========================================================================
# Artifact construction + small helpers
# ==========================================================================


def _build_hypothesis_spec(gap: GapCandidate, hypothesis_id: HypothesisId) -> HypothesisSpec:
    """Mint a HypothesisSpec from a GapCandidate (id from the SSOT fingerprint).

    Derives a falsifiable if/then + measurable metric from the gap's rationale. This
    is the structured G1 output; the council deliberates over it. The metric is the
    cycle's success metric (``iota`` for the stellarator domain until a richer gap->
    metric extraction lands); the kill criteria mirror the domain's physical bound.
    """
    spec = HypothesisSpec(
        artifact_type="HypothesisSpec",
        created_at=_utc_now(),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(gap.provenance_hash,),
        hypothesis_id=hypothesis_id,
        parent_gap_hash=gap.provenance_hash,
        if_then=(
            f"If the {gap.gap_type.value} identified by '{gap.seed_query}' is exploited, "
            f"then the measurable metric improves. Rationale: {gap.rationale}"
        ),
        measurable_metric=_SUCCESS_METRIC,
        expected_effect_size=1.0,
        expected_effect_unit="percent",
        confidence_interval=(0.5, 1.5),
        kill_criteria=("aspect_ratio > 10.0",),
        pre_registered_metric=_SUCCESS_METRIC,
        qualified_track=False,
    )
    return _restamp(spec, parents=(gap.provenance_hash,))


def _build_experiment_spec(spec: HypothesisSpec, simulator_id: SimulatorId) -> ExperimentSpec:
    """Build the ExperimentSpec for the selector-picked simulator (G2.5 output).

    The control baseline is a well-converged reference configuration (not a
    fabricated result — G4 validates whatever the adapter actually emits). The
    fidelity ladder is the cheap dry-run -> oracle pair the scheduler walks at G4.
    """
    return ExperimentSpec(
        artifact_type="ExperimentSpec",
        created_at=_utc_now(),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(spec.provenance_hash,),
        hypothesis_id=spec.hypothesis_id,
        simulator_id=simulator_id,
        control_definition=ControlDefinition(
            baseline_simulator_id=simulator_id,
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
        success_metric=spec.measurable_metric,
        kill_criteria=spec.kill_criteria,
    )


def _build_run_report_draft(
    ctx: GateContext,
    hypothesis_id: HypothesisId,
    *,
    verdict_hashes: tuple[ArtifactHash, ...],
) -> RunReport:
    """Compile an unapproved RunReport draft (writer; cannot self-grant G6 approval).

    Grounds the writer (``factory.writer.rag_compiler.compile_run_report_draft``,
    RISK-5: submodule import) on the cycle's promoted papers when they are available
    on disk (``run_dir/papers/``). The grounded writer is an INTEGRITY boundary: it
    refuses to fabricate a related-work section without ≥1 local, citation-keyed
    paper record. When no grounded record is available (e.g. mock cycles, or a G0
    run that promoted nothing), the writer raises ``WriterError`` — the documented
    soft-dep degradation (design RISK-5) — and this builds a minimal honest draft
    DIRECTLY, containing no fabricated citations. Either way ``g6_approved=False``:
    G6 approval is granted only by the operator's signed control event.
    """
    # Local import (static, NOT dynamic): keeps the writer's transitive deps out of
    # the module until a cycle actually reaches G5.
    from factory.writer.errors import WriterError
    from factory.writer.rag_compiler import RunReportDraftRequest, compile_run_report_draft

    title = f"Findings for {hypothesis_id}"
    abstract = "Automated run report draft pending peer review and G6 approval."
    paper_records = _cycle_paper_records(ctx)
    try:
        request = RunReportDraftRequest(
            hypothesis_id=hypothesis_id,
            title=title,
            abstract=abstract,
            topic="autonomous physics discovery",
            paper_records=paper_records,
            embedded_council_verdict_hashes=verdict_hashes,
            parent_hashes=verdict_hashes,
        )
        return compile_run_report_draft(request)
    except WriterError as exc:
        # Soft-dep degradation: no grounded local papers -> emit a minimal, honest
        # draft (no fabricated related-work / citations) rather than crash the gate.
        logger.info("G5 writer ungrounded (%s); emitting minimal draft", exc)
        return _minimal_run_report_draft(
            hypothesis_id, title=title, abstract=abstract, verdict_hashes=verdict_hashes
        )


def _minimal_run_report_draft(
    hypothesis_id: HypothesisId,
    *,
    title: str,
    abstract: str,
    verdict_hashes: tuple[ArtifactHash, ...],
) -> RunReport:
    """A grounded-writer-free RunReport draft (no fabricated citations); g6_approved=False."""
    draft = RunReport(
        artifact_type="RunReport",
        created_at=_utc_now(),
        provenance_hash=_ZERO_HASH,
        parent_hashes=verdict_hashes,
        hypothesis_id=hypothesis_id,
        title=title,
        abstract=abstract,
        latex_source=f"\\section{{Abstract}}\n{abstract}",
        figure_paths=(),
        bibtex="",
        embedded_council_verdict_hashes=verdict_hashes,
        g6_approved=False,
        g6_approver=None,
        g6_approved_at=None,
    )
    return _restamp(draft, parents=verdict_hashes)


def _cycle_paper_records(ctx: GateContext) -> tuple[PaperRecord, ...]:
    """Load grounded PaperRecords from the cycle's PaperStore, if any were promoted.

    G0's literature run promotes top-k papers into ``run_dir/papers/`` via the
    spec-007 PaperStore. When that store exists and holds locally-available papers,
    they ground the G5 writer; otherwise the empty tuple lets the writer raise
    WriterError so G5 degrades to a minimal draft (design RISK-5).
    """
    papers_root = ctx.run_dir / "papers"
    if not papers_root.is_dir():
        return ()
    records: list[PaperRecord] = []
    # The PaperStore promotes each paper into <papers>/<safe_work_id>/entry.json
    # (spec-007); that JSON carries title/abstract/doi/publication_year, and the
    # directory holds the local OCR/PDF — so the record is locally grounded.
    for entry_path in sorted(papers_root.glob("*/entry.json")):
        record = _paper_record_from_store(entry_path)
        if record is not None:
            records.append(record)
    return tuple(records)


def _paper_record_from_store(entry_path: Path) -> PaperRecord | None:
    """Build a grounded PaperRecord from one PaperStore ``entry.json``, or None.

    Reads the spec-007 PaperStore entry schema (``work_id``/``title``/``abstract``/
    ``doi``/``publication_year``/``authors`` objects). ``local_path`` points at the
    paper directory (the local OCR/PDF home), making the record citable, and a
    deterministic ``citation_key`` is derived from the work id. An entry that cannot
    be parsed is skipped (one bad entry must not sink the report).
    """
    import json

    from factory.writer.related import PaperRecord

    try:
        entry = json.loads(entry_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("skipping unparseable paper entry %s: %s", entry_path, exc)
        return None
    if not isinstance(entry, dict):
        return None
    work_id = str(entry.get("work_id") or entry_path.parent.name)
    raw_authors = entry.get("authors")
    authors = (
        tuple(
            str(a["name"])
            for a in raw_authors
            if isinstance(a, dict) and isinstance(a.get("name"), str)
        )
        if isinstance(raw_authors, list)
        else ()
    )
    return PaperRecord(
        paper_id=work_id,
        title=str(entry.get("title", work_id)),
        abstract=str(entry.get("abstract", "")),
        authors=authors,
        year=int(entry["publication_year"])
        if isinstance(entry.get("publication_year"), int)
        else 2026,
        doi=str(entry["doi"]) if isinstance(entry.get("doi"), str) else None,
        citation_key=f"ref_{work_id.replace('/', '_').replace(':', '_')}",
        local_path=str(entry_path.parent),
    )


def _query_training_examples(ledger: Ledger, success_metric: str) -> tuple[TrainingExample, ...]:
    """Pull the ledger's training rows for ``success_metric`` as surrogate examples.

    Uses ``EvidenceLedgerReader.query_observable`` (the spec-010 read seam). Each
    ledger row's feature vector + true value becomes a TrainingExample; a cold start
    (<5 rows) makes the surrogate escalate by design (handled inside the probe).
    """
    # Local import: EvidenceLedgerReader + TrainingDataQuery live in factory.ledger;
    # importing them at module scope is fine, but the reader is only needed at G3.
    from factory.ledger import EvidenceLedgerReader, TrainingDataQuery

    reader = EvidenceLedgerReader(ledger)
    rows = reader.query_observable(TrainingDataQuery(observable=success_metric))
    return tuple(
        TrainingExample(features=tuple(row.feature_vector), target=row.true_value)
        for row in rows
    )


def _candidate_feature_vector(experiment_spec: ExperimentSpec) -> tuple[float, ...]:
    """Numeric features describing the candidate, consumed by the surrogate probe."""
    cfg = experiment_spec.control_definition.baseline_config

    def _num(key: str, default: float) -> float:
        value = cfg.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        return float(value)

    return (
        _num("metric_value", 1.0),
        _num("solver_residual_norm", 0.0),
        _num("scale", 1.0),
        float(len(experiment_spec.seed_set)),
    )


def _enforce_fixture_safety(
    validation: ValidationResult, simulator_is_fixture: bool
) -> ValidationResult:
    """RISK-7: force a fixture/echo simulator's verdict to ``inconclusive``.

    A PASS produced by a ReferenceAdapter (which merely echoes its inputs) is
    scientifically meaningless. When the executing simulator is a fixture, the
    portfolio's ``overall_verdict`` is rewritten to ``inconclusive`` (re-stamping the
    provenance hash) so the cycle ends terminate_inconclusive and NEVER
    terminate_published_*. A non-fixture verdict is returned untouched. A verdict
    already ``inconclusive`` is returned untouched (idempotent).
    """
    if not simulator_is_fixture or validation.overall_verdict == "inconclusive":
        return validation
    forced = validation.model_copy(
        update={"overall_verdict": "inconclusive", "provenance_hash": _ZERO_HASH}
    )
    return _restamp(forced)


def _latest_g6_decision(run_dir: Path, cycle_id: str) -> FactoryControlEvent | None:
    """Return the most recent persisted G6 approve/reject event for this cycle (RISK-8).

    Reads ``runs/_control/events/`` — the directory the operator's http layer writes
    G6 decisions to (cross-module contract #5). The runs root is the cycle dir's
    parent. Considers only ``approve``/``reject`` events whose ``target_id`` matches
    this cycle; returns the newest by ``invoked_at`` (so a later override wins), or
    None when no decision has been signed yet (the gate then PARKs — never auto-pass).
    A torn/foreign event file is skipped, not fatal (the projection stays robust).
    """
    events_dir = run_dir.parent / "_control" / "events"
    if not events_dir.is_dir():
        return None
    matches: list[FactoryControlEvent] = []
    for path in sorted(events_dir.glob("*.json")):
        event = _load_control_event(path)
        if event is None:
            continue
        if event.event_type not in ("approve", "reject"):
            continue
        if event.target_id != cycle_id:
            continue
        matches.append(event)
    if not matches:
        return None
    return max(matches, key=lambda e: e.invoked_at)


def _load_control_event(path: Path) -> FactoryControlEvent | None:
    """Load one persisted FactoryControlEvent; None if it cannot be parsed.

    The G6 decision events are written by the operator as model_dump_json (NOT via
    write_artifact_atomic with a zero-padded hash filename), so they are read with
    the model validator rather than load_artifact_verified. A malformed file is
    skipped so one bad event never sinks the G6 read.
    """
    try:
        return FactoryControlEvent.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("skipping unparseable control event %s: %s", path, exc)
        return None


def _verify_genver_result(result: GenVerResult) -> None:
    """Verify a GenVerResult on read (W2-G §2 — LOUD integrity boundary).

    genver.run persists the result into the sandbox and returns the in-memory object;
    its content-addressed provenance is re-verified here so a tampered result is
    caught (raises ArtifactProvenanceMismatch). Never absorbed.
    """
    result.verify_self()


def _next_sandbox_dir(ctx: GateContext) -> Path:
    """Mint the next zero-padded genver sandbox dir (runs/<cycle>/sandbox/NNN).

    Scans the existing ``sandbox/NNN`` iteration dirs and returns the next index, so
    a re-entered G2.5 (e.g. after relitigation) does not clobber a prior harness.
    The directory itself is created by genver.run (it refuses a symlink and resolves
    realpath); this only computes the path.
    """
    sandbox_root = ctx.run_dir / "sandbox"
    existing = 0
    if sandbox_root.is_dir():
        existing = sum(
            1 for child in sandbox_root.iterdir() if child.is_dir() and child.name.isdigit()
        )
    return sandbox_root / f"{existing:03d}"


def _selector_notes(prefix: str, result: SelectionResult) -> str:
    """Human-readable summary of a selector result for the GateResult notes."""
    top = [c.simulator_id for c in result.candidates[:3]]
    return f"{prefix}: mode={result.failure_mode}, candidates={top}"


def _top_candidate_id(result: SelectionResult) -> SimulatorId | None:
    """The best ranked, within-budget candidate's simulator id (None if none qualify)."""
    for candidate in result.candidates:
        if not candidate.over_budget:
            return SimulatorId(candidate.simulator_id)
    return None


def _g2_5_budget_cap(dollar_cap: float, *, qualified: bool) -> float:
    """The G2.5 tractability dollar cap; tighter for a qualified-track hypothesis.

    A qualified worthiness verdict (G2) means the hypothesis advanced *with caveats*,
    so G2.5 holds it to a tighter tractability bar (half the per-hypothesis cap) — the
    spec's "intensify" for the qualified track (design §5).
    """
    return dollar_cap * 0.5 if qualified else dollar_cap


def _restamp[T: _ArtifactBase](
    artifact: T, *, parents: tuple[ArtifactHash, ...] | None = None
) -> T:
    """Stamp an artifact's content-addressed provenance hash (and optional parents).

    The standard ``_ArtifactBase`` construct-then-``model_copy(update=...)`` pattern
    used across the codebase: build with a zero provenance hash, then set it to the
    computed content hash so the artifact is self-verifying on write/read.
    """
    update: dict[str, object] = {}
    if parents is not None:
        update["parent_hashes"] = parents
    staged = artifact.model_copy(update=update)
    return staged.model_copy(update={"provenance_hash": staged.compute_hash()})


def _int_override(overrides: Mapping[str, GateMetadataValue], key: str, default: int) -> int:
    """Read an int discovery override (ignoring bools), else the default."""
    value = overrides.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def _float_override(
    overrides: Mapping[str, GateMetadataValue], key: str, default: float
) -> float:
    """Read a float discovery override (ignoring bools), else the default."""
    value = overrides.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value)


def _utc_now() -> datetime:
    """Current UTC time (artifact created_at stamps)."""
    return datetime.now(UTC)


# The cycle's success metric until a richer gap->metric extraction lands. Single
# definition so G1 (HypothesisSpec) and the downstream specs agree (SSOT).
_SUCCESS_METRIC = "iota"
_ZERO_HASH: ArtifactHash = ArtifactHash("0" * 64)


__all__ = [
    "LiveGateDeps",
    "build_live_dispatchers",
    "council_decision_to_outcome",
    "genver_outcome_to_gate",
    "portfolio_to_outcome",
    "surrogate_to_outcome",
]
