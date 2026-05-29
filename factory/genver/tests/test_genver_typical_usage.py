"""Typical-usage tests for factory.genver.run — the module boundary W2-B calls.

These drive the REAL adapter-driven candidate-generation + promotion cycle with a
scripted-transcript client (no live LLM): the agent's run_python proposes a
candidate boundary, the trusted parent runs the REAL quantum-fd simulator on it,
and the surviving candidate is atomically promoted into the SQLite candidates
ledger. No harness.py, no synthetic always-pass.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import factory.genver as genver
from factory.artifacts import ExperimentSpec
from factory.genver import GenVerError, GenVerOutcome
from factory.genver.api import describe_contract
from factory.genver.promote import open_readonly_candidates_db

from .conftest import PROPOSE_ONE, ScriptedClient, fenced


def _candidates_db(sandbox_dir: Path) -> Path:
    # runs/<cycle>/candidates.db (parent of sandbox/).
    return sandbox_dir.parent.parent / "candidates.db"


def test_contract_declares_genver_result() -> None:
    """The module contract advertises the GenVerResult it produces, spec 008."""
    contract = describe_contract()
    assert contract.module_name == "genver"
    assert contract.spec_id == "008"
    assert contract.produces("GenVerResult")


def test_adapter_driven_cycle_promotes_a_candidate(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """run_python -> real simulator -> atomic promotion of one candidate.

    A scripted client replays a two-turn transcript (run_python that proposes a
    candidate, then done). The candidate drives the REAL quantum-fd adapter; the
    result is PROMOTED with the candidate enqueued in the SQLite ledger.
    """
    client = ScriptedClient(
        [
            fenced("run_python", {"code": PROPOSE_ONE}),
            fenced("done", {"reason": "staged one candidate"}),
        ]
    )
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=1.0)

    assert result.outcome is GenVerOutcome.PROMOTED
    assert result.terminal_status == "promoted"
    assert len(result.promoted_candidate_shas) == 1
    assert result.progress_kind == "first_feasible"
    assert result.iteration_count == 2
    assert result.cost_usd > 0.0
    assert result.error_type is None
    result.verify_self()
    assert (sandbox_dir / "genver_result.json").is_file()
    assert result.experiment_spec_hash in result.parent_hashes

    # The candidate is in the SQLite candidates ledger (the real promotion target).
    conn = open_readonly_candidates_db(_candidates_db(sandbox_dir))
    rows = conn.execute("SELECT sha256, problem FROM candidates").fetchall()
    conn.close()
    assert len(rows) == 1
    assert rows[0]["sha256"] == result.promoted_candidate_shas[0]
    assert rows[0]["problem"] == str(experiment_spec.simulator_id)


def test_write_candidate_tool_promotes_directly(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """write_candidate stages one boundary, runs the adapter, and promotes it."""
    client = ScriptedClient(
        [
            fenced("write_candidate", {"boundary": {"omega": 1.0}}),
            fenced("done", {"reason": "staged"}),
        ]
    )
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=1.0)
    assert result.outcome is GenVerOutcome.PROMOTED
    assert len(result.promoted_candidate_shas) == 1


def test_run_requires_client_when_not_mock(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """run() refuses to proceed without a client unless mock_mode (no silent live call)."""
    with pytest.raises(GenVerError):
        genver.run(experiment_spec, sandbox_dir)
