# errors.py — Module-specific errors for literature
#
# Defines the exception hierarchy for literature. All exceptions inherit from the
# ONE canonical `factory.artifacts.FactoryError` (SSOT) so a system-wide
# `except FactoryError` dispatch (telemetry, fidelity, C5) genuinely catches them —
# a module-local `FactoryError` base would silently escape that dispatch.

from factory.artifacts import FactoryError


class LiteratureError(FactoryError):
    """Base exception for the literature module."""

    pass


class OpenAlexAuthError(LiteratureError):
    """Raised when live OpenAlex credentials are missing or stale."""

    pass


class OpenAlexAPIError(LiteratureError):
    """Raised when OpenAlex returns a non-recoverable or exhausted API failure."""

    pass


class OpenAlexPermanentError(OpenAlexAPIError):
    """Raised for systematic OpenAlex failures that no retry can clear.

    Carries the offending HTTP `status_code` (e.g. 400 malformed query, 401/403
    auth/permission) so callers can classify the failure as a configuration or
    permission fault — and fail loudly — without parsing the message string.
    """

    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class GraphStoreCorruption(LiteratureError):
    """Raised when the local OpenAlex graph cache schema marker is invalid."""

    pass


class TraversalBudgetExhausted(LiteratureError):
    """Raised when traversal cannot proceed within the configured bounds."""

    pass


class GapMinerProducedNoCandidates(LiteratureError):
    """Raised when literature evidence cannot support any gap candidates."""

    pass


class PaperStoreLookupError(LiteratureError):
    """Raised when a requested paper-store record is absent."""

    pass


class PaperPromoteFailed(LiteratureError):
    """Raised when a paper promotion fails (e.g. PDF fetch / extraction stage)."""

    pass


class EvidenceExtractionFailed(LiteratureError):
    """Raised when a promoted paper's extracted-evidence record fails to validate."""

    pass


class BibtexUnavailable(LiteratureError):
    """Raised when a promoted paper has insufficient metadata for BibTeX."""

    pass
