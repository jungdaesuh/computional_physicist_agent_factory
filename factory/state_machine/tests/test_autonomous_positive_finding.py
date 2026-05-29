# test_autonomous_positive_finding.py — the FULLY-AUTONOMOUS positive-finding proof.
#
# The capstone acceptance test (tests/integration/test_capstone_positive_finding.py)
# proved a REAL positive finding is reachable, but had to inject two physics inputs
# through THIN per-cycle G2.5/G4 dispatchers because the production
# `build_live_dispatchers` path force-falsified a true positive (two flagged defects):
#   D1  `_build_experiment_spec` emitted `seed_set=(12345,)` and `_run_g4` built the
#       portfolio candidate WITHOUT a per-seed ensemble -> the spec-009 statistical
#       check failed `insufficient_seeds` (quantum-1d `min_seeds=3`).
#   D2  `_build_experiment_spec` hardcoded `baseline_config={"metric_value":1.0,...}`
#       with no physics knobs -> the Numerov cross-sim sibling solved its
#       infinite-square-well default (E0=pi^2/2) and disagreed with FD's harmonic 0.5.
#
# THIS test drives the UNMODIFIED `build_live_dispatchers` G0->G6 path (NOT the thin
# capstone dispatchers) on the harmonic-oscillator hypothesis, with the LLM-bearing
# gates (council deliberation, genver code-gen, writer prose) in MOCK mode but the
# simulators / validation portfolio / catalog / ledger REAL. After the D1/D2 fix the
# fully-autonomous path designs + runs a real experiment that reaches a real positive
# finding: `terminate_published_external` with `result=passed` and a genuine nine-check
# portfolio PASS (including the cross-simulator FD<->Numerov agreement). This is the
# regression test that the production path — not just the capstone scaffolding — can
# autonomously reach a defensible positive finding.

from __future__ import annotations

from pathlib import Path

from factory.artifacts import EvidenceResult, ValidationResult
from factory.state_machine.gates import build_live_dispatchers
from factory.state_machine.types import TerminalState
from tests.integration._e2e_factory import (
    GROUND_STATE_ENERGY,
    NUMEROV_SIMULATOR,
    build_machine,
    live_deps,
    write_g6_decision,
)

# The seed query the live G1 metric resolver maps (within the quantum-1d scope) to the
# `ground_state_energy` observable the FD/Numerov pair both compute.
_SEED_QUERY = "quantum harmonic oscillator ground state energy at omega=1"


def _run_autonomous_cycle(tmp_path: Path, cycle_id: str, g6_decision: str):  # type: ignore[no-untyped-def]
    """Drive the FULLY-AUTONOMOUS build_live_dispatchers cycle to its terminal.

    The dispatch map is the UNMODIFIED `build_live_dispatchers` output (every gate body
    is the real live body, including the corrected G2.5/G4) over the real collaborators
    — the only thing mocked is the LLM (the council MockClient + genver mock mode + the
    offline fixture writer). The operator signs the G6 decision before the cycle reaches
    the human gate (the gate reads the persisted event; it never auto-passes).
    """
    dispatchers = build_live_dispatchers(live_deps(tmp_path, _SEED_QUERY))
    machine, gap, ledger = build_machine(
        tmp_path, cycle_id, _SEED_QUERY, dispatchers=dispatchers
    )
    write_g6_decision(tmp_path, cycle_id, g6_decision)
    entry = machine.run_cycle(gap)
    return entry, ledger


def test_autonomous_path_reaches_published_external_passed(tmp_path: Path) -> None:
    """The autonomous build_live_dispatchers path reaches PUBLISHED_EXTERNAL/passed.

    THE AUTONOMOUS PROOF: with the operator's signed G6 approval, the production
    dispatch path — designing the experiment itself at G2.5 and validating it at G4 —
    reaches `terminate_published_external` with `EvidenceResult.passed` on the real
    harmonic-oscillator physics. No thin capstone dispatcher supplies the seed ensemble
    or the baseline_config; the gate bodies produce both.
    """
    entry, _ledger = _run_autonomous_cycle(tmp_path, "auto-pass", "approve")

    assert entry.terminal_state == TerminalState.PUBLISHED_EXTERNAL.value
    assert entry.result is EvidenceResult.PASSED


def test_autonomous_path_validation_passes_all_nine_real_checks(tmp_path: Path) -> None:
    """The autonomously-designed G4 ValidationResult is a genuine nine-check PASS.

    Proves the two fixes end-to-end on the production path: the statistical check passes
    (a real >=min_seeds per-seed ensemble, NOT `insufficient_seeds` — D1) and the
    cross-simulator check ran the real Numerov sibling on the SAME harmonic problem and
    agreed (NOT a problem mismatch — D2). Every other deterministic check passes on the
    real physics; CFL legitimately skips for a time-independent solver.
    """
    _entry, _ledger = _run_autonomous_cycle(tmp_path, "auto-val", "approve")

    validation = _load_validation(tmp_path / "auto-val")
    assert validation.overall_verdict == "pass"

    outcomes = {
        o.check_id.value: o for o in validation.per_check_outcomes if o.check_id is not None
    }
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
    for check_id, outcome in outcomes.items():
        assert outcome.passed, f"autonomous physics check {check_id} unexpectedly failed"

    # D1: the statistical check graded a real per-seed ensemble >= the quantum-1d
    # min_seeds (3), so it never failed `insufficient_seeds`.
    statistical = outcomes["statistical"]
    seed_count = statistical.details.get("seed_count")
    assert isinstance(seed_count, int) and seed_count >= 3, (
        f"statistical check graded a {seed_count}-seed ensemble; expected >= min_seeds=3"
    )

    # D2: the cross-simulator check ran the REAL Numerov sibling on the SAME harmonic
    # problem and agreed (not its infinite-square-well default).
    comparison = validation.cross_sim_comparison
    assert comparison is not None
    assert comparison.secondary_simulator_id == NUMEROV_SIMULATOR
    assert comparison.agreement is True


def test_autonomous_terminal_entry_has_real_uncertainty_over_true_e0(tmp_path: Path) -> None:
    """The autonomous passed entry carries a REAL CI over the true E0 ~ 0.5.

    The UncertaintyBlock is the spec-009 statistical check's pre-registered-metric CI:
    the metric is `ground_state_energy`, the point estimate is the real computed
    E0 ~ 0.5 (FD grid-limited to ~1e-4), and the CI brackets it — the autonomously
    designed experiment produced a real, defensible measurement.
    """
    entry, _ledger = _run_autonomous_cycle(tmp_path, "auto-unc", "approve")

    uncertainty = entry.uncertainty
    assert uncertainty.metric_name == GROUND_STATE_ENERGY
    assert abs(uncertainty.point_estimate - 0.5) < 1.0e-3
    assert uncertainty.ci_lower <= uncertainty.point_estimate <= uncertainty.ci_upper
    assert uncertainty.ci_method in ("bootstrap", "t_interval")


def _load_validation(cycle_dir: Path) -> ValidationResult:
    """Load the single ValidationResult persisted in a cycle's artifacts dir."""
    import json

    from factory.artifacts import load_artifact_verified

    artifacts_dir = cycle_dir / "artifacts"
    matches = [
        p
        for p in artifacts_dir.glob("*.json")
        if p.name != "INDEX.json"
        and json.loads(p.read_text(encoding="utf-8")).get("artifact_type") == "ValidationResult"
    ]
    assert len(matches) == 1, f"expected exactly one ValidationResult under {artifacts_dir}"
    return load_artifact_verified(matches[0], ValidationResult)
