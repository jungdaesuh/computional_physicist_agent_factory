"""Shared solver support: tier->config knobs (§1.1) and pure numeric helpers.

This module is the SSOT for the per-family fidelity-tier discretization knobs the
adapter binds (the contract §1.1 coarse->fine ladder). It imports nothing from
``factory`` so the solvers stay sandbox-safe (loadable by file path under the
trusted-solver allowlist). Values are plain JSON scalars.

The ``refinement_grid_values`` series each solver emits is computed by running the
solver at THREE resolutions (the §1.1 convergence series feeding Richardson). The
tier's own knob selects the *primary* resolution; the refinement series spans the
coarse/mid/fine triple regardless of tier so the spec-009 refinement check always
has >=3 entries.
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np
from numpy.typing import NDArray

ConfigValue = float | int | str | bool
FloatArray = NDArray[np.float64]

# Phase-A ladder tier names that bind to a solver config (surrogate routes to the
# surrogate, never the adapter, so it is absent here).
_DEFAULT_TIER = "oracle"


# --- Quantum-1D (FD + Numerov): grid points N + box length L -----------------
_QUANTUM_TIERS: dict[str, dict[str, ConfigValue]] = {
    "dry_run": {"grid_points": 256, "box_length": 8.0},
    "mid_fidelity": {"grid_points": 1024, "box_length": 10.0},
    "oracle": {"grid_points": 4096, "box_length": 12.0},
}
# The coarse/mid/fine grid-point triple for the Richardson refinement series.
QUANTUM_REFINEMENT_GRID_POINTS: tuple[int, ...] = (256, 1024, 4096)

# --- Classical (RK + Verlet): rtol (RK) / dt (Verlet) ------------------------
_CLASSICAL_RK_TIERS: dict[str, dict[str, ConfigValue]] = {
    "dry_run": {"rtol": 1e-6},
    "mid_fidelity": {"rtol": 1e-9},
    "oracle": {"rtol": 1e-12},
}
CLASSICAL_RK_REFINEMENT_RTOL: tuple[float, ...] = (1e-6, 1e-9, 1e-12)

_CLASSICAL_VERLET_TIERS: dict[str, dict[str, ConfigValue]] = {
    "dry_run": {"dt": 1e-2},
    "mid_fidelity": {"dt": 1e-3},
    "oracle": {"dt": 1e-4},
}
CLASSICAL_VERLET_REFINEMENT_DT: tuple[float, ...] = (1e-2, 1e-3, 1e-4)

# --- Plasma (Biot-Savart + quadrature): toroidal-coil count + phi/theta steps -
# ``coil_count`` is the number of discrete toroidal-field coils summed by Biot-Savart;
# the field approaches the axisymmetric 1/R guide field as it grows, so it is the
# dominant fidelity knob (coarse coil count -> resolvable ripple, fine -> converged).
# ``phi_steps`` is the field-line ODE / surface-quadrature resolution within a tier.
_PLASMA_TIERS: dict[str, dict[str, ConfigValue]] = {
    "dry_run": {"coil_count": 16, "phi_steps": 256},
    "mid_fidelity": {"coil_count": 64, "phi_steps": 1024},
    "oracle": {"coil_count": 256, "phi_steps": 2048},
}
# The coarse/mid/fine coil-count triple for the cross-method Richardson refinement.
PLASMA_REFINEMENT_COIL_COUNTS: tuple[int, ...] = (16, 64, 256)


def quantum_tier_config(tier_name: str) -> dict[str, ConfigValue]:
    """Return the quantum-1d solver knobs for a fidelity tier."""
    return dict(_QUANTUM_TIERS.get(tier_name, _QUANTUM_TIERS[_DEFAULT_TIER]))


def classical_rk_tier_config(tier_name: str) -> dict[str, ConfigValue]:
    """Return the classical RK (DOP853) solver knobs for a fidelity tier."""
    return dict(_CLASSICAL_RK_TIERS.get(tier_name, _CLASSICAL_RK_TIERS[_DEFAULT_TIER]))


def classical_verlet_tier_config(tier_name: str) -> dict[str, ConfigValue]:
    """Return the velocity-Verlet solver knobs for a fidelity tier."""
    return dict(_CLASSICAL_VERLET_TIERS.get(tier_name, _CLASSICAL_VERLET_TIERS[_DEFAULT_TIER]))


def plasma_tier_config(tier_name: str) -> dict[str, ConfigValue]:
    """Return the plasma field-line solver knobs for a fidelity tier."""
    return dict(_PLASMA_TIERS.get(tier_name, _PLASMA_TIERS[_DEFAULT_TIER]))


def grid_scale_key(value: float) -> str:
    """Return a stable string key for a grid scale used in refinement maps.

    Refinement maps are ``dict[str grid-scale -> float metric]``; the key must be
    deterministic and JSON-safe. Uses ``repr``-style fixed formatting.
    """
    return format(float(value), ".12g")


def float_config(config: Mapping[str, ConfigValue], key: str, default: float) -> float:
    """Return a numeric config value as float, rejecting bool/non-numeric."""
    value = config.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"solver_config.{key} must be numeric, got {value!r}")
    return float(value)


def int_config(config: Mapping[str, ConfigValue], key: str, default: int) -> int:
    """Return a numeric config value as int, rejecting bool/non-numeric."""
    value = config.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"solver_config.{key} must be numeric, got {value!r}")
    return int(value)


__all__ = [
    "CLASSICAL_RK_REFINEMENT_RTOL",
    "CLASSICAL_VERLET_REFINEMENT_DT",
    "ConfigValue",
    "FloatArray",
    "PLASMA_REFINEMENT_COIL_COUNTS",
    "QUANTUM_REFINEMENT_GRID_POINTS",
    "classical_rk_tier_config",
    "classical_verlet_tier_config",
    "float_config",
    "grid_scale_key",
    "int_config",
    "plasma_tier_config",
    "quantum_tier_config",
]
