# test_parent_chains.py — verify-chain provenance walker (spec 002 §5.4, TODO 657)
#
# Proves the real chain walker: a self-consistent multi-level lineage verifies
# GREEN, and every integrity break (tampered content hash, dangling parent link,
# unknown hypothesis) fails LOUD. Replaces the prior hardcoded-PASS placeholder.

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from factory.artifacts.api import (
    ControlDefinition,
    CouncilId,
    CouncilVerdict,
    EvidenceLedgerEntry,
    EvidenceResult,
    ExperimentSpec,
    GapCandidate,
    GapType,
    HypothesisSpec,
    ProvenanceBlock,
    SimulatorId,
    UncertaintyBlock,
    ValidationResult,
    write_artifact_atomic,
)
from factory.artifacts.cli import (
    _index_run_artifacts,
    cmd_verify_chain,
    get_artifact_class,
    verify_chain,
)
from factory.artifacts.core import (
    ArtifactProvenanceMismatch,
    ArtifactValidationError,
    HypothesisId,
    _ArtifactBase,
)
from factory.artifacts.persist import load_artifact_verified

_TS = datetime(2026, 5, 23, 12, 0, 0, tzinfo=UTC)


def _sealed[T: _ArtifactBase](artifact: T) -> T:
    """Return a copy whose provenance_hash equals its own content hash."""
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _build_chain(artifacts_dir: Path, hypothesis_id: str) -> dict[str, str]:
    """Persist a real GapCandidate→HypothesisSpec→ExperimentSpec→ValidationResult chain.

    Each artifact's parent_hashes point at the prior link's true content hash, so
    the walk resolves end-to-end. Returns the type→hash map for assertions.
    """
    gap = _sealed(
        GapCandidate(
            artifact_type="GapCandidate",
            created_at=_TS,
            provenance_hash="0" * 64,
            gap_type=GapType.STRUCTURAL_HOLE,
            rationale="hole",
            source_papers=("W1",),
            confidence=0.8,
            seed_query="q",
        )
    )
    hyp = _sealed(
        HypothesisSpec(
            artifact_type="HypothesisSpec",
            created_at=_TS,
            provenance_hash="0" * 64,
            parent_hashes=(gap.provenance_hash,),
            hypothesis_id=HypothesisId(hypothesis_id),
            parent_gap_hash=gap.provenance_hash,
            if_then="if x then y",
            measurable_metric="m",
            expected_effect_size=-0.2,
            expected_effect_unit="frac",
            confidence_interval=(-0.3, -0.1),
            kill_criteria=("m > 1",),
            pre_registered_metric="m",
        )
    )
    exp = _sealed(
        ExperimentSpec(
            artifact_type="ExperimentSpec",
            created_at=_TS,
            provenance_hash="0" * 64,
            parent_hashes=(hyp.provenance_hash,),
            hypothesis_id=HypothesisId(hypothesis_id),
            simulator_id=SimulatorId("desc"),
            control_definition=ControlDefinition(
                baseline_simulator_id=SimulatorId("desc"), baseline_config={"scale": 1}
            ),
            fidelity_ladder=(),
            seed_set=(1, 2, 3),
            success_metric="m",
            kill_criteria=("m > 1",),
        )
    )
    val = _sealed(
        ValidationResult(
            artifact_type="ValidationResult",
            created_at=_TS,
            provenance_hash="0" * 64,
            parent_hashes=(exp.provenance_hash,),
            hypothesis_id=HypothesisId(hypothesis_id),
            experiment_spec_hash=exp.provenance_hash,
            per_check_outcomes=(),
            residuals={},
            tolerances={},
            cross_simulator_comparison=None,
            reweighted_for_missing_cross_sim=False,
            overall_verdict="pass",
            input_hashes_used=(exp.provenance_hash,),
        )
    )
    for art in (gap, hyp, exp, val):
        write_artifact_atomic(artifacts_dir, art)
    return {
        "GapCandidate": gap.provenance_hash,
        "HypothesisSpec": hyp.provenance_hash,
        "ExperimentSpec": exp.provenance_hash,
        "ValidationResult": val.provenance_hash,
    }


def test_verify_chain_walks_full_lineage(tmp_path: Path) -> None:
    """A complete, self-consistent chain verifies every hash + parent link."""
    artifacts_dir = tmp_path / "cycle-1" / "artifacts"
    hashes = _build_chain(artifacts_dir, "HYP-CHAIN")

    report = verify_chain(tmp_path, "HYP-CHAIN")

    # All four content hashes were re-verified, across all four artifact types.
    assert set(report.verified_hashes) == set(hashes.values())
    assert report.artifact_types == (
        "ExperimentSpec",
        "GapCandidate",
        "HypothesisSpec",
        "ValidationResult",
    )


def test_verify_chain_cli_returns_zero_on_intact_chain(tmp_path: Path) -> None:
    """The CLI command exits 0 when the chain is intact."""
    _build_chain(tmp_path / "cycle-1" / "artifacts", "HYP-CHAIN")
    assert cmd_verify_chain("HYP-CHAIN", str(tmp_path)) == 0


def test_verify_chain_fails_loud_on_tampered_content(tmp_path: Path) -> None:
    """Editing an artifact's bytes (stale hash retained) breaks the walk LOUD."""
    artifacts_dir = tmp_path / "cycle-1" / "artifacts"
    hashes = _build_chain(artifacts_dir, "HYP-CHAIN")

    hyp_path = artifacts_dir / f"{hashes['HypothesisSpec']}.json"
    hyp_path.write_text(hyp_path.read_text().replace('"if x then y"', '"TAMPERED"'))

    with pytest.raises(ArtifactProvenanceMismatch):
        verify_chain(tmp_path, "HYP-CHAIN")


def test_verify_chain_fails_loud_on_dangling_parent(tmp_path: Path) -> None:
    """A parent hash with no backing artifact is a broken chain, raised LOUD."""
    artifacts_dir = tmp_path / "cycle-1" / "artifacts"
    hashes = _build_chain(artifacts_dir, "HYP-CHAIN")

    # Delete the GapCandidate so the HypothesisSpec's parent link dangles.
    (artifacts_dir / f"{hashes['GapCandidate']}.json").unlink()

    with pytest.raises(ArtifactValidationError, match="Dangling provenance link"):
        verify_chain(tmp_path, "HYP-CHAIN")


def test_verify_chain_fails_loud_on_unknown_hypothesis(tmp_path: Path) -> None:
    """No artifacts for the hypothesis is a loud failure, not a vacuous PASS."""
    _build_chain(tmp_path / "cycle-1" / "artifacts", "HYP-CHAIN")
    with pytest.raises(ArtifactValidationError, match="No artifacts found"):
        verify_chain(tmp_path, "HYP-MISSING")


def test_verify_chain_rejects_index_corruption(tmp_path: Path) -> None:
    """A file whose declared provenance_hash != its filename is index corruption."""
    artifacts_dir = tmp_path / "cycle-1" / "artifacts"
    hashes = _build_chain(artifacts_dir, "HYP-CHAIN")

    # Rename a genuine artifact so filename stem no longer equals its content hash.
    src = artifacts_dir / f"{hashes['ValidationResult']}.json"
    src.rename(artifacts_dir / f"{'f' * 64}.json")

    with pytest.raises(ArtifactValidationError, match="Index corruption"):
        verify_chain(tmp_path, "HYP-CHAIN")


# --------------------------------------------------------------------------
# Typed-provenance-edge coverage (DEFECT 1): the chain walker must follow
# EVERY ArtifactHash edge, not only parent_hashes. These build a chain where
# the CouncilVerdict and ExperimentSpec are reachable ONLY through typed edges
# (council_verdict_hashes / experiment_spec_hash) and NOT via parent_hashes —
# the exact topology under which the old parent_hashes-only walker returned a
# false PASS for a tampered referenced artifact.
# --------------------------------------------------------------------------


def _build_typed_edge_chain(artifacts_dir: Path, hypothesis_id: str) -> dict[str, str]:
    """Persist a chain whose links ride TYPED hash edges, not ``parent_hashes``.

    Topology (→ = provenance edge):
      EvidenceLedgerEntry --council_verdict_hashes--> CouncilVerdict
      ValidationResult     --experiment_spec_hash-->  ExperimentSpec

    Both the EvidenceLedgerEntry and the ValidationResult carry the hypothesis_id
    (they seed the walk), but they leave ``parent_hashes`` EMPTY so the CouncilVerdict
    and ExperimentSpec are reachable *only* through the typed edges. Returns the
    type→hash map for assertions.
    """
    council = _sealed(
        CouncilVerdict(
            artifact_type="CouncilVerdict",
            created_at=_TS,
            provenance_hash="0" * 64,
            council_id=CouncilId.C1_WORTHINESS,
            question="Is it worthy?",
            model_lineup=("openai/gpt-5.5",),
            persona_assignment={},
            chairman_model="openai/gpt-5.5",
            majority_view="worthy",
            preserved_dissents=(),
            chairman_decision="approve",
            total_cost_usd=0.1,
            wall_clock_seconds=1.0,
            session_id="s-1",
        )
    )
    exp = _sealed(
        ExperimentSpec(
            artifact_type="ExperimentSpec",
            created_at=_TS,
            provenance_hash="0" * 64,
            hypothesis_id=HypothesisId(hypothesis_id),
            simulator_id=SimulatorId("desc"),
            control_definition=ControlDefinition(
                baseline_simulator_id=SimulatorId("desc"), baseline_config={"scale": 1}
            ),
            fidelity_ladder=(),
            seed_set=(1,),
            success_metric="m",
            kill_criteria=("m > 1",),
        )
    )
    # Reachable ONLY via council_verdict_hashes (parent_hashes left empty).
    ledger = _sealed(
        EvidenceLedgerEntry(
            artifact_type="EvidenceLedgerEntry",
            created_at=_TS,
            provenance_hash="0" * 64,
            hypothesis_id=HypothesisId(hypothesis_id),
            result=EvidenceResult.PASSED,
            terminal_state="terminate_published_internal",
            provenance=ProvenanceBlock(
                code_hash="c",
                env_hash="e",
                input_hash="a" * 64,
                seed=1,
                simulator_id=SimulatorId("desc"),
                simulator_version="v1",
                container_sha="s",
            ),
            uncertainty=UncertaintyBlock(
                metric_name="m",
                point_estimate=1.0,
                ci_lower=0.0,
                ci_upper=2.0,
                ci_method="t_interval",
                n_seeds=3,
            ),
            relitigate_if=(),
            council_verdict_hashes=(council.provenance_hash,),
            run_report_hash=None,
        )
    )
    # Reachable ONLY via experiment_spec_hash (parent_hashes left empty).
    val = _sealed(
        ValidationResult(
            artifact_type="ValidationResult",
            created_at=_TS,
            provenance_hash="0" * 64,
            hypothesis_id=HypothesisId(hypothesis_id),
            experiment_spec_hash=exp.provenance_hash,
            per_check_outcomes=(),
            residuals={},
            tolerances={},
            cross_simulator_comparison=None,
            reweighted_for_missing_cross_sim=False,
            overall_verdict="pass",
            input_hashes_used=(),
        )
    )
    for art in (council, exp, ledger, val):
        write_artifact_atomic(artifacts_dir, art)
    return {
        "CouncilVerdict": council.provenance_hash,
        "ExperimentSpec": exp.provenance_hash,
        "EvidenceLedgerEntry": ledger.provenance_hash,
        "ValidationResult": val.provenance_hash,
    }


def test_verify_chain_walks_typed_edges_not_just_parents(tmp_path: Path) -> None:
    """Artifacts linked only via typed hash edges are reached, loaded, and verified.

    Proves the walk follows council_verdict_hashes + experiment_spec_hash even though
    neither referenced artifact appears in any parent_hashes — the coverage the old
    parent_hashes-only walker lacked.
    """
    artifacts_dir = tmp_path / "cycle-1" / "artifacts"
    hashes = _build_typed_edge_chain(artifacts_dir, "HYP-TYPED")

    report = verify_chain(tmp_path, "HYP-TYPED")

    # Every artifact — including the two reachable only through typed edges — verified.
    assert set(report.verified_hashes) == set(hashes.values())
    assert "CouncilVerdict" in report.artifact_types
    assert "ExperimentSpec" in report.artifact_types


def test_verify_chain_fails_loud_on_tampered_council_verdict(tmp_path: Path) -> None:
    """Tampering a CouncilVerdict reached via council_verdict_hashes fails LOUD.

    This is the proven false-assurance defect: flip chairman_decision approve→reject
    while leaving the stale provenance_hash in place. The CouncilVerdict is reachable
    ONLY through the typed edge, so the OLD parent_hashes-only walker never loaded it
    and returned PASS; the typed-edge walk loads + re-hashes it and raises.
    """
    artifacts_dir = tmp_path / "cycle-1" / "artifacts"
    hashes = _build_typed_edge_chain(artifacts_dir, "HYP-TYPED")

    cv_path = artifacts_dir / f"{hashes['CouncilVerdict']}.json"
    cv_path.write_text(cv_path.read_text().replace('"approve"', '"reject"'))

    with pytest.raises(ArtifactProvenanceMismatch):
        verify_chain(tmp_path, "HYP-TYPED")


def test_verify_chain_fails_loud_on_tampered_experiment_spec(tmp_path: Path) -> None:
    """Tampering an ExperimentSpec reached via experiment_spec_hash fails LOUD."""
    artifacts_dir = tmp_path / "cycle-1" / "artifacts"
    hashes = _build_typed_edge_chain(artifacts_dir, "HYP-TYPED")

    exp_path = artifacts_dir / f"{hashes['ExperimentSpec']}.json"
    exp_path.write_text(
        exp_path.read_text().replace('"success_metric": "m"', '"success_metric": "X"')
    )

    with pytest.raises(ArtifactProvenanceMismatch):
        verify_chain(tmp_path, "HYP-TYPED")


def test_old_parent_only_walk_would_have_missed_typed_edge_tamper(tmp_path: Path) -> None:
    """Regression guard pinning the OLD behavior the fix corrects.

    Reconstructs the legacy walk (BFS over parent_hashes ONLY) over the same on-disk
    chain with the CouncilVerdict tampered, and asserts it returns a vacuous PASS that
    NEVER loads the tampered verdict — the false assurance. The real verify_chain over
    the identical bytes raises (asserted above), so this proves the new test exercises
    the new code path rather than passing for an unrelated reason.
    """
    artifacts_dir = tmp_path / "cycle-1" / "artifacts"
    hashes = _build_typed_edge_chain(artifacts_dir, "HYP-TYPED")
    cv_path = artifacts_dir / f"{hashes['CouncilVerdict']}.json"
    cv_path.write_text(cv_path.read_text().replace('"approve"', '"reject"'))

    index = _index_run_artifacts(tmp_path)
    seeds = [a.provenance_hash for a in index.values() if a.hypothesis_id == "HYP-TYPED"]
    loaded: list[str] = []
    queue: list[str] = list(seeds)
    visited: set[str] = set()
    while queue:
        digest = queue.pop()
        if digest in visited:
            continue
        visited.add(digest)
        entry = index[digest]  # legacy walk: parents always resolved in this chain
        artifact = load_artifact_verified(entry.path, get_artifact_class(entry.artifact_type))
        loaded.append(digest)
        queue.extend(p for p in artifact.parent_hashes if p not in visited)

    # The tampered CouncilVerdict is reachable only via a typed edge, so the legacy
    # parent_hashes-only walk never loads it: a silent, false PASS.
    assert hashes["CouncilVerdict"] not in loaded


# --------------------------------------------------------------------------
# Content-digest exclusion (DEFECT D3): an ``ArtifactHash`` field is a provenance
# EDGE that must resolve to a persisted artifact; a ``ContentDigest`` field is an
# internal fingerprint that must NOT be walked. A REAL ValidationResult populates
# three ContentDigest fields (candidate_hash / inputs_hash / portfolio_config_hash)
# that are NOT persisted artifacts — verify-chain must walk the chain WITHOUT
# treating them as dangling edges, while STILL catching a tampered true-edge parent.
# --------------------------------------------------------------------------

# Content digests that intentionally resolve to NO persisted artifact: if these were
# (mis)classified as provenance edges, the walk would raise "Dangling provenance link".
_UNPERSISTED_CANDIDATE_DIGEST = "a" * 64
_UNPERSISTED_INPUTS_DIGEST = "b" * 64
_UNPERSISTED_CONFIG_DIGEST = "c" * 64


def _build_chain_with_populated_digests(artifacts_dir: Path, hypothesis_id: str) -> dict[str, str]:
    """Persist a real GapCandidate→HypothesisSpec→ExperimentSpec→ValidationResult chain
    whose terminal ValidationResult populates ALL of its content-digest fields.

    The ValidationResult mirrors what ``factory.validation.run_portfolio`` emits: real
    provenance EDGES (``parent_hashes``, ``experiment_spec_hash``, ``hypothesis_hash``,
    ``input_hashes_used``) that resolve to the persisted ExperimentSpec/HypothesisSpec,
    PLUS three content digests (``candidate_hash``/``inputs_hash``/``portfolio_config_
    hash``) that are NOT persisted artifacts. Returns the type→hash map for assertions.
    """
    gap = _sealed(
        GapCandidate(
            artifact_type="GapCandidate",
            created_at=_TS,
            provenance_hash="0" * 64,
            gap_type=GapType.STRUCTURAL_HOLE,
            rationale="hole",
            source_papers=("W1",),
            confidence=0.8,
            seed_query="q",
        )
    )
    hyp = _sealed(
        HypothesisSpec(
            artifact_type="HypothesisSpec",
            created_at=_TS,
            provenance_hash="0" * 64,
            parent_hashes=(gap.provenance_hash,),
            hypothesis_id=HypothesisId(hypothesis_id),
            parent_gap_hash=gap.provenance_hash,
            if_then="if x then y",
            measurable_metric="m",
            expected_effect_size=-0.2,
            expected_effect_unit="frac",
            confidence_interval=(-0.3, -0.1),
            kill_criteria=("m > 1",),
            pre_registered_metric="m",
        )
    )
    exp = _sealed(
        ExperimentSpec(
            artifact_type="ExperimentSpec",
            created_at=_TS,
            provenance_hash="0" * 64,
            parent_hashes=(hyp.provenance_hash,),
            hypothesis_id=HypothesisId(hypothesis_id),
            simulator_id=SimulatorId("desc"),
            control_definition=ControlDefinition(
                baseline_simulator_id=SimulatorId("desc"), baseline_config={"scale": 1}
            ),
            fidelity_ladder=(),
            seed_set=(1, 2, 3),
            success_metric="m",
            kill_criteria=("m > 1",),
        )
    )
    val = _sealed(
        ValidationResult(
            artifact_type="ValidationResult",
            created_at=_TS,
            provenance_hash="0" * 64,
            parent_hashes=(exp.provenance_hash, hyp.provenance_hash),
            hypothesis_id=HypothesisId(hypothesis_id),
            experiment_spec_hash=exp.provenance_hash,
            per_check_outcomes=(),
            residuals={},
            tolerances={},
            cross_simulator_comparison=None,
            reweighted_for_missing_cross_sim=False,
            overall_verdict="pass",
            input_hashes_used=(exp.provenance_hash, hyp.provenance_hash),
            # Real provenance EDGE: resolves to the persisted HypothesisSpec.
            hypothesis_hash=hyp.provenance_hash,
            # Content DIGESTS: internal fingerprints, NOT persisted artifacts.
            candidate_hash=_UNPERSISTED_CANDIDATE_DIGEST,
            inputs_hash=_UNPERSISTED_INPUTS_DIGEST,
            portfolio_config_hash=_UNPERSISTED_CONFIG_DIGEST,
        )
    )
    for art in (gap, hyp, exp, val):
        write_artifact_atomic(artifacts_dir, art)
    return {
        "GapCandidate": gap.provenance_hash,
        "HypothesisSpec": hyp.provenance_hash,
        "ExperimentSpec": exp.provenance_hash,
        "ValidationResult": val.provenance_hash,
    }


def test_validation_content_digests_excluded_from_edges() -> None:
    """A ValidationResult's content-digest fields are not returned as provenance edges.

    ``provenance_edge_hashes()`` returns the true artifact references (experiment_spec_
    hash / hypothesis_hash / input_hashes_used / parent_hashes) and EXCLUDES the three
    content digests, so a populated digest never becomes a graph edge to walk.
    """
    val = _sealed(
        ValidationResult(
            artifact_type="ValidationResult",
            created_at=_TS,
            provenance_hash="0" * 64,
            parent_hashes=("d" * 64,),
            hypothesis_id=HypothesisId("HYP-D"),
            experiment_spec_hash="e" * 64,
            per_check_outcomes=(),
            residuals={},
            tolerances={},
            cross_simulator_comparison=None,
            reweighted_for_missing_cross_sim=False,
            overall_verdict="pass",
            input_hashes_used=("f" * 64,),
            hypothesis_hash="9" * 64,
            candidate_hash=_UNPERSISTED_CANDIDATE_DIGEST,
            inputs_hash=_UNPERSISTED_INPUTS_DIGEST,
            portfolio_config_hash=_UNPERSISTED_CONFIG_DIGEST,
        )
    )
    edges = val.provenance_edge_hashes()
    # True edges are present...
    assert {"d" * 64, "e" * 64, "f" * 64, "9" * 64} <= edges
    # ...and every content digest is excluded.
    assert _UNPERSISTED_CANDIDATE_DIGEST not in edges
    assert _UNPERSISTED_INPUTS_DIGEST not in edges
    assert _UNPERSISTED_CONFIG_DIGEST not in edges


def test_verify_chain_passes_over_real_validation_with_populated_digests(tmp_path: Path) -> None:
    """verify-chain PASSES a real lineage whose ValidationResult has populated digests.

    THE D3 PROOF: the terminal ValidationResult carries candidate_hash / inputs_hash /
    portfolio_config_hash — none of which is a persisted artifact — yet the walk
    completes because those fields are ContentDigests (excluded from the graph), while
    every true edge (parent_hashes, experiment_spec_hash, hypothesis_hash,
    input_hashes_used) resolves. Before the fix this raised "Dangling provenance link".
    """
    artifacts_dir = tmp_path / "cycle-1" / "artifacts"
    hashes = _build_chain_with_populated_digests(artifacts_dir, "HYP-DIGEST")

    report = verify_chain(tmp_path, "HYP-DIGEST")

    # All four real artifacts verified; the three content digests added NO graph nodes.
    assert set(report.verified_hashes) == set(hashes.values())
    assert report.artifact_types == (
        "ExperimentSpec",
        "GapCandidate",
        "HypothesisSpec",
        "ValidationResult",
    )


def test_verify_chain_fails_loud_on_tampered_parent_despite_populated_digests(
    tmp_path: Path,
) -> None:
    """A tampered true-edge parent is still caught LOUD when content digests are present.

    Tampering the ExperimentSpec (reached via the ``experiment_spec_hash`` edge) leaves
    its stale provenance_hash in place; the walk loads + re-hashes it and raises. This
    proves excluding the content digests did NOT weaken edge-tamper detection: the real
    artifact-reference edges are still walked and verified.
    """
    artifacts_dir = tmp_path / "cycle-1" / "artifacts"
    hashes = _build_chain_with_populated_digests(artifacts_dir, "HYP-DIGEST")

    exp_path = artifacts_dir / f"{hashes['ExperimentSpec']}.json"
    tampered = exp_path.read_text().replace('"success_metric": "m"', '"success_metric": "X"')
    assert tampered != exp_path.read_text(), "tamper target must exist in the persisted JSON"
    exp_path.write_text(tampered)

    with pytest.raises(ArtifactProvenanceMismatch):
        verify_chain(tmp_path, "HYP-DIGEST")
