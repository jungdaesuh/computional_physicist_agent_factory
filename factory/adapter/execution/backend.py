"""Pluggable execution-backend abstraction for adapter solver runs.

A backend turns a :class:`SolverBlueprint` (what physics to run, independent of
how it is hosted) into a :class:`RawSolverOutput` (the backend-agnostic numeric
payload an adapter parses into ``RunArtifacts``). There is exactly one ABC; the
adapter selects a concrete backend by ``manifest.execution_mode`` (or an injected
override for tests). Backends are physics-agnostic — the solver entrypoint
arrives via ``SolverBlueprint.entrypoint`` and is resolved by the backend with a
static importlib lookup bounded to ``factory.adapter.solvers``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ExecutionMode = Literal["in_process", "subprocess", "container"]

SolverConfigValue = float | int | str | bool
SolverConfig = Mapping[str, SolverConfigValue]


@dataclass(frozen=True)
class SolverBlueprint:
    """What to run, independent of how it is hosted.

    Built by the adapter from an ``ExperimentSpec`` plus the chosen fidelity
    tier. Immutable. ``entrypoint`` is a dotted ``module:callable`` path the
    backend resolves; ``solver_config`` carries the REAL tier knobs (grid ``N``,
    ``rtol``, ``dt``, ``n_segments`` ...) and is NEVER echoed as the observable.
    """

    simulator_id: str
    entrypoint: str
    solver_config: SolverConfig
    seed: int
    fidelity_tier: str


@dataclass(frozen=True)
class RawSolverOutput:
    """Backend-agnostic numeric payload the adapter parses into ``RunArtifacts``.

    ``values`` is the solver's own JSON-serialisable result mapping (observables,
    residual series, refinement series, conservation series). ``wall_clock_seconds``
    is measured by the backend, never hard-coded. ``version_hash`` is the
    per-backend provenance digest (OCI digest for ``container``; the §2.3
    content-hash for ``in_process``/``subprocess``). Immutable.
    """

    values: Mapping[str, object]
    wall_clock_seconds: float
    version_hash: str
    backend_mode: ExecutionMode


class BackendUnavailable(Exception):
    """Raised by a backend whose runtime is absent (e.g. container without Docker).

    The adapter maps this to a fidelity-tier result of ``pending`` — never to a
    fabricated pass.
    """


class ExecutionBackend(ABC):
    """Hosts a solver blueprint and returns raw numeric output.

    Orthogonal to *which physics* runs: a backend owns *how the solver process
    is hosted* (in-process call, sandboxed subprocess, or OCI container).
    """

    mode: ExecutionMode

    @abstractmethod
    def available(self) -> bool:
        """Return True iff this backend can run on the current host.

        Probe only; no side effects.
        """

    @abstractmethod
    def run(
        self,
        blueprint: SolverBlueprint,
        env: Mapping[str, str],
        sandbox_dir: Path,
    ) -> RawSolverOutput:
        """Execute the blueprint and return raw numeric output.

        Raises :class:`BackendUnavailable` when ``available()`` is False. Never
        returns a fabricated or echoed result.
        """


__all__ = [
    "BackendUnavailable",
    "ExecutionBackend",
    "ExecutionMode",
    "RawSolverOutput",
    "SolverBlueprint",
    "SolverConfig",
    "SolverConfigValue",
]
