"""Typical-usage tests for factory.genver.run — the module boundary W2-B calls."""

from __future__ import annotations

import hashlib
from pathlib import Path

import factory.genver as genver
from factory.artifacts import ExperimentSpec
from factory.genver import GenVerOutcome
from factory.genver.api import describe_contract

from .conftest import BENIGN_HARNESS, ScriptedClient, fenced


def test_contract_declares_genver_result() -> None:
    """The module contract advertises the GenVerResult it now actually produces."""
    contract = describe_contract()
    assert contract.module_name == "genver"
    assert contract.spec_id == "008"
    assert contract.produces("GenVerResult")


def test_run_mock_mode_returns_promoted_result(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """Mock mode writes a harness, returns PROMOTED, and persists a verifiable result."""
    result = genver.run(experiment_spec, sandbox_dir, mock_mode=True)

    assert result.outcome is GenVerOutcome.PROMOTED
    assert result.terminal_status == "promoted"
    assert [f.relpath for f in result.generated_files] == ["harness.py"]
    assert result.iteration_count >= 1
    # The result is content-addressed and self-verifies.
    result.verify_self()
    # It was persisted next to the harness.
    assert (sandbox_dir / "genver_result.json").is_file()
    # The first parent hash is the ExperimentSpec it built for.
    assert result.experiment_spec_hash in result.parent_hashes


def test_run_full_loop_promoted_with_scripted_client(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """Driving the REAL loop + sandbox via a scripted client yields PROMOTED.

    WRITE_FILE -> RUN_TESTS (real subprocess sandbox) -> FINISH. Asserts the
    on-disk harness bytes match the content-addressed manifest entry.
    """
    client = ScriptedClient(
        [
            fenced("write_file", {"path": "harness.py", "content": BENIGN_HARNESS}),
            fenced("run_tests", {"command": "harness.py"}),
            fenced("finish", {"summary": "harness verified"}),
        ]
    )
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=1.0)

    assert result.outcome is GenVerOutcome.PROMOTED
    assert result.iteration_count == 3
    assert result.cost_usd > 0.0
    assert result.total_tokens == 90  # 3 calls * (10 + 20)
    assert len(result.stage_outcomes) == 1
    assert result.stage_outcomes[0].passed is True
    assert result.stage_outcomes[0].exit_code == 0
    result.verify_self()

    on_disk = (sandbox_dir / "harness.py").read_bytes()
    assert result.generated_files[0].sha256 == hashlib.sha256(on_disk).hexdigest()
    assert result.generated_files[0].size_bytes == len(on_disk)


def test_run_requires_client_when_not_mock(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """run() refuses to proceed without a client unless mock_mode is set (no silent live call)."""
    import pytest

    from factory.genver import GenVerError

    with pytest.raises(GenVerError):
        genver.run(experiment_spec, sandbox_dir)
