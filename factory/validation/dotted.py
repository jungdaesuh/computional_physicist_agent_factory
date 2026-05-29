# dotted.py — Bounded static resolver for limiting-case / symmetry transform fns.
#
# Resolves a "module:attr" dotted path to a callable using importlib (a STATIC
# import, never `await import`). Resolution is bounded to the `factory.validation`
# package so a config cannot point the validator at arbitrary code — an integrity
# boundary. The resolved object must be callable; anything else raises LOUD.

from __future__ import annotations

import importlib
from collections.abc import Callable
from typing import cast

from factory.validation.errors import PortfolioConfigError

_ALLOWED_PREFIX = "factory.validation."

ObservableFn = Callable[[float], float]


def resolve_observable_fn(dotted_path: str) -> ObservableFn:
    """Resolve a ``module:attr`` path to a ``(float) -> float`` callable (bounded).

    Only paths under ``factory.validation.*`` are permitted; the resolved attr
    must be callable. Both failure modes raise ``PortfolioConfigError`` loud."""
    module_name, separator, attr = dotted_path.partition(":")
    if separator == "" or not attr:
        raise PortfolioConfigError(
            f"dotted path {dotted_path!r} must be 'module:attr'"
        )
    if not module_name.startswith(_ALLOWED_PREFIX) and module_name != _ALLOWED_PREFIX.rstrip("."):
        raise PortfolioConfigError(
            f"dotted path {dotted_path!r} is outside the {_ALLOWED_PREFIX}* sandbox"
        )
    try:
        module = importlib.import_module(module_name)
    except ImportError as error:
        raise PortfolioConfigError(f"cannot import {module_name!r}: {error}") from error
    target = getattr(module, attr, None)
    if not callable(target):
        raise PortfolioConfigError(f"{dotted_path!r} did not resolve to a callable")
    return cast(ObservableFn, target)


__all__ = ["ObservableFn", "resolve_observable_fn"]
