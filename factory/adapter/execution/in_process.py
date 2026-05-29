"""In-process execution backend: runs the solver callable directly.

The Phase-A solvers are pure numpy/scipy and deterministic, so an in-process
call is the real production path on this host. The provenance digest is the §2.3
content-hash (there is no OCI image); ``wall_clock_seconds`` is measured here.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path

from factory.adapter.execution.backend import (
    ExecutionBackend,
    ExecutionMode,
    RawSolverOutput,
    SolverBlueprint,
)
from factory.adapter.execution.provenance import content_hash
from factory.adapter.execution.resolve import resolve_solver


class InProcessBackend(ExecutionBackend):
    """Resolve and call the solver entrypoint in this process."""

    mode: ExecutionMode = "in_process"

    def available(self) -> bool:
        """In-process execution is always available on this host."""
        return True

    def run(
        self,
        blueprint: SolverBlueprint,
        env: Mapping[str, str],
        sandbox_dir: Path,
    ) -> RawSolverOutput:
        """Resolve the entrypoint, call it with config+seed, measure wall-clock."""
        del env, sandbox_dir  # in-process execution touches neither
        solver = resolve_solver(blueprint.entrypoint)
        started = time.perf_counter()
        values = solver(blueprint.solver_config, blueprint.seed)
        wall_clock_seconds = time.perf_counter() - started
        return RawSolverOutput(
            values=dict(values),
            wall_clock_seconds=wall_clock_seconds,
            version_hash=content_hash(blueprint.entrypoint, blueprint.solver_config),
            backend_mode=self.mode,
        )


__all__ = ["InProcessBackend"]
