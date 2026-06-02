# test_strategy_config.py — StrategyArchiveConfig invariants + Phase-B preset (spec 016 §3).
#
# The bare config is the Phase-A canonical posture; phase_b() is the SSOT for the Phase-B
# promotion (graded surprise + cross-run transfer + multi-lineage). Both paths run
# __post_init__, so these also guard the load-bearing reward_alpha + surprise_beta == 1.0
# invariant for the preset.

from __future__ import annotations

from factory.strategy.strategy_config import StrategyArchiveConfig


def test_phase_a_defaults_are_canonical() -> None:
    """The bare config is the Phase-A posture: binary surprise, single lineage, transfer off."""
    cfg = StrategyArchiveConfig()
    assert cfg.surprise_mode == "binary"
    assert cfg.parallel_lineages_k == 1
    assert cfg.cross_run_transfer_k == 0


def test_phase_b_preset_invariants() -> None:
    """phase_b() promotes the three Phase-B fields and still satisfies the config invariants."""
    cfg = StrategyArchiveConfig.phase_b()
    assert cfg.surprise_mode == "graded"
    assert cfg.cross_run_transfer_k == 8
    assert cfg.parallel_lineages_k > 1
    # The load-bearing convex-combination invariant survives the preset (would raise in
    # __post_init__ otherwise).
    assert cfg.reward_alpha + cfg.surprise_beta == 1.0
