# test_api.py — Unit tests for the public API of strategy
#
# Guards the public-surface contract: consumers wiring a live StrategyArchive
# (which requires a non-None GuideLLM in attribute_surprise) must be able to do
# so entirely via `factory.strategy`, without reaching into private submodules
# such as `factory.strategy.archive` or `factory.strategy.beliefs`.

from __future__ import annotations

import factory.strategy as strategy_pkg
from factory.strategy import (
    FeasibilityBucket,
    GeminiFlashGuideLLM,
    GuideLLM,
    MockGuideLLM,
)
from factory.strategy.archive import GeminiFlashGuideLLM as _ArchiveGeminiFlashGuideLLM
from factory.strategy.archive import MockGuideLLM as _ArchiveMockGuideLLM
from factory.strategy.beliefs import FeasibilityBucket as _BeliefsFeasibilityBucket
from factory.strategy.beliefs import GuideLLM as _BeliefsGuideLLM


def test_guide_llm_clients_exported_from_public_surface() -> None:
    """GeminiFlashGuideLLM + MockGuideLLM are re-exported, identical to their SSOT defs."""
    assert GeminiFlashGuideLLM is _ArchiveGeminiFlashGuideLLM
    assert MockGuideLLM is _ArchiveMockGuideLLM


def test_guide_llm_protocol_and_bucket_exported_from_public_surface() -> None:
    """The GuideLLM protocol + FeasibilityBucket alias consumers type against are public."""
    assert GuideLLM is _BeliefsGuideLLM
    assert FeasibilityBucket is _BeliefsFeasibilityBucket


def test_guide_llm_symbols_listed_in_all() -> None:
    """Re-exported GuideLLM symbols are declared in the package __all__ (explicit surface)."""
    for name in ("GuideLLM", "GeminiFlashGuideLLM", "MockGuideLLM", "FeasibilityBucket"):
        assert name in strategy_pkg.__all__


def test_mock_guide_llm_satisfies_guide_llm_protocol() -> None:
    """The public MockGuideLLM is a structural GuideLLM — the type the archive requires."""
    guide: GuideLLM = MockGuideLLM()
    assert hasattr(guide, "boolean")
    assert hasattr(guide, "feasibility_bucket")
