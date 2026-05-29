# test_persona_loading.py — Persona template loading + rendering (spec §4, §7)
#
# The three persona templates load and render the {council_id}, {question}, and
# {context} placeholders into each model's system_instruction via the
# persona_assignment map. The LLM client is mocked; rendered prompts are read back
# from the session log.

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from factory.artifacts import CouncilId, PersonaName
from factory.council.deliberation import Council
from factory.council.mock import MockOpenRouterClient
from factory.llm_client import OpenRouterMessage, OpenRouterResponse, OpenRouterResponseFormat
from factory.paths import config_file

_PERSONAS = ["visionary", "pessimist", "pragmatist"]


def test_all_three_persona_templates_exist_and_carry_placeholders() -> None:
    """Each persona template file exists and declares the three substitution placeholders."""
    for persona in _PERSONAS:
        path = config_file("council", "personas", f"{persona}.md")
        assert path.exists(), f"missing persona template: {path}"
        content = path.read_text(encoding="utf-8")
        assert "{council_id}" in content
        assert "{question}" in content
        assert "{context}" in content


def test_persona_templates_render_without_keyerror() -> None:
    """Rendering substitutes the placeholders and leaves no unresolved braces."""
    for persona in _PERSONAS:
        content = config_file("council", "personas", f"{persona}.md").read_text(encoding="utf-8")
        rendered = content.format(
            council_id="C1", question="Is this worthy?", context='{"k": "v"}'
        )
        assert "Is this worthy?" in rendered
        assert "{council_id}" not in rendered
        assert "{question}" not in rendered


def test_each_model_gets_its_assigned_persona_in_the_system_instruction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stage-1 system instruction for each model is rendered from its assigned persona."""

    class _RecordingClient(MockOpenRouterClient):
        def __init__(self) -> None:
            super().__init__()
            self.system_by_model: dict[str, str] = {}

        def invoke(
            self,
            messages: Sequence[OpenRouterMessage],
            *,
            model: str,
            max_tokens: int = 4096,
            response_format: OpenRouterResponseFormat | None = None,
        ) -> OpenRouterResponse:
            text = "\n".join(m["content"] for m in messages)
            # Record only the Stage-1 system instruction (first call per model).
            is_stage2_or_3 = (
                "reviewer for a decision council" in text
                or "Chairman for this deliberation cycle" in text
            )
            if not is_stage2_or_3 and model not in self.system_by_model:
                self.system_by_model[model] = messages[0]["content"]
            return super().invoke(
                messages, model=model, max_tokens=max_tokens, response_format=response_format
            )

    client = _RecordingClient()
    monkeypatch.setattr("factory.council.mock.MockOpenRouterClient", lambda: client)
    lineup = Council.mock_lineup()
    council = Council(lineup=lineup, session_dir=tmp_path, mock_mode=True)
    council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context={"hypothesis_id": "hyp-persona", "detail": "stellarator"},
    )

    persona_marker = {
        PersonaName.PESSIMIST: "Pessimist",
        PersonaName.VISIONARY: "Visionary",
        PersonaName.PRAGMATIST: "Pragmatist",
    }
    for model_id, persona in lineup.persona_assignment.items():
        rendered = client.system_by_model[model_id]
        assert persona_marker[persona] in rendered, (
            f"{model_id} should run under {persona} but its system instruction "
            f"does not name that persona"
        )
        # The context placeholder was substituted with the serialized context JSON.
        assert "stellarator" in rendered


def test_stage1_prompt_event_logs_rendered_system_instruction(tmp_path: Path) -> None:
    """The session log captures the rendered system instruction + persona per model."""
    lineup = Council.mock_lineup()
    council = Council(lineup=lineup, session_dir=tmp_path, mock_mode=True)
    verdict = council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context={"hypothesis_id": "hyp-persona"},
    )

    session_file = tmp_path / f"{verdict.session_id}.jsonl"
    stage1_prompts = [
        json.loads(line)
        for line in session_file.read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("event") == "stage1_prompt"
    ]
    assert len(stage1_prompts) == 4
    for event in stage1_prompts:
        assert event["system_instruction"]
        assert event["persona"] in {p.value for p in PersonaName}
