"""The Gap Miner reaches the LLM only through a budget-gated DecisionClient.

Tests replay the shared ``factory.llm_client.FileClient`` transcript (no live
OpenRouter call) and assert: the judge confirms/down-weights findings, the budget
ceiling refuses spend once reached, and a malformed verdict fails loudly.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from factory.literature.api import OpenAlexAuthor, OpenAlexWork, mine_gap_candidates
from factory.literature.llm_judge import (
    GAP_JUDGE_MODEL,
    GapJudge,
    GapJudgeBudgetExhausted,
    GapJudgeResponseInvalid,
)
from factory.llm_client import FileClient, OpenRouterMessage, OpenRouterResponse


class _RecordingFileClient(FileClient):
    """FileClient that records the model + message roles it was invoked with."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.models: list[str] = []

    def invoke(
        self,
        messages: Sequence[OpenRouterMessage],
        *,
        model: str,
        max_tokens: int = 4096,
        response_format: object | None = None,
    ) -> OpenRouterResponse:
        self.models.append(model)
        return super().invoke(
            messages,
            model=model,
            max_tokens=max_tokens,
            response_format=response_format,  # type: ignore[arg-type]
        )


def _transcript(tmp_path: Path, *verdicts: tuple[bool, float, str]) -> Path:
    import json

    entries = [
        {
            "text": json.dumps({"confirmed": ok, "confidence": conf, "rationale": why}),
            "model_id_actual": GAP_JUDGE_MODEL,
            "input_tokens": 100,
            "output_tokens": 20,
        }
        for ok, conf, why in verdicts
    ]
    path = tmp_path / "judge.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


def _contradiction_pair() -> tuple[OpenAlexWork, ...]:
    base = OpenAlexWork(
        work_id="P0",
        title="Confinement base",
        abstract="confinement plasma baseline",
        referenced_work_ids=(),
        related_work_ids=(),
        is_open_access=True,
        doi=None,
        citation_count=200,
        publication_year=2020,
        authors=(OpenAlexAuthor(name="A"),),
    )
    pos = OpenAlexWork(
        work_id="P1",
        title="Improved confinement",
        abstract="we significantly improve plasma confinement effective across scenarios",
        referenced_work_ids=("P0",),
        related_work_ids=(),
        is_open_access=True,
        doi=None,
        citation_count=20,
        publication_year=2024,
        authors=(OpenAlexAuthor(name="B"),),
    )
    neg = OpenAlexWork(
        work_id="P2",
        title="Confinement null",
        abstract="did not improve plasma confinement; no significant effect; attempt failed",
        referenced_work_ids=("P0",),
        related_work_ids=(),
        is_open_access=True,
        doi=None,
        citation_count=1,
        publication_year=2025,
        authors=(OpenAlexAuthor(name="C"),),
    )
    return (base, pos, neg)


def test_judge_confirms_finding_via_fileclient_no_live_call(tmp_path: Path) -> None:
    # One transcript entry per possible finding (the miner adjudicates each finding).
    confirm = (True, 0.9, "genuine contradiction")
    client = _RecordingFileClient(_transcript(tmp_path, confirm, confirm, confirm, confirm))
    judge = GapJudge(client)

    gaps = mine_gap_candidates(_contradiction_pair(), seed_query="plasma confinement", judge=judge)

    assert any(gap.gap_type.value == "contradiction" for gap in gaps)
    # Every judge call used the cheap gemini-flash model and actually spent.
    assert client.models and all(model == GAP_JUDGE_MODEL for model in client.models)
    assert judge.spent_usd > 0.0
    # Confirmed rationale is woven into the GapCandidate rationale.
    assert any("genuine contradiction" in gap.rationale for gap in gaps)


def test_judge_rejection_drops_every_finding(tmp_path: Path) -> None:
    reject = (False, 0.1, "not a real gap")
    client = FileClient(_transcript(tmp_path, reject, reject, reject, reject))
    judge = GapJudge(client)

    gaps = mine_gap_candidates(_contradiction_pair(), seed_query="plasma confinement", judge=judge)

    # A judge that rejects everything drops all findings — the LLM gates the miner.
    assert gaps == ()


def test_budget_ceiling_refuses_spend_once_reached(tmp_path: Path) -> None:
    # A zero ceiling means the very first call is refused before spending.
    client = FileClient(_transcript(tmp_path, (True, 0.9, "x")))
    judge = GapJudge(client, cost_ceiling_usd=0.0)

    with pytest.raises(GapJudgeBudgetExhausted):
        mine_gap_candidates(_contradiction_pair(), seed_query="plasma confinement", judge=judge)
    assert judge.spent_usd == 0.0


def test_malformed_verdict_fails_loudly(tmp_path: Path) -> None:
    import json

    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps(
            [
                {
                    "text": "not json",
                    "model_id_actual": GAP_JUDGE_MODEL,
                    "input_tokens": 1,
                    "output_tokens": 1,
                }
            ]
        ),
        encoding="utf-8",
    )
    judge = GapJudge(FileClient(bad))

    with pytest.raises(GapJudgeResponseInvalid):
        mine_gap_candidates(_contradiction_pair(), seed_query="plasma confinement", judge=judge)
