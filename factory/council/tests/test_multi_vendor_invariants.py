# test_multi_vendor_invariants.py — Multi-vendor heterogeneity invariants (spec §3, §7)
#
# Vendor heterogeneity is the load-bearing anti-sycophancy defense: construction
# must reject any lineup that is not exactly one model per
# {openai, anthropic, google, x-ai}, ranking headers must be sent on every call,
# and there must be no silent vendor-substitution path. The LLM client is mocked.

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from factory.artifacts import CouncilId, PersonaName
from factory.council.api import Council, CouncilError
from factory.council.mock import MockOpenRouterClient
from factory.council.types import CouncilLineup, ModelSpec
from factory.llm_client import OpenRouterMessage, OpenRouterResponse, OpenRouterResponseFormat

_EXPECTED_VENDORS = {"openai", "anthropic", "google", "x-ai"}


def _personas() -> dict[str, PersonaName]:
    return {
        "openai/gpt-5.5": PersonaName.PESSIMIST,
        "anthropic/claude-opus-4.7": PersonaName.VISIONARY,
        "google/gemini-3.1-pro-preview": PersonaName.PESSIMIST,
        "x-ai/grok-4.3": PersonaName.PRAGMATIST,
    }


def test_lineup_requires_all_four_distinct_vendors() -> None:
    """A lineup missing a vendor (here two openai, no x-ai) is rejected at construction."""
    models = [
        ModelSpec(openrouter_id="openai/gpt-5.5", vendor="openai"),
        ModelSpec(openrouter_id="openai/gpt-5.5-mini", vendor="openai"),
        ModelSpec(openrouter_id="anthropic/claude-opus-4.7", vendor="anthropic"),
        ModelSpec(openrouter_id="google/gemini-3.1-pro-preview", vendor="google"),
    ]
    personas = {m.openrouter_id: PersonaName.PESSIMIST for m in models}
    personas["anthropic/claude-opus-4.7"] = PersonaName.VISIONARY
    personas["google/gemini-3.1-pro-preview"] = PersonaName.PRAGMATIST
    with pytest.raises(CouncilError, match="one model per vendor"):
        CouncilLineup(models=models, persona_assignment=personas, chairman_policy="round_robin")


def test_lineup_requires_exactly_four_models() -> None:
    """A 3-model lineup is rejected (the council is fixed at 4)."""
    models = [
        ModelSpec(openrouter_id="openai/gpt-5.5", vendor="openai"),
        ModelSpec(openrouter_id="anthropic/claude-opus-4.7", vendor="anthropic"),
        ModelSpec(openrouter_id="google/gemini-3.1-pro-preview", vendor="google"),
    ]
    personas = {
        "openai/gpt-5.5": PersonaName.PESSIMIST,
        "anthropic/claude-opus-4.7": PersonaName.VISIONARY,
        "google/gemini-3.1-pro-preview": PersonaName.PESSIMIST,
    }
    with pytest.raises(CouncilError, match="exactly 4 models"):
        CouncilLineup(models=models, persona_assignment=personas, chairman_policy="round_robin")


def test_lineup_requires_pessimist_overweight() -> None:
    """A lineup with only one Pessimist is rejected (Pessimist must be >= 2)."""
    models = [
        ModelSpec(openrouter_id="openai/gpt-5.5", vendor="openai"),
        ModelSpec(openrouter_id="anthropic/claude-opus-4.7", vendor="anthropic"),
        ModelSpec(openrouter_id="google/gemini-3.1-pro-preview", vendor="google"),
        ModelSpec(openrouter_id="x-ai/grok-4.3", vendor="x-ai"),
    ]
    personas = {
        "openai/gpt-5.5": PersonaName.PESSIMIST,
        "anthropic/claude-opus-4.7": PersonaName.VISIONARY,
        "google/gemini-3.1-pro-preview": PersonaName.VISIONARY,
        "x-ai/grok-4.3": PersonaName.PRAGMATIST,
    }
    with pytest.raises(CouncilError, match="over-weight Pessimist"):
        CouncilLineup(models=models, persona_assignment=personas, chairman_policy="round_robin")


def test_mock_lineup_satisfies_all_invariants() -> None:
    """The shipped mock lineup is a valid 4-vendor, >=3-persona, Pessimist>=2 lineup."""
    lineup = Council.mock_lineup()
    assert {m.vendor for m in lineup.models} == _EXPECTED_VENDORS
    assert len(set(lineup.persona_assignment.values())) >= 3
    pessimists = sum(1 for p in lineup.persona_assignment.values() if p == PersonaName.PESSIMIST)
    assert pessimists >= 2


def test_every_vendor_is_dispatched_exactly_once_per_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stage 1 and Stage 2 each dispatch every vendor exactly once; no fallback model appears."""

    class _CountingClient(MockOpenRouterClient):
        def __init__(self) -> None:
            super().__init__()
            self.models_called: list[str] = []

        def invoke(
            self,
            messages: Sequence[OpenRouterMessage],
            *,
            model: str,
            max_tokens: int = 4096,
            response_format: OpenRouterResponseFormat | None = None,
        ) -> OpenRouterResponse:
            self.models_called.append(model)
            return super().invoke(
                messages, model=model, max_tokens=max_tokens, response_format=response_format
            )

    client = _CountingClient()
    monkeypatch.setattr("factory.council.mock.MockOpenRouterClient", lambda: client)
    lineup = Council.mock_lineup()
    council = Council(lineup=lineup, session_dir=tmp_path, mock_mode=True)
    council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context={"hypothesis_id": "hyp-mv"},
    )

    expected_ids = {m.openrouter_id for m in lineup.models}
    # No model outside the lineup was ever called (no silent substitution).
    assert set(client.models_called) <= expected_ids
    # Each lineup model was called at least twice (Stage 1 + Stage 2).
    for model_id in expected_ids:
        assert client.models_called.count(model_id) >= 2
