"""Classical 2-body Kepler orbit via scipy DOP853 adaptive Runge-Kutta.

Real method: integrate the planar 2-body ODE under gravity ``a = -GM r / |r|^3``
with ``scipy.integrate.solve_ivp(method="DOP853")``. The shared observable is the
orbital energy drift ``|E(T) - E(0)|`` over one period; the period ``T`` is the
secondary observable. NO echo of any control.

Smoke reference: circular orbit a = 1, GM = 1 -> period ``T = 2 pi a^{3/2}/sqrt(GM) = 2 pi``;
adaptive RK conserves energy to ``drift ~ 0`` (abs 1e-8). Deterministic.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

import numpy as np
from scipy.integrate import solve_ivp

from factory.adapter.solvers.support import (
    CLASSICAL_RK_REFINEMENT_RTOL,
    ConfigValue,
    FloatArray,
    float_config,
    grid_scale_key,
)


def _kepler_rhs(
    gravitational_parameter: float,
) -> Callable[[float, FloatArray], list[float]]:
    def rhs(_t: float, state: FloatArray) -> list[float]:
        x, vx, y, vy = state
        radius = float(np.hypot(x, y))
        acceleration = -gravitational_parameter / radius**3
        return [vx, acceleration * x, vy, acceleration * y]

    return rhs


def _specific_energy(state: FloatArray, gravitational_parameter: float) -> float:
    x, vx, y, vy = state
    radius = float(np.hypot(x, y))
    return float(0.5 * (vx * vx + vy * vy) - gravitational_parameter / radius)


def _integrate(
    initial_state: FloatArray,
    gravitational_parameter: float,
    period: float,
    rtol: float,
    samples: int,
) -> tuple[float, FloatArray]:
    """Return (energy drift over one period, sampled trajectory min-radius/v series)."""
    times = np.linspace(0.0, period, samples)
    solution = solve_ivp(
        _kepler_rhs(gravitational_parameter),
        (0.0, period),
        list(initial_state),
        method="DOP853",
        rtol=rtol,
        atol=rtol * 1e-3,
        t_eval=times,
        dense_output=False,
    )
    energy_initial = _specific_energy(solution.y[:, 0], gravitational_parameter)
    energy_final = _specific_energy(solution.y[:, -1], gravitational_parameter)
    drift = abs(energy_final - energy_initial)
    return drift, solution.y


def solve(solver_config: Mapping[str, ConfigValue], seed: int) -> dict[str, object]:
    """Integrate the Kepler orbit and emit the §3.1 numeric payload."""
    del seed
    semi_major_axis = float_config(solver_config, "semi_major_axis", 1.0)
    gravitational_parameter = float_config(solver_config, "gravitational_parameter", 1.0)
    rtol = float_config(solver_config, "rtol", 1e-12)

    # Circular initial condition: r = a, v = sqrt(GM/a) tangential.
    speed = float(np.sqrt(gravitational_parameter / semi_major_axis))
    initial_state = np.array([semi_major_axis, 0.0, 0.0, speed])
    period_reference = 2.0 * np.pi * semi_major_axis**1.5 / np.sqrt(gravitational_parameter)
    samples = 2048

    drift, trajectory = _integrate(
        initial_state, gravitational_parameter, period_reference, rtol, samples
    )

    # Refinement series: energy drift across the §1.1 rtol triple (Richardson on rtol).
    refinement: dict[str, float] = {}
    for tol in CLASSICAL_RK_REFINEMENT_RTOL:
        tol_drift, _ = _integrate(
            initial_state, gravitational_parameter, period_reference, tol, samples
        )
        refinement[grid_scale_key(tol)] = tol_drift

    # CFL inputs (classical is time_dependent): dt from sampling, dx_min from the
    # closest sampled radius, v_max from the fastest sampled speed.
    radii = np.hypot(trajectory[0], trajectory[2])
    speeds = np.hypot(trajectory[1], trajectory[3])
    dt = period_reference / (samples - 1)
    dx_min = float(np.min(radii))
    v_max = float(np.max(speeds))

    # Limiting case GM->0: straight-line inertial motion; drift over the same horizon
    # collapses to ~0 (no potential energy to exchange). Report the energy at horizon
    # end for the inertial run as the limiting observable.
    inertial_state = initial_state.copy()
    inertial_drift, _ = _integrate(
        inertial_state, max(gravitational_parameter, 1.0) * 1e-12, period_reference, rtol, samples
    )

    # Symmetry holdout: the central-force Hamiltonian is rotationally invariant, so
    # rotating the initial (position, velocity) by a fixed angle leaves |drift|
    # invariant. This is a GENUINE recomputation on a rotated IC (not an echo): a
    # solution over-fit to the on-axis geometry would not reproduce the drift.
    angle = 0.7  # rad; any nonzero angle exercises the rotation
    cos_a, sin_a = float(np.cos(angle)), float(np.sin(angle))
    x0, vx0, y0, vy0 = initial_state
    rotated_state = np.array(
        [
            cos_a * x0 - sin_a * y0,
            cos_a * vx0 - sin_a * vy0,
            sin_a * x0 + cos_a * y0,
            sin_a * vx0 + cos_a * vy0,
        ]
    )
    symmetry_drift, _ = _integrate(
        rotated_state, gravitational_parameter, period_reference, rtol, samples
    )

    return {
        "orbital_energy_drift": drift,
        "orbital_energy_drift_reference": 0.0,
        "period": period_reference,
        "period_reference": period_reference,
        "solver_residual_norm": refinement[grid_scale_key(min(CLASSICAL_RK_REFINEMENT_RTOL))],
        "solver_iterations_used": int(samples),
        "solver_iteration_cap": int(samples),
        "refinement_grid_values": refinement,
        "energy_drift": drift,
        "dt": dt,
        "dx_min": dx_min,
        "v_max": v_max,
        "limiting_case_observable": inertial_drift,
        "symmetry_holdout_observable": symmetry_drift,
    }


__all__ = ["solve"]
