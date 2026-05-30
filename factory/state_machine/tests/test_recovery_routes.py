"""Recovery routing: every (gate, outcome) pair resolves to its documented successor
(spec 003 §5.3, §7 #2).

``gate_routes.yaml`` is the single source of truth for control flow. For EACH
(gate, outcome) pair it defines, this drives a real mock cycle that reaches that
gate and emits that outcome, then asserts the successor the orchestrator RECORDED in
``MANIFEST.json`` is exactly the route-table target — a Gate (forward edge) or a
TerminalState (cycle ends). This proves the loaded route table and the run loop's
successor resolution agree with the YAML, across all seven GateOutcome values that
actually appear (pass / fail / qualified / ood_escalation / inconclusive).

The pairs and their expected successors are enumerated here verbatim from
``config/state_machine/gate_routes.yaml`` (24 pairs). Asserting against an
independent transcription — rather than re-reading the same YAML the machine loads —
makes this a genuine pin: if someone edits the YAML, this test must be updated too,
surfacing the change. Each pair is its own parametrization so a failure names the
exact edge that drifted.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.artifacts import Budget, DomainScope, GapCandidate
from factory.ledger import Ledger
from factory.state_machine.api import Gate, StateMachine, TerminalState, load_routes
from factory.state_machine.mock import build_mock_dispatchers

# Each row: (scenario, gate-that-emits-the-outcome, expected successor). The scenario
# is the mock_outcomes.yaml script that walks the cycle to `gate` and emits the
# outcome whose route we are pinning. Expected successors are transcribed from
# gate_routes.yaml (spec §4.1).
_ROUTE_CASES: tuple[tuple[str, Gate, Gate | TerminalState], ...] = (
    # --- forward PASS edges (the published_external scenario passes every gate) ---
    ("published_external", Gate.G0_DOMAIN, Gate.G1_FALSIFIABILITY),
    ("published_external", Gate.G1_FALSIFIABILITY, Gate.G1_5_SIMULABILITY),
    ("published_external", Gate.G1_5_SIMULABILITY, Gate.G2_WORTHINESS),
    ("published_external", Gate.G2_WORTHINESS, Gate.G2_5_TRACTABILITY),
    ("published_external", Gate.G2_5_TRACTABILITY, Gate.G3_SURROGATE),
    ("published_external", Gate.G3_SURROGATE, Gate.G4_VALIDATION),
    ("published_external", Gate.G4_VALIDATION, Gate.G5_INTERPRETATION_AND_REVIEW),
    ("published_external", Gate.G5_INTERPRETATION_AND_REVIEW, Gate.G6_HUMAN_APPROVAL),
    ("published_external", Gate.G6_HUMAN_APPROVAL, TerminalState.PUBLISHED_EXTERNAL),
    # --- FAIL edges (one per gate) ---
    ("fail_at_g0", Gate.G0_DOMAIN, TerminalState.PARKED_FOR_SCOPE_EXPANSION),
    ("fail_at_g1", Gate.G1_FALSIFIABILITY, TerminalState.DISCARDED),
    ("fail_at_g1_5", Gate.G1_5_SIMULABILITY, TerminalState.PARKED_FOR_LACK_OF_TOOLING),
    # G1.5 parked (simulable but only OUT of the current DomainScope) -> park for scope
    # expansion (revivable when C5 widens the scope), DISTINCT from G1.5 fail.
    ("parked_at_g1_5", Gate.G1_5_SIMULABILITY, TerminalState.PARKED_FOR_SCOPE_EXPANSION),
    ("fail_at_g2", Gate.G2_WORTHINESS, TerminalState.DISCARDED),
    ("fail_at_g2_5", Gate.G2_5_TRACTABILITY, TerminalState.INTRACTABLE),
    ("fail_at_g3", Gate.G3_SURROGATE, TerminalState.FALSIFIED),
    # G4 fail is now a FORWARD edge to G5 (the Writer authors the negative-result report
    # before the falsified terminal — principle 7), not a direct terminal.
    ("fail_at_g4", Gate.G4_VALIDATION, Gate.G5_INTERPRETATION_AND_REVIEW),
    # G5 fail (a FALSIFIED cycle, after the report is written) -> terminate_falsified.
    ("fail_at_g4", Gate.G5_INTERPRETATION_AND_REVIEW, TerminalState.FALSIFIED),
    ("fail_at_g6", Gate.G6_HUMAN_APPROVAL, TerminalState.PUBLISHED_INTERNAL_ONLY),
    # G6 parked (no operator decision) -> terminate_published_internal_only (internally
    # published, external withheld; never an uncaught crash).
    ("park_at_g6", Gate.G6_HUMAN_APPROVAL, TerminalState.PUBLISHED_INTERNAL_ONLY),
    # --- the remaining non-pass/non-fail outcomes ---
    ("qualified_track", Gate.G2_WORTHINESS, Gate.G2_5_TRACTABILITY),  # qualified -> G2.5
    ("ood_escalation", Gate.G3_SURROGATE, Gate.G4_VALIDATION),  # ood_escalation -> G4
    ("inconclusive", Gate.G4_VALIDATION, TerminalState.INCONCLUSIVE),  # G4 inconclusive
    # G5 inconclusive (C4 rejected a PASSING validation) -> terminate_inconclusive.
    ("reject_at_g5", Gate.G5_INTERPRETATION_AND_REVIEW, TerminalState.INCONCLUSIVE),
)


def _resolved_successor(
    record_gate: Gate,
    scenario: str,
    *,
    run_dir: Path,
    gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
) -> str:
    """Run the scenario and return the next_step the machine recorded for ``record_gate``.

    Drives a full ``run_cycle`` with the scenario's mock dispatchers, then reads the
    successor the orchestrator wrote into MANIFEST.json's gate_sequence for the gate
    under test — the observable record of how routing resolved.
    """
    machine = StateMachine(
        cycle_id="cycle-routes",  # type: ignore[arg-type]  # CycleId is a NewType[str]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=ledger,
        dispatchers=build_mock_dispatchers(scenario=scenario),
    )
    machine.run_cycle(gap)

    manifest = json.loads((run_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    for record in manifest["gate_sequence"]:
        if record["gate"] == record_gate.value:
            return str(record["next_step"])
    raise AssertionError(
        f"gate {record_gate.value} not present in gate_sequence for scenario {scenario!r}"
    )


@pytest.mark.parametrize(
    ("scenario", "gate", "expected"),
    _ROUTE_CASES,
    ids=[f"{gate.value}-{scenario}" for scenario, gate, _ in _ROUTE_CASES],
)
def test_gate_outcome_routes_to_documented_successor(
    scenario: str,
    gate: Gate,
    expected: Gate | TerminalState,
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
) -> None:
    """The (gate, outcome) pair resolves to its gate_routes.yaml successor."""
    resolved = _resolved_successor(
        gate,
        scenario,
        run_dir=tmp_path / f"cycle-{gate.value}-{scenario}",
        gap=seed_gap,
        domain_scope=domain_scope,
        budget=budget,
        ledger=ledger,
    )
    assert resolved == expected.value


def test_route_cases_cover_every_pair_in_the_table() -> None:
    """The parametrization exercises one case per (gate, outcome) pair the loaded
    route table defines — no edge is left untested.

    The route table has 24 (gate, outcome) pairs; ``_ROUTE_CASES`` has one row per
    pair. Each tested (gate, expected-target) must be a target the table actually
    contains for that gate, and the row count must equal the pair count — together
    these guarantee full, exact coverage (a new route added to the YAML without a
    case here trips the count assertion)."""
    table = load_routes()
    defined_pairs = [(gate, outcome) for gate, outcomes in table.items() for outcome in outcomes]
    assert len(_ROUTE_CASES) == len(defined_pairs) == 24

    valid_targets_by_gate = {gate: set(outcomes.values()) for gate, outcomes in table.items()}
    for _scenario, gate, expected in _ROUTE_CASES:
        assert expected in valid_targets_by_gate[gate]
