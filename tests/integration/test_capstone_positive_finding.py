# test_capstone_positive_finding.py — THE ACCEPTANCE PROOF (spec 003 §7 / SPEC §11).
#
# This is the capstone: a FULL G0->G6 cycle for a TRUE physics hypothesis in a real
# domain, driven through the StateMachine on the UNMODIFIED, FULLY-AUTONOMOUS
# `build_live_dispatchers` map with the LLM-bearing gates (council, genver, writer
# prose) in MOCK mode but REAL everything else — the real spec-007 literature discovery
# (offline mined-gap runner), the real Selector over the real Catalog seeded with the
# six shipped simulators, the real surrogate probe, the real FidelityLadderScheduler
# running the registered REAL adapter, the real nine-check validation portfolio (which
# GENUINELY PASSES on the real physics, including the cross-simulator FD<->Numerov
# agreement), the real Ledger, the real RunReport writer, and the real persisted-G6
# human gate. NO thin per-cycle dispatcher injects any physics input — the production
# G2.5 designs the experiment and the production G4 validates it on their own.
#
# THE HYPOTHESIS (a genuine, falsifiable physics claim):
#   "The quantum harmonic-oscillator ground-state energy at omega=1 equals 0.5 in
#    hbar*omega units."  `quantum1d-schrodinger-fd` computes ~0.5 via a real scipy
#   finite-difference eigensolve; `quantum1d-schrodinger-numerov` cross-validates via
#   an independent Numerov shooting solve. This is the Phase-A 90-day milestone:
#   one autonomously-validated positive finding, defensibly validated, internally
#   published, and (with the human gate) released externally.
#
# >>> THREE PRODUCTION-PATH DEFECTS — ALL FIXED; the autonomous path reaches the
# >>> finding ON ITS OWN <<<
# Wave 7 fixed the two gates.py defects that once forced this capstone to inject the
# physics inputs through thin G2.5/G4 dispatchers; they are FIXED in production, so this
# test drives `build_live_dispatchers` UNMODIFIED (see _e2e_factory.autonomous_dispatchers):
#   D1 (FIXED) `_build_experiment_spec` now emits a real multi-seed `seed_set` (>= the
#       quantum-1d `min_seeds=3`) and `_run_g4` builds the per-seed ensemble, so the
#       spec-009 statistical check grades a real ensemble (never `insufficient_seeds`).
#   D2 (FIXED) `_build_experiment_spec` derives the harmonic `baseline_config` from
#       `_CONTROL_PROBLEMS[(domain, pre_registered_metric)]`, so the Numerov cross-sim
#       sibling re-solves the SAME harmonic well and AGREES with FD's E0=0.5.
#   D3 (FIXED, see `test_capstone_verify_chain_accepts_real_lineage`) once blocked
#       `verify_chain` over the terminal entry: the REAL ValidationResult's
#       `candidate_hash`/`inputs_hash`/`portfolio_config_hash` are internal content
#       digests (not persisted artifacts). They are now typed `ContentDigest` (distinct
#       from the edge-bearing `ArtifactHash`), so `provenance_edge_hashes()` excludes
#       them and `verify_chain` walks a real-validation lineage cleanly.
# The validation that grades the finding is the production nine-check portfolio over a
# real simulator run; `factory/state_machine/tests/test_autonomous_positive_finding.py`
# is the sibling proof of the same path at the state_machine layer.

from __future__ import annotations

from pathlib import Path

from factory.artifacts import (
    EvidenceResult,
    HypothesisSpec,
    RunReport,
    ValidationResult,
    load_artifact_verified,
)
from factory.artifacts.cli import verify_chain
from factory.state_machine.types import TerminalState
from tests.integration._e2e_factory import (
    FD_SIMULATOR,
    GROUND_STATE_ENERGY,
    NUMEROV_SIMULATOR,
    autonomous_dispatchers,
    build_machine,
    write_g6_decision,
)

_SEED_QUERY = "quantum harmonic oscillator ground state energy at omega=1"


def _run_capstone_to_g6(tmp_path: Path, cycle_id: str, g6_decision: str):  # type: ignore[no-untyped-def]
    """Drive the full AUTONOMOUS capstone cycle to its terminal with a signed G6 decision."""
    dispatchers = autonomous_dispatchers(tmp_path, _SEED_QUERY)
    machine, gap, ledger = build_machine(
        tmp_path, cycle_id, _SEED_QUERY, dispatchers=dispatchers
    )
    # The operator signs the G6 decision before the cycle reaches the human gate
    # (the gate reads the persisted event; it never auto-passes).
    write_g6_decision(tmp_path, cycle_id, g6_decision)
    entry = machine.run_cycle(gap)
    return entry, ledger


def test_capstone_real_cycle_reaches_g6_passed_external(tmp_path: Path) -> None:
    """A real G0->G6 cycle on the harmonic oscillator terminates PUBLISHED_EXTERNAL/passed.

    THE ACCEPTANCE PROOF: with the operator's signed G6 approval, the cycle reaches
    `terminate_published_external` with `EvidenceResult.passed` — a real positive
    finding, validated by the real nine-check portfolio on real quantum physics,
    internally published AND externally released through the human gate.
    """
    entry, _ledger = _run_capstone_to_g6(tmp_path, "cap-pass", "approve")

    assert entry.terminal_state == TerminalState.PUBLISHED_EXTERNAL.value
    assert entry.result is EvidenceResult.PASSED


def test_capstone_terminal_entry_has_real_uncertainty_block(tmp_path: Path) -> None:
    """The passed terminal entry carries a REAL UncertaintyBlock over the true E0.

    The block is the spec-009 statistical check's pre-registered-metric CI, not a
    zeroed placeholder: the metric is `ground_state_energy` and the point estimate is
    the real computed E0 ~ 0.5 (within the FD grid tolerance), with a real CI method.
    """
    entry, _ledger = _run_capstone_to_g6(tmp_path, "cap-unc", "approve")

    uncertainty = entry.uncertainty
    assert uncertainty.metric_name == GROUND_STATE_ENERGY
    # The harmonic ground state is 0.5 hbar*omega; FD is grid-limited to ~1e-4.
    assert abs(uncertainty.point_estimate - 0.5) < 1.0e-3
    assert uncertainty.ci_lower <= uncertainty.point_estimate <= uncertainty.ci_upper
    assert uncertainty.ci_method in ("bootstrap", "t_interval")


def test_capstone_validation_passes_all_nine_real_checks(tmp_path: Path) -> None:
    """The G4 ValidationResult is a genuine PASS over all nine deterministic checks.

    The portfolio is the production nine-check fail-closed portfolio; a PASS requires
    EVERY check present and every non-skipped check to pass on the REAL adapter run.
    This asserts the physics checks individually so a regression in any single defense
    (conservation/normalization/virial, convergence, Richardson refinement, held-out
    parity symmetry, free-particle limiting case, statistical CI, the cross-simulator
    FD<->Numerov agreement, provenance) is caught — not just the aggregate verdict.
    """
    _entry, _ledger = _run_capstone_to_g6(tmp_path, "cap-val", "approve")

    validation = _load_only(tmp_path / "cap-val", "ValidationResult", ValidationResult)
    assert validation.overall_verdict == "pass"

    outcomes = {o.check_id.value: o for o in validation.per_check_outcomes}
    # All nine canonical checks are present (fail-closed: a missing check is a FAIL).
    assert set(outcomes) == {
        "conservation",
        "convergence",
        "refinement",
        "cfl",
        "symmetry_holdout",
        "limiting_case",
        "statistical",
        "cross_simulator",
        "provenance",
    }
    # Every check passed on the real physics (CFL legitimately skips for an
    # equilibrium/time-independent solver, but a skipped check is not a failure).
    for check_id, outcome in outcomes.items():
        assert outcome.passed, f"real physics check {check_id} unexpectedly failed"

    # The cross-simulator check ran a REAL independent sibling solve and agreed.
    comparison = validation.cross_sim_comparison
    assert comparison is not None
    assert comparison.secondary_simulator_id == NUMEROV_SIMULATOR
    assert comparison.agreement is True


def test_capstone_full_artifact_lineage_persisted(tmp_path: Path) -> None:
    """Every artifact in the GapCandidate->...->EvidenceLedgerEntry lineage is on disk.

    The full typed chain the spec mandates is materialized in the cycle's artifacts
    dir: GapCandidate (mined) -> HypothesisSpec -> CouncilVerdict(s) -> ExperimentSpec
    -> SurrogateProbeResult -> ValidationResult -> RunReport -> EvidenceLedgerEntry.
    """
    _entry, _ledger = _run_capstone_to_g6(tmp_path, "cap-line", "approve")

    types_on_disk = _artifact_types(tmp_path / "cap-line")
    assert {
        "GapCandidate",
        "HypothesisSpec",
        "CouncilVerdict",
        "ExperimentSpec",
        "SurrogateProbeResult",
        "ValidationResult",
        "RunReport",
        "EvidenceLedgerEntry",
    } <= types_on_disk


def test_capstone_lineage_links_through_parent_hashes(tmp_path: Path) -> None:
    """The lineage is a connected provenance graph, not orphan artifacts.

    Asserts the load-bearing edges: HypothesisSpec.parent_gap_hash -> the mined
    GapCandidate; ExperimentSpec.parent_hashes -> the HypothesisSpec; ValidationResult
    -> (ExperimentSpec, HypothesisSpec); EvidenceLedgerEntry.run_report_hash -> the
    RunReport; and the terminal entry carries the cycle's CouncilVerdict hashes. This
    proves the chain is walkable by content hash (the lineage `verify-chain` follows).
    """
    entry, _ledger = _run_capstone_to_g6(tmp_path, "cap-edges", "approve")
    artifacts_dir = tmp_path / "cap-edges" / "artifacts"

    experiment = _load_experiment(tmp_path / "cap-edges")
    validation = _load_only(tmp_path / "cap-edges", "ValidationResult", ValidationResult)
    report = _load_only(tmp_path / "cap-edges", "RunReport", RunReport)
    # The autonomous G2.5 selector picked the real FD simulator as the primary (the
    # Numerov sibling is the cross-sim check), not a fixture echo adapter.
    assert str(experiment.simulator_id) == FD_SIMULATOR
    # The ExperimentSpec names its parent HypothesisSpec directly; resolve THAT one
    # (G1 and G2 may each persist a HypothesisSpec, so glob-by-type is ambiguous).
    assert experiment.parent_hashes, "ExperimentSpec must carry its HypothesisSpec parent"
    hypothesis = load_artifact_verified(
        artifacts_dir / f"{experiment.parent_hashes[0]}.json", HypothesisSpec
    )

    # HypothesisSpec -> mined GapCandidate (the science under test came from mining).
    from factory.artifacts import GapCandidate

    gap = load_artifact_verified(
        artifacts_dir / f"{hypothesis.parent_gap_hash}.json", GapCandidate
    )
    assert gap.artifact_type == "GapCandidate"
    # ValidationResult -> (ExperimentSpec, HypothesisSpec).
    assert experiment.provenance_hash in validation.parent_hashes
    assert hypothesis.provenance_hash in validation.parent_hashes
    assert validation.experiment_spec_hash == experiment.provenance_hash
    # EvidenceLedgerEntry -> RunReport, and carries the cycle's council verdicts.
    assert entry.run_report_hash == report.provenance_hash
    assert len(entry.council_verdict_hashes) >= 1


def test_capstone_terminal_entry_is_durable_in_ledger(tmp_path: Path) -> None:
    """The passed terminal entry is inserted into the Ledger (durable internal memory).

    Principle 7 + spec §5.4: the cycle's outcome is persisted to the EvidenceLedger,
    keyed by the hypothesis id G1 minted from the MINED gap (the cycle's real
    hypothesis), recoverable on the next G0 re-entry.
    """
    entry, ledger = _run_capstone_to_g6(tmp_path, "cap-durable", "approve")

    priors = ledger.get_by_id(entry.hypothesis_id)
    assert any(e.provenance_hash == entry.provenance_hash for e in priors)
    assert all(e.result is EvidenceResult.PASSED for e in priors)


def test_capstone_run_report_is_real_and_unapproved_at_write_time(tmp_path: Path) -> None:
    """The G5 RunReport is a real grounded artifact, NOT pre-approved for external use.

    The Writer produces a content-addressed RunReport with a real abstract + LaTeX
    body and `g6_approved=False` at write time — only the operator's signed G6 event
    (read by the gate) authorizes external release. The report is the artifact the
    human gate adjudicates.
    """
    _entry, _ledger = _run_capstone_to_g6(tmp_path, "cap-report", "approve")

    report = _load_only(tmp_path / "cap-report", "RunReport", RunReport)
    assert report.abstract.strip() != ""
    assert report.latex_source.strip() != ""
    # The report artifact itself is written unapproved; G6 is the only authorization.
    assert report.g6_approved is False


def test_capstone_verify_chain_accepts_real_lineage(tmp_path: Path) -> None:
    """`verify-chain` walks the real provenance graph from the hypothesis id and PASSES.

    DEFECT D3 (now FIXED): `verify_chain` BFS-walks every provenance EDGE an artifact
    exposes via `provenance_edge_hashes()`. A REAL `ValidationResult` (from
    `run_portfolio`) populates `candidate_hash`/`inputs_hash`/`portfolio_config_hash` —
    internal CONTENT DIGESTS, not references to persisted artifacts. Those fields are
    now typed `ContentDigest` (distinct from the edge-bearing `ArtifactHash`) so
    `provenance_edge_hashes()` excludes them, and the walk over a real
    ValidationResult lineage no longer hits dangling edges.

    This asserts the fixed behavior directly: `verify_chain` PASSES over the full real
    lineage (the dangling set is now empty), and the terminal ValidationResult — whose
    three content-digest fields are populated by the real portfolio — is among the
    verified artifacts. (The W2.5 tamper tests in
    factory/artifacts/tests/test_parent_chains.py keep proving a tampered true-edge
    parent still raises LOUD.)
    """
    entry, _ledger = _run_capstone_to_g6(tmp_path, "cap-chain", "approve")
    hypothesis_id = str(entry.hypothesis_id)

    # The fix excludes content-digest fields, so the real lineage has NO dangling edge.
    assert _verify_chain_dangling_edges(tmp_path, hypothesis_id) == set()

    # And the chain walker itself PASSES end-to-end over the real graph.
    report = verify_chain(tmp_path, hypothesis_id)
    validation = _load_only(tmp_path / "cap-chain", "ValidationResult", ValidationResult)
    # The real ValidationResult populates the three content digests, yet it verifies as
    # part of a fully-connected chain (its digests are content, not graph edges).
    assert validation.candidate_hash is not None
    assert validation.inputs_hash is not None
    assert validation.portfolio_config_hash is not None
    assert validation.provenance_hash in report.verified_hashes
    assert "ValidationResult" in report.artifact_types


# ==========================================================================
# Helpers
# ==========================================================================


def _verify_chain_dangling_edges(runs_root: Path, hypothesis_id: str) -> set[str]:
    """Return the set of provenance-edge hashes that fail to resolve to an artifact.

    Reuses verify_chain's own index + the artifacts' `provenance_edge_hashes()` so the
    dangling set is computed the way verify_chain computes it — then we assert which
    edges are dangling, rather than only catching the raise. A purely-connected chain
    returns an empty set.
    """
    from factory.artifacts import load_artifact_verified as _load_verified
    from factory.artifacts.cli import _index_run_artifacts, get_artifact_class

    index = _index_run_artifacts(runs_root)
    present = set(index)
    seeds = [h for h, meta in index.items() if meta.hypothesis_id == hypothesis_id]
    assert seeds, f"no seed artifacts for hypothesis {hypothesis_id!r}"

    dangling: set[str] = set()
    queue = list(seeds)
    visited: set[str] = set()
    while queue:
        digest = queue.pop()
        if digest in visited:
            continue
        visited.add(digest)
        meta = index.get(digest)
        if meta is None:
            dangling.add(digest)
            continue
        artifact = _load_verified(meta.path, get_artifact_class(meta.artifact_type))
        edges = set(artifact.parent_hashes) | set(artifact.provenance_edge_hashes())
        for edge in edges:
            if edge in present:
                queue.append(edge)
            else:
                dangling.add(edge)
    return dangling


def _load_experiment(cycle_dir: Path):  # type: ignore[no-untyped-def]
    from factory.artifacts import ExperimentSpec

    return _load_only(cycle_dir, "ExperimentSpec", ExperimentSpec)


def _load_only(cycle_dir: Path, artifact_type: str, model):  # type: ignore[no-untyped-def]
    """Load the single artifact of a given type from a cycle's artifacts dir."""
    import json

    artifacts_dir = cycle_dir / "artifacts"
    matches = [
        p
        for p in artifacts_dir.glob("*.json")
        if p.name != "INDEX.json"
        and json.loads(p.read_text(encoding="utf-8")).get("artifact_type") == artifact_type
    ]
    assert len(matches) >= 1, f"no {artifact_type} persisted under {artifacts_dir}"
    return load_artifact_verified(matches[0], model)


def _artifact_types(cycle_dir: Path) -> set[str]:
    """The set of artifact_type values persisted in a cycle's artifacts dir."""
    import json

    artifacts_dir = cycle_dir / "artifacts"
    return {
        json.loads(p.read_text(encoding="utf-8")).get("artifact_type")
        for p in artifacts_dir.glob("*.json")
        if p.name != "INDEX.json"
    }
