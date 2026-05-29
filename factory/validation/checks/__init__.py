"""The nine deterministic G4 checks + the C0 pre-flight and applicability gate.

Each check consumes real RunArtifacts (spec 006 §4) and emits a rich CheckOutcome
(spec 002). No LLM is ever imported here — pure physics + statistics + hashing."""

from factory.validation.checks.applicability import (
    ApplicabilityProfile,
    assert_schema_supports_portfolio,
    build_profile,
)
from factory.validation.checks.cfl import check_cfl
from factory.validation.checks.conservation import check_conservation
from factory.validation.checks.convergence import check_convergence
from factory.validation.checks.cross_simulator import (
    CrossSimulatorResult,
    CrossSimulatorRunner,
    SecondaryRun,
    check_cross_simulator,
)
from factory.validation.checks.holdout_leak import verify_no_holdout_leak
from factory.validation.checks.limiting_case import check_limiting_cases
from factory.validation.checks.provenance import ProvenanceResult, check_provenance
from factory.validation.checks.refinement import check_refinement
from factory.validation.checks.statistical import StatisticalResult, check_statistical
from factory.validation.checks.symmetry_holdout import check_symmetry_holdout

__all__ = [
    "ApplicabilityProfile",
    "CrossSimulatorResult",
    "CrossSimulatorRunner",
    "ProvenanceResult",
    "SecondaryRun",
    "StatisticalResult",
    "assert_schema_supports_portfolio",
    "build_profile",
    "check_cfl",
    "check_conservation",
    "check_convergence",
    "check_cross_simulator",
    "check_limiting_cases",
    "check_provenance",
    "check_refinement",
    "check_statistical",
    "check_symmetry_holdout",
    "verify_no_holdout_leak",
]
