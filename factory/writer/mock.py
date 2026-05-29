"""Deterministic mock drafting client for tests and offline replay (spec 011 §3).

``MockLLMClient`` implements the ``DecisionClient`` protocol with NO network and NO
``openai`` dependency. It inspects the prompt to decide which section is being
drafted and returns grounded prose that cites ONLY the keys the prompt's allowlist
declares — so a report drafted with the mock passes the citation-fabrication audit
by construction (the realistic path). A test-only toggle injects one fabricated
``\\cite`` into the first Related Work draft so the audit + re-draft loop (§5.6)
can be exercised; on the re-draft the mock honors the strip directive and emits
clean prose.

Cost/tokens are realistic for ``google/gemini-3.5-flash`` priced from the strict
pricing table, so a mock report's ``total_cost_usd`` is a real (small) number and
the budget seam is exercised.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence

from factory.llm_client import (
    OpenRouterMessage,
    OpenRouterResponse,
    OpenRouterResponseFormat,
)
from factory.llm_client.pricing import load_pricing_document, require_model_pricing

logger = logging.getLogger("factory.writer.mock")

# A made-up key that is in NO Paper Store and NO Ledger — used only to drive the
# fabrication-audit test path.
FABRICATED_KEY = "fabricated_ghost_2099"

_ALLOWED_RE = re.compile(r"you may cite ONLY these citation keys[^\n]*\n\s*(.+)", re.IGNORECASE)
_HEADING_TOKENS: tuple[tuple[str, str], ...] = (
    ("NEGATIVE-RESULT DISCUSSION", "negative_result_discussion"),
    ("PROVENANCE APPENDIX", "provenance_appendix"),
    ("RELATED WORK", "related_work"),
    ("the ABSTRACT", "abstract"),
    ("the INTRODUCTION", "introduction"),
    ("the METHOD", "method"),
    ("the EXPERIMENT", "experiment"),
    ("the RESULTS", "results"),
    ("the LIMITATIONS", "limitations"),
    ("the CONCLUSION", "conclusion"),
)


def _detect_section(prompt: str) -> str:
    for token, name in _HEADING_TOKENS:
        if token in prompt:
            return name
    return "abstract"


def _allowed_keys(prompt: str) -> tuple[str, ...]:
    """Parse the citation-key allowlist the shared header injected into the prompt."""
    match = _ALLOWED_RE.search(prompt)
    if match is None:
        return ()
    line = match.group(1).strip()
    if line.startswith("(none"):
        return ()
    return tuple(k.strip() for k in line.split(",") if k.strip() and not k.startswith("("))


class MockLLMClient:
    """Deterministic, network-free drafting client (DecisionClient protocol).

    Args:
        inject_fabricated_citation: when True, the first Related Work draft cites a
            ghost key absent from every legal source, so the citation audit's
            fabrication + single-re-draft path is exercised. The re-draft (which
            carries the strip directive) emits clean prose.
    """

    def __init__(self, *, inject_fabricated_citation: bool = False) -> None:
        self._inject = inject_fabricated_citation
        self._related_work_calls = 0
        self._pricing = load_pricing_document().models

    def invoke(
        self,
        messages: Sequence[OpenRouterMessage],
        *,
        model: str,
        max_tokens: int = 4096,
        response_format: OpenRouterResponseFormat | None = None,
    ) -> OpenRouterResponse:
        del max_tokens, response_format
        prompt = "\n".join(message["content"] for message in messages)
        section = _detect_section(prompt)
        allowed = _allowed_keys(prompt)
        is_redraft = "ADDITIONAL CONSTRAINT (re-draft)" in prompt
        text = self._body(section, allowed, is_redraft=is_redraft)
        return self._respond(model, prompt, text)

    def _body(self, section: str, allowed: tuple[str, ...], *, is_redraft: bool) -> str:
        cite = " ".join(f"\\cite{{{key}}}" for key in allowed)
        if section == "related_work":
            self._related_work_calls += 1
            if self._inject and self._related_work_calls == 1 and not is_redraft:
                # First pass fabricates a citation to a paper in no legal source.
                return (
                    "Prior local work informs this direction "
                    f"\\cite{{{FABRICATED_KEY}}}. {cite}".strip()
                )
            if not allowed:
                return "No local prior work was found for this direction."
            return f"Retrieved local studies bear on this hypothesis {cite}.".strip()
        if section == "negative_result_discussion":
            # Non-hedging by construction (the prompt forbids softening). The
            # required "We did not find" sentence is present verbatim.
            return (
                "The pre-registered hypothesis was tested directly. The registered "
                "kill criterion was hit. We did not find the expected improvement in the "
                "pre-registered metric; the observed residual effect size fell within its "
                "confidence interval of the null. The finding should be revisited only if a "
                "registered re-litigation trigger fires."
            )
        if section == "introduction":
            return f"This report concerns the stated hypothesis. {cite}".strip()
        if section == "abstract":
            return (
                "We test a pre-registered, falsifiable hypothesis with a controlled "
                "simulator experiment and report the adjudicated outcome on the "
                "pre-registered metric."
            )
        if section == "provenance_appendix":
            return "Reproducible lineage and embedded C3/C4 verdict hashes are recorded above."
        # method / experiment / results / limitations / conclusion: factual stub prose.
        return f"This {section.replace('_', ' ')} section reports the experiment faithfully."

    def _respond(self, model: str, prompt: str, text: str) -> OpenRouterResponse:
        # Deterministic token estimate from prompt+output length so cost is stable.
        input_tokens = max(1, len(prompt.split()))
        output_tokens = max(1, len(text.split()))
        pricing = require_model_pricing(model, self._pricing)
        cost = (
            input_tokens * pricing.input_per_1m_tokens_usd / 1_000_000.0
            + output_tokens * pricing.output_per_1m_tokens_usd / 1_000_000.0
        )
        return OpenRouterResponse(
            text=text,
            model_id_actual=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
        )
