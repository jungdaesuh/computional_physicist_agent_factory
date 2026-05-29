# test_autonomous_negative_finding.py — the FULLY-AUTONOMOUS negative-finding proof.
#
# The sibling positive proof (test_autonomous_positive_finding.py) drives the UNMODIFIED
# `build_live_dispatchers` G0->G6 path to a real positive finding on the harmonic
# oscillator (E0 = 0.5, consistent with the canonical `falsifiable_claim`). THIS test
# proves the SAME autonomous path autonomously FALSIFIES a WRONG-CLAIM hypothesis and
# INTERNALLY PUBLISHES the negative result (SPEC principle 7) — the path the two landed
# W9 siblings (the `falsifiable_claim` artifact field + the validation claim-falsification)
# plus this wave's gate-route fix (G4 fail -> G5 -> terminate_falsified) make real.
#
# THE WRONG CLAIM (a genuine acceptance-vs-claim FALSIFICATION the real portfolio catches):
# C1 mints `HypothesisSpec.falsifiable_claim` from the canonical control problem for
# (quantum-1d, ground_state_energy). The harmonic well's exactly-solvable answer is
# E0 = 0.5; the real FD eigensolver computes ~0.5. If the hypothesis instead CLAIMS a
# contradicted value (here 0.9), the spec-009 statistical check compares the measured
# ~0.5 against the claimed 0.9 (the `equals` predicate within tolerance) and FALSIFIES the
# cycle — exactly how a wrong parameterized hypothesis is autonomously killed. We exercise
# that by patching ONLY the canonical registry value the hypothesis asserts (the SSOT
# physics fact under test); every gate body is the unmodified live `build_live_dispatchers`
# path — the real C1 mint, the real G2.5 design (which stamps the SOLVABLE harmonic
# control_parameters, so the experiment is real and runnable), the real G4 nine-check
# portfolio that grades the run, and the real G5 Writer that authors the negative report.
#
# Nothing is faked: the FD solver runs its real numerics and computes the true E0 ~ 0.5;
# the falsification is the portfolio honestly refuting the CLAIMED 0.9. This is the claim
# seam the old `tests/integration/_e2e_factory.py` header flagged as MISSING (a
# HypothesisSpec's asserted value never reaching the portfolio) — now landed.

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.artifacts import (
    EvidenceResult,
    HypothesisSpec,
    RunReport,
    ValidationResult,
    load_artifact_verified,
)
from factory.state_machine import gates as gates_module
from factory.state_machine.gates import ControlProblem
from factory.state_machine.types import TerminalState
from tests.integration._e2e_factory import (
    GROUND_STATE_ENERGY,
    QUANTUM_DOMAIN,
    autonomous_dispatchers,
    build_machine,
    write_g6_decision,
)

# The seed query the live G1 metric resolver maps (within the quantum-1d scope) to the
# `ground_state_energy` observable the FD/Numerov pair both compute.
_SEED_QUERY = "quantum harmonic oscillator ground state energy at omega=1"

# A contradicted claimed value for the harmonic E0 (the true value is 0.5). The real FD
# solver computes ~0.5, so a claim of 0.9 (within the canonical 1e-3 tolerance) is a clean
# acceptance-vs-claim falsification — NOT a physics/harness error.
_WRONG_CLAIMED_E0 = 0.9


# Every test in this module drives the wrong-claim registry (the side-effect-only
# fixture below); apply it module-wide so each test reads top-to-bottom without an
# unused fixture argument.
pytestmark = pytest.mark.usefixtures("wrong_claim_registry")


@pytest.fixture
def wrong_claim_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch the canonical control problem so its claimed E0 is CONTRADICTED (0.9).

    The control PARAMETERS are unchanged (the solvable harmonic well, so the experiment
    is real and the FD solver still computes the true ~0.5); only the canonical
    `claimed_value` is wrong. This models a hypothesis that asserts a wrong value for a
    real, runnable problem — the SCIENCE under test — driving the UNMODIFIED autonomous
    dispatchers (no thin per-test gate body) through a genuine claim falsification.
    """
    patched = dict(gates_module._CONTROL_PROBLEMS)  # noqa: SLF001 — patch the SSOT registry
    canonical = patched[(QUANTUM_DOMAIN, GROUND_STATE_ENERGY)]
    patched[(QUANTUM_DOMAIN, GROUND_STATE_ENERGY)] = ControlProblem(
        control_parameters=canonical.control_parameters,
        claimed_value=_WRONG_CLAIMED_E0,
        tolerance=canonical.tolerance,
        direction=canonical.direction,
    )
    monkeypatch.setattr(gates_module, "_CONTROL_PROBLEMS", patched)


def _run_autonomous_cycle(tmp_path: Path, cycle_id: str):  # type: ignore[no-untyped-def]
    """Drive the FULLY-AUTONOMOUS build_live_dispatchers cycle to its terminal.

    The dispatch map is the UNMODIFIED `build_live_dispatchers` output (every gate body is
    the real live body) over the real collaborators — the only mocked surface is the LLM
    (council MockClient + genver mock mode + the offline fixture writer). The operator
    signs a G6 approval so the negative terminal is the PORTFOLIO's verdict, not a withheld
    signature (a falsified cycle never reaches G6 anyway: G4 fail routes through G5 to
    terminate_falsified).
    """
    dispatchers = autonomous_dispatchers(tmp_path, _SEED_QUERY)
    machine, gap, ledger = build_machine(
        tmp_path, cycle_id, _SEED_QUERY, dispatchers=dispatchers
    )
    write_g6_decision(tmp_path, cycle_id, "approve")
    entry = machine.run_cycle(gap)
    return entry, ledger


def test_autonomous_wrong_claim_terminates_falsified(
    tmp_path: Path,
) -> None:
    """The autonomous path FALSIFIES a wrong-claim hypothesis (`terminate_falsified`).

    THE AUTONOMOUS NEGATIVE PROOF: C1 mints the (wrong) `falsifiable_claim` and the
    solvable `control_parameters`; the real G2.5 designs a runnable experiment; the real
    G4 portfolio runs the FD solver (computes the true ~0.5) and the statistical check
    FALSIFIES it against the claimed 0.9. No thin per-test gate body — the production
    dispatchers kill the wrong claim on their own.
    """
    entry, _ledger = _run_autonomous_cycle(tmp_path, "auto-neg")

    assert entry.terminal_state == TerminalState.FALSIFIED.value
    assert entry.result is EvidenceResult.FALSIFIED


def test_autonomous_wrong_claim_publishes_negative_run_report(
    tmp_path: Path,
) -> None:
    """The falsified autonomous cycle INTERNALLY PUBLISHES a negative-result RunReport.

    Principle 7: a falsified cycle is not a crash and not a silent drop — the re-routed
    G4 fail -> G5 path runs the spec-011 Writer, which emits a RunReport carrying the
    mandatory `negative_result` (Negative-Result Discussion) section. The terminal
    EvidenceLedgerEntry links that report by hash. The report is INTERNALLY published
    (persisted + linked) but NOT externally released (no G6 external gate is reached).
    """
    entry, _ledger = _run_autonomous_cycle(tmp_path, "auto-neg-report")

    # A negative RunReport exists on disk and carries the Negative-Result Discussion.
    report = _load_only(tmp_path / "auto-neg-report", "RunReport", RunReport)
    assert any(s.kind == "negative_result" for s in report.section_index), (
        "the falsified cycle's RunReport is missing its mandatory Negative-Result Discussion"
    )
    # The terminal entry links the published report by hash (internal publication).
    assert entry.run_report_hash == report.provenance_hash


def test_autonomous_wrong_claim_falsification_is_the_claim_check(
    tmp_path: Path,
) -> None:
    """The FAIL is the acceptance-vs-claim check refuting the wrong value, not a crash.

    Asserts the falsification is the spec-009 statistical check's claim comparison: the
    measured point estimate is the true ~0.5 while the claimed value is 0.9, so the claim
    is `claim_falsified`. Every canonical check ran (a complete nine-check portfolio); the
    one that failed failed because the measurement HONESTLY contradicts the claim.
    """
    _entry, _ledger = _run_autonomous_cycle(tmp_path, "auto-neg-physics")

    validation = _load_only(tmp_path / "auto-neg-physics", "ValidationResult", ValidationResult)
    assert validation.overall_verdict == "fail"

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
    statistical = outcomes["statistical"]
    assert statistical.passed is False
    assert statistical.details.get("reason") == "claim_falsified"
    assert statistical.details.get("claimed_value") == _WRONG_CLAIMED_E0
    # The measured value is the true ~0.5, contradicting the claimed 0.9.
    measured = statistical.details.get("claim_measured_value")
    assert isinstance(measured, float) and abs(measured - 0.5) < 1.0e-3


def test_autonomous_wrong_claim_carries_minted_claim_and_control_parameters(
    tmp_path: Path,
) -> None:
    """C1 autonomously minted the (wrong) claim AND the solvable control_parameters.

    Proves deliverables 1+2 on the production path: the HypothesisSpec carries the
    machine-checkable `falsifiable_claim` (the SCIENCE under test) on `ground_state_energy`
    AND the harmonic `control_parameters` that pose the real, runnable experiment — both
    minted by the live G1, with no test-injected gate body.
    """
    _entry, _ledger = _run_autonomous_cycle(tmp_path, "auto-neg-spec")

    # G2's qualified re-stamp emits a second HypothesisSpec (same claim, qualified_track
    # flipped), so EVERY minted spec must carry the autonomous claim + control_parameters.
    specs = _load_all(tmp_path / "auto-neg-spec", "HypothesisSpec", HypothesisSpec)
    assert specs, "no HypothesisSpec was minted"
    for hypothesis in specs:
        claim = hypothesis.falsifiable_claim
        assert claim is not None
        assert claim.metric == GROUND_STATE_ENERGY
        assert claim.claimed_value == _WRONG_CLAIMED_E0
        # The control_parameters pose the SOLVABLE harmonic well (omega=1) — a real run.
        assert hypothesis.control_parameters.get("potential") == "harmonic"
        assert hypothesis.control_parameters.get("omega") == 1.0


def test_autonomous_falsified_entry_is_durable_with_provenance(
    tmp_path: Path,
) -> None:
    """The falsified finding is inserted into the Ledger with real provenance (P7 + P8).

    The negative result is internally published: a durable EvidenceLedgerEntry keyed by the
    cycle's hypothesis id, recoverable on the next G0 re-entry, carrying the REAL
    ProvenanceBlock the spec-009 portfolio assembled from the run (code/env hashes are not
    the zeroed placeholder) and linking the negative RunReport.
    """
    entry, ledger = _run_autonomous_cycle(tmp_path, "auto-neg-durable")

    priors = ledger.get_by_id(entry.hypothesis_id)
    assert any(e.provenance_hash == entry.provenance_hash for e in priors)
    assert all(e.result is EvidenceResult.FALSIFIED for e in priors)
    assert entry.run_report_hash is not None
    assert entry.provenance.code_hash != "0" * 64
    assert entry.provenance.env_hash != "0" * 64


def _load_only(cycle_dir: Path, artifact_type: str, model):  # type: ignore[no-untyped-def]
    """Load the single artifact of a given type from a cycle's artifacts dir."""
    matches = _load_all(cycle_dir, artifact_type, model)
    assert len(matches) == 1, (
        f"expected exactly one {artifact_type} under {cycle_dir / 'artifacts'}"
    )
    return matches[0]


def _load_all(cycle_dir: Path, artifact_type: str, model):  # type: ignore[no-untyped-def]
    """Load every artifact of a given type from a cycle's artifacts dir (verified)."""
    artifacts_dir = cycle_dir / "artifacts"
    return [
        load_artifact_verified(p, model)
        for p in artifacts_dir.glob("*.json")
        if p.name != "INDEX.json"
        and json.loads(p.read_text(encoding="utf-8")).get("artifact_type") == artifact_type
    ]
