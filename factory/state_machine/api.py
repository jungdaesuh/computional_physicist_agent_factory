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

import json
import logging
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

import yaml

from factory.artifacts import (
    ArtifactHash,
    Budget,
    CycleId,
    DomainScope,
    EvidenceLedgerEntry,
    EvidenceResult,
    FactoryControlEvent,
    GapCandidate,
    ProvenanceBlock,
    RelitigationTrigger,
    UncertaintyBlock,
    _ArtifactBase,
    load_artifact_verified,
    write_artifact_atomic,
    write_json_atomic,
)
from factory.budget import AggregateCapTriggered, BudgetExhausted, ReservationExpired
from factory.ledger import Ledger
from factory.module_contracts import ModuleContract
from factory.paths import config_file
from factory.state_machine.c5 import (
    C5CadenceResult,
    DomainShift,
    StrategyArchiveSummary,
    parse_c5_cadence,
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
from factory.state_machine.domain import update_domain_scope
from factory.state_machine.errors import (
    ArtifactNotFound,
    GateError,
    GateRouteUndefined,
    GateTimeoutError,
    ImplementingModuleMissing,
    RouteCycleDetected,
)
from factory.state_machine.events import NAMESPACE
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


@dataclass(frozen=True, slots=True)
class _DedupDecision:
    """Outcome of the G0 dedup pre-check (spec §5.6), computed from the real Ledger.

    Exposes the two predicates the spec's run loop reads. ``prior_entry_exists`` is
    true when at least one prior EvidenceLedgerEntry shares the gap's hypothesis
    fingerprint; ``any_currently_satisfied`` is true when at least one relitigation
    trigger on those priors evaluated to satisfied.
    """

    prior_entry_exists: bool
    any_currently_satisfied: bool


# --------------------------------------------------------------------------
# Route table + per-gate config loaders (spec §4.1 / §4.2)
# --------------------------------------------------------------------------

# Loaded route table: gate -> outcome -> successor (Gate or TerminalState).
RouteTable = dict[Gate, dict[GateOutcome, Gate | TerminalState]]

_TERMINAL_VALUES: frozenset[str] = frozenset(state.value for state in TerminalState)
_GATE_VALUES: frozenset[str] = frozenset(gate.value for gate in Gate if gate is not Gate.TERMINATE)

# Gates the orchestrator actually walks (every Gate except the TERMINATE sentinel).
_ORCHESTRATED_GATES: tuple[Gate, ...] = tuple(gate for gate in Gate if gate is not Gate.TERMINATE)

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

        Dispatcher resolution (the seam contract):
            dispatchers given      -> use them verbatim.
            else mock_mode         -> build mock dispatchers from mock_outcomes.yaml.
            else (live, none)      -> no dispatchers; any live gate dispatch raises
                                      ImplementingModuleMissing. replay() and
                                      handle_control_event still work (no dispatch).
        """
        logger.info(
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

        self._registry: EventRegistry = EventRegistry.build()
        self._emitter: TelemetryEmitter | None = None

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
        logger.info("run_cycle(cycle_id=%s, gap=%s)", self._cycle_id, gap.provenance_hash)
        self._prepare_run_dir()
        self._persist_artifact(gap)

        inputs: dict[str, ArtifactHash] = {gap.artifact_type: gap.provenance_hash}
        metadata: dict[str, GateMetadataValue] = {}
        current: Gate | TerminalState = Gate.G0_DOMAIN
        terminal: TerminalState | None = None

        while isinstance(current, Gate):
            # G0 dedup integration: consult the Ledger BEFORE running the gate body.
            if current is Gate.G0_DOMAIN:
                decision = self._consult_dedup_triggers(gap)
                if decision.any_currently_satisfied:
                    # Re-litigation is allowed; run the gate body but mark the cycle
                    # so the dedup-skip path is bypassed downstream.
                    metadata["skip_dedup"] = True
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
            except ArtifactNotFound as exc:
                # Upstream gate failed to persist a required input -> inconclusive.
                logger.info("missing artifact at %s: %s", current.value, exc)
                terminal = TerminalState.INCONCLUSIVE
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
        logger.info("run_gate(gate=%s)", gate.value)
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
        logger.info("replay(cycle_id=%s)", self._cycle_id)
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

    # ------------- dedup pre-check (spec §5.6 / design RISK-1) -------------

    def _consult_dedup_triggers(self, gap: GapCandidate) -> _DedupDecision:
        """Compute the spec §5.6 dedup predicates from the real Ledger API.

        ``prior_entry_exists`` <- Ledger.get_by_id(fingerprint) is non-empty.
        ``any_currently_satisfied`` <- any relitigation trigger on those prior
        entries evaluates to satisfied (Ledger.evaluate_triggers, keyed by the
        priors' hashes). The fingerprint is gap_hypothesis_fingerprint(gap) — the
        SSOT mapping G1 must reuse so a prior cycle is actually found.
        """
        hypothesis_id = gap_hypothesis_fingerprint(gap)
        priors = self._ledger.get_by_id(hypothesis_id)
        if not priors:
            return _DedupDecision(prior_entry_exists=False, any_currently_satisfied=False)
        reports = self._ledger.evaluate_triggers(
            tuple(entry.provenance_hash for entry in priors)
        )
        any_satisfied = any(report.new_state for report in reports)
        return _DedupDecision(prior_entry_exists=True, any_currently_satisfied=any_satisfied)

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

        Maps the terminal state to its EvidenceResult (spec §5.4), builds a minimal
        but valid ProvenanceBlock + UncertaintyBlock for EVERY terminal (RISK-9 —
        even a discarded/dedup-skip entry needs both blocks), collects every
        CouncilVerdict hash persisted this cycle, links a RunReport if one was
        produced, derives relitigation triggers from the terminal state, then writes
        the entry as an artifact and inserts it into the Ledger. Stamps the manifest
        terminal fields as a side effect so the on-disk MANIFEST is complete.
        """
        result = terminal_to_evidence_result(terminal)
        hypothesis_id = gap_hypothesis_fingerprint(gap)

        provenance = ProvenanceBlock(
            code_hash="0" * 64,
            env_hash="0" * 64,
            input_hash=gap.provenance_hash,
            seed=None,
            simulator_id=None,
            simulator_version=None,
            container_sha=None,
        )
        # Degenerate-but-valid uncertainty for non-numeric terminals (RISK-9): a
        # zero-width interval over a single point, no seeds. Numeric terminals would
        # carry the validated block from the ValidationResult; that enrichment is a
        # later concern — every terminal must still produce a valid entry here.
        uncertainty = UncertaintyBlock(
            metric_name="terminal",
            point_estimate=0.0,
            ci_lower=0.0,
            ci_upper=0.0,
            ci_method="t_interval",
            n_seeds=0,
        )
        entry = EvidenceLedgerEntry(
            artifact_type="EvidenceLedgerEntry",
            created_at=datetime.now(UTC),
            provenance_hash="0" * 64,
            parent_hashes=(gap.provenance_hash,),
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


@dataclass(frozen=True, slots=True)
class C5Context:
    """The context document handed to the C5 council runner (spec §5.5 step 3).

    Carries the ledger high-surprise audit rows, the parsed strategy-archive cadence
    result (empty/no_consensus when the archive is unavailable, spec §6), and the
    current scope the council deliberates over.
    """

    high_surprise: tuple[object, ...]
    cadence_result: C5CadenceResult
    domain_scope: DomainScope


class C5CouncilRunner(Protocol):
    """Injected C5 deliberation call: context -> CouncilVerdict.

    Mirrors the StateMachine dispatch seam so C5 is testable without live LLM
    calls; the operator wires a runner that builds the context document and calls
    ``Council.deliberate(C5, ...)``. The return is a CouncilVerdict-like object with
    ``chairman_decision`` and ``session_id`` attributes.
    """

    def __call__(self, context: C5Context) -> object: ...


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
        strategy_summaries: tuple[StrategyArchiveSummary, ...] = (),
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Wire the scheduler.

        Args:
            cadence: Minimum wall time between runs (spec §3 default: weekly).
            ledger: Evidence Ledger for the audit queries (top_high_surprise...).
            domain_scope: The scope this scheduler mutates on approve/qualified.
            council_runner: Optional injected C5 council call. Absent -> tick is a
                no-op that still honors cadence (the live runner is wired by the
                operator, mirroring the StateMachine dispatch seam).
            strategy_summaries: Optional read-only StrategyArchive summaries
                (spec §5.5 step 2); empty when the archive is unavailable.
            clock: Optional zero-arg callable returning the current datetime
                (defaults to ``datetime.now(UTC)``); injected for deterministic
                cadence tests.
        """
        logger.info("C5Scheduler.__init__(cadence=%s)", cadence)
        self._cadence = cadence
        self._ledger = ledger
        self._domain_scope = domain_scope
        self._council_runner = council_runner
        self._strategy_summaries = strategy_summaries
        self._clock = clock if clock is not None else _utc_now
        self._last_run_at: datetime | None = None

    @property
    def domain_scope(self) -> DomainScope:
        """The current (possibly mutated) domain scope."""
        return self._domain_scope

    def tick(self) -> object | None:
        """Run C5 if the cadence has elapsed; else no-op (returns None).

        On a due tick: build the C5 context (ledger high-surprise audit + parsed
        strategy summaries), call the injected council runner, and apply the
        chairman decision. ``no_consensus`` emits the
        ``factory.state_machine.c5_no_consensus`` telemetry event and makes no scope
        change (spec §5.5). Returns the CouncilVerdict on a due tick with a runner,
        else None.
        """
        now = self._clock()
        if not self._cadence_elapsed(now):
            return None
        self._last_run_at = now

        cadence_result = parse_c5_cadence(self._strategy_summaries)
        if self._council_runner is None:
            logger.info("C5Scheduler.tick: cadence elapsed but no council_runner; no-op")
            return None

        context = C5Context(
            high_surprise=tuple(self._ledger.top_high_surprise_with_dependents(10)),
            cadence_result=cadence_result,
            domain_scope=self._domain_scope,
        )
        verdict = self._council_runner(context)
        self._apply_decision(verdict, cadence_result)
        return verdict

    def _apply_decision(self, verdict: object, cadence_result: C5CadenceResult) -> None:
        """Apply a chairman decision to the DomainScope (spec §5.5 step 5)."""
        decision = getattr(verdict, "chairman_decision", "no_consensus")
        if decision in {"approve", "qualified"}:
            self._domain_scope = _apply_domain_shifts(
                self._domain_scope, cadence_result.allowed_domain_shifts
            )
        elif decision == "no_consensus":
            self._emit_no_consensus(str(getattr(verdict, "session_id", "")))
        # reject -> record only; no scope change. The verdict is persisted by the
        # operator/caller, not by this skeleton.

    def _emit_no_consensus(self, session_id: str) -> None:
        """Emit the c5_no_consensus telemetry event (spec §5.5 no_consensus branch)."""
        registry = EventRegistry.build()
        emitter = TelemetryEmitter(
            Path("runs") / "_c5", registry, mock_mode=False, cycle_id="c5"
        )
        emitter.emit(f"{NAMESPACE}.c5_no_consensus", {"session_id": session_id})

    def _cadence_elapsed(self, now: datetime) -> bool:
        """True if at least ``cadence`` has passed since the last run (or first run)."""
        if self._last_run_at is None:
            return True
        return (now - self._last_run_at) >= self._cadence


def _apply_domain_shifts(scope: DomainScope, shifts: tuple[DomainShift, ...]) -> DomainScope:
    """Fold approved DomainShift directives into a DomainScope (reuses domain.py).

    Keeps the C5 scope-mutation path DRY with the existing additive helper rather
    than re-deriving it.
    """
    if not shifts:
        return scope
    return update_domain_scope(scope, {"add_domains": tuple(shift.domain for shift in shifts)})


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
    "C5Scheduler",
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
    "RouteCycleDetected",
    "RouteTable",
    "StateMachine",
    "TerminalState",
    "build_mock_dispatchers",
    "describe_contract",
    "gap_hypothesis_fingerprint",
    "load_gate_config",
    "load_routes",
    "terminal_to_evidence_result",
    "validate_routes",
    # legacy/kept surface (concurrency + helpers) — imported by operator + tests
    "C5CadenceResult",
    "CheckpointSnapshot",
    "CycleTaskInput",
    "CycleTaskResult",
    "DomainShift",
    "GateName",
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
