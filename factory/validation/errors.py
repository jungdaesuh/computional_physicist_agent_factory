# errors.py — Loud failure taxonomy for the G4 validation portfolio (spec 009 §6).
#
# Every G4 failure is an INTEGRITY-BOUNDARY error: it is raised loud and never
# absorbed. The base class is the canonical `factory.artifacts.FactoryError`
# (SSOT — no module-local re-declaration). Spec 003's gate state machine catches
# `ValidationError` once at the gate boundary; it never catches mid-check.

from __future__ import annotations

from factory.artifacts import FactoryError


class ValidationError(FactoryError):
    """Base class for all G4 validation failures (spec 009 §3)."""


class ConservationViolated(ValidationError):
    """A conservation invariant residual exceeds tolerance, or a required diagnostic is missing."""


class ConvergenceFailed(ValidationError):
    """A solver claims success while its residual norm exceeds tolerance."""


class RefinementInconsistent(ValidationError):
    """Grid-refinement / Richardson comparison failed, or no refinement run was supplied."""


class CFLViolated(ValidationError):
    """A time-dependent solver's CFL number exceeds the cap, or a CFL diagnostic is missing."""


class SymmetryHeldOutFailed(ValidationError):
    """A held-out symmetry case violated its tolerance (strong invariant-hacking signal)."""


class LimitingCaseFailed(ValidationError):
    """A configured limiting case produced the wrong observable."""


class StatisticalInvalid(ValidationError):
    """Metric swap (cherry-pick firewall), insufficient seeds, or excessive per-seed dispersion."""


class CrossSimulatorDisagreement(ValidationError):
    """Two simulators disagree past the equivalence-map tolerance, or a sibling is absent."""


class ProvenanceIncomplete(ValidationError):
    """A required provenance hash / id / version is missing; refuse to write the ledger entry."""


class HeldoutLeakDetected(ValidationError):
    """Code-gen context referenced a held-out symmetry fixture path.

    Hard-halt the whole cycle; do not retry. The defense itself is compromised."""


class PortfolioConfigError(ValidationError):
    """A domain config is missing, malformed, or internally inconsistent (loud at load)."""


__all__ = [
    "CFLViolated",
    "ConservationViolated",
    "ConvergenceFailed",
    "CrossSimulatorDisagreement",
    "HeldoutLeakDetected",
    "LimitingCaseFailed",
    "PortfolioConfigError",
    "ProvenanceIncomplete",
    "RefinementInconsistent",
    "StatisticalInvalid",
    "SymmetryHeldOutFailed",
    "ValidationError",
]
