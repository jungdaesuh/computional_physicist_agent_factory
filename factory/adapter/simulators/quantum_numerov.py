"""Real adapter: quantum-1d ground-state energy via Numerov shooting (pure numpy)."""

from __future__ import annotations

from collections.abc import Mapping

from factory.adapter.registry import register, register_mock
from factory.adapter.simulators.mock_adapter import FixtureMockAdapter
from factory.adapter.simulators.solver_adapter import (
    ConfigValue,
    SolverAdapter,
    numeric_control,
)
from factory.adapter.solvers.support import quantum_tier_config
from factory.artifacts import ExperimentSpec

_SIMULATOR_ID = "quantum1d-schrodinger-numerov"
_DOMAIN_KEYS = ("normalization_residual", "virial_residual")
_VALID_POTENTIALS = ("infinite_square_well", "harmonic")


@register
class QuantumNumerovAdapter(SolverAdapter):
    """Numerov shooting + bisection ground-state energy adapter."""

    simulator_id = _SIMULATOR_ID
    domain = "quantum-1d"
    entrypoint = "factory.adapter.solvers.quantum_numerov:solve"
    execution_mode = "in_process"
    pre_registered_metric = "ground_state_energy"
    time_dependent = False

    def tier_config(self, tier_name: str) -> dict[str, ConfigValue]:
        # Numerov needs more shooting points for tight bisection; reuse the quantum
        # grid ladder but drop the box_length (the well/harmonic carries its own span).
        config = quantum_tier_config(tier_name)
        return {"grid_points": int(config["grid_points"]) * 4 + 1}

    def problem_config(self, spec: ExperimentSpec) -> dict[str, ConfigValue]:
        controls = spec.control_definition.baseline_config
        potential = str(controls.get("potential", "infinite_square_well"))
        if potential not in _VALID_POTENTIALS:
            potential = "infinite_square_well"
        return {
            "potential": potential,
            "well_length": numeric_control(controls, "well_length", 1.0),
            "omega": numeric_control(controls, "omega", 1.0),
            "box_length": numeric_control(controls, "box_length", 20.0),
        }

    def domain_required_keys(self) -> tuple[str, ...]:
        return _DOMAIN_KEYS

    def _conservation_diagnostics(self, values: Mapping[str, object]) -> dict[str, float]:
        return {
            "normalization_residual": self._float(values, "normalization_residual"),
            "virial_residual": self._float(values, "virial_residual"),
        }


@register_mock(_SIMULATOR_ID)
class QuantumNumerovMockAdapter(FixtureMockAdapter, QuantumNumerovAdapter):
    """Fixture-backed mock for the Numerov adapter."""

    simulator_id = _SIMULATOR_ID


__all__ = ["QuantumNumerovAdapter", "QuantumNumerovMockAdapter"]
