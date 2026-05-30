# test_cross_domain_provenance.py — Cross-domain provenance fields (SPEC §11 Phase C)
#
# Proves the additive, backward-compatible domain-provenance fields on GapCandidate and
# HypothesisSpec:
#   - source_domain / target_domain default to None and are HASH-TRANSPARENT at default
#     (the critical backward-compat invariant: every pre-existing artifact/fixture/golden
#     hash is byte-for-byte unchanged), and
#   - a populated cross-domain pair (source != target) RE-ENTERS the content hash and
#     survives a JSON round-trip.
#
# The hash-stability proof recomputes each artifact's hash from a canonical payload with
# the new fields stripped and asserts it equals the live compute_hash() — the same
# technique core._strip_additive_defaults guarantees (cf. test_additive_shapes).

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

from factory.artifacts.api import (
    ArtifactHash,
    GapCandidate,
    GapType,
    HypothesisId,
    HypothesisSpec,
    _ArtifactBase,
)

_TS = datetime(2026, 5, 29, 12, 0, 0, tzinfo=UTC)
_ZERO = "0" * 64

# The envelope fields the canonical serializer always drops (core._HASH_EXCLUDED_FIELDS).
_ENVELOPE = {"provenance_hash", "created_at", "schema_version", "surprise_bits"}


def _finalize[T: _ArtifactBase](artifact: T) -> T:
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _gap(
    *, source_domain: str | None = None, target_domain: str | None = None
) -> GapCandidate:
    return _finalize(
        GapCandidate(
            artifact_type="GapCandidate",
            created_at=_TS,
            provenance_hash=_ZERO,
            parent_hashes=(),
            gap_type=GapType.METHODOLOGY_TRANSFER,
            rationale="A method established in one cluster, absent from an adjacent one.",
            source_papers=("W-1", "W-2"),
            confidence=0.6,
            seed_query="molecular dynamics transport",
            source_domain=source_domain,
            target_domain=target_domain,
        )
    )


def _spec(
    *, source_domain: str | None = None, target_domain: str | None = None
) -> HypothesisSpec:
    return _finalize(
        HypothesisSpec(
            artifact_type="HypothesisSpec",
            created_at=_TS,
            provenance_hash=_ZERO,
            parent_hashes=(),
            hypothesis_id=HypothesisId("HYP-CD"),
            parent_gap_hash=ArtifactHash(_ZERO),
            if_then="If the MD relaxation scheme transfers to plasma, then iota improves.",
            measurable_metric="iota",
            expected_effect_size=1.0,
            expected_effect_unit="percent",
            confidence_interval=(0.5, 1.5),
            kill_criteria=("iota regresses below baseline",),
            pre_registered_metric="iota",
            source_domain=source_domain,
            target_domain=target_domain,
        )
    )


def _pre_additive_hash(artifact: GapCandidate | HypothesisSpec) -> str:
    """Recompute the hash from a payload with EVERY additive-default field stripped.

    This is the byte-for-byte hash the artifact had BEFORE its additive-since-v1 fields
    existed: the canonical serializer (sorted keys, compact separators, no-NaN) over the
    content fields minus the envelope minus EVERY field in the model's ``_ADDITIVE_FIELDS``
    that is at its default. Mirroring the full additive set (not just the two cross-domain
    fields) matters for HypothesisSpec, whose live serializer also drops
    ``control_parameters``/``falsifiable_claim`` at their defaults — stripping only the
    domain pair would leave those in and diverge from compute_hash().
    """
    additive_at_default = {
        name
        for name in type(artifact)._ADDITIVE_FIELDS
        if getattr(artifact, name)
        == type(artifact).model_fields[name].get_default(call_default_factory=True)
    }
    payload = artifact.model_dump(exclude=_ENVELOPE | additive_at_default, mode="json")
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ==========================================================================
# G1 — hash-stability proof (CRITICAL): defaults are byte-for-byte transparent
# ==========================================================================


def test_gap_candidate_domain_defaults_are_hash_transparent() -> None:
    """A GapCandidate at domain defaults hashes EXACTLY as the pre-additive field set.

    The backward-compatibility invariant: introducing source_domain/target_domain leaves
    the content hash (== provenance_hash) of every same-domain GapCandidate unchanged.
    """
    gap = _gap()
    assert gap.source_domain is None
    assert gap.target_domain is None
    assert gap.compute_hash() == _pre_additive_hash(gap) == gap.provenance_hash


def test_hypothesis_spec_domain_defaults_are_hash_transparent() -> None:
    """A HypothesisSpec at domain defaults hashes EXACTLY as the pre-additive field set."""
    spec = _spec()
    assert spec.source_domain is None
    assert spec.target_domain is None
    assert spec.compute_hash() == _pre_additive_hash(spec) == spec.provenance_hash


def test_populated_target_domain_is_content_not_transparent() -> None:
    """A populated target_domain (G1 stamps it on every spec) IS content: it enters the
    hash, so a domain-bearing artifact does NOT equal its domain-stripped hash.

    This is the COUNTERPART to the default-transparency invariant — the additive
    mechanism is value-based, so a NON-default field correctly re-enters the hash. (A
    same-domain hypothesis keeps source_domain None, but target_domain is real content.)
    """
    gap_target = _gap(target_domain="plasma")
    spec_target = _spec(target_domain="plasma")
    # A populated target_domain re-enters the content hash, so the domain-bearing artifact
    # hashes differently from the bare (target_domain=None) one — the value-based additive
    # mechanism keeps non-default fields in the hash (the inverse of the transparency test).
    assert gap_target.compute_hash() != _gap().compute_hash()
    assert spec_target.compute_hash() != _spec().compute_hash()
    assert gap_target.target_domain == "plasma"
    assert gap_target.source_domain is None


def test_existing_fixtures_unaffected_by_domain_fields() -> None:
    """THE backward-compat proof: every persisted pre-domain fixture still verifies.

    The fixtures were content-hashed BEFORE source_domain/target_domain existed; loading
    them defaults both to None, the canonical serializer strips them, and the recorded
    provenance_hash still matches — so no golden hash shifts.
    """
    for name in ("typical", "edge", "sample"):
        spec = HypothesisSpec.from_fixture(name)
        assert spec.source_domain is None
        assert spec.target_domain is None
        spec.verify_self()  # recorded provenance_hash == recomputed content hash
        gap = GapCandidate.from_fixture(name)
        assert gap.source_domain is None
        assert gap.target_domain is None
        gap.verify_self()


# ==========================================================================
# Populated cross-domain pair re-enters the hash + survives round-trip
# ==========================================================================


def test_gap_candidate_cross_domain_changes_hash_and_roundtrips() -> None:
    """A source!=target GapCandidate hashes DIFFERENTLY from the same-domain one and
    survives a JSON round-trip with both domains intact."""
    bare = _gap()
    cross = _gap(source_domain="molecular_dynamics", target_domain="plasma")
    assert cross.source_domain == "molecular_dynamics"
    assert cross.target_domain == "plasma"
    # Populated fields are content: the cross-domain candidate is a DIFFERENT artifact.
    assert cross.compute_hash() != bare.compute_hash()

    reloaded = GapCandidate.from_json(cross.model_dump(mode="json"))
    assert reloaded.source_domain == "molecular_dynamics"
    assert reloaded.target_domain == "plasma"
    reloaded.verify_self()
    assert reloaded.compute_hash() == cross.compute_hash()


def test_hypothesis_spec_source_neq_target_roundtrip() -> None:
    """A HypothesisSpec with source_domain != target_domain re-enters the hash and the
    pair survives serialize -> reload -> verify (the cross-domain roundtrip contract)."""
    bare = _spec()
    cross = _spec(source_domain="molecular_dynamics", target_domain="plasma")
    assert cross.source_domain != cross.target_domain
    assert cross.compute_hash() != bare.compute_hash()

    reloaded = HypothesisSpec.from_json(cross.model_dump(mode="json"))
    assert reloaded.source_domain == "molecular_dynamics"
    assert reloaded.target_domain == "plasma"
    reloaded.verify_self()
    assert reloaded.compute_hash() == cross.compute_hash() == cross.provenance_hash
