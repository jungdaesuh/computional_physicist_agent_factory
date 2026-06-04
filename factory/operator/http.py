"""FastAPI read-only and control entry HTTP server for the operator module.

Authentication: every *mutation* route (POST /api/control, /api/start,
/api/approve, /api/reject) is guarded by ``require_operator_token`` (see
``factory.operator.auth``) — a shared bearer token, or open in mock mode where
mutations are side-effect-isolated. Read (GET) routes are open for this
milestone. Error responses are sanitized: clients get a generic, actionable
message while the full exception (redacted of secrets) goes only to the server
log — no stack traces or absolute filesystem paths cross the trust boundary.
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Response, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field

from factory.operator.api import create_g6_approval_event, create_g6_rejection_event
from factory.operator.auth import is_mock_mode, require_operator_token
from factory.operator.errors import OperatorError, PathTraversalRejected
from factory.operator.live import (
    check_readiness,
    get_live_approval_queue,
    get_live_catalog,
    get_live_catalog_detail,
    get_live_cycle_detail,
    get_live_cycle_execution,
    get_live_gate_pipeline,
    get_live_ledger_detail,
    get_live_ledger_search,
    get_live_literature_run,
    get_live_mission_control,
    get_live_provenance,
    get_live_report,
    get_live_settings,
    get_live_telemetry,
    get_live_verdict,
    record_g6_decision,
    runs_root,
    start_factory_run,
    write_control_event,
)
from factory.operator.mock import (
    get_mock_approval_queue,
    get_mock_catalog,
    get_mock_catalog_detail,
    get_mock_cycle_detail,
    get_mock_cycle_execution,
    get_mock_gate_pipeline,
    get_mock_ledger_detail,
    get_mock_ledger_search,
    get_mock_literature_run,
    get_mock_mission_control,
    get_mock_provenance,
    get_mock_report,
    get_mock_settings,
    get_mock_telemetry,
    get_mock_verdict,
)
from factory.operator.process_registry import get_registry
from factory.operator.responses import (
    CatalogDetailResponse,
    CatalogListResponse,
    ControlActionResponse,
    CycleDetailResponse,
    CycleExecutionResponse,
    G6DecisionResponse,
    G6QueueResponse,
    GatePipelineResponse,
    HealthResponse,
    LedgerDetailResponse,
    LedgerSearchResponse,
    LiteratureRunResponse,
    MissionControlResponse,
    ProvenanceResponse,
    ReadinessResponse,
    ReportDetailResponse,
    SettingsResponse,
    StartRunResponse,
    TelemetryResponse,
    VerdictDetailResponse,
)

logger = logging.getLogger("factory.operator.http")

# Hard ceiling on per-request cycle counts. Infrastructure config (the deployment
# bounds how many live, budget-spending cycles one launch may drive); overridable
# via FACTORY_MAX_CYCLES. Requests above it are rejected 422.
_DEFAULT_MAX_CYCLES: int = 50

# Upper bound on the seed length accepted by POST /api/start. The seed is already
# argv-safe (passed as a single token, shell=False); this caps its size so a request
# cannot carry an unbounded payload.
_MAX_SEED_LENGTH: int = 256

@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Drain spawned run subprocesses on shutdown so `docker stop` doesn't orphan one.

    On shutdown (lifespan exit, which uvicorn drives from SIGTERM) the operator's
    ProcessRegistry SIGTERMs the process group of every run this server launched,
    waits a bounded grace, then SIGKILLs any straggler — turning an otherwise
    orphaned, budget-spending run into a clean drain. Startup is a no-op: a run is
    only ever launched on demand via POST /api/start.
    """
    yield
    try:
        get_registry(runs_root()).terminate_all()
    except Exception:  # noqa: BLE001 — shutdown drain must not mask the server stop
        logger.exception("Error while terminating run subprocesses on shutdown")


app = FastAPI(title="Factory Operator API", version="0.1.0", lifespan=lifespan)

# CORS: bearer tokens travel in the Authorization header, not cookies, so credentials
# are disabled (and "*" + credentials is an invalid combination browsers reject).
# Origins are restricted to the configured UI origin(s); methods/headers to what the
# dashboard actually uses.
_CORS_ORIGINS = [
    origin.strip()
    for origin in os.environ.get("FACTORY_CORS_ORIGINS", "http://localhost:3000").split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type"],
)


def _max_cycles() -> int:
    """Per-launch cycle ceiling, overridable via FACTORY_MAX_CYCLES (infrastructure).

    A malformed or non-positive value is ignored loudly (logged) and falls back to
    the in-code default rather than disabling the cap.
    """
    raw = os.environ.get("FACTORY_MAX_CYCLES")
    if raw is None:
        return _DEFAULT_MAX_CYCLES
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "Ignoring non-integer FACTORY_MAX_CYCLES=%r; using %d", raw, _DEFAULT_MAX_CYCLES
        )
        return _DEFAULT_MAX_CYCLES
    if value < 1:
        logger.warning(
            "Ignoring non-positive FACTORY_MAX_CYCLES=%r; using %d", raw, _DEFAULT_MAX_CYCLES
        )
        return _DEFAULT_MAX_CYCLES
    return value


def _sanitized(status_code: int, exc: Exception, client_message: str) -> HTTPException:
    """Log the full exception server-side; return an HTTPException with a safe message.

    Integrity boundary: the client receives only ``client_message`` (generic and
    actionable) — never ``str(exc)``, a stack trace, or an absolute server path. The
    full traceback goes to the server log for operators. ``logger.exception`` records
    no secrets because none are interpolated into the messages raised here.
    """
    logger.exception("Operator request failed (%d): %s", status_code, client_message, exc_info=exc)
    return HTTPException(status_code=status_code, detail=client_message)


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operator: str
    signature: str


class RejectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operator: str
    reason: str


class ControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["pause", "resume"]
    operator: str = "operator"


class StartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seed: str = Field(min_length=1, max_length=_MAX_SEED_LENGTH)
    # Lower bound here; the env-driven upper ceiling (FACTORY_MAX_CYCLES) is enforced
    # in the handler so it can return 422 with the configured limit.
    cycles: int = Field(default=1, ge=1)


@app.get("/api/health", response_model=HealthResponse)
def read_health() -> Any:
    """Liveness probe (open, no auth, cheap): the process is up and serving.

    Touches no filesystem, config, or database — a load balancer's liveness check
    must not be wedged by a slow dependency. Use ``/api/ready`` for dependency
    readiness. Always 200 while the event loop is alive.
    """
    return HealthResponse(stale=False, served_at=datetime.now(UTC), status="ok")


@app.get("/api/ready", response_model=ReadinessResponse)
def read_ready(response: Response) -> Any:
    """Readiness probe (open, no auth): config loads, runs/ writable, ledger reachable.

    Returns 200 when every dependency probe passes and 503 otherwise, so an
    orchestrator gates traffic/rollout on a real dependency check. The probes are
    failure-tolerant (they report ``ok=False`` rather than raising), so this never
    leaks a stack trace.
    """
    checks = check_readiness()
    ready = all(check.ok for check in checks)
    if not ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse(
        stale=False, served_at=datetime.now(UTC), ready=ready, checks=checks
    )


@app.get("/api/mission_control", response_model=MissionControlResponse)
def read_mission_control() -> Any:
    """Screen 1: Mission Control dashboard status."""
    if is_mock_mode():
        return get_mock_mission_control()
    try:
        return get_live_mission_control()
    except Exception as e:
        raise _sanitized(500, e, "Failed to load mission control.") from e


@app.get("/api/cycles/{cycle_id}", response_model=CycleDetailResponse)
def read_cycle_detail(cycle_id: str) -> Any:
    """Screen 4/5: Cycle details, logs, and artifacts."""
    if is_mock_mode():
        return get_mock_cycle_detail(cycle_id)
    try:
        return get_live_cycle_detail(cycle_id)
    except PathTraversalRejected as e:
        raise _sanitized(400, e, "Invalid cycle id.") from e
    except Exception as e:
        raise _sanitized(500, e, "Failed to load cycle detail.") from e


@app.get("/api/cycles/{cycle_id}/gates", response_model=GatePipelineResponse)
def read_gate_pipeline(cycle_id: str) -> Any:
    """Screen 2: Gate pipeline sequence execution status."""
    if is_mock_mode():
        return get_mock_gate_pipeline(cycle_id)
    try:
        return get_live_gate_pipeline(cycle_id)
    except PathTraversalRejected as e:
        raise _sanitized(400, e, "Invalid cycle id.") from e
    except Exception as e:
        raise _sanitized(500, e, "Failed to load gate pipeline.") from e


@app.get("/api/cycles/{cycle_id}/execution", response_model=CycleExecutionResponse)
def read_cycle_execution(cycle_id: str) -> Any:
    """Cycle detail: G3 surrogate probe + G4 validation portfolio results."""
    if is_mock_mode():
        return get_mock_cycle_execution(cycle_id)
    try:
        return get_live_cycle_execution(cycle_id)
    except PathTraversalRejected as e:
        raise _sanitized(400, e, "Invalid cycle id.") from e
    except Exception as e:
        raise _sanitized(500, e, "Failed to load cycle execution.") from e


@app.get("/api/verdicts/{session_id}", response_model=VerdictDetailResponse)
def read_verdict_detail(session_id: str) -> Any:
    """Screen 3: Council deliberation details."""
    if is_mock_mode():
        return get_mock_verdict(session_id)
    try:
        return get_live_verdict(session_id)
    except PathTraversalRejected as e:
        raise _sanitized(400, e, "Invalid session id.") from e
    except Exception as e:
        raise _sanitized(404, e, "Verdict not found.") from e


@app.get("/api/catalog", response_model=CatalogListResponse)
def read_catalog() -> Any:
    """Screen 6: Simulator catalog list."""
    if is_mock_mode():
        return get_mock_catalog()
    try:
        return get_live_catalog()
    except Exception as e:
        raise _sanitized(500, e, "Failed to load catalog.") from e


@app.get("/api/catalog/{simulator_id}", response_model=CatalogDetailResponse)
def read_catalog_detail(simulator_id: str) -> Any:
    """Screen 6: Detailed simulator specifications."""
    if is_mock_mode():
        return get_mock_catalog_detail(simulator_id)
    try:
        return get_live_catalog_detail(simulator_id)
    except Exception as e:
        raise _sanitized(404, e, "Simulator not found.") from e


@app.get("/api/ledger/search", response_model=LedgerSearchResponse)
def search_ledger() -> Any:
    """Screen 7: Evidence ledger search browser."""
    if is_mock_mode():
        return get_mock_ledger_search()
    try:
        return get_live_ledger_search()
    except Exception as e:
        raise _sanitized(500, e, "Failed to search ledger.") from e


@app.get("/api/ledger/{entry_id}", response_model=LedgerDetailResponse)
def read_ledger_detail(entry_id: str) -> Any:
    """Screen 7: Detailed evidence ledger row."""
    if is_mock_mode():
        return get_mock_ledger_detail(entry_id)
    try:
        return get_live_ledger_detail(entry_id)
    except PathTraversalRejected as e:
        raise _sanitized(400, e, "Invalid ledger entry id.") from e
    except Exception as e:
        raise _sanitized(404, e, "Ledger entry not found.") from e


@app.get("/api/reports/{report_id}", response_model=ReportDetailResponse)
def read_report_detail(report_id: str) -> Any:
    """Screen 8: Auto-generated research paper report."""
    if is_mock_mode():
        return get_mock_report(report_id)
    try:
        return get_live_report(report_id)
    except PathTraversalRejected as e:
        raise _sanitized(400, e, "Invalid report id.") from e
    except Exception as e:
        raise _sanitized(404, e, "Report not found.") from e


@app.get("/api/approval_queue", response_model=G6QueueResponse)
def read_approval_queue() -> Any:
    """Screen 9: Queue of preprints awaiting G6 human gate clearance."""
    if is_mock_mode():
        return get_mock_approval_queue()
    try:
        return get_live_approval_queue()
    except Exception as e:
        raise _sanitized(500, e, "Failed to load approval queue.") from e


@app.get("/api/literature/{run_id}", response_model=LiteratureRunResponse)
def read_literature_run(run_id: str) -> Any:
    """Screen 10: Literature Discovery / OpenAlex graph view."""
    if is_mock_mode():
        return get_mock_literature_run(run_id)
    try:
        return get_live_literature_run(run_id)
    except PathTraversalRejected as e:
        raise _sanitized(400, e, "Invalid literature run id.") from e
    except Exception as e:
        raise _sanitized(404, e, "Literature run not found.") from e


@app.get("/api/settings", response_model=SettingsResponse)
def read_settings() -> Any:
    """Screen 11: Configuration settings."""
    if is_mock_mode():
        return get_mock_settings()
    try:
        return get_live_settings()
    except Exception as e:
        raise _sanitized(500, e, "Failed to load settings.") from e


@app.get("/api/telemetry", response_model=TelemetryResponse)
def read_telemetry() -> Any:
    """Screen 1: Aggregate telemetry monitors (gate outcomes, spend, dissent rate)."""
    if is_mock_mode():
        return get_mock_telemetry()
    try:
        return get_live_telemetry()
    except Exception as e:
        raise _sanitized(500, e, "Failed to load telemetry.") from e


@app.get("/api/provenance", response_model=ProvenanceResponse)
def read_provenance() -> Any:
    """Shell footer: real git commit/branch and live-activity flag."""
    if is_mock_mode():
        return get_mock_provenance()
    try:
        return get_live_provenance()
    except Exception as e:
        raise _sanitized(500, e, "Failed to load provenance.") from e


@app.post(
    "/api/control",
    response_model=ControlActionResponse,
    dependencies=[Depends(require_operator_token)],
)
def control_factory(req: ControlRequest) -> Any:
    """Append a pause/resume FactoryControlEvent the state machine consumes."""
    try:
        return write_control_event(
            action=req.action, operator=req.operator, mock_mode=is_mock_mode()
        )
    except Exception as e:
        raise _sanitized(500, e, "Failed to record control event.") from e


@app.post(
    "/api/start",
    response_model=StartRunResponse,
    dependencies=[Depends(require_operator_token)],
)
def start_run(req: StartRequest) -> Any:
    """Launch a live research cycle (spawns `factory start --seed <topic>`)."""
    max_cycles = _max_cycles()
    if req.cycles > max_cycles:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"cycles must not exceed {max_cycles}.",
        )
    try:
        return start_factory_run(
            seed=req.seed,
            cycles=req.cycles,
            max_cycles=max_cycles,
            mock_mode=is_mock_mode(),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise _sanitized(500, e, "Failed to launch run.") from e


@app.post(
    "/api/approve/{report_hash}",
    response_model=G6DecisionResponse,
    dependencies=[Depends(require_operator_token)],
)
def approve_report(report_hash: str, req: ApprovalRequest) -> Any:
    """Execute G6 approval and durably record the operator decision."""
    try:
        # Validate signature presence via the canonical constructor before persisting.
        event = create_g6_approval_event(
            target_id=report_hash,
            operator=req.operator,
            approval_signature=req.signature,
        )
        return record_g6_decision(
            decision="approve",
            report_hash=event.target_id,
            operator=event.operator,
            reason=event.approval_signature,
            mock_mode=is_mock_mode(),
        )
    except OperatorError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise _sanitized(500, e, "Failed to record approval.") from e


@app.post(
    "/api/reject/{report_hash}",
    response_model=G6DecisionResponse,
    dependencies=[Depends(require_operator_token)],
)
def reject_report(report_hash: str, req: RejectionRequest) -> Any:
    """Execute G6 rejection and durably record the operator decision."""
    try:
        event = create_g6_rejection_event(
            target_id=report_hash,
            operator=req.operator,
            reject_reason=req.reason,
        )
        return record_g6_decision(
            decision="reject",
            report_hash=event.target_id,
            operator=event.operator,
            reason=event.reject_reason,
            mock_mode=is_mock_mode(),
        )
    except OperatorError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise _sanitized(500, e, "Failed to record rejection.") from e
