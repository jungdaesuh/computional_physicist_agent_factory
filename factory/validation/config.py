# config.py — Per-domain portfolio tolerances and toggles (spec 009 §4).
#
# `PortfolioConfig` is NOT a content-addressed artifact: it is a config-loading
# model owned by this module. Its canonical-JSON content hash is folded into
# `ValidationResult.portfolio_config_hash` so a tolerance change re-litigates
# prior validations. Loaded once per domain from `config/<domain>.yaml` and
# resolved via the catalog entry's domain (never from ExperimentSpec).

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

from factory.artifacts import ArtifactHash, ConservationTolerance, LimitingCaseSpec
from factory.validation.errors import PortfolioConfigError

_CONFIG_DIR = Path(__file__).resolve().parent / "config"
_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"


class PortfolioConfig(BaseModel):
    """Per-domain tolerances and toggles loaded from `config/<domain>.yaml`.

    Immutable. Its content hash is folded into
    `ValidationResult.portfolio_config_hash` (spec 009 §4)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    domain: str

    # ---- Conservation (§5.1) ----------------------------------------------
    conservation_tolerances: tuple[ConservationTolerance, ...]

    # ---- Convergence (§5.2) -----------------------------------------------
    solver_residual_tolerance: float
    solver_max_iter_fraction: float  # iterations_used <= iter_cap * this

    # ---- Refinement / Richardson (§5.3) -----------------------------------
    richardson_required_order: float
    richardson_tolerance_factor: float
    richardson_monotonicity_r_lo: float = 0.0
    richardson_monotonicity_r_hi: float = 1.0
    refinement_required: bool = True

    # ---- CFL / temporal stability (§5.4) ----------------------------------
    cfl_max: float = 0.5
    cfl_diagnostic_keys: tuple[str, str, str] = ("dt", "dx_min", "v_max")

    # ---- Symmetry (held-out, §5.5) ----------------------------------------
    symmetry_tolerance: float
    symmetry_case_count: int = 5

    # ---- Limiting cases (§5.6) --------------------------------------------
    limiting_cases: tuple[LimitingCaseSpec, ...]

    # ---- Statistical (§5.7) -----------------------------------------------
    min_seeds: int = 3
    recommended_seeds: int = 10
    max_relative_std: float
    max_absolute_std: float
    near_zero_threshold: float
    ci_method: str = "bootstrap"  # "bootstrap" | "t_interval"
    bootstrap_resamples: int = 10_000

    # ---- Cross-simulator (§5.8) -------------------------------------------
    require_cross_simulator: bool
    reweight_when_cross_sim_missing: bool

    # ---- Finite-precision floor (§5, FIX_PLAN §15.7) ----------------------
    precision_floor: float = 1e-15

    def content_hash(self) -> ArtifactHash:
        """Deterministic SHA-256 of the config content (folded into the result)."""
        payload = self.model_dump(mode="json")
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return ArtifactHash(hashlib.sha256(canonical.encode("utf-8")).hexdigest())

    def symmetry_fixture_dir(self) -> Path:
        """Held-out symmetry fixture directory for this domain (NOT code-gen-visible)."""
        return _FIXTURE_DIR / "symmetry" / self.domain


def load_domain_config(domain: str, *, config_dir: Path = _CONFIG_DIR) -> PortfolioConfig:
    """Load and validate the per-domain config; loud on a missing/malformed file.

    `domain` is the catalog entry's domain (spec 009 §5 step 1), never read off
    ExperimentSpec. A missing config is a loud failure — the validator never
    invents physics for an unknown domain."""
    path = config_dir / f"{domain}.yaml"
    if not path.is_file():
        raise PortfolioConfigError(
            f"no validation config for domain {domain!r} at {path}; the portfolio "
            "refuses to validate a domain it has no declared tolerances for"
        )
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise PortfolioConfigError(f"invalid YAML in {path}: {error}") from error
    if not isinstance(raw, dict):
        raise PortfolioConfigError(f"config {path} must be a YAML mapping")
    try:
        config = PortfolioConfig.model_validate(raw)
    except ValueError as error:
        raise PortfolioConfigError(f"config {path} failed validation: {error}") from error
    if config.domain != domain:
        raise PortfolioConfigError(
            f"config {path} declares domain {config.domain!r}, expected {domain!r}"
        )
    return config


__all__ = ["PortfolioConfig", "load_domain_config"]
