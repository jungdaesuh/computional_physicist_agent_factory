# test_negative_result_published.py — Principle 7: negative results are first-class.
#
# SPEC principle 7 + §5.4: a falsified hypothesis is not a crash and not a silent
# drop — it is an internally-published RunReport (carrying a Negative-Result
# Discussion) plus a durable EvidenceLedgerEntry with provenance. This drives a REAL
# G0->G6 cycle on a WRONG-CLAIM hypothesis through the production validation portfolio
# to `terminate_falsified` and asserts the factory treats the negative result as a
# first-class durable output, recoverable on the next G0 re-entry.
#
# THE WRONG CLAIM (a genuine acceptance-vs-claim FALSIFICATION the real portfolio
# catches): C1 mints `HypothesisSpec.falsifiable_claim` from the canonical control
# problem for (quantum-1d, ground_state_energy). The harmonic well's exactly-solvable
# answer is E0 = 0.5, and the real FD eigensolver computes ~0.5 — but the canonical
# `claimed_value` here is patched to a CONTRADICTED 0.9, so the spec-009 statistical
# check compares the measured ~0.5 against the claimed 0.9 (the `equals` predicate
# within the canonical tolerance) and FALSIFIES the cycle on `claim_falsified`. The
# control PARAMETERS are unchanged (the solvable omega=1 well), so the experiment is
# real and runnable; only the asserted value is wrong — exactly how a wrong parameterized
# hypothesis is autonomously killed. Nothing is faked: the FD solver runs its real
# numerics and the falsification is the portfolio honestly refuting the CLAIMED 0.9.
#
# THE AUTONOMOUS PATH (no thin per-test gate body): this drives the UNMODIFIED
# `build_live_dispatchers` map (via `autonomous_dispatchers`) — the real C1 mint, the
# real G2.5 design (which stamps the SOLVABLE harmonic control_parameters), the real G4
# nine-check portfolio that grades the run, and (because `gate_routes.yaml` routes
# `G4: fail -> G5 -> terminate_falsified`) the real G5 Writer that authors the negative
# report before the terminal. The falsifiable claim now flows hypothesis -> design ->
# portfolio, so the autonomous path falsifies a contradicted value ON ITS OWN — the
# old omega=25 physical-inconsistency trick (and its thin G2.5 dispatcher) is gone.
# `factory/state_machine/tests/test_autonomous_negative_finding.py` is the sibling proof
# of the same wrong-claim path at the state_machine layer.

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.artifacts import (
    EvidenceLedgerEntry,
    EvidenceResult,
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

_SEED_QUERY = "quantum harmonic oscillator ground state energy at omega=1"

# A contradicted claimed value for the harmonic E0 (the true value is 0.5). The real FD
# solver computes ~0.5, so a claim of 0.9 (outside the canonical 1e-3 tolerance) is a
# clean acceptance-vs-claim falsification — NOT a physics/harness error.
_WRONG_CLAIMED_E0 = 0.9


# Every test in this module drives the wrong-claim registry; apply it module-wide so
# each test reads top-to-bottom without an unused fixture argument.
pytestmark = pytest.mark.usefixtures("wrong_claim_registry")


@pytest.fixture
def wrong_claim_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch the canonical control problem so its claimed E0 is CONTRADICTED (0.9).

    The control PARAMETERS are unchanged (the solvable harmonic well, so the experiment
    is real and the FD solver still computes the true ~0.5); only the canonical
    `claimed_value` is wrong. This models a hypothesis that asserts a wrong value for a
    real, runnable problem — driving the UNMODIFIED autonomous dispatchers (no thin
    per-test gate body) through a genuine claim falsification.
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


def _run_falsifying_cycle(tmp_path: Path, cycle_id: str):  # type: ignore[no-untyped-def]
    """Drive the UNMODIFIED autonomous path to its honest negative terminal.

    The dispatch map is the unmodified `build_live_dispatchers` output (every gate body
    is the real live body) over the real collaborators — the only mocked surface is the
    LLM (council MockClient + genver mock mode + the offline fixture Writer). A G6
    approval is signed so the ONLY thing that could keep the cycle from publishing
    externally is the falsification itself — proving the falsified terminal is the
    portfolio's verdict, not a withheld human signature. (A falsified cycle never reaches
    G6 anyway: G4 fail routes through G5 to terminate_falsified.)
    """
    dispatchers = autonomous_dispatchers(tmp_path, _SEED_QUERY)
    machine, gap, ledger = build_machine(
        tmp_path, cycle_id, _SEED_QUERY, dispatchers=dispatchers
    )
    write_g6_decision(tmp_path, cycle_id, "approve")
    entry = machine.run_cycle(gap)
    return entry, ledger


def test_false_hypothesis_terminates_falsified(tmp_path: Path) -> None:
    """A wrong-claim hypothesis reaches `terminate_falsified` / `EvidenceResult.falsified`.

    THE NEGATIVE-RESULT PROOF: the real autonomous path mints the (wrong) falsifiable
    claim, designs the solvable experiment, and the real validation portfolio refutes the
    run on its own (the spec-009 statistical check measures the true ~0.5 and falsifies it
    against the claimed 0.9), so the cycle terminates at the negative terminal — not a
    crash, not an `inconclusive` "could not run", but an honest falsification of a real
    claim.
    """
    entry, _ledger = _run_falsifying_cycle(tmp_path, "neg-term")

    assert entry.terminal_state == TerminalState.FALSIFIED.value
    assert entry.result is EvidenceResult.FALSIFIED


def test_falsified_finding_is_published_internally_not_silently_dropped(tmp_path: Path) -> None:
    """The falsified finding is a first-class internal output, not a crash or a no-op.

    Principle 7: the negative result MUST be recorded. The MANIFEST records the full
    gate walk ending in a real G4 `fail`, and the terminal `EvidenceLedgerEntry` is
    persisted to disk with `terminal_state=terminate_falsified` — the finding is durably
    published internally, exactly like a positive one (it just was not approved for
    external release, which a falsification never is).
    """
    entry, _ledger = _run_falsifying_cycle(tmp_path, "neg-pub")

    manifest = json.loads((tmp_path / "neg-pub" / "MANIFEST.json").read_text(encoding="utf-8"))
    g4 = next(r for r in manifest["gate_sequence"] if r["gate"] == "G4")
    assert g4["outcome"] == "fail"
    assert manifest["terminal_state"] == TerminalState.FALSIFIED.value
    # The terminal entry is on disk as a first-class artifact (internal publication).
    persisted = _load_only(tmp_path / "neg-pub", "EvidenceLedgerEntry", EvidenceLedgerEntry)
    assert persisted.provenance_hash == entry.provenance_hash
    assert persisted.result is EvidenceResult.FALSIFIED


def test_falsified_cycle_publishes_negative_result_run_report(tmp_path: Path) -> None:
    """A falsified cycle INTERNALLY PUBLISHES a negative-result RunReport (principle 7).

    `gate_routes.yaml` routes `G4: fail -> G5 -> terminate_falsified`, so the falsified
    cycle runs the spec-011 Writer (the only Writer gate) before its terminal. The Writer
    emits a RunReport carrying the mandatory `negative_result` (Negative-Result Discussion)
    section — the anti-p-hacking invariant (SPEC §3.1 / canonical-E2E req 17) — and the
    terminal EvidenceLedgerEntry links it by hash. The report is INTERNALLY published
    (persisted + linked), NOT externally released (the falsified cycle never reaches the G6
    external gate). This is the principle-7 assertion the prior wave had to pin as a GAP;
    on the autonomous path it now PASSES.
    """
    entry, _ledger = _run_falsifying_cycle(tmp_path, "neg-report")

    report = _load_only(tmp_path / "neg-report", "RunReport", RunReport)
    assert any(s.kind == "negative_result" for s in report.section_index), (
        "the falsified cycle's RunReport is missing its mandatory Negative-Result Discussion"
    )
    # The terminal entry links the published negative report by hash (internal publication).
    assert entry.run_report_hash == report.provenance_hash


def test_falsified_entry_is_durable_in_ledger_with_provenance(tmp_path: Path) -> None:
    """The falsified finding is inserted into the Ledger with real provenance (P7 + P8).

    The negative result is internally published: a durable EvidenceLedgerEntry keyed by
    the cycle's hypothesis id, recoverable on the next G0 re-entry, carrying a real
    ProvenanceBlock (the spec-009 portfolio assembled it from the real run — code/env/
    input/simulator hashes are not the zeroed placeholder) and linking the negative
    RunReport. Negative findings persist exactly like positive ones.
    """
    entry, ledger = _run_falsifying_cycle(tmp_path, "neg-durable")

    priors = ledger.get_by_id(entry.hypothesis_id)
    assert any(e.provenance_hash == entry.provenance_hash for e in priors)
    assert all(e.result is EvidenceResult.FALSIFIED for e in priors)
    assert entry.run_report_hash is not None
    # Real provenance from the run (not the zeroed code/env placeholder).
    assert entry.provenance.code_hash != "0" * 64
    assert entry.provenance.env_hash != "0" * 64


def test_falsification_is_the_claim_check_not_a_harness_error(tmp_path: Path) -> None:
    """The FAIL is the acceptance-vs-claim check refuting the wrong value, not a crash.

    Asserts the falsification is the spec-009 statistical check's claim comparison over a
    COMPLETE nine-check portfolio: the measured point estimate is the true ~0.5 while the
    claimed value is 0.9, so the claim is `claim_falsified`. This is the difference between
    an honest negative result and a swallowed execution error — every canonical check ran,
    and the one that failed failed because the measurement HONESTLY contradicts the claim.
    """
    _entry, _ledger = _run_falsifying_cycle(tmp_path, "neg-physics")

    validation = _load_only(tmp_path / "neg-physics", "ValidationResult", ValidationResult)
    assert validation.overall_verdict == "fail"

    outcomes = {
        o.check_id.value: o for o in validation.per_check_outcomes if o.check_id is not None
    }
    # The complete nine-check portfolio ran (a missing check would itself be a FAIL).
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
    # The statistical check failed BECAUSE the measurement contradicts the claimed value.
    statistical = outcomes["statistical"]
    assert statistical.passed is False
    assert statistical.details.get("reason") == "claim_falsified"
    assert statistical.details.get("claimed_value") == _WRONG_CLAIMED_E0
    # The measured value is the true ~0.5, contradicting the claimed 0.9.
    measured = statistical.details.get("claim_measured_value")
    assert isinstance(measured, float) and abs(measured - 0.5) < 1.0e-3


# ==========================================================================
# Helpers
# ==========================================================================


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
