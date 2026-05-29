# test_sycophancy_detection.py — Sycophancy detection statistic (spec §5.4)
#
# Proves the load-bearing statistic is max (groupthink: 3 agree + 1 dissenter)
# rather than mean, the N=4 one-tight-pair case the spec mandates, and that the
# threshold is read from config (calibratable). The real cosine path is exercised
# with injected embeddings (not the Jaccard mock surrogate) so the production
# statistic itself is under test, with no model download in CI.

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pytest

from factory.artifacts import CouncilId, PersonaName
from factory.council.api import Council, CouncilSycophancyDetected, CouncilThresholds
from factory.council.deliberation import SycophancyDetector
from factory.council.types import FirstOpinion


def _opinion(model: str, view: str, persona: PersonaName = PersonaName.PESSIMIST) -> FirstOpinion:
    return FirstOpinion(
        openrouter_id=model, vendor="openai", persona=persona, view=view, self_rank=3
    )


class _InjectedEmbeddingModel:
    """Stand-in for SentenceTransformer that returns caller-fixed vectors.

    Lets us drive the REAL cosine + max reduction in SycophancyDetector with
    controlled geometry — exercising the production statistic, not the Jaccard
    mock — without downloading all-mpnet-base-v2 in CI.
    """

    def __init__(self, vectors: list[list[float]]) -> None:
        self._vectors = vectors

    def encode(self, texts: list[str]) -> np.ndarray:
        del texts
        return np.array(self._vectors, dtype=float)


def _detector_with_embeddings(vectors: list[list[float]]) -> SycophancyDetector:
    detector = SycophancyDetector(mock_mode=True)  # avoid the real model load
    detector.mock_mode = False  # force the real cosine path
    detector._model = _InjectedEmbeddingModel(vectors)
    return detector


def test_max_statistic_catches_one_tight_pair_that_mean_would_miss() -> None:
    """N=4, one near-identical pair + two near-orthogonal others: max fires, mean does not.

    The canonical groupthink shape (3 agree tightly + 1 dissenter is the mirror
    image; here one tight pair) is exactly the case where mean dilutes the signal
    below threshold while max catches it. This is the spec §5.4 mandated test.
    """
    # Voice 1 and Voice 2 are near-identical (cos ~ 1.0); Voices 3 and 4 are
    # near-orthogonal to everything. Of the 6 unordered pairs, only (1,2) is high.
    vectors = [
        [1.0, 0.0, 0.0, 0.0],  # opinion 1
        [0.999, 0.0447, 0.0, 0.0],  # opinion 2 ~ opinion 1 (cos ~ 0.999)
        [0.0, 0.0, 1.0, 0.0],  # opinion 3 (orthogonal)
        [0.0, 0.0, 0.0, 1.0],  # opinion 4 (orthogonal)
    ]
    opinions = [
        _opinion("openai/gpt-5.5", "v1"),
        _opinion("anthropic/claude-opus-4.7", "v2"),
        _opinion("google/gemini-3.1-pro-preview", "v3"),
        _opinion("x-ai/grok-4.3", "v4"),
    ]
    detector = _detector_with_embeddings(vectors)

    max_agreement = detector.detect_sycophancy(opinions)

    # Recompute mean over the same 6 unordered pairs to show it would NOT fire.
    embeddings = np.array(vectors)
    sims = [
        float(
            np.dot(embeddings[i], embeddings[j])
            / (np.linalg.norm(embeddings[i]) * np.linalg.norm(embeddings[j]))
        )
        for i in range(4)
        for j in range(i + 1, 4)
    ]
    assert len(sims) == 4 * 3 // 2  # exactly 6 unordered pairs, no self-pairs
    mean_agreement = sum(sims) / len(sims)

    threshold = 0.85
    assert max_agreement > threshold, "max must fire on the single tight pair"
    assert mean_agreement < threshold, "mean would miss it — proving why max is required"


def test_orthogonal_opinions_do_not_trip_the_detector() -> None:
    """A healthy, diverse lineup (all pairs far apart) yields a low max agreement."""
    vectors = [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]
    opinions = [
        _opinion("openai/gpt-5.5", "v1"),
        _opinion("anthropic/claude-opus-4.7", "v2"),
        _opinion("google/gemini-3.1-pro-preview", "v3"),
        _opinion("x-ai/grok-4.3", "v4"),
    ]
    detector = _detector_with_embeddings(vectors)
    assert detector.detect_sycophancy(opinions) < 0.85


def test_pair_count_is_n_choose_2_excluding_self_pairs() -> None:
    """The statistic enumerates exactly N*(N-1)/2 unordered pairs (spec §5.4)."""
    # cos(x,x)=1 would saturate max if self-pairs were counted; identical-but-distinct
    # vectors with one shared axis keep the max strictly below 1 unless a real pair
    # is tight. Here all four are mutually orthogonal -> max is 0, proving self-pairs
    # (which would force max=1) are excluded.
    vectors = [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]
    detector = _detector_with_embeddings(vectors)
    opinions = [_opinion(f"m{i}", f"v{i}") for i in range(4)]
    assert detector.detect_sycophancy(opinions) == pytest.approx(0.0, abs=1e-9)


def test_deliberation_hard_fails_on_sycophancy_at_configured_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Identical first opinions trip CouncilSycophancyDetected before Stage 2 (hard fail)."""
    from factory.council.mock import MockOpenRouterClient
    from factory.llm_client import OpenRouterMessage, OpenRouterResponse, OpenRouterResponseFormat

    identical_view = '{"view": "Approve. Unambiguously correct and excellent.", "self_rank": 5}'

    class _IdenticalOpinionClient(MockOpenRouterClient):
        def invoke(
            self,
            messages: Sequence[OpenRouterMessage],
            *,
            model: str,
            max_tokens: int = 4096,
            response_format: OpenRouterResponseFormat | None = None,
        ) -> OpenRouterResponse:
            del messages, max_tokens, response_format
            return OpenRouterResponse(
                text=identical_view,
                model_id_actual=model,
                input_tokens=10,
                output_tokens=10,
                cost_usd=0.0,
            )

    monkeypatch.setattr(
        "factory.council.mock.MockOpenRouterClient", lambda: _IdenticalOpinionClient()
    )
    council = Council(lineup=Council.mock_lineup(), session_dir=tmp_path, mock_mode=True)

    with pytest.raises(CouncilSycophancyDetected):
        council.deliberate(
            council_id=CouncilId.C1_WORTHINESS,
            question="Should this gate pass?",
            context={"hypothesis_id": "hyp-syco"},
        )


def test_sycophancy_threshold_is_read_from_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relaxed threshold (1.01) lets identical opinions through — proves it is calibratable."""
    from factory.council.mock import MockOpenRouterClient
    from factory.llm_client import OpenRouterMessage, OpenRouterResponse, OpenRouterResponseFormat

    identical_view = '{"view": "Approve. Identical opinion across all vendors.", "self_rank": 5}'

    class _IdenticalOpinionClient(MockOpenRouterClient):
        def invoke(
            self,
            messages: Sequence[OpenRouterMessage],
            *,
            model: str,
            max_tokens: int = 4096,
            response_format: OpenRouterResponseFormat | None = None,
        ) -> OpenRouterResponse:
            prompt = "\n".join(m["content"] for m in messages)
            if "reviewer for a decision council" in prompt or "Chairman" in prompt:
                return super().invoke(
                    messages, model=model, max_tokens=max_tokens, response_format=response_format
                )
            return OpenRouterResponse(
                text=identical_view,
                model_id_actual=model,
                input_tokens=10,
                output_tokens=10,
                cost_usd=0.0,
            )

    monkeypatch.setattr(
        "factory.council.mock.MockOpenRouterClient", lambda: _IdenticalOpinionClient()
    )
    # A threshold above any achievable cosine (1.01) lets even identical opinions
    # through, so the deliberation proceeds past Stage 1 — proving the comparison
    # uses the configured value rather than a hardcoded 0.85.
    relaxed = CouncilThresholds(sycophancy_threshold=1.01)
    council = Council(
        lineup=Council.mock_lineup(),
        session_dir=tmp_path,
        mock_mode=True,
        thresholds=relaxed,
    )
    verdict = council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context={"hypothesis_id": "hyp-relaxed"},
    )
    # It completed instead of hard-failing — the config threshold took effect.
    assert verdict.chairman_decision in {"approve", "reject", "qualified", "no_consensus"}
