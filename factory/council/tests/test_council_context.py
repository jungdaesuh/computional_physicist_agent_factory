# test_council_context.py — Typed CouncilContext boundary (spec §3)
#
# The council boundary is the typed, immutable CouncilContext envelope; the legacy
# scalar dict the spec-003 state machine passes is accepted and converted at that
# single boundary (backward-compat until W4b). Proves the parent artifact hash
# flows into the verdict's provenance edges and that both call shapes work.

from __future__ import annotations

from pathlib import Path

from factory.artifacts import CouncilId
from factory.council.api import Council, CouncilContext

_PARENT_HASH = "a" * 64


def test_from_mapping_extracts_hypothesis_id_and_parent_hash() -> None:
    """The dict adapter pulls hypothesis_id + a 64-hex parent_artifact_hash from the map."""
    ctx = CouncilContext.from_mapping(
        {"hypothesis_id": "H-1", "gate": "C1", "parent_artifact_hash": _PARENT_HASH}
    )
    assert ctx.hypothesis_id == "H-1"
    assert ctx.parent_artifact_hash == _PARENT_HASH
    # The whole mapping is preserved as the serialized parent JSON for prompts.
    assert "hypothesis_id" in ctx.serialized_parent_json
    assert "C1" in ctx.serialized_parent_json


def test_from_mapping_ignores_non_hex_parent_hash() -> None:
    """A non-64-hex parent_artifact_hash is not coerced into a provenance edge."""
    ctx = CouncilContext.from_mapping({"hypothesis_id": "H-1", "parent_artifact_hash": "nope"})
    assert ctx.parent_artifact_hash is None


def test_from_mapping_without_hypothesis_id() -> None:
    """A mapping with no hypothesis_id yields None (deliberation runs untracked)."""
    ctx = CouncilContext.from_mapping({"gap": "some gap"})
    assert ctx.hypothesis_id is None
    assert ctx.parent_artifact_hash is None


def test_dict_context_still_accepted_by_deliberate(tmp_path: Path) -> None:
    """deliberate() accepts the legacy dict (backward-compat) and completes."""
    council = Council(lineup=Council.mock_lineup(), session_dir=tmp_path, mock_mode=True)
    verdict = council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context={"hypothesis_id": "H-dict", "gate": "C1"},
    )
    assert verdict.chairman_decision in {"approve", "reject", "qualified", "no_consensus"}


def test_typed_context_parent_hash_flows_into_verdict_provenance(tmp_path: Path) -> None:
    """A typed CouncilContext's parent_artifact_hash appears in verdict.parent_hashes."""
    council = Council(lineup=Council.mock_lineup(), session_dir=tmp_path, mock_mode=True)
    ctx = CouncilContext(
        parent_artifact_type="HypothesisSpec",
        parent_artifact_hash=_PARENT_HASH,
        serialized_parent_json='{"hypothesis_id": "H-typed"}',
        hypothesis_id=None,
    )
    verdict = council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context=ctx,
    )
    assert _PARENT_HASH in verdict.parent_hashes


def test_explicit_parent_hashes_and_context_hash_are_merged(tmp_path: Path) -> None:
    """Both the explicit parent_hashes argument and the context hash are preserved."""
    council = Council(lineup=Council.mock_lineup(), session_dir=tmp_path, mock_mode=True)
    explicit = "b" * 64
    ctx = CouncilContext(
        parent_artifact_type="GapCandidate",
        parent_artifact_hash=_PARENT_HASH,
        serialized_parent_json="{}",
    )
    verdict = council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context=ctx,
        parent_hashes=[explicit],
    )
    assert explicit in verdict.parent_hashes
    assert _PARENT_HASH in verdict.parent_hashes
