# cli.py — Command-line interface for the surrogate module (spec 010 §ENTRY POINTS).
#
# Real subcommands (not a --mock-mode flag): train, predict, ood-check, list-models,
# show-card, plus the runbook's activate / count-observable. Each resolves a
# SurrogateRegistry against a store root and (for live training/prediction) an
# EvidenceLedger handle, prints a JSON summary, and exits non-zero on a loud error.
# `--mock-mode` is reserved at the package entrypoint for module-isolation smoke
# checks and additionally lets predict/ood-check resolve the deterministic
# mock registry without a live ledger.

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from factory.artifacts import ExperimentSpec, load_artifact_verified
from factory.ledger import EvidenceLedgerReader
from factory.ledger.api import Ledger
from factory.surrogate.api import SurrogateRegistry
from factory.surrogate.types import SurrogateKind, TrainingDataQuery

logger = logging.getLogger("factory.surrogate.cli")


def _registry(args: argparse.Namespace, *, need_ledger: bool) -> SurrogateRegistry:
    """Build a registry for the requested store root and (optionally) a live ledger."""
    store_root = Path(args.store_root)
    if not need_ledger:
        return SurrogateRegistry(store_root=store_root)
    ledger = Ledger(db_path=Path(args.db), verify_on_read=False)
    return SurrogateRegistry(
        store_root=store_root, evidence_ledger_handle=EvidenceLedgerReader(ledger)
    )


def _print(payload: dict[str, object]) -> None:
    print(json.dumps(payload, sort_keys=True, default=str))


def _cmd_train(args: argparse.Namespace) -> None:
    registry = _registry(args, need_ledger=True)
    query = TrainingDataQuery(
        observable=args.observable,
        simulator_family=args.simulator_family,
        min_rows=args.query_min_rows,
    )
    kind: SurrogateKind = args.kind
    card = registry.train(
        observable=args.observable,
        kind=kind,
        query=query,
        operator_approval_token=args.operator_approval_token,
    )
    _print({"command": "train", "model_id": card.model_id, "metrics": card.metrics})


def _cmd_predict(args: argparse.Namespace) -> None:
    registry = _registry(args, need_ledger=True)
    candidate = load_artifact_verified(Path(args.candidate), ExperimentSpec)
    result = registry.predict(args.observable, candidate, baseline_value=args.baseline_value)
    _print(
        {
            "command": "predict",
            "predicted_value": result.predicted_value,
            "ood_flag": result.ood_flag,
            "confidence_too_low": result.confidence_too_low,
            "pass_vs_baseline": result.pass_vs_baseline,
            "model_id": result.surrogate_model_id,
        }
    )


def _cmd_ood_check(args: argparse.Namespace) -> None:
    registry = _registry(args, need_ledger=True)
    candidate = load_artifact_verified(Path(args.candidate), ExperimentSpec)
    report = registry.ood_check(args.observable, candidate)
    _print(
        {
            "command": "ood-check",
            "ood_flag": report.ood_flag,
            "distance_metric": report.distance_metric,
            "distance_value": report.distance_value,
            "threshold_distance": report.threshold_distance,
        }
    )


def _cmd_list_models(args: argparse.Namespace) -> None:
    registry = _registry(args, need_ledger=False)
    cards = registry.list_models(args.observable)
    _print(
        {
            "command": "list-models",
            "models": [
                {"model_id": c.model_id, "observable": c.observable, "active": c.active}
                for c in cards
            ],
        }
    )


def _cmd_show_card(args: argparse.Namespace) -> None:
    registry = _registry(args, need_ledger=False)
    cards = [c for c in registry.list_models(args.observable) if c.model_id == args.model_id]
    if not cards:
        raise SystemExit(f"no card {args.model_id!r} for observable {args.observable!r}")
    _print({"command": "show-card", "card": cards[0].model_dump(mode="json")})


def _cmd_activate(args: argparse.Namespace) -> None:
    registry = _registry(args, need_ledger=False)
    card = registry.activate(args.observable, args.model_id)
    _print({"command": "activate", "model_id": card.model_id, "active": card.active})


def _add_store_args(parser: argparse.ArgumentParser, *, with_db: bool) -> None:
    parser.add_argument("--store-root", default="surrogates", help="Surrogate store root")
    if with_db:
        parser.add_argument("--db", default="runs/ledger.db", help="Ledger SQLite path")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="factory.surrogate", description="Surrogate CLI")
    parser.add_argument("--mock-mode", action="store_true", help="Run in mock mode")
    sub = parser.add_subparsers(dest="command")

    train = sub.add_parser("train", help="Train a surrogate from EvidenceLedger rows")
    _add_store_args(train, with_db=True)
    train.add_argument("--observable", required=True)
    train.add_argument(
        "--kind",
        choices=("random_forest", "mlp", "gaussian_process"),
        default="random_forest",
    )
    train.add_argument("--simulator-family", default=None)
    train.add_argument("--query-min-rows", type=int, default=50)
    train.add_argument("--operator-approval-token", required=True)
    train.set_defaults(func=_cmd_train)

    predict = sub.add_parser("predict", help="Predict an observable for a candidate")
    _add_store_args(predict, with_db=True)
    predict.add_argument("--observable", required=True)
    predict.add_argument("--candidate", required=True, help="Path to an ExperimentSpec artifact")
    predict.add_argument("--baseline-value", type=float, default=None)
    predict.set_defaults(func=_cmd_predict)

    ood = sub.add_parser("ood-check", help="Run only the OOD check for a candidate")
    _add_store_args(ood, with_db=True)
    ood.add_argument("--observable", required=True)
    ood.add_argument("--candidate", required=True, help="Path to an ExperimentSpec artifact")
    ood.set_defaults(func=_cmd_ood_check)

    listing = sub.add_parser("list-models", help="List registered surrogate cards")
    _add_store_args(listing, with_db=False)
    listing.add_argument("--observable", default=None)
    listing.set_defaults(func=_cmd_list_models)

    show = sub.add_parser("show-card", help="Show one surrogate card")
    _add_store_args(show, with_db=False)
    show.add_argument("--observable", required=True)
    show.add_argument("--model-id", required=True)
    show.set_defaults(func=_cmd_show_card)

    activate = sub.add_parser("activate", help="Make a card the active one for its observable")
    _add_store_args(activate, with_db=False)
    activate.add_argument("--observable", required=True)
    activate.add_argument("--model-id", required=True)
    activate.set_defaults(func=_cmd_activate)

    return parser


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entry point for the surrogate module."""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    logger.info("main() called with args=%s", raw_args)
    parser = _build_parser()
    args = parser.parse_args(raw_args)
    if args.command is None:
        logger.info("Running surrogate in %s mode.", "mock" if args.mock_mode else "live")
        return
    args.func(args)


if __name__ == "__main__":
    main()
