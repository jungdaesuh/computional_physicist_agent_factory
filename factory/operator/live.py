# live.py — Live Mode cycle driver + Query Engine
#
# This file implements the live data layer for the AI Co-Computational Physicist
# Factory. It handles:
# 1. Driving the real sequential spec-003 StateMachine for one research cycle
#    (build the cycle's seed GapCandidate + Ledger + Budget + DomainScope, inject
#    the live dispatchers via build_live_dispatchers(LiveGateDeps(...)), and call
#    StateMachine.run_cycle). The state machine owns gate sequencing, dispatch, and
#    terminal routing; this module only wires the per-cycle collaborators (W2-E).
# 2. Live API projections that read the StateMachine's on-disk cycle layout
#    (runs/<cycle>/MANIFEST.json, cycle.jsonl, artifacts/<hash>.json,
#    artifacts/INDEX.json, councils/) and the ledger/catalog SQLite databases, to
#    serve telemetry, catalog records, and findings to the GUI (`factory serve`).
#
# The ad-hoc per-gate executor and the artifact-fabrication helpers that used to
# live here are gone: gate bodies now live behind the StateMachine dispatch seam
# (factory.state_machine.gates), and the real HypothesisSpec/ExperimentSpec are
# produced by the G1/G2.5 dispatchers — never reconstructed deterministically here.

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any, Literal

from factory.artifacts import (
    Budget,
    CouncilId,
    CouncilVerdict,
    CycleId,
    DissentEntry,
    DomainScope,
    EvidenceLedgerEntry,
    FactoryControlEvent,
    GapCandidate,
    GapType,
    HypothesisId,
    HypothesisSpec,
    PersonaName,
    RunReport,
    SurrogateProbeResult,
    ValidationResult,
    load_artifact_verified,
)
from factory.budget import BudgetTracker
from factory.catalog.api import Catalog, EntryStatus
from factory.council.cli import load_lineup
from factory.council.deliberation import Council
from factory.ledger.api import Ledger, LedgerQuery
from factory.literature import OpenAlexGraphStore, PaperStore, rank_papers
from factory.llm_client import DecisionClient, OpenRouterClient, RateLimitedDecisionClient
from factory.llm_client.limiter import PAID_TIER
from factory.operator.errors import (
    AmbiguousHypothesisId,
    CycleNotFound,
    PathTraversalRejected,
)
from factory.operator.mock import get_mock_inspect_entries
from factory.operator.process_registry import (
    RunAlreadyActive,
    build_run_command,
    get_registry,
)
from factory.operator.responses import (
    ActiveCycleInfo,
    CatalogDetailResponse,
    CatalogListResponse,
    ControlActionResponse,
    CycleDetailResponse,
    CycleExecutionResponse,
    DailyCost,
    G6DecisionResponse,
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
    ReadinessCheck,
    RecentVerdictInfo,
    ReportDetailResponse,
    SettingsResponse,
    StartRunResponse,
    TelemetryResponse,
    VerdictDetailResponse,
)
from factory.paths import ConfigDirNotFound, config_file
from factory.selector.api import Selector, load_manifest
from factory.state_machine.api import (
    C5Context,
    C5CouncilRunner,
    C5Scheduler,
    StateMachine,
    gap_hypothesis_fingerprint,
)
from factory.state_machine.domain import load_domain_scope, persist_domain_scope
from factory.state_machine.gates import (
    LiveGateDeps,
    _latest_g6_decision,
    build_live_dispatchers,
)
from factory.state_machine.strategy_feedback import CycleStrategyFeedback
from factory.state_machine.types import GateContext
from factory.strategy import StrategyArchive, StrategyArchiveConfig
from factory.strategy.archive import GeminiFlashGuideLLM
from factory.telemetry import EventRegistry, TelemetryEmitter, set_active_emitter
from factory.validation import verify_domain_coverage
from factory.writer import Writer, WriterConfig

logger = logging.getLogger("factory.operator.live")

# Reserved top-level entries under runs/ that are not research cycles.
_NON_CYCLE_DIRS: frozenset[str] = frozenset(
    {"catalog", "adapter-cli", "live_council_certifications"}
)

# A cycle counts as "active" only if its newest telemetry event is younger than
# this window; otherwise it is a finished or abandoned run still on disk.
_CYCLE_ACTIVE_WINDOW_SECONDS: float = 180.0

# Human-readable purpose of each decision council (CouncilId values are "C1".."C5").
# The per-gate question text is not persisted to the session log, so the council's
# defined purpose is the most precise real label we can surface.
_COUNCIL_PURPOSE: dict[str, str] = {
    "C1": "Worthiness & falsifiability deliberation",
    "C2": "Design & fidelity-scaling deliberation",
    "C3": "Interpretation & publishability deliberation",
    "C4": "Peer-review deliberation",
    "C5": "Program-direction deliberation",
}

# Per-session live spend ceiling handed to every council deliberation. This is the
# hard cap that bounds one cycle's LLM spend on top of the BudgetTracker's daily /
# aggregate caps; deployment overrides it via FACTORY_COUNCIL_COST_CAP_USD.
_DEFAULT_COUNCIL_COST_CAP_USD: float = 25.0

# Upper bound on the number of cycle.jsonl tail lines returned as `logs`. Caps the
# response size and memory of GET /api/cycles/{id} regardless of on-disk log growth.
_MAX_CYCLE_LOG_LINES: int = 2000
_LATEST_LITERATURE_RUN_ID: str = "latest"
_PROMOTE_TOP_K_POLICY_KEY: str = "promote_top_k_to_paper_store"

# Subtree under runs/ that holds mutation side effects produced in mock mode. The "_"
# prefix keeps it out of the live cycle scanner (_iter_cycle_dirs ignores "_"-prefixed
# entries) and the live readers resolve mock control events through mutation_runs_dir,
# so a mock-mode mutation can never appear as real factory state.
_MOCK_WORKSPACE_DIRNAME: str = "_mock"


def runs_root() -> Path:
    """Return the configured runs/ workspace root (FACTORY_RUNS_DIR, default runs)."""
    return Path(os.environ.get("FACTORY_RUNS_DIR", "runs"))


def operator_budget_tracker(*, mock_mode: bool) -> BudgetTracker:
    """The BudgetTracker rooted at the operator's configured runs/ workspace (SSOT).

    Every operator budget read/mutation AND every per-cycle tracker the operator
    drives go through here, so the displayed caps/burn, the ``budget set`` mutation,
    and the spend a running cycle accrues all share ONE state file under the
    configured ``FACTORY_RUNS_DIR`` (the tracker's own defaults are CWD-relative,
    which would diverge from the rest of the operator under a non-CWD runs dir). In
    mock mode the tracker is an in-memory no-op persister, isolated like every other
    mock mutation.
    """
    root = mutation_runs_dir(mock_mode=mock_mode)
    return BudgetTracker(
        state_path=root / "_budget" / "state.json",
        ledger_path=root / "_budget" / "ledger.jsonl",
        mock_mode=mock_mode,
    )


def _council_lineup_path() -> Path:
    """Resolve the council lineup yaml the operator's live readers/driver load.

    The ``COUNCIL_LINEUP_PATH`` env override wins when set (a deployment may point
    at an out-of-tree lineup); otherwise the default resolves through the W4-C
    config SSOT (``factory.paths.config_file``) — the wheel-bundled / repo-root
    ``config/council/lineup.yaml`` — instead of a CWD-relative literal that only
    resolved when the process happened to start in the source checkout. Resolved
    lazily (never a module-level constant) so an env override applied after import
    still takes effect.
    """
    override = os.environ.get("COUNCIL_LINEUP_PATH")
    if override:
        return Path(override)
    return config_file("council", "lineup.yaml")


def mutation_runs_dir(*, mock_mode: bool) -> Path:
    """Resolve the runs/ root a *mutation* must write to.

    Single source of truth for the mock/live write boundary: live mutations use the
    real workspace; mock mutations are redirected into an isolated ``runs/_mock``
    subtree so no real artifact or control event is ever produced under
    ``FACTORY_MOCK=1``.
    """
    root = runs_root()
    return root / _MOCK_WORKSPACE_DIRNAME if mock_mode else root


def safe_path_segment(segment: str, *, kind: str) -> str:
    """Validate a request-supplied id used as a single filesystem path segment.

    Integrity boundary: rejects anything that could escape the runs/ workspace —
    path separators, parent refs (``..``), absolute/drive-rooted values, NUL bytes,
    or an empty value. Returns the segment unchanged when safe so callers compose
    ``runs_dir / segment`` without re-deriving the rule (SSOT). Raises
    ``PathTraversalRejected`` on a traversal attempt; the HTTP layer maps it to
    ``400``.
    """
    candidate = segment.strip()
    if (
        candidate == ""
        or "/" in candidate
        or "\\" in candidate
        or "\x00" in candidate
        or candidate in (".", "..")
        or os.path.isabs(candidate)
        or (Path(candidate).name != candidate)
    ):
        raise PathTraversalRejected(
            f"Invalid {kind}: path traversal or separator is not permitted."
        )
    return candidate


def _council_cost_cap_usd() -> float:
    """Per-session council spend ceiling, overridable via FACTORY_COUNCIL_COST_CAP_USD.

    Infrastructure config: the deployment knows its acceptable per-cycle LLM spend. A
    malformed value is ignored loudly (logged) and falls back to the in-code default
    rather than running uncapped.
    """
    raw = os.environ.get("FACTORY_COUNCIL_COST_CAP_USD")
    if raw is None:
        return _DEFAULT_COUNCIL_COST_CAP_USD
    try:
        cap = float(raw)
    except ValueError:
        logger.warning(
            "Ignoring non-numeric FACTORY_COUNCIL_COST_CAP_USD=%r; using default %.2f",
            raw,
            _DEFAULT_COUNCIL_COST_CAP_USD,
        )
        return _DEFAULT_COUNCIL_COST_CAP_USD
    if cap <= 0.0:
        logger.warning(
            "Ignoring non-positive FACTORY_COUNCIL_COST_CAP_USD=%r; using default %.2f",
            raw,
            _DEFAULT_COUNCIL_COST_CAP_USD,
        )
        return _DEFAULT_COUNCIL_COST_CAP_USD
    return cap


# A throwaway hypothesis id used ONLY to read the program's *default* per-hypothesis
# cap out of the BudgetTracker via its public ``remaining()`` (an id never opened has
# zero spend, so its remaining dollars equal the cap). It is never opened, charged, or
# persisted; it just probes the tracker's declared per-hypothesis denominator.
_CAPS_PROBE_HYPOTHESIS_ID: HypothesisId = HypothesisId("__operator_caps_probe__")


@dataclass(frozen=True, slots=True)
class BudgetSnapshot:
    """The factory's real budget caps (denominators) and spend (numerators).

    Single source of truth for every budget figure the operator surfaces (Mission
    Control headroom + the Settings budget meters). Read exclusively through the
    BudgetTracker's PUBLIC surface so the displayed denominators are the real,
    runtime caps (config defaults AND any ``factory budget set`` mutation, which the
    tracker persists to its state file) rather than fabricated literals:

    * ``aggregate_used`` is ``breakdown_by_module().total_usd`` (every ledgered
      dollar); ``day_used`` is the same breakdown windowed to the current UTC day.
    * Each ``*_cap`` is recovered as ``remaining + used`` from ``remaining()`` (the
      tracker exposes headroom, not the cap, on its public surface) — so cap minus
      burn round-trips back to the headroom the tracker itself reports.
    """

    aggregate_cap_usd: float
    aggregate_used_usd: float
    daily_cap_usd: float
    daily_used_usd: float
    per_hypothesis_cap_usd: float


def _utc_day_window(now: datetime.datetime) -> tuple[datetime.datetime, datetime.datetime]:
    """The [UTC-midnight, now] window used to attribute today's spend (day tier)."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return (midnight, now)


# Env override (requests/second) for the process-wide OpenRouter limiter. SSOT-shared
# with the council's live call path (factory.council.deliberation._RATE_LIMIT_ENV_VAR)
# so the Settings screen reports the SAME rate the live clients are actually throttled
# to, not a parallel literal.
_RATE_LIMIT_RPS_ENV_VAR: str = "COUNCIL_OPENROUTER_RPS"


def _process_requests_per_second() -> float:
    """The real process-wide OpenRouter request rate (requests/second) in force.

    Reads the same ``COUNCIL_OPENROUTER_RPS`` override the live council + genver
    clients honor, falling back to the limiter's Paid-tier default
    (``limiter.PAID_TIER`` — the SSOT) when unset/malformed. This is the rate every
    live LLM caller in the process is actually bounded by.
    """
    raw = os.environ.get(_RATE_LIMIT_RPS_ENV_VAR)
    if raw is None:
        return PAID_TIER.rps
    try:
        rps = float(raw)
    except ValueError:
        logger.warning(
            "Ignoring non-numeric %s=%r; using Paid-tier default %.3f rps",
            _RATE_LIMIT_RPS_ENV_VAR,
            raw,
            PAID_TIER.rps,
        )
        return PAID_TIER.rps
    return rps if rps > 0.0 else PAID_TIER.rps


def read_rate_limits() -> dict[str, float]:
    """Project the system's REAL enforced rate/throughput limits for the Settings UI.

    Two real numbers, no fabricated TPM literal: ``requests_per_minute`` is the
    process-wide OpenRouter request rate the live clients are throttled to (the
    limiter SSOT), and ``daily_token_headroom`` is the tokens the factory may still
    spend today from the BudgetTracker's day tier (``remaining().day.tokens`` —
    cap minus today's usage). The system enforces no per-minute token cap, so none
    is invented.
    """
    rpm = _process_requests_per_second() * 60.0
    tracker = operator_budget_tracker(mock_mode=False)
    daily_token_headroom = float(tracker.remaining(_CAPS_PROBE_HYPOTHESIS_ID).day.tokens)
    return {
        "requests_per_minute": round(rpm, 2),
        "daily_token_headroom": daily_token_headroom,
    }


def read_budget_snapshot() -> BudgetSnapshot:
    """Project the real BudgetTracker into the caps/burn the operator displays.

    Constructs the program BudgetTracker (it loads ``config/budget.yaml`` plus the
    persisted state that records prior ``set_cap`` mutations) and reads only its
    public surface: ``breakdown_by_module`` for aggregate/day spend and
    ``remaining`` for headroom. Caps are recovered as ``remaining + used`` so the UI
    renders a real meter over a real denominator (spec §13: never bypass the
    tracker). The tracker never bills here — no hypothesis is opened or charged.
    """
    tracker = operator_budget_tracker(mock_mode=False)
    now = datetime.datetime.now(UTC)

    aggregate_used = tracker.breakdown_by_module().total_usd
    daily_used = tracker.breakdown_by_module(window=_utc_day_window(now)).total_usd
    remaining = tracker.remaining(_CAPS_PROBE_HYPOTHESIS_ID)

    return BudgetSnapshot(
        aggregate_cap_usd=remaining.aggregate.dollars + aggregate_used,
        aggregate_used_usd=aggregate_used,
        daily_cap_usd=remaining.day.dollars + daily_used,
        daily_used_usd=daily_used,
        # An unopened hypothesis has zero spend, so its remaining dollars ARE the cap.
        per_hypothesis_cap_usd=remaining.hypothesis.dollars,
    )


# Program-wide aggregate-cap kill switch (spec 013 §5.5 / SPEC §10 #7). When the
# BudgetTracker trips the aggregate dollar cap it writes this sentinel under the runs
# workspace's ``_control`` dir AND every subsequent reservation re-raises
# ``AggregateCapTriggered`` off it. The path mirrors ``BudgetTracker._halt_sentinel``
# (``state_path.parent.parent / "_control" / "HALT_AGGREGATE_CAP"``) — the operator's
# tracker is rooted at ``<runs>/_budget/state.json`` so the sentinel resolves to
# ``<runs>/_control/HALT_AGGREGATE_CAP``. The operator owns the multi-cycle loop and the
# state machine cannot import it, so the loop reads this FILE-based control contract
# directly (the same pattern the state machine uses for ``_control/events`` clearance).
_CONTROL_DIRNAME: str = "_control"
_AGGREGATE_HALT_SENTINEL_NAME: str = "HALT_AGGREGATE_CAP"


def _aggregate_halt_sentinel_path(*, mock_mode: bool) -> Path:
    """The aggregate-cap halt sentinel path for this run (SSOT with BudgetTracker).

    Resolved under the SAME mutation runs root the operator's BudgetTracker is rooted
    at (isolated ``runs/_mock`` in mock mode), so the operator loop probes exactly the
    file the tracker writes on a program halt — one path, one owner.
    """
    return mutation_runs_dir(mock_mode=mock_mode) / _CONTROL_DIRNAME / _AGGREGATE_HALT_SENTINEL_NAME


def aggregate_halt_active(*, mock_mode: bool) -> bool:
    """Whether the program-wide aggregate-cap kill switch has tripped (loop must STOP).

    The single safety probe the operator's multi-cycle loop consults BEFORE starting
    each next cycle. Returns True once the BudgetTracker has halted the program on the
    aggregate dollar cap — detected by the presence of the ``HALT_AGGREGATE_CAP``
    sentinel (spec 013 §5.5), the durable program-global signal that outlives any one
    cycle's tracker instance.

    This is the defense against the cost-escalation failure (SPEC §10 #7): the state
    machine routes a single cycle that trips the aggregate cap to INTRACTABLE (one
    cycle's terminal), but it has no authority over the loop above it. Without this
    probe the loop would start the NEXT cycle, which re-raises the sentinel-backed cap
    and burns as intractable too — every remaining cycle wasted. The loop reads the
    file directly because it owns the loop and the state machine cannot import the
    operator layer (the same cross-module file contract as ``_control/events``).
    """
    return _aggregate_halt_sentinel_path(mock_mode=mock_mode).exists()


# --------------------------------------------------------------------------
# Live cycle driver — build the per-cycle collaborators and drive the StateMachine
# --------------------------------------------------------------------------

# Default per-cycle research budget (spec 003 Budget envelope). Infrastructure
# config: the deployment bounds one hypothesis's dollar/wall-clock/token/iteration
# spend; overridable via the FACTORY_CYCLE_* env vars. These are the per-hypothesis
# caps the StateMachine threads into the budget-aware council/genver dispatchers.
_DEFAULT_CYCLE_DOLLAR_CAP_USD: float = 100.0
_DEFAULT_CYCLE_WALL_CLOCK_SECONDS: float = 86400.0
_DEFAULT_CYCLE_TOKEN_CAP: int = 2_000_000
_DEFAULT_CYCLE_ITERATION_CAP: int = 50

# The seed domain scope for a live run until a richer scope is threaded from config.
# A live cycle's G1.5/G2.5 selector dispatchers read this to bound simulator choice.
_DEFAULT_ALLOWED_DOMAINS: tuple[str, ...] = ("plasma_physics", "stellarator_optimization")

# The C5 program-direction cadence (Phase B §11: fortnightly). The operator ticks the
# scheduler between cycles; a tick is a no-op until the cadence elapses.
_C5_CADENCE: timedelta = timedelta(days=14)

# The program-wide spec-016 Strategy Archive identity. One archive (one experiment,
# one problem) accumulates every live cycle's strategy node + reward/surprise EMAs
# across runs, so it is durable (its own SQLite store under the runs workspace) and
# keyed by a single stable (experiment_id, problem_id) pair — NOT per-cycle. The
# license-db literal that pins the catalog's data dir mirrors the read projections.
_STRATEGY_EXPERIMENT_ID: int = 1
_STRATEGY_PROBLEM_ID: str = "stellarator_optimization"
_CATALOG_LICENSE_DB_PATH: Path = Path("factory/catalog/data")


def new_cycle_id(prefix: str = "live-cycle") -> CycleId:
    """Mint a globally-unique cycle id (prefix + UTC timestamp + short uuid).

    Replaces the colliding ``live-cycle-{i}`` / ``mock-cycle-{i}`` ids: every launch
    gets its own directory under runs/, so two concurrent launches (or a relaunch)
    never clobber the same workspace. The id is filesystem-safe (a single path
    segment) by construction.
    """
    stamp = datetime.datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    return CycleId(f"{prefix}-{stamp}-{uuid.uuid4().hex[:8]}")


def _seed_gap_candidate(seed_query: str) -> GapCandidate:
    """Build the cycle's seed GapCandidate from the operator's discovery seed.

    This is the cycle SEED, not a fabricated finding: G0's dispatcher runs the real
    spec-007 literature discovery around ``seed_query`` (mining gap candidates from
    OpenAlex), and G1 mints the HypothesisSpec. The seed only carries the query and a
    neutral gap type so the pipeline has a starting artifact; the confidence is
    deliberately low (it is unmined). Its provenance hash is content-addressed.
    """
    gap = GapCandidate(
        artifact_type="GapCandidate",
        created_at=datetime.datetime.now(UTC),
        provenance_hash="0" * 64,
        parent_hashes=(),
        gap_type=GapType.STRUCTURAL_HOLE,
        rationale=f"Operator-seeded discovery for: {seed_query}",
        source_papers=(),
        confidence=0.1,
        seed_query=seed_query,
    )
    return gap.model_copy(update={"provenance_hash": gap.compute_hash()})


def _cycle_budget(hypothesis_id: HypothesisId) -> Budget:
    """Construct the per-cycle Budget envelope keyed by the hypothesis fingerprint.

    Infrastructure config: caps come from the FACTORY_CYCLE_* env vars (deployment
    knows the acceptable per-hypothesis spend) and fall back to the in-code defaults.
    The StateMachine's dispatchers read these caps; the live council/genver runs are
    additionally bounded by the program-wide BudgetTracker (config/budget.yaml).
    """
    budget = Budget(
        artifact_type="Budget",
        created_at=datetime.datetime.now(UTC),
        provenance_hash="0" * 64,
        parent_hashes=(),
        hypothesis_id=hypothesis_id,
        dollar_cap=_env_float("FACTORY_CYCLE_DOLLAR_CAP_USD", _DEFAULT_CYCLE_DOLLAR_CAP_USD),
        wall_clock_cap_seconds=_env_float(
            "FACTORY_CYCLE_WALL_CLOCK_SECONDS", _DEFAULT_CYCLE_WALL_CLOCK_SECONDS
        ),
        token_cap=_env_int("FACTORY_CYCLE_TOKEN_CAP", _DEFAULT_CYCLE_TOKEN_CAP),
        iteration_cap=_env_int("FACTORY_CYCLE_ITERATION_CAP", _DEFAULT_CYCLE_ITERATION_CAP),
    )
    return budget.model_copy(update={"provenance_hash": budget.compute_hash()})


def _cycle_domain_scope() -> DomainScope:
    """The cycle's DomainScope (allowed domains/simulators) for the selector gates.

    Live G1.5/G2.5 read this to bound simulator choice. Allowed simulator ids are
    left empty so the selector considers every onboarded catalog entry; the C5
    scheduler is the only thing that mutates scope (spec §5.5).
    """
    scope = DomainScope(
        artifact_type="DomainScope",
        created_at=datetime.datetime.now(UTC),
        provenance_hash="0" * 64,
        parent_hashes=(),
        allowed_domains=_DEFAULT_ALLOWED_DOMAINS,
        allowed_simulator_ids=(),
        expansion_criteria=(),
    )
    return scope.model_copy(update={"provenance_hash": scope.compute_hash()})


def _domain_scope_path(*, mock_mode: bool) -> Path:
    """The fixed ``domain_scope.json`` path C5 persists to and the cycle reads (GE.4 SSOT).

    Single source of truth for the persisted-scope location: under the mutation runs
    root (isolated ``runs/_mock`` in mock mode) so live and mock state never mix. C5's
    ``C5Scheduler(scope_path=...)`` writes the mutated scope here, the per-cycle
    resolver below reads it, and the ledger's ``domain_scope_expanded`` relitigation
    trigger reads the SAME file via ``FACTORY_DOMAIN_SCOPE`` — one file, three readers.
    """
    return mutation_runs_dir(mock_mode=mock_mode) / "domain_scope.json"


def _resolve_cycle_domain_scope(scope_path: Path) -> DomainScope:
    """The DomainScope a cycle's gates USE: the persisted scope, else the seed default.

    C5's mutation feeds forward because the persisted ``domain_scope.json`` WINS: once
    C5 has expanded/contracted the scope, every subsequent cycle's selector gates read
    that mutated scope (GE.4 feed-forward). On the first run the file is absent, so the
    seed default (``_cycle_domain_scope`` — the seed SSOT) is used AND persisted, so the
    ledger relitigation trigger and the next cycle both observe the same seed baseline.
    """
    persisted = load_domain_scope(scope_path)
    if persisted is not None:
        return persisted
    seed = _cycle_domain_scope()
    persist_domain_scope(seed, scope_path)
    return seed


@dataclass(frozen=True, slots=True)
class DiscoveryBounds:
    """Bounded OpenAlex discovery knobs threaded into the G0 dispatcher.

    The operator's deployment caps how far/wide G0 traverses OpenAlex (it costs real
    API budget). These are forwarded verbatim into ``LiveGateDeps.literature_request_overrides``
    so the G0 literature body honors them; defaults mirror the spec-007 request defaults.
    """

    max_depth: int = 2
    branch_factor: int = 10
    max_nodes: int = 500
    max_pages: int = 5
    wall_clock_seconds: float = 120.0
    promote_top_k: int = 3


def _build_live_decision_client() -> DecisionClient:
    """The ONE live DecisionClient every gate's LLM caller shares (genver + G5 prose).

    A single ``OpenRouterClient`` (reads ``OPENROUTER_API_KEY`` from the env, the same
    single key the council uses) wrapped in the process-wide
    ``RateLimitedDecisionClient`` so genver's G2.5 harness build, the G0 literature
    GapJudge, and the G5 Writer's prose drafting all share ONE token-bucket throttle
    (one process-wide rate limit, no parallel bucket — SSOT). A missing key surfaces
    LOUD at first invoke (``OpenRouterAuthError``), never here, so this is safe to
    construct ahead of the first call. NEVER called in mock mode.
    """
    return RateLimitedDecisionClient(OpenRouterClient())


def _build_catalog() -> Catalog:
    """The live ``factory.catalog.Catalog`` over the real on-disk registry (SSOT).

    One construction site for the simulator catalog the live cycle reads: G1.5/G2.5
    selection (via the Selector) and G2.5/G4 (the picked simulator's computed
    observable + the cross-simulator equivalence map). ``smoke_runtime_factory`` is
    left at its default so the manifest's solver is executed through the real
    adapter seam (``factory.adapter.load(simulator_id).run`` — the production smoke
    runtime), and ``mock_mode=False`` so it reads the real SQLite registry. A fresh
    handle is built per call because a SQLite connection is thread-bound and the gate
    bodies run in the orchestrator's per-gate-timeout worker thread.

    ``require_human_approval=True`` arms the spec-004 §5.4/§5.9 human onboarding gate on
    the AUTONOMOUS live path: any ``onboard`` through this catalog activates an entry
    only when an ``approve`` onboarding-decision is recorded against the manifest's
    content hash (else ``OnboardingNotApproved``), so a rejected/undecided manifest can
    never self-activate while the factory runs unattended. The human-driven
    ``factory catalog onboard`` CLI constructs its own catalog AFTER persisting that
    approval, so it stays green; mock/test catalogs are NOT armed (Phase-A shared-path
    tests keep the default-off behavior).
    """
    runs_dir = runs_root()
    return Catalog(
        registry_path=runs_dir / "catalog" / "registry.sqlite",
        manifest_root=runs_dir / "catalog" / "manifests",
        license_db_path=_CATALOG_LICENSE_DB_PATH,
        mock_mode=False,
        require_human_approval=True,
    )


def _build_live_writer_factory(
    decision_client: DecisionClient, budget_tracker: BudgetTracker
) -> Callable[[GateContext], Writer]:
    """Build the per-cycle G5 ``Writer`` factory the live dispatchers close over.

    Returns a ``WriterFactory`` (GateContext -> Writer) the G5 body calls once the
    cycle reaches interpretation. The Writer grounds on the SAME ``PaperStore`` the
    G0 literature body promoted into (``ctx.run_dir / "papers"`` — gates.py
    ``_run_g0`` writes there), reads internal cross-references from the cycle's
    Evidence Ledger (``ctx.ledger``), drafts prose with the shared live
    ``decision_client``, and bills the program ``budget_tracker``. The config is the
    STRICT production ``WriterConfig`` (``allow_empty_related_work`` stays False), so
    a live G5 over an empty PaperStore raises ``PaperStoreEmpty`` LOUD rather than
    emitting a near-empty draft into the human gate — the opposite of the offline
    fixture writer the dispatcher falls back to only when no factory is injected.
    """

    def writer_factory(ctx: GateContext) -> Writer:
        return Writer(
            paper_store=PaperStore(ctx.run_dir / "papers"),
            ledger=ctx.ledger,
            llm=decision_client,
            config=WriterConfig(),
            mock_mode=False,
            budget_tracker=budget_tracker,
        )

    return writer_factory


def _live_gate_deps(
    *,
    lineup_path: Path,
    budget_tracker: BudgetTracker,
    discovery: DiscoveryBounds,
    decision_client: DecisionClient,
) -> LiveGateDeps:
    """Assemble the cross-cycle collaborators the live gate dispatchers close over.

    The W2-B injection contract (state_machine.gates.LiveGateDeps), now COMPLETE for a
    live run: council + selector + catalog factories (the selector and catalog share
    one ``_build_catalog`` SSOT so G1.5/G2.5/G4 read the real registry), a shared
    BudgetTracker + per-session cost cap, the bounded discovery overrides for G0, and
    the ONE shared live ``decision_client`` threaded into genver (G2.5 harness build),
    the G0 literature GapJudge (``decision_client``), and the G5 Writer
    (``writer_factory``). All LLM callers therefore share one rate-limited client; in
    live mode genver NEVER goes mock. Budget CAP breaches inside any dispatcher
    propagate uncaught and the StateMachine routes them to terminate_intractable.
    """

    def council_factory(session_dir: Path) -> Council:
        return Council(lineup=load_lineup(lineup_path), session_dir=session_dir, mock_mode=False)

    def selector_factory() -> Selector:
        return Selector(catalog=_build_catalog())

    overrides: dict[str, int | float] = {
        "max_depth": discovery.max_depth,
        "branch_factor": discovery.branch_factor,
        "max_nodes": discovery.max_nodes,
        "max_pages": discovery.max_pages,
        "wall_clock_seconds": discovery.wall_clock_seconds,
        "promote_top_k": discovery.promote_top_k,
    }
    return LiveGateDeps(
        council_factory=council_factory,
        selector_factory=selector_factory,
        budget_tracker=budget_tracker,
        catalog_factory=_build_catalog,
        cost_cap_usd=_council_cost_cap_usd(),
        genver_client=decision_client,
        genver_mock_mode=False,
        decision_client=decision_client,
        writer_factory=_build_live_writer_factory(decision_client, budget_tracker),
        literature_request_overrides=overrides,
    )


def _build_strategy_feedback(
    ledger: Ledger, budget_tracker: BudgetTracker, cycle_id: CycleId
) -> CycleStrategyFeedback:
    """Build the live spec-016 ``CycleStrategyFeedback`` the StateMachine drives per cycle.

    Wires a REAL ``StrategyArchive`` over its OWN durable SQLite store
    (``runs/strategy.db`` — the program's strategy memory across cycles, mirroring the
    strategy CLI's default) and a real ``GeminiFlashGuideLLM`` (the Bayesian-surprise
    elicitor, over a bare live ``OpenRouterClient`` so its calls share the same
    process-wide throttle and bill the program ``budget_tracker``). The returned
    ``CycleStrategyFeedback`` consults what-to-try-next at G0 and, at the terminal,
    attributes the cycle's surprise (written onto the terminal ``EvidenceLedgerEntry``
    via the ``ledger`` surprise sink) + reward. ``attribute_surprise`` REQUIRES a
    GuideLLM (it raises otherwise), so a live archive is never wired without one.
    """
    archive_db = runs_root() / "strategy.db"
    archive_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(archive_db), check_same_thread=False)
    guide_llm = GeminiFlashGuideLLM(
        OpenRouterClient(),
        cycle_id=str(cycle_id),
        budget_tracker=budget_tracker,
        experiment_id=_STRATEGY_EXPERIMENT_ID,
    )
    archive = StrategyArchive(
        config=StrategyArchiveConfig(),
        conn=conn,
        guide_llm=guide_llm,
        experiment_id=_STRATEGY_EXPERIMENT_ID,
        problem_id=_STRATEGY_PROBLEM_ID,
    )
    return CycleStrategyFeedback(archive, ledger)


def _build_c5_council_runner(
    lineup_path: Path, budget_tracker: BudgetTracker
) -> C5CouncilRunner:
    """A C5 program-direction council runner for the C5Scheduler (spec §5.5).

    Mirrors the StateMachine dispatch seam: the scheduler hands a C5Context (ledger
    high-surprise audit + parsed strategy summaries + current scope) and this builds
    the context document and calls ``Council.deliberate(C5, ...)``. Spend is bounded
    by the same BudgetTracker + cost cap as the per-gate councils.
    """

    def run(context: C5Context) -> CouncilVerdict:
        council = Council(
            lineup=load_lineup(lineup_path),
            session_dir=runs_root() / "_c5" / "councils",
            mock_mode=False,
        )
        saturated = (
            "; ".join(
                f"{row.hypothesis_id}(attempts={row.attempt_count}, "
                f"neg_frac={row.negative_fraction:.2f})"
                for row in context.saturated_clusters
            )
            or "none"
        )
        criteria = "; ".join(ev.detail for ev in context.criteria_evaluations) or "none"
        question = (
            "Program direction (C5): from the EvidenceLedger audit signals in context, "
            "decide whether to EXPAND or CONTRACT the DomainScope and whether to RETIRE "
            "saturated gap-clusters; preserve dissent. Current allowed domains: "
            f"{context.domain_scope.allowed_domains}."
        )
        # Forward ALL the §5.5 context-document signals the scheduler assembled (not just
        # the high-surprise count) so the council deliberates over the saturation-retire,
        # dissent, top-cited, and expansion-criteria evaluations rather than dropping them.
        return council.deliberate(
            council_id=CouncilId.C5_PROGRAM_DIRECTION,
            question=question,
            context={
                "high_surprise_count": str(len(context.high_surprise)),
                "top_cited_count": str(len(context.top_cited)),
                "dissent_heavy_count": str(len(context.dissent_heavy)),
                "saturated_gap_clusters": saturated,
                "expansion_criteria_evaluations": criteria,
            },
            budget_tracker=budget_tracker,
            cost_cap_usd=_council_cost_cap_usd(),
        )

    return run


def run_live_cycle(
    seed_query: str,
    cycle_id: CycleId,
    *,
    discovery: DiscoveryBounds | None = None,
) -> EvidenceLedgerEntry:
    """Drive ONE real research cycle through the spec-003 StateMachine.

    Builds the cycle's seed GapCandidate (from ``seed_query``), per-cycle Ledger +
    Budget + DomainScope, the live dispatchers (via build_live_dispatchers over the
    LiveGateDeps collaborators — council/selector/catalog factories, the ONE shared
    rate-limited DecisionClient threaded into genver + the G0 GapJudge + the G5
    Writer, with the bounded ``discovery`` knobs forwarded to G0), and the spec-016
    ``CycleStrategyFeedback`` (real StrategyArchive + ledger surprise sink), then
    calls ``StateMachine.run_cycle(gap)``. The state machine owns G0→G6 sequencing,
    dispatch under per-gate timeouts, artifact persistence, terminal routing, and the
    per-cycle strategy attribution; this only wires the per-cycle inputs and returns
    the terminal EvidenceLedgerEntry. No gate logic lives here.
    """
    logger.info("run_live_cycle(seed_query=%r, cycle_id=%s)", seed_query, cycle_id)
    runs_dir = runs_root()
    run_dir = runs_dir / str(cycle_id)
    lineup_path = _council_lineup_path()

    gap = _seed_gap_candidate(seed_query)
    hypothesis_id = gap_hypothesis_fingerprint(gap)
    budget = _cycle_budget(hypothesis_id)

    # GE.4 feed-forward: the gates USE the scope C5 persisted (persisted wins; seed
    # default on the first run, persisted so the trigger + next cycle observe it). The
    # SAME file backs the ledger's domain_scope_expanded relitigation trigger, so
    # FACTORY_DOMAIN_SCOPE points the trigger at it (one file — the GE.4 SSOT).
    scope_path = _domain_scope_path(mock_mode=False)
    os.environ["FACTORY_DOMAIN_SCOPE"] = str(scope_path)
    domain_scope = _resolve_cycle_domain_scope(scope_path)

    # The ONE per-cycle telemetry emitter for this cycle's sink (runs/<cycle>/cycle.jsonl).
    # It is BOTH bound as the process-global active emitter for the pre-machine coverage
    # audit below AND injected into the StateMachine, so the audit's
    # `factory.validation.*` events and the machine's `factory.state_machine.*` events
    # flow through ONE writer (SSOT: one emitter object owns the cycle's sequential writes,
    # advancing one in-memory hash chain). A separately-built emitter would re-seed validly
    # from the sidecar tail (it is not a correctness hazard — see TelemetryEmitter.__init__),
    # but sharing one object is the cleaner SSOT and avoids a redundant sidecar re-read.
    # EventRegistry.build() makes it accept every module's registered event, including
    # `factory.validation.domain_coverage_missing`.
    emitter = TelemetryEmitter(run_dir, EventRegistry.build(), cycle_id=str(cycle_id))

    # Scope-level cross-simulator coverage precondition (SPEC §11 Phase B / §8): the production
    # consumer of the coverage invariant. Audit, once per cycle, that every active domain has ≥1
    # cross-validatable observable. verify_domain_coverage also emits a structured
    # `domain_coverage_missing` telemetry event per uncovered domain; binding the active emitter
    # around the audit (on THIS main thread, where the ContextVar is visible — the per-gate worker
    # threads never see it, hence the emitter is also injected into the machine) lands that event
    # in the cycle log. The logger.warning below is the always-on loud signal so an uncovered domain
    # is never silent. This does NOT block the cycle (SPEC §8: reweight, don't hard-fail — the
    # per-hypothesis G4 portfolio reweights toward refinement/symmetry on its own when a cross-sim
    # sibling is absent). The C5 expansion scheduler reads the same Catalog measurement for the
    # `min_cross_sim_observables` criterion.
    set_active_emitter(emitter)
    try:
        coverage = verify_domain_coverage(_build_catalog(), domain_scope)
    finally:
        # run_live_cycle is the top of the live stack on this thread, so no emitter is
        # bound on entry; clearing to None on exit restores that pre-audit invariant
        # (matching every other set_active_emitter call site) — a later out-of-cycle
        # emit degrades to a no-op rather than appending to this cycle's stale log.
        set_active_emitter(None)
    if not coverage.fully_covered:
        logger.warning(
            "cross-simulator coverage incomplete: uncovered=%s absent=%s",
            coverage.uncovered_domains,
            coverage.absent_domains,
        )

    # One shared BudgetTracker per cycle, rooted at the configured runs/ workspace
    # (same state file the operator's budget readers/mutations use — one SSOT). It
    # reserves headroom before every LLM call (W1-B) and is keyed per hypothesis
    # (W1-C #2); its hard CAP errors propagate uncaught so the StateMachine routes
    # them to terminate_intractable.
    budget_tracker = operator_budget_tracker(mock_mode=False)
    ledger = Ledger(db_path=runs_dir / "ledger.db", cycle_id=cycle_id, artifact_root=runs_dir)
    # One live DecisionClient shared by genver, the G0 literature GapJudge, and the
    # G5 Writer (SSOT — one process-wide rate limit, built only in the live path).
    decision_client = _build_live_decision_client()
    dispatchers = build_live_dispatchers(
        _live_gate_deps(
            lineup_path=lineup_path,
            budget_tracker=budget_tracker,
            discovery=discovery if discovery is not None else DiscoveryBounds(),
            decision_client=decision_client,
        )
    )
    machine = StateMachine(
        cycle_id,
        domain_scope,
        budget,
        run_dir,
        ledger,
        dispatchers=dispatchers,
        strategy_feedback=_build_strategy_feedback(ledger, budget_tracker, cycle_id),
        # The SAME emitter object the coverage audit wrote through: one writer owns the
        # cycle's sequential writes to runs/<cycle>/cycle.jsonl, one in-memory hash chain (SSOT).
        emitter=emitter,
    )
    return machine.run_cycle(gap)


def run_mock_cycle(cycle_id: CycleId, *, seed_query: str = "mock seed") -> EvidenceLedgerEntry:
    """Drive ONE cycle through the StateMachine in mock mode (no network, no LLM).

    Identical wiring to ``run_live_cycle`` minus the live collaborators: the
    StateMachine builds its mock dispatchers from ``mock_outcomes.yaml`` (W2-C), and
    writes the same on-disk layout (MANIFEST.json / cycle.jsonl / artifacts) the read
    projections consume. The ledger is durable inside the isolated mock workspace so
    follow-up operator commands (notably ``factory --mock-mode inspect``) can inspect
    ids emitted by ``factory --mock-mode start`` without touching the real runs/ tree.
    """
    logger.info("run_mock_cycle(cycle_id=%s)", cycle_id)
    runs_dir = mutation_runs_dir(mock_mode=True)
    runs_dir.mkdir(parents=True, exist_ok=True)
    run_dir = runs_dir / str(cycle_id)
    gap = _seed_gap_candidate(seed_query)
    hypothesis_id = gap_hypothesis_fingerprint(gap)
    budget = _cycle_budget(hypothesis_id)
    domain_scope = _cycle_domain_scope()
    ledger = Ledger(
        db_path=runs_dir / "ledger.db",
        cycle_id=cycle_id,
        artifact_root=runs_dir,
    )
    machine = StateMachine(cycle_id, domain_scope, budget, run_dir, ledger, mock_mode=True)
    return machine.run_cycle(gap)


def _build_c5_strategy_archive() -> StrategyArchive:
    """A READ-ONLY StrategyArchive handle over the program's ``runs/strategy.db`` for C5.

    C5 only calls ``archive.top_k(k)`` — a ranked SQL read — so this archive is built
    WITHOUT a ``GuideLLM`` (top_k needs none; the elicitor is only for the per-cycle
    surprise attribution wired in ``_build_strategy_feedback``). Shares the program's
    single strategy store + identity (``runs/strategy.db``, the
    ``(experiment_id, problem_id)`` pair) so C5 reads the SAME accumulated strategies the
    live cycles wrote. Live path only (mock mode degrades to ledger-only signals).
    """
    archive_db = runs_root() / "strategy.db"
    archive_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(archive_db), check_same_thread=False)
    return StrategyArchive(
        config=StrategyArchiveConfig(),
        conn=conn,
        guide_llm=None,
        experiment_id=_STRATEGY_EXPERIMENT_ID,
        problem_id=_STRATEGY_PROBLEM_ID,
    )


def build_c5_scheduler(*, mock_mode: bool) -> C5Scheduler:
    """Build the C5 program-direction scheduler the operator ticks between cycles.

    In live mode the scheduler gets a council runner that calls Council.deliberate(C5)
    and a READ-ONLY StrategyArchive (``top_k`` is a ranked read — no GuideLLM); in mock
    mode both are omitted so ``tick()`` is a cadence-advancing no-op (the same seam the
    StateMachine uses — no live LLM call originates in mock/test) and C5 degrades to
    ledger-only signals (spec §6).

    The scheduler starts from the SAME persisted ``domain_scope.json`` the live cycles
    read and mutates it through ``scope_path`` (GE.4): an approve/qualified decision is
    written back to that file, so the next cycle's gates + the ledger's
    ``domain_scope_expanded`` trigger observe the expansion (the feed-forward loop).

    The scheduler is also handed the operator's BudgetTracker (the SAME SSOT tracker the
    rest of the operator drives — ``operator_budget_tracker``, one tracker per run), so a
    C5 ``Set-hypothesis-budget`` directive on an approve/qualified verdict actually
    raises the per-hypothesis cap via ``set_cap`` (SPEC §11 Phase C). An over-aggregate
    directive the tracker REJECTS (``BudgetConfigError``) is recorded as rejected by the
    scheduler, never silently dropped. In mock mode the tracker is the isolated no-op
    persister (same mock boundary as the runner/archive), so a mock tick sets nothing.
    """
    runs_dir = mutation_runs_dir(mock_mode=mock_mode)
    ledger = Ledger(
        db_path=runs_dir / "ledger.db",
        artifact_root=runs_dir,
        mock_mode=mock_mode,
    )
    # GE.4: C5 mutates the SAME persisted scope the cycles read, and the ledger trigger
    # reads the SAME file via FACTORY_DOMAIN_SCOPE (one file — the SSOT).
    scope_path = _domain_scope_path(mock_mode=mock_mode)
    os.environ["FACTORY_DOMAIN_SCOPE"] = str(scope_path)
    domain_scope = _resolve_cycle_domain_scope(scope_path)

    # One operator BudgetTracker SSOT for this run: the SAME tracker handed to the C5
    # council runner (its deliberation spend) AND to the scheduler (its budget
    # directives), so C5 reads/writes the same caps the cycles and `budget set` use —
    # never a second parallel tracker.
    budget_tracker = operator_budget_tracker(mock_mode=mock_mode)

    runner: C5CouncilRunner | None = None
    strategy_archive: StrategyArchive | None = None
    catalog_coverage: Catalog | None = None
    if not mock_mode:
        runner = _build_c5_council_runner(_council_lineup_path(), budget_tracker)
        strategy_archive = _build_c5_strategy_archive()
        # The live catalog is the cross-simulator coverage SSOT the C5 scheduler reads to
        # assemble the `min_cross_sim_observables` expansion signal (SPEC §11 Phase B). Built
        # only on the non-mock path — same boundary as the council runner and strategy
        # archive — so a mock tick leaves the floor unmeasured (criterion stays unevaluable).
        catalog_coverage = _build_catalog()
    return C5Scheduler(
        _C5_CADENCE,
        ledger,
        domain_scope,
        council_runner=runner,
        strategy_archive=strategy_archive,
        scope_path=scope_path,
        budget_tracker=budget_tracker,
        catalog_coverage=catalog_coverage,
    )


def _env_float(name: str, default: float) -> float:
    """Read a positive float env override, else the default (loud on bad values)."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Ignoring non-numeric %s=%r; using default %s", name, raw, default)
        return default
    if value <= 0.0:
        logger.warning("Ignoring non-positive %s=%r; using default %s", name, raw, default)
        return default
    return value


def _env_int(name: str, default: int) -> int:
    """Read a positive int env override, else the default (loud on bad values)."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Ignoring non-integer %s=%r; using default %s", name, raw, default)
        return default
    if value <= 0:
        logger.warning("Ignoring non-positive %s=%r; using default %s", name, raw, default)
        return default
    return value


# --------------------------------------------------------------------------
# Live API Query Engine
# --------------------------------------------------------------------------

def get_live_mission_control() -> MissionControlResponse:
    """Screen 1: Live Mission Control status, projected from the runs workspace."""
    logger.info("get_live_mission_control() called")
    runs_dir = Path(os.environ.get("FACTORY_RUNS_DIR", "runs"))

    active_cycles: list[ActiveCycleInfo] = []
    cycle_hypotheses: dict[str, str] = {}
    current_cycle_id: str | None = None
    current_hypothesis_id: str | None = None
    elapsed_seconds = 0.0

    for cycle_dir in _iter_cycle_dirs(runs_dir):
        log_file = cycle_dir / "cycle.jsonl"
        if not log_file.exists():
            continue
        c_id, log_h_id, cur_gate, elapsed, _cost, states = _parse_cycle_log(
            log_file, cycle_dir.name
        )
        # The hypothesis id now lives on the cycle's typed artifacts (verified read),
        # not in cycle.jsonl payloads; fall back to any legacy log-embedded id.
        h_id = _load_cycle_hypothesis_id(cycle_dir) or log_h_id
        cycle_hypotheses[c_id] = h_id or ""
        if _cycle_is_active(log_file):
            active_cycles.append(
                ActiveCycleInfo(
                    cycle_id=c_id,
                    hypothesis_id=h_id or "H-LIVE",
                    title=f"Live research run for {h_id}" if h_id else f"Live research run {c_id}",
                    current_gate=cur_gate or "G0 — Domain",
                    elapsed_seconds=elapsed,
                    cost_usd=0.0,  # backfilled below from real council spend
                    gate_states=tuple(states),
                )
            )
            current_cycle_id = c_id
            current_hypothesis_id = h_id
            elapsed_seconds = elapsed

    # Real spend comes from the council session logs (LLM cost), not cycle.jsonl.
    today = datetime.datetime.now(UTC).date()
    today_cost_usd = 0.0
    per_cycle_cost: dict[str, float] = defaultdict(float)
    verdicts = _scan_council_sessions(runs_dir)
    for verdict, cycle_id in verdicts:
        per_cycle_cost[cycle_id] += verdict.total_cost_usd
        if verdict.created_at.date() == today:
            today_cost_usd += verdict.total_cost_usd

    active_cycles = [
        cycle.model_copy(update={"cost_usd": per_cycle_cost.get(cycle.cycle_id, 0.0)})
        for cycle in active_cycles
    ]

    recent_verdicts = [
        RecentVerdictInfo(
            timestamp=verdict.created_at,
            hypothesis_id=cycle_hypotheses.get(cycle_id) or cycle_id,
            gate_name=verdict.council_id.value,
            outcome=verdict.chairman_decision,
            snippet=verdict.majority_view[:160],
            session_id=verdict.session_id,
            cycle_id=cycle_id,
        )
        for verdict, cycle_id in verdicts[:10]
    ]

    # Real daily cap + headroom from the BudgetTracker (config + persisted set_cap
    # mutations), never a literal. "Today's burn" stays the council-session spend the
    # UI already labels; the cap/remaining are the tracker's real denominator so the
    # operator sees true headroom on the launch screen.
    daily_cap_usd = read_budget_snapshot().daily_cap_usd
    remaining_budget_usd = max(0.0, daily_cap_usd - today_cost_usd)

    # Pause state is governed by the latest pause/resume event (SSOT shared with the
    # run loop + the state machine's between-gate poll), NOT merely the latest control
    # event — an approve/reject after a pause must not silently flip the label.
    if factory_is_paused(mock_mode=False):
        factory_state: Literal["running", "paused", "human-gated", "idle"] = "paused"
    elif active_cycles:
        factory_state = "running"
    else:
        factory_state = "idle"

    return MissionControlResponse(
        stale=False,
        served_at=datetime.datetime.now(UTC),
        factory_state=factory_state,
        current_cycle_id=current_cycle_id,
        current_hypothesis_id=current_hypothesis_id,
        elapsed_seconds=elapsed_seconds,
        today_cost_usd=today_cost_usd,
        daily_cap_usd=daily_cap_usd,
        remaining_budget_usd=remaining_budget_usd,
        active_cycles=tuple(active_cycles),
        recent_verdicts=tuple(recent_verdicts),
    )


def get_live_cycle_detail(cycle_id: str) -> CycleDetailResponse:
    """Screen 4/5: Live cycle details, logs, and artifacts."""
    logger.info("get_live_cycle_detail(cycle_id=%s) called", cycle_id)
    cycle_id = safe_path_segment(cycle_id, kind="cycle_id")
    runs_dir = runs_root()
    cycle_dir = runs_dir / cycle_id

    logs = ""
    status = "completed"
    elapsed = 0.0
    cost = 0.0
    hypothesis_id = "H-LIVE"
    artifacts = {}

    log_file = cycle_dir / "cycle.jsonl"
    if log_file.exists():
        logs = _tail_log(log_file, _MAX_CYCLE_LOG_LINES)
        c_id, log_h_id, cur_gate, elapsed, cost, states = _parse_cycle_log(log_file, cycle_id)
        resolved = _load_cycle_hypothesis_id(cycle_dir) or log_h_id
        if resolved:
            hypothesis_id = resolved
        if "running" in states:
            status = "running"

    # List the cycle's content-addressed artifacts (hash->sha digest of the file).
    art_dir = cycle_dir / "artifacts"
    for item in _cycle_artifact_paths(art_dir):
        artifacts[item.name] = "sha256:" + hashlib_file(item)

    return CycleDetailResponse(
        stale=False,
        served_at=datetime.datetime.now(UTC),
        cycle_id=cycle_id,
        hypothesis_id=hypothesis_id,
        status=status,
        elapsed_seconds=elapsed,
        cost_usd=cost,
        logs=logs,
        artifacts=artifacts,
    )


def get_live_cycle_execution(cycle_id: str) -> CycleExecutionResponse:
    """Screen: G3 surrogate probe + G4 validation portfolio artifacts for a cycle."""
    logger.info("get_live_cycle_execution(cycle_id=%s) called", cycle_id)
    cycle_id = safe_path_segment(cycle_id, kind="cycle_id")
    runs_dir = runs_root()
    art_dir = runs_dir / cycle_id / "artifacts"

    validation: ValidationResult | None = None
    probe: SurrogateProbeResult | None = None
    for item in _cycle_artifact_paths(art_dir):
        declared = _artifact_type_of(item)
        # Verify-on-read (W2-F integrity boundary): the UI never serves unverified
        # bytes — a tampered ValidationResult/SurrogateProbeResult raises loudly.
        if declared == "ValidationResult":
            validation = load_artifact_verified(item, ValidationResult)
        elif declared == "SurrogateProbeResult":
            probe = load_artifact_verified(item, SurrogateProbeResult)

    return CycleExecutionResponse(
        stale=False,
        served_at=datetime.datetime.now(UTC),
        cycle_id=cycle_id,
        surrogate_probe=probe,
        validation=validation,
    )


def get_live_gate_pipeline(cycle_id: str) -> GatePipelineResponse:
    """Screen 2: Live gate pipeline sequence execution status."""
    logger.info("get_live_gate_pipeline(cycle_id=%s) called", cycle_id)
    cycle_id = safe_path_segment(cycle_id, kind="cycle_id")
    runs_dir = runs_root()
    log_file = runs_dir / cycle_id / "cycle.jsonl"

    gates = [
        {"name": "G0 — Domain", "status": "pending", "duration": 0.0},
        {"name": "G1 — Falsifiability", "status": "pending", "duration": 0.0},
        {"name": "G1.5 — Simulability", "status": "pending", "duration": 0.0},
        {"name": "G2 — Worthiness", "status": "pending", "duration": 0.0},
        {"name": "G2.5 — Tractability", "status": "pending", "duration": 0.0},
        {"name": "G3 — Surrogate", "status": "pending", "duration": 0.0},
        {"name": "G4 — Validation", "status": "pending", "duration": 0.0},
        {"name": "G5 — Interpretation", "status": "pending", "duration": 0.0},
        {"name": "G6 — Human", "status": "pending", "duration": 0.0},
    ]

    if log_file.exists():
        c_id, h_id, cur_gate, elapsed, cost, states = _parse_cycle_log(log_file, cycle_id)
        # Real per-gate wall-clock from the gate_enter -> gate_exit telemetry deltas
        # (NOT a derived constant): a gate with no exit event yet (still running) has
        # no measured duration and stays 0.0.
        durations = _gate_durations(log_file)
        for idx, state in enumerate(states[:len(gates)]):
            gates[idx]["status"] = state
            gate_name = _GATE_ORDER[idx]
            gates[idx]["duration"] = round(durations.get(gate_name, 0.0), 3)

    return GatePipelineResponse(
        stale=False,
        served_at=datetime.datetime.now(UTC),
        cycle_id=cycle_id,
        gates=tuple(gates),
    )


def get_live_verdict(session_id: str) -> VerdictDetailResponse:
    """Screen 3: Live council deliberation details."""
    logger.info("get_live_verdict(session_id=%s) called", session_id)
    session_id = safe_path_segment(session_id, kind="session_id")
    runs_dir = runs_root()

    # The frontend may pass the bare id or the full "session_<id>" file stem.
    candidates = {session_id, f"session_{session_id}"}
    for verdict, _cycle_id in _scan_council_sessions(runs_dir):
        if verdict.session_id in candidates:
            return VerdictDetailResponse(
                stale=False,
                served_at=datetime.datetime.now(UTC),
                verdict=verdict,
            )

    for verdict in _scan_verdict_artifacts(runs_dir):
        if verdict.session_id in candidates:
            return VerdictDetailResponse(
                stale=False,
                served_at=datetime.datetime.now(UTC),
                verdict=verdict,
            )

    raise ValueError(
        f"Verdict session {session_id} not found in live council sessions or artifacts"
    )


def get_live_catalog() -> CatalogListResponse:
    """Screen 6: Live simulator catalog list."""
    logger.info("get_live_catalog() called")
    runs_dir = Path(os.environ.get("FACTORY_RUNS_DIR", "runs"))
    catalog = Catalog(
        registry_path=runs_dir / "catalog" / "registry.sqlite",
        manifest_root=runs_dir / "catalog" / "manifests",
        license_db_path=Path("factory/catalog/data"),
        mock_mode=False,
    )
    entries = catalog.list_entries(EntryStatus.ACTIVE)
    return CatalogListResponse(
        stale=False,
        served_at=datetime.datetime.now(UTC),
        simulators=tuple(e.simulator_id for e in entries),
    )


def get_live_catalog_detail(simulator_id: str) -> CatalogDetailResponse:
    """Screen 6: Live detailed simulator specifications."""
    logger.info("get_live_catalog_detail(simulator_id=%s) called", simulator_id)
    runs_dir = Path(os.environ.get("FACTORY_RUNS_DIR", "runs"))
    catalog = Catalog(
        registry_path=runs_dir / "catalog" / "registry.sqlite",
        manifest_root=runs_dir / "catalog" / "manifests",
        license_db_path=Path("factory/catalog/data"),
        mock_mode=False,
    )
    entry = catalog.get(simulator_id)
    manifest = load_manifest(entry)
    return CatalogDetailResponse(
        stale=False,
        served_at=datetime.datetime.now(UTC),
        simulator_id=entry.simulator_id,
        version=manifest.schema_version,
        license=manifest.license,
        maintenance_status="active",
        capabilities=manifest.capabilities.computed_observables,
        container_sha=entry.image_sha,
        dependencies={n.name: n.version for n in manifest.dependency_graph.nodes},
    )


def get_live_ledger_search() -> LedgerSearchResponse:
    """Screen 7: Live evidence ledger search browser."""
    logger.info("get_live_ledger_search() called")
    runs_dir = Path(os.environ.get("FACTORY_RUNS_DIR", "runs"))
    ledger_db = runs_dir / "ledger.db"

    # Auto-initialize SQLite database connection via Ledger if missing
    ledger = Ledger(db_path=ledger_db, artifact_root=runs_dir)
    entries = ledger.query(LedgerQuery(limit=100))
    return LedgerSearchResponse(
        stale=False,
        served_at=datetime.datetime.now(UTC),
        results=tuple(entries),
        total_count=len(entries),
    )


def get_live_ledger_detail(entry_id: str) -> LedgerDetailResponse:
    """Screen 7: Live detailed evidence ledger row."""
    logger.info("get_live_ledger_detail(entry_id=%s) called", entry_id)
    entry_id = safe_path_segment(entry_id, kind="entry_id")
    runs_dir = runs_root()
    ledger = Ledger(db_path=runs_dir / "ledger.db", artifact_root=runs_dir)

    try:
        entry = ledger.get_by_hash(entry_id)
    except Exception as exc:
        # Fallback query by hypothesis ID
        entries = ledger.get_by_id(HypothesisId(entry_id))
        if entries:
            entry = entries[0]
        else:
            raise ValueError(f"Ledger entry {entry_id} not found") from exc

    return LedgerDetailResponse(stale=False, served_at=datetime.datetime.now(UTC), entry=entry)


def inspect_hypothesis(hypothesis_id: str, *, mock_mode: bool) -> list[EvidenceLedgerEntry]:
    """Resolve a hypothesis id (full or 7-char prefix) to its ledger entries (§5.4).

    Backs ``factory inspect <hypothesis-id>``. A full id matches exactly; a short
    prefix (the form the UI shows) is resolved against the ledger — exactly one
    hypothesis matching proceeds, ``AmbiguousHypothesisId`` is raised when ≥2
    distinct hypotheses share the prefix (the operator must disambiguate), and
    ``CycleNotFound`` when none match. Returns every ledger entry for the resolved
    hypothesis (a hypothesis may close more than once across re-litigation).
    """
    runs_dir = mutation_runs_dir(mock_mode=mock_mode)
    ledger_db = runs_dir / "ledger.db"
    if mock_mode and ledger_db.exists():
        try:
            return _inspect_ledger(ledger_db, runs_dir, hypothesis_id)
        except CycleNotFound:
            pass
    elif not mock_mode:
        return _inspect_ledger(ledger_db, runs_dir, hypothesis_id)

    if mock_mode:
        fixture_entries = list(get_mock_inspect_entries(hypothesis_id))
        if fixture_entries:
            return fixture_entries

    raise CycleNotFound(f"No ledger entry for hypothesis {hypothesis_id!r}.")


def _inspect_ledger(
    ledger_db: Path, artifact_root: Path, hypothesis_id: str
) -> list[EvidenceLedgerEntry]:
    """Resolve an exact or prefix hypothesis id against one durable ledger."""
    ledger = Ledger(db_path=ledger_db, artifact_root=artifact_root)
    try:
        return _resolve_hypothesis_entries(ledger, hypothesis_id)
    finally:
        ledger.close()


def _resolve_hypothesis_entries(
    ledger: Ledger, hypothesis_id: str
) -> list[EvidenceLedgerEntry]:
    """Resolve a hypothesis id using the operator inspect ambiguity contract."""
    exact = ledger.get_by_id(HypothesisId(hypothesis_id))
    if exact:
        return exact

    # Prefix resolution: group all ledger entries by hypothesis id, keep those whose
    # id starts with the supplied prefix. The candidate SET (distinct hypotheses)
    # decides ambiguity, not the entry count.
    by_hypothesis: dict[str, list[EvidenceLedgerEntry]] = defaultdict(list)
    for entry in ledger.query(LedgerQuery(limit=1000)):
        by_hypothesis[str(entry.hypothesis_id)].append(entry)

    matches = sorted(h for h in by_hypothesis if h.startswith(hypothesis_id))
    if len(matches) > 1:
        raise AmbiguousHypothesisId(
            f"Hypothesis prefix {hypothesis_id!r} matched {len(matches)} hypotheses: "
            + ", ".join(matches)
        )
    if not matches:
        raise CycleNotFound(f"No ledger entry for hypothesis {hypothesis_id!r}.")
    return by_hypothesis[matches[0]]


def _approval_projection(cycle_dir: Path) -> tuple[str | None, datetime.datetime | None]:
    """Project the live G6 approval (approver, approved_at) for a report's cycle.

    The stored RunReport is immutable and always ``g6_approved=False`` (the writer
    never self-grants approval); the human G6 decision lives as an append-only
    ``FactoryControlEvent`` the operator wrote out-of-band. This joins the cycle's
    latest approve/reject decision via the SSOT ``_latest_g6_decision`` (the same
    reader the G6 dispatcher uses): an ``approve`` surfaces its operator + invoked_at;
    anything else (no decision, or a later ``reject`` overriding an earlier approve)
    projects (None, None). Read-only — never mutates the report artifact.
    """
    decision = _latest_g6_decision(cycle_dir, cycle_dir.name)
    if decision is None or decision.event_type != "approve":
        return None, None
    return decision.operator, decision.invoked_at


def get_live_report(report_id: str) -> ReportDetailResponse:
    """Screen 8: Live auto-generated research paper report.

    A RunReport is content-addressed: its filename stem IS its provenance hash, so a
    report id resolves to ``<cycle>/artifacts/<report_id>.json`` directly. The match
    is confirmed via ``load_artifact_verified`` (verify-on-read) so a tampered report
    is never served to the UI. ``approved_by`` / ``approved_at`` are an additive
    projection of the latest G6 ``approve`` event for the owning cycle — the immutable
    report stays ``g6_approved=False``; the operator-facing view reflects the decision.
    """
    logger.info("get_live_report(report_id=%s) called", report_id)
    report_id = safe_path_segment(report_id, kind="report_id")
    runs_dir = runs_root()

    for cycle_dir in _iter_cycle_dirs(runs_dir):
        for item in _cycle_artifact_paths(cycle_dir / "artifacts"):
            if item.stem != report_id or _artifact_type_of(item) != "RunReport":
                continue
            report = load_artifact_verified(item, RunReport)
            approved_by, approved_at = _approval_projection(cycle_dir)
            return ReportDetailResponse(
                stale=False,
                served_at=datetime.datetime.now(UTC),
                report=report,
                approved_by=approved_by,
                approved_at=approved_at,
            )

    raise ValueError(f"Report {report_id} not found in live artifacts")


def get_live_approval_queue() -> G6QueueResponse:
    """Screen 9: Live queue of preprints awaiting G6 human gate clearance.

    Lists every persisted, not-yet-approved RunReport across all cycles. Each report
    is loaded through ``load_artifact_verified`` (the W2-F integrity boundary) so a
    tampered preprint cannot reach the human approval queue.
    """
    logger.info("get_live_approval_queue() called")
    runs_dir = runs_root()
    pending: list[RunReport] = []

    for cycle_dir in _iter_cycle_dirs(runs_dir):
        for item in _cycle_artifact_paths(cycle_dir / "artifacts"):
            if _artifact_type_of(item) != "RunReport":
                continue
            report = load_artifact_verified(item, RunReport)
            if not report.g6_approved:
                pending.append(report)

    return G6QueueResponse(
        stale=False,
        served_at=datetime.datetime.now(UTC),
        pending_reports=tuple(pending),
    )


def get_live_literature_run(run_id: str) -> LiteratureRunResponse:
    """Screen 10: Live Literature Discovery / OpenAlex graph projection."""
    logger.info("get_live_literature_run(run_id=%s) called", run_id)
    run_id = safe_path_segment(run_id, kind="literature_run_id")
    if run_id == _LATEST_LITERATURE_RUN_ID:
        latest = _latest_literature_run_candidate(runs_root())
        if latest is None:
            raise ValueError("No literature runs found")
        graph_db, resolved_run_id = latest
        return _literature_response_from_graph(graph_db, resolved_run_id)

    for graph_db in _literature_graph_candidates(runs_root(), run_id):
        store = OpenAlexGraphStore(graph_db)
        try:
            record = store.run_record(run_id)
            if record is None and graph_db.parent.name == run_id:
                latest_run_id = store.latest_run_id()
                record = store.run_record(latest_run_id) if latest_run_id is not None else None
            if record is not None:
                return _literature_response(
                    store, record.run_id, record.seed_work_ids, record.policy
                )
        finally:
            store.close()
    raise ValueError(f"Literature run {run_id} not found")


def _literature_graph_candidates(runs_dir: Path, run_id: str) -> Iterator[Path]:
    """Yield existing graph stores that may contain ``run_id``."""
    direct = runs_dir / run_id / "graph.sqlite"
    if direct.is_file():
        yield direct
    for graph_db in _all_literature_graph_candidates(runs_dir):
        if graph_db != direct and graph_db.is_file():
            yield graph_db


def _all_literature_graph_candidates(runs_dir: Path) -> Iterator[Path]:
    """Yield every cycle-level literature graph store under the runs workspace."""
    for graph_db in sorted(runs_dir.glob("*/graph.sqlite")):
        if graph_db.is_file():
            yield graph_db


def _latest_literature_run_candidate(runs_dir: Path) -> tuple[Path, str] | None:
    """Return the graph path and run id for the most recent stored traversal."""
    latest_graph_db: Path | None = None
    latest_run_id: str | None = None
    latest_started_at: str | None = None
    for graph_db in _all_literature_graph_candidates(runs_dir):
        store = OpenAlexGraphStore(graph_db)
        try:
            run_id = store.latest_run_id()
            if run_id is None:
                continue
            record = store.run_record(run_id)
            if record is None:
                continue
            if latest_started_at is None or (record.started_at, record.run_id) > (
                latest_started_at,
                latest_run_id or "",
            ):
                latest_graph_db = graph_db
                latest_run_id = record.run_id
                latest_started_at = record.started_at
        finally:
            store.close()
    if latest_graph_db is None or latest_run_id is None:
        return None
    return latest_graph_db, latest_run_id


def _literature_response_from_graph(graph_db: Path, run_id: str) -> LiteratureRunResponse:
    store = OpenAlexGraphStore(graph_db)
    try:
        record = store.run_record(run_id)
        if record is None:
            raise ValueError(f"Literature run {run_id} not found")
        return _literature_response(store, record.run_id, record.seed_work_ids, record.policy)
    finally:
        store.close()


def _literature_response(
    store: OpenAlexGraphStore,
    run_id: str,
    seed_work_ids: tuple[str, ...],
    policy: dict[str, str | int | float | bool | None],
) -> LiteratureRunResponse:
    """Project a verified graph-store traversal into the operator response schema."""
    works = store.ranked_works(run_id)
    seed_query = ", ".join(seed_work_ids)
    ranked = rank_papers(works, seed_query=seed_query)
    role_by_work_id = {ranked_paper.work_id: ranked_paper.role.value for ranked_paper in ranked}
    return LiteratureRunResponse(
        stale=False,
        served_at=datetime.datetime.now(UTC),
        run_id=run_id,
        seed_query=seed_query,
        seed_work_ids=seed_work_ids,
        policy=policy,
        nodes=tuple(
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
        ),
        edges=tuple(
            LiteratureGraphEdge(
                source_work_id=edge.source_work_id,
                target_work_id=edge.target_work_id,
                edge_kind=_literature_edge_kind(edge.edge_kind),
            )
            for edge in store.edges_for_run(run_id)
        ),
        promoted_work_ids=tuple(work.work_id for work in works[:_promote_top_k(policy)]),
        stats=store.summary(run_id),
    )


def _promote_top_k(policy: dict[str, str | int | float | bool | None]) -> int:
    raw = policy.get(_PROMOTE_TOP_K_POLICY_KEY)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError(
            f"Literature traversal policy {_PROMOTE_TOP_K_POLICY_KEY!r} "
            "must be a non-negative integer"
        )
    return raw


def _literature_edge_kind(value: str) -> Literal["backward", "forward", "related"]:
    if value == "backward":
        return "backward"
    if value == "forward":
        return "forward"
    if value == "related":
        return "related"
    raise ValueError(f"Unexpected literature edge kind: {value}")


def get_live_settings() -> SettingsResponse:
    """Screen 11: Live configuration settings."""
    logger.info("get_live_settings() called")
    lineup = load_lineup(_council_lineup_path())

    active_lineup = [
        {"model_id": model_id, "persona": persona.value, "enabled": True}
        for model_id, persona in lineup.persona_assignment.items()
    ]

    # Real caps AND burn from the BudgetTracker (config + persisted set_cap
    # mutations) — never literals. The meter denominators and numerators are both the
    # tracker's own ledgered figures, so the Settings screen shows a real meter over a
    # real denominator (spec §13: never bypass the tracker).
    snapshot = read_budget_snapshot()

    return SettingsResponse(
        stale=False,
        served_at=datetime.datetime.now(UTC),
        budgets={
            "aggregate_cap_usd": round(snapshot.aggregate_cap_usd, 6),
            "aggregate_burn_usd": round(snapshot.aggregate_used_usd, 6),
            "daily_cap_usd": round(snapshot.daily_cap_usd, 6),
            "daily_burn_usd": round(snapshot.daily_used_usd, 6),
            "per_hypothesis_cap_usd": round(snapshot.per_hypothesis_cap_usd, 6),
        },
        rate_limits=read_rate_limits(),
        active_lineup=tuple(active_lineup),
    )


def get_live_telemetry() -> TelemetryResponse:
    """Live aggregates over the runs workspace for the Mission Control monitors."""
    logger.info("get_live_telemetry() called")
    runs_dir = Path(os.environ.get("FACTORY_RUNS_DIR", "runs"))

    hypotheses: set[str] = set()
    cycles_total = 0
    gate_pass: dict[str, int] = defaultdict(int)
    gate_fail: dict[str, int] = defaultdict(int)

    for cycle_dir in _iter_cycle_dirs(runs_dir):
        log_file = cycle_dir / "cycle.jsonl"
        if not log_file.exists():
            continue
        cycles_total += 1
        with open(log_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = rec.get("payload", {})
                hid = payload.get("hypothesis_id")
                if hid:
                    hypotheses.add(str(hid))
                if rec.get("event") == "factory.state_machine.gate_exit":
                    gate = payload.get("gate")
                    if gate:
                        if payload.get("outcome") in ("pass", "passed", "qualified"):
                            gate_pass[gate] += 1
                        else:
                            gate_fail[gate] += 1

    seen = set(gate_pass) | set(gate_fail)
    ordered_gates = [g for g in _GATE_ORDER if g in seen] + sorted(seen - set(_GATE_ORDER))
    gate_outcomes = tuple(
        GateOutcomeCount(gate=g, passed=gate_pass.get(g, 0), failed=gate_fail.get(g, 0))
        for g in ordered_gates
    )

    cost_by_day: dict[str, float] = defaultdict(float)
    total_cost = 0.0
    deliberations = 0
    with_dissent = 0
    for verdict, _cycle_id in _scan_council_sessions(runs_dir):
        deliberations += 1
        total_cost += verdict.total_cost_usd
        cost_by_day[verdict.created_at.date().isoformat()] += verdict.total_cost_usd
        if verdict.preserved_dissents:
            with_dissent += 1

    dissent_rate = (with_dissent / deliberations) if deliberations else 0.0
    cost_series = tuple(
        DailyCost(date=day, cost_usd=round(amount, 6))
        for day, amount in sorted(cost_by_day.items())
    )

    return TelemetryResponse(
        stale=False,
        served_at=datetime.datetime.now(UTC),
        hypotheses_total=len(hypotheses),
        cycles_total=cycles_total,
        total_cost_usd=round(total_cost, 6),
        gate_outcomes=gate_outcomes,
        cost_by_day=cost_series,
        council_deliberations=deliberations,
        council_dissent_rate=round(dissent_rate, 4),
    )


def get_live_provenance() -> ProvenanceResponse:
    """Real build/runtime identity: git commit/branch plus live-activity flag."""
    logger.info("get_live_provenance() called")
    runs_dir = Path(os.environ.get("FACTORY_RUNS_DIR", "runs"))
    short, full, branch = _git_identity()
    running = any(_cycle_is_active(cd / "cycle.jsonl") for cd in _iter_cycle_dirs(runs_dir))
    return ProvenanceResponse(
        stale=False,
        served_at=datetime.datetime.now(UTC),
        git_commit=short,
        git_commit_full=full,
        git_branch=branch,
        factory_running=running,
    )


def _check_config_ready() -> ReadinessCheck:
    """Readiness probe: the bundled config tree resolves and the lineup is loadable.

    A probe, not an integrity boundary — a resolution/load failure is reported as
    ``ok=False`` with a short, client-safe reason rather than raised, so the
    orchestrator sees "not ready" instead of a 500.
    """
    try:
        config_dir = config_file().parent
        if not config_dir.is_dir():
            return ReadinessCheck(name="config", ok=False, detail="config dir missing")
        load_lineup(_council_lineup_path())
    except ConfigDirNotFound:
        return ReadinessCheck(name="config", ok=False, detail="config dir not resolvable")
    except Exception:  # noqa: BLE001 — a probe reports failure, never crashes the endpoint
        return ReadinessCheck(name="config", ok=False, detail="council lineup not loadable")
    return ReadinessCheck(name="config", ok=True, detail="config resolved")


def _check_runs_dir_ready(runs_dir: Path) -> ReadinessCheck:
    """Readiness probe: the runs/ workspace root exists and is writable.

    Writability is proven by creating and removing a probe file (a stat alone does
    not prove the mount is writable). Reported as ``ok=False`` on any failure.
    """
    try:
        runs_dir.mkdir(parents=True, exist_ok=True)
        probe = runs_dir / f".readiness-{uuid.uuid4().hex}.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError:
        return ReadinessCheck(name="runs_dir", ok=False, detail="runs dir not writable")
    return ReadinessCheck(name="runs_dir", ok=True, detail="runs dir writable")


def _check_ledger_ready(runs_dir: Path) -> ReadinessCheck:
    """Readiness probe: the evidence ledger is reachable (connect + cheap query).

    Opening the Ledger initializes/validates the SQLite schema; a bounded query
    confirms it is queryable. Reported as ``ok=False`` on any failure.
    """
    try:
        ledger = Ledger(db_path=runs_dir / "ledger.db", artifact_root=runs_dir)
        ledger.query(LedgerQuery(limit=1))
    except Exception:  # noqa: BLE001 — a probe reports failure, never crashes the endpoint
        return ReadinessCheck(name="ledger", ok=False, detail="ledger not reachable")
    return ReadinessCheck(name="ledger", ok=True, detail="ledger reachable")


def check_readiness() -> tuple[ReadinessCheck, ...]:
    """Run every readiness dependency probe and return their results.

    Backs ``GET /api/ready``: config resolves + loads, the runs/ workspace is
    writable, and the ledger is reachable. Each probe is self-contained and
    failure-tolerant (reports ``ok=False`` rather than raising) so the endpoint can
    map the aggregate to 200/503 without leaking a stack trace.
    """
    runs_dir = runs_root()
    return (
        _check_config_ready(),
        _check_runs_dir_ready(runs_dir),
        _check_ledger_ready(runs_dir),
    )


# Directory (under the resolved runs/ root) holding operator-process state: the
# single-flight run lockfile (process_registry) AND the operator.jsonl audit log.
# Matches process_registry._OPERATOR_DIRNAME (the shared "_operator" convention); the
# "_" prefix keeps it out of the cycle scanner.
_OPERATOR_DIRNAME: str = "_operator"
_OPERATOR_AUDIT_LOG_NAME: str = "operator.jsonl"

# Field names whose VALUES are redacted in the operator audit log. The audit trail is
# an integrity record, not a secret store: a token/credential must never be persisted
# even to an internal log (SOFTWARE_DESIGN integrity-boundary redaction rule).
_AUDIT_REDACTED_KEYS: frozenset[str] = frozenset(
    {"token", "signature", "authorization", "api_key", "secret", "password"}
)


def _redact_audit_args(args: dict[str, object]) -> dict[str, object]:
    """Redact secret-bearing values before they reach the audit log (SSOT redaction)."""
    return {
        key: ("***redacted***" if key.lower() in _AUDIT_REDACTED_KEYS else value)
        for key, value in args.items()
    }


def append_operator_event(
    *,
    event: str,
    actor: str,
    outcome: Literal["ok", "error"],
    mock_mode: bool,
    command: str | None = None,
    route: str | None = None,
    args: dict[str, object] | None = None,
    detail: str | None = None,
) -> None:
    """Append one structured record to ``<runs>/_operator/operator.jsonl`` (spec §5.1.7).

    The auditable mutation trail the operator design depends on: every CLI command
    and every HTTP mutation appends one JSON line here (``event=command`` /
    ``event=http_request``) recording who did what and whether it succeeded. Secret
    values are redacted (integrity boundary — a token never lands in the log). In
    mock mode the log lands in the isolated mock workspace so a mock invocation never
    writes the real audit trail. Append failures are logged but never crash the
    command — losing one audit line must not abort the operator action it records.
    """
    runs_dir = mutation_runs_dir(mock_mode=mock_mode)
    log_dir = runs_dir / _OPERATOR_DIRNAME
    record: dict[str, object] = {
        "ts": datetime.datetime.now(UTC).isoformat(),
        "event": event,
        "actor": actor,
        "outcome": outcome,
    }
    if command is not None:
        record["command"] = command
    if route is not None:
        record["route"] = route
    if args:
        record["args"] = _redact_audit_args(args)
    if detail is not None:
        record["detail"] = detail
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / _OPERATOR_AUDIT_LOG_NAME, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
            f.flush()
    except OSError as exc:
        logger.warning("Failed to append operator audit event %r: %s", event, exc)


def _atomic_write_event(events_dir: Path, event: FactoryControlEvent) -> str:
    """Persist a control event durably and return its opaque id (filename stem).

    The event is written to a temp file in the same directory, fsynced, then
    atomically renamed into place, so a reader never observes a half-written event
    and a crash mid-write leaves no torn file. The returned id is the stem only —
    never a server-absolute path, which must not cross the trust boundary.
    """
    events_dir.mkdir(parents=True, exist_ok=True)
    event_id = event.invoked_at.strftime("%Y%m%dT%H%M%S_%f")
    final_path = events_dir / f"{event_id}.json"
    tmp_path = events_dir / f".{event_id}.json.tmp"
    payload = event.model_dump_json(indent=2)
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, final_path)
    return event_id


def write_control_event(
    *, action: Literal["pause", "resume"], operator: str, mock_mode: bool
) -> ControlActionResponse:
    """Append a FactoryControlEvent to <runs>/_control/events and report the new state.

    Phase A mutations are append-only events that the state machine consumes; this
    writer does not transition gates itself (spec 015 §5.1, §1). In mock mode the
    event is written into the isolated mock workspace, never the real runs/ tree.
    """
    logger.info("write_control_event(action=%s, operator=%s, mock=%s)", action, operator, mock_mode)
    runs_dir = mutation_runs_dir(mock_mode=mock_mode)
    events_dir = runs_dir / "_control" / "events"

    now = datetime.datetime.now(UTC)
    event = FactoryControlEvent(
        artifact_type="FactoryControlEvent",
        created_at=now,
        provenance_hash="0" * 64,
        parent_hashes=(),
        event_type=action,
        target_id=None,
        reason=None,
        operator=operator,
        invoked_at=now,
    )
    event = event.model_copy(update={"provenance_hash": event.compute_hash()})
    event_id = _atomic_write_event(events_dir, event)

    if action == "pause":
        state: Literal["running", "paused", "human-gated", "idle"] = "paused"
    else:
        running = any(_cycle_is_active(cd / "cycle.jsonl") for cd in _iter_cycle_dirs(runs_dir))
        state = "running" if running else "idle"

    return ControlActionResponse(
        stale=False,
        served_at=now,
        action=action,
        factory_state=state,
        event_id=event_id,
    )


# The pause/resume control events (a subset of the FactoryControlEvent enum); approve
# / reject / abort never flip the run loop's pause state, so the pause reader filters
# to exactly these two. SSOT for "which events gate execution".
_PAUSE_RESUME_EVENT_TYPES: frozenset[str] = frozenset({"pause", "resume"})

# How often the multi-cycle loop re-reads the control events while parked on a pause.
# Infrastructure config (responsiveness vs. filesystem churn); overridable via
# FACTORY_PAUSE_POLL_SECONDS. The same seam the state machine (W4b) polls between
# gates, so both honor one operator pause.
_DEFAULT_PAUSE_POLL_SECONDS: float = 2.0


def _latest_pause_resume_event(runs_dir: Path) -> FactoryControlEvent | None:
    """Return the most recent persisted pause/resume event, ignoring G6 decisions.

    Pause state is governed ONLY by pause/resume events: an approve/reject written
    after a pause must NOT silently un-pause the loop. Events are timestamp-named
    (``%Y%m%dT%H%M%S_%f``), so lexicographic order is chronological; this returns the
    newest event whose type is pause or resume, or None when neither has occurred.
    """
    events_dir = runs_dir / "_control" / "events"
    if not events_dir.is_dir():
        return None
    for path in sorted(events_dir.glob("*.json"), reverse=True):
        try:
            with open(path, encoding="utf-8") as f:
                event = FactoryControlEvent.model_validate(json.load(f))
        except Exception as exc:  # noqa: BLE001 — one torn event must not blind the reader
            logger.warning("Failed to read control event %s: %s", path, exc)
            continue
        if event.event_type in _PAUSE_RESUME_EVENT_TYPES:
            return event
    return None


def factory_is_paused(*, mock_mode: bool) -> bool:
    """Whether the operator has paused the factory (latest pause/resume event is pause).

    The SINGLE source of truth for the pause control, shared across the operator's
    multi-cycle loop, the mission-control label, and (cross-module contract) the
    state machine's intra-cycle between-gate poll: all three answer "is the factory
    paused?" by reading the SAME persisted pause/resume events. Returns True iff the
    most recent pause/resume event is a ``pause`` (a later ``resume`` clears it).
    """
    latest = _latest_pause_resume_event(mutation_runs_dir(mock_mode=mock_mode))
    return latest is not None and latest.event_type == "pause"


def _pause_poll_seconds() -> float:
    """Poll cadence (seconds) while parked on a pause; FACTORY_PAUSE_POLL_SECONDS override."""
    return _env_float("FACTORY_PAUSE_POLL_SECONDS", _DEFAULT_PAUSE_POLL_SECONDS)


def wait_while_paused(
    *,
    mock_mode: bool,
    should_stop: Callable[[], bool] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Block while the factory is paused; return True if it resumed, False if stopped.

    Honors the operator pause as a REAL control (not a cosmetic label): the
    multi-cycle loop calls this between cycles, so a ``pause`` event halts the loop
    before the next budget-spending cycle starts and a later ``resume`` lets it
    proceed. Polls the persisted pause/resume events every ``_pause_poll_seconds``;
    returns immediately (True) when not paused. ``should_stop`` (e.g. a SIGINT flag)
    lets a parked loop exit cleanly without waiting for a resume — it returns False
    so the caller stops rather than runs another cycle. ``sleep`` is injectable so
    tests drive the wait deterministically without real time.
    """
    if not factory_is_paused(mock_mode=mock_mode):
        return True
    logger.info("Factory paused by operator control event; halting the multi-cycle loop.")
    poll = _pause_poll_seconds()
    while factory_is_paused(mock_mode=mock_mode):
        if should_stop is not None and should_stop():
            logger.info("Stop requested while paused; exiting the loop without resuming.")
            return False
        sleep(poll)
    logger.info("Factory resumed by operator control event; continuing the multi-cycle loop.")
    return True


def resolve_cycle_for_report(report_hash: str, *, mock_mode: bool) -> str | None:
    """Find the cycle id that owns a given RunReport provenance hash (RISK-8).

    The G6 dispatcher (state_machine.gates) discovers the operator's decision by
    matching ``FactoryControlEvent.target_id == cycle_id``, but the UI approves a
    *report* (it knows the report hash, not the cycle id). This bridges the two:
    a RunReport is content-addressed as ``<cycle>/artifacts/<report_hash>.json``, so
    the owning cycle is the directory that contains it. The report is verified on
    read so a tampered preprint cannot be approved by hash collision. Returns None
    when no cycle holds that report (e.g. mock mode, or a stale/unknown hash).
    """
    runs_dir = mutation_runs_dir(mock_mode=mock_mode)
    for cycle_dir in _iter_cycle_dirs(runs_dir):
        candidate = cycle_dir / "artifacts" / f"{report_hash}.json"
        if not candidate.is_file() or _artifact_type_of(candidate) != "RunReport":
            continue
        # Confirm integrity before binding a human decision to this cycle.
        load_artifact_verified(candidate, RunReport)
        return cycle_dir.name
    return None


def record_g6_decision(
    *,
    decision: Literal["approve", "reject"],
    report_hash: str,
    operator: str,
    reason: str | None,
    mock_mode: bool,
) -> G6DecisionResponse:
    """Durably persist a G6 human-gate approval/rejection as a FactoryControlEvent.

    The decision is written atomically to <runs>/_control/events as an auditable
    FactoryControlEvent (event_type approve/reject) that the StateMachine's G6
    dispatcher consumes (RISK-8 / cross-module contract #5). The event's ``target_id``
    is the OWNING CYCLE id (resolved from the report hash) — NOT the report hash —
    because the G6 dispatcher matches ``target_id == cycle_id``; recording the report
    hash there would leave the gate forever PARKED. The report hash is preserved in
    the response (what the UI addressed) and folded into the audit ``reason``. When
    the report's cycle cannot be resolved (e.g. an unknown hash, or mock mode where
    no real cycle exists), the event still records against the report hash so the
    decision is durable and auditable, but it will not satisfy the G6 dispatcher.
    In mock mode it lands in the isolated mock workspace, never the real runs/ tree.
    """
    logger.info(
        "record_g6_decision(decision=%s, report_hash=%s, operator=%s, mock=%s)",
        decision,
        report_hash,
        operator,
        mock_mode,
    )
    runs_dir = mutation_runs_dir(mock_mode=mock_mode)
    events_dir = runs_dir / "_control" / "events"

    cycle_id = resolve_cycle_for_report(report_hash, mock_mode=mock_mode)
    # The discoverable key for the G6 dispatcher is the owning cycle id; fall back to
    # the report hash only when no cycle owns the report (durable, but not gate-bound).
    event_target = cycle_id if cycle_id is not None else report_hash
    audit_reason = _g6_audit_reason(report_hash, reason)

    now = datetime.datetime.now(UTC)
    event = FactoryControlEvent(
        artifact_type="FactoryControlEvent",
        created_at=now,
        provenance_hash="0" * 64,
        parent_hashes=(),
        event_type=decision,
        target_id=event_target,
        reason=audit_reason,
        operator=operator,
        invoked_at=now,
    )
    event = event.model_copy(update={"provenance_hash": event.compute_hash()})
    event_id = _atomic_write_event(events_dir, event)

    return G6DecisionResponse(
        stale=False,
        served_at=now,
        decision=decision,
        target_id=report_hash,
        operator=operator,
        recorded=True,
        event_id=event_id,
    )


def _g6_audit_reason(report_hash: str, reason: str | None) -> str:
    """Fold the report hash into the persisted decision reason for audit + traceback.

    The event's ``target_id`` carries the cycle id (what the G6 dispatcher matches),
    so the report hash is preserved here to keep the decision traceable back to the
    exact preprint the operator acted on.
    """
    tag = f"report={report_hash}"
    return f"{tag}; {reason}" if reason else tag


def start_factory_run(
    *, seed: str, cycles: int, max_cycles: int, mock_mode: bool
) -> StartRunResponse:
    """Launch a live research cycle by spawning `factory start --seed <seed>`.

    The run executes out-of-process (it owns the live state machine for its
    lifetime) and streams telemetry into runs/<cycle_id>, which the read endpoints
    already project. The launcher mints the FIRST cycle's unique id (timestamp+uuid)
    and passes it to the child via ``--cycle-id`` so launcher and child agree on the
    workspace (no more colliding ``live-cycle-1``); the UI gets that real id back.

    Concurrency is single-flight: the ProcessRegistry acquires an OS-level
    exclusive lock before spawning (atomic acquire-or-fail, not a check-then-act
    glob scan), so two concurrent ``POST /api/start`` requests cannot both launch
    into one workspace — the loser is reported ``already_running``. The launched
    PID is tracked so the server can reap it and terminate it on shutdown rather
    than orphaning a budget-spending run.

    Inputs are bounded by the caller: ``cycles`` in [1, ``max_cycles``] and a
    capped ``seed`` length (the HTTP layer enforces both before this is reached).
    In mock mode no subprocess is spawned and nothing is written to real runs/.
    """
    seed = seed.strip()
    if not seed:
        raise ValueError("A non-empty seed topic is required to launch a run.")
    if cycles < 1:
        raise ValueError("cycles must be at least 1.")
    if cycles > max_cycles:
        raise ValueError(f"cycles must not exceed {max_cycles}.")

    now = datetime.datetime.now(UTC)

    if mock_mode:
        # Dev/test ergonomics: report a simulated launch without spawning a real
        # budget-spending run or touching the real runs/ workspace.
        return StartRunResponse(
            stale=False,
            served_at=now,
            status="launched",
            seed=seed,
            cycles=cycles,
            cycle_id=str(new_cycle_id("mock-cycle")),
            detail="Mock mode: simulated launch; no live run spawned.",
        )

    runs_dir = runs_root()
    registry = get_registry(runs_dir)
    cycle_id = new_cycle_id()
    cmd = build_run_command(seed=seed, cycles=cycles, cycle_id=str(cycle_id))

    # Single-flight launch: the registry acquires an OS-level exclusive lock
    # BEFORE spawning, so two concurrent POST /api/start requests cannot both
    # launch into one workspace (the old _cycle_is_active glob scan was a TOCTOU
    # race). The launched run's PID is tracked for reaping + shutdown termination.
    try:
        run = registry.launch(cycle_id=str(cycle_id), cmd=cmd)
    except RunAlreadyActive as exc:
        return StartRunResponse(
            stale=False,
            served_at=now,
            status="already_running",
            seed=seed,
            cycles=cycles,
            cycle_id=exc.active_cycle_id,
            detail=(
                f"A run is already active ({exc.active_cycle_id}); "
                "stop it before launching another."
            ),
        )

    return StartRunResponse(
        stale=False,
        served_at=now,
        status="launched",
        seed=seed,
        cycles=cycles,
        cycle_id=run.cycle_id,
        detail=f"Launched factory start --seed {seed!r} (--cycles {cycles}).",
    )


# --------------------------------------------------------------------------
# Private Query Helpers
# --------------------------------------------------------------------------

def _tail_log(log_file: Path, max_lines: int) -> str:
    """Return at most the last ``max_lines`` lines of a cycle log as one string.

    Bounds the response size and memory of the cycle-detail endpoint: a log that
    grows without limit (or is crafted large) yields only its newest tail. When the
    file is truncated a leading marker records how many older lines were dropped so
    the client is not misled into thinking it has the whole log.
    """
    with open(log_file, encoding="utf-8") as f:
        tail: deque[str] = deque(f, maxlen=max_lines)
    body = "".join(tail)
    if len(tail) == max_lines:
        return f"[... truncated to last {max_lines} lines ...]\n{body}"
    return body


# The GateOutcome values (spec §3) that advance the pipeline. The StateMachine
# writes the raw GateOutcome.value into each gate_exit event; for the UI a gate that
# emitted one of these "moved on", everything else (fail/parked/intractable/
# inconclusive) is a non-advancing terminal-ish outcome. ood_escalation also advances
# (G3->G4 oracle-only) so it counts as passed for pipeline display. SSOT for the
# reader so a new GateOutcome forces an explicit decision here.
_ADVANCING_GATE_OUTCOMES: frozenset[str] = frozenset(
    {"pass", "passed", "qualified", "ood_escalation"}
)

# Zero-padded full-hash artifact filenames are <hash>.json; the orchestrator-owned
# index/ manifest files in artifacts/ are excluded from artifact scans.
_ARTIFACTS_INDEX_FILENAME: str = "INDEX.json"

# Canonical gate sequence (bare ids, spec §3 G0..G6) — the SSOT the cycle-log readers
# share for ordering and for the gate_enter/gate_exit -> position mapping. A gate's
# position in this tuple is its column in the pipeline view and its slot in the
# per-cycle gate_states list.
_GATE_ORDER: tuple[str, ...] = ("G0", "G1", "G1.5", "G2", "G2.5", "G3", "G4", "G5", "G6")
_GATE_TO_INDEX: dict[str, int] = {gate: idx for idx, gate in enumerate(_GATE_ORDER)}


def _gate_durations(log_file: Path) -> dict[str, float]:
    """Measure each gate's real wall-clock from its gate_enter -> gate_exit delta.

    Reads the StateMachine's cycle.jsonl (spec §4.3): a gate's duration is the
    seconds between its ``gate_enter`` and the matching ``gate_exit`` timestamps —
    real telemetry, not a derived constant. A gate that entered but has not exited
    (still running, or the run died mid-gate) is omitted, so the caller renders 0.0
    for it rather than a fabricated number. Unparseable lines are skipped.
    """
    entered_at: dict[str, datetime.datetime] = {}
    durations: dict[str, float] = {}
    with open(log_file, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            event = rec.get("event", "")
            payload = rec.get("payload", {})
            gate = payload.get("gate")
            if gate not in _GATE_TO_INDEX:
                continue
            ts = _parse_iso_ts(rec.get("ts"))
            if event == "factory.state_machine.gate_enter":
                entered_at[gate] = ts
            elif event == "factory.state_machine.gate_exit" and gate in entered_at:
                durations[gate] = max(0.0, (ts - entered_at[gate]).total_seconds())
    return durations


def _cycle_artifact_paths(art_dir: Path) -> Iterator[Path]:
    """Yield each content-addressed artifact file under a cycle's artifacts/ dir.

    Skips the orchestrator-owned INDEX.json (a hash->type map, not an artifact). The
    StateMachine writes one ``<full-hash>.json`` per artifact (W2-A §4); the operator
    only reads these files.
    """
    if not art_dir.is_dir():
        return
    for item in sorted(art_dir.glob("*.json")):
        if item.is_file() and item.name != _ARTIFACTS_INDEX_FILENAME:
            yield item


def _load_cycle_hypothesis_id(cycle_dir: Path) -> str | None:
    """Resolve a cycle's hypothesis id from its persisted artifacts (verified read).

    The StateMachine's cycle.jsonl no longer carries the hypothesis id in gate
    payloads (it lives on the typed artifacts), so the reader resolves it from the
    cycle's HypothesisSpec — falling back to the terminal EvidenceLedgerEntry, then
    the GapCandidate fingerprint. Each artifact is loaded through
    ``load_artifact_verified`` (the W2-F integrity boundary) so the UI never surfaces
    a hypothesis id from tampered bytes. Returns None when the cycle has no artifact
    that names a hypothesis yet (e.g. a G0-only run).
    """
    art_dir = cycle_dir / "artifacts"
    by_type: dict[str, Path] = {}
    for path in _cycle_artifact_paths(art_dir):
        declared = _artifact_type_of(path)
        if declared is not None and declared not in by_type:
            by_type[declared] = path
    if "HypothesisSpec" in by_type:
        spec = load_artifact_verified(by_type["HypothesisSpec"], HypothesisSpec)
        return str(spec.hypothesis_id)
    if "EvidenceLedgerEntry" in by_type:
        entry = load_artifact_verified(by_type["EvidenceLedgerEntry"], EvidenceLedgerEntry)
        return str(entry.hypothesis_id)
    if "GapCandidate" in by_type:
        gap = load_artifact_verified(by_type["GapCandidate"], GapCandidate)
        return str(gap_hypothesis_fingerprint(gap))
    return None


def _artifact_type_of(path: Path) -> str | None:
    """Read the declared ``artifact_type`` of an artifact file without verifying it.

    A cheap discriminator used only to route a file to the right typed
    ``load_artifact_verified`` call; the subsequent verified load is the integrity
    boundary. A torn/unreadable file is skipped (None), never fatal to a scan.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("skipping unreadable artifact %s: %s", path, exc)
        return None
    if not isinstance(data, dict):
        return None
    declared = data.get("artifact_type")
    return str(declared) if isinstance(declared, str) else None


def _parse_cycle_log(
    log_file: Path,
    cycle_id: str,
) -> tuple[str, str | None, str | None, float, float, list[str]]:
    """Parse a cycle's telemetry log into (id, hypothesis_id, current gate, ...).

    Reads the StateMachine's cycle.jsonl (spec §4.3): gate_enter -> mark the gate
    running; gate_exit -> mark it passed iff its raw GateOutcome advances the pipeline
    (``_ADVANCING_GATE_OUTCOMES``), else failed. Cost is summed from any per-event
    cost field. The hypothesis id is NOT in cycle.jsonl events (it lives on the typed
    artifacts), so the live readers resolve it via ``_load_cycle_hypothesis_id``; this
    parser only surfaces it if a legacy/foreign log still embeds it in a payload.
    """
    h_id = None
    cur_gate = None
    elapsed = 0.0
    cost = 0.0
    gate_states = ["pending"] * len(_GATE_ORDER)

    # Bare-gate-id -> pipeline position (the shared SSOT, _GATE_TO_INDEX).
    gate_to_index = _GATE_TO_INDEX

    start_ts = None
    latest_ts = None

    with open(log_file, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                ts_str = rec.get("ts", "")
                ts = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                if start_ts is None:
                    start_ts = ts
                latest_ts = ts

                event = rec.get("event", "")
                payload = rec.get("payload", {})

                # Extract cost
                cost += float(payload.get("cost_usd") or payload.get("total_cost_usd") or 0.0)

                # A legacy/foreign log may still embed the hypothesis id; honor it.
                if "hypothesis_id" in payload:
                    h_id = str(payload["hypothesis_id"])

                # Parse gate execution states
                if event == "factory.state_machine.gate_enter":
                    gate = payload.get("gate")
                    if gate in gate_to_index:
                        gate_states[gate_to_index[gate]] = "running"
                        cur_gate = f"{gate} — running"
                elif event == "factory.state_machine.gate_exit":
                    gate = payload.get("gate")
                    outcome = payload.get("outcome", "passed")
                    if gate in gate_to_index:
                        gate_states[gate_to_index[gate]] = (
                            "passed" if outcome in _ADVANCING_GATE_OUTCOMES else "failed"
                        )

            except Exception:
                pass

    if start_ts and latest_ts:
        elapsed = (latest_ts - start_ts).total_seconds()

    return cycle_id, h_id, cur_gate, elapsed, cost, gate_states


def _scan_verdict_artifacts(runs_dir: Path) -> list[CouncilVerdict]:
    """Scan every cycle's artifacts/ dir for persisted CouncilVerdict artifacts.

    Each candidate is loaded through ``load_artifact_verified`` (the W2-F integrity
    boundary) so a tampered verdict is caught rather than served; an unreadable file
    is skipped so one bad artifact never sinks the scan. Returned newest-first.
    """
    verdicts: list[CouncilVerdict] = []
    for cycle_dir in _iter_cycle_dirs(runs_dir):
        for item in _cycle_artifact_paths(cycle_dir / "artifacts"):
            if _artifact_type_of(item) != "CouncilVerdict":
                continue
            verdicts.append(load_artifact_verified(item, CouncilVerdict))
    verdicts.sort(key=lambda x: x.created_at, reverse=True)
    return verdicts


def _parse_iso_ts(ts_str: str | None) -> datetime.datetime:
    """Parse an ISO-8601 timestamp (with or without trailing Z) to an aware UTC datetime."""
    if not ts_str:
        return datetime.datetime.now(UTC)
    try:
        parsed = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
    except ValueError:
        return datetime.datetime.now(UTC)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _iter_cycle_dirs(runs_dir: Path) -> Iterator[Path]:
    """Yield each runs/ subdirectory that represents a research cycle."""
    if not runs_dir.exists():
        return
    for p in sorted(runs_dir.iterdir()):
        if p.is_dir() and not p.name.startswith("_") and p.name not in _NON_CYCLE_DIRS:
            yield p


def _cycle_is_active(log_file: Path) -> bool:
    """A cycle is active if its newest telemetry event is within the freshness window."""
    if not log_file.exists():
        return False
    age = datetime.datetime.now(UTC).timestamp() - log_file.stat().st_mtime
    return age <= _CYCLE_ACTIVE_WINDOW_SECONDS


def _council_verdict_from_session(session_file: Path) -> CouncilVerdict | None:
    """Reconstruct a CouncilVerdict projection from a deliberation session log.

    The live council (factory.council.deliberation) streams a session to
    runs/<cycle>/councils/session_<id>.jsonl. The terminal chairman synthesis
    (stage3_response / stage3_reprompt_response) carries the decision, majority
    view, and preserved dissents; session_end carries the verified hash, total
    cost, and wall-clock. Returns None for a session that has not yet synthesized.
    """
    session_start: dict[str, Any] | None = None
    last_synthesis: dict[str, Any] | None = None
    session_end: dict[str, Any] | None = None
    with open(session_file, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            event = rec.get("event")
            if event == "session_start":
                session_start = rec
            elif event in ("stage3_response", "stage3_reprompt_response"):
                last_synthesis = rec
            elif event == "session_end":
                session_end = rec

    if session_start is None or last_synthesis is None:
        return None

    lineup_models = session_start.get("lineup_models", [])
    model_lineup = tuple(m["openrouter_id"] for m in lineup_models if "openrouter_id" in m)
    persona_assignment: dict[str, PersonaName] = {}
    for m in lineup_models:
        try:
            persona_assignment[m["openrouter_id"]] = PersonaName(str(m.get("persona", "")).lower())
        except (ValueError, KeyError):
            continue

    try:
        council_id = CouncilId(session_start.get("council_id", ""))
    except ValueError:
        return None

    decision = last_synthesis.get("chairman_decision", "no_consensus")
    if decision not in ("approve", "reject", "qualified", "no_consensus"):
        decision = "no_consensus"

    dissents: list[DissentEntry] = []
    for d in last_synthesis.get("preserved_dissents", []):
        try:
            persona = PersonaName(str(d.get("persona", "")).lower())
        except ValueError:
            continue
        dissents.append(
            DissentEntry(
                model_id=d.get("model_id", ""),
                persona=persona,
                view=d.get("view", ""),
                rationale=d.get("rationale", ""),
            )
        )

    prov_hash = (session_end or {}).get("verdict_hash") or ("0" * 64)
    total_cost = float(
        (session_end or {}).get("total_cost_usd", last_synthesis.get("cost_usd", 0.0))
    )
    wall_clock = float((session_end or {}).get("wall_clock_s", 0.0))

    return CouncilVerdict(
        artifact_type="CouncilVerdict",
        created_at=_parse_iso_ts(session_start.get("ts")),
        provenance_hash=prov_hash,
        parent_hashes=(),
        council_id=council_id,
        question=_COUNCIL_PURPOSE.get(council_id.value, council_id.value),
        model_lineup=model_lineup,
        persona_assignment=persona_assignment,
        chairman_model=last_synthesis.get("model_id", ""),
        majority_view=last_synthesis.get("majority_view", ""),
        preserved_dissents=tuple(dissents),
        chairman_decision=decision,
        total_cost_usd=total_cost,
        wall_clock_seconds=wall_clock,
        session_id=session_file.stem,
    )


def _scan_council_sessions(runs_dir: Path) -> list[tuple[CouncilVerdict, str]]:
    """Scan every cycle's councils/ directory; return (verdict, cycle_id) newest first."""
    out: list[tuple[CouncilVerdict, str]] = []
    for cycle_dir in _iter_cycle_dirs(runs_dir):
        councils = cycle_dir / "councils"
        if not councils.is_dir():
            continue
        for session_file in councils.glob("session_*.jsonl"):
            try:
                verdict = _council_verdict_from_session(session_file)
            except Exception as exc:  # noqa: BLE001 — one bad log must not sink the scan
                logger.warning("Failed to parse council session %s: %s", session_file, exc)
                continue
            if verdict is not None:
                out.append((verdict, cycle_dir.name))
    out.sort(key=lambda pair: pair[0].created_at, reverse=True)
    return out


def _git_identity() -> tuple[str, str, str]:
    """Return (short_commit, full_commit, branch); 'unknown' when git is unavailable."""

    def _run(args: list[str]) -> str:
        try:
            return subprocess.run(
                args,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=True,
            ).stdout.strip()
        except (subprocess.SubprocessError, OSError):
            return "unknown"

    full = _run(["git", "rev-parse", "HEAD"])
    short = full[:12] if full != "unknown" else "unknown"
    branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    return short, full, branch


def hashlib_file(path: Path) -> str:
    """Helper to calculate SHA-256 hash of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(4096), b""):
            h.update(chunk)
    return h.hexdigest()
