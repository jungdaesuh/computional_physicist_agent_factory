# mock.py — Deterministic mock surface for offline dev/tests (spec 010 §DEPENDENCIES).
#
# `SurrogateRegistry.mock_registry()` is the canonical mock entry point (it lives on
# the registry). This module adds `MockSurrogateModel`: a configurable in-memory
# stand-in with a fixed prediction + uncertainty + OOD verdict, for downstream tests
# (e.g. spec 016) that need a predict surface without training a real backend.

from __future__ import annotations

import logging
from dataclasses import dataclass

from factory.surrogate.training import SurrogatePrediction

logger = logging.getLogger("factory.surrogate.mock")


@dataclass(frozen=True)
class MockSurrogateModel:
    """A configurable mock model returning a fixed prediction (spec 010 §3).

    Deterministic: every ``predict`` returns the same configured value / sigma / OOD
    verdict regardless of input, so tests can assert exact downstream plumbing.
    """

    predicted_value: float = 1.0
    sigma: float = 0.1
    ood_flag: bool = False

    def predict(self, _features: tuple[float, ...]) -> SurrogatePrediction:
        """Return the configured deterministic prediction for any candidate."""
        return SurrogatePrediction(
            predicted_value=self.predicted_value,
            sigma=self.sigma,
            ood_distance=0.0,
            ood_flag=self.ood_flag,
            nearest_training_indices=(),
        )


__all__ = ["MockSurrogateModel"]
