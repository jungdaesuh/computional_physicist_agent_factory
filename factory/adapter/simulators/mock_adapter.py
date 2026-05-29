"""Fixture-backed mock adapter base for the six real adapters (spec 006 §5.3).

A :class:`FixtureMockAdapter` returns ``RunArtifacts`` parsed from
``factory/adapter/fixtures/<simulator_id>/<fixture>.json`` instead of running a
solver, so the Generator-Verifier loop and the spec-009 validation tests are
exercisable without any backend booting. The fixture set per simulator ships at
least a passing run, an invariant-violation run, and a runtime-failure run; the
default ``run`` returns the passing fixture. Every fixture is validated against the
adapter's ``output_schema()`` at registry load time (startup check §5.1 item 2).
"""

from __future__ import annotations

import json
from pathlib import Path

from factory.adapter.errors import AdapterContractViolation
from factory.adapter.types import (
    RunArtifacts,
    adapter_output_dir,
    assert_output_schema_satisfied,
)
from factory.artifacts import ExperimentSpec

_FIXTURE_ROOT = Path(__file__).resolve().parent.parent / "fixtures"
_PASSING_FIXTURE = "passing"
RUN_ARTIFACTS_FILENAME = "run_artifacts.json"


def fixture_dir(simulator_id: str) -> Path:
    """Return the fixture directory for one simulator id."""
    return _FIXTURE_ROOT / simulator_id


def load_fixture_artifacts(simulator_id: str, fixture_name: str) -> RunArtifacts:
    """Parse one fixture JSON into a RunArtifacts payload."""
    path = fixture_dir(simulator_id) / f"{fixture_name}.json"
    if not path.is_file():
        raise AdapterContractViolation(
            f"mock fixture {fixture_name!r} missing for {simulator_id!r} at {path}"
        )
    return RunArtifacts.model_validate(json.loads(path.read_text(encoding="utf-8")))


class FixtureMockAdapter:
    """Mixin that overrides ``run`` to return fixture RunArtifacts.

    Mixed in BEFORE :class:`~factory.adapter.simulators.solver_adapter.SolverAdapter`
    so it overrides ``run`` while inheriting ``components``/``output_schema`` and the
    declared class attributes. ``__init__`` skips backend construction (no solver runs).
    """

    simulator_id: str
    fixture_name: str = _PASSING_FIXTURE

    def __init__(self) -> None:
        # Mock mode never constructs an execution backend.
        pass

    def run(self, experiment_spec: ExperimentSpec, sandbox_dir: Path) -> RunArtifacts:
        """Return the fixture RunArtifacts, re-pathed + persisted under the sandbox."""
        if experiment_spec.simulator_id != self.simulator_id:
            raise AdapterContractViolation(
                f"ExperimentSpec.simulator_id={experiment_spec.simulator_id!r} does not match "
                f"adapter {self.simulator_id!r}"
            )
        seed = experiment_spec.seed_set[0]
        output_dir = adapter_output_dir(sandbox_dir, seed)
        run_artifacts_path = output_dir / RUN_ARTIFACTS_FILENAME
        fixture = load_fixture_artifacts(self.simulator_id, self.fixture_name)
        artifacts = fixture.model_copy(
            update={
                "seed": seed,
                "sandbox_paths": {
                    "run_artifacts": run_artifacts_path,
                    "raw_solver_output": output_dir / "raw_solver_output.json",
                },
                "parent_experiment_hash": experiment_spec.provenance_hash,
            }
        )
        assert_output_schema_satisfied(self.output_schema(), artifacts)  # type: ignore[attr-defined]
        artifacts.write_json(run_artifacts_path)
        return artifacts


__all__ = [
    "FixtureMockAdapter",
    "fixture_dir",
    "load_fixture_artifacts",
]
