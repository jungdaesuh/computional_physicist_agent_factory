# test_live_cycle_e2e.py — Full G0->G6 cycle through the LIVE dispatchers (W4b).
#
# These tests drive the REAL StateMachine.run_cycle through build_live_dispatchers
# with the LLM-bearing gates (council, genver) in MOCK mode but EVERYTHING ELSE REAL:
# the real spec-007 literature discovery (mock OpenAlex fixture client), the real
# Selector over a real Catalog, the real surrogate probe, the real FidelityLadder
# scheduler running the registered adapter, the real validation portfolio, and the
# real Ledger. This is the cross-cutting E2E coverage the gap report (E2E-P0-5) said
# was missing — no test previously drove the live control flow to a real terminal.
#
# What they assert (the integration keystone):
#   - a real cycle reaches a clean TerminalState without an uncaught exception;
#   - the terminal EvidenceLedgerEntry is REAL (real provenance + a real
#     UncertaintyBlock), inserted into the Ledger, and the full artifact lineage
#     (GapCandidate -> HypothesisSpec -> ExperimentSpec -> SurrogateProbeResult ->
#     ValidationResult -> EvidenceLedgerEntry) is on disk and verify-chain accepts it;
#   - a genver infra fault (GenVerError) routes to terminate_intractable, never an
#     uncaught crash;
#   - an operator pause BETWEEN gates parks the in-flight cycle until resume.
#
# The only registered simulators are echo-fixture ReferenceAdapters (sim_a/sim_b), so
# G4 is force-downgraded to inconclusive and the cycle lands terminate_inconclusive at
# G4 — the documented SUBSTRATE gap (a real positive needs a real OSI simulator
# onboarded into the catalog), NOT an orchestrator break. The cycle still produces a
# trustworthy, fully-provenanced negative/inconclusive EvidenceLedgerEntry.

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from factory.artifacts import (
    Budget,
    CycleId,
    DomainScope,
    EvidenceResult,
    ExperimentSpec,
    FactoryControlEvent,
    GapCandidate,
    GapType,
    _ArtifactBase,
    write_artifact_atomic,
)
from factory.artifacts.cli import verify_chain
from factory.budget import BudgetTracker
from factory.catalog import Catalog
from factory.council import Council
from factory.council.cli import load_lineup
from factory.genver import GenVerError
from factory.ledger import Ledger
from factory.paths import config_file
from factory.selector import Selector
from factory.state_machine.api import StateMachine, gap_hypothesis_fingerprint
from factory.state_machine.gates import LiveGateDeps, build_live_dispatchers
from factory.state_machine.literature import (
    LiteratureDiscoveryRequest,
    LiteratureDiscoveryResult,
)
from factory.state_machine.types import TerminalState

_ZERO = "0" * 64


# ==========================================================================
# Per-cycle collaborator builders (real, offline — Council/genver in mock mode)
# ==========================================================================


def _finalize[T: _ArtifactBase](artifact: T) -> T:
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _seed_gap(seed_query: str) -> GapCandidate:
    gap = GapCandidate(
        artifact_type="GapCandidate",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO,
        parent_hashes=(),
        gap_type=GapType.STRUCTURAL_HOLE,
        rationale=f"Operator-seeded discovery for: {seed_query}",
        source_papers=(),
        confidence=0.1,
        seed_query=seed_query,
    )
    return _finalize(gap)


def _domain_scope() -> DomainScope:
    scope = DomainScope(
        artifact_type="DomainScope",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO,
        parent_hashes=(),
        # Matches the onboarded fixture sims' manifest domain ("stellarator-mhd") so
        # the G1.5/G2.5 selector admits sim_a/sim_b (the selector drops out-of-scope
        # entries before the capability match).
        allowed_domains=("stellarator-mhd",),
        allowed_simulator_ids=(),
        expansion_criteria=(),
    )
    return _finalize(scope)


def _budget(hypothesis_id: object) -> Budget:
    budget = Budget(
        artifact_type="Budget",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO,
        parent_hashes=(),
        hypothesis_id=hypothesis_id,  # type: ignore[arg-type]
        dollar_cap=100.0,
        wall_clock_cap_seconds=3600.0,
        token_cap=1_000_000,
        iteration_cap=25,
    )
    return _finalize(budget)


def _real_catalog(tmp_path: Path) -> Catalog:
    """A real Catalog with the registered fixture adapters (sim_a/sim_b) onboarded.

    Onboards the SAME ids the adapter registry exposes (sim_a/sim_b are
    ReferenceAdapters), each computing ``iota``, so the Selector matches the
    hypothesis metric to ``sim_a`` and G4's ``load_adapter('sim_a')`` returns the
    real registered adapter. Uses the selector-test onboarding SSOT
    (``create_and_onboard_sim`` over the reference smoke solver).
    """
    from factory.catalog.build import MockContainerRuntime
    from factory.catalog.tests._smoke_reference import reference_smoke_runtime_factory
    from factory.selector.tests.test_api import create_and_onboard_sim

    catalog = Catalog(
        registry_path=tmp_path / "catalog" / "registry.sqlite",
        manifest_root=tmp_path / "catalog" / "manifests",
        license_db_path=tmp_path / "catalog" / "data",
        builder_backend="mock",
        mock_mode=False,
        container_runtime=MockContainerRuntime(),
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )
    create_and_onboard_sim(catalog, tmp_path, "sim_a", ["iota"], per_second_cost_usd=0.01)
    create_and_onboard_sim(
        catalog,
        tmp_path,
        "sim_b",
        ["iota"],
        per_second_cost_usd=0.02,
        equivalence_map=[
            {
                "observable": "iota",
                "cross_simulator_id": "sim_a",
                "tolerance": 1.0e-5,
                "tolerance_kind": "relative",
            }
        ],
    )
    return catalog


def _mined_gap_runner(
    seed_query: str,
) -> Callable[[LiteratureDiscoveryRequest], LiteratureDiscoveryResult]:
    """A literature runner that persists one real mined GapCandidate (offline).

    Stands in for the OpenAlex traversal so the E2E cycle needs no network, while
    still exercising the REAL G0 contract: a persisted, content-addressed GapCandidate
    is forwarded to G1 (not a count). The metric the downstream selector matches is
    the catalog's, resolved at G1 from the domain scope.
    """

    def _run(request: LiteratureDiscoveryRequest) -> LiteratureDiscoveryResult:
        artifacts_dir = request.paper_store_root.parent / "artifacts"
        candidate = _finalize(
            GapCandidate(
                artifact_type="GapCandidate",
                created_at=datetime.now(UTC),
                provenance_hash=_ZERO,
                parent_hashes=(),
                gap_type=GapType.STRUCTURAL_HOLE,
                rationale=f"A mined structural hole for '{seed_query}'.",
                source_papers=("W-1",),
                confidence=0.8,
                seed_query=seed_query,
            )
        )
        digest = write_artifact_atomic(artifacts_dir, candidate)
        return LiteratureDiscoveryResult(
            source_work_ids=("W-1",),
            promoted_work_ids=("W-1",),
            gap_types=("structural_hole",),
            gap_candidate_hashes=(digest,),
            artifacts_dir=artifacts_dir,
            graph_summary={"works": 1},
        )

    return _run


def _open_catalog(tmp_path: Path) -> Catalog:
    """Open a FRESH Catalog handle over the already-onboarded on-disk registry.

    The gate bodies run in the orchestrator's per-gate timeout worker thread, and a
    SQLite connection is thread-bound — so each gate opens its OWN handle over the
    persisted registry (the operator's live.py uses the same fresh-per-call pattern).
    The onboarding happened once in ``_real_catalog`` (main thread); this only reads.
    """
    return Catalog(
        registry_path=tmp_path / "catalog" / "registry.sqlite",
        manifest_root=tmp_path / "catalog" / "manifests",
        license_db_path=tmp_path / "catalog" / "data",
        builder_backend="mock",
        mock_mode=False,
    )


def _live_deps(tmp_path: Path, seed_query: str) -> LiveGateDeps:
    """LiveGateDeps with REAL collaborators; Council + genver in MOCK mode (offline)."""
    lineup = load_lineup(config_file("council", "lineup.yaml"))
    _real_catalog(tmp_path)  # onboard sim_a/sim_b once into the on-disk registry

    def council_factory(session_dir: Path) -> Council:
        return Council(lineup=lineup, session_dir=session_dir, mock_mode=True)

    def selector_factory() -> Selector:
        return Selector(catalog=_open_catalog(tmp_path))

    return LiveGateDeps(
        council_factory=council_factory,
        selector_factory=selector_factory,
        budget_tracker=BudgetTracker(mock_mode=True),
        catalog_factory=lambda: _open_catalog(tmp_path),
        cost_cap_usd=None,
        genver_client=None,
        genver_mock_mode=True,  # genver runs deterministically, no LLM/subprocess
        literature_runner=_mined_gap_runner(seed_query),
        # writer_factory left None: a live G5 (only reached on a real PASS) uses the
        # offline fixture writer; the fixture-adapter cycle terminates at G4 first.
    )


def _thread_safe_ledger(tmp_path: Path, cycle_id: str) -> Ledger:
    """An on-disk Ledger whose SQLite handle is usable across threads.

    The orchestrator runs each gate inside its per-gate-timeout worker thread
    (spec §5.2), and SQLite connections are thread-bound. The live G0 dedup + G3
    surrogate-training reads touch ``ctx.ledger`` from that worker thread, so the
    ledger connection must be opened with ``check_same_thread=False``. The Ledger
    constructor does NOT expose that today (FLAGGED: ``factory.ledger.Ledger``
    write-connection at api.py:372 omits ``check_same_thread=False`` — the operator's
    live ``run_live_cycle`` hits the same wall), so the test reopens the handle here.
    A ``:memory:`` mock ledger cannot be shared across threads at all, hence on-disk.
    """
    import sqlite3

    ledger = Ledger(
        db_path=tmp_path / "ledger.db", cycle_id=CycleId(cycle_id), artifact_root=tmp_path
    )
    conn = sqlite3.connect(str(tmp_path / "ledger.db"), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    ledger._conn = conn  # noqa: SLF001 — work around the flagged thread-binding seam
    return ledger


def _machine(
    tmp_path: Path, seed_query: str, *, cycle_id: str = "cycle-e2e"
) -> tuple[StateMachine, GapCandidate]:
    gap = _seed_gap(seed_query)
    ledger = _thread_safe_ledger(tmp_path, cycle_id)
    deps = build_live_dispatchers(_live_deps(tmp_path, seed_query))
    machine = StateMachine(
        CycleId(cycle_id),
        _domain_scope(),
        _budget(gap_hypothesis_fingerprint(gap)),
        tmp_path / cycle_id,
        ledger,
        dispatchers=deps,
    )
    return machine, gap


# ==========================================================================
# E2E: a full cycle through the live dispatchers to a real terminal entry
# ==========================================================================


def test_live_cycle_produces_real_evidence_entry_and_full_lineage(tmp_path: Path) -> None:
    """A real cycle (mock-LLM, real everything else) reaches a clean terminal with a
    real EvidenceLedgerEntry, a real UncertaintyBlock, and a full artifact lineage
    that verify-chain accepts.

    With only echo-fixture simulators registered, the cycle lands
    terminate_inconclusive at G4 (the documented substrate gap) — but it does so via
    the REAL control flow (real literature->C1->selector->genver->surrogate->fidelity
    ->portfolio), and the terminal entry is fully provenanced.
    """
    machine, gap = _machine(tmp_path, "quasi-isodynamic stellarator coil simplicity")

    entry = machine.run_cycle(gap)

    # A clean numeric terminal (G4 inconclusive on the echo fixture), NOT a crash.
    assert entry.terminal_state == TerminalState.INCONCLUSIVE.value
    assert entry.result is EvidenceResult.INCONCLUSIVE
    # The terminal entry is REAL: a non-zeroed UncertaintyBlock + provenance over the
    # gap's input hash (the gap candidate flowed all the way through).
    assert entry.uncertainty.metric_name != ""
    assert entry.provenance.input_hash != ""
    # The entry was inserted into the Ledger (durable internal memory, principle 7).
    # Its hypothesis_id is the one G1 minted from the MINED gap (the cycle's real
    # hypothesis), not the seed fingerprint.
    hypothesis_id = entry.hypothesis_id
    priors = machine._ledger.get_by_id(hypothesis_id)  # noqa: SLF001 — assert durability
    assert any(e.provenance_hash == entry.provenance_hash for e in priors)

    # The full artifact graph is on disk and verify-chain walks it without a dangling
    # edge or hash mismatch (it raises LOUD otherwise). The lineage spans EVERY gate
    # output (GapCandidate -> HypothesisSpec -> ExperimentSpec -> SurrogateProbeResult
    # -> ValidationResult -> EvidenceLedgerEntry) up to and including the terminal entry.
    report = verify_chain(tmp_path, str(hypothesis_id))
    assert "SurrogateProbeResult" in report.artifact_types
    assert "EvidenceLedgerEntry" in report.artifact_types
    assert "HypothesisSpec" in report.artifact_types
    assert "ExperimentSpec" in report.artifact_types
    assert "ValidationResult" in report.artifact_types
    assert "GapCandidate" in report.artifact_types


def test_live_cycle_persists_each_gate_artifact(tmp_path: Path) -> None:
    """Every gate up to the G4 terminal persisted its typed output into artifacts/."""
    machine, gap = _machine(tmp_path, "stellarator transport optimization")

    machine.run_cycle(gap)

    import json

    artifacts_dir = tmp_path / "cycle-e2e" / "artifacts"
    types_on_disk = {
        json.loads(p.read_text(encoding="utf-8")).get("artifact_type")
        for p in artifacts_dir.glob("*.json")
        if p.name != "INDEX.json"
    }
    # The real gate outputs are all present (the dangling-parent break is gone).
    assert {"GapCandidate", "HypothesisSpec", "ExperimentSpec", "SurrogateProbeResult",
            "ValidationResult", "EvidenceLedgerEntry", "CouncilVerdict"} <= types_on_disk


# ==========================================================================
# Strategy Archive feedback: select_lineages + attribute surprise/reward (spec 016)
# ==========================================================================


def test_strategy_feedback_writes_surprise_bits_to_terminal_entry(tmp_path: Path) -> None:
    """The injected CycleStrategyFeedback attributes the cycle and writes surprise_bits.

    Wires a REAL StrategyArchive (in-memory SQLite + a deterministic MockGuideLLM)
    into the StateMachine. on_cycle_start consults select_lineages + registers the
    cycle's strategy node; on_cycle_terminal aggregates the cycle's evidence and runs
    attribute_surprise (writing surprise_bits onto the ledger entry via the sink) +
    attribute_reward + backfill_behavior_descriptor. Proves the spec-016 what-to-try
    + surprise/reward substrate is wired end-to-end (its headline output reaches the
    EvidenceLedgerEntry), not dead-ended at a telemetry event.
    """
    import sqlite3

    from factory.state_machine.strategy_feedback import CycleStrategyFeedback
    from factory.strategy import StrategyArchive, StrategyArchiveConfig
    from factory.strategy.archive import MockGuideLLM

    gap = _seed_gap("strategy feedback cycle")
    cycle_id = "cycle-strategy"
    ledger = _thread_safe_ledger(tmp_path, cycle_id)
    archive = StrategyArchive(
        config=StrategyArchiveConfig(),  # binary surprise, Phase-A defaults
        conn=sqlite3.connect(":memory:", check_same_thread=False),
        guide_llm=MockGuideLLM(bool_responses=[False] * 5 + [True] * 5),
        experiment_id=1,
        problem_id="stellarator",
    )
    feedback = CycleStrategyFeedback(archive, ledger)
    machine = StateMachine(
        CycleId(cycle_id),
        _domain_scope(),
        _budget(gap_hypothesis_fingerprint(gap)),
        tmp_path / cycle_id,
        ledger,
        dispatchers=build_live_dispatchers(_live_deps(tmp_path, "strategy feedback cycle")),
        strategy_feedback=feedback,
    )

    entry = machine.run_cycle(gap)

    # The cycle's surprise_bits was written onto the terminal entry's ledger ROW via
    # the sink (spec-016 headline output). surprise_bits is mutable + hash-excluded, so
    # it lives in the SQLite column (NOT the content-addressed artifact JSON) — read it
    # there to confirm attribute_surprise(ledger_sink=...) reached the ledger.
    row = ledger._conn.execute(  # noqa: SLF001 — assert the mutable column was written
        "SELECT surprise_bits FROM entries WHERE entry_hash = ?", (entry.provenance_hash,)
    ).fetchone()
    assert row is not None and row[0] is not None
    # The cycle's strategy node was registered and is the archive's top strategy.
    top = archive.top_k(1)
    assert len(top) == 1


# ==========================================================================
# GenVerError -> terminate_intractable (not an uncaught crash)
# ==========================================================================


def test_genver_error_routes_to_intractable(tmp_path: Path) -> None:
    """A GenVerError at G2.5 routes to terminate_intractable, never an uncaught crash.

    Genver raises GenVerError when no DecisionClient is wired and mock mode is off
    (it never silently goes live). The §6 run-loop boundary catches it and routes the
    cycle to terminate_intractable — the spec contract that all non-recoverable
    execution faults reach a terminal.
    """
    gap = _seed_gap("intractable harness build")
    ledger = _thread_safe_ledger(tmp_path, "cycle-genver")
    deps_obj = _live_deps(tmp_path, "intractable harness build")
    # Force the genver crash path: no client, mock mode OFF.
    deps_obj = LiveGateDeps(
        council_factory=deps_obj.council_factory,
        selector_factory=deps_obj.selector_factory,
        budget_tracker=deps_obj.budget_tracker,
        catalog_factory=deps_obj.catalog_factory,
        genver_client=None,
        genver_mock_mode=False,
        literature_runner=deps_obj.literature_runner,
    )
    machine = StateMachine(
        CycleId("cycle-genver"),
        _domain_scope(),
        _budget(gap_hypothesis_fingerprint(gap)),
        tmp_path / "cycle-genver",
        ledger,
        dispatchers=build_live_dispatchers(deps_obj),
    )

    entry = machine.run_cycle(gap)

    assert entry.terminal_state == TerminalState.INTRACTABLE.value
    assert entry.result is EvidenceResult.INTRACTABLE


def test_genver_run_raises_genver_error_without_client() -> None:
    """Sanity: genver.run DOES raise GenVerError with no client + mock off (the trigger)."""
    from factory.genver import GenVerPurpose
    from factory.genver import run as genver_run

    spec = _finalize(
        ExperimentSpec(
            artifact_type="ExperimentSpec",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO,
            parent_hashes=(),
            hypothesis_id="hyp-x",  # type: ignore[arg-type]
            simulator_id="sim_a",  # type: ignore[arg-type]
            control_definition=__import__(
                "factory.artifacts", fromlist=["ControlDefinition"]
            ).ControlDefinition(baseline_simulator_id="sim_a", baseline_config={}),
            fidelity_ladder=(),
            seed_set=(1,),
            success_metric="iota",
            kill_criteria=(),
        )
    )
    import tempfile

    with pytest.raises(GenVerError):
        genver_run(
            spec,
            Path(tempfile.mkdtemp()) / "000",
            client=None,
            mock_mode=False,
            purpose=GenVerPurpose.BUILD_HARNESS,
        )


# ==========================================================================
# Pause BETWEEN gates: an in-flight cycle parks until the operator resumes
# ==========================================================================


def test_cycle_parks_between_gates_while_paused_then_resumes(tmp_path: Path) -> None:
    """A persisted operator pause parks the cycle between gates; a resume clears it.

    Proves the between-gate control poll (spec 015 cross-module contract): the
    StateMachine reads the SAME <runs>/_control/events the operator writes, blocks
    while the latest pause/resume event is `pause`, and proceeds once a `resume`
    arrives. A fake `control_sleep` writes the resume event on the first poll so the
    test never really blocks.
    """
    runs_root = tmp_path
    cycle_id = "cycle-pause"
    events_dir = runs_root / "_control" / "events"
    events_dir.mkdir(parents=True)
    _write_control_event(events_dir, "pause", target_id=None, order=0)

    polls: list[int] = []

    def fake_sleep(_seconds: float) -> None:
        # On the first poll, write a resume so the cycle un-parks; record the poll.
        polls.append(1)
        if len(polls) == 1:
            _write_control_event(events_dir, "resume", target_id=None, order=1)

    gap = _seed_gap("pause between gates")
    ledger = _thread_safe_ledger(runs_root, cycle_id)
    machine = StateMachine(
        CycleId(cycle_id),
        _domain_scope(),
        _budget(gap_hypothesis_fingerprint(gap)),
        runs_root / cycle_id,
        ledger,
        dispatchers=build_live_dispatchers(_live_deps(tmp_path, "pause between gates")),
        control_poll_seconds=0.0,
        control_sleep=fake_sleep,
    )

    entry = machine.run_cycle(gap)

    # The cycle polled at least once (it was parked) and then completed normally.
    assert polls, "the cycle never parked on the persisted pause event"
    assert entry.terminal_state == TerminalState.INCONCLUSIVE.value


def test_cycle_aborts_between_gates_on_abort_event(tmp_path: Path) -> None:
    """A persisted operator abort halts the in-flight cycle at the next between-gate poll."""
    runs_root = tmp_path
    cycle_id = "cycle-abort"
    events_dir = runs_root / "_control" / "events"
    events_dir.mkdir(parents=True)
    _write_control_event(events_dir, "abort", target_id=cycle_id, order=0)

    gap = _seed_gap("abort between gates")
    ledger = _thread_safe_ledger(runs_root, cycle_id)
    machine = StateMachine(
        CycleId(cycle_id),
        _domain_scope(),
        _budget(gap_hypothesis_fingerprint(gap)),
        runs_root / cycle_id,
        ledger,
        dispatchers=build_live_dispatchers(_live_deps(tmp_path, "abort between gates")),
    )

    entry = machine.run_cycle(gap)

    # The abort is observed at the FIRST between-gate poll (before G0 runs) -> the
    # cycle halts to terminate_intractable without an uncaught exit.
    assert entry.terminal_state == TerminalState.INTRACTABLE.value


def _write_control_event(
    events_dir: Path, event_type: str, *, target_id: str | None, order: int
) -> None:
    """Persist a FactoryControlEvent as the operator's http layer would."""
    now = datetime(2026, 1, 1, tzinfo=UTC).replace(second=order)
    event = FactoryControlEvent(
        artifact_type="FactoryControlEvent",
        created_at=now,
        provenance_hash=_ZERO,
        parent_hashes=(),
        event_type=event_type,  # type: ignore[arg-type]
        target_id=target_id,
        operator="op-test",
        invoked_at=now,
        reason="e2e control test",
    )
    event = _finalize(event)
    (events_dir / f"event_{order:03d}.json").write_text(
        event.model_dump_json(), encoding="utf-8"
    )
