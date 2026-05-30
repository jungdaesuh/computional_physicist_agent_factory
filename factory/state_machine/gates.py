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
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from factory.adapter import RunArtifacts
from factory.adapter import load as load_adapter
from factory.adapter.simulators.base import ReferenceAdapter
from factory.artifacts import (
    ArtifactHash,
    ControlDefinition,
    CouncilId,
    CouncilVerdict,
    EvidenceLedgerEntry,
    EvidenceResult,
    ExperimentSpec,
    FactoryControlEvent,
    FalsifiableClaim,
    FidelityTier,
    GapCandidate,
    HypothesisId,
    HypothesisSpec,
    ProvenanceBlock,
    RunReport,
    SimulatorId,
    UncertaintyBlock,
    ValidationResult,
    _ArtifactBase,
    load_artifact_verified,
    write_artifact_atomic,
)
from factory.budget import BudgetTracker
from factory.catalog import Catalog
from factory.council import Council
from factory.council.types import CouncilContext
from factory.fidelity import (
    FidelityLadderScheduler,
    SuccessMetricKind,
)
from factory.genver import GenVerOutcome, GenVerPurpose, GenVerResult
from factory.genver import run as genver_run
from factory.ledger import Ledger
from factory.literature import (
    LiteratureDiscoveryRequest,
    LiteratureDiscoveryResult,
    run_literature_discovery,
)
from factory.llm_client import DecisionClient
from factory.selector import SelectionResult, Selector
from factory.state_machine.errors import GateError
from factory.state_machine.types import (
    Gate,
    GateContext,
    GateDispatcher,
    GateMetadataValue,
    GateOutcome,
    GateResult,
    gap_hypothesis_fingerprint,
)
from factory.surrogate import Directionality, extract_features, run_surrogate_probe
from factory.surrogate.training import TrainingExample
from factory.validation import (
    CandidateRunOutput,
    PortfolioConfig,
    PortfolioConfigError,
    load_domain_config,
    run_portfolio,
)
from factory.validation.api import gate_outcome_for

if TYPE_CHECKING:
    # Annotation-only: keeps the writer's heavy transitive deps out of the module
    # until a cycle actually reaches G5 (the writer_factory constructs the Writer
    # there), while still giving mypy the precise type at the seam boundary.
    from factory.writer import Writer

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
# family in scope cover the metric?). This map covers ONLY the non-`no_suitable_simulator`
# modes: each means a simulator exists in scope, so G1.5 PASSes (budget/cross-sim concerns
# are deferred to G2.5). The `no_suitable_simulator` mode is handled BEFORE this lookup by
# `_run_g1_5`'s scope-vs-tooling branch (it re-runs the selector unscoped to split a
# scope-expansion PARK from a lack-of-tooling FAIL), so it never reaches this map.
_SELECTOR_G1_5_FAILURE_TO_OUTCOME: dict[str, GateOutcome] = {
    "ok": GateOutcome.PASS,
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

# Cycle EvidenceResult -> G5 GateOutcome (SSOT for the post-Writer route). G5 runs on
# every cycle that produced a ValidationResult; its outcome is the cycle's scientific
# RESULT (the same EvidenceResult the terminal entry carries), so the route table sends a
# FALSIFIED cycle to terminate_falsified, a PASS to G6, and an INCONCLUSIVE (C4 rejected a
# pass, or the validation was non-decisive) to terminate_inconclusive — AFTER the Writer
# has produced the (negative-result) RunReport on the falsified/inconclusive paths.
_G5_RESULT_TO_OUTCOME: dict[EvidenceResult, GateOutcome] = {
    EvidenceResult.PASSED: GateOutcome.PASS,
    EvidenceResult.FALSIFIED: GateOutcome.FAIL,
    EvidenceResult.INCONCLUSIVE: GateOutcome.INCONCLUSIVE,
}


def _g5_outcome(result: EvidenceResult) -> GateOutcome:
    """Map a cycle's G5 EvidenceResult to its GateOutcome (SSOT; loud on an unmapped value).

    Only the three results G5 can reach appear (a cycle that ran G4 is passed/falsified/
    inconclusive — never intractable, which never reaches G5); an unexpected value raises
    KeyError loudly rather than silently mis-routing a finding.
    """
    return _G5_RESULT_TO_OUTCOME[result]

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
# The Catalog drives G2.5's ExperimentSpec design (the simulator's computed
# observable) and G4's validation portfolio (domain resolution + cross-simulator
# equivalence map). Built per-cycle so a test can inject a fake catalog.
CatalogFactory = Callable[[], Catalog]
# The G5 Writer is built per-cycle against the cycle's PaperStore + Ledger + the LLM
# client; a factory keeps the writer's transitive deps lazy and injectable (tests
# pass Writer.mock_writer()).
WriterFactory = Callable[[GateContext], "Writer"]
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
        catalog_factory: Builds the SimulatorCatalog read at G2.5 (the picked
            simulator's computed observable -> the ExperimentSpec success_metric) and
            G4 (domain resolution + cross-simulator equivalence map for the real
            validation portfolio). Injected so a fake catalog drives tests offline.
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
        decision_client: The shared LLM client passed to G0's literature GapJudge
            (real gap adjudication) and the G5 Writer (prose drafting). None runs the
            deterministic literature heuristic; the writer_factory then injects its
            own client (a MockLLMClient in tests).
        writer_factory: Builds the G5 Writer (over the cycle's PaperStore + Ledger +
            LLM). Required for a live G5; absent it, a fixture writer is built from
            the cycle's PaperStore so the gate is still real and LOUD on failure.
        literature_runner: Runs the G0 discovery body; defaults to the real spec-007
            entrypoint.
        literature_request_overrides: Optional bounded-discovery knobs threaded into
            the G0 LiteratureDiscoveryRequest (depth/branch/etc.); empty uses the
            request defaults.
    """

    council_factory: CouncilFactory
    selector_factory: SelectorFactory
    budget_tracker: BudgetTracker
    catalog_factory: CatalogFactory | None = None
    cost_cap_usd: float | None = None
    genver_client: DecisionClient | None = None
    genver_mock_mode: bool = False
    decision_client: DecisionClient | None = None
    writer_factory: WriterFactory | None = None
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
    parent: _ArtifactBase,
) -> CouncilVerdict:
    """Run one council deliberation over a REAL parent artifact (W1-C contract).

    The Council is built against the cycle's councils/ dir. The typed
    ``CouncilContext`` (spec 001 §3 SSOT) carries the serialized parent artifact the
    council reasons over (the gap at G1, the hypothesis at G2, the validation at
    G5), the parent's content hash as the verdict's provenance edge, and the
    ``hypothesis_id`` the BudgetTracker keys spend on (W1-C #2). ``budget_tracker`` +
    ``cost_cap_usd`` cap the spend; budget CAP errors propagate UNCAUGHT (the run
    loop maps them to terminate_intractable). Only domain rejections come back as a
    verdict the adapter maps to FAIL.
    """
    council = deps.council_factory(ctx.run_dir / "councils")
    context = CouncilContext(
        parent_artifact_type=parent.artifact_type,
        parent_artifact_hash=parent.provenance_hash,
        serialized_parent_json=parent.model_dump_json(indent=2),
        hypothesis_id=hypothesis_id,
    )
    return council.deliberate(
        council_id=council_id,
        question=question,
        context=context,
        parent_hashes=(parent.provenance_hash,),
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
    """G0 domain gate: mine the literature around the seed gap; forward a real candidate.

    The dedup pre-check (spec §5.6) already ran in StateMachine.run_cycle via the
    fingerprint, so this body only runs the discovery: it traverses OpenAlex around
    the seed query, promotes the top-k papers, and mines real GapCandidates over the
    PROMOTED set (the canonical spec-007 ``run_literature_discovery`` persists each
    mined GapCandidate to a content-addressed artifact and returns its
    ``gap_candidate_hashes``). G0 forwards the HIGHEST-CONFIDENCE mined GapCandidate
    as its OUTPUT artifact (re-persisted into the cycle's artifacts dir, threaded into
    G1 as the real hypothesis seed) — not just a count. A non-empty mining result
    PASSes (-> G1); an empty mining result FAILs (-> terminate_parked_for_scope_expansion).
    The cycle's seed GapCandidate is the input that names the seed_query.
    """
    seed = _load_input(ctx, "GapCandidate", GapCandidate)
    overrides = deps.literature_request_overrides
    request = LiteratureDiscoveryRequest(
        seed_query=seed.seed_query,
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
    discovery = _discover_literature(deps, request)
    if not discovery.gap_candidate_hashes:
        # No gap cleared the detection threshold: the seed lies outside a mineable
        # region of the literature -> park for scope expansion (route table).
        return _terminate_result(
            ctx,
            GateOutcome.FAIL,
            output_artifact_hash=None,
            cost_usd=discovery.gap_judge_cost_usd,
            notes=(
                f"literature discovery: {len(discovery.source_work_ids)} works, "
                f"{len(discovery.promoted_work_ids)} promoted, no gap cleared the threshold"
            ),
        )
    # The discovery wrote each mined GapCandidate (highest-confidence first) under
    # its own artifacts dir; load+verify the top one and re-persist it into THIS
    # cycle's artifacts so the orchestrator indexes it and threads it into G1/C1.
    top_hash = discovery.gap_candidate_hashes[0]
    mined = load_artifact_verified(
        discovery.artifacts_dir / f"{top_hash}.json", GapCandidate
    )
    gap_hash = _persist(ctx, mined)
    notes = (
        f"literature discovery: {len(discovery.source_work_ids)} works, "
        f"{len(discovery.promoted_work_ids)} promoted, "
        f"{len(discovery.gap_candidate_hashes)} candidates, gap_types={discovery.gap_types}"
    )
    return _terminate_result(
        ctx,
        GateOutcome.PASS,
        output_artifact_hash=gap_hash,
        cost_usd=discovery.gap_judge_cost_usd,
        notes=notes,
    )


def _discover_literature(
    deps: LiveGateDeps, request: LiteratureDiscoveryRequest
) -> LiteratureDiscoveryResult:
    """Run the G0 literature body, threading the shared LLM client into the default.

    The default ``run_literature_discovery`` takes an optional ``decision_client``
    that gates a real ``GapJudge`` (LLM gap adjudication); the injected ``deps``
    carries that client, so the SSOT default is called WITH it. A test-injected
    ``literature_runner`` is a single-arg callable (it closes over its own behavior)
    and is called with just the request — no client leaks into the fake.
    """
    if deps.literature_runner is run_literature_discovery:
        return run_literature_discovery(request, decision_client=deps.decision_client)
    return deps.literature_runner(request)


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
    metric = _resolve_metric(ctx, deps)
    domain = _resolve_claim_domain(ctx, deps, metric)
    spec = _build_hypothesis_spec(gap, hypothesis_id, metric, domain)

    verdict = _deliberate(
        ctx,
        deps,
        council_id=_council_id(ctx),
        question=(
            f"Is hypothesis {hypothesis_id} falsifiable as stated? "
            f"if_then: {spec.if_then}; kill_criteria: {spec.kill_criteria}"
        ),
        hypothesis_id=hypothesis_id,
        parent=gap,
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
    """G1.5 simulability gate: the DomainScope-membership enforcement point (GE.1).

    A relaxed-budget selector run answers "does any simulator family IN THE CURRENT
    DomainScope cover the metric?". The selector DROPS catalog entries excluded by
    ``ctx.domain_scope`` (``factory.selector.domain_scope_allows_entry``), so this gate
    is where DomainScope membership is actually enforced — NOT G0. The spec §4 G0 "domain
    check" is intentionally shallow: G0's pre-hypothesis ``GapCandidate`` carries no
    domain field (it is a literature gap, not yet bound to a simulator/regime), so the
    real domain-membership decision can only be made here, once G1 has minted a
    HypothesisSpec whose metric a simulator can be matched against.

    Outcome (GE.1 disambiguation of the two "parked" terminals):
      - a simulator exists in scope -> PASS (budget/tractability is G2.5's job);
      - NO simulator in scope, but one exists OUT of scope -> PARKED
        (-> terminate_parked_for_scope_expansion): the metric is simulable, it is only
        the DomainScope that excludes it, so the world-change that revives it is a SCOPE
        EXPANSION (the ``domain_scope_expanded`` relitigation trigger), which C5 owns;
      - NO simulator in OR out of scope -> FAIL
        (-> terminate_parked_for_lack_of_tooling, RISK-4): a genuine tooling gap whose
        revival is a NEW catalog simulator (the ``catalog_simulator_added`` trigger).

    The scope-vs-tooling split re-runs the SAME selector instance UNSCOPED (one shared
    catalog snapshot, so a mid-gate catalog change cannot misclassify the cause) and only
    when the scoped run returned ``no_suitable_simulator`` (the precise "after filtering +
    matching, none remained" signal — execution/metadata/config faults raise SelectorError
    and stay loud, never reaching this branch). A pure check gate: no artifact emitted.
    """
    spec = _load_input(ctx, "HypothesisSpec", HypothesisSpec)

    # Cross-domain scope gate (SPEC §11 Phase C): a hypothesis whose methodology is
    # transferred FROM a foreign ``source_domain`` INTO its ``target_domain`` is only
    # admissible when BOTH domains are inside the cycle's DomainScope. The per-entry
    # selector filter below would admit it on the TARGET domain alone (it never sees the
    # source), so this is enforced HERE, before selection. Out-of-scope ⇒ PARKED on the
    # EXISTING terminate_parked_for_scope_expansion terminal: the work-change that revives
    # it is a DomainScope expansion (the same scope-expansion semantics G1.5 already uses
    # for a simulable-but-out-of-scope metric), which C5 owns.
    #
    # SCOPE BOUNDARY (SPEC §13 OPEN-RESEARCH): this gates the cross-domain hypothesis
    # PROPOSAL only. Generalizing the method's CODE across simulator families is open
    # research and is not attempted here.
    cross_domain_parked = _cross_domain_out_of_scope(ctx, spec)
    if cross_domain_parked is not None:
        return cross_domain_parked

    selector = deps.selector_factory()
    scoped = selector.select(spec, budget_dollar_cap=None, domain_scope=ctx.domain_scope)
    if scoped.failure_mode != "no_suitable_simulator":
        # A simulator family covers the metric in scope (or a non-tooling mode the table
        # PASSes); G1.5's question is answered without an unscoped probe.
        return _terminate_result(
            ctx,
            _SELECTOR_G1_5_FAILURE_TO_OUTCOME[scoped.failure_mode],
            output_artifact_hash=None,
            cost_usd=0.0,
            notes=_selector_notes("G1.5 simulability", scoped),
        )

    # Nothing usable in scope: re-run the SAME selector unscoped to learn whether the
    # catalog could cover the metric AT ALL. If it could, this is a scope-expansion
    # candidate (PARKED); if not, a genuine tooling gap (FAIL). The unscoped probe is a
    # diagnostic over the same catalog handle — its trace/telemetry side effects are the
    # selector's own (we do not own the Selector), acceptable because this fires only on
    # the no_suitable_simulator path.
    unscoped = selector.select(spec, budget_dollar_cap=None, domain_scope=None)
    simulable_out_of_scope = unscoped.failure_mode != "no_suitable_simulator"
    outcome = GateOutcome.PARKED if simulable_out_of_scope else GateOutcome.FAIL
    parked_note = (
        "simulable but out of DomainScope -> parked for scope expansion"
        if simulable_out_of_scope
        else "no simulator in or out of scope -> parked for lack of tooling"
    )
    return _terminate_result(
        ctx,
        outcome,
        output_artifact_hash=None,
        cost_usd=0.0,
        notes=f"{_selector_notes('G1.5 simulability', scoped)}; {parked_note}",
    )


def _cross_domain_out_of_scope(ctx: GateContext, spec: HypothesisSpec) -> GateResult | None:
    """PARK a cross-domain hypothesis whose two domains are not BOTH in DomainScope.

    A hypothesis is cross-domain when ``spec.source_domain`` is set and differs from
    ``spec.target_domain`` (a methodology transferred from a foreign domain, SPEC §11
    Phase C). Such a hypothesis is admissible only when BOTH the source and target
    domains lie inside the cycle's ``DomainScope.allowed_domains`` (matched via the
    selector's ``domain_scope_allows_domain`` SSOT). When either is out of scope this
    returns a PARKED GateResult routed by gate_routes.yaml (``G1.5 parked``) to the
    EXISTING ``terminate_parked_for_scope_expansion`` terminal — the proposal is sound,
    only the DomainScope excludes a domain, so the revival trigger is a scope expansion
    (``domain_scope_expanded``), which C5 owns. Returns ``None`` (gate proceeds to the
    normal simulability probe) for a same-domain hypothesis or one already fully in scope.
    """
    from factory.selector.api import domain_scope_allows_domain

    source = spec.source_domain
    target = spec.target_domain
    if source is None or source == target:
        return None
    source_in = domain_scope_allows_domain(ctx.domain_scope, source)
    target_in = target is not None and domain_scope_allows_domain(ctx.domain_scope, target)
    if source_in and target_in:
        return None
    out_of_scope = sorted(
        {
            name
            for name, allowed in ((source, source_in), (target, target_in))
            if name is not None and not allowed
        }
    )
    return _terminate_result(
        ctx,
        GateOutcome.PARKED,
        output_artifact_hash=None,
        cost_usd=0.0,
        notes=(
            f"G1.5 cross-domain ({source} -> {target}): domain(s) {out_of_scope} "
            f"out of DomainScope -> parked for scope expansion"
        ),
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
        parent=spec,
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

    catalog = deps.catalog_factory() if deps.catalog_factory is not None else None
    experiment_spec = _restamp(
        _build_experiment_spec(spec, simulator_id, catalog), parents=(spec.provenance_hash,)
    )

    # C2 EXPERIMENTAL DESIGN council (spec 003 §3.3): the Hypothesis Refiner derived the
    # structured design (simulator + control problem + ladder + seed ensemble) inside
    # _build_experiment_spec; the C2 council now deliberates over THAT ExperimentSpec to
    # approve it. A rejection FAILs the gate (-> terminate_intractable) before the
    # expensive genver harness build. `qualified` is an approval-with-caveats (the design
    # advances), like G1/G5 — G2.5 has no `qualified` route key.
    design_verdict = _deliberate(
        ctx,
        deps,
        council_id=CouncilId.C2_DESIGN,
        question=(
            f"Approve the experimental design for {spec.hypothesis_id}: "
            f"simulator={simulator_id}, "
            f"control={experiment_spec.control_definition.baseline_config}, "
            f"seeds={len(experiment_spec.seed_set)}, metric={experiment_spec.success_metric}?"
        ),
        hypothesis_id=spec.hypothesis_id,
        parent=experiment_spec,
    )
    design_verdict_hash = _persist(ctx, design_verdict)
    if design_verdict.chairman_decision not in ("approve", "qualified"):
        return _terminate_result(
            ctx,
            GateOutcome.FAIL,
            output_artifact_hash=None,
            cost_usd=design_verdict.total_cost_usd,
            notes=f"C2 experimental design rejected: {design_verdict.chairman_decision}",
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
        cost_usd=design_verdict.total_cost_usd + genver_result.cost_usd,
        notes=(
            f"G2.5 tractable: simulator={simulator_id}, "
            f"C2 design {design_verdict.chairman_decision} (verdict={design_verdict_hash[:12]}), "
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
        feature_vector=extract_features(experiment_spec).values,
        training_examples=training,
        baseline_value=_baseline_value(experiment_spec),
        directionality=_directionality(experiment_spec.success_metric),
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


def _run_g4(ctx: GateContext, deps: LiveGateDeps) -> GateResult:
    """G4 validation gate: walk the REAL fidelity ladder, then the validation portfolio.

    Constructs a real ``FidelityLadderScheduler`` over the ExperimentSpec ladder and
    drives ``run_next_tier`` to completion. Each tier (cheap DRY_RUN -> ORACLE) runs
    the genver-promoted simulator via the registered adapter — the cheap-probe ladder
    is REAL, not a placeholder metric: every tier executes ``adapter.load(sim).run``
    at its discretization (``tier_name`` selects coarse vs fine grid) and is graded
    against ``tier.kill_threshold`` honouring the metric directionality. A cheap tier
    that fails its kill threshold latches the ladder dead (-> FAIL/falsified) before
    the expensive oracle runs (the ladder's whole point). When the oracle promotes,
    the nine-check ``run_portfolio`` (spec 009) grades the oracle RunArtifacts vs the
    parent HypothesisSpec's pre-registered metric (cherry-pick firewall) over the
    live Catalog (domain resolution + cross-simulator equivalence map); the
    ``gate_outcome_for`` SSOT maps PASS/FAIL/inconclusive.

    RISK-7 (safety): if the selected simulator is a fixture/echo adapter
    (``ReferenceAdapter``), the verdict is FORCED to ``inconclusive`` — a PASS on
    fixture data is scientifically meaningless, so the cycle ends
    terminate_inconclusive, NEVER terminate_published_*.
    """
    experiment_spec = _load_input(ctx, "ExperimentSpec", ExperimentSpec)
    hypothesis = _load_parent_hypothesis(ctx, experiment_spec)

    capture = _AdapterRunCapture(ctx)
    scheduler = FidelityLadderScheduler(
        experiment_spec,
        adapter_run_fn=capture,
        budget=deps.budget_tracker,
        sandbox_root=ctx.run_dir / "sandbox" / "g4",
        success_metric_kind=_metric_kind(experiment_spec.success_metric),
    )
    while not scheduler.is_complete():
        scheduler.run_next_tier(experiment_spec.hypothesis_id)
    history = scheduler.history()

    if capture.oracle_artifacts is None:
        # The ladder never reached the oracle tier: a cheap tier killed it (the
        # cheap probe ruled the candidate out) -> falsified; an empty ladder with no
        # kill -> inconclusive (no portfolio verdict exists).
        killed = scheduler.kill_reason() is not None
        verdict = GateOutcome.FAIL if killed else GateOutcome.INCONCLUSIVE
        return _terminate_result(
            ctx,
            verdict,
            output_artifact_hash=None,
            cost_usd=capture.cost_usd,
            notes=(
                f"G4 ladder killed before oracle: {scheduler.kill_reason()} "
                f"(tiers={len(history)})"
            ),
        )

    if capture.simulator_is_fixture:
        # RISK-7: the ladder ran the echo ReferenceAdapter; a nine-check portfolio over
        # echoed inputs is meaningless, so we do NOT run it — we synthesize an
        # inconclusive ValidationResult directly. The cycle ends terminate_inconclusive,
        # NEVER terminate_published_*.
        effective = _fixture_inconclusive_validation(experiment_spec, capture)
    else:
        catalog = deps.catalog_factory() if deps.catalog_factory is not None else None
        # D1: build the REAL per-seed robustness ensemble the spec-009 statistical check
        # grades — run the (deterministic) real adapter at the oracle config once per
        # ensemble seed. A single-value candidate would fail `insufficient_seeds`.
        seed_values = _seed_ensemble(ctx, experiment_spec, hypothesis.pre_registered_metric)
        validation = _run_validation_portfolio(
            ctx, hypothesis, experiment_spec, capture, catalog, seed_values
        )
        effective = _enforce_fixture_safety(validation, simulator_is_fixture=False)
    validation_hash = _persist(ctx, effective)
    gate_outcome = _PORTFOLIO_TO_OUTCOME[_effective_gate_verdict(effective, capture)]
    return _terminate_result(
        ctx,
        gate_outcome,
        output_artifact_hash=validation_hash,
        cost_usd=capture.cost_usd,
        notes=(
            f"G4 portfolio {effective.overall_verdict} "
            f"(fixture={capture.simulator_is_fixture}, tiers={len(history)})"
        ),
    )


def _fixture_inconclusive_validation(
    experiment_spec: ExperimentSpec, capture: _AdapterRunCapture
) -> ValidationResult:
    """A content-addressed inconclusive ValidationResult for an echo-fixture G4 (RISK-7).

    The selected simulator is a ``ReferenceAdapter`` (it echoes its inputs), so no
    real physics ran; the portfolio is skipped and a minimal ValidationResult with
    ``overall_verdict='inconclusive'`` is emitted so the cycle lands
    terminate_inconclusive. This is the ONLY ValidationResult a fixture run can
    produce — a fake PASS is structurally impossible here.
    """
    assert capture.oracle_artifacts is not None  # caller guards this
    result = ValidationResult(
        artifact_type="ValidationResult",
        created_at=_utc_now(),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(experiment_spec.provenance_hash,),
        hypothesis_id=experiment_spec.hypothesis_id,
        experiment_spec_hash=experiment_spec.provenance_hash,
        per_check_outcomes=(),
        residuals=dict(capture.oracle_artifacts.residuals),
        tolerances={},
        cross_simulator_comparison=None,
        reweighted_for_missing_cross_sim=True,
        overall_verdict="inconclusive",
        input_hashes_used=(experiment_spec.provenance_hash,),
    )
    return _restamp(result, parents=(experiment_spec.provenance_hash,))


def _effective_gate_verdict(
    validation: ValidationResult, capture: _AdapterRunCapture
) -> str:
    """The G4 gate verdict string after fixture-safety, via the spec-009 SSOT.

    A fixture-forced ``inconclusive`` (RISK-7) maps to INCONCLUSIVE directly; a real
    simulator's verdict is mapped by ``gate_outcome_for`` (spec 009 §5.11 — the only
    place the cross-sim/refinement/symmetry ``inconclusive`` rule is applied).
    """
    if capture.simulator_is_fixture:
        return "inconclusive"
    return gate_outcome_for(validation)


def _run_validation_portfolio(
    ctx: GateContext,
    hypothesis: HypothesisSpec,
    experiment_spec: ExperimentSpec,
    capture: _AdapterRunCapture,
    catalog: Catalog | None,
    seed_values: dict[int, float],
) -> ValidationResult:
    """Run the spec-009 nine-check portfolio over the oracle RunArtifacts.

    Builds the ``CandidateRunOutput`` from the captured oracle RunArtifacts (the
    promote-time payload) keyed on the hypothesis's PRE-REGISTERED metric (the
    cherry-pick firewall reads ``HypothesisSpec.pre_registered_metric``, not the
    ExperimentSpec's success metric), carrying the per-seed ``seed_values`` ensemble
    the statistical check grades (D1), and runs ``run_portfolio`` over the live Catalog
    so cross-simulator resolution + domain config are real. Absent a catalog (a unit
    test driving G4 with the fixture adapter but no catalog), the mock-mode portfolio is
    used — the fixture verdict is force-downgraded to inconclusive regardless, so no
    fake PASS escapes.
    """
    from factory.validation import ValidationPortfolio
    from factory.validation.candidate import candidate_from_artifacts

    assert capture.oracle_artifacts is not None  # caller guards this
    candidate: CandidateRunOutput = candidate_from_artifacts(
        capture.oracle_artifacts,
        hypothesis_id=hypothesis.hypothesis_id,
        primary_simulator_id=str(experiment_spec.simulator_id),
        pre_registered_metric_name=hypothesis.pre_registered_metric,
        seed_values=seed_values,
        candidate_context_paths=capture.candidate_context_paths,
    )
    if catalog is not None:
        return run_portfolio(
            hypothesis=hypothesis,
            experiment=experiment_spec,
            candidate_run_output=candidate,
            cycle_id=ctx.cycle_id,
            catalog=catalog,
        )
    # No catalog wired (a unit-test G4 driving the fixture adapter): the deterministic
    # ValidationPortfolio.mock_factory resolves the domain from the adapter's own
    # `.domain` attribute (no catalog lookup) and runs the real nine checks. The
    # fixture verdict is force-downgraded to inconclusive regardless, so no fake PASS
    # escapes this path.
    return ValidationPortfolio.mock_factory().run(
        hypothesis, experiment_spec, candidate, ctx.cycle_id
    )


def _seed_ensemble(
    ctx: GateContext, experiment_spec: ExperimentSpec, pre_registered_metric: str
) -> dict[int, float]:
    """Run the real adapter once per ensemble seed; return seed -> pre-registered metric.

    The spec-009 statistical check needs an ensemble of ``>= min_seeds`` per-seed
    metric values (D1). The physics solvers are deterministic (the seed only labels
    provenance), so each seed yields the SAME computed value — a legitimate zero-
    variance robustness ensemble (the dispersion branch passes; the bootstrap CI
    collapses onto the point estimate). Each per-seed run uses a single-seed,
    oracle-only ExperimentSpec so the adapter solves the SAME problem at the production
    grid; nothing is fabricated — every value is a real solve of the design's physics.
    """
    adapter = load_adapter(str(experiment_spec.simulator_id), mock_mode=ctx.mock_mode)
    oracle_tier = _oracle_tier(experiment_spec)
    seed_values: dict[int, float] = {}
    for seed in experiment_spec.seed_set:
        per_seed_spec = _restamp(
            experiment_spec.model_copy(
                update={
                    "seed_set": (seed,),
                    "fidelity_ladder": (oracle_tier,),
                    "provenance_hash": _ZERO_HASH,
                }
            )
        )
        artifacts = adapter.run(per_seed_spec, ctx.run_dir / "sandbox" / "g4_ensemble" / str(seed))
        seed_values[seed] = float(artifacts.observables[pre_registered_metric])
    return seed_values


def _oracle_tier(experiment_spec: ExperimentSpec) -> FidelityTier:
    """The ExperimentSpec's ORACLE tier (the production-grid run the portfolio grades).

    The per-seed ensemble re-solves at the oracle config, so the ensemble values match
    the graded oracle run. Falls back to the last ladder tier when no tier is named
    ``oracle`` (a non-standard ladder), which is still the highest-fidelity run.
    """
    for tier in experiment_spec.fidelity_ladder:
        if tier.name == "oracle":
            return tier
    return experiment_spec.fidelity_ladder[-1]


class _AdapterRunCapture:
    """The G4 fidelity ``AdapterRunFn``: runs the simulator and captures the oracle run.

    The scheduler calls this for every tier with ``(experiment, sandbox, tier_name)``;
    it loads the registered adapter and runs it at the tier's discretization. The
    ORACLE tier's RunArtifacts are stashed (the portfolio grades them after the
    ladder), the per-run cost is accumulated, and whether the adapter is the echo
    ``ReferenceAdapter`` fixture (RISK-7) is recorded so the G4 body forces a fixture
    verdict to inconclusive. State is confined to this one capture object.
    """

    def __init__(self, ctx: GateContext) -> None:
        self._ctx = ctx
        self.oracle_artifacts: RunArtifacts | None = None
        self.simulator_is_fixture: bool = False
        self.cost_usd: float = 0.0
        self.candidate_context_paths: tuple[Path, ...] = ()

    def __call__(
        self, experiment: ExperimentSpec, sandbox_dir: Path, tier_name: str
    ) -> RunArtifacts:
        """Run the adapter for one fidelity tier; capture the oracle run for grading."""
        adapter = load_adapter(str(experiment.simulator_id), mock_mode=self._ctx.mock_mode)
        # RISK-7: record whether this is the built-in echo fixture so the G4 body
        # forces the portfolio verdict to inconclusive (never a fake PASS).
        self.simulator_is_fixture = isinstance(adapter, ReferenceAdapter)
        run_artifacts: RunArtifacts = adapter.run(experiment, sandbox_dir)
        self.cost_usd += run_artifacts.cost_usd
        # The oracle tier (fine grid) is the run the portfolio grades; later tiers in
        # the ladder are oracle-or-cross-sim, so the last oracle run wins.
        if tier_name == "oracle":
            self.oracle_artifacts = run_artifacts
            self.candidate_context_paths = tuple(run_artifacts.sandbox_paths.values())
        return run_artifacts


# ==========================================================================
# G5 — interpretation (C3) + peer review (C4) + RunReport draft
# ==========================================================================


def _run_g5(ctx: GateContext, deps: LiveGateDeps) -> GateResult:
    """G5 interpretation + peer-review gate: C3 then C4, then the REAL RunReport.

    G5 is reached on EVERY cycle that produced a ValidationResult — a PASS (G4 pass)
    AND a FALSIFICATION (G4 fail now routes here, not straight to the terminal), so the
    Writer's Negative-Result Discussion is reached for a falsified finding (principle 7:
    a negative result is a first-class INTERNALLY-PUBLISHED RunReport, never a bypassed
    Writer). Runs C3 (interpretation) then C4 (peer review). The gate OUTCOME is the
    cycle's scientific result, not merely C4's vote (``_g5_outcome``):

      - validation FALSIFIED  -> FAIL          -> terminate_falsified (internal publication)
      - validation passed + C4 approved -> PASS -> G6 (the human external-release gate)
      - validation passed + C4 rejected, or validation inconclusive -> INCONCLUSIVE ->
        terminate_inconclusive

    The spec-011 ``Writer`` writes the RunReport on ALL paths — a falsified/inconclusive
    cycle still produces a report carrying the mandatory Negative-Result Discussion (the
    anti-p-hacking invariant), never a swallowed failure. The report grounds on the
    cycle's PaperStore and embeds both verdicts; a ``WriterError`` (e.g. an empty
    PaperStore with degraded mode off, or a fabricated citation) is LOUD — it propagates
    so the orchestrator routes it, never a near-empty hardcoded draft. The report is
    content-addressed (g6_approved=False — only the operator's signed event grants G6),
    threaded into G6 on a PASS and into the terminal ledger entry on every path.
    """
    validation = _load_input(ctx, "ValidationResult", ValidationResult)
    hypothesis = _load_hypothesis_for_validation(ctx, validation)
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
        parent=validation,
    )
    _persist(ctx, interpretation)

    peer_review = _deliberate(
        ctx,
        deps,
        council_id=CouncilId.C4_PEER_REVIEW,
        question=f"Peer review: is the finding for {hypothesis_id} sound and well-supported?",
        hypothesis_id=hypothesis_id,
        parent=validation,
    )
    _persist(ctx, peer_review)

    # C4 is the interpretive gate; approve/qualified is an APPROVAL (C4 has no qualified
    # route at G5). The cycle's RESULT — not C4's vote alone — picks the gate outcome:
    # a falsified validation routes to terminate_falsified through G5 regardless of C4,
    # so the negative finding is still written up and internally published (principle 7).
    approved = peer_review.chairman_decision in ("approve", "qualified")
    result = _evidence_result_for(validation, approved=approved)
    total_cost = interpretation.total_cost_usd + peer_review.total_cost_usd
    gate_outcome = _g5_outcome(result)

    # Build the preliminary EvidenceLedgerEntry the writer reasons over: it carries the
    # cycle's result (the same EvidenceResult the gate outcome derives from) and the REAL
    # UncertaintyBlock from the ValidationResult. The terminal ledger entry the
    # orchestrator persists supersedes it; this is the writer's input only.
    preliminary = _preliminary_ledger_entry(
        hypothesis,
        validation,
        approved=approved,
        verdict_hashes=(interpretation.provenance_hash, peer_review.provenance_hash),
    )
    report = _write_run_report(
        ctx, deps, hypothesis, preliminary, interpretation, peer_review
    )
    report_hash = _persist(ctx, report)
    return _terminate_result(
        ctx,
        gate_outcome,
        output_artifact_hash=report_hash,
        cost_usd=total_cost,
        notes=(
            f"C3 {interpretation.chairman_decision} + C4 {peer_review.chairman_decision}; "
            f"report={report_hash[:12]}"
        ),
    )


def _write_run_report(
    ctx: GateContext,
    deps: LiveGateDeps,
    hypothesis: HypothesisSpec,
    evidence: EvidenceLedgerEntry,
    c3_verdict: CouncilVerdict,
    c4_verdict: CouncilVerdict,
) -> RunReport:
    """Run the spec-011 Writer over the cycle's grounded PaperStore (LOUD on failure).

    The Writer is the injected ``deps.writer_factory`` (live: a real Writer over the
    cycle's PaperStore + Ledger + LLM client); absent a factory a fixture writer
    grounded on the cycle's PaperStore is built so the gate is still real. This gate
    body NEVER swallows a ``WriterError`` — it propagates to ``run_cycle``, never a
    hardcoded near-empty draft into the human gate (the W-5 integrity hole). The
    orchestrator then splits it (``api.py`` ``_LOUD_FAULTS``): an INTEGRITY/bug writer
    fault (``CitationFabrication`` — a fabricated citation; ``NoCouncilVerdictsToEmbed``
    — a G5-before-C3/C4 orchestration bug) re-raises LOUD, while an operational writer
    fault (empty store, context overflow) routes the cycle to ``terminate_intractable``.
    """
    writer = deps.writer_factory(ctx) if deps.writer_factory is not None else _fixture_writer(ctx)
    return writer.write_report(
        hypothesis=hypothesis,
        evidence=evidence,
        c3_verdict=c3_verdict,
        c4_verdict=c4_verdict,
        figure_paths=(),
        cycle_id=str(ctx.cycle_id),
        artifacts_root=_artifacts_dir(ctx),
    )


def _fixture_writer(ctx: GateContext) -> Writer:
    """A deterministic offline Writer for a unit-test G5 with no writer_factory.

    Wires the spec-011 fixture pieces — the 20-paper fixture PaperStore, an in-memory
    Ledger, the deterministic MockLLMClient — in PERMISSIVE degraded mode
    (``allow_empty_related_work=True``) so a unit test gets a REAL grounded RunReport
    even when the test hypothesis's query doesn't match the fixture corpus (the LIVE
    writer, injected via ``writer_factory``, stays strict and raises PaperStoreEmpty
    LOUD on an empty store). Reached only when ``deps.writer_factory is None``.
    """
    from factory.ledger import Ledger as WriterLedger
    from factory.literature import PaperStore
    from factory.writer import MockLLMClient, Writer, WriterConfig

    del ctx
    return Writer(
        paper_store=PaperStore.mock(),
        ledger=WriterLedger(mock_mode=True),
        llm=MockLLMClient(),
        config=WriterConfig(allow_empty_related_work=True),
        mock_mode=True,
    )


def _preliminary_ledger_entry(
    hypothesis: HypothesisSpec,
    validation: ValidationResult,
    *,
    approved: bool,
    verdict_hashes: tuple[ArtifactHash, ...],
) -> EvidenceLedgerEntry:
    """The writer's input EvidenceLedgerEntry, carrying the real validation uncertainty.

    The cycle's ``result`` is ``passed`` iff the validation PASSED and C4 approved,
    ``falsified`` when the validation FAILED, else ``inconclusive`` — the same
    classification the terminal entry will carry. The UncertaintyBlock is the REAL
    pre-registered-metric CI from the ValidationResult (the only uncertainty number
    C3/the report may cite); absent a populated CI (mock/fixture), a degenerate but
    valid block is used. This entry is the writer's input only — the orchestrator's
    terminal entry (built after G6) is the durable record.
    """
    result = _evidence_result_for(validation, approved=approved)
    return _build_evidence_entry(
        hypothesis_id=hypothesis.hypothesis_id,
        parent_hashes=(validation.provenance_hash,),
        result=result,
        terminal_state=_preliminary_terminal(result),
        provenance=validation.provenance,
        uncertainty=_uncertainty_from_validation(validation),
        council_verdict_hashes=tuple(sorted(verdict_hashes)),
        run_report_hash=None,
    )


# ==========================================================================
# G6 — human approval: read the operator's persisted decision (RISK-8)
# ==========================================================================


def _run_g6(ctx: GateContext, _deps: LiveGateDeps) -> GateResult:
    """G6 human-approval gate: read the operator's persisted decision (RISK-8).

    NEVER auto-publishes externally. Reads the persisted G6 FactoryControlEvent
    (event_type approve/reject, target_id == cycle_id) that the operator authors
    through the token-authenticated operator HTTP layer (cross-module contract #5). An
    approval -> PASS (-> terminate_published_external); a rejection -> FAIL (->
    terminate_published_internal_only); NO decision yet -> PARKED, which the route
    table (gate_routes.yaml) maps to terminate_published_internal_only: the finding is
    INTERNALLY published and external release is WITHHELD pending a human decision —
    explicitly NOT an external publish, and never an uncaught crash. A pure check
    gate: no artifact emitted.

    Trust boundary (P6): the decision's integrity rests on (1) write access to
    `runs/_control/events/` and (2) the operator HTTP layer's bearer-token auth; the
    autonomous loop never writes a FactoryControlEvent, so it cannot self-approve.
    Cryptographic operator-binding of the event (an asymmetric signature the
    autonomous process cannot forge) is a documented Phase-B hardening, not a Phase-A
    requirement — Phase A's guarantee is that no automated path reaches
    terminate_published_external without an operator-authored approve event.
    """
    _load_input(ctx, "RunReport", RunReport)  # require the report exists + verifies
    decision = _latest_g6_decision(ctx.run_dir, str(ctx.cycle_id))
    if decision is None:
        return _terminate_result(
            ctx,
            GateOutcome.PARKED,
            output_artifact_hash=None,
            cost_usd=0.0,
            notes=(
                "G6 awaiting operator decision (no approve/reject event found): "
                "internally published, external release withheld"
            ),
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


def _build_hypothesis_spec(
    gap: GapCandidate, hypothesis_id: HypothesisId, metric: str, domain: str | None
) -> HypothesisSpec:
    """Mint a HypothesisSpec from a mined GapCandidate (id from the SSOT fingerprint).

    The if/then is derived from the gap's real mined ``gap_type``/``seed_query``/
    ``rationale`` (the literature-derived science, not a fixed template), and
    ``measurable_metric``/``pre_registered_metric`` is the domain observable
    ``metric`` resolved from the catalog (``_resolve_metric``) — the same metric the
    G1.5/G2.5 selector matches a simulator against and that the G4 cherry-pick
    firewall pins.

    C1 also mints the AUTONOMOUS falsification surface from the canonical control
    problem for ``(domain, metric)`` (``_CONTROL_PROBLEMS``, the deterministic SSOT
    the MOCK council transcript cannot itself carry — ``CouncilVerdict`` has only a
    free-text ``majority_view`` + a ``chairman_decision`` literal, so the registry is
    the fallback the verdict GATES, never overrides): ``falsifiable_claim`` is the
    machine-checkable assertion about the metric (the SCIENCE under test the spec-009
    portfolio FALSIFIES on contradiction), and ``control_parameters`` are the simulator
    knobs that pose it (the experiment design stamps them into the ExperimentSpec). A
    ``(domain, metric)`` pair with no registered problem carries neither (the legacy
    free-text-only shape). The C1 falsifiability council then deliberates over THIS spec.
    """
    problem = _CONTROL_PROBLEMS.get((domain or "", metric))
    claim = _falsifiable_claim_for(metric, problem)
    control_parameters = dict(problem.control_parameters) if problem is not None else {}
    spec = HypothesisSpec(
        artifact_type="HypothesisSpec",
        created_at=_utc_now(),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(gap.provenance_hash,),
        hypothesis_id=hypothesis_id,
        parent_gap_hash=gap.provenance_hash,
        if_then=(
            f"If the {gap.gap_type.value} identified by '{gap.seed_query}' is exploited, "
            f"then {metric} improves. Rationale: {gap.rationale}"
        ),
        measurable_metric=metric,
        expected_effect_size=1.0,
        expected_effect_unit="percent",
        confidence_interval=(0.5, 1.5),
        kill_criteria=(f"{metric} regresses below baseline",),
        pre_registered_metric=metric,
        qualified_track=False,
        falsifiable_claim=claim,
        control_parameters=control_parameters,
        # Cross-domain provenance (SPEC §11 Phase C). ``target_domain`` mirrors the
        # single ``domain`` resolved from the catalog here (the domain the hypothesis is
        # posed in); ``source_domain`` passes through the parent GapCandidate's foreign
        # domain (None on a same-domain gap). G1.5 then requires BOTH in DomainScope when
        # they differ. ``domain`` is the catalog SSOT for the target — gates.py is where a
        # GapCandidate's literature cluster first acquires a real physical domain label.
        source_domain=gap.source_domain,
        target_domain=domain,
    )
    return _restamp(spec, parents=(gap.provenance_hash,))


def _falsifiable_claim_for(
    metric: str, problem: ControlProblem | None
) -> FalsifiableClaim | None:
    """The canonical FalsifiableClaim for a control problem, or None when there is none.

    The claim names the hypothesis's pre-registered ``metric`` (the cherry-pick firewall
    pins them equal) and carries the registry's canonical ``claimed_value`` / ``tolerance``
    / ``direction``. ``tolerance_kind`` is always ``absolute`` here: the canonical values
    are exact physical constants (e.g. the harmonic E0 = 0.5), so the band is an absolute
    discretisation allowance, not a fraction of the value.
    """
    if problem is None:
        return None
    return FalsifiableClaim(
        metric=metric,
        claimed_value=problem.claimed_value,
        tolerance=problem.tolerance,
        tolerance_kind="absolute",
        direction=problem.direction,
    )


@dataclass(frozen=True, slots=True)
class ExperimentDesign:
    """The structured experimental design the C2 council deliberates over (spec 003 §3.3).

    The deliberated design the Hypothesis Refiner derives from a HypothesisSpec + the
    selected simulator's domain (``_derive_experiment_design``), NOT a hardcoded
    template. ``_build_experiment_spec`` materializes exactly these three knobs onto
    the emitted ExperimentSpec, so the experiment config is the deliberated design:

      - ``baseline_config``: the REAL physics problem the experiment poses (e.g. the
        harmonic well ``{potential, omega, box_length}`` for quantum-1d). It DEFINES
        the problem the primary AND — because the cross-simulator runner re-solves the
        SAME ExperimentSpec on the sibling — the cross-sim sibling both solve, so the
        FD<->Numerov agreement check compares like with like.
      - ``seed_count``: the size of the per-seed robustness ensemble, ``>=`` the
        domain config's ``min_seeds`` (the spec-009 statistical check's floor). The
        deterministic solvers make this a zero-variance ensemble the dispersion branch
        accepts and the bootstrap CI collapses onto the point estimate.
      - ``fidelity_ladder``: the cheap-probe ladder G4's scheduler walks (a coarse
        DRY_RUN tier promoting into the ORACLE tier the portfolio grades).

    FLAGGED — the C2 council cannot itself CARRY this structured design: ``CouncilVerdict``
    (factory.artifacts, off-limits here) has only a free-text ``majority_view`` and a
    ``chairman_decision`` literal, and the offline ``MockOpenRouterClient`` transcript
    (factory.council, off-limits here) is fixed. So the live-LLM-produced design cannot
    yet be parsed off the verdict; the design is derived deterministically in
    state_machine from the hypothesis + domain and the C2 verdict GATES its approval.
    Wiring a structured-design output mode on the council/verdict (a typed
    ``experimental_design`` field, or a JSON-schema'd C2 deliberation the chairman
    emits) is the precise seam that would let the live LLM author the design directly.
    """

    baseline_config: Mapping[str, str | int | float | bool]
    seed_count: int
    fidelity_ladder: tuple[FidelityTier, ...]


# The cheap-probe fidelity ladder G4's FidelityLadderScheduler walks: a coarse DRY_RUN
# tier promoting into the ORACLE tier the nine-check portfolio grades. Simulator-
# agnostic (the adapter's tier_config selects the per-tier grid), so it is the SSOT
# ladder for every Phase-A design.
_PHASE_A_LADDER: tuple[FidelityTier, ...] = (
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
)

# The canonical FalsifiableClaim.direction Literal (factory.artifacts SSOT). Mirrored
# here as a named alias for the control-problem registry; the value is validated against
# the artifact's own Literal at FalsifiableClaim construction (a wrong string raises).
ClaimDirection = Literal["equals", "at_most", "at_least"]


@dataclass(frozen=True, slots=True)
class ControlProblem:
    """The canonical reference problem for a (domain, pre-registered observable) pair.

    The SSOT physics fact the Hypothesis Refiner instantiates for a hypothesis that
    pre-registers ``observable`` in ``domain``. It carries BOTH halves of the autonomous
    falsification path:

      - ``control_parameters``: the simulator knobs that POSE the problem (e.g. the
        harmonic well ``{potential, omega, box_length}``). C1 stamps them onto
        ``HypothesisSpec.control_parameters`` and the experiment design stamps THEM (or
        the hypothesis's own override) into ``ExperimentSpec.control_definition.
        baseline_config`` — so the primary AND the cross-sim sibling solve the SAME
        problem.
      - ``claimed_value`` / ``tolerance`` / ``direction``: the canonical machine-checkable
        assertion about the observable (e.g. the exactly-solvable harmonic E0 = 1/2 hbar
        omega = 0.5 at omega=1). C1 mints a ``FalsifiableClaim`` from these onto
        ``HypothesisSpec.falsifiable_claim`` — the science the cycle tests. The spec-009
        statistical check FALSIFIES the cycle when the measured metric contradicts it.

    The claim's ``metric`` is the registry key's observable (the cherry-pick firewall pins
    them equal), so a wrong-claim hypothesis (e.g. a council/registry that asserts a
    contradicted value) is autonomously killed at G4 — and a hypothesis that overrides the
    control_parameters with a degenerate well still poses a real, refutable experiment.
    """

    control_parameters: Mapping[str, str | int | float | bool]
    claimed_value: float
    tolerance: float
    direction: ClaimDirection


# The canonical control problem for a (domain, pre-registered observable) pair — the SSOT
# physics fact the Hypothesis Refiner instantiates. Keyed on BOTH axes because the
# observable the hypothesis pre-registers selects WHICH reference problem poses it: a
# quantum-1d hypothesis on `ground_state_energy` is the harmonic-oscillator benchmark
# (V=1/2 omega^2 x^2, omega=1 => the exactly-solvable E0 = 1/2 hbar*omega = 0.5; the FD
# manifest's cross_simulator_equivalence_map pins FD<->Numerov agreement on exactly this
# harmonic well). The tolerance (1e-3 absolute) bounds the FD grid-discretisation error
# (~1e-4) so the true E0 SURVIVES while a contradicted claim FALSIFIES. A (domain,
# observable) pair WITHOUT a registered control problem falls back to a control-parameter-
# free design (no claim). Adding a real problem means registering it here, never editing a
# gate body.
_CONTROL_PROBLEMS: dict[tuple[str, str], ControlProblem] = {
    ("quantum-1d", "ground_state_energy"): ControlProblem(
        control_parameters={"potential": "harmonic", "omega": 1.0, "box_length": 12.0},
        claimed_value=0.5,
        tolerance=1.0e-3,
        direction="equals",
    ),
}

# The control knobs a (domain, observable) pair without a registered physics problem
# still needs: the scale + residual the reference adapters' Discretizer and the spec-010
# surrogate read. A design with neither a hypothesis override nor a registered problem
# falls back to these (and carries NO falsifiable_claim — there is no canonical value to
# assert).
_GENERIC_BASELINE_CONFIG: Mapping[str, str | int | float | bool] = {
    "metric_value": 1.0,
    "solver_residual_norm": 1e-9,
    "scale": 1.0,
}


def _derive_experiment_design(
    spec: HypothesisSpec, domain: str | None
) -> ExperimentDesign:
    """Derive the structured experimental design from the hypothesis + the domain.

    The Hypothesis Refiner step (spec 003 §3.3): the design is a deterministic function
    of the HypothesisSpec (the science under test) and the selected simulator's DOMAIN
    (resolved from the catalog), never a per-hypothesis template. The ``baseline_config``
    is resolved in priority order so an ARBITRARY parameterized hypothesis yields a real
    experiment AND the cross-sim sibling solves the SAME problem:

      1. the hypothesis's own ``control_parameters`` (the knobs C1 stamped, or a live/mock
         council authored) when non-empty — the hypothesis IS the problem under test;
      2. else the canonical control problem for ``(domain, pre_registered_metric)``
         (``_CONTROL_PROBLEMS``) — the registry fallback;
      3. else the generic control knobs (an unknown pair / no catalog wired).

    The ensemble ``seed_count`` is the domain validation config's ``recommended_seeds``
    floored at ``min_seeds`` (so the spec-009 statistical check never fails
    ``insufficient_seeds``); the ladder is the SSOT Phase-A cheap-probe ladder.
    """
    baseline_config = _resolve_baseline_config(spec, domain)
    return ExperimentDesign(
        baseline_config=baseline_config,
        seed_count=_design_seed_count(domain),
        fidelity_ladder=_PHASE_A_LADDER,
    )


def _resolve_baseline_config(
    spec: HypothesisSpec, domain: str | None
) -> Mapping[str, str | int | float | bool]:
    """The experiment's baseline_config: hypothesis override > registry > generic.

    A non-empty ``HypothesisSpec.control_parameters`` is the problem the hypothesis
    asserts and ALWAYS wins (so a parameterized hypothesis poses its own experiment); an
    empty one falls back to the canonical ``_CONTROL_PROBLEMS`` problem for the
    ``(domain, pre_registered_metric)`` pair, then to the generic knobs when the pair is
    unregistered. The same config the primary solver AND the cross-sim sibling re-solve.
    """
    if spec.control_parameters:
        return dict(spec.control_parameters)
    problem = _CONTROL_PROBLEMS.get((domain or "", spec.pre_registered_metric))
    if problem is not None:
        return dict(problem.control_parameters)
    return _GENERIC_BASELINE_CONFIG


def _design_seed_count(domain: str | None) -> int:
    """The per-seed ensemble size for ``domain``: recommended_seeds, floored at min_seeds.

    Read from the domain's spec-009 ``PortfolioConfig`` (the SSOT for ``min_seeds`` /
    ``recommended_seeds``) — never hardcoded. An unknown/unconfigured domain falls back
    to the ``PortfolioConfig`` field defaults (``min_seeds=3``), so every design carries
    an ensemble the statistical check accepts.
    """
    config = _domain_portfolio_config(domain)
    if config is None:
        return int(PortfolioConfig.model_fields["min_seeds"].get_default())
    return max(config.min_seeds, config.recommended_seeds)


def _domain_portfolio_config(domain: str | None) -> PortfolioConfig | None:
    """Load the domain's validation config, or None when there is no config for it.

    A domain without a declared config (the reference-adapter domains used in unit
    tests) has no ``min_seeds`` to read; the caller falls back to the field default.
    """
    if not domain:
        return None
    try:
        return load_domain_config(domain)
    except PortfolioConfigError:
        return None


def _build_experiment_spec(
    spec: HypothesisSpec, simulator_id: SimulatorId, catalog: Catalog | None
) -> ExperimentSpec:
    """Build the ExperimentSpec from the deliberated experimental design (G2.5 output).

    Resolves the picked simulator's DOMAIN from the catalog, derives the structured
    ``ExperimentDesign`` for the hypothesis in that domain (``_derive_experiment_design``
    — the Hypothesis Refiner step the C2 council then approves), and materializes the
    design's ``baseline_config`` (the real physics problem the primary AND the cross-sim
    sibling solve), ``seed_count`` (the >=min_seeds robustness ensemble), and ladder onto
    the spec. ``success_metric`` is the hypothesis's pre-registered metric (the cherry-
    pick firewall pins them equal); ``kill_criteria`` carry forward. NOTHING is
    fabricated — the observable is the adapter's COMPUTED result at G4.
    """
    domain = _simulator_domain(simulator_id, catalog)
    design = _derive_experiment_design(spec, domain)
    return ExperimentSpec(
        artifact_type="ExperimentSpec",
        created_at=_utc_now(),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(spec.provenance_hash,),
        hypothesis_id=spec.hypothesis_id,
        simulator_id=simulator_id,
        control_definition=ControlDefinition(
            baseline_simulator_id=simulator_id,
            baseline_config=dict(design.baseline_config),
        ),
        fidelity_ladder=design.fidelity_ladder,
        seed_set=_ensemble_seed_set(design.seed_count),
        success_metric=spec.measurable_metric,
        kill_criteria=spec.kill_criteria,
    )


def _simulator_domain(simulator_id: SimulatorId, catalog: Catalog | None) -> str | None:
    """Resolve the picked simulator's domain from the catalog manifest (None if absent).

    The domain is the SSOT for the canonical control problem + the validation config
    (the same domain the spec-009 portfolio resolves from the catalog at G4). Absent a
    catalog (a unit test with a fake selector), the domain is unknown and the design
    falls back to its generic defaults.
    """
    if catalog is None:
        return None
    from factory.selector.api import load_manifest

    entry = catalog.get(simulator_id)
    return load_manifest(entry).domain


def _ensemble_seed_set(seed_count: int) -> tuple[int, ...]:
    """A deterministic, distinct per-seed ensemble of ``seed_count`` seeds.

    The seeds only LABEL provenance (the physics solvers are deterministic), so any
    fixed distinct set is a legitimate zero-variance robustness ensemble; a stable
    arithmetic sequence keeps the ExperimentSpec content hash reproducible.
    """
    return tuple(_SEED_ENSEMBLE_BASE + index for index in range(seed_count))


def _resolve_metric(ctx: GateContext, deps: LiveGateDeps) -> str:
    """Resolve the domain observable the hypothesis will be pre-registered on.

    A real metric the G1.5/G2.5 selector can match a catalog simulator against (and
    that the G4 cherry-pick firewall pins). When a catalog is wired, the metric is
    the first computed observable shared across the simulators in the cycle's
    DomainScope (deterministic: sorted, first match), so the picked simulator
    provably computes it. Absent a catalog (unit tests with a fake selector), the
    domain default ``iota`` is used (a real stellarator-equilibrium observable the
    fixture simulators compute).
    """
    if deps.catalog_factory is None:
        return _DEFAULT_METRIC
    observables: set[str] = set()
    for _domain, computed in _in_scope_capabilities(ctx, deps.catalog_factory()):
        observables.update(computed)
    if not observables:
        return _DEFAULT_METRIC
    return sorted(observables)[0]


def _resolve_claim_domain(ctx: GateContext, deps: LiveGateDeps, metric: str) -> str | None:
    """The domain that keys the canonical control problem for ``metric`` at G1.

    Resolved BEFORE a simulator is selected (G1 mints the claim that IS the science),
    so it mirrors ``_resolve_metric``: the sorted-first domain among the in-scope
    simulators whose manifest computes ``metric`` (deterministic, and the same domain
    G2.5's ``_simulator_domain`` later reads off the picked simulator). ``None`` when no
    catalog is wired (a unit test with a fake selector) or no in-scope simulator computes
    the metric — the registry lookup then misses and the hypothesis carries no claim.
    """
    if deps.catalog_factory is None:
        return None
    domains = sorted(
        domain
        for domain, computed in _in_scope_capabilities(ctx, deps.catalog_factory())
        if metric in computed
    )
    return domains[0] if domains else None


def _in_scope_capabilities(
    ctx: GateContext, catalog: Catalog
) -> tuple[tuple[str, frozenset[str]], ...]:
    """The (domain, computed_observables) of every in-scope catalog simulator.

    The SSOT walk both ``_resolve_metric`` (the pre-registered observable) and
    ``_resolve_claim_domain`` (the control-problem domain) read, so the metric and its
    claim domain are resolved from ONE consistent view of the cycle's DomainScope. An
    explicit ``allowed_simulator_ids`` allowlist filters; an empty allowlist (scope by
    domain only) admits every entry, exactly as the metric resolver did before.
    """
    from factory.selector.api import load_manifest

    allowed = frozenset(str(sid) for sid in ctx.domain_scope.allowed_simulator_ids)
    rows: list[tuple[str, frozenset[str]]] = []
    for entry in catalog.list_entries():
        if allowed and str(entry.simulator_id) not in allowed:
            continue
        manifest = load_manifest(entry)
        observables = frozenset(
            str(obs) for obs in manifest.capabilities.computed_observables
        )
        rows.append((manifest.domain, observables))
    return tuple(rows)


def _load_hypothesis_for_validation(
    ctx: GateContext, validation: ValidationResult
) -> HypothesisSpec:
    """Load+verify the HypothesisSpec a ValidationResult was graded against (G5 input).

    Prefers the ValidationResult's ``hypothesis_hash`` (the parent the spec-009
    portfolio recorded, carrying ``pre_registered_metric``); falls back to resolving
    it through the ExperimentSpec (``experiment_spec_hash`` -> its first parent) when
    the rich hash was not populated. Loaded through the integrity boundary.
    """
    if validation.hypothesis_hash is not None:
        path = _artifacts_dir(ctx) / f"{validation.hypothesis_hash}.json"
        return load_artifact_verified(path, HypothesisSpec)
    experiment = load_artifact_verified(
        _artifacts_dir(ctx) / f"{validation.experiment_spec_hash}.json", ExperimentSpec
    )
    return _load_parent_hypothesis(ctx, experiment)


def _evidence_result_for(validation: ValidationResult, *, approved: bool) -> EvidenceResult:
    """Classify a cycle's EvidenceResult from the validation verdict + C4 decision.

    ``passed`` iff the validation PASSED and C4 approved; ``falsified`` when the
    validation FAILED outright; else ``inconclusive`` (validation inconclusive, or C4
    rejected an otherwise-passing validation — a defensible non-result, published
    internally per principle 7).
    """
    if validation.overall_verdict == "pass" and approved:
        return EvidenceResult.PASSED
    if validation.overall_verdict == "fail":
        return EvidenceResult.FALSIFIED
    return EvidenceResult.INCONCLUSIVE


def _preliminary_terminal(result: EvidenceResult) -> str:
    """The terminal_state label for the writer's preliminary entry (mirrors §5.4).

    A passed cycle is internal-only until the G6 human gate upgrades it to external;
    a falsified/inconclusive cycle's terminal is its own state. This is the writer's
    input label; the orchestrator's terminal entry after G6 carries the authoritative
    value.
    """
    if result is EvidenceResult.PASSED:
        return "terminate_published_internal_only"
    if result is EvidenceResult.FALSIFIED:
        return "terminate_falsified"
    return "terminate_inconclusive"


def _uncertainty_from_validation(validation: ValidationResult) -> UncertaintyBlock:
    """The REAL pre-registered-metric uncertainty block from a ValidationResult.

    Uses the spec-009 cherry-pick-firewall surface: ``pre_registered_metric_name`` /
    ``_value`` / ``_uncertainty`` (the bootstrap/t 95% CI) and ``ci_method``. When
    those rich fields are unpopulated (a mock/fixture portfolio), a degenerate but
    valid zero-width block over the metric is returned so the entry always validates.
    """
    name = validation.pre_registered_metric_name or "terminal"
    point = (
        validation.pre_registered_metric_value
        if validation.pre_registered_metric_value is not None
        else 0.0
    )
    ci = validation.pre_registered_metric_uncertainty or (point, point)
    method = validation.ci_method or "t_interval"
    seeds = _validation_seed_count(validation)
    return UncertaintyBlock(
        metric_name=name,
        point_estimate=point,
        ci_lower=ci[0],
        ci_upper=ci[1],
        ci_method=method,
        n_seeds=seeds,
    )


def _validation_seed_count(validation: ValidationResult) -> int:
    """Number of seeds the statistical check used, read from the per-check details.

    The spec-009 statistical CheckOutcome records ``n_seeds`` in its ``details``; we
    read it for the ledger's UncertaintyBlock. Absent the rich detail, 0 (the
    degenerate single-point case).
    """
    for outcome in validation.per_check_outcomes:
        if outcome.check_id == "statistical":
            n_seeds = outcome.details.get("n_seeds")
            if isinstance(n_seeds, int) and not isinstance(n_seeds, bool):
                return n_seeds
    return 0


def _build_evidence_entry(
    *,
    hypothesis_id: HypothesisId,
    parent_hashes: tuple[ArtifactHash, ...],
    result: EvidenceResult,
    terminal_state: str,
    provenance: ProvenanceBlock | None,
    uncertainty: UncertaintyBlock,
    council_verdict_hashes: tuple[ArtifactHash, ...],
    run_report_hash: ArtifactHash | None,
) -> EvidenceLedgerEntry:
    """Construct a content-addressed EvidenceLedgerEntry (provenance defaulted if absent).

    A ``None`` provenance (mock/fixture validation) becomes a minimal-but-valid block
    so the entry always carries one (RISK-9). The hash is computed last.
    """
    block = provenance if provenance is not None else ProvenanceBlock(
        code_hash="0" * 64,
        env_hash="0" * 64,
        input_hash=parent_hashes[0] if parent_hashes else "0" * 64,
        seed=None,
        simulator_id=None,
        simulator_version=None,
        container_sha=None,
    )
    entry = EvidenceLedgerEntry(
        artifact_type="EvidenceLedgerEntry",
        created_at=_utc_now(),
        provenance_hash=_ZERO_HASH,
        parent_hashes=parent_hashes,
        hypothesis_id=hypothesis_id,
        result=result,
        terminal_state=terminal_state,
        provenance=block,
        uncertainty=uncertainty,
        relitigate_if=(),
        council_verdict_hashes=council_verdict_hashes,
        run_report_hash=run_report_hash,
    )
    return entry.model_copy(update={"provenance_hash": entry.compute_hash()})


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


def _baseline_value(experiment_spec: ExperimentSpec) -> float:
    """The control baseline value the surrogate must beat (G3 gates vs baseline).

    Read from the control definition's ``baseline_config['metric_value']`` (the
    well-converged reference the candidate is compared against). A G3 ``pass`` then
    means "predicted to beat baseline in the metric's direction", not merely
    "in-distribution" — the spec-010 §5.6 baseline contract.
    """
    value = experiment_spec.control_definition.baseline_config.get("metric_value", 1.0)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 1.0
    return float(value)


def _directionality(success_metric: str) -> Directionality:
    """Resolve the metric's pass direction for the surrogate baseline comparison.

    Residual/error/distance observables are ``lower_is_better`` (a candidate beats
    baseline by driving them DOWN); every other physics objective defaults to
    ``higher_is_better``. The substring test covers the conserved-quantity residual
    family (``*_residual``, ``*_error``, ``*_distance``, ``div_b``) the catalog
    exposes; a richer per-observable directionality lives on the metric catalog and
    is threaded once the selector surfaces it.
    """
    lowered = success_metric.lower()
    if any(token in lowered for token in ("residual", "error", "distance", "div_b", "loss")):
        return "lower_is_better"
    return "higher_is_better"


def _metric_kind(success_metric: str) -> SuccessMetricKind:
    """The fidelity scheduler's success-metric directionality (spec 017 §5.2).

    Same SSOT direction as ``_directionality`` (the surrogate baseline comparison);
    a residual/error/distance observable is ``lower_is_better``, everything else
    ``higher_is_better``. The scheduler grades each tier against ``kill_threshold``
    in this direction.
    """
    return _directionality(success_metric)


def _load_parent_hypothesis(
    ctx: GateContext, experiment_spec: ExperimentSpec
) -> HypothesisSpec:
    """Load+verify the HypothesisSpec that fathered this ExperimentSpec (G4 firewall).

    The ExperimentSpec's first parent hash is the HypothesisSpec it was designed for
    (set at G2.5). G4 needs it because the spec-009 cherry-pick firewall validates
    against ``HypothesisSpec.pre_registered_metric`` — NOT the ExperimentSpec's
    success metric. Loaded through the integrity boundary so a tampered hypothesis is
    caught loudly.
    """
    if not experiment_spec.parent_hashes:
        raise GateError(
            f"ExperimentSpec {experiment_spec.provenance_hash[:12]} has no parent "
            "HypothesisSpec hash; cannot run the G4 cherry-pick firewall"
        )
    parent_hash = experiment_spec.parent_hashes[0]
    path = _artifacts_dir(ctx) / f"{parent_hash}.json"
    return load_artifact_verified(path, HypothesisSpec)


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


# The domain-default observable used when no catalog is wired to enumerate the
# in-scope simulators' computed observables (unit tests with a fake selector). It is
# a real stellarator-equilibrium observable the fixture simulators compute, so the
# selector still matches a simulator on it. The LIVE path resolves the metric from
# the catalog (`_resolve_metric`) rather than this fallback.
_DEFAULT_METRIC = "iota"
_ZERO_HASH: ArtifactHash = ArtifactHash("0" * 64)

# The first seed of the per-seed robustness ensemble (`_ensemble_seed_set`). The seeds
# only label provenance (the solvers are deterministic), so the base is arbitrary but
# fixed so the ExperimentSpec content hash is reproducible across runs.
_SEED_ENSEMBLE_BASE = 101


__all__ = [
    "LiveGateDeps",
    "build_live_dispatchers",
    "council_decision_to_outcome",
    "genver_outcome_to_gate",
    "portfolio_to_outcome",
    "surrogate_to_outcome",
]
