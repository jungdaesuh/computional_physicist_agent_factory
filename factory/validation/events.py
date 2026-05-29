# events.py — Validation module event definitions (spec 009 §5.10, runbook §2.2).
#
# Telemetry event suffixes the portfolio emits (graceful no-op if telemetry is
# unavailable). Per-check traces are written to
# runs/<cycle>/validation/<candidate>/portfolio.jsonl by the orchestrator.

from __future__ import annotations

NAMESPACE: str = "factory.validation"

REGISTERED_EVENTS: tuple[str, ...] = (
    "portfolio_passed",
    "portfolio_failed",
    "portfolio_inconclusive",
    "holdout_leak_detected",
    "check_completed",
)

PAYLOAD_SCHEMAS: dict[str, type] = {}
