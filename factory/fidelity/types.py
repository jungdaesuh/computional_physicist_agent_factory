"""Module-local fidelity dispatch types and injection seams.

This module owns two bodies of knowledge:

1. The *kind* vocabulary (``FidelityTierKind`` / ``FidelityKind``) mirroring the
   Artifact-owned ``FidelityTier.kind`` literal so dispatch code can ``match`` on
   names instead of bare strings (the truth stays on ``factory.artifacts``).
2. The result + seam contract the spec-017 dispatching scheduler produces and
   depends on: ``TierResult`` (one entry per ladder transition, enriched with
   cost / wall-clock / promoted / escalated / kill_reason), and the two injected
   callable seams (``SurrogateProbe``, ``AdapterRunFn``, ``SecondSimulatorResolver``)
   that let the state machine (W4) drive the scheduler with the real
   ``adapter.run`` + surrogate probe while tests inject deterministic fakes.

The seams are typed ``Protocol`` / ``Callable`` aliases — never ``Any`` — so the
scheduler is decoupled from the concrete adapter/surrogate implementations while
staying fully type-checked under ``mypy --strict``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Literal, Protocol

from factory.adapter import RunArtifacts
from factory.artifacts import ArtifactHash, ExperimentSpec, FidelityTier, SurrogateProbeResult

FidelityTierKind = Literal["dry_run", "surrogate", "mid_fidelity", "oracle", "cross_simulator"]

# Directionality of the pre-registered success metric, resolved once at scheduler
# construction and never re-inferred per tier (spec 017 §5.2).
SuccessMetricKind = Literal["lower_is_better", "higher_is_better"]


class FidelityKind(StrEnum):
    """Enum mirror of the Artifact-owned FidelityTier.kind literal."""

    DRY_RUN = "dry_run"
    SURROGATE = "surrogate"
    MID_FIDELITY = "mid_fidelity"
    ORACLE = "oracle"
    CROSS_SIMULATOR = "cross_simulator"


@dataclass(frozen=True)
class TierResult:
    """The outcome of one dispatched fidelity tier (spec 017 §3).

    Frozen and fully typed; one instance per ``run_next_tier(...)`` call. Carries
    the real measured ``cost_usd`` / ``wall_clock_seconds`` from the substrate
    (never hard-coded), the promote/kill decision, the ``escalated`` flag set when
    a SURROGATE tier self-flags its prediction as untrustworthy, and the human
    ``kill_reason`` populated iff ``promoted`` is False. ``underlying_artifact_hash``
    is the ``SurrogateProbeResult.provenance_hash`` for the surrogate tier or the
    ``RunArtifacts.parent_experiment_hash`` for adapter-backed tiers.
    """

    tier: FidelityTier
    tier_index: int
    metric_value: float
    cost_usd: float
    wall_clock_seconds: float
    promoted: bool
    kill_reason: str | None
    escalated: bool
    underlying_artifact_hash: ArtifactHash | None


class SurrogateProbe(Protocol):
    """Injected surrogate seam for the SURROGATE tier (spec 017 §5.3).

    Mirrors the spec-010 ``surrogate.predict(...)`` call shape. Production binds a
    closure over ``factory.surrogate.run_surrogate_probe`` (with the ledger-sourced
    training rows); tests inject ``MockSurrogate``. A raised ``FactoryError`` signals
    the probe could not produce a prediction and is mapped to
    ``SurrogatePredictionUnavailable`` by the scheduler (never silently skipped).
    """

    def predict(
        self,
        *,
        observable: str,
        candidate: ExperimentSpec,
        baseline_value: float,
    ) -> SurrogateProbeResult:
        """Return the cheap surrogate probe for ``candidate`` on ``observable``."""
        ...


# The adapter seam: same signature as ``Adapter.run`` (spec 006 §3). Production
# passes ``factory.adapter.load(experiment.simulator_id).run``; tests inject
# ``mock_adapter_run``. ``tier_name`` selects the within-run discretization tier
# (the Discretizer's job — spec 006 §3), keeping the scheduler orthogonal to grid
# choices: a dry_run tier passes ``tier_name="dry_run"`` (coarse grid) and the
# oracle tier passes ``tier_name="oracle"`` (fine grid) to the SAME callable.
AdapterRunFn = Callable[[ExperimentSpec, Path, str], RunArtifacts]

# The cross-simulator seam (spec 017 §5.3 ``_pick_second_simulator``): resolves the
# sibling simulator id for a CROSS_SIMULATOR tier from the catalog equivalence map.
# Injected (not a hard catalog import) so the Phase-A scheduler stays decoupled from
# the catalog; absent injection a CROSS_SIMULATOR tier raises TierOutOfOrder.
SecondSimulatorResolver = Callable[[ExperimentSpec], str]


__all__ = [
    "AdapterRunFn",
    "FidelityKind",
    "FidelityTierKind",
    "SecondSimulatorResolver",
    "SuccessMetricKind",
    "SurrogateProbe",
    "TierResult",
]
