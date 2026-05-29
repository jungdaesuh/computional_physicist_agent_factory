"""The spec-017 multi-fidelity ladder scheduler.

This module owns *runtime ladder traversal* for the factory's cheap-probe-before-
expensive-oracle strategy (SPEC §1.5: "the ladder is mandatory"). The
``FidelityLadderScheduler`` walks ``ExperimentSpec.fidelity_ladder`` in declared
order and **actually dispatches** each tier to its real substrate, carrying state
(``_cursor``, ``_history``, ``_killed``) across tiers:

  - ``dry_run``      -> ``adapter_run_fn(spec, sandbox, tier_name)`` on a coarse grid
  - ``surrogate``    -> ``surrogate.predict(...)`` (the cheap probe seam, spec 010)
  - ``mid_fidelity`` -> ``adapter_run_fn(...)`` on a cheap-but-true production config
  - ``oracle``       -> ``adapter_run_fn(...)`` on the full production config
  - ``cross_simulator`` -> ``adapter_run_fn(...)`` against the sibling simulator

Each non-surrogate tier does REAL work via the injected ``adapter_run_fn`` (the
within-run grid is the Discretizer's job, selected by ``tier_name``; the scheduler
is orthogonal to it — spec 006 §3 / SPEC §2). It escalates to the next tier on a
promising cheap result, kills the ladder early on a clear failure (``kill_threshold``
violation, or a SURROGATE ``fail``), and stops at the terminal tier. ``TierResult``
carries the real measured cost / wall-clock from the substrate.

It is **distinct from spec 006's ``Discretizer``**, which is *within-one-run*; this
scheduler is *across-runs*.

Backward-compatibility facade (the W4 migration seam): the historical stateless
*planner* surface (``result_for`` / ``schedule`` / ``next_decision`` / the
``FidelityDecisionAction`` / ``FidelityTierDecision`` / ``FidelitySchedule`` / planner
``FidelityTierResult`` types, plus the free functions in ``tiers.py``) is retained on
this class so the current G4 driver (``factory/state_machine/gates.py``, owned by W4)
keeps compiling and the repo stays green. Those methods are pure reads over the
ladder and take their results explicitly, so they never touch the dispatching
cursor. W4 migrates G4 to the stateful ``run_next_tier(hypothesis_id)`` API per the
handoff in this module's docstring; the facade can then be retired.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final

from factory.adapter import RunArtifacts
from factory.artifacts import (
    ArtifactHash,
    ExperimentSpec,
    FactoryError,
    FidelityTier,
    HypothesisId,
    ValidationResult,
)
from factory.fidelity.errors import (
    AdapterRunFailed,
    LadderEmpty,
    MetricMissing,
    SurrogatePredictionUnavailable,
    TierBudgetExhausted,
    TierOutOfOrder,
)
from factory.fidelity.events import NAMESPACE
from factory.fidelity.types import (
    AdapterRunFn,
    FidelityKind,
    FidelityTierKind,
    SecondSimulatorResolver,
    SuccessMetricKind,
    SurrogateProbe,
    TierResult,
)
from factory.telemetry import emit

if TYPE_CHECKING:
    from factory.budget import BudgetTracker
    from factory.budget.types import Reservation

logger = logging.getLogger("factory.fidelity.scheduler")

# Defensive cap on pathological specs (spec 017 §3): Phase A ladder is 3 tiers,
# Phase B is 5; a ladder longer than this is a C2 configuration error.
MAX_LADDER_TIERS: Final[int] = 8

# Cost/wall-clock charged to a SURROGATE tier: the cheap probe is effectively free
# (spec 017 §8); the surrogate registry owns its own bookkeeping and does not pass
# predict-time cost through to the budget tracker.
_SURROGATE_COST_USD: Final[float] = 0.0
_SURROGATE_WALL_CLOCK_SECONDS: Final[float] = 0.0

# Non-strict cost order the ladder must respect (spec 017 §5.1); cross_simulator is
# permitted only after oracle (it is at least as expensive).
_KIND_RANK: Final[dict[FidelityTierKind, int]] = {
    "dry_run": 0,
    "surrogate": 1,
    "mid_fidelity": 2,
    "oracle": 3,
    "cross_simulator": 4,
}


# ==========================================================================
# Backward-compatibility planner surface (consumed by gates.py + tiers.py).
# ==========================================================================


class FidelityDecisionAction(StrEnum):
    """Planner action for one fidelity tier (stateless decision surface)."""

    DISPATCH = "dispatch"
    WAIT = "wait"
    COMPLETE = "complete"
    STOP = "stop"


@dataclass(frozen=True)
class FidelityTierResult:
    """Stateless planner result for one tier (kill-threshold lower-is-better).

    Retained for the current G4 driver. The richer ``TierResult`` (spec 017 §3)
    produced by the dispatching API lives in ``factory.fidelity.types``.
    """

    tier_index: int
    tier_name: str
    tier_kind: FidelityTierKind
    metric_value: float
    passed_kill_threshold: bool


@dataclass(frozen=True)
class FidelityTierDecision:
    """A stateless planner decision for one tier in an experiment ladder."""

    tier_index: int
    tier_name: str
    tier_kind: FidelityTierKind
    action: FidelityDecisionAction
    reason: str
    requires_cross_simulator: bool = False


@dataclass(frozen=True)
class FidelitySchedule:
    """Full planner state plus the next actionable decision."""

    decisions: tuple[FidelityTierDecision, ...]
    next_decision: FidelityTierDecision


class FidelityLadderScheduler:
    """Walk ``experiment.fidelity_ladder`` and dispatch each tier to its substrate.

    One scheduler instance per hypothesis. Stateful (tracks ``_cursor`` / history /
    kill state); not thread-safe (the state machine owns one per cycle and drives it
    on a single thread). Construction validates the ladder (§5.1); ``run_next_tier``
    dispatches the next tier and returns a ``TierResult``.
    """

    def __init__(
        self,
        experiment: ExperimentSpec,
        surrogate: SurrogateProbe | None = None,
        adapter_run_fn: AdapterRunFn | None = None,
        budget: BudgetTracker | None = None,
        sandbox_root: Path | None = None,
        *,
        success_metric_kind: SuccessMetricKind = "lower_is_better",
        second_simulator_resolver: SecondSimulatorResolver | None = None,
    ) -> None:
        """Validate the ladder and bind the dispatch substrate.

        experiment: the parent spec whose ``fidelity_ladder`` is walked. Raises
            ``LadderEmpty`` on ``()``; ``TierOutOfOrder`` on an over-long ladder, a
            non-increasing kind sequence, or a surrogate tier with no surrogate seam.
        surrogate: the cheap-probe seam; required iff any tier is ``surrogate``.
        adapter_run_fn: the ``Adapter.run`` seam; required to dispatch any
            adapter-backed tier (dry_run / mid_fidelity / oracle / cross_simulator).
            Left ``None`` only by the legacy planner facade (gates.py drives dispatch
            itself today); the stateful ``run_next_tier`` then raises ``AdapterRunFailed``.
        budget: optional ``BudgetTracker``; when supplied each adapter tier reserves
            ``tier.cost_estimate_usd`` (``check_and_deduct`` -> run -> ``commit``) and a
            denied reservation becomes ``TierBudgetExhausted``.
        sandbox_root: per-cycle sandbox root; per-tier dirs are created beneath it.
        success_metric_kind: directionality resolved by the caller from the metric
            catalog (spec 017 §5.2); never inferred per tier.
        second_simulator_resolver: resolves the sibling simulator id for a
            CROSS_SIMULATOR tier; absent it, such a tier raises ``TierOutOfOrder``.
        """
        ladder = experiment.fidelity_ladder
        if not ladder:
            raise LadderEmpty("ExperimentSpec.fidelity_ladder must contain at least one tier")
        if len(ladder) > MAX_LADDER_TIERS:
            raise TierOutOfOrder(
                f"ladder length {len(ladder)} exceeds defensive cap {MAX_LADDER_TIERS}"
            )
        self._validate_kind_order(ladder)
        # The "surrogate tier requires a surrogate seam" precondition (§5.1) only
        # binds in dispatching mode, where ``run_next_tier`` will actually call
        # ``surrogate.predict``. In legacy planner-facade mode (no ``adapter_run_fn``;
        # the caller drives every substrate itself, e.g. the current G4 driver) the
        # scheduler never invokes the surrogate, so a missing seam is not an error.
        dispatching = adapter_run_fn is not None
        if dispatching and any(tier.kind == "surrogate" for tier in ladder) and surrogate is None:
            raise TierOutOfOrder(
                "ladder contains a surrogate tier but no SurrogateRegistry was supplied"
            )

        self._experiment = experiment
        self._ladder = ladder
        self._surrogate = surrogate
        self._adapter_run_fn = adapter_run_fn
        self._budget = budget
        self._sandbox_root = sandbox_root or Path("runs") / "fidelity" / str(
            experiment.hypothesis_id
        )
        self._success_metric_kind: SuccessMetricKind = success_metric_kind
        self._second_simulator_resolver = second_simulator_resolver

        # Dispatching state. _cursor is the index of the next tier to run; _history
        # accumulates produced TierResults; _killed latches True once a tier fails.
        self._cursor = 0
        self._history: list[TierResult] = []
        self._killed = False

    # ----- spec-017 dispatching API -----------------------------------------

    def run_next_tier(self, hypothesis_id: HypothesisId) -> TierResult:
        """Dispatch the next tier in the ladder; return its ``TierResult``.

        Pre: ``not is_complete()`` — calling after completion raises ``LadderEmpty``.
        Post: on a promote the cursor advances; on a kill the ladder latches dead and
        ``is_complete()`` becomes True. Emits ``factory.fidelity.tier_started`` before
        dispatch and ``tier_promoted`` / ``tier_killed`` after, plus
        ``ladder_complete`` when the ladder first finishes.
        """
        if self.is_complete():
            raise LadderEmpty("run_next_tier called after the ladder is complete or killed")

        tier_index = self._cursor
        tier = self._ladder[tier_index]
        self._emit_tier_started(hypothesis_id, tier, tier_index)

        result = self._dispatch_tier(hypothesis_id, tier, tier_index)
        self._history.append(result)
        if result.promoted:
            self._cursor += 1
            self._emit_tier_promoted(hypothesis_id, result)
        else:
            self._killed = True
            self._emit_tier_killed(hypothesis_id, result)

        if self.is_complete():
            self._emit_ladder_complete(hypothesis_id)
        return result

    def is_complete(self) -> bool:
        """True iff the last tier promoted, or any tier killed the ladder."""
        return self._killed or self._cursor >= len(self._ladder)

    def kill_reason(self) -> str | None:
        """The kill reason from the terminal result, or ``None`` if not killed."""
        if not self._killed or not self._history:
            return None
        return self._history[-1].kill_reason

    def remaining_tiers(self) -> tuple[FidelityTier, ...]:
        """Tiers not yet attempted; empty once ``is_complete()`` is True."""
        if self._killed:
            return ()
        return tuple(self._ladder[self._cursor :])

    def history(self) -> tuple[TierResult, ...]:
        """All ``TierResult``s produced so far, in dispatch order."""
        return tuple(self._history)

    # ----- dispatch internals ------------------------------------------------

    def _dispatch_tier(
        self, hypothesis_id: HypothesisId, tier: FidelityTier, tier_index: int
    ) -> TierResult:
        """Route one tier to its substrate and grade promote/kill (spec 017 §5.3)."""
        kind = FidelityKind(tier.kind)
        if kind is FidelityKind.SURROGATE:
            return self._run_surrogate_tier(tier, tier_index)
        simulator_override = (
            self._pick_second_simulator() if kind is FidelityKind.CROSS_SIMULATOR else None
        )
        return self._run_adapter_tier(hypothesis_id, tier, tier_index, simulator_override)

    def _run_adapter_tier(
        self,
        hypothesis_id: HypothesisId,
        tier: FidelityTier,
        tier_index: int,
        simulator_override: str | None,
    ) -> TierResult:
        """Run an adapter-backed tier: reserve budget -> adapter.run -> grade -> commit.

        Does REAL work: ``adapter_run_fn`` invokes the solver via the chosen
        discretization tier (``tier_name=tier.name`` selects coarse vs fine grid).
        The observed ``observables[success_metric]`` is graded against
        ``tier.kill_threshold`` honouring ``success_metric_kind``.
        """
        if self._adapter_run_fn is None:
            raise AdapterRunFailed(
                f"tier {tier.name!r} requires an adapter_run_fn but none was injected"
            )
        candidate = self._candidate_for(simulator_override)
        sandbox_dir = self._sandbox_root / f"{tier_index:02d}_{tier.name}"
        reservation = self._reserve(hypothesis_id, tier)
        try:
            run_artifacts = self._adapter_run_fn(candidate, sandbox_dir, tier.name)
        except FactoryError as exc:
            self._cancel(reservation)
            raise AdapterRunFailed(
                f"adapter run failed for tier {tier.name!r}: {exc}"
            ) from exc
        self._commit(reservation, run_artifacts.cost_usd, run_artifacts.wall_clock_seconds)

        metric_value = self._read_metric(run_artifacts, tier)
        promoted, kill_reason = self._evaluate_promotion(tier, metric_value)
        return TierResult(
            tier=tier,
            tier_index=tier_index,
            metric_value=metric_value,
            cost_usd=run_artifacts.cost_usd,
            wall_clock_seconds=run_artifacts.wall_clock_seconds,
            promoted=promoted,
            kill_reason=kill_reason,
            escalated=False,
            underlying_artifact_hash=run_artifacts.parent_experiment_hash,
        )

    def _run_surrogate_tier(self, tier: FidelityTier, tier_index: int) -> TierResult:
        """Run the cheap surrogate probe and map pass/fail/escalate (spec 017 §5.2).

        ``pass`` -> promote; ``fail`` -> kill; ``escalate`` -> promote with
        ``escalated=True`` (defer judgment to the oracle, NOT re-graded against the
        kill threshold because the surrogate self-flagged the prediction). A probe
        that raises ``FactoryError`` becomes ``SurrogatePredictionUnavailable`` — the
        tier is never silently skipped.
        """
        assert self._surrogate is not None  # guaranteed by construction validation
        baseline_value = self._baseline_value()
        try:
            probe = self._surrogate.predict(
                observable=self._experiment.success_metric,
                candidate=self._experiment,
                baseline_value=baseline_value,
            )
        except FactoryError as exc:
            raise SurrogatePredictionUnavailable(
                f"surrogate probe unavailable for tier {tier.name!r}: {exc}"
            ) from exc

        escalated = probe.pass_vs_baseline == "escalate"
        if probe.pass_vs_baseline == "fail":
            promoted = False
            kill_reason: str | None = "surrogate predicted miss vs baseline"
        else:
            promoted = True
            kill_reason = None
        return TierResult(
            tier=tier,
            tier_index=tier_index,
            metric_value=probe.predicted_value,
            cost_usd=_SURROGATE_COST_USD,
            wall_clock_seconds=_SURROGATE_WALL_CLOCK_SECONDS,
            promoted=promoted,
            kill_reason=kill_reason,
            escalated=escalated,
            underlying_artifact_hash=probe.provenance_hash,
        )

    def _evaluate_promotion(
        self, tier: FidelityTier, metric_value: float
    ) -> tuple[bool, str | None]:
        """Promote unless ``metric_value`` violates ``tier.kill_threshold`` (§5.2)."""
        if tier.kill_threshold is None:
            return (True, None)
        if self._success_metric_kind == "lower_is_better":
            if metric_value > tier.kill_threshold:
                return (
                    False,
                    f"metric {metric_value} exceeded kill_threshold {tier.kill_threshold}",
                )
        elif metric_value < tier.kill_threshold:
            return (
                False,
                f"metric {metric_value} fell below kill_threshold {tier.kill_threshold}",
            )
        return (True, None)

    def _read_metric(self, run_artifacts: RunArtifacts, tier: FidelityTier) -> float:
        """Read the pre-registered success observable, or raise ``MetricMissing``."""
        metric = run_artifacts.observables.get(self._experiment.success_metric)
        if metric is None:
            raise MetricMissing(
                f"adapter RunArtifacts for tier {tier.name!r} has no observable "
                f"{self._experiment.success_metric!r}"
            )
        return metric

    def _pick_second_simulator(self) -> str:
        """Resolve the sibling simulator id for a CROSS_SIMULATOR tier (§5.3)."""
        if self._second_simulator_resolver is None:
            raise TierOutOfOrder(
                "cross_simulator tier requires a second_simulator_resolver "
                "(catalog equivalence map) but none was injected"
            )
        sibling = self._second_simulator_resolver(self._experiment)
        if sibling == str(self._experiment.simulator_id):
            raise TierOutOfOrder(
                "cross_simulator resolver returned the primary simulator; "
                "at least one distinct equivalent simulator is required"
            )
        return sibling

    def _candidate_for(self, simulator_override: str | None) -> ExperimentSpec:
        """The spec to run; rebinds ``simulator_id`` for a cross-simulator tier."""
        if simulator_override is None:
            return self._experiment
        from factory.artifacts import SimulatorId

        return self._experiment.model_copy(
            update={"simulator_id": SimulatorId(simulator_override)}
        )

    def _baseline_value(self) -> float:
        """Baseline scalar the surrogate compares against (spec 002 ControlDefinition)."""
        baseline = self._experiment.control_definition.baseline_config.get(
            self._experiment.success_metric
        )
        if isinstance(baseline, bool) or not isinstance(baseline, (int, float)):
            return 0.0
        return float(baseline)

    # ----- budget reserve/commit (spec 017 §5.5) -----------------------------

    def _reserve(self, hypothesis_id: HypothesisId, tier: FidelityTier) -> Reservation | None:
        """Reserve the tier's estimated cost; map a denial to ``TierBudgetExhausted``."""
        if self._budget is None:
            return None
        from factory.budget import BudgetError

        try:
            return self._budget.check_and_deduct(
                hypothesis_id=hypothesis_id,
                module="fidelity",
                estimated_cost_usd=tier.cost_estimate_usd,
                estimated_wall_clock_seconds=tier.expected_runtime_seconds,
                description=tier.name,
            )
        except BudgetError as exc:
            raise TierBudgetExhausted(
                f"budget denied reservation for tier {tier.name!r}: {exc}"
            ) from exc

    def _commit(
        self, reservation: Reservation | None, cost_usd: float, wall_clock_seconds: float
    ) -> None:
        """Commit the actual cost against the reservation (no-op without a budget)."""
        if reservation is None:
            return
        reservation.commit(
            actual_cost_usd=cost_usd,
            actual_tokens=0,
            wall_clock_seconds=wall_clock_seconds,
        )

    @staticmethod
    def _cancel(reservation: Reservation | None) -> None:
        """Release a reservation when the adapter run failed (no spend occurred)."""
        if reservation is not None:
            reservation.cancel()

    # ----- telemetry (spec 017 §5.4) -----------------------------------------

    def _emit_tier_started(
        self, hypothesis_id: HypothesisId, tier: FidelityTier, tier_index: int
    ) -> None:
        emit(
            f"{NAMESPACE}.tier_started",
            {
                "hypothesis_id": str(hypothesis_id),
                "tier_kind": tier.kind,
                "tier_name": tier.name,
                "kill_threshold": tier.kill_threshold,
                "cursor_index": tier_index,
            },
        )

    def _emit_tier_promoted(self, hypothesis_id: HypothesisId, result: TierResult) -> None:
        emit(
            f"{NAMESPACE}.tier_promoted",
            {
                "hypothesis_id": str(hypothesis_id),
                "tier_kind": result.tier.kind,
                "tier_name": result.tier.name,
                "metric_value": result.metric_value,
                "cost_usd": result.cost_usd,
                "wall_clock_seconds": result.wall_clock_seconds,
                "escalated": result.escalated,
            },
        )

    def _emit_tier_killed(self, hypothesis_id: HypothesisId, result: TierResult) -> None:
        emit(
            f"{NAMESPACE}.tier_killed",
            {
                "hypothesis_id": str(hypothesis_id),
                "tier_kind": result.tier.kind,
                "tier_name": result.tier.name,
                "metric_value": result.metric_value,
                "kill_reason": result.kill_reason,
                "cost_usd": result.cost_usd,
                "wall_clock_seconds": result.wall_clock_seconds,
            },
        )

    def _emit_ladder_complete(self, hypothesis_id: HypothesisId) -> None:
        emit(
            f"{NAMESPACE}.ladder_complete",
            {
                "hypothesis_id": str(hypothesis_id),
                "terminal_state": "killed" if self._killed else "completed",
                "total_cost_usd": sum(r.cost_usd for r in self._history),
                "total_wall_clock_seconds": sum(r.wall_clock_seconds for r in self._history),
                "tier_count": len(self._history),
            },
        )

    @staticmethod
    def _validate_kind_order(ladder: tuple[FidelityTier, ...]) -> None:
        """Reject a non-increasing kind sequence; warn on equal-rank tiers (§5.1)."""
        for i in range(1, len(ladder)):
            if _KIND_RANK[ladder[i].kind] < _KIND_RANK[ladder[i - 1].kind]:
                raise TierOutOfOrder(
                    f"tier {ladder[i].name!r} (kind {ladder[i].kind}) is cheaper-ranked than "
                    f"the preceding tier {ladder[i - 1].name!r} (kind {ladder[i - 1].kind}); "
                    "the ladder must be non-decreasing in cost rank"
                )
            if _KIND_RANK[ladder[i].kind] == _KIND_RANK[ladder[i - 1].kind]:
                emit(
                    f"{NAMESPACE}.ladder_warning",
                    {
                        "tier_name": ladder[i].name,
                        "tier_kind": ladder[i].kind,
                        "reason": "equal_rank_back_to_back_tiers",
                    },
                    level="warn",
                )

    # ======================================================================
    # Backward-compatibility planner facade (stateless; W4 migration seam).
    # Pure reads over the ladder; take their results explicitly so they never
    # touch the dispatching cursor. See the module docstring.
    # ======================================================================

    def result_for(self, tier_index: int, metric_value: float) -> FidelityTierResult:
        """Build a planner result with lower-is-better kill-threshold evaluation."""
        tier = self._tier_at(tier_index)
        passed = tier.kill_threshold is None or metric_value <= tier.kill_threshold
        return FidelityTierResult(
            tier_index=tier_index,
            tier_name=tier.name,
            tier_kind=tier.kind,
            metric_value=metric_value,
            passed_kill_threshold=passed,
        )

    def schedule(
        self,
        results: tuple[FidelityTierResult, ...] = (),
        validation_result: ValidationResult | None = None,
    ) -> FidelitySchedule:
        """Return per-tier planner decisions and the next dispatch/stop/complete."""
        result_by_index = self._validated_results(results)
        decisions: list[FidelityTierDecision] = []
        terminal_stop = False
        dispatch_selected = False
        for tier_index, tier in enumerate(self._ladder):
            decision = self._decision_for_tier(
                tier_index=tier_index,
                tier=tier,
                result=result_by_index.get(tier_index),
                validation_result=validation_result,
                terminal_stop=terminal_stop,
                dispatch_selected=dispatch_selected,
            )
            decisions.append(decision)
            if decision.action == FidelityDecisionAction.STOP:
                terminal_stop = True
            if decision.action == FidelityDecisionAction.DISPATCH:
                dispatch_selected = True
        return FidelitySchedule(
            decisions=tuple(decisions),
            next_decision=self._next_decision(tuple(decisions)),
        )

    def next_decision(
        self,
        results: tuple[FidelityTierResult, ...] = (),
        validation_result: ValidationResult | None = None,
    ) -> FidelityTierDecision:
        """Return the next actionable planner decision."""
        return self.schedule(results=results, validation_result=validation_result).next_decision

    def _decision_for_tier(
        self,
        tier_index: int,
        tier: FidelityTier,
        result: FidelityTierResult | None,
        validation_result: ValidationResult | None,
        terminal_stop: bool,
        dispatch_selected: bool,
    ) -> FidelityTierDecision:
        if terminal_stop:
            return self._decision(tier_index, tier, FidelityDecisionAction.WAIT, "blocked_by_stop")
        if result is not None:
            if result.passed_kill_threshold:
                return self._decision(
                    tier_index, tier, FidelityDecisionAction.COMPLETE,
                    "tier_result_passed_kill_threshold",
                )
            return self._decision(
                tier_index, tier, FidelityDecisionAction.STOP,
                "tier_result_failed_kill_threshold",
            )
        if tier.kind == "cross_simulator":
            comparison = (
                validation_result.cross_simulator_comparison
                if validation_result is not None
                else None
            )
            if comparison is not None:
                if comparison.passed:
                    return self._decision(
                        tier_index, tier, FidelityDecisionAction.COMPLETE,
                        "cross_simulator_comparison_already_passed",
                    )
                return self._decision(
                    tier_index, tier, FidelityDecisionAction.STOP,
                    "cross_simulator_comparison_failed",
                )
        if dispatch_selected:
            return self._decision(
                tier_index, tier, FidelityDecisionAction.WAIT, "waiting_for_prior_tier"
            )
        return self._decision(
            tier_index, tier, FidelityDecisionAction.DISPATCH, "next_unresolved_tier",
            requires_cross_simulator=tier.kind == "cross_simulator",
        )

    def _validated_results(
        self, results: tuple[FidelityTierResult, ...]
    ) -> dict[int, FidelityTierResult]:
        result_by_index: dict[int, FidelityTierResult] = {}
        for result in results:
            tier = self._tier_at(result.tier_index)
            if result.tier_name != tier.name or result.tier_kind != tier.kind:
                raise TierOutOfOrder(
                    "FidelityTierResult does not match ExperimentSpec.fidelity_ladder at "
                    f"index {result.tier_index}"
                )
            if result.tier_index in result_by_index:
                raise TierOutOfOrder(
                    f"duplicate FidelityTierResult for tier index {result.tier_index}"
                )
            result_by_index[result.tier_index] = result
        return result_by_index

    def _tier_at(self, tier_index: int) -> FidelityTier:
        if tier_index < 0 or tier_index >= len(self._ladder):
            raise IndexError(f"tier index {tier_index} is outside the fidelity ladder")
        return self._ladder[tier_index]

    @staticmethod
    def _decision(
        tier_index: int,
        tier: FidelityTier,
        action: FidelityDecisionAction,
        reason: str,
        *,
        requires_cross_simulator: bool = False,
    ) -> FidelityTierDecision:
        return FidelityTierDecision(
            tier_index=tier_index,
            tier_name=tier.name,
            tier_kind=tier.kind,
            action=action,
            reason=reason,
            requires_cross_simulator=requires_cross_simulator,
        )

    @staticmethod
    def _next_decision(decisions: tuple[FidelityTierDecision, ...]) -> FidelityTierDecision:
        for decision in decisions:
            if decision.action in {FidelityDecisionAction.DISPATCH, FidelityDecisionAction.STOP}:
                return decision
        return FidelityTierDecision(
            tier_index=len(decisions),
            tier_name="complete",
            tier_kind="oracle",
            action=FidelityDecisionAction.COMPLETE,
            reason="fidelity_ladder_complete",
        )


def resolve_underlying_hash(result: TierResult) -> ArtifactHash | None:
    """Return a ``TierResult``'s underlying artifact hash (forensic convenience)."""
    return result.underlying_artifact_hash


__all__ = [
    "MAX_LADDER_TIERS",
    "FidelityDecisionAction",
    "FidelityLadderScheduler",
    "FidelitySchedule",
    "FidelityTierDecision",
    "FidelityTierKind",
    "FidelityTierResult",
    "TierResult",
    "resolve_underlying_hash",
]
