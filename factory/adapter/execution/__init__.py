"""Pluggable execution backends for adapter solver runs.

Public surface: the :class:`ExecutionBackend` ABC plus its value objects
(:class:`SolverBlueprint`, :class:`RawSolverOutput`, :class:`ExecutionMode`,
:class:`BackendUnavailable`), the three concrete backends, and the
:func:`select_backend` selector. Adapters import from here, never from internal
files. Backends are physics-agnostic; the solver entrypoint arrives via the
blueprint and is resolved by a static importlib lookup bounded to
``factory.adapter.solvers``.
"""

from factory.adapter.execution.backend import (
    BackendUnavailable,
    ExecutionBackend,
    ExecutionMode,
    RawSolverOutput,
    SolverBlueprint,
    SolverConfig,
    SolverConfigValue,
)
from factory.adapter.execution.container import ContainerBackend
from factory.adapter.execution.factory import select_backend
from factory.adapter.execution.in_process import InProcessBackend
from factory.adapter.execution.provenance import content_hash, pinned_version_string
from factory.adapter.execution.subprocess import SubprocessBackend

__all__ = [
    "BackendUnavailable",
    "ContainerBackend",
    "ExecutionBackend",
    "ExecutionMode",
    "InProcessBackend",
    "RawSolverOutput",
    "SolverBlueprint",
    "SolverConfig",
    "SolverConfigValue",
    "SubprocessBackend",
    "content_hash",
    "pinned_version_string",
    "select_backend",
]
