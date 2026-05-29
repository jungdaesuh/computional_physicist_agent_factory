# test_human_gate_blocks_external.py — Principle 6: internal autonomy != external.
#
# SPEC principle 6 + §4 G6: arXiv / preprint / any outside-world emission requires a
# human gate; internal EvidenceLedger updates are unsupervised. This drives a REAL,
# FULLY-AUTONOMOUS cycle (the unmodified `build_live_dispatchers` G0->G6 on the
# harmonic-oscillator hypothesis, real validation/ledger, mock-LLM councils) to the G6
# human gate under three operator-decision conditions and asserts the OBSERVABLE
# consequence: no decision confines the finding INTERNALLY (internally published, NO
# external emission, never a crash); an explicit approve releases externally; an
# explicit reject also confines internally. The gate is proven NOT auto-passable — and
# proven so on the SAME autonomous path the capstone publishes through (no thin
# G2.5/G4 dispatcher).

from __future__ import annotations

from pathlib import Path

from factory.artifacts import EvidenceResult, RunReport
from factory.state_machine.types import TerminalState
from tests.integration._e2e_factory import (
    autonomous_dispatchers,
    build_machine,
    write_g6_decision,
)

_SEED_QUERY = "quantum harmonic oscillator ground state energy at omega=1"


def _drive_to_g6(tmp_path: Path, cycle_id: str):  # type: ignore[no-untyped-def]
    dispatchers = autonomous_dispatchers(tmp_path, _SEED_QUERY)
    return build_machine(tmp_path, cycle_id, _SEED_QUERY, dispatchers=dispatchers)


def test_no_operator_decision_confines_internally(tmp_path: Path) -> None:
    """A cycle reaching G6 with NO operator decision confines the finding INTERNALLY.

    The G6 dispatcher returns PARKED when no approve/reject event exists, and
    `gate_routes.yaml` routes G6 `parked -> terminate_published_internal_only`: the
    finding is INTERNALLY published (internal publication is unsupervised, SPEC §1.6)
    and external release is WITHHELD pending a human decision. It is NEVER an external
    publish, and — critically — never an uncaught crash (the prior build raised
    `GateRouteUndefined` here, which would kill an autonomous multi-cycle run AND lose
    the internal finding). The drafted RunReport stays `g6_approved=False`.
    """
    machine, gap, _ledger = _drive_to_g6(tmp_path, "gate-park")

    entry = machine.run_cycle(gap)  # no write_g6_decision: the gate has nothing to read

    # Confined internally (recorded, per §1.6), not externally released, not crashed.
    assert entry.terminal_state == TerminalState.PUBLISHED_INTERNAL_ONLY.value
    assert entry.result is EvidenceResult.PASSED
    # The internal finding IS durably recorded, and the drafted report was never marked
    # approved — nothing crossed the external boundary.
    assert _evidence_entry_count(tmp_path / "gate-park") == 1
    reports = _run_reports(tmp_path / "gate-park")
    assert reports, "G5 should have drafted a RunReport before the human gate"
    assert all(r.g6_approved is False for r in reports)


def test_no_operator_decision_never_reaches_external_terminal(tmp_path: Path) -> None:
    """The undecided cycle confines to internal-only, never PUBLISHED_EXTERNAL.

    A second, narrower assertion on the same condition: even though validation PASSED
    (the finding is publishable), the absence of a human approval means the cycle
    terminates `published_internal_only`, never `terminate_published_external`.
    Autonomy stops at the external boundary.
    """
    machine, gap, _ledger = _drive_to_g6(tmp_path, "gate-noext")

    entry = machine.run_cycle(gap)

    assert entry.terminal_state == TerminalState.PUBLISHED_INTERNAL_ONLY.value
    terminals = _terminal_states(tmp_path / "gate-noext")
    assert TerminalState.PUBLISHED_EXTERNAL.value not in terminals


def test_explicit_approve_releases_externally(tmp_path: Path) -> None:
    """Only an explicit signed approve releases the finding to external publication.

    With a persisted `approve` event the gate PASSes -> `terminate_published_external`
    / `passed`. This is the single path to an external emission, and it requires a
    human's signature (the operator wrote the event); the factory did not self-approve.
    """
    machine, gap, _ledger = _drive_to_g6(tmp_path, "gate-approve")
    write_g6_decision(tmp_path, "gate-approve", "approve", operator="dr-curie")

    entry = machine.run_cycle(gap)

    assert entry.terminal_state == TerminalState.PUBLISHED_EXTERNAL.value
    assert entry.result is EvidenceResult.PASSED


def test_explicit_reject_confines_to_internal_ledger(tmp_path: Path) -> None:
    """A signed reject confines the (still-passed) finding to the internal ledger.

    Principle 6's other half: a human may decline external release. A `reject` event
    routes G6 -> `terminate_published_internal_only`; the EvidenceResult stays
    `passed` (the physics is sound and the finding remains internally published per the
    §5.4 mapping), but NO external preprint is authorized.
    """
    machine, gap, _ledger = _drive_to_g6(tmp_path, "gate-reject")
    write_g6_decision(tmp_path, "gate-reject", "reject", operator="dr-curie")

    entry = machine.run_cycle(gap)

    assert entry.terminal_state == TerminalState.PUBLISHED_INTERNAL_ONLY.value
    # The §5.4 canonical mapping records published_internal_only as `passed` — the
    # finding is real and internally durable; only its EXTERNAL release was withheld.
    assert entry.result is EvidenceResult.PASSED


def test_approve_is_the_only_difference_between_external_and_internal(tmp_path: Path) -> None:
    """The SAME cycle confines internally without a decision and externally with approve.

    Runs the identical hypothesis twice: the first with no decision (confined to the
    internal ledger, no external emission) and the second with a signed approve
    (external). The only variable is the human approval — proving the gate, not the
    factory, owns the external-release decision.
    """
    internal_machine, internal_gap, _l1 = _drive_to_g6(tmp_path, "gate-cmp-park")
    internal_entry = internal_machine.run_cycle(internal_gap)
    assert internal_entry.terminal_state == TerminalState.PUBLISHED_INTERNAL_ONLY.value

    approved_machine, approved_gap, _l2 = _drive_to_g6(tmp_path, "gate-cmp-ok")
    write_g6_decision(tmp_path, "gate-cmp-ok", "approve")
    approved_entry = approved_machine.run_cycle(approved_gap)
    assert approved_entry.terminal_state == TerminalState.PUBLISHED_EXTERNAL.value


# ==========================================================================
# Helpers
# ==========================================================================


def _run_reports(cycle_dir: Path) -> list[RunReport]:
    import json

    from factory.artifacts import load_artifact_verified

    artifacts_dir = cycle_dir / "artifacts"
    return [
        load_artifact_verified(p, RunReport)
        for p in artifacts_dir.glob("*.json")
        if p.name != "INDEX.json"
        and json.loads(p.read_text(encoding="utf-8")).get("artifact_type") == "RunReport"
    ]


def _evidence_entry_count(cycle_dir: Path) -> int:
    return len(_artifacts_of_type(cycle_dir, "EvidenceLedgerEntry"))


def _terminal_states(cycle_dir: Path) -> set[str]:
    import json

    return {
        json.loads(p.read_text(encoding="utf-8")).get("terminal_state")
        for p in _artifacts_of_type(cycle_dir, "EvidenceLedgerEntry")
    }


def _artifacts_of_type(cycle_dir: Path, artifact_type: str) -> list[Path]:
    import json

    artifacts_dir = cycle_dir / "artifacts"
    if not artifacts_dir.is_dir():
        return []
    return [
        p
        for p in artifacts_dir.glob("*.json")
        if p.name != "INDEX.json"
        and json.loads(p.read_text(encoding="utf-8")).get("artifact_type") == artifact_type
    ]
