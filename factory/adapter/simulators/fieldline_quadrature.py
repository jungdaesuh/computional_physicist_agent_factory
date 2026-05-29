"""Real adapter: plasma rotational transform via flux-surface average quadrature."""

from __future__ import annotations

from collections.abc import Mapping

from factory.adapter.registry import register, register_mock
from factory.adapter.simulators.mock_adapter import FixtureMockAdapter
from factory.adapter.simulators.solver_adapter import (
    ConfigValue,
    SolverAdapter,
    numeric_control,
)
from factory.adapter.solvers.support import plasma_tier_config
from factory.artifacts import ExperimentSpec

_SIMULATOR_ID = "fieldline-quadrature"
_DOMAIN_KEYS = ("div_B",)


@register
class FieldlineQuadratureAdapter(SolverAdapter):
    """Surface-average quadrature rotational-transform adapter (no ODE trace)."""

    simulator_id = _SIMULATOR_ID
    domain = "plasma-fieldline"
    entrypoint = "factory.adapter.solvers.fieldline_quadrature:solve"
    execution_mode = "in_process"
    pre_registered_metric = "rotational_transform"
    time_dependent = False

    def tier_config(self, tier_name: str) -> dict[str, ConfigValue]:
        return plasma_tier_config(tier_name)

    def problem_config(self, spec: ExperimentSpec) -> dict[str, ConfigValue]:
        controls = spec.control_definition.baseline_config
        return {
            "major_radius": numeric_control(controls, "major_radius", 3.0),
            "minor_radius": numeric_control(controls, "minor_radius", 0.5),
            "b_theta": numeric_control(controls, "b_theta", 0.1),
            "b_phi": numeric_control(controls, "b_phi", 2.0),
            "non_axisymmetric_perturbation": numeric_control(
                controls, "non_axisymmetric_perturbation", 0.0
            ),
        }

    def domain_required_keys(self) -> tuple[str, ...]:
        return _DOMAIN_KEYS

    def _conservation_diagnostics(self, values: Mapping[str, object]) -> dict[str, float]:
        return {"div_B": self._float(values, "div_B")}


@register_mock(_SIMULATOR_ID)
class FieldlineQuadratureMockAdapter(FixtureMockAdapter, FieldlineQuadratureAdapter):
    """Fixture-backed mock for the quadrature adapter."""

    simulator_id = _SIMULATOR_ID


__all__ = ["FieldlineQuadratureAdapter", "FieldlineQuadratureMockAdapter"]
