"""Provenance check (spec 009 §5.9): field completeness + block assembly (ledger SSOT)."""

from __future__ import annotations

from factory.validation.checks.provenance import check_provenance

_COMPLETE: dict[str, object] = {
    "code_hash": "sha256:code",
    "env_hash": "sha256:env",
    "input_hash": "a" * 64,
    "seed": 7,
    "simulator_id": "quantum1d-schrodinger-fd",
    "expected_simulator_id": "quantum1d-schrodinger-fd",
    "simulator_version": "numpy==2.4.6,scipy==1.17.1",
    "candidate_simulator_version": "numpy==2.4.6,scipy==1.17.1",
    "container_sha": "sha256:" + "b" * 64,
    "candidate_container_sha": "sha256:" + "b" * 64,
}


def _check(**overrides: object):  # type: ignore[no-untyped-def]
    kwargs = dict(_COMPLETE)
    kwargs.update(overrides)
    return check_provenance(**kwargs)  # type: ignore[arg-type]


def test_complete_provenance_passes_and_assembles_block() -> None:
    """A fully-populated provenance set passes and yields the canonical ProvenanceBlock."""
    result = _check()
    assert result.outcome.passed is True
    assert result.provenance.code_hash == "sha256:code"
    assert result.provenance.seed == 7


def test_null_seed_fails_phase_a_seedless_forbidden() -> None:
    """A null seed (seedless run, forbidden in Phase A) fails ProvenanceIncomplete."""
    result = _check(seed=None)
    assert result.outcome.passed is False
    assert "seed" in str(result.outcome.details["missing_fields"])


def test_zero_placeholder_hash_is_rejected() -> None:
    """An all-zero placeholder hash counts as missing (not real provenance)."""
    result = _check(code_hash="0" * 64)
    assert result.outcome.passed is False
    assert "code_hash" in str(result.outcome.details["missing_fields"])


def test_simulator_id_mismatch_fails() -> None:
    """A simulator_id that does not match the experiment's fails ProvenanceIncomplete."""
    result = _check(simulator_id="some-other-sim")
    assert result.outcome.passed is False
    assert "simulator_id" in str(result.outcome.details["missing_fields"])


def test_malformed_container_sha_is_rejected() -> None:
    """A container_sha lacking the sha256: prefix is malformed and fails (W2 §2.3)."""
    result = _check(container_sha="deadbeef", candidate_container_sha="deadbeef")
    assert result.outcome.passed is False
    assert "container_sha" in str(result.outcome.details["missing_fields"])
