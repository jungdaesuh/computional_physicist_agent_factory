# feature_vector.py — Canonical surrogate feature-vector contract (dimension SSOT)
#
# THE single source of truth for the surrogate feature schema. Three modules must
# agree on the SAME ordered fields and dimension or the G3 surrogate is incoherent:
#   - factory.ledger     builds TRAINING rows  (EvidenceLedgerEntry -> features)
#   - factory.surrogate  fits/queries the MODEL (training + inference vectors)
#   - factory.state_machine builds the INFERENCE vector at the G3 gate (ExperimentSpec -> features)
#
# Before this module these three disagreed (ledger emitted a fabricated 3-tuple
# (0.5, 0.2, 0.1); the state machine built a 4-tuple), so the surrogate crashed
# with a dimension ValueError the moment real ledger history arrived. This module
# fixes the dimension to ONE value (FEATURE_SCHEMA.dimension) and names every slot,
# so a vector of the wrong arity is rejected loudly at the boundary, not silently
# fit. Changing the schema (adding/removing/reordering a field) bumps `version`,
# which invalidates every persisted surrogate (a v1 model cannot score a v2 vector).

from __future__ import annotations

import logging

from pydantic import BaseModel, ConfigDict

logger = logging.getLogger("factory.artifacts.feature_vector")


class FeatureSchema(BaseModel):
    """The canonical, versioned surrogate feature schema (ordered field names + arity).

    Immutable SSOT shared by ledger, surrogate, and state-machine G3 so all three
    build identically-shaped vectors. `dimension` == len(`fields`) is enforced.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int
    fields: tuple[str, ...]

    @property
    def dimension(self) -> int:
        """The fixed feature-vector arity every consumer must produce/consume."""
        return len(self.fields)

    def validate_vector(self, vector: tuple[float, ...]) -> tuple[float, ...]:
        """Return `vector` unchanged iff its arity matches; else raise loudly.

        The single boundary check that turns a silent dimension mismatch (the
        prior production crash) into an explicit, attributable failure.
        """
        if len(vector) != self.dimension:
            raise FeatureSchemaDimensionError(
                f"feature vector arity {len(vector)} != schema v{self.version} "
                f"dimension {self.dimension} (fields={self.fields})"
            )
        return vector


class FeatureSchemaDimensionError(ValueError):
    """Raised when a feature vector's arity does not match FEATURE_SCHEMA.dimension."""


# Canonical Phase-A surrogate feature set (dimension = 4). Ordered; index-stable.
#
# Resolves the historical 3-vs-4 divergence by adopting the four semantically
# meaningful fields the G3 gate already extracts from the candidate ExperimentSpec
# (the ledger's old 3-tuple was a fabricated constant with no signal). Each slot:
#   0 metric_value        : candidate's primary observable / objective value.
#   1 solver_residual_norm : final solver residual (numerical-convergence signal).
#   2 scale               : problem-scale knob from the control baseline_config.
#   3 seed_count          : number of seeds in the experiment's seed_set.
#
# Downstream waves (ledger spec-012, surrogate spec-010, state_machine spec-003)
# import FEATURE_SCHEMA and build their training/inference vectors in THIS order.
FEATURE_SCHEMA: FeatureSchema = FeatureSchema(
    version=1,
    fields=("metric_value", "solver_residual_norm", "scale", "seed_count"),
)
