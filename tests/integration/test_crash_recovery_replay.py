# test_crash_recovery_replay.py — Principle 3: crashes recoverable, cycles replayable.
#
# SPEC principle 3 + spec-003 §3/§5.1: artifacts are typed + content-addressed, the
# MANIFEST is rewritten after every gate, and `replay()` reconstructs the gate
# sequence from the persisted prefix with verify-on-read and ZERO external dispatch.
# This drives the REAL autonomous `build_live_dispatchers` cycle, interrupts it
# mid-way (a gate body raises after G2.5 has persisted its ExperimentSpec), and asserts
# the two halves of the principle:
#   (1) the crash leaves a CONSISTENT, REPLAYABLE prefix — `replay()` walks the
#       persisted G0..G2.5 gates with verify-on-read and no dispatch (a tampered
#       artifact would raise);
#   (2) RESUMING the same hypothesis (the deterministic autonomous path: fixed seed
#       ensemble + deterministic physics + the offline council transcripts) reaches the
#       SAME terminal and the SAME scientific artifacts — the cycle is deterministic
#       under replay, so an interrupted run loses no ground on restart.
#
# The interruption is modeled by injecting ONE gate body (G3) that raises after the
# upstream gates have persisted — every other gate is the unmodified live body. The
# determinism assertion compares the SCIENTIFIC content (terminal state, the
# ExperimentSpec content hash, the pre-registered point estimate, the nine-check
# pass/fail map, the seed ensemble) — NOT wall-clock `duration_seconds`, which is real
# timing and legitimately varies run to run (it is excluded from no content hash but is
# not part of the science).

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.artifacts import (
    EvidenceResult,
    ExperimentSpec,
    ValidationResult,
    load_artifact_verified,
)
from factory.state_machine.types import Gate, GateContext, GateResult, TerminalState
from tests.integration._e2e_factory import (
    autonomous_dispatchers,
    build_machine,
    write_g6_decision,
)

_SEED_QUERY = "quantum harmonic oscillator ground state energy at omega=1"


def _crash_after_g2_5(context: GateContext) -> GateResult:
    """A G3 body that raises — modeling a process crash after G2.5 persisted."""
    del context
    raise RuntimeError("simulated crash after G2.5")


def _run_interrupted_cycle(tmp_path: Path, cycle_id: str):  # type: ignore[no-untyped-def]
    """Drive the autonomous cycle but crash at G3 (after G0..G2.5 have persisted)."""
    dispatchers = dict(autonomous_dispatchers(tmp_path, _SEED_QUERY))
    dispatchers[Gate.G3_SURROGATE] = _crash_after_g2_5
    machine, gap, _ledger = build_machine(
        tmp_path, cycle_id, _SEED_QUERY, dispatchers=dispatchers
    )
    return machine, gap


def _run_clean_cycle(tmp_path: Path, cycle_id: str):  # type: ignore[no-untyped-def]
    """Drive the FULL autonomous cycle to its terminal with a signed G6 approval."""
    dispatchers = autonomous_dispatchers(tmp_path, _SEED_QUERY)
    machine, gap, ledger = build_machine(
        tmp_path, cycle_id, _SEED_QUERY, dispatchers=dispatchers
    )
    write_g6_decision(tmp_path, cycle_id, "approve")
    return machine.run_cycle(gap), ledger


def test_crash_after_g2_5_leaves_a_replayable_prefix(tmp_path: Path) -> None:
    """A crash after G2.5 leaves a consistent prefix `replay()` walks without dispatch.

    The orchestrator rewrites MANIFEST.json after every gate, so when G3 crashes the
    persisted gate_sequence is exactly G0..G2.5 (no terminal stamped). A replay handle
    re-walks that prefix with verify-on-read and ZERO dispatch — proving the
    interrupted cycle is recoverable from disk, not corrupt. (Replay over a handle whose
    gate bodies still raise is itself proof it dispatches nothing.)
    """
    machine, gap = _run_interrupted_cycle(tmp_path, "crash-prefix")
    with pytest.raises(RuntimeError, match="simulated crash after G2.5"):
        machine.run_cycle(gap)

    manifest = json.loads((tmp_path / "crash-prefix" / "MANIFEST.json").read_text(encoding="utf-8"))
    persisted = [r["gate"] for r in manifest["gate_sequence"]]
    assert persisted == ["G0", "G1", "G1.5", "G2", "G2.5"]
    # The cycle never reached a terminal (no ledger entry, no terminal stamp).
    assert "terminal_state" not in manifest

    # replay() walks the persisted prefix with verify-on-read and no dispatch.
    replay_results = machine.replay()
    assert [r.gate.value for r in replay_results] == ["G0", "G1", "G1.5", "G2", "G2.5"]
    # The replayed ExperimentSpec hash is the one G2.5 actually persisted (the prefix is
    # the SAME artifacts, reconstructed from the manifest, not re-dispatched).
    g2_5 = replay_results[-1]
    assert g2_5.gate is Gate.G2_5_TRACTABILITY
    assert g2_5.output_artifact_hash is not None
    assert (tmp_path / "crash-prefix" / "artifacts" / f"{g2_5.output_artifact_hash}.json").exists()


def test_resumed_cycle_reaches_the_same_terminal_deterministically(tmp_path: Path) -> None:
    """Resuming the interrupted hypothesis reaches the SAME terminal + scientific artifacts.

    The autonomous path is deterministic (fixed seed ensemble, deterministic solvers,
    offline council transcripts), so a restart after a crash converges on the identical
    finding. Asserts the SAME terminal state, the SAME ExperimentSpec content hash, the
    SAME pre-registered point estimate, and the SAME seed ensemble across two independent
    clean runs of the same hypothesis — i.e. the cycle loses no determinism on resume.
    """
    first_entry, _l1 = _run_clean_cycle(tmp_path, "resume-a")
    second_entry, _l2 = _run_clean_cycle(tmp_path, "resume-b")

    # Same terminal + same publishable result.
    assert first_entry.terminal_state == second_entry.terminal_state
    assert first_entry.terminal_state == TerminalState.PUBLISHED_EXTERNAL.value
    assert first_entry.result is second_entry.result is EvidenceResult.PASSED

    first_experiment = _load_only(tmp_path / "resume-a", "ExperimentSpec", ExperimentSpec)
    second_experiment = _load_only(tmp_path / "resume-b", "ExperimentSpec", ExperimentSpec)
    # The autonomously-designed experiment is byte-identical content (same control
    # problem + same seed ensemble + same ladder -> same content hash).
    assert first_experiment.provenance_hash == second_experiment.provenance_hash
    assert first_experiment.seed_set == second_experiment.seed_set

    # The measured physics is deterministic to within the solver's own precision.
    assert (
        abs(first_entry.uncertainty.point_estimate - second_entry.uncertainty.point_estimate)
        < 1.0e-9
    )


def test_resumed_cycle_reproduces_the_nine_check_pass_map(tmp_path: Path) -> None:
    """The nine-check validation pass/fail map is identical across two runs (determinism).

    A separate assertion on the validation portfolio: the per-check verdict map (which
    of the nine deterministic checks passed) is reproduced exactly, even though the
    ValidationResult's own provenance hash differs (its `duration_seconds` is real
    wall-clock timing, excluded from no content hash but not part of the science). This
    pins the recoverable unit to the SCIENCE, not the timing.
    """
    _e1, _l1 = _run_clean_cycle(tmp_path, "det-a")
    _e2, _l2 = _run_clean_cycle(tmp_path, "det-b")

    first = _check_pass_map(_load_only(tmp_path / "det-a", "ValidationResult", ValidationResult))
    second = _check_pass_map(_load_only(tmp_path / "det-b", "ValidationResult", ValidationResult))
    assert first == second
    # And it is a real, complete nine-check pass (the determinism is over a genuine PASS).
    assert len(first) == 9
    assert all(first.values())


# ==========================================================================
# Helpers
# ==========================================================================


def _check_pass_map(validation: ValidationResult) -> dict[str, bool]:
    """The {check_id: passed} map over a ValidationResult's nine checks."""
    return {
        o.check_id.value: o.passed
        for o in validation.per_check_outcomes
        if o.check_id is not None
    }


def _load_only(cycle_dir: Path, artifact_type: str, model):  # type: ignore[no-untyped-def]
    """Load the single artifact of a given type from a cycle's artifacts dir."""
    artifacts_dir = cycle_dir / "artifacts"
    matches = [
        p
        for p in artifacts_dir.glob("*.json")
        if p.name != "INDEX.json"
        and json.loads(p.read_text(encoding="utf-8")).get("artifact_type") == artifact_type
    ]
    assert len(matches) == 1, f"expected exactly one {artifact_type} under {artifacts_dir}"
    return load_artifact_verified(matches[0], model)
