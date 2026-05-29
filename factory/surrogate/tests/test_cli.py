"""Tests for the surrogate CLI subcommands (spec 010 §ENTRY POINTS).

Assert the parser exposes the real subcommands and that the store-only commands
(list-models, show-card, activate) operate on a registry-trained store via main().
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.surrogate.api import SurrogateRegistry
from factory.surrogate.cli import _build_parser, main
from factory.surrogate.tests.conftest import StubLedgerReader, make_ledger_rows
from factory.surrogate.types import TrainingDataQuery

_TOKEN = "operator-approved-2026"


def test_parser_exposes_all_subcommands() -> None:
    parser = _build_parser()
    actions = [a for a in parser._actions if a.dest == "command"]
    assert actions, "expected a subcommand group"
    choices = set(actions[0].choices)  # type: ignore[arg-type]
    assert {"train", "predict", "ood-check", "list-models", "show-card", "activate"} <= choices


def _train_store(tmp_path: Path) -> tuple[str, Path]:
    store_root = tmp_path / "surrogates"
    reader = StubLedgerReader(make_ledger_rows(60))
    registry = SurrogateRegistry(store_root=store_root, evidence_ledger_handle=reader)
    card = registry.train(
        observable="iota",
        kind="random_forest",
        query=TrainingDataQuery(observable="iota", min_rows=50),
        operator_approval_token=_TOKEN,
    )
    return card.model_id, store_root


def test_list_models_and_activate_via_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    model_id, store_root = _train_store(tmp_path)

    main(["list-models", "--store-root", str(store_root), "--observable", "iota"])
    listing = json.loads(capsys.readouterr().out)
    assert listing["command"] == "list-models"
    assert listing["models"][0]["model_id"] == model_id
    assert listing["models"][0]["active"] is False

    main(
        [
            "activate",
            "--store-root",
            str(store_root),
            "--observable",
            "iota",
            "--model-id",
            model_id,
        ]
    )
    activated = json.loads(capsys.readouterr().out)
    assert activated["active"] is True


def test_show_card_via_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    model_id, store_root = _train_store(tmp_path)
    main(
        [
            "show-card",
            "--store-root",
            str(store_root),
            "--observable",
            "iota",
            "--model-id",
            model_id,
        ]
    )
    shown = json.loads(capsys.readouterr().out)
    assert shown["card"]["model_id"] == model_id
    assert shown["card"]["surrogate_kind"] == "random_forest"
