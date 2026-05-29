# test_anonymization.py — Stage-2 anonymized cross-review invariants (spec §5.2)
#
# Proves the load-bearing anti-sycophancy property: in Stage 2 each reviewer sees
# the OTHER members' opinions with vendor/persona identity stripped, and NEVER its
# own opinion (the self-leak that would let self-favoring bias re-enter the exact
# channel anonymization exists to protect). Also proves vendor + persona labels are
# re-attached for the chairman only. The LLM client is always mocked.

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from factory.artifacts import CouncilId
from factory.council.deliberation import Council
from factory.council.mock import MockOpenRouterClient
from factory.llm_client import OpenRouterMessage, OpenRouterResponse, OpenRouterResponseFormat

# The mock client returns a distinct, recognizable view per vendor. We assert on
# these exact strings to prove a reviewer's own view is excluded from its prompt.
_MOCK_VIEW_BY_MODEL = {
    "openai/gpt-5.5": "lacks appropriate ALM penalty constraints",
    "google/gemini-3.1-pro-preview": "high risk of numerical instability",
    "anthropic/claude-opus-4.7": "novel neural surrogate search",
    "x-ai/grok-4.3": "add validation checks",
}


def _prompt_text(messages: Sequence[OpenRouterMessage]) -> str:
    return "\n".join(message["content"] for message in messages)


def _is_stage2(text: str) -> bool:
    return "reviewer for a decision council" in text


def _is_stage3(text: str) -> bool:
    return "Chairman for this deliberation cycle" in text


class _RecordingClient(MockOpenRouterClient):
    """Mock client that records (model, full prompt text) for every call."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, str]] = []

    def invoke(
        self,
        messages: Sequence[OpenRouterMessage],
        *,
        model: str,
        max_tokens: int = 4096,
        response_format: OpenRouterResponseFormat | None = None,
    ) -> OpenRouterResponse:
        self.calls.append((model, _prompt_text(messages)))
        return super().invoke(
            messages, model=model, max_tokens=max_tokens, response_format=response_format
        )


def _run(tmp_path: Path, client: _RecordingClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("factory.council.mock.MockOpenRouterClient", lambda: client)
    council = Council(lineup=Council.mock_lineup(), session_dir=tmp_path, mock_mode=True)
    council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context={"hypothesis_id": "hyp-anon"},
    )


def test_stage2_reviewer_never_sees_its_own_opinion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each Stage-2 reviewer's prompt excludes its OWN opinion and includes the other three.

    This is the regression test for the anonymization self-leak: a reviewer that
    can read and rank its own opinion re-introduces self-favoring bias.
    """
    client = _RecordingClient()
    _run(tmp_path, client, monkeypatch)

    stage2_calls = [(model, text) for model, text in client.calls if _is_stage2(text)]
    # Exactly one cross-review call per vendor.
    assert {model for model, _ in stage2_calls} == set(_MOCK_VIEW_BY_MODEL)
    assert len(stage2_calls) == 4

    for reviewer_model, prompt in stage2_calls:
        own_view = _MOCK_VIEW_BY_MODEL[reviewer_model]
        # The reviewer's OWN opinion text must be absent from its prompt.
        assert own_view not in prompt, (
            f"anonymization self-leak: {reviewer_model} can see its own opinion "
            f"({own_view!r}) in its Stage-2 cross-review prompt"
        )
        # The OTHER three opinions must all be present.
        for other_model, other_view in _MOCK_VIEW_BY_MODEL.items():
            if other_model == reviewer_model:
                continue
            assert other_view in prompt, (
                f"{reviewer_model} should review {other_model}'s opinion ({other_view!r}) "
                f"but it is absent from the Stage-2 prompt"
            )


def test_stage2_prompts_strip_vendor_and_persona_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stage-2 prompts use anonymous Voice letters; no vendor/persona labels leak."""
    client = _RecordingClient()
    _run(tmp_path, client, monkeypatch)

    for _model, text in client.calls:
        if not _is_stage2(text):
            continue
        # The anonymized cross-review block must not name any vendor or model ID.
        assert "Vendor:" not in text
        for model_id in _MOCK_VIEW_BY_MODEL:
            assert model_id not in text, f"model identity {model_id} leaked into Stage-2 prompt"
        # Voice letters are the anonymization device and must be present.
        assert "Voice " in text


def test_stage2_voice_mapping_is_logged_for_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer_voice/reviewees mapping is recorded so a UI can reveal identities."""
    client = _RecordingClient()
    monkeypatch.setattr("factory.council.mock.MockOpenRouterClient", lambda: client)
    council = Council(lineup=Council.mock_lineup(), session_dir=tmp_path, mock_mode=True)
    verdict = council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context={"hypothesis_id": "hyp-anon"},
    )

    session_file = tmp_path / f"{verdict.session_id}.jsonl"
    voice_events = []
    for line in session_file.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        if event.get("event") == "stage2_anonymized_prompt":
            voice_events.append(event)

    assert len(voice_events) == 4
    for event in voice_events:
        reviewer_voice = event["reviewer_voice"]
        reviewees = event["reviewees"]
        # A reviewer never reviews its own voice.
        assert reviewer_voice not in reviewees
        assert len(reviewees) == 3


def test_chairman_prompt_reattaches_vendor_and_persona_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stage-3 re-attaches vendor + persona labels for the chairman only (spec §5.3)."""
    client = _RecordingClient()
    _run(tmp_path, client, monkeypatch)

    chairman_calls = [text for _model, text in client.calls if _is_stage3(text)]
    assert len(chairman_calls) == 1
    chairman_prompt = chairman_calls[0]
    # The chairman sees de-anonymized labels: vendor + persona + model IDs.
    assert "Vendor:" in chairman_prompt
    assert "Persona:" in chairman_prompt
    assert "openai/gpt-5.5" in chairman_prompt
