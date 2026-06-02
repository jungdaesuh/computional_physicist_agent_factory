# strategy_config.py — Strategy Archive Configuration
#
# This file defines the StrategyArchiveConfig class, which manages all hyperparameters
# for selection scoring, exploration weighting, EMA smoothing, and surprise elicitation.
#
# It validates invariants at construction, including reward_alpha + surprise_beta == 1.0.

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Literal

from factory.strategy.errors import SurpriseInvariantViolation

logger = logging.getLogger("factory.strategy.strategy_config")


@dataclass(frozen=True)
class StrategyArchiveConfig:
    """Frozen StrategyArchive hyperparameters; invariants enforced in __post_init__.

    Defaults are the Phase-A canonical values (spec 016 §3 / FIX_PLAN §26.2):
    `surprise_mode="binary"` (cheaper Beta-Bernoulli path, 2n=10 calls),
    `parallel_lineages_k=1` (single lineage), `cross_run_transfer_k=0` (transfer off),
    `enforce_behavior_descriptors=False` (descriptors backfill lazily on first eval, so
    a healthy Phase-A archive selects without raising). Phase B flips surprise_mode to
    "graded", raises parallel_lineages_k, and enables cross_run_transfer_k.

    The load-bearing invariant `reward_alpha + surprise_beta == 1.0` keeps the §5.4
    composite UCT score a convex combination over the [0, 1]-normalized reward and
    surprise terms; it is rejected at construction rather than silently renormalized.
    """

    enabled: bool = True
    surprise_mode: Literal["binary", "graded"] = "binary"
    surprise_n_samples: int = 5
    reward_alpha: float = 0.7
    surprise_beta: float = 0.3
    feasibility_gamma: float = 1.0
    uct_exploration_constant: float = 1.414  # sqrt(2), classical UCT
    behavior_novelty_weight: float = 0.25
    map_elites_cell_bonus: float = 1.0
    parallel_lineages_k: int = 1
    ema_alpha: float = 0.5
    cross_run_transfer_k: int = 0  # Phase A: 0 (off); Phase B: 8
    archive_index_top_k: int = 15
    archive_productivity_top_k: int = 5
    llm_max_concurrency: int = 6  # caps per-process GuideLLM dispatch
    enforce_behavior_descriptors: bool = False

    def __post_init__(self) -> None:
        """Validate configuration invariants."""
        # Check reward_alpha + surprise_beta == 1.0 convex combination
        total = self.reward_alpha + self.surprise_beta
        if not math.isclose(total, 1.0, abs_tol=1e-9):
            raise SurpriseInvariantViolation(
                f"Surprise invariant violated: reward_alpha ({self.reward_alpha}) + "
                f"surprise_beta ({self.surprise_beta}) = {total} (must sum to 1.0)"
            )

        # Non-negative weights checks
        if self.reward_alpha < 0.0 or self.surprise_beta < 0.0:
            raise SurpriseInvariantViolation(
                "Weights reward_alpha and surprise_beta must be non-negative."
            )

        if self.feasibility_gamma < 0.0:
            raise SurpriseInvariantViolation("feasibility_gamma must be non-negative.")

        if self.uct_exploration_constant < 0.0:
            raise SurpriseInvariantViolation("uct_exploration_constant must be non-negative.")

        if self.behavior_novelty_weight < 0.0:
            raise SurpriseInvariantViolation("behavior_novelty_weight must be non-negative.")

        if self.map_elites_cell_bonus < 0.0:
            raise SurpriseInvariantViolation("map_elites_cell_bonus must be non-negative.")

        if not (0.0 < self.ema_alpha <= 1.0):
            raise SurpriseInvariantViolation("ema_alpha must be in the range (0.0, 1.0].")

        if self.surprise_n_samples <= 0:
            raise SurpriseInvariantViolation("surprise_n_samples must be strictly positive.")

        if self.parallel_lineages_k <= 0:
            raise SurpriseInvariantViolation("parallel_lineages_k must be strictly positive.")

        if self.cross_run_transfer_k < 0:
            raise SurpriseInvariantViolation("cross_run_transfer_k must be non-negative.")

        if self.archive_index_top_k <= 0:
            raise SurpriseInvariantViolation("archive_index_top_k must be strictly positive.")

        if self.archive_productivity_top_k <= 0:
            raise SurpriseInvariantViolation(
                "archive_productivity_top_k must be strictly positive."
            )

        if self.llm_max_concurrency <= 0:
            raise SurpriseInvariantViolation("llm_max_concurrency must be strictly positive.")

    @classmethod
    def phase_b(cls) -> StrategyArchiveConfig:
        """Canonical Phase-B archive config (spec 016 §3 / FIX_PLAN §26.2).

        Phase B promotes the three fields the spec calls out off their Phase-A defaults:
        ``surprise_mode="graded"`` (Dirichlet-KL belief shifts, finer than binary),
        ``cross_run_transfer_k=8`` (seed a new run with a sibling run's top-8 priors), and
        ``parallel_lineages_k=4`` (> 1 activates MAP-Elites cell-first lineage selection). The
        lineage count is operator-tunable (spec 016 §open leaves it a config flip); 4 is a sane
        default — tune with ``dataclasses.replace``. Every other field keeps its Phase-A
        canonical value, and ``cls(...)`` re-runs ``__post_init__`` so the convex-combination +
        range invariants are enforced for the preset exactly as for a hand-built config.
        """
        return cls(
            surprise_mode="graded",
            parallel_lineages_k=4,
            cross_run_transfer_k=8,
        )
