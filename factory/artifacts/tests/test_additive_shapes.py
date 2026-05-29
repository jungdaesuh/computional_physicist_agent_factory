# test_additive_shapes.py — Wave-1 additive artifact shapes (spec 002 evolution)
#
# Proves the additive, backward-compatible field/type additions:
#   - rich CheckOutcome detail + ValidationResult verdict cross-check validator
#   - SurrogateProbeResult.baseline_value / confidence_too_low / training_set_hash
#   - RunReport.section_index with kind="negative_result"
#   - canonical FeatureVector dimension SSOT
# All defaults preserve the legacy (thin) shape, so existing fixtures stay valid.

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from factory.artifacts.api import (
    FEATURE_SCHEMA,
    CheckId,
    CheckOutcome,
    CheckResult,
    FeatureSchema,
    FeatureSchemaDimensionError,
    HypothesisId,
    ProvenanceBlock,
    ReportSection,
    RunReport,
    SimulatorId,
    SurrogateProbeResult,
    ValidationResult,
    ValidationVerdict,
)

_TS = datetime(2026, 5, 23, 12, 0, 0, tzinfo=UTC)


def test_check_outcome_rich_fields_default_to_thin_shape() -> None:
    """A thin CheckOutcome still constructs; rich fields default to None/empty."""
    thin = CheckOutcome(
        check_name="conservation_energy",
        passed=True,
        residual=1e-16,
        tolerance=1e-15,
        skipped=False,
        rationale=None,
    )
    assert thin.check_id is None
    assert thin.details == {}
    assert thin.provenance is None


def test_check_outcome_carries_rich_detail() -> None:
    """The rich CheckOutcome carries check_id, outcome, tolerances, details, CI."""
    prov = ProvenanceBlock(
        code_hash="c",
        env_hash="e",
        input_hash="a" * 64,
        seed=7,
        simulator_id=SimulatorId("desc"),
        simulator_version="v1",
        container_sha="s",
    )
    rich = CheckOutcome(
        check_name="cross_simulator",
        passed=True,
        residual=1e-7,
        tolerance=1e-6,
        skipped=False,
        rationale=None,
        check_id=CheckId.CROSS_SIMULATOR,
        outcome=CheckResult.PASS,
        tolerance_kind="mixed",
        tolerance_relative=1e-3,
        tolerance_absolute=1e-9,
        observed=1.0,
        expected=1.0,
        threshold=1e-6,
        confidence_interval=(0.9, 1.1),
        details={"rng_seed": "abc", "below_recommended_seeds": True, "R": 0.5},
        provenance=prov,
        duration_seconds=0.01,
        error_class=None,
    )
    assert rich.check_id is CheckId.CROSS_SIMULATOR
    assert rich.details["below_recommended_seeds"] is True
    assert rich.confidence_interval == (0.9, 1.1)
    assert rich.provenance is prov


def _check_outcomes(check_ids: Iterable[CheckId], *, passed: bool) -> tuple[CheckOutcome, ...]:
    """One passing/failing CheckOutcome per given check id."""
    return tuple(
        CheckOutcome(
            check_name=cid.value,
            passed=passed,
            residual=0.0,
            tolerance=1.0,
            skipped=False,
            rationale=None,
            check_id=cid,
        )
        for cid in check_ids
    )


def _validation_result(
    verdict: ValidationVerdict,
    passed: bool,
    *,
    check_ids: Iterable[CheckId] | None = None,
) -> ValidationResult:
    # A PASS is fail-closed: it requires EVERY one of the nine CheckIds present, so the
    # default builds the complete portfolio. `check_ids` lets a test build an INCOMPLETE
    # portfolio to prove the completeness rule; `passed` toggles whether the checks pass.
    ids = tuple(CheckId) if check_ids is None else tuple(check_ids)
    return ValidationResult(
        artifact_type="ValidationResult",
        created_at=_TS,
        provenance_hash="0" * 64,
        hypothesis_id=HypothesisId("HYP-1"),
        experiment_spec_hash="a" * 64,
        per_check_outcomes=_check_outcomes(ids, passed=passed),
        residuals={},
        tolerances={},
        cross_simulator_comparison=None,
        reweighted_for_missing_cross_sim=False,
        overall_verdict="pass",
        input_hashes_used=(),
        verdict=verdict,
    )


def test_validation_verdict_consistent_pass_accepted() -> None:
    """PASS verdict with ALL nine checks present and passing constructs cleanly."""
    result = _validation_result(ValidationVerdict.PASS, passed=True)
    assert result.verdict is ValidationVerdict.PASS


def test_validation_verdict_inconsistent_pass_rejected() -> None:
    """A PASS verdict while a non-skipped check failed is rejected at construction."""
    with pytest.raises(ValidationError, match="inconsistent with per-check outcomes"):
        _validation_result(ValidationVerdict.PASS, passed=False)


def test_validation_verdict_incomplete_pass_rejected() -> None:
    """A PASS over an INCOMPLETE portfolio (a check missing) is rejected (fail-closed).

    Even with every PRESENT check passing, a PASS that omits any of the nine CheckIds is
    an incomplete portfolio and must be rejected at the artifact layer — the
    defense-in-depth completeness rule (alongside the portfolio's own aggregate). Drops
    PROVENANCE so eight of nine checks are present and all pass.
    """
    incomplete = [cid for cid in CheckId if cid is not CheckId.PROVENANCE]
    assert len(incomplete) == len(tuple(CheckId)) - 1
    with pytest.raises(ValidationError, match="inconsistent with per-check outcomes"):
        _validation_result(ValidationVerdict.PASS, passed=True, check_ids=incomplete)


def test_validation_result_thin_shape_skips_verdict_validator() -> None:
    """A legacy thin result (verdict=None) is unaffected by the cross-check validator."""
    thin = ValidationResult.from_fixture("typical")
    assert thin.verdict is None  # additive field defaulted
    thin.verify_self()


def test_surrogate_probe_additive_fields_default() -> None:
    """SurrogateProbeResult gains baseline_value/confidence_too_low/training_set_hash."""
    probe = SurrogateProbeResult.from_fixture("typical")
    assert probe.baseline_value is None
    assert probe.confidence_too_low is False
    assert probe.training_set_hash is None

    scored = probe.model_copy(
        update={"baseline_value": 0.02, "confidence_too_low": True, "training_set_hash": "b" * 64}
    )
    assert scored.baseline_value == 0.02
    assert scored.confidence_too_low is True
    # Additive fields are hash-transparent at their default but ARE content once
    # populated: setting them changes the hash (see core._strip_additive_defaults).
    assert scored.compute_hash() != probe.compute_hash()


def test_additive_defaults_are_hash_transparent() -> None:
    """An artifact at additive-field defaults hashes the SAME as its canonical JSON
    over the pre-additive field set — the backward-compatibility invariant.

    Proven by recomputing the hash from a payload with every additive field stripped
    and confirming it equals the live compute_hash() (which keeps them via defaults
    but drops them in the canonical serializer)."""
    import hashlib
    import json

    probe = SurrogateProbeResult.from_fixture("typical")
    payload = probe.model_dump(
        exclude={
            "provenance_hash",
            "created_at",
            "schema_version",
            "surprise_bits",
            "baseline_value",
            "confidence_too_low",
            "training_set_hash",
        },
        mode="json",
    )
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    pre_additive_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert probe.compute_hash() == pre_additive_hash == probe.provenance_hash


def test_run_report_negative_result_section() -> None:
    """RunReport.section_index carries a kind='negative_result' section (anti-p-hacking)."""
    report = RunReport.from_fixture("typical")
    assert report.section_index == ()  # additive default

    neg = ReportSection(
        section_index=6,
        kind="negative_result",
        title="Negative Result Discussion",
        anchor="sec:negative_result",
        body_md="We did not find the predicted effect.",
    )
    with_neg = report.model_copy(update={"section_index": (neg,)})
    assert with_neg.section_index[0].kind == "negative_result"
    assert with_neg.section_index[0].anchor == "sec:negative_result"


def test_feature_schema_is_dimension_ssot() -> None:
    """The canonical feature schema fixes dimension=4 with named, ordered fields."""
    assert FEATURE_SCHEMA.version == 1
    assert FEATURE_SCHEMA.dimension == 4
    assert FEATURE_SCHEMA.fields == (
        "metric_value",
        "solver_residual_norm",
        "scale",
        "seed_count",
    )
    assert FEATURE_SCHEMA.dimension == len(FEATURE_SCHEMA.fields)


def test_feature_schema_validate_vector_rejects_wrong_arity() -> None:
    """A vector of the wrong arity is rejected LOUD (the prior 3-vs-4 crash site)."""
    assert FEATURE_SCHEMA.validate_vector((1.0, 0.0, 1.0, 3.0)) == (1.0, 0.0, 1.0, 3.0)
    with pytest.raises(FeatureSchemaDimensionError, match="arity 3 != schema v1 dimension 4"):
        FEATURE_SCHEMA.validate_vector((0.5, 0.2, 0.1))


def test_feature_schema_dimension_equals_field_count() -> None:
    """Any FeatureSchema's dimension is exactly its field count (no drift)."""
    schema = FeatureSchema(version=9, fields=("a", "b"))
    assert schema.dimension == 2
