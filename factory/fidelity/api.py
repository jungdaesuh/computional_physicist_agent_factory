"""Public implementation contract for the fidelity module."""

from __future__ import annotations

from factory.fidelity.active import (
    ActiveLearningDecision,
    ActiveLearningPolicy,
    ActiveLearningReason,
    active_learning_trigger,
)
from factory.fidelity.errors import (
    AdapterRunFailed,
    FidelityError,
    LadderEmpty,
    MetricMissing,
    SurrogatePredictionUnavailable,
    TierBudgetExhausted,
    TierKillThresholdHit,
    TierOutOfOrder,
)
from factory.fidelity.mock import (
    MockSurrogate,
    mock_adapter_run,
    mock_second_simulator_resolver,
)
from factory.fidelity.scheduler import (
    MAX_LADDER_TIERS,
    FidelityDecisionAction,
    FidelityLadderScheduler,
    FidelitySchedule,
    FidelityTierDecision,
    FidelityTierResult,
    resolve_underlying_hash,
)
from factory.fidelity.tiers import (
    FidelityDispatchResult,
    FidelityKind,
    FidelityRunOutcome,
    TierDispatcher,
    promote_tier_results,
    run_next_tier,
)
from factory.fidelity.types import (
    AdapterRunFn,
    SecondSimulatorResolver,
    SuccessMetricKind,
    SurrogateProbe,
    TierResult,
)
from factory.module_contracts import ModuleContract

MODULE_CONTRACT = ModuleContract(
    module_name="fidelity",
    spec_id="017",
    responsibility=(
        "Traverse an experiment fidelity ladder, dispatching each tier to its "
        "substrate (adapter run / surrogate probe) and promoting or killing on its "
        "result."
    ),
    required_inputs=(
        "ExperimentSpec",
        "SurrogateProbeResult",
        "RunArtifacts",
    ),
    # The dispatching scheduler emits a ``TierResult`` per tier; the legacy planner
    # facade (still consumed by the G4 driver) emits ``FidelityTierDecision``.
    produced_outputs=("TierResult", "FidelityTierDecision"),
)


def describe_contract() -> ModuleContract:
    """Return the stable public contract for this module."""
    return MODULE_CONTRACT


__all__ = [
    "MAX_LADDER_TIERS",
    "MODULE_CONTRACT",
    "ActiveLearningDecision",
    "ActiveLearningPolicy",
    "ActiveLearningReason",
    "AdapterRunFailed",
    "AdapterRunFn",
    "FidelityDecisionAction",
    "FidelityDispatchResult",
    "FidelityError",
    "FidelityKind",
    "FidelityLadderScheduler",
    "FidelityRunOutcome",
    "FidelitySchedule",
    "FidelityTierDecision",
    "FidelityTierResult",
    "LadderEmpty",
    "MetricMissing",
    "MockSurrogate",
    "SecondSimulatorResolver",
    "SuccessMetricKind",
    "SurrogatePredictionUnavailable",
    "SurrogateProbe",
    "TierBudgetExhausted",
    "TierDispatcher",
    "TierKillThresholdHit",
    "TierOutOfOrder",
    "TierResult",
    "active_learning_trigger",
    "describe_contract",
    "mock_adapter_run",
    "mock_second_simulator_resolver",
    "promote_tier_results",
    "resolve_underlying_hash",
    "run_next_tier",
]
