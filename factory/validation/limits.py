# limits.py — Analytic expected-observable functions for the limiting-case check.
#
# Each function is the authoritative analytic answer for one domain's λ->0 limit
# (spec 009 §5.6; the limits named in W2 §3.1). They take the observable's
# reference scale and return the analytic value the candidate must recover:
#   - quantum-1d: free-particle limit (V->0) => ground-state energy -> 0.
#   - classical-dynamics: GM->0 (straight-line motion) => energy drift -> 0.
#   - plasma-fieldline: B_theta->0 => rotational transform iota -> 0.
# Resolved by `factory.validation.dotted.resolve_observable_fn` (bounded import).

from __future__ import annotations


def free_particle_energy(_reference: float) -> float:
    """Quantum free-particle (V->0) limit: the ground-state energy tends to 0."""
    return 0.0


def vanishing_gravity_drift(_reference: float) -> float:
    """Classical GM->0 (straight-line) limit: orbital energy drift tends to 0."""
    return 0.0


def vanishing_field_transform(_reference: float) -> float:
    """Plasma B_theta->0 limit: the rotational transform iota tends to 0."""
    return 0.0


__all__ = [
    "free_particle_energy",
    "vanishing_field_transform",
    "vanishing_gravity_drift",
]
