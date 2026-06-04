"""Mock implementations for the operator HTTP API endpoints."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from factory.artifacts import HypothesisId, SimulatorId
from factory.artifacts.results import (
    CouncilId,
    CouncilVerdict,
    DissentEntry,
    EvidenceLedgerEntry,
    EvidenceResult,
    PersonaName,
    ProvenanceBlock,
    RelitigationTrigger,
    RunReport,
    SurrogateProbeResult,
    UncertaintyBlock,
)
from factory.literature import fixture_seed_work_id, load_fixture_works, rank_papers
from factory.operator.responses import (
    ActiveCycleInfo,
    CatalogDetailResponse,
    CatalogListResponse,
    CycleDetailResponse,
    CycleExecutionResponse,
    DailyCost,
    G6QueueResponse,
    GateOutcomeCount,
    GatePipelineResponse,
    LedgerDetailResponse,
    LedgerSearchResponse,
    LiteratureGraphEdge,
    LiteraturePaperNode,
    LiteratureRunResponse,
    MissionControlResponse,
    ProvenanceResponse,
    RecentVerdictInfo,
    ReportDetailResponse,
    SettingsResponse,
    TelemetryResponse,
    VerdictDetailResponse,
)

logger = logging.getLogger("factory.operator.mock")

_ZERO_HASH = "0" * 64
_MOCK_TIME = datetime(2026, 5, 23, 16, 0, 0, tzinfo=UTC)
_MOCK_COUNCIL_LINEUP: tuple[tuple[str, PersonaName], ...] = (
    ("openai/gpt-5.5", PersonaName.PESSIMIST),
    ("anthropic/claude-opus-4.7", PersonaName.VISIONARY),
    ("google/gemini-3.1-pro-preview", PersonaName.PESSIMIST),
    ("x-ai/grok-4.3", PersonaName.PRAGMATIST),
)


def get_mock_mission_control() -> MissionControlResponse:
    """Return mock mission control payload."""
    active = ActiveCycleInfo(
        cycle_id="mock-cycle-1",
        hypothesis_id="H-STELLA-001",
        title="Quark-Gluon Plasma Dynamics under DESC optimization",
        current_gate="G4 — Validation",
        elapsed_seconds=1204.5,
        cost_usd=12.45,
        gate_states=(
            "passed",
            "passed",
            "passed",
            "passed",
            "passed",
            "qualified",
            "running",
            "pending",
            "pending",
        ),
    )
    verdict = RecentVerdictInfo(
        timestamp=_MOCK_TIME,
        hypothesis_id="H-STELLA-001",
        gate_name="G2 — Worthiness",
        outcome="passed",
        snippet="Deliberation consensus resolved with minor dissent.",
        session_id="session_mock0001",
        cycle_id="mock-cycle-1",
    )
    return MissionControlResponse(
        stale=False,
        served_at=datetime.now(UTC),
        factory_state="running",
        current_cycle_id="mock-cycle-1",
        current_hypothesis_id="H-STELLA-001",
        elapsed_seconds=1204.5,
        today_cost_usd=12.45,
        daily_cap_usd=100.0,
        remaining_budget_usd=87.55,
        active_cycles=(active,),
        recent_verdicts=(verdict,),
    )


def get_mock_cycle_detail(cycle_id: str) -> CycleDetailResponse:
    """Return mock cycle detail payload."""
    return CycleDetailResponse(
        stale=False,
        served_at=datetime.now(UTC),
        cycle_id=cycle_id,
        hypothesis_id="H-STELLA-001",
        status="running",
        elapsed_seconds=1204.5,
        cost_usd=12.45,
        logs=(
            "[2026-05-23T16:00:00] Initializing cycle mock-cycle-1...\n"
            "[2026-05-23T16:05:00] Gate G1 passed.\n"
            "[2026-05-23T16:10:00] Gate G3 escalated an OOD surrogate candidate.\n"
            "[2026-05-23T16:12:00] Running gate G4 validation portfolio..."
        ),
        artifacts={"GapCandidate.json": _ZERO_HASH, "HypothesisSpec.json": _ZERO_HASH},
    )


def get_mock_gate_pipeline(cycle_id: str) -> GatePipelineResponse:
    """Return mock gate pipeline payload."""
    gates = (
        {"name": "G0 — Domain", "status": "passed", "duration": 12.0},
        {"name": "G1 — Falsifiability", "status": "passed", "duration": 34.0},
        {"name": "G1.5 — Simulability", "status": "passed", "duration": 22.0},
        {"name": "G2 — Worthiness", "status": "passed", "duration": 180.0},
        {"name": "G2.5 — Tractability", "status": "passed", "duration": 45.0},
        {"name": "G3 — Surrogate", "status": "qualified", "duration": 15.0},
        {"name": "G4 — Validation", "status": "running", "duration": 0.0},
        {"name": "G5 — Interpretation", "status": "pending", "duration": 0.0},
        {"name": "G6 — Human", "status": "pending", "duration": 0.0},
    )
    return GatePipelineResponse(
        stale=False, served_at=datetime.now(UTC), cycle_id=cycle_id, gates=gates
    )


def get_mock_verdict(session_id: str) -> VerdictDetailResponse:
    """Return mock verdict payload."""
    dissent = DissentEntry(
        model_id="google/gemini-3.1-pro-preview",
        persona=PersonaName.PESSIMIST,
        view="reject",
        rationale="Uncertainty quantification method fails to bound edge cases.",
    )
    verdict = CouncilVerdict(
        artifact_type="CouncilVerdict",
        created_at=_MOCK_TIME,
        provenance_hash=_ZERO_HASH,
        parent_hashes=(),
        council_id=CouncilId.C1_WORTHINESS,
        question="Is Quark-Gluon Plasma Dynamics worthy of C1 gate?",
        model_lineup=tuple(model_id for model_id, _persona in _MOCK_COUNCIL_LINEUP),
        persona_assignment=dict(_MOCK_COUNCIL_LINEUP),
        chairman_model="openai/gpt-5.5",
        majority_view="Approved. The proposed model scales well and shows convergence.",
        preserved_dissents=(dissent,),
        chairman_decision="qualified",
        total_cost_usd=0.045,
        wall_clock_seconds=12.4,
        session_id=session_id,
    )
    return VerdictDetailResponse(stale=False, served_at=datetime.now(UTC), verdict=verdict)


def get_mock_catalog() -> CatalogListResponse:
    """Return mock catalog list."""
    return CatalogListResponse(
        stale=False,
        served_at=datetime.now(UTC),
        simulators=("sim_a", "sim_b"),
    )


def get_mock_catalog_detail(simulator_id: str) -> CatalogDetailResponse:
    """Return mock catalog detail."""
    return CatalogDetailResponse(
        stale=False,
        served_at=datetime.now(UTC),
        simulator_id=simulator_id,
        version="1.0.0",
        license="MIT",
        maintenance_status="active",
        capabilities=("force_balance_residual", "solver_residual_norm"),
        container_sha="sha256:reference-mock-sha",
        dependencies={"python": ">=3.12", "numpy": ">=1.26.0"},
    )


def _create_mock_ledger_entry(hypothesis_id: str) -> EvidenceLedgerEntry:
    prov = ProvenanceBlock(
        code_hash=_ZERO_HASH,
        env_hash=_ZERO_HASH,
        input_hash=_ZERO_HASH,
        seed=42,
        simulator_id=SimulatorId("sim_a"),
        simulator_version="1.0.0",
        container_sha="sha256:mock-sha",
    )
    unc = UncertaintyBlock(
        metric_name="force_balance_residual",
        point_estimate=0.15,
        ci_lower=0.12,
        ci_upper=0.18,
        ci_method="t_interval",
        n_seeds=5,
    )
    trigger = RelitigationTrigger(
        condition="diverges",
        check_fn="diverge_check",
        last_evaluated_at=_MOCK_TIME,
        currently_satisfied=False,
    )
    return EvidenceLedgerEntry(
        artifact_type="EvidenceLedgerEntry",
        created_at=_MOCK_TIME,
        provenance_hash=_ZERO_HASH,
        parent_hashes=(),
        hypothesis_id=HypothesisId(hypothesis_id),
        result=EvidenceResult.PASSED,
        terminal_state="G5 passed",
        provenance=prov,
        uncertainty=unc,
        relitigate_if=(trigger,),
        council_verdict_hashes=(_ZERO_HASH,),
        run_report_hash=_ZERO_HASH,
        surprise_bits=2.4,
    )


def get_mock_ledger_search() -> LedgerSearchResponse:
    """Return mock ledger search payload."""
    entry = _create_mock_ledger_entry("H-STELLA-001")
    return LedgerSearchResponse(
        stale=False, served_at=datetime.now(UTC), results=(entry,), total_count=1
    )


def get_mock_ledger_detail(entry_id: str) -> LedgerDetailResponse:
    """Return mock ledger detail."""
    entry = _create_mock_ledger_entry(entry_id)
    return LedgerDetailResponse(stale=False, served_at=datetime.now(UTC), entry=entry)


def get_mock_inspect_entries(hypothesis_id: str) -> tuple[EvidenceLedgerEntry, ...]:
    """Return fixture-backed inspect rows for the canonical mock hypothesis."""
    fixture_hypothesis_id = "H-STELLA-001"
    if not fixture_hypothesis_id.startswith(hypothesis_id):
        return ()
    return (_create_mock_ledger_entry(fixture_hypothesis_id),)


def _create_mock_report(report_id: str) -> RunReport:
    return RunReport(
        artifact_type="RunReport",
        created_at=_MOCK_TIME,
        provenance_hash=report_id,
        parent_hashes=(),
        hypothesis_id=HypothesisId("H-STELLA-001"),
        title="Autonomous Discovery of Quark-Gluon Plasma Dynamics",
        abstract=(
            "Stellarator optimization routines are enhanced under self-consistent "
            "MHD fluid model derivations..."
        ),
        latex_source=(
            "\\documentclass{article}\n"
            "\\begin{document}\n"
            "\\title{Autonomous Discovery}\n"
            "\\maketitle\n"
            "\\end{document}"
        ),
        figure_paths=("runs/mock-cycle-1/figures/fig1.png",),
        bibtex=(
            "@article{stella2026,\n"
            "  title={Autonomous Discovery},\n"
            "  author={StellaEvolve},\n"
            "  year={2026}\n"
            "}"
        ),
        embedded_council_verdict_hashes=(_ZERO_HASH,),
        g6_approved=False,
        g6_approver=None,
        g6_approved_at=None,
    )


def get_mock_report(report_id: str) -> ReportDetailResponse:
    """Return mock report detail.

    The mock report carries no recorded G6 ``approve`` decision, so the additive
    approval projection is (None, None) — mirroring the live projection of an
    unapproved report.
    """
    return ReportDetailResponse(
        stale=False,
        served_at=datetime.now(UTC),
        report=_create_mock_report(report_id),
        approved_by=None,
        approved_at=None,
    )


def get_mock_approval_queue() -> G6QueueResponse:
    """Return mock approval queue."""
    return G6QueueResponse(
        stale=False, served_at=datetime.now(UTC), pending_reports=(_create_mock_report(_ZERO_HASH),)
    )


def get_mock_settings() -> SettingsResponse:
    """Return mock settings payload."""
    return SettingsResponse(
        stale=False,
        served_at=datetime.now(UTC),
        budgets={
            "aggregate_cap_usd": 1000.0,
            "aggregate_burn_usd": 120.50,
            "daily_cap_usd": 100.0,
            "daily_burn_usd": 12.45,
            "per_hypothesis_cap_usd": 50.0,
        },
        rate_limits={"requests_per_minute": 300.0, "daily_token_headroom": 9_500_000.0},
        active_lineup=tuple(
            {
                "model_id": model_id,
                "persona": persona.value,
                "enabled": True,
            }
            for model_id, persona in _MOCK_COUNCIL_LINEUP
        ),
    )


def get_mock_cycle_execution(cycle_id: str) -> CycleExecutionResponse:
    """Return mock G3/G4 execution artifacts for a cycle."""
    probe = SurrogateProbeResult(
        artifact_type="SurrogateProbeResult",
        created_at=_MOCK_TIME,
        provenance_hash=_ZERO_HASH,
        parent_hashes=(),
        hypothesis_id=HypothesisId("H-STELLA-001"),
        experiment_spec_hash=_ZERO_HASH,
        predicted_value=0.0,
        uncertainty=UncertaintyBlock(
            metric_name="iota",
            point_estimate=0.0,
            ci_lower=0.0,
            ci_upper=0.0,
            ci_method="t_interval",
            n_seeds=0,
        ),
        ood_flag=True,
        ood_distance_percentile=100.0,
        pass_vs_baseline="escalate",
        surrogate_model_id="cold-start-knn",
        feature_vector_hash="mock",
    )
    return CycleExecutionResponse(
        stale=False,
        served_at=datetime.now(UTC),
        cycle_id=cycle_id,
        surrogate_probe=probe,
        validation=None,
    )


def get_mock_literature_run(run_id: str) -> LiteratureRunResponse:
    """Return the deterministic OpenAlex fixture graph for the literature screen."""
    works = tuple(load_fixture_works().values())
    ranked = rank_papers(works, seed_query="QI stellarator coil simplicity")
    role_by_work_id = {ranked_paper.work_id: ranked_paper.role.value for ranked_paper in ranked}
    nodes = tuple(
        LiteraturePaperNode(
            work_id=work.work_id,
            title=work.title,
            authors=tuple(author.name for author in work.authors),
            publication_year=work.publication_year,
            citation_count=work.citation_count,
            role=role_by_work_id.get(work.work_id, "leaf"),
            is_open_access=work.is_open_access,
        )
        for work in works
    )
    present = {work.work_id for work in works}
    edges = tuple(
        edge
        for work in works
        for edge in _mock_literature_edges(work.work_id, work.referenced_work_ids, present)
    ) + tuple(
        edge
        for work in works
        for edge in _mock_literature_related_edges(work.work_id, work.related_work_ids, present)
    )
    promoted = tuple(ranked_paper.work_id for ranked_paper in ranked[:3])
    return LiteratureRunResponse(
        stale=False,
        served_at=datetime.now(UTC),
        run_id=run_id,
        seed_query="QI stellarator coil simplicity",
        seed_work_ids=(fixture_seed_work_id(),),
        policy={
            "max_depth": 2,
            "branch_factor": 10,
            "require_open_access": True,
            "max_nodes": 500,
            "max_pages": 5,
            "wall_clock_seconds": 120.0,
            "promote_top_k_to_paper_store": 3,
        },
        nodes=nodes,
        edges=edges,
        promoted_work_ids=promoted,
        stats={
            "works": len(nodes),
            "edges": len(edges),
            "traversal_runs": 1,
            "run_id": run_id,
            "visited_count": len(nodes),
            "accepted_count": len(nodes),
        },
    )


def _mock_literature_edges(
    source_work_id: str, target_work_ids: tuple[str, ...], present: set[str]
) -> tuple[LiteratureGraphEdge, ...]:
    return tuple(
        LiteratureGraphEdge(
            source_work_id=source_work_id,
            target_work_id=target_work_id,
            edge_kind="backward",
        )
        for target_work_id in target_work_ids
        if target_work_id in present
    )


def _mock_literature_related_edges(
    source_work_id: str, target_work_ids: tuple[str, ...], present: set[str]
) -> tuple[LiteratureGraphEdge, ...]:
    return tuple(
        LiteratureGraphEdge(
            source_work_id=source_work_id,
            target_work_id=target_work_id,
            edge_kind="related",
        )
        for target_work_id in target_work_ids
        if target_work_id in present
    )


def get_mock_telemetry() -> TelemetryResponse:
    """Return mock telemetry aggregates payload."""
    return TelemetryResponse(
        stale=False,
        served_at=datetime.now(UTC),
        hypotheses_total=3,
        cycles_total=2,
        total_cost_usd=0.42,
        gate_outcomes=(
            GateOutcomeCount(gate="G0", passed=2, failed=0),
            GateOutcomeCount(gate="G1", passed=2, failed=0),
            GateOutcomeCount(gate="G2", passed=1, failed=1),
            GateOutcomeCount(gate="G5", passed=1, failed=0),
        ),
        cost_by_day=(DailyCost(date="2026-05-23", cost_usd=0.42),),
        council_deliberations=4,
        council_dissent_rate=0.5,
    )


def get_mock_provenance() -> ProvenanceResponse:
    """Return mock provenance payload."""
    return ProvenanceResponse(
        stale=False,
        served_at=datetime.now(UTC),
        git_commit="mockcommit01",
        git_commit_full="mockcommit01" + "0" * 28,
        git_branch="main",
        factory_running=True,
    )
