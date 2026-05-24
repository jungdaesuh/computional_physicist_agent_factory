"""Typical-usage test: one full mock-mode cycle end-to-end (spec 003 §7 #1).

This is the state machine's self-verification test. It runs a complete G0->G6
mock cycle through the real ``StateMachine.run_cycle`` (no live calls) and asserts
the three observable outputs the spec requires of a finished cycle: the terminal
``EvidenceLedgerEntry``, the on-disk ``MANIFEST.json``, and the ``cycle.jsonl``
event log.

It also pins the **PRD-003 acceptance**: the mock cycle reproduces the canonical
``fixtures/cycles/reference_cycle.json`` byte-for-byte in its content-addressed
shape, and two independent runs agree (determinism). Artifact hashes are stable
across runs because ``compute_hash()`` excludes ``created_at`` /
``provenance_hash`` / ``schema_version`` / ``surprise_bits`` (factory.artifacts.core),
so the gate sequence's output hashes and the terminal ledger-entry hash are
reproducible.

To REGENERATE ``reference_cycle.json`` after a deliberate fixture/orchestrator
change: run a mock cycle from ``seed_gap`` and dump ``_canonical_trace(...)`` of the
resulting MANIFEST (the same projection this test compares), then review the diff.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from factory.artifacts import (
    Budget,
    DomainScope,
    EvidenceLedgerEntry,
    EvidenceResult,
    GapCandidate,
    GapType,
    HypothesisId,
    SimulatorId,
    _ArtifactBase,
    load_artifact_verified,
)
from factory.ledger import Ledger
from factory.state_machine.api import (
    Gate,
    StateMachine,
    TerminalState,
    gap_hypothesis_fingerprint,
)

_REFERENCE_CYCLE_PATH: Path = (
    Path(__file__).resolve().parents[1] / "fixtures" / "cycles" / "reference_cycle.json"
)


def _seed_gap() -> GapCandidate:
    """A minimal, valid GapCandidate to seed the cycle (the G0 input)."""
    gap = GapCandidate(
        artifact_type="GapCandidate",
        created_at=datetime.now(UTC),
        provenance_hash="0" * 64,
        parent_hashes=(),
        gap_type=GapType.STRUCTURAL_HOLE,
        rationale="A mock structural hole between two well-studied regimes.",
        source_papers=("W-MOCK-1", "W-MOCK-2"),
        confidence=0.8,
        seed_query="mock stellarator transport",
    )
    return _finalize(gap)


def _domain_scope() -> DomainScope:
    scope = DomainScope(
        artifact_type="DomainScope",
        created_at=datetime.now(UTC),
        provenance_hash="0" * 64,
        parent_hashes=(),
        allowed_domains=("mock_domain",),
        allowed_simulator_ids=(SimulatorId("sim_mock"),),
        expansion_criteria=(),
    )
    return _finalize(scope)


def _budget() -> Budget:
    budget = Budget(
        artifact_type="Budget",
        created_at=datetime.now(UTC),
        provenance_hash="0" * 64,
        parent_hashes=(),
        hypothesis_id=HypothesisId("hyp-mock"),
        dollar_cap=100.0,
        wall_clock_cap_seconds=3600.0,
        token_cap=1_000_000,
        iteration_cap=10,
    )
    return _finalize(budget)


def _finalize[T: _ArtifactBase](artifact: T) -> T:
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def test_mock_cycle_publishes_externally_with_complete_manifest_and_log(tmp_path: Path) -> None:
    """A full mock cycle reaches terminate_published_external and writes a complete
    EvidenceLedgerEntry, MANIFEST.json, and cycle.jsonl (spec §7 #1)."""
    gap = _seed_gap()
    run_dir = tmp_path / "cycle-typical"
    ledger = Ledger(cycle_id=None, mock_mode=True)

    machine = StateMachine(
        cycle_id="cycle-typical",  # type: ignore[arg-type]  # CycleId is a NewType[str]
        domain_scope=_domain_scope(),
        budget=_budget(),
        run_dir=run_dir,
        ledger=ledger,
        mock_mode=True,
    )

    entry = machine.run_cycle(gap)

    # 1. Terminal EvidenceLedgerEntry: the default scenario walks every gate to a
    #    G6 approval, so the cycle publishes externally (passed).
    assert isinstance(entry, EvidenceLedgerEntry)
    assert entry.terminal_state == TerminalState.PUBLISHED_EXTERNAL.value
    assert entry.result is EvidenceResult.PASSED
    assert entry.hypothesis_id == gap_hypothesis_fingerprint(gap)
    assert entry.run_report_hash is not None  # G5/G6 produced a RunReport
    # The entry is durable in the ledger and round-trips by its hash.
    assert ledger.get_by_hash(entry.provenance_hash).provenance_hash == entry.provenance_hash

    # 2. MANIFEST.json: ordered gate sequence G0..G6 plus terminal stamp.
    manifest = json.loads((run_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest["terminal_state"] == TerminalState.PUBLISHED_EXTERNAL.value
    assert manifest["result"] == EvidenceResult.PASSED.value
    assert manifest["ledger_entry_hash"] == entry.provenance_hash
    walked = [record["gate"] for record in manifest["gate_sequence"]]
    assert walked == [g.value for g in _EXPECTED_GATE_ORDER]
    assert all(record["outcome"] == "pass" for record in manifest["gate_sequence"])

    # 3. cycle.jsonl: a gate_enter + gate_exit per gate, then one cycle_complete.
    events = _read_events(run_dir / "cycle.jsonl")
    suffixes = [str(event["event"]).rsplit(".", 1)[1] for event in events]
    assert suffixes.count("gate_enter") == len(_EXPECTED_GATE_ORDER)
    assert suffixes.count("gate_exit") == len(_EXPECTED_GATE_ORDER)
    assert suffixes[-1] == "cycle_complete"
    assert all(event["module"] == "factory.state_machine" for event in events)
    complete = events[-1]["payload"]
    assert isinstance(complete, dict)
    assert complete["terminal_state"] == TerminalState.PUBLISHED_EXTERNAL.value
    assert complete["entry_hash"] == entry.provenance_hash

    # The persisted terminal artifact verifies on read (integrity boundary intact).
    entry_path = run_dir / "artifacts" / f"{entry.provenance_hash}.json"
    reloaded = load_artifact_verified(entry_path, EvidenceLedgerEntry)
    assert reloaded.terminal_state == entry.terminal_state


def test_mock_cycle_reproduces_the_reference_cycle(tmp_path: Path) -> None:
    """The default mock cycle reproduces fixtures/cycles/reference_cycle.json exactly
    (PRD-003 acceptance, spec §7). The canonical trace — ordered gate sequence with
    each gate's outcome, emitted artifact hash, and route-resolved successor, plus the
    terminal state, result, and ledger-entry hash — must match the checked-in fixture
    byte-for-byte in its projected shape."""
    gap = _seed_gap()
    ledger = Ledger(cycle_id=None, mock_mode=True)
    machine = StateMachine(
        cycle_id="cycle-reference",  # type: ignore[arg-type]  # CycleId is a NewType[str]
        domain_scope=_domain_scope(),
        budget=_budget(),
        run_dir=tmp_path / "cycle-reference",
        ledger=ledger,
        mock_mode=True,
    )

    machine.run_cycle(gap)

    manifest = json.loads(
        (tmp_path / "cycle-reference" / "MANIFEST.json").read_text(encoding="utf-8")
    )
    produced = _canonical_trace(manifest, gap)
    reference = _load_reference_cycle()
    assert produced == reference


def test_two_mock_cycles_are_byte_identical(tmp_path: Path) -> None:
    """Determinism: two independent mock runs of the same gap produce an identical
    canonical trace (content-addressed hashes are time-independent), which is what
    makes the reference-cycle acceptance meaningful."""
    gap = _seed_gap()

    def _run(run_dir: Path) -> dict[str, object]:
        machine = StateMachine(
            cycle_id="cycle-reference",  # type: ignore[arg-type]
            domain_scope=_domain_scope(),
            budget=_budget(),
            run_dir=run_dir,
            ledger=Ledger(cycle_id=None, mock_mode=True),
            mock_mode=True,
        )
        machine.run_cycle(gap)
        manifest = json.loads((run_dir / "MANIFEST.json").read_text(encoding="utf-8"))
        return _canonical_trace(manifest, gap)

    first = _run(tmp_path / "run-a")
    second = _run(tmp_path / "run-b")
    assert first == second


_EXPECTED_GATE_ORDER: tuple[Gate, ...] = (
    Gate.G0_DOMAIN,
    Gate.G1_FALSIFIABILITY,
    Gate.G1_5_SIMULABILITY,
    Gate.G2_WORTHINESS,
    Gate.G2_5_TRACTABILITY,
    Gate.G3_SURROGATE,
    Gate.G4_VALIDATION,
    Gate.G5_INTERPRETATION_AND_REVIEW,
    Gate.G6_HUMAN_APPROVAL,
)


def _canonical_trace(manifest: dict[str, object], gap: GapCandidate) -> dict[str, object]:
    """Project a MANIFEST into the reference_cycle.json comparison shape.

    Keeps only the deterministic, content-addressed fields (gate sequence with each
    gate's outcome / emitted-artifact hash / route-resolved successor, plus the
    terminal state, result, ledger-entry hash) and the seed's hypothesis fingerprint.
    Volatile envelope fields (timestamps) are excluded by construction.
    """
    sequence = manifest["gate_sequence"]
    assert isinstance(sequence, list)
    return {
        "cycle_id": "cycle-reference",
        "scenario": "published_external",
        "seed_gap_fingerprint": str(gap_hypothesis_fingerprint(gap)),
        "gate_sequence": [
            {
                "gate": record["gate"],
                "outcome": record["outcome"],
                "output_artifact_hash": record["output_artifact_hash"],
                "next_step": record["next_step"],
            }
            for record in sequence
        ],
        "terminal_state": manifest["terminal_state"],
        "result": manifest["result"],
        "ledger_entry_hash": manifest["ledger_entry_hash"],
    }


def _load_reference_cycle() -> dict[str, object]:
    """Load reference_cycle.json, dropping the documentary ``_comment`` block."""
    raw = json.loads(_REFERENCE_CYCLE_PATH.read_text(encoding="utf-8"))
    return {key: value for key, value in raw.items() if key != "_comment"}


def _read_events(path: Path) -> list[dict[str, object]]:
    """Parse the cycle.jsonl event log into a list of records."""
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]
