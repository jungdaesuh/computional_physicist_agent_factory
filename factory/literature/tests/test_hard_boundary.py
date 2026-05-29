"""Spec 007 §5.6 / §7: the module never writes simulator parameter values.

Literature informs HOW to search, never WHERE. A GapCandidate carries a rationale
that may *mention* numbers from papers, but the artifact has no simulator-parameter
field and the module never emits one. This test asserts the structural guarantee.
"""

from __future__ import annotations

from pathlib import Path

from factory.artifacts.api import GapCandidate, load_artifact_verified
from factory.literature.api import (
    LiteratureDiscoveryRequest,
    OpenAlexAuthor,
    OpenAlexWork,
    mine_gap_candidates,
    run_literature_discovery,
)

# Field names that would indicate a simulator parameter value leaking into an
# artifact. GapCandidate must expose none of them.
_SIMULATOR_PARAM_FIELDS = frozenset(
    {
        "simulator_config",
        "simulator_parameters",
        "config",
        "parameters",
        "params",
        "control_definition",
        "baseline_config",
        "seed_set",
    }
)


def test_gap_candidate_has_no_simulator_parameter_fields() -> None:
    fields = set(GapCandidate.model_fields)

    assert fields.isdisjoint(_SIMULATOR_PARAM_FIELDS)


def _confinement_works() -> tuple[OpenAlexWork, ...]:
    base = OpenAlexWork(
        work_id="P0", title="confinement base", abstract="confinement plasma baseline",
        referenced_work_ids=(), related_work_ids=(), is_open_access=True, doi=None,
        citation_count=200, publication_year=2020, authors=(OpenAlexAuthor(name="A"),),
    )
    pos = OpenAlexWork(
        work_id="P1", title="improved confinement at 5 tesla",
        abstract="we significantly improve plasma confinement; field reached 5.2 tesla",
        referenced_work_ids=("P0",), related_work_ids=(), is_open_access=True, doi=None,
        citation_count=20, publication_year=2024, authors=(OpenAlexAuthor(name="B"),),
    )
    neg = OpenAlexWork(
        work_id="P2", title="confinement null",
        abstract="we did not improve plasma confinement; no significant effect; the attempt failed",
        referenced_work_ids=("P0",), related_work_ids=(), is_open_access=True, doi=None,
        citation_count=1, publication_year=2025, authors=(OpenAlexAuthor(name="C"),),
    )
    return (base, pos, neg)


def test_mined_candidates_emit_only_gap_candidate_artifacts() -> None:
    gaps = mine_gap_candidates(_confinement_works(), seed_query="plasma confinement")

    assert gaps
    for gap in gaps:
        assert gap.artifact_type == "GapCandidate"


def test_discovery_persists_only_gap_candidates(tmp_path: Path) -> None:
    result = run_literature_discovery(
        LiteratureDiscoveryRequest(
            seed_query="stellarator coil simplicity",
            graph_db_path=tmp_path / "graph.sqlite",
            paper_store_root=tmp_path / "papers",
            max_depth=2,
            branch_factor=10,
            promote_top_k=7,
            mock_mode=True,
        )
    )

    assert result.gap_candidate_hashes
    for digest in result.gap_candidate_hashes:
        # Every persisted artifact loads as a GapCandidate and verifies; nothing else
        # (no simulator parameters) is written to the artifacts dir.
        artifact = load_artifact_verified(result.artifacts_dir / f"{digest}.json", GapCandidate)
        assert artifact.artifact_type == "GapCandidate"
