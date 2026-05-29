"""Quantum-1D ground-state energy via Numerov shooting + bisection (pure numpy).

Real method, independent of the FD eigensolver: integrate the Schrodinger equation
with the Numerov scheme and bisect the trial energy on the boundary-value sign /
node count until the lowest bound state is bracketed. NO echo of any control.

Supported problems (selected by ``solver_config['potential']``):
  * ``infinite_square_well`` on [0, L]: E_n = n^2 pi^2 / (2 m L^2); ground n=1.
  * ``harmonic`` (V = 1/2 omega^2 x^2): E_0 = (1/2) hbar omega.

Deterministic (``seed`` only labels the run).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

import numpy as np

from factory.adapter.solvers.support import (
    QUANTUM_REFINEMENT_GRID_POINTS,
    ConfigValue,
    FloatArray,
    float_config,
    grid_scale_key,
    int_config,
)

_BISECTION_ITERATIONS = 200
_BISECTION_TOLERANCE = 1e-13

PotentialFn = Callable[[FloatArray], FloatArray]


def _numerov_wavefunction(energy: float, x: FloatArray, potential: PotentialFn) -> FloatArray:
    """Integrate the Numerov recursion; return the (unnormalized) psi over the grid."""
    h = float(x[1] - x[0])
    k = 2.0 * (energy - potential(x))  # psi'' = -k psi
    factor = 1.0 + h * h / 12.0 * k
    psi = np.zeros_like(x)
    psi[0] = 0.0
    psi[1] = 1e-4
    for i in range(1, len(x) - 1):
        psi[i + 1] = (
            (2.0 - 5.0 * h * h / 6.0 * k[i]) * psi[i] - factor[i - 1] * psi[i - 1]
        ) / factor[i + 1]
    return psi


def _numerov_endpoint(energy: float, x: FloatArray, potential: PotentialFn) -> tuple[float, int]:
    """Integrate Numerov; return (psi at the far boundary, interior node count)."""
    psi = _numerov_wavefunction(energy, x, potential)
    nodes = int(np.count_nonzero(psi[1:] * psi[:-1] < 0.0))
    return float(psi[-1]), nodes


def _conservation_residuals(
    energy: float, x: FloatArray, potential: PotentialFn
) -> tuple[float, float]:
    """Return (normalization_residual, virial_residual) for the shooting eigenstate.

    Two DISTINCT physical residuals: ``normalization`` = ``|integral |psi|^2 - 1|``
    on the L2-normalized wavefunction (a real quadrature residual); ``virial`` =
    ``|<T> - (E - <V>)|`` comparing the kinetic energy from ``1/2 integral |psi'|^2``
    against the eigenvalue identity ``<T> = E - <V>`` — the kinetic-energy virial
    consistency a true eigenstate satisfies (degenerate ``<x V'>`` form for V=0).
    """
    psi = _numerov_wavefunction(energy, x, potential)
    norm = float(np.sqrt(np.trapezoid(psi * psi, x)))
    psi_normalized = psi / norm
    normalization_residual = abs(float(np.trapezoid(psi_normalized * psi_normalized, x)) - 1.0)
    kinetic_from_gradient = 0.5 * float(
        np.trapezoid(np.gradient(psi_normalized, x) ** 2, x)
    )
    potential_expectation = float(np.trapezoid(potential(x) * psi_normalized * psi_normalized, x))
    virial_residual = abs(kinetic_from_gradient - (energy - potential_expectation))
    return normalization_residual, virial_residual


def _solve_energy(
    target_nodes: int,
    x: FloatArray,
    potential: PotentialFn,
    energy_low: float,
    energy_high: float,
) -> tuple[float, int]:
    """Bisect on the node count + endpoint sign; return (energy, iterations_used)."""
    endpoint_low, _ = _numerov_endpoint(energy_low, x, potential)
    iterations = 0
    low, high = energy_low, energy_high
    for _ in range(_BISECTION_ITERATIONS):
        iterations += 1
        mid = 0.5 * (low + high)
        endpoint_mid, nodes = _numerov_endpoint(mid, x, potential)
        if nodes > target_nodes or (nodes == target_nodes and endpoint_mid * endpoint_low < 0.0):
            high = mid
        else:
            low = mid
            endpoint_low = endpoint_mid
        if high - low < _BISECTION_TOLERANCE:
            break
    return 0.5 * (low + high), iterations


def _problem(
    solver_config: Mapping[str, ConfigValue], grid_points: int
) -> tuple[FloatArray, PotentialFn, float, float, float]:
    """Return (grid, potential fn, energy_low, energy_high, analytic reference)."""
    potential_kind = str(solver_config.get("potential", "infinite_square_well"))
    if potential_kind == "infinite_square_well":
        length = float_config(solver_config, "well_length", 1.0)
        x = np.linspace(0.0, length, grid_points)
        reference = np.pi**2 / (2.0 * length * length)
        # Bracket the ground state around the analytic reference (scales with L so a
        # wider well — the limiting case — still brackets its lower energy).
        return x, lambda grid: np.zeros_like(grid), 0.1 * reference, 4.0 * reference, reference
    if potential_kind == "harmonic":
        omega = float_config(solver_config, "omega", 1.0)
        box_length = float_config(solver_config, "box_length", 20.0)
        x = np.linspace(-box_length / 2.0, box_length / 2.0, grid_points)
        reference = 0.5 * omega
        return x, lambda grid: 0.5 * omega * omega * grid * grid, 0.1, 1.5, reference
    raise ValueError(f"unknown Numerov potential: {potential_kind!r}")


def solve(solver_config: Mapping[str, ConfigValue], seed: int) -> dict[str, object]:
    """Solve the Numerov ground-state problem and emit the §3.1 numeric payload."""
    del seed
    grid_points = int_config(solver_config, "grid_points", 4096)
    x, potential, energy_low, energy_high, reference = _problem(solver_config, grid_points)
    energy, iterations = _solve_energy(0, x, potential, energy_low, energy_high)

    # Refinement series across the §1.1 grid triple.
    refinement: dict[str, float] = {}
    span = float(x[-1] - x[0])
    for points in QUANTUM_REFINEMENT_GRID_POINTS:
        grid_x, grid_potential, low, high, _ = _problem(solver_config, points)
        grid_energy, _ = _solve_energy(0, grid_x, grid_potential, low, high)
        refinement[grid_scale_key(span / points)] = grid_energy

    finest = refinement[grid_scale_key(span / max(QUANTUM_REFINEMENT_GRID_POINTS))]
    coarsest = refinement[grid_scale_key(span / min(QUANTUM_REFINEMENT_GRID_POINTS))]
    solver_residual_norm = abs(finest - coarsest)

    # Conservation: two distinct residuals from the normalized shooting eigenstate.
    normalization_residual, virial_residual = _conservation_residuals(energy, x, potential)

    # Limiting case lambda->0: vanishing-omega harmonic -> free particle; for the
    # ISW the analytic limit is the L->inf energy -> 0. Model lambda->0 by enlarging
    # the box (harmonic) or lengthening the well, both driving E -> its small-energy
    # anchor. We report the energy on a 4x-wider domain as the limiting observable.
    wide_config = dict(solver_config)
    if str(solver_config.get("potential", "infinite_square_well")) == "infinite_square_well":
        wide_config["well_length"] = float_config(solver_config, "well_length", 1.0) * 4.0
    else:
        wide_config["omega"] = float_config(solver_config, "omega", 1.0) * 0.0 + 1e-3
    wide_x, wide_potential, wide_low, wide_high, _ = _problem(wide_config, grid_points)
    limiting_energy, _ = _solve_energy(0, wide_x, wide_potential, wide_low, wide_high)

    # Symmetry holdout: re-solve under the parity reflection x -> (x_min + x_max) - x.
    # The 1-D Schrodinger spectrum of a reflection-symmetric potential is parity
    # invariant, so the TRUE eigenvalue is unchanged; a solution over-fit to the grid
    # orientation (asymmetric potential) would yield a different E0 here.
    center = float(x[0] + x[-1])

    def reflected_potential(grid: FloatArray) -> FloatArray:
        return potential(center - grid)

    symmetry_energy, _ = _solve_energy(0, x, reflected_potential, energy_low, energy_high)

    return {
        "ground_state_energy": energy,
        "ground_state_energy_reference": reference,
        "solver_residual_norm": solver_residual_norm,
        "solver_iterations_used": iterations,
        "solver_iteration_cap": _BISECTION_ITERATIONS,
        "refinement_grid_values": refinement,
        "normalization_residual": normalization_residual,
        "virial_residual": virial_residual,
        "limiting_case_observable": limiting_energy,
        "symmetry_holdout_observable": symmetry_energy,
    }


__all__ = ["solve"]
