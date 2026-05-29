# api.py — Public interface of strategy
#
# This file defines the public-facing API for the strategy module.
# All functions/classes have docstrings and log their calls.

from __future__ import annotations

from factory.strategy.archive import (
    GeminiFlashGuideLLM,
    LedgerSurpriseSink,
    MockGuideLLM,
    StrategyArchive,
    StrategyArchiveConfig,
)
from factory.strategy.beliefs import FeasibilityBucket, GuideLLM
from factory.strategy.distill import extract_behavior_descriptor
from factory.strategy.errors import (
    BehaviorDescriptorCorrupt,
    BehaviorDescriptorMissing,
    BucketCountsEmpty,
    DirichletDegenerateAlpha,
    GuideLLMRefusal,
    LineageSelectionEmpty,
    StrategyArchiveError,
    StrategyError,
    SurpriseInvariantViolation,
    UCTAllScoresZero,
)
from factory.strategy.evidence import (
    CandidateCycleMetrics,
    collect_cycle_strategy_evidence,
    merge_constraint_overshoot_json,
    positive_constraint_overshoots,
)
from factory.strategy.offline import distill_offline_strategies

__all__ = [
    "StrategyArchive",
    "StrategyArchiveConfig",
    "LedgerSurpriseSink",
    "GuideLLM",
    "GeminiFlashGuideLLM",
    "MockGuideLLM",
    "FeasibilityBucket",
    "extract_behavior_descriptor",
    "collect_cycle_strategy_evidence",
    "positive_constraint_overshoots",
    "merge_constraint_overshoot_json",
    "CandidateCycleMetrics",
    "distill_offline_strategies",
    "StrategyError",
    "StrategyArchiveError",
    "SurpriseInvariantViolation",
    "DirichletDegenerateAlpha",
    "BucketCountsEmpty",
    "BehaviorDescriptorMissing",
    "BehaviorDescriptorCorrupt",
    "GuideLLMRefusal",
    "UCTAllScoresZero",
    "LineageSelectionEmpty",
]
