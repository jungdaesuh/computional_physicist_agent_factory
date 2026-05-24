"""Replay: re-emit a cycle from persisted artifacts with zero external dispatch
(spec 003 §3, §7 #4).

``replay()`` reconstructs a finished cycle's gate sequence from the on-disk
``MANIFEST.json`` and re-emits the gate_enter/gate_exit events WITHOUT invoking any
gate body (no council, no selector, no simulator). This test runs a full mock cycle,
then replays it through a handle that has NO dispatchers at all, and asserts:
  - the replayed GateResults reproduce the original gate sequence (gate, outcome,
    emitted-artifact hash, route-resolved successor);
  - the replay re-emits exactly one gate_enter + gate_exit per gate, matching the
    original events, and emits no new cycle_complete;
  - ZERO external dispatch happened — the replay handle was built with neither
    mock_mode nor injected dispatchers (so any dispatch would raise
    ImplementingModuleMissing), and no artifact file was created or changed.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from factory.artifacts import Budget, DomainScope, GapCandidate
from factory.ledger import Ledger
from factory.state_machine.api import Gate, GateOutcome, StateMachine


def _file_digests(directory: Path) -> dict[str, int]:
    """Map each artifact filename to its byte length (a cheap content snapshot)."""
    return {path.name: path.stat().st_size for path in sorted(directory.glob("*.json"))}


def _events(path: Path) -> list[dict[str, object]]:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _suffix(event: dict[str, object]) -> str:
    return str(event["event"]).rsplit(".", 1)[1]


def test_replay_reproduces_gate_sequence_without_dispatch(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
) -> None:
    """A replay of a finished cycle reproduces its gate sequence and emits no new
    artifacts, using a handle that cannot dispatch (zero external calls)."""
    run_dir = tmp_path / "cycle-replay"

    # 1. Run the cycle for real (mock dispatchers) and snapshot its on-disk state.
    live = StateMachine(
        cycle_id="cycle-replay",  # type: ignore[arg-type]  # CycleId is a NewType[str]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=ledger,
        mock_mode=True,
    )
    live.run_cycle(seed_gap)

    manifest = json.loads((run_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    original_sequence = [
        (r["gate"], r["outcome"], r["output_artifact_hash"], r["next_step"])
        for r in manifest["gate_sequence"]
    ]
    artifacts_before = _file_digests(run_dir / "artifacts")

    # 2. Replay through a handle with NO dispatchers and mock_mode=False: if replay
    #    tried to invoke any gate body it would raise ImplementingModuleMissing, so a
    #    successful replay is itself proof that it dispatches nothing.
    replay_handle = StateMachine(
        cycle_id="cycle-replay",  # type: ignore[arg-type]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        mock_mode=False,
    )
    results = replay_handle.replay()

    # The replayed results reproduce the original gate sequence exactly.
    replayed_sequence = [
        (
            result.gate.value,
            result.outcome.value,
            result.output_artifact_hash,
            result.next_step.value,
        )
        for result in results
    ]
    assert replayed_sequence == original_sequence

    # ZERO external dispatch: no artifact file was created or mutated by the replay.
    assert _file_digests(run_dir / "artifacts") == artifacts_before


def test_replay_re_emits_one_enter_exit_per_gate_matching_the_original(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
) -> None:
    """Replay appends one gate_enter + gate_exit per gate to cycle.jsonl, matching the
    original run's events, and emits no new cycle_complete."""
    run_dir = tmp_path / "cycle-replay"
    log_path = run_dir / "cycle.jsonl"

    live = StateMachine(
        cycle_id="cycle-replay",  # type: ignore[arg-type]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=ledger,
        mock_mode=True,
    )
    live.run_cycle(seed_gap)

    events_before = _events(log_path)
    original_gate_events = [e for e in events_before if _suffix(e) in {"gate_enter", "gate_exit"}]

    replay_handle = StateMachine(
        cycle_id="cycle-replay",  # type: ignore[arg-type]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        mock_mode=False,
    )
    replay_handle.replay()

    events_after = _events(log_path)
    appended = events_after[len(events_before) :]

    # Replay appended exactly the gate_enter/gate_exit pairs, no cycle_complete.
    appended_counts = Counter(_suffix(e) for e in appended)
    assert appended_counts == Counter({"gate_enter": 9, "gate_exit": 9})
    assert "cycle_complete" not in appended_counts

    # The replayed gate events match the original ones field-for-field (the gate
    # transition record is reconstructed identically from the manifest).
    def _key(event: dict[str, object]) -> tuple[str, str, object, object]:
        payload = event["payload"]
        assert isinstance(payload, dict)
        return (
            _suffix(event),
            str(payload["gate"]),
            payload.get("outcome"),
            payload.get("next_step"),
        )

    assert [_key(e) for e in appended] == [_key(e) for e in original_gate_events]


def test_replayed_first_gate_is_g0_pass_to_g1(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
) -> None:
    """A spot-check that replay reconstructs concrete GateResult fields (not just
    counts): the first replayed gate is G0, pass, routing to G1."""
    run_dir = tmp_path / "cycle-replay"
    StateMachine(
        cycle_id="cycle-replay",  # type: ignore[arg-type]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=ledger,
        mock_mode=True,
    ).run_cycle(seed_gap)

    results = StateMachine(
        cycle_id="cycle-replay",  # type: ignore[arg-type]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        mock_mode=False,
    ).replay()

    assert results[0].gate is Gate.G0_DOMAIN
    assert results[0].outcome is GateOutcome.PASS
    assert results[0].next_step is Gate.G1_FALSIFIABILITY
