"""GenVerResult provenance/integrity tests — the content-addressed audit chain."""

from __future__ import annotations

import pytest

from factory.artifacts import ArtifactProvenanceMismatch, HypothesisId
from factory.genver.result import GeneratedFile, GenVerOutcome, GenVerResult, StageOutcome

_SPEC_HASH = "a" * 64


def _result() -> GenVerResult:
    return GenVerResult.build(
        hypothesis_id=HypothesisId("hyp-001"),
        experiment_spec_hash=_SPEC_HASH,
        outcome=GenVerOutcome.PROMOTED,
        generated_files=(GeneratedFile.build_entry(relpath="harness.py", data=b"print(1)\n"),),
        stage_outcomes=(
            StageOutcome.build_stage(
                stage_name="run_tests:harness.py",
                passed=True,
                exit_code=0,
                isolation_level="degraded",
            ),
        ),
        iteration_count=2,
        cost_usd=0.01,
        total_tokens=120,
        sandbox_relpath="sandbox/000",
        diagnostic="ok",
        isolation_level="degraded",
    )


def test_build_stamps_self_verifying_hash() -> None:
    result = _result()
    # provenance_hash equals the recomputed content hash.
    assert result.provenance_hash == result.compute_hash()
    result.verify_self()  # does not raise


def test_default_parent_is_experiment_spec_hash() -> None:
    result = _result()
    assert result.parent_hashes == (_SPEC_HASH,)
    assert result.terminal_status == "promoted"


def test_tamper_is_detected_loudly() -> None:
    """Mutating a content field after construction is caught by verify_self()."""
    result = _result()
    tampered = result.model_copy(update={"iteration_count": 999})
    with pytest.raises(ArtifactProvenanceMismatch):
        tampered.verify_self()


def test_generated_file_binds_content_bytes() -> None:
    """The manifest entry's sha256 binds the file bytes into the result hash."""
    entry = GeneratedFile.build_entry(relpath="h.py", data=b"abc")
    import hashlib

    assert entry.sha256 == hashlib.sha256(b"abc").hexdigest()
    assert entry.size_bytes == 3
    entry.verify_self()


def test_distinct_content_yields_distinct_hash() -> None:
    """Two results differing only in a content field hash differently (content-addressed)."""
    a = _result()
    b = a.model_copy(update={"diagnostic": "different"})
    b = b.model_copy(update={"provenance_hash": b.compute_hash()})
    assert a.provenance_hash != b.provenance_hash
