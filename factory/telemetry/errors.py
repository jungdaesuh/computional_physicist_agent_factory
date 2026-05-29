# errors.py — Module-specific errors for telemetry
#
# Defines the exception hierarchy for telemetry. All exceptions inherit from the ONE
# canonical `factory.artifacts.FactoryError` (SSOT) so a system-wide
# `except FactoryError` dispatch genuinely catches them — a module-local
# `FactoryError` base would silently escape that dispatch.

from factory.artifacts import FactoryError


class TelemetryError(FactoryError):
    """Base exception for the telemetry module."""

    pass


class EventTaxonomyViolation(TelemetryError):
    """Raised when event taxonomy or payload schema validation fails."""

    pass


class LogFileLocked(TelemetryError):
    """Raised when an exclusive log lock cannot be acquired within the timeout period."""

    pass


class JSONLineCorrupted(TelemetryError):
    """Raised/logged when a corruption or truncation is detected in a JSONL line."""

    pass


class AggregatorBacklog(TelemetryError):
    """Raised when the metrics aggregator falls too far behind the active cycle stream."""

    pass


class RetentionPolicyConflict(TelemetryError):
    """Raised when an operator action violates the indefinite retention policy for cycle logs."""

    pass
