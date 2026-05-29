# api.py — Consolidated Public Exports for Typed Artifacts
#
# This file imports and re-exports all 13 core artifacts, helper types, enums,
# and exceptions defined across the artifacts module, acting as the single public
# boundary for other modules.

from __future__ import annotations

import logging

from factory.artifacts.compression import (
    SUPPORTED_COMPRESSION_ALGORITHMS,
    CompressionAlgorithm,
    compress_bytes,
    compress_path,
    decompress_bytes,
    decompress_path,
    read_compressed_artifact,
    read_compressed_bytes,
    write_compressed_artifact,
    write_compressed_bytes,
)
from factory.artifacts.core import (
    ArtifactHash,
    ArtifactHashStr,
    ArtifactImmutabilityViolation,
    ArtifactProvenanceMismatch,
    ArtifactSerializationError,
    ArtifactValidationError,
    ContentDigest,
    CycleId,
    FactoryError,
    FixtureNotFoundError,
    HypothesisId,
    SimulatorId,
    _ArtifactBase,
)
from factory.artifacts.dedup import (
    ContentAddressedStore,
    DedupStoreEntry,
    sha256_bytes,
)
from factory.artifacts.feature_vector import (
    FEATURE_SCHEMA,
    FeatureSchema,
    FeatureSchemaDimensionError,
)
from factory.artifacts.persist import (
    load_artifact_verified,
    write_artifact_atomic,
    write_json_atomic,
)
from factory.artifacts.results import (
    CheckId,
    CheckOutcome,
    CheckResult,
    ConservationTolerance,
    CouncilId,
    CouncilVerdict,
    CrossSimComparison,
    CrossSimulatorComparison,
    DissentEntry,
    EvidenceLedgerEntry,
    EvidenceResult,
    FactoryControlEvent,
    LimitingCaseSpec,
    PersonaName,
    ProvenanceBlock,
    RelitigationTrigger,
    ReportSection,
    RunReport,
    SurrogateProbeResult,
    UncertaintyBlock,
    ValidationResult,
    ValidationVerdict,
)
from factory.artifacts.specifications import (
    Budget,
    BudgetLedgerEntry,
    ControlDefinition,
    DomainScope,
    ExperimentSpec,
    FalsifiableClaim,
    FidelityTier,
    GapCandidate,
    GapType,
    HypothesisSpec,
)
from factory.artifacts.strategies import (
    BehaviorDescriptor,
    ConstraintOvershootStats,
    Strategy,
    StrategyCycleEvidence,
    StrategyKind,
)

logger = logging.getLogger("factory.artifacts.api")

__all__ = [
    # Core types & exceptions
    "ArtifactHash",
    "ContentDigest",
    "ArtifactHashStr",
    "HypothesisId",
    "CycleId",
    "SimulatorId",
    "FactoryError",
    "ArtifactValidationError",
    "ArtifactProvenanceMismatch",
    "ArtifactImmutabilityViolation",
    "ArtifactSerializationError",
    "FixtureNotFoundError",
    "_ArtifactBase",
    "ContentAddressedStore",
    "DedupStoreEntry",
    "sha256_bytes",
    "write_artifact_atomic",
    "load_artifact_verified",
    "write_json_atomic",
    # Canonical surrogate feature-vector contract (dimension SSOT)
    "FeatureSchema",
    "FeatureSchemaDimensionError",
    "FEATURE_SCHEMA",
    # Enums
    "GapType",
    "PersonaName",
    "CouncilId",
    "EvidenceResult",
    "StrategyKind",
    "CheckId",
    "CheckResult",
    "ValidationVerdict",
    # Supporting sub-models
    "ControlDefinition",
    "FalsifiableClaim",
    "FidelityTier",
    "BudgetLedgerEntry",
    "DissentEntry",
    "UncertaintyBlock",
    "RelitigationTrigger",
    "ProvenanceBlock",
    "CheckOutcome",
    "CrossSimulatorComparison",
    "CrossSimComparison",
    "ConservationTolerance",
    "LimitingCaseSpec",
    "ReportSection",
    "BehaviorDescriptor",
    "ConstraintOvershootStats",
    "CompressionAlgorithm",
    "SUPPORTED_COMPRESSION_ALGORITHMS",
    "compress_bytes",
    "decompress_bytes",
    "write_compressed_bytes",
    "read_compressed_bytes",
    "compress_path",
    "decompress_path",
    "write_compressed_artifact",
    "read_compressed_artifact",
    # Core 13 Artifacts
    "GapCandidate",
    "HypothesisSpec",
    "CouncilVerdict",
    "ExperimentSpec",
    "Budget",
    "DomainScope",
    "EvidenceLedgerEntry",
    "RunReport",
    "ValidationResult",
    "SurrogateProbeResult",
    "FactoryControlEvent",
    "Strategy",
    "StrategyCycleEvidence",
]
