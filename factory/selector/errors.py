# errors.py — Module-specific errors for selector
#
# Defines the exception hierarchy for selector. All exceptions inherit from the
# CANONICAL factory.artifacts.FactoryError (single root) so the state machine and
# telemetry pipeline's `except FactoryError` dispatch catches selector errors. A
# locally re-declared FactoryError would be a distinct class and silently escape
# that dispatch (the SSOT integrity defect S16).

from factory.artifacts import FactoryError


class SelectorError(FactoryError):
    """Base exception for the selector module."""

    pass


class SelectorConfigError(SelectorError):
    """Raised when selector weights configuration is missing, invalid, or doesn't sum to 1."""

    pass


class CatalogStaleError(SelectorError):
    """Raised when the catalog version hash drifts during a selection run."""

    pass
