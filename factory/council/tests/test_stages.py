# test_stages.py — Three-stage protocol, exercised stage-by-stage (spec §5, §7)
#
# Verifies each stage of the deliberation produces its expected session-log events
# and that the stages run in order (Stage 1 first opinions -> Stage 2 anonymized
# cross-review -> Stage 3 chairman synthesis -> verdict). The LLM client is mocked.

from __future__ import annotations

import json
from pathlib import Path

from factory.artifacts import CouncilId, CouncilVerdict
from factory.council.deliberation import Council


def _events(session_file: Path) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in session_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _run(tmp_path: Path) -> tuple[CouncilVerdict, list[dict[str, object]]]:
    council = Council(lineup=Council.mock_lineup(), session_dir=tmp_path, mock_mode=True)
    verdict = council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context={"hypothesis_id": "hyp-stages"},
    )
    return verdict, _events(tmp_path / f"{verdict.session_id}.jsonl")


def test_stage1_emits_four_first_opinion_responses(tmp_path: Path) -> None:
    """Stage 1 dispatches all four vendors and logs a response (with model_id_actual) each."""
    _, events = _run(tmp_path)
    stage1 = [e for e in events if e["event"] == "stage1_response"]
    assert len(stage1) == 4
    assert {e["model_id"] for e in stage1} == {
        "openai/gpt-5.5",
        "anthropic/claude-opus-4.7",
        "google/gemini-3.1-pro-preview",
        "x-ai/grok-4.3",
    }
    for e in stage1:
        assert e["model_id_actual"]
        assert e["input_tokens"] and e["output_tokens"]


def test_stage2_emits_four_anonymized_reviews(tmp_path: Path) -> None:
    """Stage 2 produces one anonymized cross-review per vendor with rankings + critiques."""
    _, events = _run(tmp_path)
    prompts = [e for e in events if e["event"] == "stage2_anonymized_prompt"]
    responses = [e for e in events if e["event"] == "stage2_response"]
    assert len(prompts) == 4
    assert len(responses) == 4
    for e in responses:
        assert isinstance(e["rankings"], dict)
        assert isinstance(e["critiques"], dict)


def test_stage3_emits_chairman_synthesis_and_verdict(tmp_path: Path) -> None:
    """Stage 3 logs a chairman prompt + response, and the verdict carries preserved dissent."""
    verdict, events = _run(tmp_path)
    assert any(e["event"] == "stage3_chairman_prompt" for e in events)
    assert any(e["event"] == "stage3_response" for e in events)
    assert verdict.chairman_decision in {"approve", "reject", "qualified", "no_consensus"}
    assert len(verdict.preserved_dissents) >= 1


def test_stages_run_in_order(tmp_path: Path) -> None:
    """The session log orders the stages: start -> stage1 -> stage2 -> stage3 -> end."""
    _, events = _run(tmp_path)
    order = [e["event"] for e in events]

    def first_index(name: str) -> int:
        return next(i for i, e in enumerate(order) if e == name)

    assert first_index("session_start") == 0
    assert first_index("stage1_response") < first_index("stage2_anonymized_prompt")
    assert first_index("stage2_response") < first_index("stage3_chairman_prompt")
    assert first_index("stage3_response") < first_index("session_end")
    assert order[-1] == "session_end"


def test_verdict_provenance_hash_is_64_hex(tmp_path: Path) -> None:
    """The emitted verdict carries a recomputed 64-hex provenance hash."""
    verdict, _ = _run(tmp_path)
    assert len(verdict.provenance_hash) == 64
    assert all(c in "0123456789abcdef" for c in verdict.provenance_hash)
    assert verdict.provenance_hash != "0" * 64
