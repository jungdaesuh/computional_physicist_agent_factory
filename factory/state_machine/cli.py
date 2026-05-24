# cli.py — Command-line surface for the spec-003 gate state machine.
#
# Eight subcommands (spec 003 ENTRY POINTS), each a thin driver over the PUBLIC
# state-machine API (factory.state_machine.api) — never over a private orchestrator
# internal:
#
#   run-cycle        run one cycle end-to-end (DEFAULT = mock mode; --live is opt-in)
#   replay           re-emit a persisted cycle's gate sequence (no external calls)
#   inspect          print a persisted cycle's MANIFEST (gate sequence + terminal)
#   step             run a cycle gate-by-gate, pausing after a named gate
#   submit-gaps      print the fingerprint(s) a gap candidate would dedup-key on
#   run-gate         execute a single gate over explicit input hashes (step/replay aid)
#   validate-routes  load gate_routes.yaml and run the DAG validator (OK / non-zero)
#   force-terminate  force a cycle to a clean terminal (inconclusive | intractable)
#
# SAFETY (spec _CONTEXT + prompt): the CLI NEVER triggers live LLM / OpenAlex spend
# without an explicit `--live` flag. `run-cycle` defaults to mock mode; `--live` is
# the ONLY path that builds the live dispatchers. The live dispatchers are built via
# factory.state_machine.gates.build_live_dispatchers — this module does NOT import
# factory.operator (that would invert the import-linter layer contract: the
# state-machine CLI sits BELOW the operator). Every collaborator the live path wires
# (council/selector/catalog/ledger/budget/artifacts) is below or beside state_machine
# in the layer graph, so importing them here is legal.
#
# Errors are loud and typed: a bad route table surfaces RouteCycleDetected and exits
# non-zero; a missing cycle directory or a malformed argument raises SystemExit with a
# clear message. Output is text by default, JSON with --format json (matching the
# operator CLI), so the subcommands compose in scripts.

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

from factory.artifacts import (
    ArtifactHash,
    Budget,
    CycleId,
    DomainScope,
    EvidenceLedgerEntry,
    GapCandidate,
    GapType,
    HypothesisId,
    ProvenanceBlock,
    UncertaintyBlock,
    _ArtifactBase,
    write_artifact_atomic,
    write_json_atomic,
)
from factory.ledger import Ledger
from factory.paths import config_file
from factory.state_machine.api import (
    Gate,
    GateDispatcher,
    GateError,
    GateMetadataValue,
    GateResult,
    RouteCycleDetected,
    StateMachine,
    TerminalState,
    gap_hypothesis_fingerprint,
    load_routes,
    terminal_to_evidence_result,
    validate_routes,
)
from factory.state_machine.events import NAMESPACE

logger = logging.getLogger("factory.state_machine.cli")

# Repo root: factory/state_machine/cli.py -> parents[2]. The runs/ workspace and
# config/ live under it, so the CLI resolves them regardless of the process CWD —
# matching the loaders in api.py (_PROJECT_ROOT).
_PROJECT_ROOT: Path = Path(__file__).resolve().parents[2]
_RUNS_ROOT: Path = _PROJECT_ROOT / "runs"

_ZERO_HASH: str = "0" * 64

# The packaged sample gap fixture (spec ENTRY POINTS: `run-cycle --gap-fixture
# sample --mock-mode`). Its identity fields match fixtures/cycles/sample_cycle.json so
# the documented example reproduces that trace's hypothesis fingerprint.
_GAP_FIXTURES: dict[str, _GapFixtureSpec] = {}

# Terminals force-terminate is allowed to write. A forced terminal is an operator
# override of a STUCK cycle, never a scientific verdict: only `intractable` and
# `inconclusive` are legal (a `passed`/`falsified` requires the portfolio to have run
# — see docs/runbooks/state-machine-debugging.md §2.10).
_FORCE_TERMINAL_CHOICES: dict[str, TerminalState] = {
    "terminate_inconclusive": TerminalState.INCONCLUSIVE,
    "terminate_intractable": TerminalState.INTRACTABLE,
}


# --------------------------------------------------------------------------
# Seed-gap construction (mock/live run-cycle + submit-gaps)
# --------------------------------------------------------------------------


class _GapFixtureSpec:
    """The identity-bearing fields of a named seed-gap fixture (frozen by value)."""

    __slots__ = ("gap_type", "rationale", "source_papers", "confidence", "seed_query")

    def __init__(
        self,
        *,
        gap_type: GapType,
        rationale: str,
        source_papers: tuple[str, ...],
        confidence: float,
        seed_query: str,
    ) -> None:
        self.gap_type = gap_type
        self.rationale = rationale
        self.source_papers = source_papers
        self.confidence = confidence
        self.seed_query = seed_query


_GAP_FIXTURES["sample"] = _GapFixtureSpec(
    # Mirrors fixtures/cycles/sample_cycle.json (its hypothesis_fingerprint is stable).
    gap_type=GapType.STRUCTURAL_HOLE,
    rationale="A mock structural hole between two well-studied regimes.",
    source_papers=("W-MOCK-1", "W-MOCK-2"),
    confidence=0.8,
    seed_query="mock stellarator transport",
)


def _finalize[T: _ArtifactBase](artifact: T) -> T:
    """Stamp an artifact's content hash into provenance_hash (the build pattern)."""
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _seed_gap(*, fixture: str | None, seed_query: str | None) -> GapCandidate:
    """Build the cycle's seed GapCandidate from a named fixture or a raw seed query.

    Exactly one source is used: a ``--gap-fixture`` name (the documented mock example)
    or a free-text ``--seed-query``. A raw query is wrapped in a neutral, low-confidence
    structural-hole gap — the cycle SEED, not a finding (G0's literature body mines the
    real candidates in a live run; the mock dispatcher ignores the gap body).
    """
    if fixture is not None:
        spec = _GAP_FIXTURES.get(fixture)
        if spec is None:
            raise SystemExit(
                f"unknown --gap-fixture {fixture!r}; available: {sorted(_GAP_FIXTURES)}"
            )
        return _finalize(
            GapCandidate(
                artifact_type="GapCandidate",
                created_at=datetime.now(UTC),
                provenance_hash=_ZERO_HASH,
                parent_hashes=(),
                gap_type=spec.gap_type,
                rationale=spec.rationale,
                source_papers=spec.source_papers,
                confidence=spec.confidence,
                seed_query=spec.seed_query,
            )
        )
    query = (seed_query or "").strip()
    if not query:
        raise SystemExit("run-cycle requires --gap-fixture <name> or --seed-query <text>")
    return _finalize(
        GapCandidate(
            artifact_type="GapCandidate",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO_HASH,
            parent_hashes=(),
            gap_type=GapType.STRUCTURAL_HOLE,
            rationale=f"Operator-seeded discovery for: {query}",
            source_papers=(),
            confidence=0.1,
            seed_query=query,
        )
    )


def _default_domain_scope() -> DomainScope:
    """A minimal DomainScope for a CLI-driven cycle (the selector gates read it)."""
    return _finalize(
        DomainScope(
            artifact_type="DomainScope",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO_HASH,
            parent_hashes=(),
            allowed_domains=("plasma_physics", "stellarator_optimization"),
            allowed_simulator_ids=(),
            expansion_criteria=(),
        )
    )


def _default_budget(hypothesis_id: HypothesisId, *, dollar_cap: float) -> Budget:
    """A per-cycle Budget envelope keyed by the gap's hypothesis fingerprint."""
    return _finalize(
        Budget(
            artifact_type="Budget",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO_HASH,
            parent_hashes=(),
            hypothesis_id=hypothesis_id,
            dollar_cap=dollar_cap,
            wall_clock_cap_seconds=86400.0,
            token_cap=2_000_000,
            iteration_cap=50,
        )
    )


# --------------------------------------------------------------------------
# Output projection (text | json)
# --------------------------------------------------------------------------


def _entry_payload(cycle_id: CycleId, entry: EvidenceLedgerEntry) -> dict[str, object]:
    """Project a terminal EvidenceLedgerEntry to the CLI's cycle_complete record."""
    return {
        "event": "cycle_complete",
        "cycle_id": str(cycle_id),
        "hypothesis_id": str(entry.hypothesis_id),
        "terminal_state": entry.terminal_state,
        "result": entry.result.value,
        "entry_hash": entry.provenance_hash,
    }


def _print_entry(cycle_id: CycleId, entry: EvidenceLedgerEntry, *, output_format: str) -> None:
    """Print one cycle's terminal EvidenceLedgerEntry in the requested format."""
    if output_format == "json":
        print(json.dumps(_entry_payload(cycle_id, entry)))
        return
    print(
        f"{cycle_id}: {entry.terminal_state} "
        f"(result={entry.result.value}, hypothesis={entry.hypothesis_id}, "
        f"entry={entry.provenance_hash[:12]})"
    )


def _gate_result_payload(result: GateResult) -> dict[str, object]:
    """Project a GateResult to a JSON-friendly record (gate sequence printers)."""
    return {
        "gate": result.gate.value,
        "outcome": result.outcome.value,
        "output_artifact_hash": result.output_artifact_hash,
        "next_step": result.next_step.value,
        "duration_s": result.duration_s,
        "cost_usd": result.cost_usd,
        "notes": result.notes,
    }


def _print_gate_results(
    cycle_id: CycleId, results: Sequence[GateResult], *, header: str, output_format: str
) -> None:
    """Print an ordered gate sequence (replay / step) in the requested format."""
    if output_format == "json":
        print(
            json.dumps(
                {
                    "event": header,
                    "cycle_id": str(cycle_id),
                    "gate_sequence": [_gate_result_payload(r) for r in results],
                }
            )
        )
        return
    print(f"{header} {cycle_id} ({len(results)} gates):")
    for result in results:
        out = result.output_artifact_hash[:12] if result.output_artifact_hash else "-"
        print(
            f"  {result.gate.value:<5} -> {result.outcome.value:<14} "
            f"next={result.next_step.value:<32} emits={out}"
        )


# --------------------------------------------------------------------------
# Live dispatcher wiring (the --live opt-in path; never imports operator)
# --------------------------------------------------------------------------


def _build_live_dispatchers_for_cli(*, cost_cap_usd: float) -> Mapping[Gate, GateDispatcher]:
    """Assemble the LIVE per-gate dispatchers for a CLI ``run-cycle --live``.

    Builds the cross-cycle collaborators (a Council factory over the configured
    lineup, a Selector over the real Catalog, a shared BudgetTracker, a per-session
    cost cap) and hands them to ``factory.state_machine.gates.build_live_dispatchers``.
    Imports live here (static, NOT dynamic): the council/selector/catalog/budget
    weight is only paid on the explicit ``--live`` path — a mock or validate-routes
    invocation never imports them, and the module never imports factory.operator.

    The genver client is left None / mock disabled exactly as the operator wires it,
    so genver builds its own real DecisionClient at G2.5; budget CAP breaches inside
    any dispatcher propagate UNCAUGHT and the StateMachine routes them to
    terminate_intractable.
    """
    from factory.budget import BudgetTracker
    from factory.catalog.api import Catalog
    from factory.council.cli import load_lineup
    from factory.council.deliberation import Council
    from factory.selector.api import Selector
    from factory.state_machine.gates import LiveGateDeps, build_live_dispatchers

    lineup_path = config_file("council", "lineup.yaml")
    lineup = load_lineup(lineup_path)
    catalog_root = _RUNS_ROOT / "catalog"

    def council_factory(session_dir: Path) -> Council:
        return Council(lineup=lineup, session_dir=session_dir, mock_mode=False)

    def selector_factory() -> Selector:
        catalog = Catalog(
            registry_path=catalog_root / "registry.sqlite",
            manifest_root=catalog_root / "manifests",
            license_db_path=_PROJECT_ROOT / "factory" / "catalog" / "data",
            mock_mode=False,
        )
        return Selector(catalog=catalog)

    deps = LiveGateDeps(
        council_factory=council_factory,
        selector_factory=selector_factory,
        budget_tracker=BudgetTracker(),
        cost_cap_usd=cost_cap_usd,
        genver_client=None,
        genver_mock_mode=False,
    )
    return build_live_dispatchers(deps)


# --------------------------------------------------------------------------
# Subcommand handlers
# --------------------------------------------------------------------------


def _run_run_cycle(args: argparse.Namespace) -> None:
    """run-cycle: run one cycle (mock by default; --live builds live dispatchers).

    Mock mode (the default + primary path, and the spec's documented example
    `run-cycle --gap-fixture sample --mock-mode`) constructs
    ``StateMachine(..., mock_mode=True)`` and walks G0→terminal with NO external call.
    ``--live`` is the ONLY path that builds live dispatchers (and so can spend real
    LLM/OpenAlex budget) — it is required explicitly so the CLI never silently spends.
    Either way the terminal EvidenceLedgerEntry is printed.
    """
    if args.live and args.mock_mode:
        raise SystemExit("run-cycle: --live and --mock-mode are mutually exclusive")
    live = bool(args.live)

    gap = _seed_gap(fixture=args.gap_fixture, seed_query=args.seed_query)
    hypothesis_id = gap_hypothesis_fingerprint(gap)
    cycle_id = CycleId(args.cycle_id) if args.cycle_id else _new_cycle_id("cli-cycle")
    run_dir = _RUNS_ROOT / str(cycle_id)
    domain_scope = _default_domain_scope()
    budget = _default_budget(hypothesis_id, dollar_cap=args.dollar_cap)

    if live:
        logger.info("run-cycle LIVE (cycle_id=%s) — building live dispatchers", cycle_id)
        ledger = Ledger(
            db_path=_RUNS_ROOT / "ledger.db", cycle_id=cycle_id, artifact_root=_RUNS_ROOT
        )
        dispatchers = _build_live_dispatchers_for_cli(cost_cap_usd=args.cost_cap_usd)
        machine = StateMachine(
            cycle_id,
            domain_scope,
            budget,
            run_dir,
            ledger,
            dispatchers=dispatchers,
        )
    else:
        logger.info("run-cycle MOCK (cycle_id=%s)", cycle_id)
        ledger = Ledger(cycle_id=cycle_id, mock_mode=True)
        machine = StateMachine(
            cycle_id, domain_scope, budget, run_dir, ledger, mock_mode=True
        )

    entry = machine.run_cycle(gap)
    _print_entry(cycle_id, entry, output_format=args.output_format)


def _run_replay(args: argparse.Namespace) -> None:
    """replay: re-emit a persisted cycle's gate sequence with no external calls.

    Loads a replay-only StateMachine handle (no dispatchers, not mock — replay does
    no dispatch) over the persisted cycle directory and prints the reconstructed gate
    sequence. ``StateMachine.replay`` reads MANIFEST.json and load-verifies each
    modelled artifact (a tampered artifact raises loudly).
    """
    cycle_id = CycleId(args.cycle_id)
    run_dir = _require_cycle_dir(cycle_id)
    machine = _replay_handle(cycle_id, run_dir)
    results = machine.replay()
    _print_gate_results(cycle_id, results, header="replay", output_format=args.output_format)


def _run_inspect(args: argparse.Namespace) -> None:
    """inspect: print a persisted cycle's MANIFEST — gate sequence + terminal state.

    A pure read of runs/<cycle-id>/MANIFEST.json (the orchestrator-owned index, spec
    §4.3). Shows the recorded gate sequence, the terminal state, the closed
    EvidenceResult, and the terminal ledger-entry hash. Read-only; never dispatches.
    """
    cycle_id = CycleId(args.cycle_id)
    run_dir = _require_cycle_dir(cycle_id)
    manifest_path = run_dir / "MANIFEST.json"
    if not manifest_path.exists():
        raise SystemExit(
            f"no MANIFEST.json under {run_dir} — the cycle never ran a full run-cycle "
            f"(a stepped cycle persists artifacts + cycle.jsonl but not the manifest)"
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise SystemExit(f"{manifest_path} is not a JSON object")
    _print_manifest(cycle_id, manifest, output_format=args.output_format)


def _run_step(args: argparse.Namespace) -> None:
    """step: run a cycle gate-by-gate, pausing AFTER the named gate.

    Drives the PUBLIC ``run_gate`` primitive in the spec §5.1 order (threading each
    gate's output hash + cross-gate metadata into the next gate exactly as the run
    loop does), stopping once the ``--pause-after`` gate has run or the route reaches a
    terminal. Each gate's dispatcher persists its output artifact and ``run_gate``
    emits gate_enter/gate_exit into cycle.jsonl, so the cycle directory is left in a
    coherent, inspectable state. Mock by default; ``--live`` is the explicit opt-in.

    NOTE: step is a debugging aid — MANIFEST.json is finalized only by a full
    ``run-cycle`` (the orchestrator owns it, SSOT). Use ``inspect`` after a full run;
    use ``replay`` to re-walk a completed cycle.
    """
    if args.live and args.mock_mode:
        raise SystemExit("step: --live and --mock-mode are mutually exclusive")
    pause_after = _parse_gate(args.pause_after)
    live = bool(args.live)

    gap = _seed_gap(fixture=args.gap_fixture, seed_query=args.seed_query)
    hypothesis_id = gap_hypothesis_fingerprint(gap)
    cycle_id = CycleId(args.cycle_id) if args.cycle_id else _new_cycle_id("cli-step")
    run_dir = _RUNS_ROOT / str(cycle_id)
    domain_scope = _default_domain_scope()
    budget = _default_budget(hypothesis_id, dollar_cap=args.dollar_cap)

    if live:
        ledger = Ledger(
            db_path=_RUNS_ROOT / "ledger.db", cycle_id=cycle_id, artifact_root=_RUNS_ROOT
        )
        dispatchers = _build_live_dispatchers_for_cli(cost_cap_usd=args.cost_cap_usd)
        machine = StateMachine(
            cycle_id,
            domain_scope,
            budget,
            run_dir,
            ledger,
            dispatchers=dispatchers,
        )
    else:
        ledger = Ledger(cycle_id=cycle_id, mock_mode=True)
        machine = StateMachine(
            cycle_id, domain_scope, budget, run_dir, ledger, mock_mode=True
        )

    # The seed gap must be on disk before G0 so the gate body can load it (run_cycle
    # persists it; step drives run_gate directly, so persist it here first).
    (run_dir / "artifacts").mkdir(parents=True, exist_ok=True)
    write_artifact_atomic(run_dir / "artifacts", gap)

    results = _walk_until(machine, gap, pause_after=pause_after)
    _print_gate_results(cycle_id, results, header="step", output_format=args.output_format)


def _run_submit_gaps(args: argparse.Namespace) -> None:
    """submit-gaps: print the dedup hypothesis fingerprint(s) for gap candidate(s).

    A gap candidate's identity for dedup is ``gap_hypothesis_fingerprint`` (the SSOT
    G0/G1 key, spec §5.6) — the same id a prior cycle's ledger entry is keyed by. This
    submits one or more candidates (a ``--gap-fixture`` name and/or repeated
    ``--seed-query`` values) and prints each one's fingerprint, so an operator can
    check (via ``factory.ledger evaluate-triggers --hypothesis-id <id>``) whether a
    candidate is a duplicate before spending a cycle on it.
    """
    queries: list[str] = list(args.seed_query or [])
    if args.gap_fixture is None and not queries:
        raise SystemExit("submit-gaps requires --gap-fixture <name> and/or --seed-query <text>")

    submitted: list[dict[str, str]] = []
    if args.gap_fixture is not None:
        gap = _seed_gap(fixture=args.gap_fixture, seed_query=None)
        submitted.append(_submitted_gap_record(gap, source=f"fixture:{args.gap_fixture}"))
    for query in queries:
        gap = _seed_gap(fixture=None, seed_query=query)
        submitted.append(_submitted_gap_record(gap, source=f"seed:{query}"))

    if args.output_format == "json":
        print(json.dumps({"event": "submitted_gaps", "gaps": submitted}))
        return
    print(f"submitted {len(submitted)} gap candidate(s):")
    for record in submitted:
        print(f"  {record['hypothesis_id']}  ({record['source']})")


def _run_run_gate(args: argparse.Namespace) -> None:
    """run-gate: execute ONE gate over explicit input artifact hashes.

    The single-gate primitive the runbook uses to resume/retry a stepped cycle: it
    loads a StateMachine over the persisted cycle directory and calls the public
    ``run_gate`` with the ``--inputs TYPE=HASH`` map. The gate's dispatcher persists
    its output artifact and ``run_gate`` resolves the successor from gate_routes.yaml,
    so the printed result names the route the orchestrator would take next. Mock by
    default; ``--live`` is the explicit opt-in.
    """
    if args.live and args.mock_mode:
        raise SystemExit("run-gate: --live and --mock-mode are mutually exclusive")
    gate = _parse_gate(args.gate)
    inputs = _parse_inputs(args.inputs)
    metadata = _parse_metadata(args.metadata)
    live = bool(args.live)

    cycle_id = CycleId(args.cycle_id)
    run_dir = _require_cycle_dir(cycle_id)
    domain_scope = _default_domain_scope()
    budget = _default_budget(HypothesisId("hyp-run-gate"), dollar_cap=args.dollar_cap)

    if live:
        ledger = Ledger(
            db_path=_RUNS_ROOT / "ledger.db", cycle_id=cycle_id, artifact_root=_RUNS_ROOT
        )
        dispatchers = _build_live_dispatchers_for_cli(cost_cap_usd=args.cost_cap_usd)
        machine = StateMachine(
            cycle_id,
            domain_scope,
            budget,
            run_dir,
            ledger,
            dispatchers=dispatchers,
        )
    else:
        ledger = Ledger(cycle_id=cycle_id, mock_mode=True)
        machine = StateMachine(
            cycle_id, domain_scope, budget, run_dir, ledger, mock_mode=True
        )

    result = machine.run_gate(gate, inputs, metadata)
    _print_gate_results(cycle_id, (result,), header="run-gate", output_format=args.output_format)


def _run_validate_routes(args: argparse.Namespace) -> None:
    """validate-routes: load gate_routes.yaml and run the DAG validator.

    Loads ``config/state_machine/gate_routes.yaml`` (``load_routes`` already runs the
    DAG validator) and re-runs ``validate_routes`` for an explicit check. On success
    prints an OK summary (gate/route/terminal counts) and exits 0; a cycle in the
    table raises ``RouteCycleDetected`` (the offending cycle is in the message), which
    is surfaced and the CLI exits non-zero. The single command the runbook + spec name
    for "is the control flow a valid DAG?".
    """
    routes_path = Path(args.routes) if args.routes else None
    try:
        table = load_routes(routes_path)
        validate_routes(table)
    except RouteCycleDetected as exc:
        # A bad table is a CONFIGURATION error: surface the offending cycle loudly and
        # exit non-zero so a CI gate / startup check fails (spec §5.3, §6).
        if args.output_format == "json":
            print(json.dumps({"event": "validate_routes", "ok": False, "error": str(exc)}))
        else:
            print(f"INVALID: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    gate_count = len(table)
    route_count = sum(len(outcomes) for outcomes in table.values())
    terminal_targets = {
        t.value
        for outcomes in table.values()
        for t in outcomes.values()
        if isinstance(t, TerminalState)
    }
    if args.output_format == "json":
        print(
            json.dumps(
                {
                    "event": "validate_routes",
                    "ok": True,
                    "gates": gate_count,
                    "routes": route_count,
                    "terminals": len(terminal_targets),
                    "cycles": 0,
                }
            )
        )
        return
    print(
        f"OK · {gate_count} gates · {route_count} routes · "
        f"{len(terminal_targets)} terminal targets · 0 cycles"
    )


def _run_force_terminate(args: argparse.Namespace) -> None:
    """force-terminate: force a stuck cycle to a clean terminal (operator override).

    Writes a terminal EvidenceLedgerEntry for a cycle the orchestrator cannot finish
    on its own (e.g. a hung gate already abandoned, or a configuration bug fixed
    out-of-band). ONLY ``terminate_inconclusive`` / ``terminate_intractable`` are legal
    — a forced ``passed``/``falsified`` would be a fabricated scientific verdict (see
    the runbook §2.10). Recovers the hypothesis fingerprint from the cycle's persisted
    seed GapCandidate, builds a minimal-but-valid entry (degenerate provenance +
    uncertainty), persists it, inserts it into the ledger, stamps MANIFEST.json, and
    emits a cycle_complete event — so the cycle reads as terminated everywhere.

    Never spends budget or calls any external service; uses only the public artifact
    constructors + the §5.4 terminal→EvidenceResult mapping.
    """
    terminal = _FORCE_TERMINAL_CHOICES.get(args.terminal)
    if terminal is None:
        raise SystemExit(
            f"force-terminate --terminal must be one of {sorted(_FORCE_TERMINAL_CHOICES)} "
            f"(a forced terminal is an operator override, never a scientific verdict)"
        )
    cycle_id = CycleId(args.cycle_id)
    run_dir = _require_cycle_dir(cycle_id)
    artifacts_dir = run_dir / "artifacts"

    hypothesis_id = _recover_hypothesis_id(artifacts_dir)
    result = terminal_to_evidence_result(terminal)

    entry = _finalize(
        EvidenceLedgerEntry(
            artifact_type="EvidenceLedgerEntry",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO_HASH,
            parent_hashes=(),
            hypothesis_id=hypothesis_id,
            result=result,
            terminal_state=terminal.value,
            provenance=ProvenanceBlock(
                code_hash=_ZERO_HASH,
                env_hash=_ZERO_HASH,
                input_hash=ArtifactHash(_ZERO_HASH),
                seed=None,
                simulator_id=None,
                simulator_version=None,
                container_sha=None,
            ),
            uncertainty=UncertaintyBlock(
                metric_name="terminal",
                point_estimate=0.0,
                ci_lower=0.0,
                ci_upper=0.0,
                ci_method="t_interval",
                n_seeds=0,
            ),
            relitigate_if=(),
            council_verdict_hashes=(),
            run_report_hash=None,
        )
    )

    ledger = (
        Ledger(db_path=_RUNS_ROOT / "ledger.db", cycle_id=cycle_id, artifact_root=_RUNS_ROOT)
        if not args.mock_mode
        else Ledger(cycle_id=cycle_id, mock_mode=True)
    )
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    write_artifact_atomic(artifacts_dir, entry)
    ledger.insert_entry(entry)
    _stamp_forced_manifest(run_dir, cycle_id, terminal, result, entry.provenance_hash)
    _emit_forced_terminal(run_dir, cycle_id, terminal, result, entry.provenance_hash, args.reason)

    if args.output_format == "json":
        payload = {**_entry_payload(cycle_id, entry), "forced": True, "reason": args.reason}
        print(json.dumps(payload))
        return
    print(
        f"force-terminate {cycle_id}: {terminal.value} (result={result.value}, "
        f"entry={entry.provenance_hash[:12]}, reason={args.reason!r})"
    )


# --------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------


def _new_cycle_id(prefix: str) -> CycleId:
    """Mint a filesystem-safe, unique cycle id (prefix + UTC timestamp + short uuid)."""
    import uuid

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    return CycleId(f"{prefix}-{stamp}-{uuid.uuid4().hex[:8]}")


def _require_cycle_dir(cycle_id: CycleId) -> Path:
    """Resolve runs/<cycle-id>/ and fail loudly + non-zero if it is absent."""
    run_dir = _RUNS_ROOT / str(cycle_id)
    if not run_dir.is_dir():
        raise SystemExit(
            f"no cycle directory at {run_dir} — check the id "
            f"(ls {_RUNS_ROOT} | sort) or run a cycle first"
        )
    return run_dir


def _replay_handle(cycle_id: CycleId, run_dir: Path) -> StateMachine:
    """A replay-only StateMachine: no dispatchers, not mock — replay does no dispatch.

    A generous default Budget/DomainScope satisfy the constructor; they are unused on
    the replay path (no gate body runs). The in-memory ledger keeps replay read-only
    against the real ledger db.
    """
    return StateMachine(
        cycle_id,
        _default_domain_scope(),
        _default_budget(HypothesisId("hyp-replay"), dollar_cap=0.0),
        run_dir,
        Ledger(cycle_id=cycle_id, mock_mode=True),
    )


def _walk_until(
    machine: StateMachine, gap: GapCandidate, *, pause_after: Gate
) -> list[GateResult]:
    """Drive run_gate from G0 in spec §5.1 order, stopping after ``pause_after``.

    Threads each gate's output-artifact hash and cross-gate metadata into the next
    gate's inputs exactly as the run loop does (the gate's output type is read from the
    persisted artifact's declared ``artifact_type``). Stops when the paused gate has
    run OR a route reaches a TerminalState. Does NOT run the G0 dedup pre-check (that
    is run_cycle's job) — step is for gate-body introspection, not dedup.
    """
    inputs: dict[str, ArtifactHash] = {gap.artifact_type: gap.provenance_hash}
    metadata: dict[str, GateMetadataValue] = {}
    current: Gate | TerminalState = Gate.G0_DOMAIN
    results: list[GateResult] = []

    while isinstance(current, Gate):
        result = machine.run_gate(current, inputs, metadata)
        results.append(result)
        if result.output_artifact_hash is not None:
            output_type = _artifact_type_of(machine.run_dir, result.output_artifact_hash)
            inputs[output_type] = result.output_artifact_hash
        metadata.update(result.metadata)
        if current is pause_after:
            break
        current = result.next_step
    return results


def _artifact_type_of(run_dir: Path, digest: ArtifactHash) -> str:
    """Read a persisted artifact's declared ``artifact_type`` (to thread step inputs).

    The dispatcher wrote ``artifacts/<digest>.json`` (W2-A contract §2.2); its
    ``artifact_type`` field names the type the next gate keys its input on. Loud if the
    file or field is missing — a dispatcher claimed an output it did not persist.
    """
    path = run_dir / "artifacts" / f"{digest}.json"
    if not path.exists():
        raise SystemExit(f"gate claimed output {digest} but no artifact file was written")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or "artifact_type" not in raw:
        raise SystemExit(f"{path} has no artifact_type field")
    return str(raw["artifact_type"])


def _submitted_gap_record(gap: GapCandidate, *, source: str) -> dict[str, str]:
    """Project a submitted gap candidate to its fingerprint record."""
    return {
        "hypothesis_id": str(gap_hypothesis_fingerprint(gap)),
        "gap_hash": gap.provenance_hash,
        "gap_type": gap.gap_type.value,
        "seed_query": gap.seed_query,
        "source": source,
    }


def _recover_hypothesis_id(artifacts_dir: Path) -> HypothesisId:
    """Recover the cycle's hypothesis fingerprint from its persisted seed GapCandidate.

    force-terminate needs a hypothesis id for the ledger entry. The cycle's seed
    GapCandidate is content-addressed under artifacts/; reading it back and applying
    ``gap_hypothesis_fingerprint`` yields the SAME id the cycle keyed dedup on. The
    INDEX.json hash->type map is consulted first (the orchestrator-owned index from a
    full run-cycle); when it is absent (e.g. a stepped cycle) the directory is scanned
    directly for a GapCandidate-typed file. Falls back to a synthetic id only when no
    GapCandidate is on disk (a cycle that died before its seed was persisted), so the
    override always produces a valid entry.
    """
    gap_digest = _find_gap_candidate_digest(artifacts_dir)
    if gap_digest is not None:
        gap = GapCandidate.model_validate_json(
            (artifacts_dir / f"{gap_digest}.json").read_text(encoding="utf-8")
        )
        return gap_hypothesis_fingerprint(gap)
    logger.warning("force-terminate: no GapCandidate on disk; using a synthetic hypothesis id")
    return HypothesisId("hyp-force-terminated")


def _find_gap_candidate_digest(artifacts_dir: Path) -> str | None:
    """Find the seed GapCandidate's hash in a cycle's artifacts/ dir, or None.

    Prefers the orchestrator-owned INDEX.json (a full run-cycle writes it); when that
    is absent (a stepped cycle persists artifact files but not the index) it scans the
    ``<hash>.json`` files for one whose declared ``artifact_type`` is ``GapCandidate``.
    """
    if not artifacts_dir.is_dir():
        return None
    index_path = artifacts_dir / "INDEX.json"
    if index_path.exists():
        index = json.loads(index_path.read_text(encoding="utf-8"))
        if isinstance(index, dict):
            for digest, type_name in index.items():
                if type_name == "GapCandidate":
                    return str(digest)
    for path in sorted(artifacts_dir.glob("*.json")):
        if path.name == "INDEX.json":
            continue
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("artifact_type") == "GapCandidate":
            return path.stem
    return None


def _stamp_forced_manifest(
    run_dir: Path,
    cycle_id: CycleId,
    terminal: TerminalState,
    result: object,
    entry_hash: str,
) -> None:
    """Write/patch MANIFEST.json terminal fields for a forced terminal (spec §4.3).

    Loads any existing manifest (preserving a stepped cycle's gate_sequence) and
    stamps the terminal_state / result / ledger_entry_hash, then writes it atomically
    via the public W2-F JSON writer — so ``inspect`` reads the forced terminal.
    """
    manifest_path = run_dir / "MANIFEST.json"
    manifest: dict[str, object]
    if manifest_path.exists():
        loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest = loaded if isinstance(loaded, dict) else {}
    else:
        manifest = {"cycle_id": str(cycle_id), "gate_sequence": []}
    manifest["terminal_state"] = terminal.value
    manifest["result"] = result.value if isinstance(result, TerminalState) else str(result)
    manifest["ledger_entry_hash"] = entry_hash
    manifest["forced"] = True
    write_json_atomic(manifest_path, manifest)


def _emit_forced_terminal(
    run_dir: Path,
    cycle_id: CycleId,
    terminal: TerminalState,
    result: object,
    entry_hash: str,
    reason: str,
) -> None:
    """Emit a cycle_complete event recording the forced terminal in cycle.jsonl."""
    from factory.telemetry import EventRegistry, TelemetryEmitter

    emitter = TelemetryEmitter(
        run_dir, EventRegistry.build(), mock_mode=False, cycle_id=str(cycle_id)
    )
    emitter.emit(
        f"{NAMESPACE}.cycle_complete",
        {
            "cycle_id": str(cycle_id),
            "terminal_state": terminal.value,
            "result": result.value if hasattr(result, "value") else str(result),
            "entry_hash": entry_hash,
            "forced": True,
            "reason": reason,
        },
    )


def _print_manifest(
    cycle_id: CycleId, manifest: dict[str, object], *, output_format: str
) -> None:
    """Print a loaded MANIFEST.json (gate sequence + terminal) in the chosen format."""
    if output_format == "json":
        print(json.dumps({"event": "inspect", "cycle_id": str(cycle_id), "manifest": manifest}))
        return
    sequence = manifest.get("gate_sequence")
    print(f"inspect {cycle_id}:")
    if isinstance(sequence, list):
        print(f"  gate_sequence ({len(sequence)} gates):")
        for record in sequence:
            if not isinstance(record, dict):
                continue
            out_raw = record.get("output_artifact_hash")
            out = str(out_raw)[:12] if isinstance(out_raw, str) else "-"
            print(
                f"    {str(record.get('gate')):<5} -> "
                f"{str(record.get('outcome')):<14} next={str(record.get('next_step')):<32} "
                f"emits={out}"
            )
    print(f"  terminal_state: {manifest.get('terminal_state', '(not finished)')}")
    print(f"  result:         {manifest.get('result', '(not finished)')}")
    print(f"  ledger_entry:   {manifest.get('ledger_entry_hash', '-')}")
    if manifest.get("forced"):
        print("  forced:         true")


def _parse_gate(raw: str) -> Gate:
    """Parse a gate token (e.g. "G3", "G1.5") into a Gate; loud + non-zero on a bad one."""
    try:
        gate = Gate(raw)
    except ValueError as exc:
        valid = [g.value for g in Gate if g is not Gate.TERMINATE]
        raise SystemExit(f"unknown gate {raw!r}; valid gates: {valid}") from exc
    if gate is Gate.TERMINATE:
        raise SystemExit("the TERMINATE sentinel is not a runnable gate")
    return gate


def _parse_inputs(raw_inputs: Sequence[str] | None) -> dict[str, ArtifactHash]:
    """Parse repeated ``--inputs TYPE=HASH`` tokens into the gate input map.

    Each token is ``ArtifactTypeName=provenance_hash`` (e.g.
    ``ExperimentSpec=<hash>``). The state machine resolves required inputs by artifact
    TYPE NAME, so the key is the type, the value the content hash of the persisted
    artifact. A malformed token raises SystemExit (clear, non-zero).
    """
    inputs: dict[str, ArtifactHash] = {}
    for token in raw_inputs or ():
        type_name, sep, digest = token.partition("=")
        if not sep or not type_name.strip() or not digest.strip():
            raise SystemExit(f"--inputs expects TYPE=HASH, got {token!r}")
        inputs[type_name.strip()] = ArtifactHash(digest.strip())
    return inputs


def _parse_metadata(raw_metadata: Sequence[str] | None) -> dict[str, GateMetadataValue]:
    """Parse repeated ``--metadata KEY=VALUE`` tokens into the cross-gate flag map.

    Values are coerced to the GateMetadataValue scalar union: ``true``/``false`` ->
    bool, an int/float literal -> number, else the raw string (so
    ``--metadata qualified_track=true`` or ``--metadata skip_surrogate=true`` reproduce
    the flags G2.5/G4 read).
    """
    metadata: dict[str, GateMetadataValue] = {}
    for token in raw_metadata or ():
        key, sep, value = token.partition("=")
        if not sep or not key.strip():
            raise SystemExit(f"--metadata expects KEY=VALUE, got {token!r}")
        metadata[key.strip()] = _coerce_scalar(value.strip())
    return metadata


def _coerce_scalar(value: str) -> GateMetadataValue:
    """Coerce a CLI metadata string to bool / int / float / str (in that order)."""
    lowered = value.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        return value


# --------------------------------------------------------------------------
# Argument parser + entry point
# --------------------------------------------------------------------------


def _add_seed_args(parser: argparse.ArgumentParser) -> None:
    """Add the shared seed-gap selectors to a run-style subparser."""
    parser.add_argument(
        "--gap-fixture",
        default=None,
        help="Named packaged seed gap (e.g. 'sample'); the documented mock example",
    )
    parser.add_argument(
        "--seed-query",
        default=None,
        help="Free-text discovery seed wrapped into a neutral seed GapCandidate",
    )


def _add_mode_args(parser: argparse.ArgumentParser) -> None:
    """Add the mock/live mode selectors + cost knobs to a run-style subparser.

    ``--mock-mode`` is the default behavior (it is accepted explicitly for the
    documented example and for symmetry); ``--live`` is the REQUIRED opt-in that lets
    the command build live dispatchers and spend real budget.
    """
    parser.add_argument(
        "--mock-mode",
        action="store_true",
        help="Run with scripted mock dispatchers (the default; no network/LLM)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="OPT-IN: build live dispatchers (real LLM/OpenAlex spend). Off by default.",
    )
    parser.add_argument(
        "--cycle-id",
        default=None,
        help="Explicit cycle id (default: a unique timestamp+uuid id)",
    )
    parser.add_argument("--dollar-cap", type=float, default=100.0, help="Per-cycle dollar cap")
    parser.add_argument(
        "--cost-cap-usd",
        type=float,
        default=25.0,
        help="Per-council-deliberation soft cost cap (live only)",
    )


def _add_format_arg(parser: argparse.ArgumentParser) -> None:
    """Add the shared --format selector (text default; json for scripting)."""
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        dest="output_format",
        help="Output format (default: text)",
    )


def _build_parser() -> argparse.ArgumentParser:
    """Build the argparse parser for the 8 spec-003 subcommands."""
    parser = argparse.ArgumentParser(
        prog="python -m factory.state_machine",
        description="Gate state machine CLI (spec 003): run/replay/inspect/step cycles.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_cycle = subparsers.add_parser("run-cycle", help="Run one cycle (mock by default)")
    _add_seed_args(run_cycle)
    _add_mode_args(run_cycle)
    _add_format_arg(run_cycle)
    run_cycle.set_defaults(handler=_run_run_cycle)

    replay = subparsers.add_parser("replay", help="Re-emit a persisted cycle (no calls)")
    replay.add_argument("--cycle-id", required=True, help="Cycle id under runs/")
    _add_format_arg(replay)
    replay.set_defaults(handler=_run_replay)

    inspect = subparsers.add_parser("inspect", help="Print a cycle's MANIFEST")
    inspect.add_argument("--cycle-id", required=True, help="Cycle id under runs/")
    _add_format_arg(inspect)
    inspect.set_defaults(handler=_run_inspect)

    step = subparsers.add_parser("step", help="Run a cycle, pausing after a gate")
    step.add_argument(
        "--pause-after", required=True, help="Gate to pause after (e.g. G3, G2.5)"
    )
    _add_seed_args(step)
    _add_mode_args(step)
    _add_format_arg(step)
    step.set_defaults(handler=_run_step)

    submit_gaps = subparsers.add_parser(
        "submit-gaps", help="Print the dedup fingerprint(s) for gap candidate(s)"
    )
    submit_gaps.add_argument("--gap-fixture", default=None, help="Named packaged seed gap")
    submit_gaps.add_argument(
        "--seed-query",
        action="append",
        default=None,
        help="A discovery seed (repeatable)",
    )
    _add_format_arg(submit_gaps)
    submit_gaps.set_defaults(handler=_run_submit_gaps)

    run_gate = subparsers.add_parser("run-gate", help="Execute a single gate")
    run_gate.add_argument("--cycle-id", required=True, help="Cycle id under runs/")
    run_gate.add_argument("--gate", required=True, help="Gate to run (e.g. G3, G2.5)")
    run_gate.add_argument(
        "--inputs",
        action="append",
        default=None,
        metavar="TYPE=HASH",
        help="Input artifact as TYPE=HASH (repeatable)",
    )
    run_gate.add_argument(
        "--metadata",
        action="append",
        default=None,
        metavar="KEY=VALUE",
        help="Cross-gate metadata flag as KEY=VALUE (repeatable)",
    )
    run_gate.add_argument(
        "--mock-mode", action="store_true", help="Scripted mock dispatch (default)"
    )
    run_gate.add_argument("--live", action="store_true", help="OPT-IN live dispatch (real spend)")
    run_gate.add_argument("--dollar-cap", type=float, default=100.0, help="Per-cycle dollar cap")
    run_gate.add_argument(
        "--cost-cap-usd", type=float, default=25.0, help="Per-deliberation cost cap (live only)"
    )
    _add_format_arg(run_gate)
    run_gate.set_defaults(handler=_run_run_gate)

    validate = subparsers.add_parser(
        "validate-routes", help="Load gate_routes.yaml and run the DAG validator"
    )
    validate.add_argument(
        "--routes", default=None, help="Path to gate_routes.yaml (default: config/state_machine/)"
    )
    _add_format_arg(validate)
    validate.set_defaults(handler=_run_validate_routes)

    force = subparsers.add_parser(
        "force-terminate", help="Force a stuck cycle to a clean terminal"
    )
    force.add_argument("--cycle-id", required=True, help="Cycle id under runs/")
    force.add_argument(
        "--terminal",
        default="terminate_inconclusive",
        help="Forced terminal: terminate_inconclusive | terminate_intractable",
    )
    force.add_argument(
        "--reason", required=True, help="Short audit text (linked to the investigation)"
    )
    force.add_argument(
        "--mock-mode",
        action="store_true",
        help="Write to an in-memory ledger instead of runs/ledger.db",
    )
    _add_format_arg(force)
    force.set_defaults(handler=_run_force_terminate)

    return parser


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entry point for the state_machine module (the 8 spec-003 subcommands).

    A typed ``GateError`` from any subcommand (a missing input artifact, an undefined
    route, an unimportable gate module, a route cycle) is surfaced as a loud one-line
    stderr message + a non-zero exit — never silently absorbed, but not a raw
    traceback either (the message carries the full typed diagnostic). Anything that is
    not a recognized operational fault propagates unchanged so a real bug is not
    masked.
    """
    raw_args = list(sys.argv[1:] if argv is None else argv)
    logger.info("main() called with args=%s", raw_args)
    parser = _build_parser()
    args = parser.parse_args(raw_args)
    handler = args.handler
    try:
        handler(args)
    except GateError as exc:
        # Integrity/configuration boundary (spec §6): loud, typed, non-zero — the
        # operator sees the exact fault (e.g. ArtifactNotFound) without a stack trace.
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
