"""End-to-end literature discovery: real gaps persisted, promoted-only sources, LLM seam.

This is the G0 contract the state machine consumes: a bounded run returns
``gap_candidate_hashes`` pointing at persisted, verifiable GapCandidate artifacts
whose ``source_papers`` are promoted-only, and an optional ``DecisionClient`` is the
only LLM seam (replayed via FileClient, never live).
"""

from __future__ import annotations

import json
from pathlib import Path

from factory.artifacts.api import GapCandidate, load_artifact_verified
from factory.literature.api import (
    LiteratureDiscoveryRequest,
    fixture_seed_work_id,
    load_fixture_works,
    run_literature_discovery,
)
from factory.literature.llm_judge import GAP_JUDGE_MODEL
from factory.llm_client import FileClient


def _request(tmp_path: Path, **overrides: object) -> LiteratureDiscoveryRequest:
    base: dict[str, object] = {
        "seed_query": "stellarator coil simplicity",
        "graph_db_path": tmp_path / "graph.sqlite",
        "paper_store_root": tmp_path / "papers",
        "max_depth": 2,
        "branch_factor": 10,
        "promote_top_k": 7,
        "mock_mode": True,
    }
    base.update(overrides)
    return LiteratureDiscoveryRequest(**base)  # type: ignore[arg-type]


def test_discovery_persists_real_gap_candidates_promoted_only(tmp_path: Path) -> None:
    result = run_literature_discovery(_request(tmp_path))

    assert result.gap_candidate_hashes
    assert set(result.gap_types) == {
        "structural_hole",
        "methodology_transfer",
        "contradiction",
        "negative_result",
    }
    promoted = set(result.promoted_work_ids)
    for digest in result.gap_candidate_hashes:
        gap = load_artifact_verified(result.artifacts_dir / f"{digest}.json", GapCandidate)
        gap.verify_self()
        assert digest != "0" * 64
        # source_papers are promoted-only (spec §4.4) — the full ranked set never leaks.
        assert set(gap.source_papers) <= promoted


def test_seed_search_finds_the_fixture_seed(tmp_path: Path) -> None:
    # The fixture seed is reachable from the seed-search the discovery runs.
    works = load_fixture_works()
    assert fixture_seed_work_id() in works

    result = run_literature_discovery(_request(tmp_path))

    assert fixture_seed_work_id() in result.source_work_ids


def test_discovery_uses_decision_client_only_when_supplied(tmp_path: Path) -> None:
    # With a judge transcript supplied, the run spends through the gemini-flash seam.
    transcript = tmp_path / "judge.json"
    transcript.write_text(
        json.dumps(
            [
                {
                    "text": json.dumps({"confirmed": True, "confidence": 0.8, "rationale": "ok"}),
                    "model_id_actual": GAP_JUDGE_MODEL,
                    "input_tokens": 100,
                    "output_tokens": 20,
                }
                for _ in range(4)
            ]
        ),
        encoding="utf-8",
    )

    result = run_literature_discovery(
        _request(tmp_path), decision_client=FileClient(transcript)
    )

    assert result.gap_judge_cost_usd > 0.0
    assert result.gap_candidate_hashes


def test_discovery_without_client_spends_nothing(tmp_path: Path) -> None:
    result = run_literature_discovery(_request(tmp_path))

    # No DecisionClient -> deterministic heuristic path, zero LLM spend.
    assert result.gap_judge_cost_usd == 0.0
