"""Real adapter: quantum-1d ground-state energy via finite-difference (scipy)."""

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

_SIMULATOR_ID = "quantum1d-schrodinger-fd"
_DOMAIN_KEYS = ("normalization_residual", "virial_residual")


@register
class QuantumFdAdapter(SolverAdapter):
    """Finite-difference Schrodinger ground-state energy adapter."""

    simulator_id = _SIMULATOR_ID
    domain = "quantum-1d"
    entrypoint = "factory.adapter.solvers.quantum_fd:solve"
    execution_mode = "in_process"
    pre_registered_metric = "ground_state_energy"
    time_dependent = False

    def tier_config(self, tier_name: str) -> dict[str, ConfigValue]:
        return quantum_tier_config(tier_name)

    def problem_config(self, spec: ExperimentSpec) -> dict[str, ConfigValue]:
        controls = spec.control_definition.baseline_config
        return {"omega": numeric_control(controls, "omega", 1.0)}

    def domain_required_keys(self) -> tuple[str, ...]:
        return _DOMAIN_KEYS

    def _conservation_diagnostics(self, values: Mapping[str, object]) -> dict[str, float]:
        return {
            "normalization_residual": self._float(values, "normalization_residual"),
            "virial_residual": self._float(values, "virial_residual"),
        }


@register_mock(_SIMULATOR_ID)
class QuantumFdMockAdapter(FixtureMockAdapter, QuantumFdAdapter):
    """Fixture-backed mock for the finite-difference adapter."""

    simulator_id = _SIMULATOR_ID


__all__ = ["QuantumFdAdapter", "QuantumFdMockAdapter"]
