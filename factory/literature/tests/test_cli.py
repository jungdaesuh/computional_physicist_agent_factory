from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.literature.cli import main

_GAP_TYPES = {"structural_hole", "methodology_transfer", "contradiction", "negative_result"}


def test_literature_cli_mine_gaps_mock_mode(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    main(
        (
            "--mock-mode",
            "--graph-db",
            str(tmp_path / "graph.sqlite"),
            "--paper-store",
            str(tmp_path / "papers"),
            "mine-gaps",
            "--seed-query",
            "stellarator coil",
            "--limit",
            "10",
            "--promote-top-k",
            "7",
            "--max-depth",
            "2",
            "--branch-factor",
            "10",
        )
    )

    output = json.loads(capsys.readouterr().out)
    # Real detection over the fixture graph (two disconnected clusters + a
    # contradiction pair + a null-result paper) surfaces every gap type.
    assert set(output["gap_types"]) == _GAP_TYPES
    assert output["promoted"]
    # source_papers are promoted-only (spec §4.4): a subset of the promoted set.
    assert set(output["source_papers"]) <= set(output["promoted"])


def test_literature_cli_mine_gaps_limits_sources_to_promoted_papers(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    main(
        (
            "--mock-mode",
            "--graph-db",
            str(tmp_path / "graph.sqlite"),
            "--paper-store",
            str(tmp_path / "papers"),
            "mine-gaps",
            "--seed-query",
            "stellarator coil",
            "--limit",
            "10",
            "--promote-top-k",
            "1",
            "--max-depth",
            "2",
            "--branch-factor",
            "10",
        )
    )

    output = json.loads(capsys.readouterr().out)
    # Exactly one paper is promoted; every emitted gap's sources must be that
    # promoted Work ID only — never a non-promoted traversed paper.
    assert len(output["promoted"]) == 1
    assert set(output["source_papers"]) <= set(output["promoted"])
    assert set(output["gap_types"]) <= _GAP_TYPES


def test_literature_cli_core_subcommands_work_in_mock_mode(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph_db = tmp_path / "graph.sqlite"
    paper_store = tmp_path / "papers"
    base_args = (
        "--mock-mode",
        "--graph-db",
        str(graph_db),
        "--paper-store",
        str(paper_store),
    )

    main((*base_args, "seed-search", "--query", "quasi isodynamic bayesian", "--limit", "1"))
    seed_output = json.loads(capsys.readouterr().out)
    assert seed_output["work_ids"] == ["W-MOCK-ROOT"]

    main(
        (
            *base_args,
            "traverse",
            "--seed-ids",
            "W-MOCK-ROOT,W-MOCK-B1",
            "--max-depth",
            "2",
            "--branch-factor",
            "10",
        )
    )
    traverse_output = json.loads(capsys.readouterr().out)
    # Traversal from both cluster seeds reaches both clusters.
    assert {"W-MOCK-ROOT", "W-MOCK-A2", "W-MOCK-B1", "W-MOCK-B2"} <= set(
        traverse_output["work_ids"]
    )

    main(
        (
            *base_args,
            "rank",
            "--seed-ids",
            "W-MOCK-ROOT,W-MOCK-B1",
            "--max-depth",
            "2",
            "--branch-factor",
            "10",
        )
    )
    rank_output = json.loads(capsys.readouterr().out)
    # The ranker returns every traversed work exactly once (a permutation).
    assert set(rank_output["work_ids"]) == set(traverse_output["work_ids"])
    assert len(rank_output["work_ids"]) == len(traverse_output["work_ids"])

    main((*base_args, "promote", "--work-ids", "W-MOCK-ROOT"))
    promote_output = json.loads(capsys.readouterr().out)
    assert promote_output == {"promoted": ["W-MOCK-ROOT"]}
    assert (paper_store / "W-MOCK-ROOT" / "work.json").is_file()
    assert (paper_store / "W-MOCK-ROOT" / "evidence.json").is_file()

    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    monkeypatch.delenv("OPENALEX_EMAIL", raising=False)
    main(("--graph-db", str(graph_db), "show-graph"))
    show_output = json.loads(capsys.readouterr().out)
    assert show_output["works"] >= 1
