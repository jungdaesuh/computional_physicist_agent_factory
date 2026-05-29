# mock.py — Deterministic mock-mode helpers for the validation portfolio (spec 009 §7).
#
# Builds a `ValidationPortfolio` that runs the REAL nine checks against committed
# fixture RunArtifacts without any simulator running: an in-memory catalog supplies
# `version_hash()`, the domain is resolved from the (real) adapter's `.domain`
# attribute, and a fixed-agreement cross-simulator runner stands in for the
# (expensive) sibling solve. The check math is real — only the I/O is faked.

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

from factory.catalog import Catalog
from factory.validation.checks.cross_simulator import CrossSimulatorRunner, SecondaryRun

logger = logging.getLogger("factory.validation.mock")


class AgreeingCrossSimulatorRunner:
    """A deterministic sibling runner that always agrees with the primary.

    Returns a secondary value equal to the primary within `delta` so the
    cross-simulator check passes; used by `mock_factory` and the typical-usage
    test. `available=False` makes it report no sibling (exercises reweighting)."""

    def __init__(
        self,
        *,
        primary_value: float,
        tolerance: float = 1.0,
        tolerance_kind: str = "relative",
        secondary_id: str = "mock-secondary",
        available: bool = True,
        delta: float = 0.0,
    ) -> None:
        self._primary_value = primary_value
        self._tolerance = tolerance
        self._tolerance_kind = tolerance_kind
        self._secondary_id = secondary_id
        self._available = available
        self._delta = delta

    def run_secondary(
        self,
        *,
        primary_simulator_id: str,
        observable: str,
    ) -> SecondaryRun | None:
        del primary_simulator_id, observable
        if not self._available:
            return None
        kind = self._tolerance_kind
        if kind not in ("absolute", "relative", "mixed"):
            kind = "relative"
        return SecondaryRun(
            secondary_simulator_id=self._secondary_id,
            secondary_value=self._primary_value + self._delta,
            tolerance=self._tolerance,
            tolerance_kind=kind,  # type: ignore[arg-type]
        )


def mock_catalog() -> Catalog:
    """An empty in-memory catalog (supplies version_hash; domain comes from adapter)."""
    root = Path(tempfile.mkdtemp(prefix="validation-mock-catalog-"))
    return Catalog.mock_factory(root)


def mock_cross_runner(primary_value: float, *, available: bool = True) -> CrossSimulatorRunner:
    """A fixed-agreement cross-simulator runner for mock-mode portfolio runs."""
    return AgreeingCrossSimulatorRunner(primary_value=primary_value, available=available)


__all__ = ["AgreeingCrossSimulatorRunner", "mock_catalog", "mock_cross_runner"]
