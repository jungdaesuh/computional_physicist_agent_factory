# __init__.py — Public exports for the validation module (spec 009).
#
# Other modules import from `factory.validation`, never from internal files. The
# package is deterministic and LLM-free (enforced by the import-linter no-LLM
# contract): pure physics + statistics + hashing.
#
# `factory.validation.api` is the SSOT for the public surface (it owns the
# canonical `__all__`). The package root re-exports that exact surface — and
# nothing more — so consumers (e.g. the spec-003 state machine G4) import the
# whole contract, including `gate_outcome_for` + `run_portfolio`, from
# `factory.validation` rather than reaching into submodules. `test_public_surface`
# fails closed if this literal list ever drifts from `api.__all__`.

import logging

from factory.validation.api import MODULE_CONTRACT as MODULE_CONTRACT
from factory.validation.api import CandidateRunOutput as CandidateRunOutput
from factory.validation.api import CatalogCrossSimulatorRunner as CatalogCrossSimulatorRunner
from factory.validation.api import CFLViolated as CFLViolated
from factory.validation.api import ConservationViolated as ConservationViolated
from factory.validation.api import ConvergenceFailed as ConvergenceFailed
from factory.validation.api import CrossSimulatorDisagreement as CrossSimulatorDisagreement
from factory.validation.api import CrossSimulatorResult as CrossSimulatorResult
from factory.validation.api import CrossSimulatorRunner as CrossSimulatorRunner
from factory.validation.api import DomainCoverageReport as DomainCoverageReport
from factory.validation.api import HeldoutLeakDetected as HeldoutLeakDetected
from factory.validation.api import LimitingCaseFailed as LimitingCaseFailed
from factory.validation.api import PortfolioConfig as PortfolioConfig
from factory.validation.api import PortfolioConfigError as PortfolioConfigError
from factory.validation.api import ProvenanceIncomplete as ProvenanceIncomplete
from factory.validation.api import ProvenanceResult as ProvenanceResult
from factory.validation.api import RefinementInconsistent as RefinementInconsistent
from factory.validation.api import SecondaryRun as SecondaryRun
from factory.validation.api import StatisticalInvalid as StatisticalInvalid
from factory.validation.api import StatisticalResult as StatisticalResult
from factory.validation.api import SymmetryHeldOutFailed as SymmetryHeldOutFailed
from factory.validation.api import ValidationError as ValidationError
from factory.validation.api import ValidationPortfolio as ValidationPortfolio
from factory.validation.api import check_cfl as check_cfl
from factory.validation.api import check_conservation as check_conservation
from factory.validation.api import check_convergence as check_convergence
from factory.validation.api import check_cross_simulator as check_cross_simulator
from factory.validation.api import check_limiting_cases as check_limiting_cases
from factory.validation.api import check_provenance as check_provenance
from factory.validation.api import check_refinement as check_refinement
from factory.validation.api import check_statistical as check_statistical
from factory.validation.api import check_symmetry_holdout as check_symmetry_holdout
from factory.validation.api import describe_contract as describe_contract
from factory.validation.api import gate_outcome_for as gate_outcome_for
from factory.validation.api import load_domain_config as load_domain_config
from factory.validation.api import run_portfolio as run_portfolio
from factory.validation.api import run_validation_portfolio as run_validation_portfolio
from factory.validation.api import verify_domain_coverage as verify_domain_coverage
from factory.validation.api import verify_no_holdout_leak as verify_no_holdout_leak

logger = logging.getLogger("factory.validation")

# SSOT: the package root exposes exactly the api module's declared contract.
# Kept in lockstep with `factory.validation.api.__all__` by test_public_surface.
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
