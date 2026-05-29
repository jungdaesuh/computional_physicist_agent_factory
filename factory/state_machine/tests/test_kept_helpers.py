"""Migrated coverage for the state_machine helpers kept beside the spec-003 orchestrator.

These four cases were carried over from the pre-Wave-2 ``test_api.py`` because the
surfaces they exercise are REUSED (not the orchestrator itself, which the §7 suite in
the sibling ``test_*`` files covers):

  - ``run_cycles_concurrently`` — the Phase-B independent-*cycle* parallelism helper
    (spec §9); preserves submission order and isolates per-cycle state payloads.
  - ``parse_c5_cadence`` — the strategy-summary parser reused inside ``C5Scheduler``.
  - the checkpoint/resume helper — reused for CLI step/resume.
  - ``run_literature_discovery`` — the G0 body's mock-mode literature entry.

The old tautological ``describe_contract`` string-assertion test (which pinned
strings the spec never uses) was dropped — it asserted nothing observable. Each test
here asserts observable behavior of the helper it names.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from factory.state_machine.api import (
    CheckpointSnapshot,
    CycleTaskInput,
    GateTaskInput,
    GateTaskResult,
    LiteratureDiscoveryRequest,
    StrategyArchiveSummary,
    build_resume_plan,
    load_checkpoint,
    parse_c5_cadence,
    run_cycles_concurrently,
    run_literature_discovery,
    save_checkpoint,
)


def test_run_cycles_concurrently_preserves_order_and_payload_isolation() -> None:
    seen_payloads: list[dict[str, object]] = []

    async def gate_executor(task_input: GateTaskInput) -> GateTaskResult:
        task_input.state_payload["mutated"] = task_input.gate
        seen_payloads.append(task_input.state_payload)
        return GateTaskResult(gate=task_input.gate, status="passed", detail=task_input.cycle_id)

    cycle_inputs = (
        CycleTaskInput("cycle-b", "hyp-1", ("G1", "G2"), {"seed": "b"}),
        CycleTaskInput("cycle-a", "hyp-2", ("G1",), {"seed": "a"}),
    )

    results = asyncio.run(run_cycles_concurrently(cycle_inputs, gate_executor))

    assert tuple(result.cycle_id for result in results) == ("cycle-b", "cycle-a")
    assert results[0].completed_gates == ("G1", "G2")
    assert cycle_inputs[0].state_payload == {"seed": "b"}
    assert seen_payloads[0] is not seen_payloads[1]


def test_parse_c5_cadence_extracts_domain_shifts_and_no_consensus() -> None:
    no_consensus = parse_c5_cadence(
        (StrategyArchiveSummary(strategy_sha="s0", summary_md="No agreement."),)
    )
    assert no_consensus.outcome == "no_consensus"
    assert no_consensus.allowed_domain_shifts == ()

    parsed = parse_c5_cadence(
        (
            StrategyArchiveSummary(
                strategy_sha="s1",
                summary_md="Allowed-domain-shift: stellarator transport | evidence improved",
            ),
        )
    )

    assert parsed.outcome == "domain_shift"
    assert parsed.allowed_domain_shifts[0].domain == "stellarator transport"
    assert parsed.allowed_domain_shifts[0].rationale == "evidence improved"


def test_checkpoint_resume_does_not_replay_completed_gates(tmp_path: Path) -> None:
    checkpoint_path = tmp_path / "checkpoint.json"
    snapshot = CheckpointSnapshot(
        cycle_id="cycle-1",
        hypothesis_id="hyp-1",
        completed_gates=("G1", "G2", "G4"),
        state_payload={"cursor": "after-g4"},
    )

    save_checkpoint(checkpoint_path, snapshot)
    loaded = load_checkpoint(checkpoint_path)
    plan = build_resume_plan(loaded, ("G1", "G2", "G3", "G4", "G5", "G6"))

    assert loaded == snapshot
    assert plan.pending_gates == ("G3", "G5", "G6")
    assert plan.state_payload == {"cursor": "after-g4"}


def test_state_machine_literature_surface_runs_mock_discovery(tmp_path: Path) -> None:
    """The state-machine literature surface now re-exports the CANONICAL spec-007 hook.

    W4b removed the duplicate state-machine-owned ``run_literature_discovery`` (which
    discarded the mined candidates) — ``factory.state_machine.literature`` is now a
    thin re-export of ``factory.literature.run_literature_discovery``, the SSOT. The
    canonical mock fixture graph (factory/literature/fixtures) is traversed, and the
    result carries the new ``gap_candidate_hashes`` / ``artifacts_dir`` contract (the
    persisted candidates G0 forwards). A single reference-less branch yields no gap
    over the detection threshold — the anti-placebo property of the real miner.
    """
    result = run_literature_discovery(
        LiteratureDiscoveryRequest(
            seed_query="stellarator coil",
            graph_db_path=tmp_path / "graph.sqlite",
            paper_store_root=tmp_path / "papers",
            max_depth=1,
            branch_factor=1,
            mock_mode=True,
        )
    )

    # Canonical mock traversal promotes its fixture works (not the old inline
    # W-MOCK-ROOT); the new result fields are present and consistent.
    assert result.promoted_work_ids == result.source_work_ids
    assert int(result.graph_summary["works"]) >= 1
    # The new contract: gap_candidate_hashes / artifacts_dir are the persisted seam G0
    # forwards; they agree in cardinality with the mined gap_types.
    assert len(result.gap_candidate_hashes) == len(result.gap_types)
    assert result.artifacts_dir == (tmp_path / "artifacts")
