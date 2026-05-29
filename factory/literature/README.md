# Literature Module (Spec 007)

This module implements the OpenAlex literature-discovery surface described in
`docs/specs/007-literature-discovery.md`: bounded OpenAlex traversal, multi-factor
ranking, a Paper Store with extracted evidence, and a real Gap Miner that emits
`GapCandidate` artifacts.

## Quick Start

Run this module in mock mode (uses `fixtures/graph.json`, no network):
```bash
python -m factory.literature --mock-mode mine-gaps --seed-query "QI stellarator coil simplicity"
```

## What the Gap Miner does

Gap detection is **real analysis** over the promoted papers, not constant rationales:

- `structural_hole` — citation-disconnected clusters that share vocabulary (`analysis.py`).
- `methodology_transfer` — a method present in one cluster, absent from an adjacent one.
- `contradiction` — a pair of papers with opposing polarity on a shared entity.
- `negative_result` — under-cited papers carrying explicit limitations / nulls.

Confidence is derived from the evidence; different inputs yield different gaps. Where
the spec calls for natural-language judgement, findings are adjudicated by a
budget-gated `GapJudge` over the shared `factory.llm_client.OpenRouterClient`
(`google/gemini-3.5-flash`); with no client supplied the deterministic heuristic
path runs offline. Tests replay the LLM via `FileClient` — never a live call.

Mined `GapCandidate`s are persisted via `factory.literature.run_literature_discovery`
with a real `provenance_hash`; `source_papers` are promoted-only (spec §4.4).

## Layout

- `client.py` / `graph_store.py` / `paper_store.py` — OpenAlex client, SQLite graph cache, Paper Store.
- `miner.py` — bounded traversal + `mine_gap_candidates`.
- `analysis.py` — per-`gap_type` detectors. `ranking.py` — MMR + graph-role ranker.
- `evidence.py` — `ExtractedEvidence` v1 + extraction. `llm_judge.py` — budget-gated LLM seam.
- `tools.py` — the five agent tools. `config/` — TraversalPolicy YAML + loader. `fixtures/` — mock graph/evidence/bibtex.

## Typical Usage

See `tests/test_discovery.py` (end-to-end) and `tests/test_literature_typical_usage.py`.
