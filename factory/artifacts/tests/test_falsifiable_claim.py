# test_falsifiable_claim.py — FalsifiableClaim model + HypothesisSpec additive fields
#
# Proves the additive, hash-transparent extension of HypothesisSpec (spec 002 §0 —
# "mine FALSIFIABLE hypotheses"):
#   - FalsifiableClaim validates its integrity boundary LOUD (finite value/tolerance,
#     non-negative tolerance) so a claim that could never be compared is rejected at
#     construction, not silently coerced.
#   - HypothesisSpec gains `falsifiable_claim` + `control_parameters` as additive
#     optional-with-default fields: a spec built WITHOUT them hashes EXACTLY as it did
#     before they existed (no existing hash moves), and a populated field correctly
#     re-enters the content hash.

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from factory.artifacts.api import FalsifiableClaim, HypothesisId, HypothesisSpec
from factory.artifacts.core import ArtifactValidationError

_TS = datetime(2026, 5, 23, 12, 0, 0, tzinfo=UTC)
_GAP_HASH = "f4c7df3f8f37eb6b892d220d61850bd1a684d68c8224b4dc01ba49e9326b421e"


def _claim(
    *,
    claimed_value: float = 0.5,
    tolerance: float = 1e-2,
    tolerance_kind: str = "absolute",
    direction: str = "equals",
) -> FalsifiableClaim:
    """Build a claim through the constructor (the real validation boundary).

    Tests inject invalid values via keyword args rather than `model_copy`, because
    Pydantic's `model_copy(update=...)` intentionally bypasses validators — the
    integrity check fires on construction / from_json / model_validate (every path
    that ingests external input), not on trusted internal copies."""
    return FalsifiableClaim(
        metric="ground_state_energy",
        claimed_value=claimed_value,
        tolerance=tolerance,
        tolerance_kind=tolerance_kind,  # type: ignore[arg-type]  # tests pass valid Literals
        direction=direction,  # type: ignore[arg-type]  # tests pass valid Literals
    )


def _well_formed_claim() -> FalsifiableClaim:
    return _claim()


def _hypothesis(
    *,
    falsifiable_claim: FalsifiableClaim | None = None,
    control_parameters: dict[str, str | int | float | bool] | None = None,
) -> HypothesisSpec:
    """A minimal valid HypothesisSpec; the two args set the additive fields under test."""
    return HypothesisSpec(
        artifact_type="HypothesisSpec",
        created_at=_TS,
        provenance_hash="0" * 64,
        parent_hashes=(_GAP_HASH,),
        hypothesis_id=HypothesisId("HYP-FC"),
        parent_gap_hash=_GAP_HASH,
        if_then="If omega=1 then E0=0.5.",
        measurable_metric="ground_state_energy",
        expected_effect_size=0.5,
        expected_effect_unit="hartree",
        confidence_interval=(0.49, 0.51),
        kill_criteria=("E0 deviates from 0.5 by > 1e-2",),
        pre_registered_metric="ground_state_energy",
        falsifiable_claim=falsifiable_claim,
        control_parameters=control_parameters if control_parameters is not None else {},
    )


# --------------------------------------------------------------------------
# FalsifiableClaim — integrity-boundary validation (LOUD on invalid)
# --------------------------------------------------------------------------


def test_well_formed_claim_constructs() -> None:
    """A finite, non-negative-tolerance claim constructs and exposes its fields."""
    claim = _well_formed_claim()
    assert claim.metric == "ground_state_energy"
    assert claim.claimed_value == 0.5
    assert claim.tolerance == 1e-2
    assert claim.tolerance_kind == "absolute"
    assert claim.direction == "equals"


@pytest.mark.parametrize("direction", ["equals", "at_most", "at_least"])
def test_claim_accepts_every_direction(direction: str) -> None:
    """Each claim form (equals / at_most / at_least) is a legal predicate."""
    claim = _claim(direction=direction)
    assert claim.direction == direction


@pytest.mark.parametrize("tolerance_kind", ["absolute", "relative"])
def test_claim_accepts_both_tolerance_kinds(tolerance_kind: str) -> None:
    """Absolute and relative tolerance bands are both legal."""
    claim = _claim(tolerance_kind=tolerance_kind)
    assert claim.tolerance_kind == tolerance_kind


def test_zero_tolerance_is_legal() -> None:
    """A zero-width band (exact match) passes the validator (>= 0 boundary, inclusive)."""
    claim = _claim(tolerance=0.0)
    assert claim.tolerance == 0.0


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_claimed_value_rejected_loud(bad_value: float) -> None:
    """A non-finite claimed_value is rejected LOUD (it could never be compared/hashed)."""
    with pytest.raises(ValidationError, match="claimed_value must be finite"):
        _claim(claimed_value=bad_value)


@pytest.mark.parametrize("bad_tol", [float("nan"), float("inf")])
def test_non_finite_tolerance_rejected_loud(bad_tol: float) -> None:
    """A non-finite tolerance is rejected LOUD."""
    with pytest.raises(ValidationError, match="tolerance must be finite"):
        _claim(tolerance=bad_tol)


def test_negative_tolerance_rejected_loud() -> None:
    """A negative tolerance is meaningless (a half-width, not a signed value): rejected."""
    with pytest.raises(ValidationError, match="tolerance must be non-negative"):
        _claim(tolerance=-1e-3)


def test_claim_is_frozen() -> None:
    """FalsifiableClaim is immutable: attribute assignment raises."""
    claim = _well_formed_claim()
    with pytest.raises(ValidationError):
        claim.claimed_value = 1.0


def test_invalid_claim_surfaces_as_artifact_validation_error_via_from_json() -> None:
    """A bad claim nested in a HypothesisSpec surfaces as ArtifactValidationError.

    The model boundary (from_json) wraps Pydantic's ValidationError into the artifact
    error hierarchy, so the integrity failure is loud through the public parse path."""
    spec = _hypothesis(falsifiable_claim=_well_formed_claim())
    raw = json.loads(spec.model_dump_json())
    raw["falsifiable_claim"]["tolerance"] = -5.0
    with pytest.raises(ArtifactValidationError, match="tolerance must be non-negative"):
        HypothesisSpec.from_json(raw)


# --------------------------------------------------------------------------
# HypothesisSpec additive fields — hash transparency (no existing hash moves)
# --------------------------------------------------------------------------


def test_bare_hypothesis_defaults_are_empty() -> None:
    """Without the new fields, falsifiable_claim is None and control_parameters is {}."""
    spec = _hypothesis()
    assert spec.falsifiable_claim is None
    assert spec.control_parameters == {}


def test_additive_defaults_are_hash_transparent() -> None:
    """A spec at additive-field defaults hashes the SAME as its canonical JSON over the
    pre-additive field set — the backward-compatibility invariant.

    Recompute the hash from a payload with both additive fields stripped and confirm it
    equals the live compute_hash() (which keeps them at their defaults but drops them in
    the canonical serializer via core._strip_additive_defaults)."""
    spec = _hypothesis()
    # Strip the envelope plus EVERY declared additive field at its default (derived from
    # the live _ADDITIVE_FIELDS so a future additive field — e.g. source_domain/
    # target_domain — cannot silently re-break this invariant). At their defaults the live
    # canonical serializer drops them too, so the recomputed hash must still match.
    payload = spec.model_dump(
        exclude={"provenance_hash", "created_at", "schema_version", "surprise_bits"}
        | set(type(spec)._ADDITIVE_FIELDS),
        mode="json",
    )
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    pre_additive_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert spec.compute_hash() == pre_additive_hash


def test_committed_fixture_hash_is_stable_under_additive_fields() -> None:
    """The committed `typical`/`edge` HypothesisSpec fixtures verify UNCHANGED.

    Their provenance_hash was computed before falsifiable_claim/control_parameters
    existed; the additive-default transparency means verify_self() still passes, proving
    no existing artifact hash moved."""
    for name in ("typical", "edge"):
        spec = HypothesisSpec.from_fixture(name)
        spec.verify_self()
        assert spec.falsifiable_claim is None
        assert spec.control_parameters == {}


def test_populated_claim_re_enters_content_hash() -> None:
    """Once populated, falsifiable_claim is content: it changes the hash."""
    bare = _hypothesis()
    with_claim = bare.model_copy(update={"falsifiable_claim": _well_formed_claim()})
    assert with_claim.compute_hash() != bare.compute_hash()


def test_populated_control_parameters_re_enter_content_hash() -> None:
    """Once populated, control_parameters are content: they change the hash."""
    bare = _hypothesis()
    with_knobs = bare.model_copy(
        update={"control_parameters": {"potential": "harmonic", "omega": 1.0}}
    )
    assert with_knobs.compute_hash() != bare.compute_hash()


def test_hypothesis_with_new_fields_round_trips_with_stable_hash() -> None:
    """A spec carrying both new fields round-trips through JSON with an identical hash."""
    spec = _hypothesis(
        falsifiable_claim=_well_formed_claim(),
        control_parameters={"potential": "harmonic", "omega": 1.0, "box_length": 12.0},
    )
    stamped = spec.model_copy(update={"provenance_hash": spec.compute_hash()})
    stamped.verify_self()

    reloaded = HypothesisSpec.from_json(stamped.model_dump_json())
    assert reloaded.compute_hash() == stamped.compute_hash()
    assert reloaded.provenance_hash == stamped.provenance_hash
    assert reloaded.falsifiable_claim == _well_formed_claim()
    assert reloaded.control_parameters["omega"] == 1.0


def test_sample_fixture_exercises_falsifiable_claim() -> None:
    """The `sample` fixture variant carries a real claim + control knobs and verifies."""
    spec = HypothesisSpec.from_fixture("sample")
    spec.verify_self()
    assert spec.falsifiable_claim is not None
    assert spec.falsifiable_claim.metric == "ground_state_energy"
    assert spec.falsifiable_claim.claimed_value == 0.5
    assert spec.falsifiable_claim.direction == "equals"
    assert spec.control_parameters["potential"] == "harmonic"
    assert spec.control_parameters["omega"] == 1.0
