"""Pydantic response models for the operator HTTP API endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from factory.artifacts.results import (
    CouncilVerdict,
    EvidenceLedgerEntry,
    RunReport,
    SurrogateProbeResult,
    ValidationResult,
)


class BaseResponse(BaseModel):
    """Common base for all operator API responses with staleness metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stale: bool
    served_at: datetime


class ActiveCycleInfo(BaseModel):
    """Summary of a cycle currently executing in the state machine."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cycle_id: str
    hypothesis_id: str
    title: str
    current_gate: str
    elapsed_seconds: float
    cost_usd: float
    gate_states: tuple[str, ...]  # list of gate status strings (e.g. "passed", "running")


class RecentVerdictInfo(BaseModel):
    """Summary of a recently generated gate verdict."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    timestamp: datetime
    hypothesis_id: str
    gate_name: str
    outcome: str
    snippet: str
    session_id: str  # links to GET /api/verdicts/{session_id} for full deliberation
    cycle_id: str  # links to GET /api/cycles/{cycle_id}/execution


class MissionControlResponse(BaseResponse):
    """Response payload for GET /api/mission_control."""

    factory_state: Literal["running", "paused", "human-gated", "idle"]
    current_cycle_id: str | None
    current_hypothesis_id: str | None
    elapsed_seconds: float | None
    today_cost_usd: float
    daily_cap_usd: float
    remaining_budget_usd: float
    active_cycles: tuple[ActiveCycleInfo, ...]
    recent_verdicts: tuple[RecentVerdictInfo, ...]


class CycleDetailResponse(BaseResponse):
    """Response payload for GET /api/cycles/{cycle_id}."""

    cycle_id: str
    hypothesis_id: str
    status: str
    elapsed_seconds: float
    cost_usd: float
    logs: str
    artifacts: dict[str, str]  # filename -> hash mapping


class CycleExecutionResponse(BaseResponse):
    """Response payload for GET /api/cycles/{cycle_id}/execution.

    Projects the G3 surrogate probe and G4 validation portfolio artifacts produced
    when the candidate is executed. Either may be None if that gate has not run.
    """

    cycle_id: str
    surrogate_probe: SurrogateProbeResult | None
    validation: ValidationResult | None


class GatePipelineResponse(BaseResponse):
    """Response payload for GET /api/cycles/{cycle_id}/gates."""

    cycle_id: str
    gates: tuple[dict[str, Any], ...]  # gate list details


class VerdictDetailResponse(BaseResponse):
    """Response payload for GET /api/verdicts/{session_id}."""

    verdict: CouncilVerdict


class CatalogListResponse(BaseResponse):
    """Response payload for GET /api/catalog."""

    simulators: tuple[str, ...]


class CatalogDetailResponse(BaseResponse):
    """Response payload for GET /api/catalog/{simulator_id}."""

    simulator_id: str
    version: str
    license: str
    maintenance_status: str
    capabilities: tuple[str, ...]
    container_sha: str
    dependencies: dict[str, str]


class LedgerSearchResponse(BaseResponse):
    """Response payload for GET /api/ledger/search."""

    results: tuple[EvidenceLedgerEntry, ...]
    total_count: int


class LedgerDetailResponse(BaseResponse):
    """Response payload for GET /api/ledger/{entry_id}."""

    entry: EvidenceLedgerEntry


class ReportDetailResponse(BaseResponse):
    """Response payload for GET /api/reports/{report_id}.

    ``approved_by`` / ``approved_at`` are an ADDITIVE projection of the G6 human
    decision, NOT fields read off the report artifact. The content-addressed
    ``RunReport`` is immutable and always carries ``g6_approved=False`` (the writer
    never self-grants approval); the live G6 decision is an append-only
    ``FactoryControlEvent`` the operator writes out-of-band. This projection joins the
    latest ``approve`` event for the report's owning cycle so the operator-facing view
    reflects approval, while the stored report stays untouched. Both are None until an
    ``approve`` is recorded (and re-None if the latest decision is a later ``reject``).
    """

    report: RunReport
    approved_by: str | None
    approved_at: datetime | None


class G6QueueResponse(BaseResponse):
    """Response payload for GET /api/approval_queue."""

    pending_reports: tuple[RunReport, ...]


class LiteraturePaperNode(BaseModel):
    """One paper node rendered in the Literature Discovery graph view."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    work_id: str
    title: str
    authors: tuple[str, ...]
    publication_year: int | None
    citation_count: int
    role: str
    is_open_access: bool


class LiteratureGraphEdge(BaseModel):
    """One directed citation/related-work edge in a literature traversal."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_work_id: str
    target_work_id: str
    edge_kind: Literal["backward", "forward", "related"]


class LiteratureRunResponse(BaseResponse):
    """Response payload for GET /api/literature/{run_id}."""

    run_id: str
    seed_query: str
    seed_work_ids: tuple[str, ...]
    policy: dict[str, str | int | float | bool | None]
    nodes: tuple[LiteraturePaperNode, ...]
    edges: tuple[LiteratureGraphEdge, ...]
    promoted_work_ids: tuple[str, ...]
    stats: dict[str, int | str]


class SettingsResponse(BaseResponse):
    """Response payload for GET /api/settings."""

    budgets: dict[str, Any]
    rate_limits: dict[str, Any]
    active_lineup: tuple[dict[str, Any], ...]


class GateOutcomeCount(BaseModel):
    """Pass/fail tallies for a single gate across all observed cycles."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    gate: str
    passed: int
    failed: int


class DailyCost(BaseModel):
    """Total LLM spend attributed to a single calendar day (UTC)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    date: str  # ISO calendar date, e.g. "2026-05-24"
    cost_usd: float


class TelemetryResponse(BaseResponse):
    """Response payload for GET /api/telemetry — aggregates over the runs workspace."""

    hypotheses_total: int
    cycles_total: int
    total_cost_usd: float
    gate_outcomes: tuple[GateOutcomeCount, ...]
    cost_by_day: tuple[DailyCost, ...]
    council_deliberations: int
    council_dissent_rate: float  # fraction of deliberations that preserved >=1 dissent


class ProvenanceResponse(BaseResponse):
    """Response payload for GET /api/provenance — real build/runtime identity."""

    git_commit: str  # short hash, or "unknown" when git is unavailable
    git_commit_full: str
    git_branch: str
    factory_running: bool  # True when at least one cycle has recent activity


class ControlActionResponse(BaseResponse):
    """Response payload for POST /api/control — records the appended FactoryControlEvent."""

    action: Literal["pause", "resume"]
    factory_state: Literal["running", "paused", "human-gated", "idle"]
    event_id: str  # opaque id (filename stem) of the persisted event; never a server path


class G6DecisionResponse(BaseResponse):
    """Response payload for POST /api/approve and /api/reject.

    Reports the durably persisted G6 human-gate decision. ``recorded`` is always
    True on a 200 — the event was written and fsynced before the response — so the
    client can trust the decision was captured rather than silently dropped.
    """

    decision: Literal["approve", "reject"]
    target_id: str  # the report hash the decision applies to
    operator: str
    recorded: bool
    event_id: str  # opaque id (filename stem) of the persisted event; never a server path


class StartRunResponse(BaseResponse):
    """Response payload for POST /api/start — launches a live research cycle."""

    status: Literal["launched", "already_running"]
    seed: str
    cycles: int
    cycle_id: str  # the cycle directory the run writes to (e.g. "live-cycle-1")
    detail: str


class HealthResponse(BaseResponse):
    """Response payload for GET /api/health — liveness probe.

    Cheap and unconditional: a 200 with ``status == "ok"`` means the process is up
    and the event loop is serving. It does NOT touch the filesystem, config, or the
    ledger (that is readiness) so a load balancer's liveness probe cannot be wedged
    by a slow dependency.
    """

    status: Literal["ok"]


class ReadinessCheck(BaseModel):
    """One readiness dependency probe result (name + pass/fail + a safe detail)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str  # e.g. "config", "runs_dir", "ledger"
    ok: bool
    detail: str  # short, client-safe (never a stack trace or absolute server path)


class ReadinessResponse(BaseResponse):
    """Response payload for GET /api/ready — readiness probe.

    ``ready`` is the AND of every dependency check (config loads, runs/ dir
    writable, ledger reachable). Served 200 when ready and 503 when not, so an
    orchestrator gates traffic/rollout on a real dependency check rather than mere
    liveness.
    """

    ready: bool
    checks: tuple[ReadinessCheck, ...]
