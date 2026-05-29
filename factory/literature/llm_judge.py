"""Budget-gated LLM judge for literature gap analysis (spec 007 §3 LLM note).

The Gap Miner's heuristic detection (``analysis.py``) produces candidate findings
from real graph topology and paper text. Where the spec calls for natural-language
judgement — does this pair of papers genuinely contradict, is this method actually
transferable, is this null result worth revisiting — the work is delegated to the
shared :class:`factory.llm_client.DecisionClient` rather than to bespoke prompting
scattered through the module. This is the single seam through which the literature
module talks to an LLM.

Contract:

  - The model is ``google/gemini-3.5-flash`` (the cheap agentic tier, per spec
    §3 / FIX_PLAN §27.2). The literature module never imports the ``openai`` SDK.
  - Every call is gated by an optional USD ceiling. Each response's ``cost_usd``
    is accumulated; once the ceiling would be exceeded the judge raises
    :class:`GapJudgeBudgetExhausted` *before* spending, so an LLM call can never
    silently blow a budget. With no ceiling the judge is unbounded (the caller
    opted out).
  - A ``None`` client means "no judge configured": callers fall back to the
    deterministic heuristic path. The Gap Miner therefore runs fully offline by
    default and only reaches for the LLM when a judge is explicitly supplied.
  - Tests inject ``factory.llm_client.FileClient`` (transcript replay) as the
    ``DecisionClient``; no live OpenRouter call originates here in CI.
"""

from __future__ import annotations

import json
import logging

from factory.literature.errors import LiteratureError
from factory.llm_client import DecisionClient

logger = logging.getLogger("factory.literature.llm_judge")

# The cheap agentic model the literature module is pinned to (spec §3).
GAP_JUDGE_MODEL = "google/gemini-3.5-flash"
_MAX_TOKENS = 512


class GapJudgeBudgetExhausted(LiteratureError):
    """Raised when an LLM judge call would exceed the configured USD ceiling.

    Carries the ceiling and the spend already incurred so the operator can see
    exactly where the budget gate tripped. Raised *before* the offending call, so
    no spend occurs past the ceiling.
    """

    def __init__(self, *, ceiling_usd: float, spent_usd: float) -> None:
        super().__init__(
            f"Gap judge USD ceiling exhausted: spent {spent_usd:.6f} of {ceiling_usd:.6f}"
        )
        self.ceiling_usd = ceiling_usd
        self.spent_usd = spent_usd


class GapJudgeResponseInvalid(LiteratureError):
    """Raised when the judge returns non-JSON or a malformed verdict object."""


class GapJudgment:
    """Parsed verdict from one judge call: a boolean confirmation + a [0,1] score.

    ``confirmed`` is the model's yes/no on the heuristic finding; ``score`` is its
    own confidence in that verdict; ``rationale`` is a one-line justification that
    is woven into the GapCandidate rationale. Immutable by convention (no setters).
    """

    __slots__ = ("confirmed", "score", "rationale")

    def __init__(self, *, confirmed: bool, score: float, rationale: str) -> None:
        self.confirmed = confirmed
        self.score = max(0.0, min(1.0, score))
        self.rationale = rationale


class GapJudge:
    """Budget-gated wrapper over a shared ``DecisionClient`` for gap judgement."""

    def __init__(self, client: DecisionClient, *, cost_ceiling_usd: float | None = None) -> None:
        """Bind a judge to a client and an optional spend ceiling.

        Args:
            client: The shared DecisionClient (OpenRouterClient in production,
                FileClient transcript replay in tests).
            cost_ceiling_usd: Maximum cumulative USD this judge may spend across
                all calls. ``None`` disables the gate (caller opted out).
        """
        self._client = client
        self._cost_ceiling_usd = cost_ceiling_usd
        self._spent_usd = 0.0

    @property
    def spent_usd(self) -> float:
        """Cumulative USD spent across this judge's calls so far."""
        return self._spent_usd

    def judge(self, *, question: str, evidence: str) -> GapJudgment:
        """Ask the model to confirm/deny a heuristic finding, gated by budget.

        Raises :class:`GapJudgeBudgetExhausted` if the ceiling is already reached
        (a non-zero ceiling that has been spent). The call uses JSON mode so the
        response parses deterministically; a malformed reply raises
        :class:`GapJudgeResponseInvalid` rather than degrading into a fake verdict.
        """
        if self._cost_ceiling_usd is not None and self._spent_usd >= self._cost_ceiling_usd:
            raise GapJudgeBudgetExhausted(
                ceiling_usd=self._cost_ceiling_usd, spent_usd=self._spent_usd
            )
        response = self._client.invoke(
            (
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": _user_prompt(question, evidence)},
            ),
            model=GAP_JUDGE_MODEL,
            max_tokens=_MAX_TOKENS,
            response_format={"type": "json_object"},
        )
        self._spent_usd += response.cost_usd
        return _parse_judgment(response.text)


def _user_prompt(question: str, evidence: str) -> str:
    return (
        f"Question: {question}\n\n"
        f"Evidence from the literature graph:\n{evidence}\n\n"
        'Reply with a JSON object {"confirmed": bool, "confidence": number in [0,1], '
        '"rationale": short string}.'
    )


_SYSTEM_PROMPT = (
    "You are a literature-gap adjudicator for a computational-physics research "
    "factory. You judge whether a proposed gap between papers is genuine. You "
    "never propose simulator parameter values; you only assess HOW the literature "
    "relates. Answer strictly as the requested JSON object."
)


def _parse_judgment(text: str) -> GapJudgment:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise GapJudgeResponseInvalid(f"Gap judge returned non-JSON: {text!r}") from exc
    if not isinstance(payload, dict):
        raise GapJudgeResponseInvalid(f"Gap judge returned non-object JSON: {text!r}")
    confirmed = payload.get("confirmed")
    confidence = payload.get("confidence")
    rationale = payload.get("rationale")
    if (
        not isinstance(confirmed, bool)
        or not isinstance(confidence, (int, float))
        or isinstance(confidence, bool)
        or not isinstance(rationale, str)
    ):
        raise GapJudgeResponseInvalid(f"Gap judge verdict has invalid fields: {text!r}")
    return GapJudgment(confirmed=confirmed, score=float(confidence), rationale=rationale)


__all__ = [
    "GAP_JUDGE_MODEL",
    "GapJudge",
    "GapJudgeBudgetExhausted",
    "GapJudgeResponseInvalid",
    "GapJudgment",
]
