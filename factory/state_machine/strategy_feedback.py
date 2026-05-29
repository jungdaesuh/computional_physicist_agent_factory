# strategy_feedback.py — Per-cycle Strategy Archive feedback (spec 016 wiring).
#
# The concrete `CycleStrategyFeedback` the operator injects into the StateMachine to
# wire the spec-016 what-to-try-next + surprise/reward attribution substrate. It is
# the ONE place the orchestrator's per-cycle strategy seam is mapped onto the real
# `factory.strategy.StrategyArchive` public surface:
#
#   on_cycle_start  -> archive.select_lineages(k)   (consult what-to-try-next)
#                   -> archive.add_strategy(...)      (register the cycle's node)
#   on_cycle_terminal -> collect_cycle_strategy_evidence(cycle, candidates)
#                     -> archive.attribute_surprise(..., ledger_sink=ledger, entry_hash=<entry>)
#                     -> archive.attribute_reward(...)
#                     -> archive.backfill_behavior_descriptor(sha)
#
# Kept OUT of api.py so the orchestrator never imports `factory.strategy`; the
# operator (W2-E) constructs the StrategyArchive (over the ledger's SQLite connection
# + a GuideLLM) and injects this. `attribute_surprise` is async (it fires the
# GuideLLM Bayesian-surprise probes); it is driven here via `asyncio.run` because the
# StateMachine loop is synchronous (one cycle, one thread).

from __future__ import annotations

import asyncio
import logging

from factory.artifacts import (
    CycleId,
    EvidenceLedgerEntry,
    EvidenceResult,
    GapCandidate,
    HypothesisId,
    ValidationResult,
)
from factory.artifacts.strategies import StrategyKind
from factory.ledger import Ledger
from factory.strategy import (
    CandidateCycleMetrics,
    LedgerSurpriseSink,
    StrategyArchive,
    collect_cycle_strategy_evidence,
)

logger = logging.getLogger("factory.state_machine.strategy_feedback")


class CycleStrategyFeedback:
    """Drives the StrategyArchive across one cycle (the spec-016 feedback seam).

    Holds the per-program ``StrategyArchive`` and the cycle's ``Ledger`` (the
    ``surprise_bits`` sink). Registered once per cycle by the operator; the
    StateMachine calls ``on_cycle_start`` before G0 and ``on_cycle_terminal`` after the
    terminal EvidenceLedgerEntry is persisted.
    """

    def __init__(self, archive: StrategyArchive, ledger: Ledger, *, lineages_k: int = 1) -> None:
        """Wire the feedback driver.

        Args:
            archive: the spec-016 StrategyArchive (over the ledger SQLite conn + a
                GuideLLM); ``select_lineages`` / ``add_strategy`` / ``attribute_*`` /
                ``backfill_behavior_descriptor`` are called on it.
            ledger: the cycle's Evidence Ledger — the ``LedgerSurpriseSink`` that
                ``attribute_surprise`` writes ``surprise_bits`` to on the terminal entry.
            lineages_k: K for ``select_lineages`` (spec §3 ``parallel_lineages_k``,
                Phase-A default 1).
        """
        self._archive = archive
        self._ledger = ledger
        self._lineages_k = lineages_k

    def on_cycle_start(self, hypothesis_id: HypothesisId, gap: GapCandidate) -> str | None:
        """Consult what-to-try-next and register the cycle's strategy node; return its SHA.

        ``select_lineages(k)`` reads the archive for the most-promising parents to
        extend (UCT + MAP-Elites diversification, spec §5.4); the chosen lineage
        context is recorded in the cycle's strategy summary. The cycle's strategy is a
        NOVEL node (no parents — the state machine, not genver, authors it for this
        repo's harness-builder genver), content-addressed on its summary so a repeated
        hypothesis dedups. The SHA tags the cycle's evidence at the terminal.
        """
        lineages = self._archive.select_lineages(self._lineages_k)
        summary_md = _cycle_strategy_summary(gap, hypothesis_id, lineages)
        sha = self._archive.add_strategy(summary_md, parents=(), kind=StrategyKind.NOVEL)
        logger.info("on_cycle_start(hypothesis_id=%s) -> strategy %s", hypothesis_id, sha)
        return sha

    def on_cycle_terminal(
        self,
        *,
        strategy_sha: str,
        entry: EvidenceLedgerEntry,
        validation: ValidationResult | None,
    ) -> None:
        """Aggregate the cycle's evidence and attribute surprise + reward to the strategy.

        Builds one ``CandidateCycleMetrics`` from the terminal entry (the cycle's
        feasibility + objective signal), aggregates it via
        ``collect_cycle_strategy_evidence`` into the per-strategy
        ``StrategyCycleEvidence``, then: (1) ``attribute_surprise`` writes the cycle's
        surprise in bits onto ``entry`` via the ledger sink (the headline spec-016
        output reaching ``EvidenceLedgerEntry.surprise_bits``); (2) ``attribute_reward``
        folds the performance reward into the strategy's EMAs; (3)
        ``backfill_behavior_descriptor`` lazily derives the MAP-Elites descriptor.
        """
        del validation  # the entry already carries the cycle's outcome + uncertainty
        cycle_id = CycleId(str(entry.hypothesis_id))
        metrics = _candidate_metrics(strategy_sha, entry)
        evidence_by_strategy = collect_cycle_strategy_evidence(cycle_id, (metrics,))
        for evidence in evidence_by_strategy:
            sink: LedgerSurpriseSink = self._ledger
            asyncio.run(
                self._archive.attribute_surprise(
                    evidence.strategy_sha,
                    evidence,
                    ledger_sink=sink,
                    entry_hash=entry.provenance_hash,
                )
            )
            self._archive.attribute_reward(evidence.strategy_sha, evidence)
            self._archive.backfill_behavior_descriptor(evidence.strategy_sha)
        logger.info(
            "on_cycle_terminal(strategy_sha=%s, entry=%s) done",
            strategy_sha,
            entry.provenance_hash[:12],
        )


def _cycle_strategy_summary(
    gap: GapCandidate, hypothesis_id: HypothesisId, lineages: list[str]
) -> str:
    """The strategy node's summary_md for one cycle (content-addressed; SSOT of the node).

    Records the hypothesis the cycle pursued and the lineage context
    ``select_lineages`` returned, so the archive's content hash dedups a repeated
    hypothesis and the descriptor backfill has real text to extract from.
    """
    lineage_line = ", ".join(lineages) if lineages else "novel"
    return (
        f"Cycle strategy for hypothesis {hypothesis_id}\n"
        f"Gap: {gap.gap_type.value} — {gap.rationale}\n"
        f"Seed query: {gap.seed_query}\n"
        f"Lineage context: {lineage_line}\n"
    )


def _candidate_metrics(strategy_sha: str, entry: EvidenceLedgerEntry) -> CandidateCycleMetrics:
    """One CandidateCycleMetrics from the terminal entry (the cycle's feasibility signal).

    A ``passed`` cycle is a feasible candidate whose objective is the terminal's
    measured point estimate; a ``falsified``/``inconclusive`` cycle is infeasible. The
    feasibility distance mirrors the uncertainty's point estimate so a productive
    lineage's reward EMA tracks the cycle's real outcome.
    """
    feasible = entry.result is EvidenceResult.PASSED
    objective = entry.uncertainty.point_estimate if feasible else None
    return CandidateCycleMetrics(
        strategy_sha=strategy_sha,
        objective=objective,
        feasibility_distance=0.0 if feasible else 1.0,
        is_feasible=feasible,
        constraint_overshoots={},
    )


__all__ = ["CycleStrategyFeedback"]
