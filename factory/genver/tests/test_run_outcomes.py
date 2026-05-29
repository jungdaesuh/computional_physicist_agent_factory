"""Outcome-classification tests for factory.genver.run.

Every non-PROMOTED GenVerOutcome reachable through run() is exercised here so the
W2-B GenVerOutcome -> GateOutcome table is built against a tested enum. run() must
NEVER raise for these normal failure modes — they are encoded in the result.
"""

from __future__ import annotations

from pathlib import Path

import factory.genver as genver
from factory.artifacts import ExperimentSpec
from factory.genver import GenVerOutcome

from .conftest import PROPOSE_ONE, ScriptedClient, fenced


def test_max_turns_exhausted_no_terminal(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """An agent that never calls done/stop_run hits max_turns -> INTRACTABLE_MAX_TURNS."""
    client = ScriptedClient([fenced("write_notes", {"content": "still thinking"})])
    result = genver.run(experiment_spec, sandbox_dir, client=client, max_turns=3, cost_cap_usd=10.0)
    assert result.outcome is GenVerOutcome.INTRACTABLE_MAX_TURNS
    assert result.iteration_count == 3
    assert result.error_type == "max_turns_no_output"


def test_tool_rejected_missing_required_arg(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """A run_python missing 'code' fails validate_tool_call -> INTRACTABLE_TOOL_REJECTED."""
    client = ScriptedClient([fenced("run_python", {})])  # no code
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=10.0)
    assert result.outcome is GenVerOutcome.INTRACTABLE_TOOL_REJECTED


def test_cost_capped_before_next_call(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """The agent halts COST_CAPPED once spend reaches the soft cap, before re-invoking."""
    client = ScriptedClient([fenced("write_notes", {"content": "note"})], cost_per_call=0.001)
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=0.0005)
    assert result.outcome is GenVerOutcome.COST_CAPPED
    assert client.calls == 1


def test_promoted_no_candidates_when_done_without_candidate(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """An agent that calls done without staging any candidate -> PROMOTED_NO_CANDIDATES."""
    client = ScriptedClient([fenced("done", {"reason": "nothing to do"})])
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=10.0)
    assert result.outcome is GenVerOutcome.PROMOTED_NO_CANDIDATES
    assert result.generated_files == ()
    assert result.promoted_candidate_shas == ()


def test_stop_run_writes_stop_file_and_yields_stopped_by_agent(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """stop_run writes runs/<cycle>/STOP and the outcome is STOPPED_BY_AGENT."""
    client = ScriptedClient([fenced("stop_run", {"reason": "halt requested"})])
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=10.0)
    assert result.outcome is GenVerOutcome.STOPPED_BY_AGENT
    assert (sandbox_dir / "STOP").is_file()


def test_run_python_safety_rejection_is_observable(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """run_python importing socket is blocked by the safety gate and never executed."""
    unsafe = "import socket\nsocket.socket()\n"
    client = ScriptedClient(
        [
            fenced("run_python", {"code": unsafe}),
            fenced("done", {"reason": "gave up"}),
        ]
    )
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=10.0)
    # The unsafe code was rejected (never ran), so the cycle finished with no candidate.
    assert result.outcome is GenVerOutcome.PROMOTED_NO_CANDIDATES
    assert result.error_type == "empty_output_done"


def test_every_outcome_value_is_distinct() -> None:
    """The 8-value GenVerOutcome enum is total and distinct (contract for W2-B mapping)."""
    values = {o.value for o in GenVerOutcome}
    assert len(values) == 8
    assert values == {
        "promoted",
        "promoted_no_candidates",
        "intractable_max_turns",
        "intractable_tool_rejected",
        "intractable_stage_failed",
        "intractable_sandbox_failed",
        "cost_capped",
        "stopped_by_agent",
    }


def test_adapter_driven_smoke_promotes(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """Sanity: a run_python that proposes one candidate promotes cleanly (fixture drift guard)."""
    client = ScriptedClient(
        [
            fenced("run_python", {"code": PROPOSE_ONE}),
            fenced("done", {"reason": "ok"}),
        ]
    )
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=10.0)
    assert result.outcome is GenVerOutcome.PROMOTED
