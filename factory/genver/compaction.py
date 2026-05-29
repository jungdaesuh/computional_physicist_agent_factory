"""Context token tracking and LLM-driven auto-compaction (spec 008 §5.3).

When the estimated token total crosses ``AUTO_COMPACT_TOKEN_LIMIT = 200_000``,
the loop summarizes older turn-blocks into one synthetic ``system`` message via a
SAME-MODEL LLM summarizer call (the injected ``summarize_fn``, which goes through
the shared OpenRouter client, spec 018). The most recent ``preserve_turns`` blocks
are kept verbatim. This replaces the previous deterministic string-concat, which
silently lost the agent's quantitative history on long cycles.

Failure handling (spec 008 §5.2.3 / §5.3): a ``TransientAPIError`` re-raises (the
client owns backoff). Any other exception, or a summarizer that did not reduce the
message count, increments ``consecutive_compaction_failures``; TWO in a row is a
terminal ``compaction_failed`` (the caller maps it). ``estimate_tokens`` is the
spec's ``int(sum(len(content)) * 0.25)`` (chars/4).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from factory.llm_client import TransientAPIError

AUTO_COMPACT_TOKEN_LIMIT = 200_000
TOKENS_PER_CHAR_FALLBACK = 0.25
DEFAULT_PRESERVE_TURNS = 5

# A turn-block is one assistant message plus its observation user message, so the
# tail of N turns is the last 2*N messages after the leading system prompt.
_MESSAGES_PER_TURN = 2

_SUMMARY_PROMPT = (
    "You are compacting a long agent transcript to fit a token budget. "
    "Summarize the messages below into a single dense paragraph that PRESERVES "
    "every quantitative result, candidate boundary, observable value, residual, "
    "and decision the agent has made so far. Do not invent facts. Output only the "
    "summary.\n\n"
)


@dataclass(frozen=True)
class ContextMessage:
    """One message retained in the generator-verifier context."""

    role: str
    content: str


@dataclass(frozen=True)
class ContextBudget:
    """Estimated context usage against the auto-compaction limit."""

    estimated_tokens: int
    token_limit: int

    @property
    def over_limit(self) -> bool:
        """Return whether compaction should run before the next model call."""
        return self.estimated_tokens > self.token_limit


@dataclass(frozen=True)
class CompactedContext:
    """Compacted context plus the summary text the summarizer produced."""

    messages: tuple[ContextMessage, ...]
    summary: str
    budget: ContextBudget


SummarizeFn = Callable[[Sequence[ContextMessage]], str]


def estimate_context_tokens(messages: Sequence[ContextMessage]) -> int:
    """Spec token estimate: ``int(sum(len(content)) * 0.25)`` (chars / 4)."""
    return int(sum(len(message.content) for message in messages) * TOKENS_PER_CHAR_FALLBACK)


def context_budget(
    messages: Sequence[ContextMessage],
    *,
    token_limit: int = AUTO_COMPACT_TOKEN_LIMIT,
) -> ContextBudget:
    """Return estimated context usage for the provided messages."""
    return ContextBudget(
        estimated_tokens=estimate_context_tokens(messages),
        token_limit=token_limit,
    )


def should_auto_compact(
    messages: Sequence[ContextMessage],
    *,
    token_limit: int = AUTO_COMPACT_TOKEN_LIMIT,
) -> bool:
    """Return whether AUTO_COMPACT_TOKEN_LIMIT has been exceeded."""
    return context_budget(messages, token_limit=token_limit).over_limit


def compact_messages(
    messages: Sequence[ContextMessage],
    summarize_fn: SummarizeFn,
    *,
    preserve_turns: int = DEFAULT_PRESERVE_TURNS,
    token_limit: int = AUTO_COMPACT_TOKEN_LIMIT,
) -> CompactedContext:
    """Summarize older turn-blocks via an LLM call, preserving the recent tail.

    The leading ``system`` message (the agent's instructions) is always kept. The
    last ``preserve_turns`` turn-blocks (2 messages each) are kept verbatim. The
    middle is replaced by ONE synthetic ``system`` summary produced by
    ``summarize_fn``.

    Raises ``TransientAPIError`` straight through (the client owns retry). On a
    summarizer that returns empty/whitespace this raises ``CompactionFailed`` is
    NOT done here — the caller tracks consecutive failures by comparing the
    returned message count; an unchanged count signals the failure.
    """
    budget = context_budget(messages, token_limit=token_limit)
    if not budget.over_limit:
        return CompactedContext(tuple(messages), "", budget)

    leading_system: list[ContextMessage] = []
    body = list(messages)
    if body and body[0].role == "system":
        leading_system = [body[0]]
        body = body[1:]

    tail_count = preserve_turns * _MESSAGES_PER_TURN
    tail = body[-tail_count:] if tail_count > 0 else []
    head = body[: len(body) - len(tail)]
    if not head:
        # Nothing summarizable beyond the preserved tail — return unchanged so the
        # caller's count comparison flags it as a no-progress compaction.
        return CompactedContext(tuple(messages), "", budget)

    summary = summarize_fn(head)
    summary_message = ContextMessage(
        role="system", content=f"Compacted prior context (summary):\n{summary}"
    )
    compacted = (*leading_system, summary_message, *tail)
    return CompactedContext(
        tuple(compacted), summary, context_budget(compacted, token_limit=token_limit)
    )


def build_summarize_fn(
    invoke: Callable[[Sequence[dict[str, str]]], str],
) -> SummarizeFn:
    """Wrap a raw LLM ``invoke`` into the SummarizeFn the loop passes to compaction.

    ``invoke`` takes a wire message list and returns the assistant text. A
    ``TransientAPIError`` propagates (backoff is the client's job). The summarizer
    uses the same model/client as the agent — there is no second model.
    """

    def summarize(head: Sequence[ContextMessage]) -> str:
        rendered = "\n".join(f"{m.role}: {m.content}" for m in head)
        wire: list[dict[str, str]] = [
            {"role": "system", "content": _SUMMARY_PROMPT + rendered},
            {"role": "user", "content": "Produce the summary now."},
        ]
        try:
            return invoke(wire).strip()
        except TransientAPIError:
            raise

    return summarize


__all__ = [
    "AUTO_COMPACT_TOKEN_LIMIT",
    "CompactedContext",
    "ContextBudget",
    "ContextMessage",
    "DEFAULT_PRESERVE_TURNS",
    "SummarizeFn",
    "TOKENS_PER_CHAR_FALLBACK",
    "build_summarize_fn",
    "compact_messages",
    "context_budget",
    "estimate_context_tokens",
    "should_auto_compact",
]
