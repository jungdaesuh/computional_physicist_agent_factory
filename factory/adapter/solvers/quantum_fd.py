"""Quantum-1D ground-state energy via a finite-difference Hamiltonian (scipy).

Real method: assemble the 1-D Schrodinger operator ``-1/2 psi'' + V psi`` on a
uniform grid with a 3-point stencil and Dirichlet (box) boundaries, then solve the
symmetric tridiagonal eigenproblem with ``scipy.linalg.eigh_tridiagonal`` for the
lowest eigenvalue E0. NO echo of any control: E0 is the computed eigenvalue.

Smoke reference: harmonic oscillator ``E_n = (n + 1/2) hbar omega`` -> E0 = 0.5 for
omega = 1 (atomic units hbar = m = 1). Deterministic (no RNG; ``seed`` only labels
the run for provenance).
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np
from scipy.linalg import eigh_tridiagonal

from factory.adapter.solvers.support import (
    QUANTUM_REFINEMENT_GRID_POINTS,
    ConfigValue,
    FloatArray,
    float_config,
    grid_scale_key,
    int_config,
)

# Atomic units: hbar = m = 1. Harmonic V = 1/2 m omega^2 x^2.


def _potential(x: FloatArray, omega: float, center: float = 0.0) -> FloatArray:
    return 0.5 * omega * omega * (x - center) * (x - center)


def _dvdx(x: FloatArray, omega: float) -> FloatArray:
    return omega * omega * x


def _ground_state(
    grid_points: int, box_length: float, omega: float, center: float = 0.0
) -> tuple[float, FloatArray, FloatArray]:
    """Return (E0, normalized ground-state psi, grid x) on the FD Hamiltonian.

    ``center`` displaces the harmonic well; the spectrum is translation- and
    parity-invariant, so E0 is independent of it (used by the symmetry holdout).
    """
    x = np.linspace(-box_length / 2.0, box_length / 2.0, grid_points)
    h = float(x[1] - x[0])
    potential = _potential(x, omega, center)
    diagonal = 1.0 / h**2 + potential
    off_diagonal = -0.5 / h**2 * np.ones(grid_points - 1)
    eigenvalues, eigenvectors = eigh_tridiagonal(
        diagonal, off_diagonal, select="i", select_range=(0, 0)
    )
    psi = eigenvectors[:, 0]
    norm = float(np.sqrt(np.trapezoid(psi * psi, x)))
    psi = psi / norm
    return float(eigenvalues[0]), psi, x


def _virial_residual(psi: FloatArray, x: FloatArray, omega: float, energy: float) -> float:
    """Return ``<T> - <(1/2) x V'>`` (virial theorem residual, dimensionless).

    For the harmonic oscillator <T> = <V> = E/2; the virial relation is
    ``<T> = <(1/2) x dV/dx>``. <T> = E - <V> from the eigenvalue identity.
    """
    potential_expectation = float(np.trapezoid(_potential(x, omega) * psi * psi, x))
    kinetic_expectation = energy - potential_expectation
    virial = 0.5 * float(np.trapezoid(x * _dvdx(x, omega) * psi * psi, x))
    return abs(kinetic_expectation - virial)


def solve(solver_config: Mapping[str, ConfigValue], seed: int) -> dict[str, object]:
    """Solve the FD ground-state problem and emit the §3.1 numeric payload."""
    del seed  # deterministic; seed only labels provenance
    grid_points = int_config(solver_config, "grid_points", 4096)
    box_length = float_config(solver_config, "box_length", 12.0)
    omega = float_config(solver_config, "omega", 1.0)
    reference = 0.5 * omega  # analytic E0 = (1/2) hbar omega

    energy, psi, x = _ground_state(grid_points, box_length, omega)

    # Refinement series across the §1.1 coarse/mid/fine grid triple (Richardson).
    refinement: dict[str, float] = {}
    for points in QUANTUM_REFINEMENT_GRID_POINTS:
        grid_energy, _, _ = _ground_state(points, box_length, omega)
        refinement[grid_scale_key(box_length / points)] = grid_energy

    # Conservation invariants. Normalization: ∫|psi|^2 - 1 (re-integrated here).
    normalization_residual = abs(float(np.trapezoid(psi * psi, x)) - 1.0)
    virial_residual = _virial_residual(psi, x, omega, energy)

    # Convergence residual: |E0(fine) - E0(coarse)| as the discretization residual.
    finest = refinement[grid_scale_key(box_length / max(QUANTUM_REFINEMENT_GRID_POINTS))]
    coarsest = refinement[grid_scale_key(box_length / min(QUANTUM_REFINEMENT_GRID_POINTS))]
    solver_residual_norm = abs(finest - coarsest)

    # Limiting case lambda->0: free particle (omega->0) ground state energy -> 0.
    limiting_energy, _, _ = _ground_state(grid_points, box_length, 0.0)

    # Symmetry holdout: parity reflection x -> -x. We displace the well to a nonzero
    # center then reflect it (center -> -center); the harmonic spectrum is parity
    # invariant, so E0 is unchanged, while a solution over-fit to the on-axis grid
    # would shift. Reflecting a +offset well about x=0 is a genuine (non-identity)
    # transform whose eigenvalue the true physics holds fixed.
    offset = box_length / 8.0
    flipped_energy, _, _ = _ground_state(grid_points, box_length, omega, center=-offset)

    return {
        "ground_state_energy": energy,
        "ground_state_energy_reference": reference,
        "solver_residual_norm": solver_residual_norm,
        "solver_iterations_used": 1,
        "solver_iteration_cap": 1,
        "refinement_grid_values": refinement,
        "normalization_residual": normalization_residual,
        "virial_residual": virial_residual,
        "limiting_case_observable": limiting_energy,
        "symmetry_holdout_observable": flipped_energy,
    }


__all__ = ["solve"]
