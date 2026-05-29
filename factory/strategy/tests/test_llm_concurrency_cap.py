# test_llm_concurrency_cap.py — P1-C: llm_max_concurrency Semaphore bounds the 2n dispatch
#
# Verifies binary/graded surprise never exceed max_concurrency in-flight GuideLLM calls,
# and that None (the default) leaves dispatch unbounded.

from __future__ import annotations

import asyncio

import pytest

from factory.strategy.beliefs import (
    FeasibilityBucket,
    binary_bayesian_surprise,
    graded_bayesian_surprise,
)


class _ConcurrencyProbeGuideLLM:
    """GuideLLM that records peak concurrent in-flight calls via a yielding await."""

    def __init__(self) -> None:
        self.in_flight = 0
        self.peak = 0

    async def _enter(self) -> None:
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        # Yield control so other scheduled calls accumulate before this one releases.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.in_flight -= 1

    async def boolean(self, prompt: str) -> bool:
        del prompt
        await self._enter()
        return True

    async def feasibility_bucket(self, prompt: str) -> FeasibilityBucket:
        del prompt
        await self._enter()
        return "lt_10"


@pytest.mark.anyio
async def test_binary_surprise_respects_concurrency_cap() -> None:
    """At most max_concurrency boolean calls are ever in flight at once."""
    probe = _ConcurrencyProbeGuideLLM()
    await binary_bayesian_surprise("s", "e", probe, n=10, max_concurrency=3)
    assert probe.peak <= 3


@pytest.mark.anyio
async def test_graded_surprise_respects_concurrency_cap() -> None:
    """At most max_concurrency bucket calls are ever in flight at once."""
    probe = _ConcurrencyProbeGuideLLM()
    await graded_bayesian_surprise("s", "e", probe, n=10, max_concurrency=2)
    assert probe.peak <= 2


@pytest.mark.anyio
async def test_unbounded_default_exceeds_small_cap() -> None:
    """With max_concurrency=None the 2n=20 calls fan out beyond any small cap."""
    probe = _ConcurrencyProbeGuideLLM()
    await binary_bayesian_surprise("s", "e", probe, n=10, max_concurrency=None)
    # Each gather dispatches n=10 concurrently; unbounded peak is well above 3.
    assert probe.peak > 3
