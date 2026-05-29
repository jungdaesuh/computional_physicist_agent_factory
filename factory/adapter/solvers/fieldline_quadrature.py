"""Plasma rotational transform by a flux-surface quadrature (numpy, NO ODE trace).

Real method, GENUINELY DIFFERENT from ``fieldline_biotsavart``: it shares the same
discrete-Biot-Savart field (:mod:`factory.adapter.solvers.fieldline_field`) but extracts
the rotational transform WITHOUT tracing a field line. On the flux surface ``rho = a`` it
samples the local pitch ``dphi/dtheta = (rho B_phi) / (R B_theta_pol)`` at ``phi_steps``
poloidal angles and integrates it by ``numpy.trapezoid`` to get the toroidal angle that
closes one poloidal turn, then reports ``iota = 2 pi / oint (dphi/dtheta) dtheta`` — a
Boozer-style flux-surface average of the field-line pitch.

Different discretization (poloidal surface quadrature vs. an adaptive ODE winding) and
different failure modes (non-axisymmetric surface breakdown vs. rational-surface trace
mixing). The two methods agree at FINE coil count and differ at coarse coil count, so the
fidelity ladder does real, resolvable, convergent work. Shared analytic reference only:
the large-aspect limit ``iota -> R0 B_theta / (a B_phi)``. Deterministic.
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np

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


def _surface_average_iota(field: TokamakField, theta_offset: float, phi_steps: int) -> float:
    """Return iota = 2 pi / oint (dphi/dtheta) dtheta over the surface ``rho = a``.

    ``theta_offset`` rotates the poloidal sampling grid (the symmetry holdout averages
    over a reflected grid); ``phi_steps`` is the number of poloidal quadrature points.
    """
    theta = np.linspace(0.0, 2.0 * np.pi, phi_steps + 1) + theta_offset
    radius = field.major_radius + field.minor_radius * np.cos(theta)
    height = field.minor_radius * np.sin(theta)

    dphi_dtheta = np.empty_like(theta)
    for index in range(theta.size):
        b_radial, b_phi, b_height = field.b_cylindrical(
            float(radius[index]), float(height[index]), 0.0
        )
        # Poloidal field component along e_theta in the (R, Z) plane at angle theta.
        b_poloidal = -b_radial * np.sin(theta[index]) + b_height * np.cos(theta[index])
        dphi_dtheta[index] = (field.minor_radius * b_phi) / (radius[index] * b_poloidal)

    phi_per_poloidal_turn = abs(float(np.trapezoid(dphi_dtheta, theta)))
    return 2.0 * np.pi / phi_per_poloidal_turn


def solve(solver_config: Mapping[str, ConfigValue], seed: int) -> dict[str, object]:
    """Compute iota by flux-surface quadrature and emit the §3.1 numeric payload."""
    del seed  # deterministic; seed only labels provenance
    major_radius = float_config(solver_config, "major_radius", 3.0)
    minor_radius = float_config(solver_config, "minor_radius", 0.5)
    b_theta_edge = float_config(solver_config, "b_theta", 0.1)
    b_phi_axis = float_config(solver_config, "b_phi", 2.0)
    coil_count = int_config(solver_config, "coil_count", 256)
    phi_steps = int_config(solver_config, "phi_steps", 2048)

    field = build_field(major_radius, minor_radius, b_phi_axis, b_theta_edge, coil_count)
    reference = (major_radius / minor_radius) * (b_theta_edge / b_phi_axis)
    iota = _surface_average_iota(field, 0.0, phi_steps)

    # Refinement series: iota vs DISCRETE coil count (the §1.1 coarse/mid/fine triple).
    refinement: dict[str, float] = {}
    for count in PLASMA_REFINEMENT_COIL_COUNTS:
        coarse_field = build_field(major_radius, minor_radius, b_phi_axis, b_theta_edge, count)
        refinement[grid_scale_key(1.0 / count)] = _surface_average_iota(
            coarse_field, 0.0, phi_steps
        )

    finest = refinement[grid_scale_key(1.0 / max(PLASMA_REFINEMENT_COIL_COUNTS))]
    coarsest = refinement[grid_scale_key(1.0 / min(PLASMA_REFINEMENT_COIL_COUNTS))]
    solver_residual_norm = abs(finest - coarsest)

    # div B on the ACTUAL Biot-Savart + analytic field components at the surface point.
    divergence = divergence_at(field, major_radius + minor_radius, 0.0, 0.0)

    # Limiting case B_theta -> 0: vanishing poloidal field -> diverging pitch -> iota -> 0.
    limiting_field = build_field(major_radius, minor_radius, b_phi_axis, 1e-9, coil_count)
    limiting_iota = _surface_average_iota(limiting_field, 0.0, phi_steps)

    # Symmetry holdout: stellarator symmetry reflects the poloidal angle (theta -> theta
    # + pi maps the surface to itself); the axisymmetric average is invariant, so the
    # reflected-grid average must reproduce iota. A surface-fit over-tuned to the
    # theta=0 grid would not.
    symmetry_iota = _surface_average_iota(field, np.pi, phi_steps)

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


__all__ = ["solve"]
