# cross_runner.py — Production cross-simulator runner (spec 009 §5.8.1).
#
# The real secondary solve: find the sibling via the catalog equivalence map,
# rebuild the ExperimentSpec for the sibling, load its adapter (spec 006), run it
# in a sandbox, and read back the SAME pre-registered metric. Deterministic;
# raises LOUD on a registration / contract failure (never a fabricated agreement).
# Decoupled from the check via the `CrossSimulatorRunner` protocol so the
# (expensive) solve only happens on the production path.

from __future__ import annotations

from pathlib import Path

from factory.adapter import RunArtifacts, load
from factory.artifacts import ExperimentSpec
from factory.catalog import Catalog, EquivalencePair
from factory.validation.checks.cross_simulator import SecondaryRun


class CatalogCrossSimulatorRunner:
    """Re-runs the candidate's metric on the lowest-cost catalog sibling."""

    def __init__(
        self,
        *,
        catalog: Catalog,
        experiment_spec: ExperimentSpec,
        sandbox_dir: Path,
        mock_mode: bool = False,
    ) -> None:
        self._catalog = catalog
        self._spec = experiment_spec
        self._sandbox_dir = sandbox_dir
        self._mock_mode = mock_mode

    def run_secondary(
        self,
        *,
        primary_simulator_id: str,
        observable: str,
    ) -> SecondaryRun | None:
        """Find the sibling, re-solve, and return its value of the same metric."""
        pair = self._select_pair(primary_simulator_id, observable)
        if pair is None:
            return None

        secondary_id = str(pair.cross_simulator_id)
        secondary_spec = self._spec.model_copy(
            update={"simulator_id": secondary_id, "provenance_hash": "0" * 64}
        )
        adapter = load(secondary_id, mock_mode=self._mock_mode)
        sandbox = self._sandbox_dir / "cross_simulator" / secondary_id
        artifacts: RunArtifacts = adapter.run(secondary_spec, sandbox)
        secondary_value = self._extract(artifacts, observable)

        rel, absolute = self._split_tolerance(pair)
        return SecondaryRun(
            secondary_simulator_id=secondary_id,
            secondary_value=secondary_value,
            tolerance=pair.tolerance,
            tolerance_kind=pair.tolerance_kind,
            tolerance_relative=rel,
            tolerance_absolute=absolute,
        )

    def _select_pair(self, primary_simulator_id: str, observable: str) -> EquivalencePair | None:
        """Lowest-cost sibling: deterministic by sorted cross_simulator_id."""
        candidates = [
            pair
            for pair in self._catalog.equivalence_pairs(observable)
            if str(pair.cross_simulator_id) != primary_simulator_id
        ]
        if not candidates:
            return None
        return sorted(candidates, key=lambda pair: str(pair.cross_simulator_id))[0]

    def _extract(self, artifacts: RunArtifacts, observable: str) -> float:
        """Read the shared observable; loud if the sibling did not emit it."""
        if observable not in artifacts.observables:
            raise KeyError(
                f"cross-simulator sibling did not emit observable {observable!r}"
            )
        return float(artifacts.observables[observable])

    def _split_tolerance(self, pair: EquivalencePair) -> tuple[float | None, float | None]:
        """Map the pair onto its (relative, absolute) legs per ``tolerance_kind``.

        ``relative``/``absolute`` carry exactly one leg (the single scalar). For
        ``mixed`` (ASME V&V 20 max-rule) BOTH legs are returned distinctly when the
        pair pins ``tolerance_relative``/``tolerance_absolute``; when an older pair
        lacks them the single ``tolerance`` scalar back-fills both (degenerate
        max-rule), so a legacy mixed row never silently loses its bound.
        """
        if pair.tolerance_kind == "relative":
            return pair.tolerance, None
        if pair.tolerance_kind == "absolute":
            return None, pair.tolerance
        relative = (
            pair.tolerance_relative if pair.tolerance_relative is not None else pair.tolerance
        )
        absolute = (
            pair.tolerance_absolute if pair.tolerance_absolute is not None else pair.tolerance
        )
        return relative, absolute


__all__ = ["CatalogCrossSimulatorRunner"]
