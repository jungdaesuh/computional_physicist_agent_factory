"""Shared magnetic field for the two plasma field-line solvers (SSOT).

Both plasma solvers operate on the SAME large-aspect circular-tokamak field; they
differ ONLY in how they extract the rotational transform (real ODE field-line trace
vs. flux-surface quadrature). This module is therefore the single source of truth
for the field; the solvers import it and share nothing else but the analytic limit.

Field model (cylindrical components ``(B_R, B_phi, B_Z)`` at a point ``(R, Z, phi)``):

* Toroidal guide field from ``coil_count`` DISCRETE planar circular toroidal-field
  coils, summed by the Biot-Savart law ``B = (mu_0 I / 4 pi) sum_seg dl x r / |r|^3``
  over every straight segment of every coil. As ``coil_count`` grows the sum
  approaches the axisymmetric ``B_phi = B0 R0 / R``; the residual ripple at finite
  count is the dominant discretization error the fidelity ladder resolves.
* Poloidal field from the EXACT Biot-Savart closed form of the axial plasma current,
  ``B_theta(rho) = mu_0 I_p / (2 pi rho) = (B_theta_edge * a) / rho`` tangent to the
  circle of radius ``rho`` about the magnetic axis ring ``(R0, 0)``. This is the
  analytic line integral of a straight conductor — a genuine Biot-Savart field — and
  keeps the nested flux surfaces circular so the trace and the quadrature address one
  well-defined surface.

The field line on the surface ``rho = a`` advances poloidally non-uniformly (``R``
varies over the orbit), so the rotational transform is a real winding number, NOT the
naive closed form ``R0 B_theta / (a B_phi)`` (that is only the large-aspect limit,
carried separately as the analytic reference). Deterministic: the field is a pure
function of the geometry and currents.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from factory.adapter.solvers.support import FloatArray

_MU_0 = 4.0e-7 * np.pi

# Segments per toroidal-field coil loop. Fixed (the coil COUNT is the fidelity knob);
# a coarse octagon already resolves a single coil's contribution to the line integral.
_SEGMENTS_PER_COIL = 12

# Toroidal-coil minor radius as a fraction of the major radius — large enough that the
# coil set encloses the plasma (rho <= a) with margin so the field is smooth there.
_COIL_RADIUS_FRACTION = 0.4


@dataclass(frozen=True)
class TokamakField:
    """Discrete-Biot-Savart toroidal field + analytic poloidal field on a torus.

    ``segment_midpoints`` / ``segment_vectors`` are the ``(N, 3)`` Cartesian midpoints
    and ``dl`` vectors of every toroidal-coil segment; ``toroidal_current`` is the
    per-coil current calibrated to ``B0`` at ``R0``. ``poloidal_coefficient`` is
    ``mu_0 I_p / 2 pi = B_theta_edge * a`` for the analytic poloidal field.
    """

    major_radius: float
    minor_radius: float
    segment_midpoints: FloatArray
    segment_vectors: FloatArray
    toroidal_current: float
    poloidal_coefficient: float

    def b_cylindrical(self, radius: float, height: float, phi: float) -> tuple[float, float, float]:
        """Return ``(B_R, B_phi, B_Z)`` at cylindrical point ``(radius, height, phi)``."""
        point = np.array([radius * np.cos(phi), radius * np.sin(phi), height])
        separation = point[None, :] - self.segment_midpoints
        distance_cubed = np.einsum("ij,ij->i", separation, separation) ** 1.5
        weight = self.toroidal_current * _MU_0 / (4.0 * np.pi) / distance_cubed
        toroidal_b = np.sum(np.cross(self.segment_vectors, separation) * weight[:, None], axis=0)

        radial_hat = np.array([np.cos(phi), np.sin(phi), 0.0])
        azimuthal_hat = np.array([-np.sin(phi), np.cos(phi), 0.0])
        b_radial = float(toroidal_b @ radial_hat)
        b_phi = float(toroidal_b @ azimuthal_hat)
        b_height = float(toroidal_b[2])

        # Exact poloidal field tangent to the rho-circle about (R0, 0).
        rho = float(np.hypot(radius - self.major_radius, height))
        theta = float(np.arctan2(height, radius - self.major_radius))
        poloidal_magnitude = self.poloidal_coefficient / rho
        b_radial += poloidal_magnitude * (-np.sin(theta))
        b_height += poloidal_magnitude * np.cos(theta)
        return b_radial, b_phi, b_height


def build_field(
    major_radius: float,
    minor_radius: float,
    b_phi_axis: float,
    b_theta_edge: float,
    coil_count: int,
) -> TokamakField:
    """Assemble the shared :class:`TokamakField` from geometry, currents, and coil count.

    ``b_phi_axis`` is the target toroidal field at ``R0``; ``b_theta_edge`` is the
    poloidal field magnitude at ``rho = minor_radius``. The per-coil current is
    calibrated so the discrete sum reproduces ``B0`` at ``R0`` in the many-coil limit.
    """
    coil_radius = _COIL_RADIUS_FRACTION * major_radius
    angles = np.linspace(0.0, 2.0 * np.pi, _SEGMENTS_PER_COIL, endpoint=False)
    next_angles = angles + (2.0 * np.pi / _SEGMENTS_PER_COIL)
    height_hat = np.array([0.0, 0.0, 1.0])

    midpoints: list[FloatArray] = []
    vectors: list[FloatArray] = []
    for coil_index in range(coil_count):
        phi = 2.0 * np.pi * coil_index / coil_count
        radial_hat = np.array([np.cos(phi), np.sin(phi), 0.0])
        center = np.array([major_radius * np.cos(phi), major_radius * np.sin(phi), 0.0])
        start = center + coil_radius * (
            np.cos(angles)[:, None] * radial_hat + np.sin(angles)[:, None] * height_hat
        )
        end = center + coil_radius * (
            np.cos(next_angles)[:, None] * radial_hat + np.sin(next_angles)[:, None] * height_hat
        )
        midpoints.append(0.5 * (start + end))
        vectors.append(end - start)

    toroidal_current = b_phi_axis * (2.0 * np.pi * major_radius) / (_MU_0 * coil_count)
    return TokamakField(
        major_radius=major_radius,
        minor_radius=minor_radius,
        segment_midpoints=np.concatenate(midpoints),
        segment_vectors=np.concatenate(vectors),
        toroidal_current=toroidal_current,
        poloidal_coefficient=b_theta_edge * minor_radius,
    )


def divergence_at(field: TokamakField, radius: float, height: float, phi: float) -> float:
    """Return ``|div B|`` at a point via central differences on the ACTUAL field.

    A real divergence-free check on the genuine Biot-Savart + analytic field
    components (not on hardcoded zeros): for a physical magnetostatic field it
    vanishes to the finite-difference truncation floor.
    """
    step = 1.0e-5

    def b_cartesian(x: float, y: float, z: float) -> FloatArray:
        local_radius = float(np.hypot(x, y))
        local_phi = float(np.arctan2(y, x))
        b_radial, b_phi, b_height = field.b_cylindrical(local_radius, z, local_phi)
        return np.array(
            [
                b_radial * np.cos(local_phi) - b_phi * np.sin(local_phi),
                b_radial * np.sin(local_phi) + b_phi * np.cos(local_phi),
                b_height,
            ]
        )

    center = np.array([radius * np.cos(phi), radius * np.sin(phi), height])
    divergence = 0.0
    for axis in range(3):
        delta = np.zeros(3)
        delta[axis] = step
        forward = b_cartesian(*(center + delta))[axis]
        backward = b_cartesian(*(center - delta))[axis]
        divergence += (forward - backward) / (2.0 * step)
    return abs(divergence)


__all__ = ["TokamakField", "build_field", "divergence_at"]
