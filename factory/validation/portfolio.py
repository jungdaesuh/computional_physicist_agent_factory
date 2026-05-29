# portfolio.py — The G4 Validation Portfolio orchestrator (spec 009 §3, §5).
#
# Runs the nine orthogonal deterministic checks over a candidate's RunArtifacts
# (spec 006) and emits one immutable ValidationResult. A PACKAGE OF DEFENSES: every
# check runs (no first-failure abort — diagnostic completeness), and the aggregate
# is FAIL-CLOSED — PASS requires ALL nine check_ids present, every non-skipped check
# passed, AND every applicable check supplied data. A check that SHOULD apply but
# has no data is a LOUD failure, never a silent skip. No LLM is ever called here.
#
# The ONLY pre-run abort is the C0 held-out-leak detector. Errors at the integrity
# boundary are surfaced (turned into a FAIL outcome), never absorbed into a PASS.

from __future__ import annotations

import datetime
import hashlib
import json
import time
from datetime import UTC
from typing import Literal

from factory.adapter import Adapter, RunArtifacts, load
from factory.artifacts import (
    ArtifactHash,
    CheckId,
    CheckOutcome,
    CrossSimComparison,
    CrossSimulatorComparison,
    CycleId,
    ExperimentSpec,
    HypothesisId,
    HypothesisSpec,
    ProvenanceBlock,
    SimulatorId,
    ValidationResult,
    ValidationVerdict,
)
from factory.catalog import Catalog
from factory.validation.candidate import CandidateRunOutput
from factory.validation.checks import (
    CrossSimulatorRunner,
    assert_schema_supports_portfolio,
    build_profile,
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
from factory.validation.checks.claim import FalsifiableClaimLike
from factory.validation.checks.common import make_outcome
from factory.validation.config import PortfolioConfig, load_domain_config
from factory.validation.cross_runner import CatalogCrossSimulatorRunner

_ZERO_HASH = "0" * 64

# The nine check_ids the result MUST carry; a result missing any is fail-closed.
_REQUIRED_CHECK_IDS: frozenset[CheckId] = frozenset(CheckId)


class ValidationPortfolio:
    """Deterministic G4 portfolio. No LLMs. No councils. No surprises.

    Construct with the Catalog (for domain resolution + cross-simulator) and an
    optional cross-simulator runner override (tests inject a deterministic stub).
    `run(...)` executes all nine checks and assembles a fail-closed
    ValidationResult; `check(...)` runs one check in isolation for triage."""

    def __init__(
        self,
        catalog: Catalog,
        *,
        cross_runner: CrossSimulatorRunner | None = None,
        mock_mode: bool = False,
    ) -> None:
        self._catalog = catalog
        self._cross_runner_override = cross_runner
        self._mock_mode = mock_mode

    @classmethod
    def mock_factory(
        cls, *, cross_runner: CrossSimulatorRunner | None = None
    ) -> ValidationPortfolio:
        """Deterministic mock portfolio (spec 009 §3): real checks, faked I/O.

        Uses an in-memory catalog for `version_hash()`; the domain is resolved from
        the (real) adapter `.domain` attribute. Inject a `cross_runner` to exercise
        the cross-simulator check without a real sibling solve."""
        from factory.validation.mock import mock_catalog

        return cls(mock_catalog(), cross_runner=cross_runner, mock_mode=True)

    def run(
        self,
        hypothesis: HypothesisSpec,
        experiment: ExperimentSpec,
        candidate_run_output: CandidateRunOutput,
        cycle_id: CycleId,
    ) -> ValidationResult:
        """Execute all nine checks; never short-circuit. Returns a fail-closed result.

        Raises HeldoutLeakDetected pre-emptively (the only abort) if the candidate's
        captured context references a held-out symmetry fixture path."""
        started = time.perf_counter()
        # C0 pre-flight: the ONLY allowed abort.
        verify_no_holdout_leak(candidate_run_output.candidate_context_paths)

        adapter = load(str(candidate_run_output.primary_simulator_id), mock_mode=self._mock_mode)
        domain = self._resolve_domain(adapter, experiment)
        config = load_domain_config(domain)
        runner = self._build_cross_runner(experiment, candidate_run_output)

        outcomes, cross_comparison, stat, prov, reweighted = self._run_checks(
            hypothesis, experiment, candidate_run_output, adapter, config, runner
        )
        return self._assemble(
            hypothesis=hypothesis,
            experiment=experiment,
            candidate=candidate_run_output,
            cycle_id=cycle_id,
            config=config,
            outcomes=outcomes,
            cross_comparison=cross_comparison,
            statistical_ci=stat,
            provenance=prov,
            reweighted=reweighted,
            duration_seconds=time.perf_counter() - started,
        )

    def check(
        self,
        check_id: str,
        hypothesis: HypothesisSpec,
        experiment: ExperimentSpec,
        candidate_run_output: CandidateRunOutput,
    ) -> CheckOutcome:
        """Run a single named check in isolation; useful for triage (spec 009 §3)."""
        adapter = load(str(candidate_run_output.primary_simulator_id), mock_mode=self._mock_mode)
        domain = self._resolve_domain(adapter, experiment)
        config = load_domain_config(domain)
        runner = self._build_cross_runner(experiment, candidate_run_output)
        outcomes, _cross, _stat, _prov, _reweighted = self._run_checks(
            hypothesis, experiment, candidate_run_output, adapter, config, runner
        )
        target = CheckId(check_id)
        for outcome in outcomes:
            if outcome.check_id == target:
                return outcome
        raise KeyError(f"unknown check_id {check_id!r}")

    # --- internals ----------------------------------------------------------

    def _resolve_domain(self, adapter: Adapter, experiment: ExperimentSpec) -> str:
        """Domain comes from the adapter/catalog, NEVER ExperimentSpec (spec §5 step 1)."""
        domain = getattr(adapter, "domain", None)
        if isinstance(domain, str) and domain:
            return domain
        # Fallback to the catalog entry's manifest domain via the registered id.
        entry = self._catalog.get(SimulatorId(experiment.simulator_id))
        return _domain_from_manifest_path(entry.manifest_path)

    def _build_cross_runner(
        self, experiment: ExperimentSpec, candidate: CandidateRunOutput
    ) -> CrossSimulatorRunner:
        if self._cross_runner_override is not None:
            return self._cross_runner_override
        sandbox = candidate.candidate_artifact_path.parent / "validation"
        return CatalogCrossSimulatorRunner(
            catalog=self._catalog,
            experiment_spec=experiment,
            sandbox_dir=sandbox,
            mock_mode=self._mock_mode,
        )

    def _run_checks(
        self,
        hypothesis: HypothesisSpec,
        experiment: ExperimentSpec,
        candidate: CandidateRunOutput,
        adapter: Adapter,
        config: PortfolioConfig,
        runner: CrossSimulatorRunner,
    ) -> tuple[
        list[CheckOutcome],
        CrossSimComparison,
        object,
        ProvenanceBlock,
        bool,
    ]:
        """Run all nine checks in deterministic order; never short-circuit.

        The applicability gate first asserts the adapter declares the keys the
        always-on checks need (an undeclared key is a loud FAIL, not a skip).
        Cross-sim runs BEFORE refinement+symmetry so its availability can reweight
        their tolerances (spec §5.8.3)."""
        artifacts = candidate.run_artifacts
        profile = build_profile(adapter)
        try:
            assert_schema_supports_portfolio(profile, config)
        except KeyError as error:
            # An adapter that drops a required diagnostic is graded a loud failure.
            return self._schema_failure(error, artifacts, candidate)

        primary_value = candidate.pre_registered_metric_value
        reference = _reference_scale(artifacts, candidate.pre_registered_metric_name)

        # Cross-simulator FIRST (decides reweighting for refinement + symmetry).
        cross = check_cross_simulator(
            runner=runner,
            primary_simulator_id=str(candidate.primary_simulator_id),
            observable=candidate.pre_registered_metric_name,
            primary_value=primary_value,
            equivalence_map_version=self._catalog.version_hash(),
            config=config,
        )
        reweighted = (
            not cross.secondary_available
            and not config.require_cross_simulator
            and config.reweight_when_cross_sim_missing
        )

        statistical = check_statistical(
            hypothesis_pre_registered_metric=hypothesis.pre_registered_metric,
            candidate_metric_name=candidate.pre_registered_metric_name,
            candidate_metric_value=primary_value,
            seed_values=candidate.seed_values,
            hypothesis_id=str(candidate.hypothesis_id),
            config=config,
            falsifiable_claim=_falsifiable_claim(hypothesis),
        )
        provenance = check_provenance(
            code_hash=candidate.code_hash,
            env_hash=candidate.env_hash,
            input_hash=str(artifacts.parent_experiment_hash),
            seed=artifacts.seed,
            simulator_id=str(candidate.primary_simulator_id),
            expected_simulator_id=str(experiment.simulator_id),
            simulator_version=artifacts.simulator_version,
            candidate_simulator_version=candidate.primary_simulator_version,
            container_sha=artifacts.container_sha,
            candidate_container_sha=candidate.container_sha,
        )

        # Deterministic order (cheap -> expensive); every check runs.
        outcomes: list[CheckOutcome] = [
            check_conservation(artifacts, config),
            check_convergence(artifacts, config),
            check_refinement(
                candidate.refinement_grid_values, primary_value, config, reweighted=reweighted
            ),
            check_cfl(artifacts, config, time_dependent=profile.time_dependent),
            check_symmetry_holdout(
                artifacts, config, primary_value=primary_value, reweighted=reweighted
            ),
            check_limiting_cases(artifacts, config, reference=reference),
            statistical.outcome,
            cross.outcome,
            provenance.outcome,
        ]
        return outcomes, cross.comparison, statistical, provenance.provenance, reweighted

    def _schema_failure(
        self,
        error: KeyError,
        artifacts: RunArtifacts,
        candidate: CandidateRunOutput,
    ) -> tuple[list[CheckOutcome], CrossSimComparison, object, ProvenanceBlock, bool]:
        """An adapter contract gap -> a single loud failure outcome per check_id."""
        reason = str(error)
        outcomes = [
            make_outcome(
                check_id=check_id,
                passed=False,
                duration_seconds=0.0,
                details={"reason": "adapter_schema_missing_required_field"},
                error_class="ValidationError",
                rationale=reason,
            )
            for check_id in sorted(CheckId, key=lambda c: c.value)
        ]
        empty_comparison = CrossSimComparison(
            primary_simulator_id=SimulatorId(str(candidate.primary_simulator_id)),
            secondary_simulator_id=None,
            primary_value=None,
            secondary_value=None,
            tolerance=None,
            tolerance_kind=None,
            agreement=None,
            equivalence_map_version=self._catalog.version_hash(),
        )
        block = ProvenanceBlock(
            code_hash=candidate.code_hash,
            env_hash=candidate.env_hash,
            input_hash=str(artifacts.parent_experiment_hash),
            seed=artifacts.seed,
            simulator_id=SimulatorId(str(candidate.primary_simulator_id)),
            simulator_version=artifacts.simulator_version,
            container_sha=artifacts.container_sha,
        )
        return outcomes, empty_comparison, None, block, False

    def _assemble(
        self,
        *,
        hypothesis: HypothesisSpec,
        experiment: ExperimentSpec,
        candidate: CandidateRunOutput,
        cycle_id: CycleId,
        config: PortfolioConfig,
        outcomes: list[CheckOutcome],
        cross_comparison: CrossSimComparison,
        statistical_ci: object,
        provenance: ProvenanceBlock,
        reweighted: bool,
        duration_seconds: float,
    ) -> ValidationResult:
        """Assemble the immutable, FAIL-CLOSED ValidationResult.

        The verdict is FAIL unless every one of the nine check_ids is present AND
        every non-skipped outcome passed. A missing check_id (a stripped/incomplete
        portfolio) can NEVER be graded PASS — that is the integrity fix. Any missing
        check_id is materialised as an explicit FAILING placeholder so the
        fail-closed property is enforced structurally at BOTH the portfolio aggregate
        AND the artifact-layer `_verdict_consistent_with_checks` validator."""
        outcomes = _backfill_missing_checks(outcomes)
        verdict, overall = _aggregate_verdict(outcomes)

        residuals = {
            o.check_id.value: o.residual
            for o in outcomes
            if o.check_id is not None and o.residual is not None
        }
        tolerances = {
            o.check_id.value: o.tolerance
            for o in outcomes
            if o.check_id is not None and o.tolerance is not None
        }
        ci, ci_method, metric_value = _ci_fields(statistical_ci, candidate)

        result = ValidationResult(
            artifact_type="ValidationResult",
            created_at=datetime.datetime.now(UTC),
            provenance_hash=_ZERO_HASH,
            parent_hashes=(experiment.provenance_hash, hypothesis.provenance_hash),
            hypothesis_id=candidate.hypothesis_id,
            experiment_spec_hash=experiment.provenance_hash,
            per_check_outcomes=tuple(outcomes),
            residuals=residuals,
            tolerances=tolerances,
            cross_simulator_comparison=_thin_cross(cross_comparison, candidate),
            reweighted_for_missing_cross_sim=reweighted,
            overall_verdict=overall,
            input_hashes_used=(experiment.provenance_hash, hypothesis.provenance_hash),
            hypothesis_hash=hypothesis.provenance_hash,
            candidate_hash=ArtifactHash(_candidate_hash(candidate)),
            cycle_id=cycle_id,
            verdict=verdict,
            pre_registered_metric_name=hypothesis.pre_registered_metric,
            pre_registered_metric_value=metric_value,
            pre_registered_metric_uncertainty=ci,
            ci_method=ci_method,
            cross_sim_comparison=cross_comparison,
            cross_simulator_present=cross_comparison.secondary_simulator_id is not None,
            provenance=provenance,
            portfolio_config_hash=config.content_hash(),
            inputs_hash=ArtifactHash(_inputs_hash(experiment, hypothesis, candidate, config)),
            duration_seconds=duration_seconds,
        )
        return result.model_copy(update={"provenance_hash": result.compute_hash()})


def gate_outcome_for(result: ValidationResult) -> Literal["pass", "fail", "inconclusive"]:
    """Map a ValidationResult verdict to a G4 gate outcome (spec 009 §5.11).

    The SSOT for the only place `inconclusive` is introduced: a FAIL becomes
    `inconclusive` ONLY when no secondary simulator was available AND refinement +
    symmetry could not disambiguate (both did not pass); otherwise FAIL stays
    `fail`. W4 wires spec 003's G4 to call this rather than re-deriving the rule."""
    if result.verdict is ValidationVerdict.PASS:
        return "pass"
    comparison = result.cross_sim_comparison
    secondary_present = comparison is not None and comparison.secondary_simulator_id is not None
    refinement = _outcome_for(result, CheckId.REFINEMENT)
    symmetry = _outcome_for(result, CheckId.SYMMETRY_HOLDOUT)
    disambiguated = (
        refinement is not None
        and symmetry is not None
        and refinement.passed
        and symmetry.passed
    )
    if not secondary_present and not disambiguated:
        return "inconclusive"
    return "fail"


def _outcome_for(result: ValidationResult, check_id: CheckId) -> CheckOutcome | None:
    for outcome in result.per_check_outcomes:
        if outcome.check_id is check_id:
            return outcome
    return None


def _backfill_missing_checks(outcomes: list[CheckOutcome]) -> list[CheckOutcome]:
    """Materialise any absent check_id as an explicit FAILING (non-skipped) outcome.

    This makes "incomplete portfolio == FAIL" structural at the artifact layer too:
    the model validator sees a failing check and agrees with the FAIL verdict,
    rather than seeing only passing checks and demanding PASS. An integrity boundary
    represents a missing defense as a failed one, never as an absent (ignorable) one."""
    present = {o.check_id for o in outcomes if o.check_id is not None}
    missing = _REQUIRED_CHECK_IDS - present
    if not missing:
        return outcomes
    backfilled = list(outcomes)
    for check_id in sorted(missing, key=lambda c: c.value):
        backfilled.append(
            make_outcome(
                check_id=check_id,
                passed=False,
                duration_seconds=0.0,
                details={"reason": "check_missing_from_portfolio"},
                error_class="ValidationError",
                rationale="required check absent from the portfolio (incomplete -> fail-closed)",
            )
        )
    return backfilled


def _aggregate_verdict(
    outcomes: list[CheckOutcome],
) -> tuple[ValidationVerdict, Literal["pass", "fail", "inconclusive"]]:
    """FAIL-CLOSED aggregate: PASS iff all nine checks present AND non-skipped pass.

    A portfolio missing any of the nine check_ids is INCOMPLETE and graded FAIL —
    an integrity boundary never silently absorbs a missing check into a PASS."""
    present = {o.check_id for o in outcomes if o.check_id is not None}
    if present != _REQUIRED_CHECK_IDS:
        return ValidationVerdict.FAIL, "fail"
    decisive_pass = all(o.passed for o in outcomes if not o.skipped)
    if decisive_pass:
        return ValidationVerdict.PASS, "pass"
    return ValidationVerdict.FAIL, "fail"


def _thin_cross(
    comparison: CrossSimComparison, candidate: CandidateRunOutput
) -> CrossSimulatorComparison | None:
    """Mirror the rich comparison into the thin legacy field when a secondary ran."""
    if comparison.secondary_simulator_id is None:
        return None
    return CrossSimulatorComparison(
        paired_simulator_id=comparison.secondary_simulator_id,
        observable=candidate.pre_registered_metric_name,
        delta=abs((comparison.primary_value or 0.0) - (comparison.secondary_value or 0.0)),
        tolerance=comparison.tolerance or 0.0,
        tolerance_kind=comparison.tolerance_kind or "relative",
        passed=bool(comparison.agreement),
    )


def _ci_fields(
    statistical_ci: object, candidate: CandidateRunOutput
) -> tuple[tuple[float, float], Literal["bootstrap", "t_interval"], float]:
    """Extract (CI, method, point) from the statistical result; loud-safe defaults."""
    from factory.validation.checks.statistical import StatisticalResult

    if isinstance(statistical_ci, StatisticalResult):
        method: Literal["bootstrap", "t_interval"] = (
            "t_interval" if statistical_ci.ci_method == "t_interval" else "bootstrap"
        )
        return (
            statistical_ci.confidence_interval,
            method,
            statistical_ci.point_estimate,
        )
    value = candidate.pre_registered_metric_value
    return (value, value), "bootstrap", value


def _falsifiable_claim(hypothesis: HypothesisSpec) -> FalsifiableClaimLike | None:
    """Read `HypothesisSpec.falsifiable_claim` fail-open, narrowed to the contract.

    Read via `getattr(..., None)` because the field is landed by the sibling W9 wave
    and may not exist on disk yet — absent or None keeps today's statistical
    behaviour EXACTLY (the claim test is purely additive). When present, the
    structural `isinstance` (the Protocol is @runtime_checkable) narrows the value to
    the documented contract without importing the artifact type or casting to Any."""
    claim = getattr(hypothesis, "falsifiable_claim", None)
    if claim is None:
        return None
    if isinstance(claim, FalsifiableClaimLike):
        return claim
    return None


def _reference_scale(artifacts: RunArtifacts, metric_name: str) -> float:
    """The observable's analytic reference scale (limiting-case anchor)."""
    key = f"{metric_name}_reference"
    value = artifacts.observables.get(key)
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0


def _candidate_hash(candidate: CandidateRunOutput) -> str:
    """Stable content hash of the candidate payload (excludes wall-clock)."""
    payload = {
        "hypothesis_id": str(candidate.hypothesis_id),
        "metric_name": candidate.pre_registered_metric_name,
        "metric_value": candidate.pre_registered_metric_value,
        "seed_values": {str(k): v for k, v in sorted(candidate.seed_values.items())},
        "primary_simulator_id": candidate.primary_simulator_id,
        "refinement": {str(k): v for k, v in sorted(candidate.refinement_grid_values.items())},
        "code_hash": candidate.code_hash,
        "env_hash": candidate.env_hash,
        "container_sha": candidate.container_sha,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _inputs_hash(
    experiment: ExperimentSpec,
    hypothesis: HypothesisSpec,
    candidate: CandidateRunOutput,
    config: PortfolioConfig,
) -> str:
    """Hash that produced this verdict (excludes wall-clock; determinism §5.10)."""
    payload = {
        "experiment_hash": experiment.provenance_hash,
        "hypothesis_hash": hypothesis.provenance_hash,
        "candidate_hash": _candidate_hash(candidate),
        "config_hash": config.content_hash(),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _domain_from_manifest_path(manifest_path: str) -> str:
    """Best-effort domain label from a manifest path (the parent directory name)."""
    from pathlib import Path

    return Path(manifest_path).parent.name


__all__ = [
    "ValidationPortfolio",
    "gate_outcome_for",
    "run_portfolio",
    "run_validation_portfolio",
]


def run_portfolio(
    *,
    hypothesis: HypothesisSpec,
    experiment: ExperimentSpec,
    candidate_run_output: CandidateRunOutput,
    cycle_id: CycleId,
    catalog: Catalog,
    cross_runner: CrossSimulatorRunner | None = None,
    mock_mode: bool = False,
) -> ValidationResult:
    """Functional entry point W4 wires gates.py G4 to call (the REAL portfolio).

    Builds a `ValidationPortfolio` and runs the full nine-check fail-closed
    portfolio. This REPLACES the legacy `run_validation_portfolio(secondary=None,
    success_metric=...)` thin call: the metric now comes from
    `HypothesisSpec.pre_registered_metric` (the cherry-pick firewall) and cross-sim
    actually re-runs via the catalog equivalence map."""
    portfolio = ValidationPortfolio(catalog, cross_runner=cross_runner, mock_mode=mock_mode)
    return portfolio.run(hypothesis, experiment, candidate_run_output, cycle_id)


def run_validation_portfolio(
    *,
    hypothesis_id: HypothesisId,
    experiment_spec_hash: ArtifactHash,
    primary: RunArtifacts,
    success_metric: str,
    secondary: RunArtifacts | None = None,
    secondary_simulator_id: str | None = None,
    conservation_tolerance: float = 1e-6,
    cross_sim_tolerance: float = 1e-2,
) -> ValidationResult:
    """LEGACY shim (fail-closed). The real portfolio needs the parent HypothesisSpec
    (for the pre-registered metric / cherry-pick firewall) and the Catalog (for
    domain config + real cross-simulator). This thin signature carries neither, so
    it can NOT run the full portfolio and MUST NOT return PASS — it returns an
    INCONCLUSIVE result carrying a single explanatory outcome.

    W4 migrates gates.py:783 to `run_portfolio(...)` (see module docstring); once
    that lands this shim is dead. Until then it is honest: an incomplete invocation
    is never graded PASS (the integrity-boundary rule)."""
    no_secondary = secondary is None
    del secondary, secondary_simulator_id, conservation_tolerance, cross_sim_tolerance
    outcome = make_outcome(
        check_id=CheckId.PROVENANCE,
        passed=False,
        skipped=True,
        skipped_reason="legacy_thin_call_path_requires_hypothesis_and_catalog",
        duration_seconds=0.0,
        details={
            "metric": success_metric,
            "reason": "full_portfolio_requires_hypothesis_spec_and_catalog",
        },
        rationale=(
            "run_validation_portfolio thin shim cannot run the nine-check portfolio; "
            "W4 must call factory.validation.run_portfolio with the HypothesisSpec + Catalog"
        ),
    )
    result = ValidationResult(
        artifact_type="ValidationResult",
        created_at=datetime.datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(experiment_spec_hash,),
        hypothesis_id=hypothesis_id,
        experiment_spec_hash=experiment_spec_hash,
        per_check_outcomes=(outcome,),
        residuals={},
        tolerances={},
        cross_simulator_comparison=None,
        reweighted_for_missing_cross_sim=no_secondary,
        overall_verdict="inconclusive",
        input_hashes_used=(primary.parent_experiment_hash,),
    )
    return result.model_copy(update={"provenance_hash": result.compute_hash()})
