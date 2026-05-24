"""Outcome-classification tests for factory.genver.run.

Every non-PROMOTED GenVerOutcome reachable through run() is exercised here so the
W2-B GenVerOutcome -> GateOutcome table is built against a tested enum (design
§6.1 item 14). run() must NEVER raise for these normal failure modes.
"""

from __future__ import annotations

from pathlib import Path

import factory.genver as genver
from factory.artifacts import ExperimentSpec
from factory.genver import GenVerOutcome

from .conftest import BENIGN_HARNESS, ScriptedClient, fenced


def test_max_turns_exhausted_no_finish(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """An agent that never FINISHes hits max_turns and yields INTRACTABLE_MAX_TURNS."""
    # Every response is a (valid) write; the agent never calls finish.
    client = ScriptedClient([fenced("write_file", {"path": "harness.py", "content": "x = 1\n"})])
    result = genver.run(experiment_spec, sandbox_dir, client=client, max_turns=3, cost_cap_usd=10.0)

    assert result.outcome is GenVerOutcome.INTRACTABLE_MAX_TURNS
    assert result.iteration_count == 3


def test_tool_rejected_missing_required_arg(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """A WRITE_FILE missing 'content' fails validate_tool_call -> INTRACTABLE_TOOL_REJECTED."""
    client = ScriptedClient([fenced("write_file", {"path": "harness.py"})])  # no content
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=10.0)

    assert result.outcome is GenVerOutcome.INTRACTABLE_TOOL_REJECTED


def test_cost_capped_before_next_call(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """The agent halts with COST_CAPPED once spend reaches the soft cap, before re-invoking."""
    # First call bills 0.001 (>= cap 0.0005); the SECOND _check_cost_cap raises.
    client = ScriptedClient(
        [fenced("write_file", {"path": "harness.py", "content": "x = 1\n"})],
        cost_per_call=0.001,
    )
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=0.0005)

    assert result.outcome is GenVerOutcome.COST_CAPPED
    # Exactly one LLM round-trip happened before the cap halted the loop.
    assert client.calls == 1


def test_promoted_no_candidates_when_finish_without_write(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """An agent that FINISHes without writing any harness yields PROMOTED_NO_CANDIDATES."""
    client = ScriptedClient([fenced("finish", {"summary": "nothing to do"})])
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=10.0)

    assert result.outcome is GenVerOutcome.PROMOTED_NO_CANDIDATES
    assert result.generated_files == ()


def test_stage_failed_when_harness_errors(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """A written-but-failing harness (nonzero exit) yields INTRACTABLE_STAGE_FAILED."""
    failing = "import sys\nsys.exit(3)\n"
    client = ScriptedClient(
        [
            fenced("write_file", {"path": "harness.py", "content": failing}),
            fenced("run_tests", {"command": "harness.py"}),
            fenced("finish", {"summary": "tried"}),
        ]
    )
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=10.0)

    assert result.outcome is GenVerOutcome.INTRACTABLE_STAGE_FAILED
    assert result.stage_outcomes[-1].passed is False


def test_write_file_safety_rejection_is_observable(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """A WRITE_FILE of unsafe Python is blocked by the safety gate and never written."""
    unsafe = "import socket\nsocket.socket()\n"
    client = ScriptedClient(
        [
            fenced("write_file", {"path": "harness.py", "content": unsafe}),
            fenced("finish", {"summary": "gave up"}),
        ]
    )
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=10.0)

    # The unsafe file was rejected (never written), so the loop finished with no candidates.
    assert result.outcome is GenVerOutcome.PROMOTED_NO_CANDIDATES
    assert not (sandbox_dir / "harness.py").exists()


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


def test_run_uses_benign_harness_fixture_smoke(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """Sanity: the BENIGN_HARNESS fixture promotes cleanly (guards fixture drift)."""
    client = ScriptedClient(
        [
            fenced("write_file", {"path": "harness.py", "content": BENIGN_HARNESS}),
            fenced("run_tests", {"command": "harness.py"}),
            fenced("finish", {"summary": "ok"}),
        ]
    )
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=10.0)
    assert result.outcome is GenVerOutcome.PROMOTED
