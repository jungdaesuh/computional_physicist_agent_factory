"""Static resolution of a solver entrypoint to its callable.

Bounded to the first-party ``factory.adapter.solvers`` package. Uses
``importlib.import_module`` (a static module lookup of a declared dotted path —
NOT ``await import`` / dynamic import) so the solver surface is closed and the
backend stays physics-agnostic.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping
from typing import Protocol

_SOLVER_PACKAGE_PREFIX = "factory.adapter.solvers."


class SolverCallable(Protocol):
    """A solver entrypoint: ``solver_config`` + ``seed`` -> JSON-serialisable values."""

    def __call__(
        self,
        solver_config: Mapping[str, float | int | str | bool],
        seed: int,
    ) -> Mapping[str, object]: ...


def resolve_solver(entrypoint: str) -> SolverCallable:
    """Resolve a ``module:callable`` entrypoint to the solver callable.

    Raises ``ValueError`` for a malformed entrypoint or one outside the
    first-party solver package; ``AttributeError`` if the callable is absent.
    """
    module_path, separator, attribute = entrypoint.partition(":")
    if separator == "" or not attribute:
        raise ValueError(f"entrypoint must be 'module:callable', got {entrypoint!r}")
    if not module_path.startswith(_SOLVER_PACKAGE_PREFIX):
        raise ValueError(
            f"solver entrypoint {entrypoint!r} is outside {_SOLVER_PACKAGE_PREFIX!r}"
        )
    module = importlib.import_module(module_path)
    callable_obj: object = getattr(module, attribute)
    if not callable(callable_obj):
        raise ValueError(f"entrypoint {entrypoint!r} does not resolve to a callable")
    resolved: SolverCallable = callable_obj
    return resolved


__all__ = ["SolverCallable", "_SOLVER_PACKAGE_PREFIX", "resolve_solver"]
