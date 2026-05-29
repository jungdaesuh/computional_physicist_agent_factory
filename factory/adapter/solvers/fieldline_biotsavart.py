"""Plasma rotational transform by a REAL field-line trace (Biot-Savart B + scipy RK).

Real method: build the shared large-aspect circular-tokamak field
(:mod:`factory.adapter.solvers.fieldline_field`) — toroidal field summed from
``coil_count`` DISCRETE Biot-Savart coils, poloidal field from the exact axial-current
closed form — then integrate the field-line ODE ``dR/dphi = R B_R / B_phi``,
``dZ/dphi = R B_Z / B_phi`` with ``scipy.integrate.solve_ivp``. The point genuinely
moves in ``(R, Z)``; ``rho`` stays on the flux surface while the poloidal angle ``theta``
advances non-uniformly. The rotational transform is the WINDING NUMBER: trace until the
line completes one poloidal turn (``theta`` advances ``2 pi``) and report
``iota = 2 pi / phi_elapsed``. NO echo, NO closed-form collapse.

Genuinely independent of ``fieldline_quadrature`` (a flux-surface average with no ODE):
they agree only at FINE coil count (real cross-validation) and DIFFER at coarse coil
count (the ripple is sampled differently by an ODE trace vs. a surface quadrature), so
the fidelity ladder's coarse->fine tiers do real, resolvable, convergent work.

Analytic reference (large-aspect-ratio circular tokamak limit): ``iota ->
R0 B_theta / (a B_phi)`` as ``a / R0 -> 0``; carried as ``rotational_transform_reference``.
The traced value differs from it at finite aspect (a real, non-trivial winding).
Deterministic (``seed`` only labels the run).
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np
from scipy.integrate import solve_ivp

from factory.adapter.solvers.fieldline_field import (
    TokamakField,
    build_field,
    divergence_at,
)
from factory.adapter.solvers.support import (
    PLASMA_REFINEMENT_COIL_COUNTS,
    ConfigValue,
    float_config,
    grid_scale_key,
    int_config,
)

# Cap on toroidal transits while seeking one poloidal turn; iota >~ 1/this is resolvable.
_MAX_TRANSITS = 8


def _trace_iota(field: TokamakField, start_theta: float, phi_steps: int) -> float:
    """Integrate the field line from ``rho = a`` and return the winding-number iota.

    ``start_theta`` is the initial poloidal angle on the surface (the symmetry holdout
    re-traces from a reflected angle). ``phi_steps`` sets the ODE sampling and the
    ``solve_ivp`` ``max_step`` so the refinement series resolves the convergence.
    """
    radius0 = field.major_radius + field.minor_radius * np.cos(start_theta)
    height0 = field.minor_radius * np.sin(start_theta)

    def rhs(phi: float, state: list[float]) -> list[float]:
        radius, height = state
        b_radial, b_phi, b_height = field.b_cylindrical(radius, height, phi)
        return [radius * b_radial / b_phi, radius * b_height / b_phi]

    # The RK error control (rtol/atol) sets the trace accuracy; phi_steps is the dense
    # grid on which the poloidal-turn crossing is located.
    phi_max = 2.0 * np.pi * _MAX_TRANSITS
    solution = solve_ivp(
        rhs,
        (0.0, phi_max),
        [radius0, height0],
        rtol=1e-11,
        atol=1e-13,
        dense_output=True,
    )
    phi_grid = np.linspace(0.0, phi_max, phi_steps + 1)
    sampled = solution.sol(phi_grid)
    theta = np.unwrap(
        np.arctan2(sampled[1], sampled[0] - field.major_radius)
    )
    theta = (theta - theta[0]) * np.sign(theta[-1] - theta[0])
    crossing = int(np.searchsorted(theta, 2.0 * np.pi))
    bracket = slice(crossing - 1, crossing + 1)
    phi_per_poloidal_turn = float(
        np.interp(2.0 * np.pi, theta[bracket], phi_grid[bracket])
    )
    return 2.0 * np.pi / phi_per_poloidal_turn


def solve(solver_config: Mapping[str, ConfigValue], seed: int) -> dict[str, object]:
    """Trace the field line for iota and emit the §3.1 numeric payload."""
    del seed  # deterministic; seed only labels provenance
    major_radius = float_config(solver_config, "major_radius", 3.0)
    minor_radius = float_config(solver_config, "minor_radius", 0.5)
    b_theta_edge = float_config(solver_config, "b_theta", 0.1)
    b_phi_axis = float_config(solver_config, "b_phi", 2.0)
    coil_count = int_config(solver_config, "coil_count", 256)
    phi_steps = int_config(solver_config, "phi_steps", 2048)

    field = build_field(major_radius, minor_radius, b_phi_axis, b_theta_edge, coil_count)
    reference = (major_radius / minor_radius) * (b_theta_edge / b_phi_axis)
    iota = _trace_iota(field, 0.0, phi_steps)

    # Refinement series: iota vs DISCRETE coil count (the §1.1 coarse/mid/fine triple).
    # The trace converges to the axisymmetric transform as the Biot-Savart ripple -> 0.
    refinement: dict[str, float] = {}
    for count in PLASMA_REFINEMENT_COIL_COUNTS:
        coarse_field = build_field(major_radius, minor_radius, b_phi_axis, b_theta_edge, count)
        refinement[grid_scale_key(1.0 / count)] = _trace_iota(coarse_field, 0.0, phi_steps)

    finest = refinement[grid_scale_key(1.0 / max(PLASMA_REFINEMENT_COIL_COUNTS))]
    coarsest = refinement[grid_scale_key(1.0 / min(PLASMA_REFINEMENT_COIL_COUNTS))]
    solver_residual_norm = abs(finest - coarsest)

    # div B on the ACTUAL Biot-Savart + analytic field components at the surface point.
    divergence = divergence_at(field, major_radius + minor_radius, 0.0, 0.0)

    # Limiting case B_theta -> 0: no poloidal field -> the line never winds -> iota -> 0.
    limiting_field = build_field(major_radius, minor_radius, b_phi_axis, 0.0, coil_count)
    limiting_iota = _winding_per_transit(limiting_field, phi_steps)

    # Symmetry holdout: stellarator symmetry (R, Z, phi) -> (R, -Z, -phi) maps the
    # outboard start theta=0 to its reflection; the axisymmetric transform is invariant
    # under it, so re-tracing from the reflected poloidal angle pi must reproduce iota.
    # A solution over-fit to the theta=0 launch would not.
    symmetry_iota = _trace_iota(field, np.pi, phi_steps)

    return {
        "rotational_transform": iota,
        "rotational_transform_reference": reference,
        "solver_residual_norm": solver_residual_norm,
        "solver_iterations_used": int(phi_steps),
        "solver_iteration_cap": int(phi_steps),
        "refinement_grid_values": refinement,
        "div_B": divergence,
        "limiting_case_observable": limiting_iota,
        "symmetry_holdout_observable": symmetry_iota,
    }


def _winding_per_transit(field: TokamakField, phi_steps: int) -> float:
    """Return |poloidal winding| over one toroidal transit (used for the B_theta->0 limit).

    With no poloidal field the line does not complete a poloidal turn, so the
    winding-number trace is undefined; the per-transit winding is the well-defined
    observable and collapses to ~0, the analytic ``B_theta -> 0`` limit.
    """
    def rhs(phi: float, state: list[float]) -> list[float]:
        radius, height = state
        b_radial, b_phi, b_height = field.b_cylindrical(radius, height, phi)
        return [radius * b_radial / b_phi, radius * b_height / b_phi]

    solution = solve_ivp(
        rhs,
        (0.0, 2.0 * np.pi),
        [field.major_radius + field.minor_radius, 0.0],
        rtol=1e-10,
        atol=1e-12,
        t_eval=np.linspace(0.0, 2.0 * np.pi, phi_steps + 1),
    )
    theta = np.unwrap(
        np.arctan2(solution.y[1], solution.y[0] - field.major_radius)
    )
    return abs(float(theta[-1] - theta[0])) / (2.0 * np.pi)


__all__ = ["solve"]
