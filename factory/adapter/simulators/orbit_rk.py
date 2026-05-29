"""Real adapter: classical 2-body Kepler orbit via scipy DOP853 adaptive RK."""

from __future__ import annotations

from collections.abc import Mapping

from factory.adapter.registry import register, register_mock
from factory.adapter.simulators.mock_adapter import FixtureMockAdapter
from factory.adapter.simulators.solver_adapter import (
    ConfigValue,
    SolverAdapter,
    numeric_control,
)
from factory.adapter.solvers.support import classical_rk_tier_config
from factory.artifacts import ExperimentSpec

_SIMULATOR_ID = "classical-orbit-rk"
_DOMAIN_KEYS = ("energy_drift", "dt", "dx_min", "v_max")


@register
class OrbitRkAdapter(SolverAdapter):
    """DOP853 Kepler orbit adapter; shared observable is the orbital energy drift."""

    simulator_id = _SIMULATOR_ID
    domain = "classical-dynamics"
    entrypoint = "factory.adapter.solvers.orbit_rk:solve"
    execution_mode = "in_process"
    pre_registered_metric = "orbital_energy_drift"
    secondary_observable = "period"
    time_dependent = True

    def tier_config(self, tier_name: str) -> dict[str, ConfigValue]:
        return classical_rk_tier_config(tier_name)

    def problem_config(self, spec: ExperimentSpec) -> dict[str, ConfigValue]:
        controls = spec.control_definition.baseline_config
        return {
            "semi_major_axis": numeric_control(controls, "semi_major_axis", 1.0),
            "gravitational_parameter": numeric_control(controls, "gravitational_parameter", 1.0),
        }

    def domain_required_keys(self) -> tuple[str, ...]:
        return _DOMAIN_KEYS

    def _conservation_diagnostics(self, values: Mapping[str, object]) -> dict[str, float]:
        return {"energy_drift": self._float(values, "energy_drift")}


@register_mock(_SIMULATOR_ID)
class OrbitRkMockAdapter(FixtureMockAdapter, OrbitRkAdapter):
    """Fixture-backed mock for the DOP853 orbit adapter."""

    simulator_id = _SIMULATOR_ID


__all__ = ["OrbitRkAdapter", "OrbitRkMockAdapter"]
