# errors.py — Loud failure taxonomy for the G3 surrogate module (spec 010 §6).
#
# Every surrogate failure inherits the canonical `factory.artifacts.FactoryError`
# (SSOT — no module-local re-declaration; mirrors the validation module). The
# OOD and confidence signals are NOT raised in the normal cycle: they are carried
# as flags on `SurrogateProbeResult` so the gate state machine has a uniform
# always-returns-an-artifact contract. `OODDetected` / `SurrogateConfidenceTooLow`
# exist solely as reserved classes for the catastrophic-audit fail-fast hook.

from __future__ import annotations

from factory.artifacts import FactoryError


class SurrogateError(FactoryError):
    """Base exception for the surrogate module (spec 010 §3)."""


class NoTrainedSurrogate(SurrogateError):
    """`predict()`/`ood_check()` called for an observable with no active surrogate.

    The state machine routes the candidate directly to the G4 oracle and records
    ``surrogate=skipped`` on the EvidenceLedgerEntry.
    """


class OODDetected(SurrogateError):
    """Reserved catastrophic-audit fail-fast class — NEVER raised by ``predict()``.

    Production carries the OOD signal on ``SurrogateProbeResult.ood_flag``; this
    class exists only for a manual ``--strict-ood`` audit hook (spec 010 §6).
    """


class SurrogateConfidenceTooLow(SurrogateError):
    """Reserved class — NEVER raised in production.

    The signal is carried on ``SurrogateProbeResult.confidence_too_low`` so the
    state machine escalates to oracle via ``pass_vs_baseline="escalate"``.
    """


class TrainingSetTooSmall(SurrogateError):
    """`train()` found fewer than ``query.min_rows`` matching ledger rows.

    Halts retraining; the operator must wait for more evidence or relax the
    ``simulator_family`` filter. Raised by ``train()`` only.
    """


class ModelLoadFailed(SurrogateError):
    """Registry init cannot deserialize ``model.bin`` / ``ood_detector.bin`` / ``card.json``.

    Surfaces at startup; halt rather than silently fall back to a stale model
    (spec 010 §6). The offending path is carried so the operator can act.
    """

    def __init__(self, message: str, *, path: str) -> None:
        super().__init__(message)
        self.path = path


__all__ = [
    "ModelLoadFailed",
    "NoTrainedSurrogate",
    "OODDetected",
    "SurrogateConfidenceTooLow",
    "SurrogateError",
    "TrainingSetTooSmall",
]
