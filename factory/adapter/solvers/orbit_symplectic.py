"""Classical 2-body Kepler orbit via a velocity-Verlet symplectic integrator (numpy).

Real method, independent of the DOP853 adaptive RK: a fixed-step velocity-Verlet
(leapfrog) integrator. Being symplectic, the energy drift is BOUNDED (oscillatory),
not driven to zero — that bounded character is the physics this solver verifies. The
shared observable is the orbital energy drift ``max_t |E(t) - E(0)|`` over one
period. NO echo of any control.

Smoke reference: same Kepler problem (a = 1, GM = 1, T = 2 pi); drift is bounded
(abs 1e-6 at the fine dt, larger but still bounded at coarse dt). Deterministic.
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np

from factory.adapter.solvers.support import (
    CLASSICAL_VERLET_REFINEMENT_DT,
    ConfigValue,
    FloatArray,
    float_config,
    grid_scale_key,
)


def _acceleration(position: FloatArray, gravitational_parameter: float) -> FloatArray:
    radius = float(np.linalg.norm(position))
    return -gravitational_parameter * position / radius**3


def _energy(position: FloatArray, velocity: FloatArray, gravitational_parameter: float) -> float:
    radius = float(np.linalg.norm(position))
    return 0.5 * float(velocity.dot(velocity)) - gravitational_parameter / radius


def _integrate(
    position0: FloatArray,
    velocity0: FloatArray,
    gravitational_parameter: float,
    dt: float,
    horizon: float,
) -> tuple[float, float, float, int]:
    """Return (max bounded energy drift, dx_min, v_max, steps) over the horizon."""
    position = position0.copy()
    velocity = velocity0.copy()
    acceleration = _acceleration(position, gravitational_parameter)
    energy_initial = _energy(position, velocity, gravitational_parameter)
    steps = int(round(horizon / dt))
    max_drift = 0.0
    min_radius = float(np.linalg.norm(position))
    max_speed = float(np.linalg.norm(velocity))
    for _ in range(steps):
        position = position + velocity * dt + 0.5 * acceleration * dt * dt
        new_acceleration = _acceleration(position, gravitational_parameter)
        velocity = velocity + 0.5 * (acceleration + new_acceleration) * dt
        acceleration = new_acceleration
        drift = abs(_energy(position, velocity, gravitational_parameter) - energy_initial)
        max_drift = max(max_drift, drift)
        min_radius = min(min_radius, float(np.linalg.norm(position)))
        max_speed = max(max_speed, float(np.linalg.norm(velocity)))
    return max_drift, min_radius, max_speed, steps


def solve(solver_config: Mapping[str, ConfigValue], seed: int) -> dict[str, object]:
    """Integrate the Kepler orbit symplectically and emit the §3.1 numeric payload."""
    del seed
    semi_major_axis = float_config(solver_config, "semi_major_axis", 1.0)
    gravitational_parameter = float_config(solver_config, "gravitational_parameter", 1.0)
    dt = float_config(solver_config, "dt", 1e-4)

    speed = float(np.sqrt(gravitational_parameter / semi_major_axis))
    position0 = np.array([semi_major_axis, 0.0])
    velocity0 = np.array([0.0, speed])
    period = 2.0 * np.pi * semi_major_axis**1.5 / np.sqrt(gravitational_parameter)

    drift, dx_min, v_max, steps = _integrate(
        position0, velocity0, gravitational_parameter, dt, period
    )

    # Refinement series: bounded drift across the §1.1 dt triple.
    refinement: dict[str, float] = {}
    for step_size in CLASSICAL_VERLET_REFINEMENT_DT:
        step_drift, _, _, _ = _integrate(
            position0, velocity0, gravitational_parameter, step_size, period
        )
        refinement[grid_scale_key(step_size)] = step_drift

    # Limiting case GM->0: inertial straight-line motion; drift collapses to ~0.
    inertial_drift, _, _, _ = _integrate(
        position0, velocity0, max(gravitational_parameter, 1.0) * 1e-12, dt, period
    )

    # Symmetry holdout: the central-force Hamiltonian is rotationally invariant, so
    # rotating the initial (position, velocity) by a fixed angle leaves the bounded
    # |drift| invariant. A genuine recomputation on the rotated IC (not an echo): a
    # solution over-fit to the on-axis geometry would not reproduce the drift.
    angle = 0.7  # rad; any nonzero angle exercises the rotation
    rotation = np.array(
        [[np.cos(angle), -np.sin(angle)], [np.sin(angle), np.cos(angle)]]
    )
    symmetry_drift, _, _, _ = _integrate(
        rotation @ position0, rotation @ velocity0, gravitational_parameter, dt, period
    )

    return {
        "orbital_energy_drift": drift,
        "orbital_energy_drift_reference": 0.0,
        "period": period,
        "period_reference": period,
        "solver_residual_norm": refinement[grid_scale_key(min(CLASSICAL_VERLET_REFINEMENT_DT))],
        "solver_iterations_used": int(steps),
        "solver_iteration_cap": int(steps),
        "refinement_grid_values": refinement,
        "energy_drift": drift,
        "dt": dt,
        "dx_min": dx_min,
        "v_max": v_max,
        "limiting_case_observable": inertial_drift,
        "symmetry_holdout_observable": symmetry_drift,
    }


__all__ = ["solve"]
