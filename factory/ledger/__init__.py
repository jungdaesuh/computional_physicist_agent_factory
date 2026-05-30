# __init__.py — Public interface of factory/ledger/
#
# Exposes the Ledger store, the narrow surrogate reader, the query/result value
# types, and the exception hierarchy. Consumers import EXCLUSIVELY from this package
# (never raw sqlite3 against the ledger DB — spec 012 §5.4, enforced by import-linter).

from factory.ledger.api import (
    AuditHighSurprise,
    AuditHighUncertainty,
    AuditTopCited,
    DissentHeavyEntry,
    DowngradedDueToStaleness,
    EntryNotFound,
    EvidenceLedgerReader,
    Ledger,
    LedgerCorruption,
    LedgerError,
    LedgerQuery,
    LedgerSchemaMismatch,
    LedgerTrainingRow,
    LedgerWriteFailed,
    RelitigateCheckFailed,
    RetiredCluster,
    SaturatedCluster,
    TrainingDataQuery,
    TriggerEvaluationReport,
)
from factory.ledger.mock import build_mock_ledger

__all__ = [
    "AuditHighSurprise",
    "AuditHighUncertainty",
    "AuditTopCited",
    "DissentHeavyEntry",
    "DowngradedDueToStaleness",
    "EntryNotFound",
    "EvidenceLedgerReader",
    "Ledger",
    "LedgerCorruption",
    "LedgerError",
    "LedgerQuery",
    "LedgerSchemaMismatch",
    "LedgerTrainingRow",
    "LedgerWriteFailed",
    "RelitigateCheckFailed",
    "RetiredCluster",
    "SaturatedCluster",
    "TrainingDataQuery",
    "TriggerEvaluationReport",
    "build_mock_ledger",
]
