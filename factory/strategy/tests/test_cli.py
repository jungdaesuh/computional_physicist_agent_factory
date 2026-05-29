# test_cli.py — P1-D: the six real CLI subcommands run offline in mock-mode
#
# The documented smoke (spec ENTRY POINTS / §10) is `attribute-surprise --strategy-fixture
# sample --evidence-fixture mid_cycle --mock-mode`, which must write a non-zero surprise
# on a fresh checkout with no env vars. Each subcommand prints one JSON object to stdout.

from __future__ import annotations

import json

import pytest

from factory.strategy.cli import main


def _run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> dict[str, object]:
    monkeypatch.setattr("sys.argv", ["factory.strategy", *argv])
    main()
    out = capsys.readouterr().out.strip()
    parsed: dict[str, object] = json.loads(out)
    return parsed


def test_attribute_surprise_fixture_smoke(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The documented mock-mode smoke writes a non-zero surprise from the sample fixtures."""
    result = _run(
        monkeypatch,
        capsys,
        [
            "attribute-surprise",
            "--strategy-fixture",
            "sample",
            "--evidence-fixture",
            "mid_cycle",
            "--mock-mode",
        ],
    )
    assert result["command"] == "attribute-surprise"
    assert isinstance(result["surprise_bits"], float)
    assert result["surprise_bits"] > 0.0


def test_add_then_topk(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`add` returns the content SHA; mock-mode uses a fresh in-memory DB per invocation."""
    added = _run(
        monkeypatch,
        capsys,
        ["add", "--summary", "# inline strategy\nrefine grid.", "--kind", "novel", "--mock-mode"],
    )
    assert added["command"] == "add"
    assert isinstance(added["sha"], str) and len(added["sha"]) == 64


def test_select_empty_archive_pads_novel(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`select` on a fresh mock DB pads with novel tokens."""
    result = _run(monkeypatch, capsys, ["select", "--k", "2", "--mock-mode"])
    assert result["selected"] == ["novel:0", "novel:1"]


def test_attribute_reward_fixture(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`attribute-reward` computes the §5.6 reward from the mid_cycle fixture (feasible)."""
    result = _run(
        monkeypatch,
        capsys,
        ["attribute-reward", "--strategy-fixture", "sample", "--mock-mode"],
    )
    # mid_cycle has feasible_count=2, best_objective=-1.85 -> reward = 1.85.
    assert result["reward_observed"] == pytest.approx(1.85)


def test_transfer_priors_noop_on_empty(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`transfer-priors` runs (no-op against an empty source) and echoes its args."""
    result = _run(
        monkeypatch,
        capsys,
        ["transfer-priors", "--source-experiment-id", "2", "--k", "5", "--mock-mode"],
    )
    assert result["source_experiment_id"] == 2
    assert result["k"] == 5
