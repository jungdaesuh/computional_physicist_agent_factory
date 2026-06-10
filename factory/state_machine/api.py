# api.py — The factory's sequential gate orchestrator (spec 003).
#
# This module IS the state machine. It owns three things and nothing else
# (spec §1): sequencing G0→G6, persisting an artifact after every gate, and
# routing on the gate's outcome. It owns no intelligence (delegated to the
# council), no execution (the adapter/genver), and no validation (spec 009) — those
# live behind the dispatch seam (GateDispatcher / GateContext, defined in types.py
# and re-exported here).
#
# The seam is what makes this module testable in isolation: run_gate calls
# self._dispatchers[gate](context); the dispatchers are either injected (live, by
# the operator via W2-B's build_live_dispatchers), built from a YAML script
# (mock_mode), or absent (replay-only, raising ImplementingModuleMissing on any
# live dispatch). This module NEVER imports gates.py — no dynamic import dodges the
# seam. The mock dispatcher builder lives in mock.py (a first-class seam
# implementation), imported normally at module scope; mock.py imports its value
# types from types.py, so there is no import cycle.
#
# Backwards-compatibility: the Phase-B concurrent helpers (run_cycles_concurrently,
# the CycleTask*/GateTask* types, GateName) and the literature/c5/checkpoint
# helpers remain re-exported here because the operator and existing tests import
# them until a later agent migrates them. They are unrelated to the spec-003
# surface and are kept verbatim.

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

import yaml

from factory.adapter.errors import AdapterContractViolation, AdapterError
from factory.artifacts import (
    ArtifactHash,
    ArtifactProvenanceMismatch,
    Budget,
    CycleId,
    DomainScope,
    EvidenceLedgerEntry,
    EvidenceResult,
    FactoryControlEvent,
    FactoryError,
    GapCandidate,
    HypothesisId,
    HypothesisSpec,
    ProvenanceBlock,
    RelitigationTrigger,
    SimulatorId,
    UncertaintyBlock,
    ValidationResult,
    _ArtifactBase,
    load_artifact_verified,
    write_artifact_atomic,
    write_json_atomic,
)
from factory.budget import (
    AggregateCapTriggered,
    BudgetConfigError,
    BudgetExhausted,
    BudgetTracker,
    ReservationExpired,
)
from factory.catalog.api import DomainName, ObservableName
from factory.council import CouncilError
from factory.fidelity.errors import FidelityError, LadderEmpty, TierOutOfOrder
from factory.genver import GenVerError
from factory.ledger import (
    AuditHighSurprise,
    AuditTopCited,
    DissentHeavyEntry,
    Ledger,
    LedgerCorruption,
    SaturatedCluster,
)
from factory.literature.config.policy import PolicyConfigError
from factory.literature.errors import (
    GraphStoreCorruption,
    LiteratureError,
    OpenAlexAuthError,
    OpenAlexPermanentError,
)
from factory.llm_client import TransientAPIError
from factory.module_contracts import ModuleContract
from factory.paths import config_file
from factory.selector.errors import SelectorConfigError, SelectorError
from factory.state_machine.c5 import (
    BudgetDirective,
    C5CadenceResult,
    ClusterRetirement,
    DomainShift,
    SimulatorShift,
    StrategyArchiveSummary,
    parse_c5_cadence,
)
from factory.state_machine.c5_decision import (
    C5BudgetDirectiveRecord,
    C5ChairmanDecision,
    C5CriterionEvaluationRecord,
    C5DecisionRecord,
    C5DomainShiftRecord,
    C5SaturatedClusterDecision,
    C5SimulatorShiftRecord,
)
from factory.state_machine.checkpoint import (
    CheckpointSnapshot,
    ResumePlan,
    build_resume_plan,
    load_checkpoint,
    save_checkpoint,
)
from factory.state_machine.concurrency import (
    CycleTaskInput,
    CycleTaskResult,
    GateName,
    GateTaskInput,
    GateTaskResult,
    run_cycle,
    run_cycles_concurrently,
)
from factory.state_machine.domain import (
    persist_domain_scope,
    update_domain_scope,
)
from factory.state_machine.errors import (
    ArtifactNotFound,
    GateError,
    GateRouteUndefined,
    GateTimeoutError,
    ImplementingModuleMissing,
    RouteCycleDetected,
)
from factory.state_machine.events import NAMESPACE
from factory.state_machine.expansion_criteria import (
    CriterionEvaluation,
    ExpansionSignals,
    evaluate_expansion_criteria,
    parse_expansion_criteria,
)
from factory.state_machine.literature import (
    LiteratureDiscoveryRequest,
    LiteratureDiscoveryResult,
    run_literature_discovery,
)
from factory.state_machine.mock import build_mock_dispatchers
from factory.state_machine.types import (
    Gate,
    GateConfig,
    GateConfigExtra,
    GateContext,
    GateDispatcher,
    GateMetadataValue,
    GateOutcome,
    GateResult,
    TerminalState,
    gap_hypothesis_fingerprint,
)
from factory.telemetry import EventRegistry, TelemetryEmitter
from factory.writer.errors import CitationFabrication, NoCouncilVerdictsToEmbed, WriterError

logger = logging.getLogger("factory.state_machine.api")

# Gate/route config lives under the bundled config/state_machine/ tree; it is
# resolved through factory.paths.config_file so the loaders work whether running
# from a source checkout, an installed wheel, or a FACTORY_CONFIG_DIR overlay.


# --------------------------------------------------------------------------
# Terminal-state -> EvidenceResult mapping (spec §5.4 — the canonical table)
# --------------------------------------------------------------------------

# EvidenceResult is CLOSED at four values; granular terminal info lives in
# EvidenceLedgerEntry.terminal_state. Every TerminalState MUST appear here or the
# builder raises (a missing row is a code bug, surfaced loudly).
_TERMINAL_TO_EVIDENCE: dict[TerminalState, EvidenceResult] = {
    TerminalState.PUBLISHED_EXTERNAL: EvidenceResult.PASSED,
    TerminalState.PUBLISHED_INTERNAL_ONLY: EvidenceResult.PASSED,
    TerminalState.FALSIFIED: EvidenceResult.FALSIFIED,
    TerminalState.INTRACTABLE: EvidenceResult.INTRACTABLE,
    TerminalState.INCONCLUSIVE: EvidenceResult.INCONCLUSIVE,
    TerminalState.DISCARDED: EvidenceResult.INCONCLUSIVE,
    TerminalState.PARKED_FOR_SCOPE_EXPANSION: EvidenceResult.INCONCLUSIVE,
    TerminalState.PARKED_FOR_LACK_OF_TOOLING: EvidenceResult.INCONCLUSIVE,
    TerminalState.DEDUP_SKIP: EvidenceResult.INCONCLUSIVE,
}

# Re-litigation triggers derived from the terminal state (spec §5.4). A parked
# cycle records the (condition, check_fn) under which the Ledger should let it back
# in on a future G0 re-entry. evaluate_triggers reads check_fn to re-evaluate.
_TERMINAL_RELITIGATION: dict[TerminalState, tuple[str, str]] = {
    TerminalState.PARKED_FOR_LACK_OF_TOOLING: (
        "a simulator was added that supports this hypothesis",
        "factory.ledger.triggers.catalog_simulator_added",
    ),
    TerminalState.PARKED_FOR_SCOPE_EXPANSION: (
        "the domain scope was expanded to cover this hypothesis",
        "factory.ledger.triggers.domain_scope_expanded",
    ),
}


def terminal_to_evidence_result(terminal: TerminalState) -> EvidenceResult:
    """Map a granular terminal state to its closed EvidenceResult (spec §5.4).

    Raises KeyError only if a TerminalState is added without a table row — a code
    bug, deliberately not defended against so it fails loudly in tests.
    """
    return _TERMINAL_TO_EVIDENCE[terminal]


class CycleStrategyFeedback(Protocol):
    """The spec-016 strategy-archive feedback seam the StateMachine drives per cycle.

    Injected so the orchestrator layer never imports ``factory.strategy`` directly
    (the operator wires the concrete ``factory.state_machine.strategy_feedback``
    implementation over a real StrategyArchive; mock/unit cycles pass None and the
    archive is never touched). ``on_cycle_start`` consults the archive for
    what-to-try-next (``select_lineages``) and registers the cycle's strategy node,
    returning its SHA; ``on_cycle_terminal`` aggregates the cycle's candidate metrics
    (``collect_cycle_strategy_evidence``) and attributes surprise (writing
    ``surprise_bits`` to the terminal ``EvidenceLedgerEntry`` via the ledger sink) +
    reward, then backfills the MAP-Elites behavior descriptor.
    """

    def on_cycle_start(self, hypothesis_id: HypothesisId, gap: GapCandidate) -> str | None: ...

    def on_cycle_terminal(
        self,
        *,
        strategy_sha: str,
        entry: EvidenceLedgerEntry,
        validation: ValidationResult | None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class _DedupDecision:
    """Outcome of the G0 dedup pre-check (spec §5.6 + SPEC §3.3 retire enforcement).

    Exposes the predicates the run loop reads. ``prior_entry_exists`` is true when at
    least one prior EvidenceLedgerEntry shares the gap's hypothesis fingerprint;
    ``any_currently_satisfied`` is true when at least one relitigation trigger on those
    priors evaluated to satisfied. ``is_retired_cluster`` is true when the gap's
    fingerprint is in the C5 retired-cluster suppression set (``Ledger.retired_cluster_ids``)
    — the SAME ``hypothesis_id`` axis the fingerprint keys on. The run loop gates retirement
    suppression behind ``any_currently_satisfied`` so a satisfied ``relitigate_if`` trigger
    REVIVES a retired cluster (never a silent permanent kill).
    """

    prior_entry_exists: bool
    any_currently_satisfied: bool
    is_retired_cluster: bool


# --------------------------------------------------------------------------
# Route table + per-gate config loaders (spec §4.1 / §4.2)
# --------------------------------------------------------------------------

# Loaded route table: gate -> outcome -> successor (Gate or TerminalState).
RouteTable = dict[Gate, dict[GateOutcome, Gate | TerminalState]]

_TERMINAL_VALUES: frozenset[str] = frozenset(state.value for state in TerminalState)
_GATE_VALUES: frozenset[str] = frozenset(gate.value for gate in Gate if gate is not Gate.TERMINATE)

# Gates the orchestrator actually walks (every Gate except the TERMINATE sentinel).
_ORCHESTRATED_GATES: tuple[Gate, ...] = tuple(gate for gate in Gate if gate is not Gate.TERMINATE)

# Default cadence (seconds) the between-gate control poll re-reads the persisted
# pause/resume/abort events while a cycle is parked on an operator pause. Mirrors the
# operator loop's own poll cadence so both honor one operator pause; injectable on the
# StateMachine for deterministic tests (a fake sleep that resumes the cycle).
_DEFAULT_CONTROL_POLL_SECONDS: float = 2.0

# Artifact type name -> class, for verify-on-read during replay. Only the types the
# orchestrator itself persists/reads need to be here; dispatcher-emitted artifacts
# are verified by their own modules and recorded in INDEX.json.
_ARTIFACT_TYPES: dict[str, type[_ArtifactBase]] = {
    "GapCandidate": GapCandidate,
    "EvidenceLedgerEntry": EvidenceLedgerEntry,
}


def _resolve_target(raw: str) -> Gate | TerminalState:
    """Map a route-table target string to a Gate or TerminalState (never default)."""
    if raw in _TERMINAL_VALUES:
        return TerminalState(raw)
    if raw in _GATE_VALUES:
        return Gate(raw)
    raise GateRouteUndefined(f"route target {raw!r} is neither a Gate nor a TerminalState")


def load_routes(path: Path | None = None) -> RouteTable:
    """Load and validate gate_routes.yaml into a typed RouteTable (spec §4.1).

    Every key must be a known gate; every outcome key must be a GateOutcome; every
    target must resolve to a Gate or TerminalState. The loaded table is then DAG-
    validated (RouteCycleDetected on any cycle). Unknown keys/targets raise
    GateRouteUndefined — the table is never silently defaulted.
    """
    routes_path = path if path is not None else config_file("state_machine", "gate_routes.yaml")
    parsed = yaml.safe_load(routes_path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise GateRouteUndefined(f"gate_routes.yaml must be a mapping, got {type(parsed).__name__}")

    table: RouteTable = {}
    for gate_key, outcomes in parsed.items():
        if not isinstance(gate_key, str) or gate_key not in _GATE_VALUES:
            raise GateRouteUndefined(f"unknown gate key in routes: {gate_key!r}")
        if not isinstance(outcomes, dict):
            raise GateRouteUndefined(f"routes for {gate_key!r} must be a mapping")
        outcome_map: dict[GateOutcome, Gate | TerminalState] = {}
        for outcome_key, target in outcomes.items():
            try:
                outcome = GateOutcome(outcome_key)
            except ValueError as exc:
                raise GateRouteUndefined(
                    f"unknown outcome {outcome_key!r} for gate {gate_key!r}"
                ) from exc
            if not isinstance(target, str):
                raise GateRouteUndefined(
                    f"route target for {gate_key}/{outcome_key} must be a string"
                )
            outcome_map[outcome] = _resolve_target(target)
        table[Gate(gate_key)] = outcome_map

    validate_routes(table)
    return table


def validate_routes(table: RouteTable) -> None:
    """Raise RouteCycleDetected if the route table is not a DAG (spec §5.3).

    The graph's nodes are gates; an edge gate -> successor exists for every route
    whose target is a Gate (TerminalState targets are sinks). A depth-first search
    with a recursion stack detects any back edge.
    """
    adjacency: dict[Gate, list[Gate]] = {
        gate: [t for t in outcomes.values() if isinstance(t, Gate)]
        for gate, outcomes in table.items()
    }
    visited: set[Gate] = set()
    on_stack: set[Gate] = set()

    def _visit(node: Gate, path: tuple[Gate, ...]) -> None:
        visited.add(node)
        on_stack.add(node)
        for successor in adjacency.get(node, ()):
            if successor in on_stack:
                cycle = " -> ".join(g.value for g in (*path, node, successor))
                raise RouteCycleDetected(f"route table contains a cycle: {cycle}")
            if successor not in visited:
                _visit(successor, (*path, node))
        on_stack.discard(node)

    for gate in adjacency:
        if gate not in visited:
            _visit(gate, ())


def load_gate_config(gate: Gate, config_dir: Path | None = None) -> GateConfig:
    """Load one gates/<gate>.yaml into a GateConfig (spec §4.2).

    Recognized keys (gate, timeout_seconds, implementing_module, required_artifacts,
    output_artifact) are typed; every other scalar key is carried in ``extra``.
    """
    base = config_dir if config_dir is not None else config_file("state_machine", "gates")
    config_path = base / f"{gate.value}.yaml"
    parsed = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise GateError(f"{config_path} must be a mapping, got {type(parsed).__name__}")

    required = parsed.get("required_artifacts") or ()
    if not isinstance(required, (list, tuple)):
        raise GateError(f"{config_path}: required_artifacts must be a list")

    known_keys = {
        "gate",
        "timeout_seconds",
        "implementing_module",
        "required_artifacts",
        "output_artifact",
    }
    extra: dict[str, GateConfigExtra] = {}
    for key, value in parsed.items():
        if key in known_keys:
            continue
        if not isinstance(value, (str, int, float, bool)):
            raise GateError(f"{config_path}: extra key {key!r} must be a scalar")
        extra[key] = value

    output_artifact = parsed.get("output_artifact")
    return GateConfig(
        gate_id=str(parsed["gate"]),
        timeout_seconds=int(parsed["timeout_seconds"]),
        implementing_module=str(parsed["implementing_module"]),
        required_artifacts=tuple(str(name) for name in required),
        output_artifact=(str(output_artifact) if output_artifact is not None else None),
        extra=extra,
    )


# --------------------------------------------------------------------------
# The orchestrator
# --------------------------------------------------------------------------


class StateMachine:
    """The sequential gate orchestrator for one cycle (spec §3, §5).

    Construct one per cycle; ``run_cycle`` walks G0→G6, persisting an artifact and
    emitting a cycle.jsonl event after each gate, and returns the terminal
    EvidenceLedgerEntry. Gate bodies are reached through the dispatch seam (see
    GateDispatcher): injected for a live run, scripted in mock_mode, or absent for a
    replay-only handle.
    """

    def __init__(
        self,
        cycle_id: CycleId,
        domain_scope: DomainScope,
        budget: Budget,
        run_dir: Path,
        ledger: Ledger,
        mock_mode: bool = False,
        *,
        dispatchers: Mapping[Gate, GateDispatcher] | None = None,
        control_poll_seconds: float = _DEFAULT_CONTROL_POLL_SECONDS,
        control_sleep: Callable[[float], None] = time.sleep,
        strategy_feedback: CycleStrategyFeedback | None = None,
        emitter: TelemetryEmitter | None = None,
    ) -> None:
        """Wire one cycle's orchestrator.

        Args:
            cycle_id: Unique id for this cycle; names the run directory and tags
                every event.
            domain_scope: The active approved-simulator/regime scope, read by the
                G1.5/G2.5 selector dispatchers.
            budget: The per-cycle budget envelope passed into every council call.
            run_dir: The cycle directory (runs/<cycle-id>/); created on run_cycle.
            ledger: The Evidence Ledger handle for dedup + terminal emission.
            mock_mode: When True and ``dispatchers`` is None, gate bodies come from
                mock_outcomes.yaml.
            dispatchers: Explicit per-gate dispatchers (the live path, injected by
                the operator). When given, ``mock_mode`` is ignored for dispatch.
            emitter: The ONE per-cycle TelemetryEmitter to write
                ``runs/<cycle-id>/cycle.jsonl`` through. The operator injects the
                SAME emitter it bound as the process-global active emitter for the
                cycle's pre-machine scope-coverage audit, so the audit's
                ``factory.validation.*`` events and this machine's
                ``factory.state_machine.*`` events flow through ONE emitter object that
                owns the cycle's sequential writes and one in-memory hash chain (SSOT —
                cleaner than letting the machine build its own second emitter, which would
                re-seed validly from the sidecar tail but redundantly). When ``None`` the
                emitter is created lazily on first ``_emit_event`` (the mock / replay /
                unit path, which never runs that audit).

        Dispatcher resolution (the seam contract):
            dispatchers given      -> use them verbatim.
            else mock_mode         -> build mock dispatchers from mock_outcomes.yaml.
            else (live, none)      -> no dispatchers; any live gate dispatch raises
                                      ImplementingModuleMissing. replay() and
                                      handle_control_event still work (no dispatch).
        """
        logger.debug(
            "StateMachine.__init__(cycle_id=%s, run_dir=%s, mock_mode=%s, dispatchers=%s)",
            cycle_id,
            run_dir,
            mock_mode,
            "injected" if dispatchers is not None else None,
        )
        self._cycle_id = cycle_id
        self._domain_scope = domain_scope
        self._budget = budget
        self._run_dir = Path(run_dir)
        self._ledger = ledger
        self._mock_mode = mock_mode

        self._routes: RouteTable = load_routes()
        self._gate_configs: dict[Gate, GateConfig] = {
            gate: load_gate_config(gate) for gate in _ORCHESTRATED_GATES
        }

        if dispatchers is not None:
            self._dispatchers: Mapping[Gate, GateDispatcher] = dict(dispatchers)
        elif mock_mode:
            self._dispatchers = build_mock_dispatchers()
        else:
            self._dispatchers = {}

        self._control_poll_seconds = control_poll_seconds
        self._control_sleep = control_sleep
        self._strategy_feedback = strategy_feedback

        self._registry: EventRegistry = EventRegistry.build()
        # The injected per-cycle emitter (the operator's single sink writer) wins;
        # otherwise it is built lazily on first emit (mock / replay / unit path).
        self._emitter: TelemetryEmitter | None = emitter

    @property
    def cycle_id(self) -> CycleId:
        """The cycle id this orchestrator runs."""
        return self._cycle_id

    @property
    def run_dir(self) -> Path:
        """The cycle directory (runs/<cycle-id>/)."""
        return self._run_dir

    # ------------- run_cycle (spec §5.1, verbatim loop) -------------

    def run_cycle(self, gap: GapCandidate) -> EvidenceLedgerEntry:
        """Execute one cycle end-to-end; return the terminal EvidenceLedgerEntry.

        Walks the gate sequence from G0 using the loaded route table. Domain
        rejections, validation failures, dedup skips, and budget exhaustion all
        resolve to a TerminalState and a corresponding ledger entry — only an
        unrecoverable infrastructure failure (a GateError that is not budget/timeout
        related) escapes. Budget exhaustion and gate timeouts are caught at the loop
        boundary and routed to ``terminate_intractable`` (spec §6).
        """
        logger.debug("run_cycle(cycle_id=%s, gap=%s)", self._cycle_id, gap.provenance_hash)
        self._prepare_run_dir()
        self._persist_artifact(gap)

        inputs: dict[str, ArtifactHash] = {gap.artifact_type: gap.provenance_hash}
        metadata: dict[str, GateMetadataValue] = {}
        current: Gate | TerminalState = Gate.G0_DOMAIN
        terminal: TerminalState | None = None

        # Consult the strategy archive for what-to-try-next (select_lineages) and
        # register the cycle's strategy node; its SHA tags the cycle's evidence at the
        # terminal. None when no archive is wired (mock/unit cycles).
        strategy_sha: str | None = None
        if self._strategy_feedback is not None:
            strategy_sha = self._strategy_feedback.on_cycle_start(
                gap_hypothesis_fingerprint(gap), gap
            )

        while isinstance(current, Gate):
            # Honor an operator pause/abort BETWEEN gates (spec 015 control events):
            # block while paused (polling the persisted events) and route an abort to
            # a terminal so an in-flight cycle stops cleanly without an uncaught exit.
            if self._await_control_clearance():
                terminal = TerminalState.INTRACTABLE
                break

            # G0 dedup + C5 retire-suppression: consult the Ledger BEFORE the gate body.
            if current is Gate.G0_DOMAIN:
                decision = self._consult_dedup_triggers(gap)
                if decision.any_currently_satisfied:
                    # Re-litigation is allowed (a relitigate_if trigger is satisfied); run
                    # the gate body but mark the cycle so the dedup-skip path is bypassed
                    # downstream. This trigger check is ALSO the revive path for a retired
                    # cluster — a satisfied relitigate_if WINS over C5 retirement, so a
                    # retired cluster is never permanently dead.
                    metadata["skip_dedup"] = True
                elif decision.is_retired_cluster:
                    # SPEC §3.3 ENFORCEMENT (T7): the C5 council retired this gap-cluster and
                    # NO relitigation trigger is satisfied -> suppress it at G0 (zero gates),
                    # making retirement consequential rather than a recorded-only label. Emit a
                    # LOUD, auditable suppression event so over-firing is observable (never a
                    # silent kill). Routes to the dedup-skip terminal (same "identical prior,
                    # no re-run, revives via relitigate_if" semantics) — the event, not the
                    # terminal, marks it as a retirement.
                    self._emit_retire_suppressed(gap)
                    terminal = TerminalState.DEDUP_SKIP
                    break
                elif decision.prior_entry_exists:
                    # Identical prior with no satisfied trigger; no re-run.
                    terminal = TerminalState.DEDUP_SKIP
                    break

            try:
                result = self.run_gate(current, inputs, metadata)
            except _BUDGET_CAP_ERRORS as exc:
                # A budget CAP was breached mid-gate (per-hypothesis, aggregate, or a
                # stale reservation): routed to intractable, not raised (spec §6
                # "routed automatically; not propagated as error"). Budget *integrity*
                # faults (corrupted ledger, config error) are NOT in this set — they
                # stay loud and propagate.
                logger.info("budget cap breached at %s: %s", current.value, exc)
                terminal = TerminalState.INTRACTABLE
                break
            except GateTimeoutError as exc:
                # Gate exceeded its wall: documented timeout -> intractable (spec §6).
                logger.info("gate timeout at %s: %s", current.value, exc)
                terminal = TerminalState.INTRACTABLE
                break
            except GenVerError as exc:
                # G2.5's genver harness build raised an infra fault (no DecisionClient
                # wired, sandbox launch failure, etc.) — NOT a normal GenVerOutcome the
                # gate body encodes. A genver infra fault means the harness is not
                # buildable, which is a tractability dead-end -> intractable (spec §6:
                # all non-recoverable execution faults route to a terminal, never an
                # uncaught crash out of run_cycle).
                logger.info("genver harness build failed at %s: %s", current.value, exc)
                terminal = TerminalState.INTRACTABLE
                break
            except ArtifactNotFound as exc:
                # Upstream gate failed to persist a required input -> inconclusive.
                logger.info("missing artifact at %s: %s", current.value, exc)
                terminal = TerminalState.INCONCLUSIVE
                break
            except _GATE_EXECUTION_FAULTS as exc:
                # A per-cycle execution fault (council exhausted/refused, transient
                # literature/LLM API failure, simulator-adapter run failure, operational
                # writer/selector failure): route THIS cycle to a documented terminal and
                # let the autonomous factory continue — never crash the run loop on a
                # transient vendor fault (spec §6). But a config/auth, integrity, or
                # state-machine-bug fault that merely subclasses one of these bases is NOT
                # a per-cycle condition — it re-raises LOUD (see _LOUD_FAULTS) so a
                # misconfiguration, a fabrication, a corrupted cache, or an orchestration
                # bug fails fast and is never absorbed into an intractable terminal.
                if isinstance(exc, _LOUD_FAULTS):
                    raise
                logger.warning(
                    "gate execution fault at %s: %s: %s",
                    current.value,
                    type(exc).__name__,
                    exc,
                )
                terminal = TerminalState.INTRACTABLE
                break

            self._persist_gate_result(result)

            if result.output_artifact_hash is not None:
                # The dispatcher wrote its output artifact; the orchestrator owns the
                # index (SSOT), so record its type here and thread the hash into the
                # next gate's inputs keyed by that type.
                output_type = self._index_gate_output(result.output_artifact_hash)
                inputs[output_type] = result.output_artifact_hash

            # The dispatcher sets cross-gate flags on the GateResult; thread them on.
            metadata.update(result.metadata)

            nxt = result.next_step
            if isinstance(nxt, TerminalState):
                terminal = nxt
                break
            current = nxt

        assert terminal is not None  # the loop only exits by assigning a terminal
        entry = self._build_and_persist_ledger_entry(gap, inputs, terminal)
        # Attribute the cycle's surprise + reward to its strategy and write
        # surprise_bits onto the just-persisted EvidenceLedgerEntry (spec 016). No-op
        # when no archive is wired (the entry is already durable; this only enriches).
        if self._strategy_feedback is not None and strategy_sha is not None:
            self._strategy_feedback.on_cycle_terminal(
                strategy_sha=strategy_sha,
                entry=entry,
                validation=self._load_terminal_validation(inputs),
            )
        self._emit_event(
            "cycle_complete",
            {
                "cycle_id": str(self._cycle_id),
                "terminal_state": terminal.value,
                "result": entry.result.value,
                "entry_hash": entry.provenance_hash,
            },
        )
        return entry

    # ------------- run_gate (spec §5.2: resolve inputs, dispatch, route) -------

    def run_gate(
        self,
        gate: Gate,
        inputs: dict[str, ArtifactHash],
        metadata: dict[str, GateMetadataValue] | None = None,
    ) -> GateResult:
        """Execute one gate: check inputs, dispatch with a timeout, resolve route.

        1. Load the gate's config; require every ``required_artifacts`` entry to be
           present in ``inputs`` (ArtifactNotFound otherwise — an upstream bug).
        2. Build a GateContext and call the resolved dispatcher inside a wall-clock
           bound of ``timeout_seconds`` (0 == unbounded). Overrun raises
           GateTimeoutError.
        3. Resolve the dispatcher's outcome to a successor via the route table
           (GateRouteUndefined if the pair is unmapped) and return a GateResult
           whose ``next_step`` is that successor — overriding whatever the
           dispatcher guessed, so routing stays SSOT in gate_routes.yaml.

        Used by ``run_cycle`` and by the CLI step mode (W2-C).
        """
        logger.debug("run_gate(gate=%s)", gate.value)
        carried = dict(metadata) if metadata is not None else {}
        config = self._gate_configs[gate]

        for required_type in config.required_artifacts:
            if required_type not in inputs:
                raise ArtifactNotFound(
                    f"gate {gate.value} requires artifact {required_type!r}, "
                    f"present inputs: {sorted(inputs)}"
                )

        self._emit_event("gate_enter", {"gate": gate.value, "cycle_id": str(self._cycle_id)})

        context = GateContext(
            gate=gate,
            cycle_id=self._cycle_id,
            inputs=dict(inputs),
            metadata=carried,
            config=config,
            run_dir=self._run_dir,
            ledger=self._ledger,
            domain_scope=self._domain_scope,
            budget=self._budget,
            mock_mode=self._mock_mode,
        )
        raw = self._dispatch_with_timeout(gate, context, config.timeout_seconds)

        next_step = self._resolve_next_step(gate, raw.outcome)
        # The dispatcher does not own routing; the route table does. Rebuild the
        # result with the authoritative successor (and gate, defensively).
        result = GateResult(
            gate=gate,
            outcome=raw.outcome,
            output_artifact_hash=raw.output_artifact_hash,
            duration_s=raw.duration_s,
            cost_usd=raw.cost_usd,
            notes=raw.notes,
            metadata=dict(raw.metadata),
            next_step=next_step,
        )
        self._emit_event(
            "gate_exit",
            {
                "gate": gate.value,
                "cycle_id": str(self._cycle_id),
                "outcome": result.outcome.value,
                "next_step": next_step.value,
                "output_artifact_hash": result.output_artifact_hash or "",
            },
        )
        return result

    def _dispatch_with_timeout(
        self, gate: Gate, context: GateContext, timeout_seconds: int
    ) -> GateResult:
        """Invoke the resolved dispatcher under a wall-clock bound (spec §5.2).

        The dispatcher runs in a worker thread so a hung gate body cannot block the
        orchestrator past its budget; ``future.result(timeout)`` raises on overrun,
        which we translate to GateTimeoutError. ``timeout_seconds == 0`` means the
        gate is unbounded (G6). Absent dispatcher on the live path is the configured
        boundary: ImplementingModuleMissing.
        """
        dispatcher = self._dispatchers.get(gate)
        if dispatcher is None:
            raise ImplementingModuleMissing(
                f"no dispatcher for gate {gate.value}. Provide dispatchers= (live) "
                f"or construct with mock_mode=True. The state machine never imports "
                f"gate bodies directly."
            )

        if timeout_seconds <= 0:
            return dispatcher(context)

        # The worker thread bounds the gate's wall clock. On overrun we do NOT block
        # on shutdown(wait=True) (a `with` block would): a hung gate must not pin the
        # orchestrator for the full hang. We shut the pool down non-blocking and
        # re-raise; the abandoned worker (a sleeping/IO-bound gate body) finishes on
        # its own. Python cannot force-kill a thread — this is the documented bound.
        pool = ThreadPoolExecutor(max_workers=1)
        future = pool.submit(dispatcher, context)
        try:
            result = future.result(timeout=timeout_seconds)
        except FuturesTimeoutError as exc:
            pool.shutdown(wait=False, cancel_futures=True)
            raise GateTimeoutError(
                f"gate {gate.value} exceeded its {timeout_seconds}s timeout"
            ) from exc
        pool.shutdown(wait=False)
        return result

    def _resolve_next_step(self, gate: Gate, outcome: GateOutcome) -> Gate | TerminalState:
        """Look up (gate, outcome) in the route table (spec §5.1/§5.3).

        Raises GateRouteUndefined if the pair has no route — never defaults.
        """
        gate_routes = self._routes.get(gate)
        if gate_routes is None or outcome not in gate_routes:
            raise GateRouteUndefined(f"no route for gate {gate.value} with outcome {outcome.value}")
        return gate_routes[outcome]

    # ------------- replay (spec §3) -------------

    def replay(self) -> list[GateResult]:
        """Re-emit the gate sequence from the persisted MANIFEST without dispatch.

        Reads runs/<cycle-id>/MANIFEST.json (written by run_cycle), re-emits a
        gate_enter/gate_exit pair per recorded gate, and reconstructs each
        GateResult from the recorded outcome — invoking NO external service and no
        dispatcher (spec §3 "walk persisted artifacts ... without invoking external
        services"). Loads each gate's output artifact through
        ``load_artifact_verified`` so a tampered artifact is caught on replay.
        """
        logger.debug("replay(cycle_id=%s)", self._cycle_id)
        manifest = self._load_manifest()
        gate_records = manifest.get("gate_sequence")
        if not isinstance(gate_records, list):
            raise ArtifactNotFound(f"MANIFEST.json for {self._cycle_id} has no gate_sequence")

        index = self._load_artifact_index()
        results: list[GateResult] = []
        for record in gate_records:
            if not isinstance(record, dict):
                raise ArtifactNotFound("malformed gate_sequence record in MANIFEST.json")
            gate = Gate(str(record["gate"]))
            outcome = GateOutcome(str(record["outcome"]))
            output_raw = record.get("output_artifact_hash") or None
            output_hash = ArtifactHash(output_raw) if isinstance(output_raw, str) else None
            if output_hash is not None:
                # Verify-on-read: confirm the recorded artifact is present + intact.
                self._verify_artifact_present(output_hash, index)

            self._emit_event("gate_enter", {"gate": gate.value, "cycle_id": str(self._cycle_id)})
            next_step = self._resolve_next_step(gate, outcome)
            results.append(
                GateResult(
                    gate=gate,
                    outcome=outcome,
                    output_artifact_hash=output_hash,
                    duration_s=float(_as_float(record.get("duration_s"))),
                    cost_usd=float(_as_float(record.get("cost_usd"))),
                    notes=str(record.get("notes", "replayed")),
                    metadata={},
                    next_step=next_step,
                )
            )
            self._emit_event(
                "gate_exit",
                {
                    "gate": gate.value,
                    "cycle_id": str(self._cycle_id),
                    "outcome": outcome.value,
                    "next_step": next_step.value,
                    "output_artifact_hash": output_hash or "",
                },
            )
        return results

    # ------------- handle_control_event (spec §3) -------------

    def handle_control_event(self, event: FactoryControlEvent) -> None:
        """Record an operator pause/resume/approve/reject/abort against this cycle.

        The state machine is the system of record for a cycle's control history: it
        persists the event as an artifact under the cycle's artifacts/ directory and
        emits a gate-level event so the operator's read projections (and replay) see
        it. The event is content-addressed like any other artifact (verify-on-read).
        It does not itself drive gate transitions — the G6 dispatcher reads persisted
        approval events (cross-module contract #5); this method makes the event
        durable and observable.
        """
        logger.info(
            "handle_control_event(cycle_id=%s, event_type=%s)",
            self._cycle_id,
            event.event_type,
        )
        if event.target_id is not None and event.target_id != str(self._cycle_id):
            raise GateError(
                f"control event targets {event.target_id!r}, not cycle {self._cycle_id!r}"
            )
        self._prepare_run_dir()
        event_hash = self._persist_artifact(event)
        self._emit_event(
            "control_event",
            {
                "cycle_id": str(self._cycle_id),
                "event_type": event.event_type,
                "operator": event.operator,
                "event_hash": event_hash,
            },
        )

    # ------------- pause/abort control poll (spec 015 cross-module contract) -----

    def _await_control_clearance(self) -> bool:
        """Block while the factory is paused; return True iff this cycle must abort.

        Reads the SAME persisted ``<runs>/_control/events`` the operator writes (the
        pause SSOT — ``factory.operator.live.factory_is_paused`` reads them too; the
        state machine cannot import the operator layer, so it reads the events
        directly per the cross-module contract). Returns True when an ``abort`` event
        targets this cycle (or is global) — the run loop then routes to a terminal.
        While the latest pause/resume event is ``pause`` (and no abort), it sleeps
        ``_control_poll_seconds`` and re-reads, so an in-flight cycle parks between
        gates until the operator resumes or aborts. ``mock_mode`` cycles never poll
        (their control events live in an isolated workspace the operator routes
        separately), so a mock acceptance run is never blocked.
        """
        if self._mock_mode:
            return False
        events_dir = self._run_dir.parent / "_control" / "events"
        while True:
            events = self._read_control_events(events_dir)
            if self._abort_requested(events):
                logger.info("control abort observed for cycle %s; halting", self._cycle_id)
                return True
            if not self._is_paused(events):
                return False
            logger.info("cycle %s paused by operator; polling control events", self._cycle_id)
            self._control_sleep(self._control_poll_seconds)

    def _read_control_events(self, events_dir: Path) -> list[FactoryControlEvent]:
        """Load every persisted FactoryControlEvent (newest-first), skipping torn files."""
        if not events_dir.is_dir():
            return []
        events: list[FactoryControlEvent] = []
        for path in events_dir.glob("*.json"):
            try:
                events.append(
                    FactoryControlEvent.model_validate_json(path.read_text(encoding="utf-8"))
                )
            except (OSError, ValueError) as exc:
                logger.warning("skipping unparseable control event %s: %s", path, exc)
        return sorted(events, key=lambda e: e.invoked_at, reverse=True)

    def _is_paused(self, events: list[FactoryControlEvent]) -> bool:
        """True iff the most recent pause/resume event is a ``pause`` (resume clears)."""
        for event in events:  # newest-first
            if event.event_type in ("pause", "resume"):
                return event.event_type == "pause"
        return False

    def _abort_requested(self, events: list[FactoryControlEvent]) -> bool:
        """True iff an ``abort`` event targets this cycle (or is global, target None)."""
        return any(
            event.event_type == "abort"
            and (event.target_id is None or event.target_id == str(self._cycle_id))
            for event in events
        )

    # ------------- dedup pre-check (spec §5.6 / design RISK-1) -------------

    def _consult_dedup_triggers(self, gap: GapCandidate) -> _DedupDecision:
        """Compute the spec §5.6 dedup + SPEC §3.3 retire predicates from the real Ledger API.

        ``prior_entry_exists`` <- Ledger.get_by_id(fingerprint) is non-empty.
        ``any_currently_satisfied`` <- any relitigation trigger on those prior
        entries evaluates to satisfied (Ledger.evaluate_triggers, keyed by the
        priors' hashes). ``is_retired_cluster`` <- the fingerprint is in
        Ledger.retired_cluster_ids (the C5 suppression set). The fingerprint is
        gap_hypothesis_fingerprint(gap) — the SSOT G1 reuses to mint hypothesis_id, the SAME
        axis the ledger entries AND the retired_clusters table are keyed on, so a retired
        cluster is matched on a real identity, not a coincidence (no Pattern-64 wrong-axis).
        The retired-set membership is consulted even with NO prior entry, because a cluster
        the council retired must be suppressed on its NEXT re-entry regardless of whether a
        prior terminal was already written.
        """
        hypothesis_id = gap_hypothesis_fingerprint(gap)
        is_retired = hypothesis_id in self._ledger.retired_cluster_ids()
        priors = self._ledger.get_by_id(hypothesis_id)
        if not priors:
            return _DedupDecision(
                prior_entry_exists=False,
                any_currently_satisfied=False,
                is_retired_cluster=is_retired,
            )
        reports = self._ledger.evaluate_triggers(
            tuple(entry.provenance_hash for entry in priors)
        )
        any_satisfied = any(report.new_state for report in reports)
        return _DedupDecision(
            prior_entry_exists=True,
            any_currently_satisfied=any_satisfied,
            is_retired_cluster=is_retired,
        )

    def _emit_retire_suppressed(self, gap: GapCandidate) -> None:
        """Emit the LOUD, auditable C5 retire-suppression event for a parked hypothesis.

        SPEC §3.3 enforcement (T7): when a re-entering gap's fingerprint is in the C5
        retired-cluster set and no relitigation trigger revived it, the cycle is parked at G0.
        This event records WHICH hypothesis (the fingerprint == ``entries.hypothesis_id`` axis)
        was suppressed and WHY, so retirement enforcement is observable and any over-firing is
        caught in the cycle telemetry — suppression is never silent.
        """
        self._emit_event(
            "c5_retire_suppressed",
            {
                "cycle_id": str(self._cycle_id),
                "hypothesis_id": str(gap_hypothesis_fingerprint(gap)),
                "gap_hash": gap.provenance_hash,
            },
        )

    # ------------- persistence (spec §4.3) -------------

    def _prepare_run_dir(self) -> None:
        """Create runs/<cycle-id>/ and its artifacts/ subdir (idempotent)."""
        (self._run_dir / "artifacts").mkdir(parents=True, exist_ok=True)

    def _persist_artifact(self, artifact: _ArtifactBase) -> str:
        """Write an artifact atomically and record it in artifacts/INDEX.json.

        Delegates the durable, verify-before-write to the W2-F SSOT helper, then
        updates the hash->type index. Returns the artifact's provenance hash.
        """
        artifacts_dir = self._run_dir / "artifacts"
        digest = write_artifact_atomic(artifacts_dir, artifact)
        self._update_index(digest, artifact.artifact_type)
        return digest

    def _update_index(self, digest: ArtifactHash, artifact_type: str) -> None:
        """Merge one hash->type entry into artifacts/INDEX.json atomically."""
        index = self._load_artifact_index()
        index[digest] = artifact_type
        write_json_atomic(self._run_dir / "artifacts" / "INDEX.json", index)

    def _load_artifact_index(self) -> dict[str, str]:
        """Read artifacts/INDEX.json (hash -> artifact type); {} if absent."""
        index_path = self._run_dir / "artifacts" / "INDEX.json"
        if not index_path.exists():
            return {}
        raw = _read_json(index_path)
        return {str(k): str(v) for k, v in raw.items()}

    def _index_gate_output(self, digest: ArtifactHash) -> str:
        """Record a dispatcher-written output artifact in INDEX.json; return its type.

        The dispatcher persisted ``<digest>.json`` via the W2-F writer (which is
        index-agnostic). The orchestrator owns INDEX.json (spec §4.3), so it reads
        the artifact's declared ``artifact_type`` from the written file and records
        the hash->type mapping. ``ArtifactNotFound`` if the dispatcher claimed an
        output hash but no such file exists (an upstream bug).
        """
        path = self._run_dir / "artifacts" / f"{digest}.json"
        if not path.exists():
            raise ArtifactNotFound(
                f"gate claimed output artifact {digest} but no file was written"
            )
        artifact_type = str(_read_json(path)["artifact_type"])
        self._update_index(digest, artifact_type)
        return artifact_type

    def _verify_artifact_present(self, digest: ArtifactHash, index: Mapping[str, str]) -> None:
        """Load+verify a persisted artifact during replay (verify-on-read).

        Resolves the artifact's declared type from the index and loads it through
        the integrity boundary; a missing or tampered file raises loudly. Artifact
        types the orchestrator does not itself model are confirmed present on disk
        (the owning module verifies their content on its own reads).
        """
        artifact_type = index.get(digest)
        if artifact_type is None:
            raise ArtifactNotFound(f"replay: artifact {digest} absent from INDEX.json")
        path = self._run_dir / "artifacts" / f"{digest}.json"
        expected = _ARTIFACT_TYPES.get(artifact_type)
        if expected is not None:
            load_artifact_verified(path, expected)
        elif not path.exists():
            raise ArtifactNotFound(f"replay: artifact file missing for {digest}")

    def _persist_gate_result(self, result: GateResult) -> None:
        """Append a gate's outcome to MANIFEST.json's gate_sequence atomically.

        MANIFEST.json is the cycle's index (spec §4.3): the ordered gate sequence
        with each gate's outcome and output hash, plus (filled at terminal) the
        terminal state and EvidenceResult. It is rewritten after every gate so a
        crash mid-cycle leaves a consistent, replayable prefix.
        """
        manifest = self._load_manifest()
        sequence = manifest.setdefault("gate_sequence", [])
        assert isinstance(sequence, list)
        sequence.append(
            {
                "gate": result.gate.value,
                "outcome": result.outcome.value,
                "output_artifact_hash": result.output_artifact_hash,
                "duration_s": result.duration_s,
                "cost_usd": result.cost_usd,
                "notes": result.notes,
                "next_step": result.next_step.value,
            }
        )
        self._write_manifest(manifest)

    def _load_manifest(self) -> dict[str, object]:
        """Read MANIFEST.json for this cycle; seed a fresh one if absent."""
        manifest_path = self._run_dir / "MANIFEST.json"
        if manifest_path.exists():
            return _read_json(manifest_path)
        return {"cycle_id": str(self._cycle_id), "gate_sequence": []}

    def _write_manifest(self, manifest: Mapping[str, object]) -> None:
        """Persist MANIFEST.json atomically (W2-F durable JSON writer)."""
        write_json_atomic(self._run_dir / "MANIFEST.json", manifest)

    # ------------- event log (spec §4.3 cycle.jsonl) -------------

    def _emit_event(self, suffix: str, payload: dict[str, object]) -> None:
        """Write one event to runs/<cycle-id>/cycle.jsonl via the TelemetryEmitter.

        One emitter per cycle (sequential), created lazily on first use so a replay
        appends to the same log. The event suffix is namespaced to
        ``factory.state_machine`` and validated against the registry; an unregistered
        suffix is a code bug surfaced loudly by the emitter.
        """
        if self._emitter is None:
            self._emitter = TelemetryEmitter(
                self._run_dir,
                self._registry,
                mock_mode=False,
                cycle_id=str(self._cycle_id),
            )
        self._emitter.emit(f"{NAMESPACE}.{suffix}", payload)

    # ------------- terminal EvidenceLedger entry (spec §5.4) -------------

    def _build_and_persist_ledger_entry(
        self,
        gap: GapCandidate,
        inputs: Mapping[str, ArtifactHash],
        terminal: TerminalState,
    ) -> EvidenceLedgerEntry:
        """Construct, persist, and insert the cycle's terminal ledger entry.

        Maps the terminal state to its EvidenceResult (spec §5.4) and builds a valid
        ProvenanceBlock + UncertaintyBlock for EVERY terminal (RISK-9). A NUMERIC
        terminal (one that ran G4) carries the REAL provenance + uncertainty from its
        ValidationResult: the spec-009 portfolio already assembled the authoritative
        ledger ProvenanceBlock (the §5.9 provenance check is its SSOT) and the
        pre-registered-metric 95% CI (the only uncertainty C3 may cite). A non-numeric
        terminal (dedup-skip / parked / discarded / pre-G4 intractable) carries the
        cycle's real code+env provenance (never zeroed) over the input hash, with a
        degenerate uncertainty. Collects every CouncilVerdict hash, links a RunReport
        if produced, derives relitigation triggers, then persists + inserts the entry
        and stamps the manifest terminal fields.
        """
        result = terminal_to_evidence_result(terminal)
        validation = self._load_terminal_validation(inputs)
        # The cycle's hypothesis identity is the HypothesisSpec G1 minted from the
        # MINED GapCandidate (G0's output), NOT the seed gap — so the terminal entry
        # links the SAME lineage the gate artifacts carry and verify-chain reaches the
        # full graph (HypothesisSpec -> ExperimentSpec -> ... -> entry). A cycle that
        # terminated before G1 has no HypothesisSpec, so it keys on the seed gap.
        hypothesis_id, parent_hash = self._terminal_identity(gap, inputs)

        provenance, uncertainty = self._terminal_provenance_uncertainty(
            parent_hash, validation
        )
        entry = EvidenceLedgerEntry(
            artifact_type="EvidenceLedgerEntry",
            created_at=datetime.now(UTC),
            provenance_hash="0" * 64,
            parent_hashes=(parent_hash,),
            hypothesis_id=hypothesis_id,
            result=result,
            terminal_state=terminal.value,
            provenance=provenance,
            uncertainty=uncertainty,
            relitigate_if=_build_relitigation_triggers(terminal),
            council_verdict_hashes=self._collect_council_verdict_hashes(),
            run_report_hash=inputs.get("RunReport"),
        )
        entry = entry.model_copy(update={"provenance_hash": entry.compute_hash()})

        self._persist_artifact(entry)
        self._ledger.insert_entry(entry)
        self._finalize_manifest(terminal, result, entry.provenance_hash)
        return entry

    def _collect_council_verdict_hashes(self) -> tuple[ArtifactHash, ...]:
        """Gather every CouncilVerdict hash persisted this cycle (spec §5.4).

        Scans the cycle's artifacts directory directly (the SSOT for what was
        persisted) rather than the index, so verdicts a dispatcher wrote as a side
        artifact alongside its declared output are still collected. The filename
        stem is the provenance hash; a file is a verdict iff its ``artifact_type``
        is ``CouncilVerdict``. Returned sorted for deterministic entries.
        """
        artifacts_dir = self._run_dir / "artifacts"
        verdicts: list[ArtifactHash] = []
        for path in artifacts_dir.glob("*.json"):
            if path.name == "INDEX.json":
                continue
            if str(_read_json(path).get("artifact_type")) == "CouncilVerdict":
                verdicts.append(ArtifactHash(path.stem))
        return tuple(sorted(verdicts))

    def _load_terminal_validation(
        self, inputs: Mapping[str, ArtifactHash]
    ) -> ValidationResult | None:
        """Load+verify the cycle's ValidationResult if G4 produced one (numeric terminal).

        The G4 dispatcher threads the ValidationResult hash forward under its artifact
        type; a cycle that terminated before G4 has none. Loaded through the integrity
        boundary so a tampered result is caught loudly even at the terminal write.
        """
        validation_hash = inputs.get("ValidationResult")
        if validation_hash is None:
            return None
        path = self._run_dir / "artifacts" / f"{validation_hash}.json"
        return load_artifact_verified(path, ValidationResult)

    def _terminal_identity(
        self, gap: GapCandidate, inputs: Mapping[str, ArtifactHash]
    ) -> tuple[HypothesisId, ArtifactHash]:
        """The terminal entry's (hypothesis_id, parent_hash) — the gate lineage's identity.

        Prefers the HypothesisSpec G1 minted (its ``hypothesis_id`` keys every
        downstream gate artifact, and its hash is the entry's parent so verify-chain
        BFS reaches the full graph). A cycle that terminated before G1 (dedup-skip,
        scope/tooling park) has no HypothesisSpec, so it keys on the seed gap's
        fingerprint + the seed gap hash (the dedup SSOT).
        """
        spec_hash = inputs.get("HypothesisSpec")
        if spec_hash is not None:
            spec = load_artifact_verified(
                self._run_dir / "artifacts" / f"{spec_hash}.json", HypothesisSpec
            )
            return spec.hypothesis_id, spec_hash
        return gap_hypothesis_fingerprint(gap), gap.provenance_hash

    def _terminal_provenance_uncertainty(
        self, parent_hash: ArtifactHash, validation: ValidationResult | None
    ) -> tuple[ProvenanceBlock, UncertaintyBlock]:
        """Resolve the terminal entry's provenance + uncertainty (spec §1.8, §5.4).

        A NUMERIC terminal (G4 ran) mirrors the ValidationResult's own
        ProvenanceBlock (the spec-009 §5.9 SSOT for the ledger write — real code/env/
        input/seed/simulator hashes) and its pre-registered-metric 95% CI. A
        non-numeric terminal carries the cycle's REAL code+env provenance over the
        gap's input hash with a degenerate-but-valid uncertainty (never the old zeroed
        code/env hashes).
        """
        if validation is not None and validation.provenance is not None:
            return validation.provenance, self._uncertainty_from_validation(validation)
        # A mock cycle must be byte-reproducible (the reference-cycle acceptance test
        # pins the terminal hash), so its non-numeric provenance is a fixed label, not
        # the live git/env capture; a LIVE non-numeric terminal captures the real
        # code+env identity.
        code_hash, env_hash = (
            _MOCK_CODE_ENV_HASHES if self._mock_mode else _cycle_code_env_hashes()
        )
        provenance = ProvenanceBlock(
            code_hash=code_hash,
            env_hash=env_hash,
            input_hash=parent_hash,
            seed=None,
            simulator_id=None,
            simulator_version=None,
            container_sha=None,
        )
        uncertainty = UncertaintyBlock(
            metric_name="terminal",
            point_estimate=0.0,
            ci_lower=0.0,
            ci_upper=0.0,
            ci_method="t_interval",
            n_seeds=0,
        )
        return provenance, uncertainty

    def _uncertainty_from_validation(self, validation: ValidationResult) -> UncertaintyBlock:
        """The real pre-registered-metric UncertaintyBlock from a numeric ValidationResult.

        Uses the cherry-pick-firewall surface (``pre_registered_metric_name``/``_value``/
        ``_uncertainty``/``ci_method``); falls back to a degenerate zero-width block
        over the metric when the rich CI was not populated (a mock/fixture portfolio).
        """
        name = validation.pre_registered_metric_name or "terminal"
        point = (
            validation.pre_registered_metric_value
            if validation.pre_registered_metric_value is not None
            else 0.0
        )
        ci = validation.pre_registered_metric_uncertainty or (point, point)
        method = validation.ci_method or "t_interval"
        n_seeds = 0
        for outcome in validation.per_check_outcomes:
            if outcome.check_id == "statistical":
                raw = outcome.details.get("n_seeds")
                if isinstance(raw, int) and not isinstance(raw, bool):
                    n_seeds = raw
        return UncertaintyBlock(
            metric_name=name,
            point_estimate=point,
            ci_lower=ci[0],
            ci_upper=ci[1],
            ci_method=method,
            n_seeds=n_seeds,
        )

    def _finalize_manifest(
        self, terminal: TerminalState, result: EvidenceResult, entry_hash: ArtifactHash
    ) -> None:
        """Stamp the terminal fields onto MANIFEST.json (spec §4.3)."""
        manifest = self._load_manifest()
        manifest["terminal_state"] = terminal.value
        manifest["result"] = result.value
        manifest["ledger_entry_hash"] = entry_hash
        self._write_manifest(manifest)


# --------------------------------------------------------------------------
# C5 program-direction scheduler (spec §3, §5.5)
# --------------------------------------------------------------------------


# The marker stamped onto a DomainScope's expansion_criteria when C5 applies a
# `qualified` decision (spec §5.5: a qualified scope mutation flags the downstream cycles
# to apply intensified validation). It is an UNSTRUCTURED note (parse_expansion_criteria
# classifies it kind="note" -> it never gates), kept in the existing tuple[str,...] field
# so the qualified track is durable + observable WITHOUT a DomainScope schema migration.
QUALIFIED_TRACK_CRITERION: str = "qualified_track"

# The closed set of chairman decisions a C5 verdict may carry (mirrors
# CouncilVerdict.chairman_decision / C5ChairmanDecision), as a TYPED tuple so iterating it
# narrows a raw decision string to the exact C5ChairmanDecision literal member (no str->Any
# cast / no type: ignore — same pattern as expansion_criteria._STRUCTURED_KINDS).
_C5_CHAIRMAN_DECISIONS: tuple[C5ChairmanDecision, ...] = (
    "approve",
    "reject",
    "qualified",
    "no_consensus",
)

# 64-hex content-hash shape, to recognise a real content-addressed verdict's provenance
# hash (vs a duck-typed offline stand-in with no valid hash) when linking the decision
# record to its deliberation.
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class C5Context:
    """The context document handed to the C5 council runner (spec §5.5 step 3).

    The ledger-derived audit signals the council deliberates over, the parsed
    strategy-archive cadence result (no_consensus when the archive is unavailable,
    spec §6), and the current scope:

      - ``high_surprise``: ``Ledger.top_high_surprise_with_dependents`` rows (surprise ×
        downstream-citation composite — the highest-leverage re-audit candidates).
      - ``top_cited``: ``Ledger.top_cited_entries`` rows (most-referenced findings).
      - ``dissent_heavy``: ``Ledger.dissent_heavy_entries`` rows (verdicts that preserved
        a dissent — the "dissent-heavy verdicts" line of the §5.5 context document).
      - ``saturated_clusters``: ``Ledger.saturated_hypothesis_clusters`` rows (gap-clusters
        measured saturated under the scheduler's calibration-pending thresholds — the
        "retire saturated gap-clusters" signal, SPEC.md §3.3 C5).
      - ``criteria_evaluations``: the informational evaluation of the scope's
        ``expansion_criteria`` against the current ledger signals (met / not-met / None).
        Per SPEC.md §1.1 this is a SIGNAL for the council, never an auto-decision.

    All tuples; the council judges over them (the Council is never overruled by these
    mechanical signals, SPEC.md §1.1).
    """

    high_surprise: tuple[AuditHighSurprise, ...]
    cadence_result: C5CadenceResult
    domain_scope: DomainScope
    top_cited: tuple[AuditTopCited, ...]
    dissent_heavy: tuple[DissentHeavyEntry, ...]
    saturated_clusters: tuple[SaturatedCluster, ...]
    criteria_evaluations: tuple[CriterionEvaluation, ...]


class _StrategyLike(Protocol):
    """The minimal strategy shape C5 reads from the archive (spec-016 Strategy)."""

    @property
    def sha(self) -> str: ...
    @property
    def summary_md(self) -> str: ...


class StrategyTopK(Protocol):
    """The spec-016 StrategyArchive seam C5 reads: top-K most-productive strategies.

    Matches ``factory.strategy.StrategyArchive.top_k`` structurally so the orchestrator
    layer never imports the strategy module (which sits below it) — the operator
    injects the real archive and the test injects a fake. ``top_k`` returns the
    strategies ranked by reward EMA whose ``summary_md`` carries the domain-shift
    directives C5 deliberates over.
    """

    def top_k(self, k: int) -> tuple[_StrategyLike, ...]: ...


class C5CouncilRunner(Protocol):
    """Injected C5 deliberation call: context -> CouncilVerdict.

    Mirrors the StateMachine dispatch seam so C5 is testable without live LLM
    calls; the operator wires a runner that builds the context document and calls
    ``Council.deliberate(C5, ...)``. The return is a CouncilVerdict-like object with
    ``chairman_decision`` and ``session_id`` attributes.
    """

    def __call__(self, context: C5Context) -> object: ...


# ---- C5 cross-simulator coverage signal (SPEC §11 Phase B, T3) ----
# Structural seam onto factory.catalog.Catalog's two read-only coverage accessors, so the
# orchestrator layer reads the SPEC §11 Phase B cross-sim coverage WITHOUT importing the
# validation package (avoiding the layering coupling) — exactly mirroring the StrategyTopK
# seam onto the strategy archive. The operator injects the real Catalog; a test injects a
# fake. Absent (None) -> the coverage signal is unmeasured this tick and the criterion
# evaluates met=None (the same non-fatal degrade-to-available-signals discipline C5 uses
# for an unavailable strategy archive, spec §6).
class CrossSimCoverageReader(Protocol):
    """The catalog read C5 uses to assemble the cross-simulator coverage floor.

    ``cross_simulator_coverage`` maps each domain that has cross-validatable observables to
    that sorted observable tuple (a domain with none is OMITTED — the catalog SSOT,
    ``factory.catalog.api.Catalog.cross_simulator_coverage``). ``active_domains`` is the set
    of non-empty domains the catalog hosts ACTIVE entries for. Both are pure registry reads;
    matching them structurally keeps the orchestrator layer from importing the validation
    package to obtain the same signal.
    """

    def cross_simulator_coverage(self) -> dict[DomainName, tuple[ObservableName, ...]]: ...

    def active_domains(self) -> frozenset[DomainName]: ...


class C5Scheduler:
    """Slow-cadence program-direction council, independent of the per-cycle loop.

    ``tick`` runs the C5 council only if the configured cadence has elapsed since
    the last run, builds a context document from ledger audit signals (plus, when
    available, a strategy-archive summary), deliberates, and applies the chairman
    decision to the DomainScope. Archive unavailability is non-fatal: the scheduler
    degrades to ledger-only signals (spec §6). This skeleton owns cadence + decision
    routing + scope mutation; the live council call is injected (no runner means
    no-op, mirroring the StateMachine seam) so it is testable offline.
    """

    def __init__(
        self,
        cadence: timedelta,
        ledger: Ledger,
        domain_scope: DomainScope,
        *,
        council_runner: C5CouncilRunner | None = None,
        strategy_archive: StrategyTopK | None = None,
        catalog_coverage: CrossSimCoverageReader | None = None,
        archive_top_k: int = 5,
        strategy_summaries: tuple[StrategyArchiveSummary, ...] = (),
        clock: Callable[[], datetime] | None = None,
        scope_path: Path | None = None,
        budget_tracker: BudgetTracker | None = None,
        audit_top_k: int = 10,
        dissent_heavy_k: int = 10,
        saturation_min_attempts: int = 3,
        saturation_negative_fraction_threshold: float = 0.75,
        saturation_max_mean_surprise_bits: float = 0.5,
    ) -> None:
        """Wire the scheduler.

        Args:
            cadence: Minimum wall time between runs (spec §3 default: weekly;
                fortnightly in Phase B Lap 2 — the cadence VALUE is operator-owned and
                injected, this class only honors it).
            ledger: Evidence Ledger for the audit queries (top_high_surprise,
                top_cited, dissent_heavy, saturated_hypothesis_clusters).
            domain_scope: The scope this scheduler mutates on approve/qualified.
            council_runner: Optional injected C5 council call. Absent -> tick is a
                no-op that still honors cadence (the live runner is wired by the
                operator, mirroring the StateMachine dispatch seam).
            strategy_archive: Optional spec-016 StrategyArchive (anything exposing
                ``top_k(k)``). When supplied, C5 reads the top-K productive strategies
                from it (spec §5.5 step 2) and parses their ``summary_md`` for approved
                domain-shift directives — the REAL archive seam, replacing the manual
                ``strategy_summaries``. Archive unavailability is non-fatal (spec §6).
            archive_top_k: K for ``strategy_archive.top_k`` (spec §3
                ``archive_productivity_top_k`` default 5).
            catalog_coverage: Optional injected catalog read seam (SPEC §11 Phase B, T3)
                exposing ``cross_simulator_coverage()`` + ``active_domains()`` — the
                ``factory.catalog.Catalog``. When supplied, ``tick`` assembles the
                ``min_cross_sim_observables`` expansion signal (the per-active-domain
                cross-validatable-observable floor). Absent -> that signal is unmeasured and
                the criterion evaluates ``met=None`` (the same non-fatal degrade C5 uses for
                an unavailable archive; never silently True/False). Read-only — a pure
                registry projection, no scope mutation.
            strategy_summaries: Optional pre-parsed StrategyArchive summaries — the
                fallback when no live ``strategy_archive`` is wired (kept for tests +
                the operator's pre-archive path).
            clock: Optional zero-arg callable returning the current datetime
                (defaults to ``datetime.now(UTC)``); injected for deterministic
                cadence tests.
            scope_path: Optional fixed ``domain_scope.json`` path. When set, a scope
                mutation (approve/qualified) is persisted there via
                ``domain.persist_domain_scope`` so the ledger's ``domain_scope_expanded``
                relitigation trigger reads the new scope. None -> no persistence (a unit
                cycle), mirroring the council_runner-None seam.
            budget_tracker: Optional injected ``BudgetTracker`` (SPEC §11 Phase C). When a
                tick's verdict carries a ``Set-hypothesis-budget`` directive AND a tracker
                is wired, the scheduler calls ``budget_tracker.set_cap(per_hypothesis_usd=
                ...)`` so C5 can routinely raise the per-hypothesis cap. None -> the budget
                directive is a no-op (still recorded), mirroring the council_runner-None
                offline seam (the operator wires the live tracker). A directive the tracker
                REJECTS (an over-aggregate per-hyp cap -> ``BudgetConfigError``) is recorded
                as rejected on the decision record, never silently dropped and never crashing
                the tick.

        Saturation/audit knobs (EXTERNALLY-OWNED, calibration-pending — spec 003 §9
        "C5 expansion criteria semantics ... Needs calibration"). The decision owner is
        the operator/PRD acceptance run, not this module, so they are typed + documented
        + tested config with conservative defaults, never hardcoded magic:
            audit_top_k: K for the high-surprise + top-cited audit rows in the context.
            dissent_heavy_k: K for the dissent-heavy audit rows.
            saturation_min_attempts / saturation_negative_fraction_threshold /
            saturation_max_mean_surprise_bits: the thresholds passed verbatim to
                ``Ledger.saturated_hypothesis_clusters`` (the GC.3 "retire saturated
                gap-clusters" signal). The ledger classifies; the council decides.
        """
        logger.debug("C5Scheduler.__init__(cadence=%s, scope_path=%s)", cadence, scope_path)
        self._cadence = cadence
        self._ledger = ledger
        self._domain_scope = domain_scope
        self._council_runner = council_runner
        self._strategy_archive = strategy_archive
        self._catalog_coverage = catalog_coverage
        self._archive_top_k = archive_top_k
        self._strategy_summaries = strategy_summaries
        self._clock = clock if clock is not None else _utc_now
        self._scope_path = scope_path
        self._budget_tracker = budget_tracker
        self._audit_top_k = audit_top_k
        self._dissent_heavy_k = dissent_heavy_k
        self._saturation_min_attempts = saturation_min_attempts
        self._saturation_negative_fraction_threshold = saturation_negative_fraction_threshold
        self._saturation_max_mean_surprise_bits = saturation_max_mean_surprise_bits
        self._last_run_at: datetime | None = None

    @property
    def domain_scope(self) -> DomainScope:
        """The current (possibly mutated) domain scope."""
        return self._domain_scope

    def tick(self) -> C5CadenceResult | None:
        """Run C5 if the cadence has elapsed; else no-op (returns None).

        On a due tick: spot-check the highest-leverage findings' integrity (GC.4 —
        re-verify + quarantine corrupt entries), build the enriched C5 context (the
        ledger audit signals + the informational expansion-criteria evaluation + parsed
        strategy summaries), call the injected council runner, apply the chairman decision
        to BOTH scope axes (domains + simulator ids, SPEC §2) and the per-hypothesis budget
        (SPEC §11), and PERSIST a measurable :class:`C5DecisionRecord` (the audit surface;
        spec §5.5 / spec 012:677). ``no_consensus`` emits ``factory.state_machine.
        c5_no_consensus`` and makes no scope/budget change (spec §5.5).

        Returns the parsed :class:`C5CadenceResult` with its ``decision_record`` /
        ``decision_record_hash`` populated (the handle the operator hub sinks) on a due tick
        WITH a runner, else None (cadence not elapsed, or no runner wired). The cadence is
        honored (and the spot-check runs) even with no runner, so the integrity audit is not
        skipped just because deliberation is not wired; only the deliberate + apply + persist
        step is gated on the runner (mirroring the dispatch seam).
        """
        now = self._clock()
        if not self._cadence_elapsed(now):
            return None
        self._last_run_at = now

        high_surprise = tuple(self._ledger.top_high_surprise_with_dependents(self._audit_top_k))
        top_cited = tuple(self._ledger.top_cited_entries(self._audit_top_k))
        # GC.4 integrity spot-check BEFORE deliberation: re-verify the shortlisted
        # high-leverage entries and quarantine any that fail (so the council never
        # deliberates over a corrupt finding).
        self._spot_check_integrity(high_surprise, top_cited)

        cadence_result = parse_c5_cadence(self._resolve_strategy_summaries())
        if self._council_runner is None:
            logger.info("C5Scheduler.tick: cadence elapsed but no council_runner; no-op")
            return None

        saturated_clusters = self._ledger.saturated_hypothesis_clusters(
            min_attempts=self._saturation_min_attempts,
            negative_fraction_threshold=self._saturation_negative_fraction_threshold,
            max_mean_surprise_bits=self._saturation_max_mean_surprise_bits,
        )
        signals = ExpansionSignals(
            saturated_cluster_count=len(saturated_clusters),
            feasible_finding_count=self._feasible_finding_count(),
            cross_sim_observable_floor=self._cross_sim_observable_floor(),
        )
        criteria_evaluations = evaluate_expansion_criteria(
            parse_expansion_criteria(self._domain_scope.expansion_criteria), signals
        )
        context = C5Context(
            high_surprise=high_surprise,
            cadence_result=cadence_result,
            domain_scope=self._domain_scope,
            top_cited=top_cited,
            dissent_heavy=tuple(self._ledger.dissent_heavy_entries(self._dissent_heavy_k)),
            saturated_clusters=saturated_clusters,
            criteria_evaluations=criteria_evaluations,
        )
        verdict = self._council_runner(context)
        record = self._apply_decision(
            verdict, cadence_result, saturated_clusters, criteria_evaluations
        )
        # Return the parsed cadence result carrying the persisted decision record + hash
        # (the operator hub sinks it); the parser left those fields None.
        return replace(
            cadence_result,
            decision_record=record,
            decision_record_hash=record.provenance_hash,
        )

    def _feasible_finding_count(self) -> int:
        """Count non-stale PASSED ledger entries (the supply of usable findings in scope).

        A feasible finding is one that reached the PASSED terminal (published
        internal/external) — the GC-relevant supply the ``min_feasible_findings``
        expansion criterion gates on. Stale entries (quarantined by the spot-check or a
        relitigation) are excluded so a contracted supply is observable. This is an
        informational signal for the council, not a decision.

        Reads the count via ``Ledger.count_active_by_result`` (a pure ``SELECT COUNT(*)``)
        rather than loading every PASSED artifact: the per-fortnight C5 tick must stay
        O(1) in artifact I/O and must NOT crash if a single passed sidecar is corrupt
        (the spot-check, not this signal, is the integrity boundary).
        """
        return self._ledger.count_active_by_result(EvidenceResult.PASSED)

    # ---- C5 cross-simulator coverage signal (SPEC §11 Phase B, T3) ----
    def _cross_sim_observable_floor(self) -> int | None:
        """Per-active-domain cross-validatable-observable floor — the SPEC §11 Phase B signal.

        Assembled from the injected catalog seam (``cross_simulator_coverage()`` +
        ``active_domains()``, the catalog SSOT — NOT the validation package, to keep the
        orchestrator layer uncoupled). The floor is the MINIMUM, over the operationally
        active domains, of the count of cross-validatable observables that domain has;
        ``min_cross_sim_observables:>=1`` is therefore met iff EVERY active domain has
        cross-sim enabled for ≥1 observable — the exact SPEC §11 Phase B acceptance predicate
        ("cross-sim enabled for ≥1 observable in each active domain"). The min (not the
        total) is the scalar because that predicate is universally quantified over domains;
        a total would let one rich domain mask an uncovered one.

        "Operationally active" reconciles the live scope with the registry: the domains in
        BOTH ``DomainScope.allowed_domains`` (operator scope) AND ``Catalog.active_domains()``
        (domains the catalog actually hosts active entries for). A scope domain absent from
        the catalog is an onboarding gap measured elsewhere (T1), not a cross-sim floor of 0
        here. A domain present but missing from ``cross_simulator_coverage()`` contributes 0
        (a single simulator, no cross-validatable sibling) and pulls the floor down — the
        intended SPEC §11 fail signal.

        Returns ``None`` (unmeasured this tick) when NO catalog seam is wired, or when there
        is no operationally-active domain (an empty min is undefined; SPEC §11's "each active
        domain" is vacuous, so the criterion is left unevaluated rather than reported as 0).
        A None floor makes the ``min_cross_sim_observables`` criterion evaluate ``met=None``
        — never a silent pass/fail.
        """
        if self._catalog_coverage is None:
            return None
        active_domains = self._catalog_coverage.active_domains() & frozenset(
            self._domain_scope.allowed_domains
        )
        if not active_domains:
            return None
        coverage = self._catalog_coverage.cross_simulator_coverage()
        return min(len(coverage.get(domain, ())) for domain in active_domains)

    def _spot_check_integrity(
        self,
        high_surprise: tuple[AuditHighSurprise, ...],
        top_cited: tuple[AuditTopCited, ...],
    ) -> None:
        """Re-verify the shortlisted high-leverage findings; quarantine any that fail (GC.4).

        SPEC.md §3.3 C5 "spot-check internal findings": an INTEGRITY re-read, NOT a re-run.
        For each unique non-stale shortlisted entry (high-surprise ∪ top-cited), the entry
        is re-read through the ledger's own verifying read (``Ledger.get_by_hash`` recomputes
        the artifact hash against the stored ``provenance_hash`` over the ledger's SSOT
        ``json_path``). An entry whose artifact has been TAMPERED or corrupted is
        ``mark_stale``'d — quarantined out of default queries (and thus out of the council's
        context) — and the audit CONTINUES to the next entry.
        """
        seen: set[ArtifactHash] = set()
        for entry_hash in (
            *(row.entry_hash for row in high_surprise if not row.is_stale),
            *(row.entry_hash for row in top_cited if not row.is_stale),
        ):
            if entry_hash in seen:
                continue
            seen.add(entry_hash)
            self._spot_check_one(entry_hash)

    def _spot_check_one(self, entry_hash: ArtifactHash) -> None:
        """Re-verify one shortlisted entry; ``mark_stale`` it iff its artifact fails (GC.4).

        Delegates the integrity re-read to ``Ledger.get_by_hash`` (the ledger's SSOT
        verifying read — it locates the artifact by its recorded ``json_path`` and runs
        ``verify_self``). A clean re-verify is a no-op.

        This is the one place a narrow integrity catch is justified: the spot-check's
        PURPOSE is to FIND and quarantine corrupt findings, so a corruption signal is the
        expected POSITIVE result, not an error to propagate — the entry is ``mark_stale``'d
        and the audit continues. The catch is restricted to exactly the two integrity
        signals ``get_by_hash`` raises on a corrupt artifact: ``ArtifactProvenanceMismatch``
        (content tamper — ``verify_self`` recomputes a different hash) and ``LedgerCorruption``
        (an unparseable / torn artifact JSON). ``EntryNotFound`` and every other fault stay
        loud. It is NOT broadened.
        """
        try:
            self._ledger.get_by_hash(entry_hash)
        except (ArtifactProvenanceMismatch, LedgerCorruption) as exc:
            logger.warning("C5 spot-check: entry %s failed re-verification: %s", entry_hash, exc)
            self._ledger.mark_stale(
                entry_hash,
                reason=f"c5_spot_check_integrity_failure: {exc}",
                marked_by="c5_scheduler",
            )

    def _resolve_strategy_summaries(self) -> tuple[StrategyArchiveSummary, ...]:
        """The StrategyArchive summaries C5 parses for domain-shift directives (§5.5 step 2).

        Prefers the LIVE archive: ``strategy_archive.top_k(archive_top_k)`` returns the
        most productive strategies (ranked by reward EMA), each carrying a
        ``summary_md`` whose ``Allowed-domain-shift:`` lines ``parse_c5_cadence``
        turns into approved DomainShifts. Falls back to the manually-supplied
        ``strategy_summaries`` when no archive is wired. Archive read failure is
        non-fatal (spec §6): C5 degrades to ledger-only signals.
        """
        if self._strategy_archive is None:
            return self._strategy_summaries
        try:
            strategies = self._strategy_archive.top_k(self._archive_top_k)
        except FactoryError as exc:
            logger.warning("C5 strategy archive unavailable; degrading: %s", exc)
            return self._strategy_summaries
        return tuple(
            StrategyArchiveSummary(strategy_sha=s.sha, summary_md=s.summary_md)
            for s in strategies
        )

    def _apply_decision(
        self,
        verdict: object,
        cadence_result: C5CadenceResult,
        saturated_clusters: tuple[SaturatedCluster, ...],
        criteria_evaluations: tuple[CriterionEvaluation, ...],
    ) -> C5DecisionRecord:
        """Apply a chairman decision and persist its measurable record (spec §5.5 step 5).

        ``approve`` / ``qualified`` fold BOTH scope axes through ONE
        ``domain.update_domain_scope`` mutation — add/remove ``allowed_domains`` (GC.5/GE.5)
        AND add/remove ``allowed_simulator_ids`` (SPEC §2) — persist the mutated scope when a
        ``scope_path`` is wired (GE.4), apply any ``Set-hypothesis-budget`` directive via an
        injected ``BudgetTracker`` (SPEC §11), and PERSIST every ``Retire-cluster`` retirement
        into the ledger's ``retired_clusters`` suppression set so it is ENFORCED at G0 (SPEC
        §3.3, T7 — a re-entering hypothesis whose fingerprint matches is parked unless a
        ``relitigate_if`` trigger revives it), not merely recorded on the decision record.
        ``qualified`` additionally stamps the ``qualified_track`` marker onto the mutated
        scope's ``expansion_criteria`` (a note, no schema change — spec §5.5).
        ``no_consensus`` emits ``c5_no_consensus`` and changes nothing; ``reject`` records
        only. The Council's decision is applied verbatim — never overridden (SPEC.md §1.1).

        Returns the persisted :class:`C5DecisionRecord` — the measurable, content-addressed
        account of what was shown (the saturated-cluster retire signal, the criteria
        evaluations) and what was applied (the per-axis shifts, the budget directive
        outcome). The record is persisted EVERY tick (all four decisions) so the slow-cadence
        human audit sees the full program-direction history, not only the mutations.
        """
        decision = str(getattr(verdict, "chairman_decision", "no_consensus"))
        applies_mutation = decision in {"approve", "qualified"}

        applied_domain_shifts = (
            cadence_result.allowed_domain_shifts if applies_mutation else ()
        )
        applied_simulator_shifts = (
            cadence_result.allowed_simulator_shifts if applies_mutation else ()
        )
        applied_cluster_retirements = (
            cadence_result.cluster_retirements if applies_mutation else ()
        )
        if applies_mutation:
            self._domain_scope = _apply_scope_shifts(
                self._domain_scope,
                applied_domain_shifts,
                applied_simulator_shifts,
                qualified=decision == "qualified",
                clock=self._clock,
            )
            self._persist_scope_if_configured()

        budget_records = self._apply_budget_directives(
            cadence_result.budget_directives, decision
        )

        record = self._build_decision_record(
            verdict=verdict,
            decision=decision,
            applied_domain_shifts=applied_domain_shifts,
            applied_simulator_shifts=applied_simulator_shifts,
            applied_cluster_retirements=applied_cluster_retirements,
            saturated_clusters=saturated_clusters,
            criteria_evaluations=criteria_evaluations,
            budget_records=budget_records,
        )
        self._persist_decision_record(record)
        self._persist_retired_clusters(record)
        self._emit_decision_telemetry(record)
        if decision == "no_consensus":
            self._emit_no_consensus(str(getattr(verdict, "session_id", "")))
        return record

    def _persist_retired_clusters(self, record: C5DecisionRecord) -> None:
        """Make this decision's retirements CONSEQUENTIAL: persist them to the suppression set.

        SPEC §3.3 enforcement (T7): the saturated-cluster rows this decision tagged
        ``retired=True`` (the SSOT computed in ``_build_decision_record`` from the applied
        ``Retire-cluster:`` directives) are written into the ledger's durable
        ``retired_clusters`` table via its typed API — the SAME ``hypothesis_id`` axis the G0
        dedup pre-check keys on (``gap_hypothesis_fingerprint`` == ``entries.hypothesis_id``),
        so a re-entering hypothesis whose fingerprint matches is PARKED at G0 (unless a
        relitigation trigger revives it). Recording the retired ids here — not only on the
        content-addressed decision record — is what turns retirement from an audit label into
        an enforced suppression. Empty on a decision that retired nothing (the typed method
        no-ops).
        """
        retired_ids = tuple(
            cluster.hypothesis_id for cluster in record.saturated_clusters if cluster.retired
        )
        self._ledger.record_retired_clusters(
            retired_ids,
            decision_record_hash=record.provenance_hash,
            retired_at=record.created_at,
        )

    def _apply_budget_directives(
        self, directives: tuple[BudgetDirective, ...], decision: str
    ) -> tuple[C5BudgetDirectiveRecord, ...]:
        """Apply each ``Set-hypothesis-budget`` directive via the injected tracker (SPEC §11).

        A directive is applied (``budget_tracker.set_cap(per_hypothesis_usd=...)``) only on an
        approve/qualified decision AND only when a tracker is wired (None tracker = offline
        no-op, mirroring the council_runner seam). A directive the tracker REJECTS — an
        over-aggregate per-hypothesis cap, which ``set_cap`` refuses with
        ``BudgetConfigError`` (spec 013 §4.1) — is recorded as ``applied=False`` with the loud
        rejection message, NOT suppressed and NOT allowed to crash the whole tick: only
        ``BudgetConfigError`` is caught here (narrowly), so a genuine budget integrity fault
        (ledger/state corruption) still propagates loudly. On a reject/no_consensus decision,
        a parsed directive is recorded un-applied so the audit still sees what the council saw.
        """
        records: list[C5BudgetDirectiveRecord] = []
        for directive in directives:
            if decision not in {"approve", "qualified"}:
                records.append(
                    self._budget_record(
                        directive,
                        applied=False,
                        rejection_reason=(
                            f"chairman decision was {decision!r}; budget directive not applied"
                        ),
                    )
                )
                continue
            if self._budget_tracker is None:
                # Offline no-op: the directive is recorded but no cap is set (the live tracker
                # is wired by the operator). applied=False, no rejection (not a rejection).
                records.append(self._budget_record(directive, applied=False))
                continue
            try:
                self._budget_tracker.set_cap(per_hypothesis_usd=directive.per_hypothesis_usd)
            except BudgetConfigError as exc:
                # An over-aggregate per-hypothesis cap: record the rejection (loud message)
                # and continue — never crash the tick, never suppress the signal.
                logger.warning(
                    "C5 budget directive rejected (per-hyp $%g): %s",
                    directive.per_hypothesis_usd,
                    exc,
                )
                records.append(
                    self._budget_record(directive, applied=False, rejection_reason=str(exc))
                )
            else:
                records.append(self._budget_record(directive, applied=True))
        return tuple(records)

    @staticmethod
    def _budget_record(
        directive: BudgetDirective, *, applied: bool, rejection_reason: str | None = None
    ) -> C5BudgetDirectiveRecord:
        """Build one C5BudgetDirectiveRecord from a parsed directive + its set_cap outcome."""
        return C5BudgetDirectiveRecord(
            per_hypothesis_usd=directive.per_hypothesis_usd,
            rationale=directive.rationale,
            strategy_sha=directive.strategy_sha,
            applied=applied,
            rejection_reason=rejection_reason,
        )

    def _build_decision_record(
        self,
        *,
        verdict: object,
        decision: str,
        applied_domain_shifts: tuple[DomainShift, ...],
        applied_simulator_shifts: tuple[SimulatorShift, ...],
        applied_cluster_retirements: tuple[ClusterRetirement, ...],
        saturated_clusters: tuple[SaturatedCluster, ...],
        criteria_evaluations: tuple[CriterionEvaluation, ...],
        budget_records: tuple[C5BudgetDirectiveRecord, ...],
    ) -> C5DecisionRecord:
        """Assemble the content-addressed C5DecisionRecord for this decision (spec §5.5).

        Tags each MEASURED saturated cluster ``retired`` iff this decision retired it — i.e.
        the council named that cluster's ``hypothesis_id`` in a ``Retire-cluster`` directive
        (SPEC §3.3 "retire saturated gap-clusters"). The match is on the hypothesis_id axis
        (cluster id == cluster id), the SAME identifier the saturation query keys on, so the
        retire-saturated tie is genuine end-to-end — NOT a domain-name match (a gap-cluster id
        and a physics-domain name are disjoint, so a ``Retire-domain`` directive never tags a
        cluster). ``verdict_hash`` is the verdict's own provenance hash when it is a
        content-addressed CouncilVerdict (so the record links to its deliberation), else "" for
        a duck-typed stand-in. The record hash is computed over its content (base artifact
        machinery).
        """
        decision_literal = _as_chairman_decision(decision)
        retired_cluster_ids = frozenset(
            retirement.hypothesis_id for retirement in applied_cluster_retirements
        )
        cluster_rows = tuple(
            C5SaturatedClusterDecision(
                hypothesis_id=cluster.hypothesis_id,
                attempt_count=cluster.attempt_count,
                negative_fraction=cluster.negative_fraction,
                mean_surprise_bits=cluster.mean_surprise_bits,
                retired=str(cluster.hypothesis_id) in retired_cluster_ids,
            )
            for cluster in saturated_clusters
        )
        record = C5DecisionRecord(
            artifact_type="C5DecisionRecord",
            created_at=self._clock(),
            provenance_hash="0" * 64,
            parent_hashes=(self._domain_scope.provenance_hash,),
            chairman_decision=decision_literal,
            session_id=str(getattr(verdict, "session_id", "")),
            verdict_hash=_artifact_hash_or_empty(verdict),
            qualified_track=decision == "qualified",
            domain_shifts=tuple(
                C5DomainShiftRecord(
                    domain=shift.domain,
                    action=shift.action,
                    rationale=shift.rationale,
                    strategy_sha=shift.strategy_sha,
                )
                for shift in applied_domain_shifts
            ),
            simulator_shifts=tuple(
                C5SimulatorShiftRecord(
                    simulator_id=SimulatorId(shift.simulator_id),
                    action=shift.action,
                    rationale=shift.rationale,
                    strategy_sha=shift.strategy_sha,
                )
                for shift in applied_simulator_shifts
            ),
            saturated_clusters=cluster_rows,
            criteria_evaluations=tuple(
                C5CriterionEvaluationRecord(
                    kind=evaluation.criterion.kind,
                    raw=evaluation.criterion.raw,
                    met=evaluation.met,
                    observed=evaluation.observed,
                    detail=evaluation.detail,
                )
                for evaluation in criteria_evaluations
            ),
            budget_directives=budget_records,
        )
        return record.model_copy(update={"provenance_hash": record.compute_hash()})

    def _persist_decision_record(self, record: C5DecisionRecord) -> None:
        """Persist the C5DecisionRecord as a content-addressed artifact (spec 012:677).

        Writes ``<artifact_root>/_c5/decisions/<hash>.json`` through the SSOT
        ``write_artifact_atomic`` helper (verify-before-write, atomic + durable), the SAME
        directory ``Ledger.list_c5_decisions`` reads for the human spot-check audit. The
        ledger owns the path (``c5_decisions_dir``) so writer and reader share one SSOT.
        """
        write_artifact_atomic(self._ledger.c5_decisions_dir(), record)

    def _emit_decision_telemetry(self, record: C5DecisionRecord) -> None:
        """Emit the C5 measurable-decision telemetry for one persisted record (spec §5.5).

        One ``c5_decision`` event per tick (carrying the decision, record hash, and applied
        shift/retire counts); one ``c5_retire`` per saturated cluster this decision retired
        (so a retire is independently observable); and one ``c5_scope_change`` when the
        decision actually changed scope (either axis) or set a budget cap. All to the C5
        scheduler's ``runs/_c5`` log, alongside ``c5_no_consensus``.
        """
        retired = tuple(c for c in record.saturated_clusters if c.retired)
        applied_budget = tuple(b for b in record.budget_directives if b.applied)
        emitter = self._c5_emitter()
        emitter.emit(
            f"{NAMESPACE}.c5_decision",
            {
                "decision": record.chairman_decision,
                "session_id": record.session_id,
                "decision_record_hash": record.provenance_hash,
                "domain_shift_count": len(record.domain_shifts),
                "simulator_shift_count": len(record.simulator_shifts),
                "retired_cluster_count": len(retired),
                "applied_budget_count": len(applied_budget),
            },
        )
        for cluster in retired:
            emitter.emit(
                f"{NAMESPACE}.c5_retire",
                {
                    "hypothesis_id": str(cluster.hypothesis_id),
                    "attempt_count": cluster.attempt_count,
                    "negative_fraction": cluster.negative_fraction,
                    "decision_record_hash": record.provenance_hash,
                },
            )
        if record.domain_shifts or record.simulator_shifts or applied_budget:
            emitter.emit(
                f"{NAMESPACE}.c5_scope_change",
                {
                    "decision": record.chairman_decision,
                    "added_domains": [s.domain for s in record.domain_shifts if s.action == "add"],
                    "removed_domains": [
                        s.domain for s in record.domain_shifts if s.action == "remove"
                    ],
                    "added_simulator_ids": [
                        str(s.simulator_id) for s in record.simulator_shifts if s.action == "add"
                    ],
                    "removed_simulator_ids": [
                        str(s.simulator_id)
                        for s in record.simulator_shifts
                        if s.action == "remove"
                    ],
                    "set_per_hypothesis_usd": [b.per_hypothesis_usd for b in applied_budget],
                    "decision_record_hash": record.provenance_hash,
                },
            )

    def _persist_scope_if_configured(self) -> None:
        """Persist the mutated DomainScope to ``scope_path`` if one was injected (GE.4).

        Writes ``domain_scope.json`` (the fixed path the ledger's ``domain_scope_expanded``
        relitigation trigger reads) so a scope EXPANSION actually revives the hypotheses
        parked for it. None ``scope_path`` (a unit cycle) is a no-op, mirroring the
        council_runner-None seam so the scheduler is testable offline.
        """
        if self._scope_path is None:
            return
        persist_domain_scope(self._domain_scope, self._scope_path)

    def _c5_emitter(self) -> TelemetryEmitter:
        """A TelemetryEmitter writing the C5 scheduler's ``runs/_c5/cycle.jsonl`` log.

        One log for every C5 telemetry suffix (``c5_decision`` / ``c5_retire`` /
        ``c5_scope_change`` / ``c5_no_consensus``), so the slow-cadence program-direction
        history is one append-only file (cwd-relative ``runs/_c5``, matching the operator's
        mutation workspace and the prior no-consensus emitter location).
        """
        return TelemetryEmitter(
            Path("runs") / "_c5", EventRegistry.build(), mock_mode=False, cycle_id="c5"
        )

    def _emit_no_consensus(self, session_id: str) -> None:
        """Emit the c5_no_consensus telemetry event (spec §5.5 no_consensus branch)."""
        self._c5_emitter().emit(f"{NAMESPACE}.c5_no_consensus", {"session_id": session_id})

    def _cadence_elapsed(self, now: datetime) -> bool:
        """True if at least ``cadence`` has passed since the last run (or first run)."""
        if self._last_run_at is None:
            return True
        return (now - self._last_run_at) >= self._cadence


def _apply_scope_shifts(
    scope: DomainScope,
    domain_shifts: tuple[DomainShift, ...],
    simulator_shifts: tuple[SimulatorShift, ...],
    *,
    qualified: bool = False,
    clock: Callable[[], datetime] | None = None,
) -> DomainScope:
    """Fold approved C5 shifts into a DomainScope on BOTH axes (expand AND contract).

    Partitions the domain shifts AND the simulator-id shifts by ``action`` and applies them
    through the SINGLE ``domain.update_domain_scope`` mutation (DRY + one provenance-lineage
    link for the whole decision, SPEC §2's two scope axes mutated together): ``add``
    directives widen ``allowed_domains`` / ``allowed_simulator_ids``, ``remove`` directives
    (Retire-/Contract-domain, ``-<id>``) narrow them. When ``qualified`` is set, the
    ``QUALIFIED_TRACK_CRITERION`` marker is stamped onto ``expansion_criteria`` (a note, no
    schema change) so the qualified track is durable + observable on the persisted scope
    (spec §5.5). An approve/qualified with no shifts still produces a (possibly note-only)
    mutation so the decision is recorded. ``clock`` (the scheduler's own clock) supplies the
    mutated scope's write-time ``created_at`` — the watermark the ``domain_scope_expanded``
    trigger compares a scope-parked entry against, so a real C5 expansion revives it.
    """
    add_criteria = (QUALIFIED_TRACK_CRITERION,) if qualified else ()
    if not domain_shifts and not simulator_shifts and not add_criteria:
        return scope
    return update_domain_scope(
        scope,
        {
            "add_domains": tuple(s.domain for s in domain_shifts if s.action == "add"),
            "remove_domains": tuple(s.domain for s in domain_shifts if s.action == "remove"),
            "add_simulator_ids": tuple(
                s.simulator_id for s in simulator_shifts if s.action == "add"
            ),
            "remove_simulator_ids": tuple(
                s.simulator_id for s in simulator_shifts if s.action == "remove"
            ),
            "add_expansion_criteria": add_criteria,
        },
        clock=clock,
    )


def _as_chairman_decision(decision: str) -> C5ChairmanDecision:
    """Narrow a raw decision string to the closed C5ChairmanDecision literal (loud on garbage).

    The verdict's ``chairman_decision`` is one of the four council outcomes; a value outside
    that set is a malformed verdict (a code/contract bug), surfaced LOUD rather than silently
    coerced — the C5 decision record's decision field is an integrity field, not free text.
    Iterating the typed tuple narrows the match to the exact literal member (no cast).
    """
    matched = next((value for value in _C5_CHAIRMAN_DECISIONS if value == decision), None)
    if matched is not None:
        return matched
    raise GateError(
        f"C5 verdict carried an unknown chairman_decision {decision!r}; "
        f"expected one of {list(_C5_CHAIRMAN_DECISIONS)}"
    )


def _artifact_hash_or_empty(verdict: object) -> str:
    """The verdict's content-addressed provenance hash, or "" for a duck-typed stand-in.

    A real C5 CouncilVerdict is content-addressed; its ``provenance_hash`` links the decision
    record to the deliberation that produced it. A bare object with no valid 64-hex hash
    (an offline test stand-in) records "" — the link is absent, never fabricated.
    """
    candidate = getattr(verdict, "provenance_hash", "")
    if isinstance(candidate, str) and _HEX64_RE.match(candidate):
        return candidate
    return ""


# --------------------------------------------------------------------------
# Module-private helpers
# --------------------------------------------------------------------------

# Budget CAP-breach errors the run loop catches and routes to terminate_intractable
# (spec §6; design §2). Deliberately excludes budget INTEGRITY faults
# (BudgetLedgerCorrupted / BudgetConfigError / BudgetStateError) so those stay loud.
_BUDGET_CAP_ERRORS: tuple[type[Exception], ...] = (
    BudgetExhausted,
    AggregateCapTriggered,
    ReservationExpired,
)

# Per-cycle EXECUTION faults a gate body can raise that mean "this hypothesis cycle
# cannot be carried to a decision" — an exhausted/refused LLM council, an OpenAlex /
# literature API failure, a simulator-adapter failure, a writer failure, a selector
# failure, or a transient LLM transport fault. An autonomous factory MUST route these
# to a documented terminal (terminate_intractable, spec §6) and continue with the next
# hypothesis — never crash the whole run loop on a transient vendor 429. This mirrors
# the GenVerError treatment; the fault is logged at WARNING and recorded on the
# terminal entry's notes (traceable, not silently absorbed).
#
# These are caught as BROAD module bases for simplicity; the handler then RE-RAISES
# the `_LOUD_FAULTS` carve-out below. Anything NOT in that carve-out is a genuine
# transient/per-cycle fault (LLM/council exhaustion, a transient API failure, a
# simulator-adapter run failure, an operational writer/selector failure) and is the
# intended intractable route.
#
# Deliberately EXCLUDED so they stay LOUD and propagate untouched (not even caught):
# artifact tamper (ArtifactProvenanceMismatch / *ValidationError), an undefined route
# (GateRouteUndefined), ledger/budget corruption, and OpenRouterAuthError (NOT a
# TransientAPIError). TransientAPIError covers only retry-exhausted transient transport
# (rate-limit / connect).
_GATE_EXECUTION_FAULTS: tuple[type[Exception], ...] = (
    CouncilError,
    WriterError,
    LiteratureError,
    AdapterError,
    SelectorError,
    TransientAPIError,
    FidelityError,
)
# Faults that subclass an execution-fault base but MUST NOT be absorbed into a per-cycle
# terminal — the handler re-raises them so they fail fast and loud. Three classes, each
# the wrong thing to silently route to intractable:
#   - CONFIG/AUTH (operator misconfiguration): OpenAlexAuthError, OpenAlexPermanentError
#     (literature), PolicyConfigError (literature traversal policy), SelectorConfigError
#     (selector weights). Consistent with OpenRouterAuthError staying loud on the LLM side.
#   - INTEGRITY / corruption (never define away — SOFTWARE_DESIGN integrity boundary):
#     CitationFabrication (writer, SPEC §9 RAG-is-local-only), GraphStoreCorruption
#     (literature cache).
#   - STATE-MACHINE / ADAPTER / LADDER BUG (a should-never-happen invariant violation —
#     abort and notify the operator): NoCouncilVerdictsToEmbed (G5 invoked the Writer
#     before C3+C4 ran, spec-011 §6); AdapterContractViolation (an adapter emitted output
#     violating its declared run-artifact contract — a code bug, spec-006 §"code-bug");
#     LadderEmpty / TierOutOfOrder (a malformed ExperimentSpec ladder or a scheduler
#     driven out of order — a build/orchestration bug, spec-017).
# The Council family has no config/integrity/bug subclass — every member is a genuine
# per-cycle execution fault. The remaining Adapter faults (AdapterRuntimeFailure,
# AdapterNotRegistered, SimulatorConfigInvalid) and Fidelity faults (AdapterRunFailed,
# TierBudgetExhausted, SurrogatePredictionUnavailable, MetricMissing) ARE per-cycle
# (a simulator that fails/can't-run this hypothesis) and correctly route to intractable.
_LOUD_FAULTS: tuple[type[Exception], ...] = (
    OpenAlexAuthError,
    OpenAlexPermanentError,
    PolicyConfigError,
    SelectorConfigError,
    CitationFabrication,
    GraphStoreCorruption,
    NoCouncilVerdictsToEmbed,
    AdapterContractViolation,
    LadderEmpty,
    TierOutOfOrder,
)


# Deterministic code/env provenance for a MOCK cycle's non-numeric terminal. Mock
# cycles must be byte-reproducible (the reference-cycle acceptance test pins the
# terminal entry hash), so they carry a fixed, non-secret label rather than the live
# git/interpreter capture. The "mock:" prefix marks the entry as a mock-workspace
# artifact, never mistaken for a real finding's provenance.
_MOCK_CODE_ENV_HASHES: tuple[str, str] = (
    hashlib.sha256(b"factory:mock:code").hexdigest(),
    hashlib.sha256(b"factory:mock:env").hexdigest(),
)


def _cycle_code_env_hashes() -> tuple[str, str]:
    """The cycle's real (code_hash, env_hash) for a non-numeric terminal's provenance.

    ``code_hash`` is the git HEAD commit sha of the working tree (64-hex), so a
    re-audit can anchor a parked/discarded finding on the code that produced it;
    ``env_hash`` is the sha-256 of the interpreter version string (a stable
    environment fingerprint). Both fall back to a deterministic sha-256 of a fixed
    label when git is unavailable (a wheel install / CI without `.git`) — never the
    old all-zero placeholder, so SPEC §1.8 "provenance everywhere" holds for every
    terminal. NUMERIC terminals instead mirror the ValidationResult's own
    ProvenanceBlock (the spec-009 §5.9 SSOT), so this is only the pre-G4 path.
    """
    code_hash = _git_head_sha() or hashlib.sha256(b"factory:code:unknown").hexdigest()
    env_hash = hashlib.sha256(sys.version.encode("utf-8")).hexdigest()
    return code_hash, env_hash


def _git_head_sha() -> str | None:
    """The 40/64-hex git HEAD sha of the source tree, or None when git is unavailable."""
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = completed.stdout.strip()
    return sha if completed.returncode == 0 and len(sha) == 40 else None


def _build_relitigation_triggers(terminal: TerminalState) -> tuple[RelitigationTrigger, ...]:
    """Build the relitigation triggers a terminal state implies (spec §5.4)."""
    spec = _TERMINAL_RELITIGATION.get(terminal)
    if spec is None:
        return ()
    condition, check_fn = spec
    return (
        RelitigationTrigger(
            condition=condition,
            check_fn=check_fn,
            last_evaluated_at=None,
            currently_satisfied=False,
        ),
    )


def _utc_now() -> datetime:
    """Current UTC time (the C5Scheduler's default clock)."""
    return datetime.now(UTC)


def _as_float(value: object) -> float:
    """Coerce a JSON-loaded numeric to float; 0.0 for None/non-numeric."""
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0


def _read_json(path: Path) -> dict[str, object]:
    """Read a JSON object file written by write_json_atomic."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise GateError(f"{path} is not a JSON object")
    return raw


# --------------------------------------------------------------------------
# Module contract + legacy re-exports (kept until later agents migrate callers)
# --------------------------------------------------------------------------

MODULE_CONTRACT = ModuleContract(
    module_name="state_machine",
    spec_id="003",
    responsibility="Walk one hypothesis through gates G0..G6, persisting an "
    "artifact and routing on outcome after each gate, to a terminal EvidenceLedger "
    "entry.",
    required_inputs=("GapCandidate", "DomainScope", "Budget"),
    produced_outputs=("EvidenceLedgerEntry",),
)


def describe_contract() -> ModuleContract:
    """Return the stable public contract for this module."""
    return MODULE_CONTRACT


__all__ = [
    # spec-003 surface
    "ArtifactNotFound",
    "C5Context",
    "C5CouncilRunner",
    "C5DecisionRecord",
    "C5Scheduler",
    "CrossSimCoverageReader",
    "Gate",
    "GateConfig",
    "GateContext",
    "GateDispatcher",
    "GateError",
    "GateMetadataValue",
    "GateOutcome",
    "GateResult",
    "GateRouteUndefined",
    "GateTimeoutError",
    "ImplementingModuleMissing",
    "MODULE_CONTRACT",
    "QUALIFIED_TRACK_CRITERION",
    "RouteCycleDetected",
    "RouteTable",
    "StateMachine",
    "StrategyTopK",
    "TerminalState",
    "build_mock_dispatchers",
    "describe_contract",
    "gap_hypothesis_fingerprint",
    "load_gate_config",
    "load_routes",
    "terminal_to_evidence_result",
    "validate_routes",
    # legacy/kept surface (concurrency + helpers) — imported by operator + tests
    "BudgetDirective",
    "C5CadenceResult",
    "CheckpointSnapshot",
    "CycleTaskInput",
    "CycleTaskResult",
    "DomainShift",
    "GateName",
    "SimulatorShift",
    "GateTaskInput",
    "GateTaskResult",
    "LiteratureDiscoveryRequest",
    "LiteratureDiscoveryResult",
    "ResumePlan",
    "StrategyArchiveSummary",
    "build_resume_plan",
    "load_checkpoint",
    "parse_c5_cadence",
    "run_cycle",
    "run_cycles_concurrently",
    "run_literature_discovery",
    "save_checkpoint",
]
