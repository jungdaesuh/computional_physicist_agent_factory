# core.py — Base classes, hashing, and exception hierarchy for Typed Artifacts
#
# This file provides the foundational types and base class (_ArtifactBase) for all
# 13 typed artifacts in the factory. It enforces SHA-256 content-addressed hashing
# and immutability via Pydantic.
#
# Use cases:
# 1. Computing SHA-256 hashes of Pydantic models deterministically.
# 2. Re-verifying artifact integrity via content-addressing check.
# 3. Disallowing NaN/Infinity values during JSON serialization to catch upstream numerical issues.

from __future__ import annotations

import hashlib
import json
import logging
import re
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Annotated, NewType, Self, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
)
from pydantic.fields import FieldInfo

from factory.artifacts.migration import migrate_artifact_json

logger = logging.getLogger("factory.artifacts.core")

# --------------------------------------------------------------------------
# Type aliases and primitive identifiers
# --------------------------------------------------------------------------

# PROVENANCE-EDGE vs CONTENT-DIGEST INVARIANT (spec 002 §5.4, SPEC.md §2 principle 8).
#
# Two kinds of 64-hex SHA-256 digest appear on artifacts, and verify-chain treats
# them OPPOSITELY:
#   - A provenance EDGE (``ArtifactHash``) is a reference to ANOTHER persisted
#     artifact (e.g. ``parent_hashes``, ``HypothesisSpec.parent_gap_hash``,
#     ``ValidationResult.experiment_spec_hash``). It MUST resolve to an artifact on
#     disk; a dangling edge is a broken chain, raised LOUD by ``verify_chain``.
#   - A CONTENT DIGEST (``ContentDigest``) is an internal fingerprint of the
#     artifact's OWN inputs/config that is NOT separately persisted (e.g.
#     ``ValidationResult.candidate_hash``/``inputs_hash``/``portfolio_config_hash``,
#     ``SurrogateProbeResult.training_set_hash``). It need NOT resolve to anything;
#     it identifies content, it is not a graph edge.
# The two aliases share the SAME 64-hex format constraint (identical runtime
# validation AND identical emitted JSON Schema — see docs/schemas), so retyping a
# field from ``ArtifactHash`` to ``ContentDigest`` is byte-for-byte schema- and
# hash-transparent. They differ ONLY by a schema-invisible ``_CONTENT_DIGEST_MARKER``
# sentinel that the typed introspection below keys off, so ``provenance_edge_hashes``
# walks edges and excludes digests purely from the field's declared type — the SSOT
# for the distinction lives at the field declaration, fail-closed: an ``ArtifactHash``
# field with no marker is an edge by default (a forgotten classification over-walks
# and raises on a dangling digest, never silently skips a real edge).

# A 64-character lowercase hex SHA-256 digest. Constructor validates at runtime.
_ARTIFACT_HASH_PATTERN = r"^[0-9a-f]{64}$"


class _ContentDigestMarker:
    """Schema-invisible sentinel tagging a 64-hex field as a content digest, not an edge.

    Placed in a ``ContentDigest`` field's ``Annotated[...]`` metadata. It is not a
    Pydantic constraint, so it never affects validation or the emitted JSON Schema;
    it exists solely for ``provenance_edge_hashes``'s typed introspection to exclude
    the field from the provenance graph walk.
    """

    __slots__ = ()


_CONTENT_DIGEST_MARKER = _ContentDigestMarker()

ArtifactHash = Annotated[
    str,
    StringConstraints(pattern=_ARTIFACT_HASH_PATTERN, strip_whitespace=False, to_lower=False),
]

# A content fingerprint: same 64-hex format/JSON-schema as ``ArtifactHash``, but NOT a
# provenance-graph edge (see the invariant note above). Excluded from verify-chain.
ContentDigest = Annotated[
    str,
    StringConstraints(pattern=_ARTIFACT_HASH_PATTERN, strip_whitespace=False, to_lower=False),
    _CONTENT_DIGEST_MARKER,
]


def _annotation_has_content_digest_marker(annotation: object) -> bool:
    """True iff ``annotation``'s type tree carries the ``_CONTENT_DIGEST_MARKER``.

    Recurses through ``ContentDigest | None`` / ``tuple[ContentDigest, ...]`` so the
    marker is found wherever Pydantic stores it in the annotation tree.
    """
    if any(
        isinstance(m, _ContentDigestMarker)
        for m in getattr(annotation, "__metadata__", ())
    ):
        return True
    return any(_annotation_has_content_digest_marker(arg) for arg in get_args(annotation))


def _field_is_content_digest(field_info: FieldInfo) -> bool:
    """True iff a Pydantic field is typed as ``ContentDigest`` (any of its shapes).

    Mirrors ``_field_is_artifact_hash``'s two-placement check: Pydantic keeps the
    marker in ``field_info.metadata`` for a top-level scalar and in the annotation
    tree for nested (``Optional[...]`` / ``tuple[...]``) occurrences.
    """
    if any(isinstance(m, _ContentDigestMarker) for m in field_info.metadata):
        return True
    return _annotation_has_content_digest_marker(field_info.annotation)


def _annotation_is_artifact_hash(annotation: object) -> bool:
    """True iff ``annotation``'s type tree contains an ``ArtifactHash`` leaf.

    The SSOT marker for "this is a 64-hex hash field (not a content-summary string)"
    is the ``StringConstraints`` carrying the 64-hex pattern that *defines* both
    ``ArtifactHash`` and ``ContentDigest``. Plain ``str`` fields (e.g. ``Strategy.
    sha``, ``feature_vector_hash``, ``ProvenanceBlock.code_hash``) carry no such
    constraint and are excluded. Recurses through ``tuple[...]`` and ``... | None`` so
    every typed-hash field shape — scalar, optional, and homogeneous tuple — is
    recognised identically. NOTE: this matches BOTH aliases (they share the pattern);
    the edge-vs-digest split is applied by ``provenance_edge_hashes`` via
    ``_field_is_content_digest``.
    """
    if any(
        isinstance(m, StringConstraints) and m.pattern == _ARTIFACT_HASH_PATTERN
        for m in getattr(annotation, "__metadata__", ())
    ):
        return True
    return any(_annotation_is_artifact_hash(arg) for arg in get_args(annotation))


def _field_is_artifact_hash(field_info: FieldInfo) -> bool:
    """True iff a Pydantic field carries the 64-hex hash constraint (any of its shapes).

    Pydantic flattens a *top-level* ``Annotated[str, StringConstraints(...)]`` field
    into ``annotation=str`` plus the constraint in ``field_info.metadata``; nested
    occurrences (inside ``tuple[...]`` / ``Optional[...]``) instead remain in the
    annotation tree. Both placements are checked so the classification is robust to
    where Pydantic stored the marker. Matches both ``ArtifactHash`` and
    ``ContentDigest`` (shared pattern); callers needing only edges additionally
    exclude ``_field_is_content_digest`` fields.
    """
    if any(
        isinstance(m, StringConstraints) and m.pattern == _ARTIFACT_HASH_PATTERN
        for m in field_info.metadata
    ):
        return True
    return _annotation_is_artifact_hash(field_info.annotation)


def _iter_hash_values(value: object) -> tuple[str, ...]:
    """Extract the present hash string(s) from an ``ArtifactHash``-typed field value.

    A scalar yields one element; ``None`` (an unset optional edge) yields none; a
    ``tuple[ArtifactHash, ...]`` yields each element. Defined over the closed set of
    shapes ``ArtifactHash`` fields take, so it is total without an ``Any`` fallback.
    """
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, tuple):
        return tuple(item for item in value if isinstance(item, str))
    return ()


HypothesisId = NewType("HypothesisId", str)
CycleId = NewType("CycleId", str)
SimulatorId = NewType("SimulatorId", str)


class ArtifactHashStr(str):
    """SHA-256 digest as a validated string, constructed outside Pydantic."""

    _PATTERN = re.compile(_ARTIFACT_HASH_PATTERN)

    def __new__(cls, value: str) -> ArtifactHashStr:
        logger.debug("ArtifactHashStr.__new__(value=%r)", value)
        if not isinstance(value, str) or not cls._PATTERN.match(value):
            raise ArtifactHashFormatError(f"invalid hash format: {value!r}")
        return super().__new__(cls, value)


# --------------------------------------------------------------------------
# Exception hierarchy
# --------------------------------------------------------------------------


class FactoryError(Exception):
    """Base error class for the entire factory."""

    pass


class ArtifactValidationError(FactoryError):
    """Raised when an artifact fails schema validation."""

    pass


class ArtifactProvenanceMismatch(FactoryError):
    """Raised when an artifact's computed hash doesn't match its declared provenance_hash."""

    pass


class ArtifactImmutabilityViolation(FactoryError):
    """Raised when trying to mutate a frozen artifact field."""

    pass


class ArtifactHashFormatError(FactoryError):
    """Raised when a hash string is not a valid 64-char hex digest."""

    pass


class ArtifactSerializationError(FactoryError):
    """Raised when JSON serialization fails (e.g., NaN/Infinity encountered)."""

    pass


class FixtureNotFoundError(FactoryError):
    """Raised when a requested fixture is missing on disk."""

    pass


# --------------------------------------------------------------------------
# Base artifact class
# --------------------------------------------------------------------------


# Fields excluded from the content-addressed provenance hash.
#
# SPEC RECONCILIATION (spec 002 §5.1, SPEC.md §2 principle 8 — INTEGRITY BOUNDARY).
# AUTHORIZED by spec 002 §5.1 + SPEC.md §2 principle 8, which now name this exact
# four-field envelope-exclusion set (the two extra exclusions below are part of the
# published content-identity contract, not a local deviation). Both extra fields are
# envelope/post-hoc metadata that are not part of an artifact's content identity, and
# excluding them is REQUIRED for correctness, not a convenience — without it, the two
# round-trip invariants below would break and genuine artifacts would read as
# tampered. The rationale, per field:
#   - provenance_hash : the digest itself (cannot hash its own output).
#   - created_at      : audit timestamp; stamped at write time, never content.
#   - schema_version  : envelope version. A v1 payload and the SAME payload after
#                       forward-migration to a later version must hash identically,
#                       or every migrated legacy artifact fails verify_self() and
#                       reads as corrupt (see migration.py; test_v1_entry_verifies_
#                       after_migration). schema_version is migration machinery the
#                       original v1 producer never hashed over.
#   - surprise_bits   : Bayesian-surprise score computed/updated AFTER an entry is
#                       written (spec 016 Strategy Archive calls Ledger.update_
#                       surprise in place; SPEC.md §8 — "informational, not gating").
#                       It is post-hoc MUTABLE metadata: two ledger entries that
#                       differ only in surprise_bits are the SAME scientific result
#                       and MUST share a content hash, else mutating the score would
#                       poison the entry's provenance. Load-bearing for the
#                       ledger↔strategy seam. Present only on EvidenceLedgerEntry;
#                       exclude= silently ignores it on the other 12 artifacts.
_HASH_EXCLUDED_FIELDS: frozenset[str] = frozenset(
    {"provenance_hash", "created_at", "schema_version", "surprise_bits"}
)


def _strip_additive_defaults(model: BaseModel, dumped: object) -> None:
    """Remove additive-since-v1 fields that carry their default from `dumped` in place.

    THE backward-compatibility primitive for the API-evolution gate. A model marks
    its additive optional fields via the `_ADDITIVE_FIELDS` class attribute; when
    such a field still holds its default value, it is dropped from the canonical
    hash payload. Consequence: an artifact constructed WITHOUT the new fields hashes
    EXACTLY as it did before those fields existed (so existing artifacts/fixtures and
    every downstream golden-hash stay stable), while a populated new field correctly
    re-enters the content hash. The check is value-based (not set-membership based),
    so it is stable across serialize→reload round-trips: a default reloads as the
    default and is dropped again.

    Recurses through nested BaseModel instances (including those inside tuples/lists)
    so additive fields on sub-models (e.g. CheckOutcome inside ValidationResult) are
    handled identically.
    """
    if not isinstance(dumped, dict):
        return
    additive: frozenset[str] = getattr(type(model), "_ADDITIVE_FIELDS", frozenset())
    for name in additive:
        if name not in dumped:
            continue
        default = model.__class__.model_fields[name].get_default(call_default_factory=True)
        if getattr(model, name) == default:
            del dumped[name]
    # Recurse into nested models so their additive defaults are stripped too.
    for field_name in model.__class__.model_fields:
        if field_name not in dumped:
            continue
        value = getattr(model, field_name)
        _strip_additive_defaults_value(value, dumped[field_name])


def _strip_additive_defaults_value(value: object, dumped_value: object) -> None:
    """Recurse `_strip_additive_defaults` into a model / sequence-of-models value."""
    if isinstance(value, BaseModel):
        _strip_additive_defaults(value, dumped_value)
    elif isinstance(value, (tuple, list)) and isinstance(dumped_value, list):
        for item, dumped_item in zip(value, dumped_value, strict=False):
            _strip_additive_defaults_value(item, dumped_item)


class _ArtifactBase(BaseModel):
    """Common base model for all factory artifacts.

    Enforces immutability and content-addressable provenance hashing. The hash
    covers content fields only; envelope/audit metadata in _HASH_EXCLUDED_FIELDS
    is excluded so timestamps, schema migrations, and post-hoc surprise scoring
    never perturb an artifact's content identity.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    artifact_type: str
    created_at: datetime
    provenance_hash: ArtifactHash
    schema_version: int = 1
    parent_hashes: tuple[ArtifactHash, ...] = Field(default_factory=tuple)

    @classmethod
    def from_fixture(cls, name: str) -> Self:
        """Load a fixture under factory/artifacts/fixtures/<artifact_type>/<name>.json."""
        logger.debug("from_fixture(cls=%s, name=%s)", cls.__name__, name)
        # Search relative to target directory
        fixture_path = (
            Path(__file__).resolve().parent / "fixtures" / cls.__name__.lower() / f"{name}.json"
        )
        if not fixture_path.exists():
            raise FixtureNotFoundError(f"Fixture {name} not found at {fixture_path}")
        with open(fixture_path, "rb") as f:
            data = json.load(f)
        return cls.from_json(data)

    @classmethod
    def from_json(cls, raw: str | bytes | dict[str, object]) -> Self:
        """Parse and validate; raises ArtifactValidationError on failure."""
        logger.debug("from_json(cls=%s)", cls.__name__)
        try:
            data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
            if not isinstance(data, dict):
                raise ArtifactValidationError(
                    f"Validation failed for {cls.__name__}: expected JSON object"
                )
            migrated_data = migrate_artifact_json(deepcopy(data))
            return cls.model_validate(migrated_data)
        except Exception as e:
            raise ArtifactValidationError(f"Validation failed for {cls.__name__}: {e}") from e

    def to_canonical_json(self) -> bytes:
        """Deterministic JSON serialization for hashing.

        Envelope/audit metadata (_HASH_EXCLUDED_FIELDS) is excluded; keys are
        sorted, whitespace is stripped, and NaN/Infinity is disallowed.
        """
        logger.debug("to_canonical_json(self=%s)", self.__class__.__name__)
        # Mode='json' serializes datetime, Enum, and nested models properly.
        # exclude= silently ignores fields absent on a given subclass, so the
        # one excluded set is correct for all 13 artifact types.
        payload = self.model_dump(exclude=set(_HASH_EXCLUDED_FIELDS), mode="json")
        # Additive-field transparency: drop new-since-v1 optional fields that are at
        # their default, so adding them does not perturb the hash of any artifact
        # that does not use them (the API-evolution / backward-compat invariant).
        _strip_additive_defaults(self, payload)
        try:
            canonical = json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
            return canonical.encode("utf-8")
        except ValueError as e:
            raise ArtifactSerializationError(
                f"Serialization failed for {self.__class__.__name__} due to invalid value "
                f"(e.g. NaN/Inf): {e}"
            ) from e

    def compute_hash(self) -> ArtifactHash:
        """SHA-256 of canonical JSON over content fields (see _HASH_EXCLUDED_FIELDS)."""
        logger.debug("compute_hash(self=%s)", self.__class__.__name__)
        canonical_bytes = self.to_canonical_json()
        return hashlib.sha256(canonical_bytes).hexdigest()

    def verify_self(self) -> None:
        """Raise ArtifactProvenanceMismatch if compute_hash() != self.provenance_hash."""
        logger.debug("verify_self(self=%s)", self.__class__.__name__)
        computed = self.compute_hash()
        if computed != self.provenance_hash:
            raise ArtifactProvenanceMismatch(
                "Integrity check failed: computed hash "
                f"{computed} != provenance_hash {self.provenance_hash}"
            )

    def provenance_edge_hashes(self) -> frozenset[ArtifactHash]:
        """Every outgoing provenance-edge hash this artifact references.

        An EDGE is a 64-hex hash that MUST resolve to ANOTHER persisted artifact; a
        content DIGEST is an internal fingerprint of this artifact's own inputs/config
        that need NOT resolve (see the invariant note at the top of this module). The
        SSOT for which is which lives with the field's declared type — ``ArtifactHash``
        (edge) vs ``ContentDigest`` (digest) — not with the chain walker.

        Production lineage rides TYPED edge fields — ``parent_hashes`` plus per-artifact
        edges like ``EvidenceLedgerEntry.council_verdict_hashes``/``run_report_hash``,
        ``ValidationResult.experiment_spec_hash``/``hypothesis_hash``/``input_hashes_
        used``, and ``HypothesisSpec.parent_gap_hash``. This method enumerates every
        ``ArtifactHash``-typed field (scalar, ``ArtifactHash | None``, or ``tuple[
        ArtifactHash, ...]``) via typed introspection and returns the union of their
        present values, so ``verify-chain`` can BFS the *whole* provenance graph rather
        than only ``parent_hashes`` (spec 002 §5.4, SPEC.md §2).

        EXCLUDED — not artifact-graph edges:
          - the artifact's own ``provenance_hash`` (its identity, not an outgoing edge);
          - ``ContentDigest``-typed fields (``ValidationResult.candidate_hash``/``inputs_
            hash``/``portfolio_config_hash``, ``SurrogateProbeResult.training_set_hash``)
            — internal content fingerprints, never separately persisted;
          - nested sub-model digests (e.g. ``ProvenanceBlock.input_hash``), which are
            input fingerprints reached via no top-level edge field.
        Excluding the ``ContentDigest`` fields is what lets ``verify_chain`` walk a REAL
        ValidationResult lineage without hitting dangling edges on its content digests.
        """
        logger.debug("provenance_edge_hashes(self=%s)", self.__class__.__name__)
        edges: set[ArtifactHash] = set()
        for name, field_info in type(self).model_fields.items():
            if name == "provenance_hash" or not _field_is_artifact_hash(field_info):
                continue
            if _field_is_content_digest(field_info):
                continue
            edges.update(_iter_hash_values(getattr(self, name)))
        return frozenset(edges)
