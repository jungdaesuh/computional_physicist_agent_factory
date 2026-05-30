"""Public contract for the G4 validation portfolio (spec 009).

Open this first. The load-bearing surface is `ValidationPortfolio` (the nine-check
orchestrator) and `run_portfolio` (the functional entry point W4 wires gates.py G4
to call). The deterministic check primitives are re-exported for triage/tests.
No LLM is ever imported in this package — enforced by the import-linter no-LLM
contract (spec 009 §3, §7)."""

from __future__ import annotations

from factory.module_contracts import ModuleContract
from factory.validation.candidate import CandidateRunOutput
from factory.validation.checks import (
    CrossSimulatorResult,
    CrossSimulatorRunner,
    ProvenanceResult,
    SecondaryRun,
    StatisticalResult,
    check_cfl,
    check_conservation,
    check_convergence,
    check_cross_simulator,
    check_limiting_cases,
    check_provenance,
    check_refinement,
    check_statistical,
    check_symmetry_holdout,
    verify_no_holdout_leak,
)
from factory.validation.config import PortfolioConfig, load_domain_config
from factory.validation.cross_runner import CatalogCrossSimulatorRunner
from factory.validation.domain_coverage import DomainCoverageReport, verify_domain_coverage
from factory.validation.errors import (
    CFLViolated,
    ConservationViolated,
    ConvergenceFailed,
    CrossSimulatorDisagreement,
    HeldoutLeakDetected,
    LimitingCaseFailed,
    PortfolioConfigError,
    ProvenanceIncomplete,
    RefinementInconsistent,
    StatisticalInvalid,
    SymmetryHeldOutFailed,
    ValidationError,
)
from factory.validation.portfolio import (
    ValidationPortfolio,
    gate_outcome_for,
    run_portfolio,
    run_validation_portfolio,
)

MODULE_CONTRACT = ModuleContract(
    module_name="validation",
    spec_id="009",
    responsibility="Aggregate deterministic physics, numerical, and statistical validation checks.",
    required_inputs=(
        "HypothesisSpec",
        "ExperimentSpec",
        "RunOutputs",
    ),
    produced_outputs=("ValidationResult",),
)


def describe_contract() -> ModuleContract:
    """Return the stable public contract for this module."""
    return MODULE_CONTRACT


__all__ = [
    "MODULE_CONTRACT",
    "CFLViolated",
    "CandidateRunOutput",
    "CatalogCrossSimulatorRunner",
    "ConservationViolated",
    "ConvergenceFailed",
    "CrossSimulatorDisagreement",
    "CrossSimulatorResult",
    "CrossSimulatorRunner",
    "DomainCoverageReport",
    "HeldoutLeakDetected",
    "LimitingCaseFailed",
    "PortfolioConfig",
    "PortfolioConfigError",
    "ProvenanceIncomplete",
    "ProvenanceResult",
    "RefinementInconsistent",
    "SecondaryRun",
    "StatisticalInvalid",
    "StatisticalResult",
    "SymmetryHeldOutFailed",
    "ValidationError",
    "ValidationPortfolio",
    "check_cfl",
    "check_conservation",
    "check_convergence",
    "check_cross_simulator",
    "check_limiting_cases",
    "check_provenance",
    "check_refinement",
    "check_statistical",
    "check_symmetry_holdout",
    "describe_contract",
    "gate_outcome_for",
    "load_domain_config",
    "run_portfolio",
    "run_validation_portfolio",
    "verify_domain_coverage",
    "verify_no_holdout_leak",
]
