# _e2e_factory.py — Shared builders for the E2E factory ACCEPTANCE suite.
#
# This module is TEST-ONLY scaffolding (it is never imported by production code). It
# assembles the REAL collaborators a full G0->G6 cycle drives — the real Catalog
# seeded with the six shipped physics simulators, the real Selector, the real
# surrogate probe, the real FidelityLadderScheduler, the real nine-check validation
# portfolio, the real Ledger, the real Writer, and the real persisted-G6 human gate —
# with ONLY the LLM-bearing gates (council deliberation, genver code-gen, writer
# prose) running in MOCK mode (no network, no live LLM). It is the offline substrate
# the acceptance tests in this directory share (DAMP: each test names one behavior and
# reads top-to-bottom; this module factors out only the non-behavioral wiring).
#
# The acceptance proof requires a REAL positive finding. The chosen hypothesis is the
# quantum harmonic-oscillator ground-state energy at omega=1 (E0 = 0.5 hbar*omega):
# `quantum1d-schrodinger-fd` computes ~0.5 via a real scipy finite-difference
# eigensolve and `quantum1d-schrodinger-numerov` cross-validates via an independent
# Numerov shooting solve. The nine-check portfolio (conservation, convergence,
# refinement, CFL-skip, held-out symmetry, limiting case, statistical, cross-simulator
# FD<->Numerov agreement, provenance) genuinely PASSES on this real physics.
#
# >>> EVERY E2E TEST DRIVES THE *FULLY AUTONOMOUS* PATH <<<
# The whole acceptance suite drives the UNMODIFIED `build_live_dispatchers` G0->G6 map
# (see `autonomous_dispatchers` + `build_machine` + `live_deps`): the production gate
# bodies mint the hypothesis, design the experiment, and grade the run on their own.
# There is NO thin per-test gate dispatcher anywhere in this directory; the only mocked
# surface is the LLM (council MockClient + genver mock mode + the offline fixture
# Writer) plus the offline mined-gap literature runner. The seed ensemble and the
# harmonic baseline_config are supplied by the live gate bodies themselves:
#   `factory.state_machine.gates._build_experiment_spec` emits a real multi-seed
#   `seed_set` (>= the quantum-1d `min_seeds=3`) and `_run_g4` builds the per-seed
#   ensemble, so the spec-009 statistical check grades a real ensemble (never
#   `insufficient_seeds`); and it derives the harmonic `baseline_config`
#   `{potential, omega, box_length}` from `_CONTROL_PROBLEMS[(domain,
#   pre_registered_metric)]` via `_derive_experiment_design` (gated by a real C2_DESIGN
#   council), so the cross-simulator sibling (Numerov) re-solves the SAME harmonic well.
# `factory/state_machine/tests/test_autonomous_positive_finding.py` and its negative
# sibling are the same path proven at the state_machine layer.
#
# >>> THE FALSIFIABLE CLAIM NOW FLOWS hypothesis -> design -> portfolio <<<
# C1 mints `HypothesisSpec.falsifiable_claim` from the canonical control problem
# (`_CONTROL_PROBLEMS`, which carries the `claimed_value`), the design threads the
# control problem into the experiment, and the spec-009 statistical check compares the
# MEASURED metric against the CLAIMED value — FALSIFYING on contradiction. The gate
# route now runs `G4 fail -> G5 (negative RunReport) -> terminate_falsified`
# (principle 7), so a falsified cycle internally PUBLISHES a RunReport carrying the
# Negative-Result Discussion before its terminal. The negative-result acceptance test
# (`test_negative_result_published.py`) therefore drives the SAME unmodified autonomous
# path on a WRONG-CLAIM hypothesis (a contradicted `claimed_value`) and the real
# portfolio falsifies it on claim-contradiction — no thin G2.5, no physics trick.

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from factory.artifacts import (
    Budget,
    CycleId,
    DomainScope,
    FactoryControlEvent,
    GapCandidate,
    GapType,
    HypothesisId,
    _ArtifactBase,
    write_artifact_atomic,
)
from factory.budget import BudgetTracker
from factory.catalog import Catalog
from factory.catalog.build import MockContainerRuntime
from factory.catalog.tests._smoke_reference import reference_smoke_runtime_factory
from factory.council import Council
from factory.council.cli import load_lineup
from factory.ledger import Ledger
from factory.paths import config_file
from factory.selector import Selector
from factory.state_machine.api import StateMachine, gap_hypothesis_fingerprint
from factory.state_machine.gates import (
    LiveGateDeps,
    build_live_dispatchers,
)
from factory.state_machine.literature import (
    LiteratureDiscoveryRequest,
    LiteratureDiscoveryResult,
)
from factory.state_machine.types import (
    Gate,
    GateDispatcher,
)

_ZERO = "0" * 64

# The shared cross-validated quantum-1d observable + its two real simulators.
GROUND_STATE_ENERGY = "ground_state_energy"
FD_SIMULATOR = "quantum1d-schrodinger-fd"
NUMEROV_SIMULATOR = "quantum1d-schrodinger-numerov"
QUANTUM_DOMAIN = "quantum-1d"


def finalize[T: _ArtifactBase](artifact: T) -> T:
    """Stamp an artifact's content-addressed provenance hash (build-then-recopy)."""
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def seed_gap(seed_query: str) -> GapCandidate:
    """The cycle's seed GapCandidate (the operator's discovery seed, unmined)."""
    return finalize(
        GapCandidate(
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
    )


def quantum_domain_scope() -> DomainScope:
    """A DomainScope admitting ONLY the quantum-1d family.

    Restricting the scope to ``quantum-1d`` makes the live G1 metric resolver
    (`_resolve_metric`, the first computed observable shared across the in-scope
    simulators) deterministically resolve to ``ground_state_energy`` and makes the
    selector rank only the FD/Numerov pair — so the cross-simulator check has a real
    independent sibling.
    """
    return finalize(
        DomainScope(
            artifact_type="DomainScope",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO,
            parent_hashes=(),
            allowed_domains=(QUANTUM_DOMAIN,),
            allowed_simulator_ids=(),
            expansion_criteria=(),
        )
    )


def cycle_budget(hypothesis_id: HypothesisId) -> Budget:
    """A per-cycle Budget envelope generous enough not to trip a cap mid-cycle."""
    return finalize(
        Budget(
            artifact_type="Budget",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO,
            parent_hashes=(),
            hypothesis_id=hypothesis_id,
            dollar_cap=100.0,
            wall_clock_cap_seconds=3600.0,
            token_cap=1_000_000,
            iteration_cap=25,
        )
    )


def seed_real_catalog(tmp_path: Path) -> Catalog:
    """Seed a FILE-BACKED catalog with the six real shipped simulators.

    `mock_mode=False` is REQUIRED: a `mock_mode=True` catalog uses an in-memory
    SQLite registry, so the fresh per-gate-thread handle the dispatchers open would
    see nothing (the gate bodies run in the orchestrator's per-gate-timeout worker
    thread, which cannot share the in-memory connection). With a file-backed registry
    + the injected real reference smoke runtime, `onboard_shipped_manifests` runs each
    shipped solver through the real smoke gate and persists the six entries (the
    quantum FD/Numerov pair among them) so a fresh reader resolves them.
    """
    catalog = Catalog(
        registry_path=tmp_path / "catalog" / "registry.sqlite",
        manifest_root=tmp_path / "catalog" / "manifests",
        license_db_path=Path("factory/catalog/data"),
        builder_backend="mock",
        mock_mode=False,
        container_runtime=MockContainerRuntime(),
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )
    catalog.onboard_shipped_manifests()
    return catalog


def open_real_catalog(tmp_path: Path) -> Catalog:
    """Open a FRESH read handle over the already-seeded on-disk registry.

    A SQLite connection is thread-bound and the gate bodies run in the orchestrator's
    per-gate worker thread, so each gate opens its own handle (the operator's live
    driver uses the same fresh-per-call pattern). Reads only — onboarding happened
    once in `seed_real_catalog` on the main thread.
    """
    return Catalog(
        registry_path=tmp_path / "catalog" / "registry.sqlite",
        manifest_root=tmp_path / "catalog" / "manifests",
        license_db_path=Path("factory/catalog/data"),
        builder_backend="mock",
        mock_mode=False,
    )


def mined_gap_runner(
    seed_query: str,
) -> Callable[[LiteratureDiscoveryRequest], LiteratureDiscoveryResult]:
    """An offline literature runner that persists one real mined GapCandidate.

    Stands in for the OpenAlex traversal (no network) while exercising the REAL G0
    contract: a persisted, content-addressed GapCandidate is forwarded to G1 (not a
    bare count). The downstream metric is resolved from the DomainScope at G1, not
    from this gap.
    """

    def _run(request: LiteratureDiscoveryRequest) -> LiteratureDiscoveryResult:
        artifacts_dir = request.paper_store_root.parent / "artifacts"
        candidate = finalize(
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


def live_deps(tmp_path: Path, seed_query: str) -> LiveGateDeps:
    """LiveGateDeps with REAL collaborators; Council + genver in MOCK mode (offline).

    Onboards the six real simulators once into the file-backed registry, then wires
    the real Council factory (mock-LLM), the real Selector over a fresh catalog
    handle, the real BudgetTracker (mock persistence), the real catalog factory, and
    the offline mined-gap literature runner. `genver_mock_mode=True` drives genver's
    real promotion pipeline with a mock adapter (no LLM, no subprocess). `writer_factory`
    is left None so a live G5 uses the offline fixture Writer (real grounded RunReport).
    """
    lineup = load_lineup(config_file("council", "lineup.yaml"))
    seed_real_catalog(tmp_path)

    return LiveGateDeps(
        council_factory=lambda session_dir: Council(
            lineup=lineup, session_dir=session_dir, mock_mode=True
        ),
        selector_factory=lambda: Selector(catalog=open_real_catalog(tmp_path)),
        budget_tracker=BudgetTracker(mock_mode=True),
        catalog_factory=lambda: open_real_catalog(tmp_path),
        cost_cap_usd=None,
        genver_client=None,
        genver_mock_mode=True,
        literature_runner=mined_gap_runner(seed_query),
    )


def cycle_ledger(tmp_path: Path, cycle_id: str) -> Ledger:
    """An on-disk Ledger for one cycle (its SQLite handle is worker-thread safe).

    The orchestrator runs each gate inside its per-gate-timeout worker thread and a
    SQLite connection is thread-bound, so the live G0 dedup + G3 surrogate-training
    reads touch this handle from a thread other than the one that built it. W5 fixed
    `factory.ledger.Ledger` to open its write connection with `check_same_thread=False`
    (every access is serialized under the ledger's RLock; gates are sequential, so this
    is a handoff, never true concurrency), so a plain `Ledger(...)` is now thread-safe
    across the gate workers — the prior `_conn` reopening workaround is gone.
    """
    return Ledger(
        db_path=tmp_path / "ledger.db", cycle_id=CycleId(cycle_id), artifact_root=tmp_path
    )


def write_g6_decision(
    runs_root: Path, cycle_id: str, event_type: str, *, operator: str = "op-test"
) -> None:
    """Persist a signed G6 operator decision the way the operator's HTTP layer does.

    Writes a `FactoryControlEvent` (approve/reject, `target_id == cycle_id`) to
    `<runs_root>/_control/events/` — the exact directory the live G6 dispatcher reads
    (`_latest_g6_decision`). The G6 gate NEVER auto-passes; only this persisted signed
    event releases (approve) or internally-confines (reject) the cycle.
    """
    events_dir = runs_root / "_control" / "events"
    events_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    event = finalize(
        FactoryControlEvent(
            artifact_type="FactoryControlEvent",
            created_at=now,
            provenance_hash=_ZERO,
            parent_hashes=(),
            event_type=event_type,  # type: ignore[arg-type]
            target_id=cycle_id,
            operator=operator,
            invoked_at=now,
            reason="E2E acceptance G6 decision",
        )
    )
    existing = sum(1 for _ in events_dir.glob("event_*.json"))
    (events_dir / f"event_{existing:03d}.json").write_text(
        event.model_dump_json(), encoding="utf-8"
    )


def autonomous_dispatchers(tmp_path: Path, seed_query: str) -> Mapping[Gate, GateDispatcher]:
    """The UNMODIFIED autonomous `build_live_dispatchers` map over the real collaborators.

    The full G0->G6 live dispatch with NO test-injected gate body — the production path
    designs the experiment at G2.5 (real C2_DESIGN council + real `_build_experiment_spec`)
    and validates it at G4 (real nine-check `run_portfolio`) on its own. The only mocked
    surface is the LLM (the council MockClient + genver mock mode + the offline writer).
    """
    return build_live_dispatchers(live_deps(tmp_path, seed_query))


def build_machine(
    tmp_path: Path,
    cycle_id: str,
    seed_query: str,
    *,
    dispatchers: Mapping[Gate, GateDispatcher],
) -> tuple[StateMachine, GapCandidate, Ledger]:
    """Build a StateMachine over the real collaborators + the given dispatch map."""
    gap = seed_gap(seed_query)
    ledger = cycle_ledger(tmp_path, cycle_id)
    machine = StateMachine(
        CycleId(cycle_id),
        quantum_domain_scope(),
        cycle_budget(gap_hypothesis_fingerprint(gap)),
        tmp_path / cycle_id,
        ledger,
        dispatchers=dispatchers,
    )
    return machine, gap, ledger
