# cli.py — Command Line Interface for the Strategy Archive (spec 016 §3 / §10)
#
# Six real subcommands over a live StrategyArchive, reachable as
# `python -m factory.strategy <subcommand>`:
#   add               — author a strategy from --summary / --summary-file
#   select            — select_lineages(k)
#   attribute-surprise— Bayesian-surprise attribution (mock-mode wires MockGuideLLM)
#   attribute-reward  — reward/EMA attribution from a StrategyCycleEvidence
#   top-k             — top-K productive strategies
#   transfer-priors   — cross-run prior transfer from a sibling experiment id
#
# Mock-mode (`--mock-mode`) wires MockGuideLLM and an in-memory DB so every subcommand
# runs offline in CI with no env vars and no external services. Each subcommand prints a
# single JSON object to stdout so the CLI is scriptable.

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from factory.artifacts.core import CycleId
from factory.artifacts.strategies import (
    ConstraintOvershootStats,
    StrategyCycleEvidence,
    StrategyKind,
)
from factory.strategy.archive import MockGuideLLM, StrategyArchive
from factory.strategy.beliefs import GuideLLM
from factory.strategy.strategy_config import StrategyArchiveConfig

logger = logging.getLogger("factory.strategy.cli")

_FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures"
_ZERO_HASH = "0" * 64


def _build_archive(args: argparse.Namespace, *, guide_llm: GuideLLM | None) -> StrategyArchive:
    """Open the requested SQLite DB (`:memory:` in mock-mode) and construct the archive."""
    db_path = ":memory:" if args.mock_mode else args.db
    conn = sqlite3.connect(db_path)
    return StrategyArchive(
        config=StrategyArchiveConfig(),
        conn=conn,
        guide_llm=guide_llm,
        experiment_id=args.experiment_id,
        problem_id=args.problem_id,
    )


def _load_summary(args: argparse.Namespace) -> str:
    """Resolve the strategy summary_md from --summary, --summary-file, or --strategy-fixture."""
    if args.summary is not None:
        return str(args.summary)
    if args.summary_file is not None:
        return Path(args.summary_file).read_text(encoding="utf-8")
    return (_FIXTURE_ROOT / "strategies" / f"{args.strategy_fixture}.md").read_text(
        encoding="utf-8"
    )


def _load_evidence(args: argparse.Namespace, strategy_sha: str) -> StrategyCycleEvidence:
    """Load a StrategyCycleEvidence fixture and bind it to `strategy_sha` and the cycle id."""
    raw = json.loads(
        (_FIXTURE_ROOT / "evidence" / f"{args.evidence_fixture}.json").read_text(encoding="utf-8")
    )
    overshoots = {
        name: ConstraintOvershootStats.model_validate(stats)
        for name, stats in raw.get("constraint_overshoots", {}).items()
    }
    evidence = StrategyCycleEvidence(
        artifact_type="strategy_cycle_evidence",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        strategy_sha=strategy_sha,
        cycle_id=CycleId(args.cycle_id),
        best_objective=raw.get("best_objective"),
        best_feasibility_distance=raw.get("best_feasibility_distance"),
        feasible_count=int(raw["feasible_count"]),
        constraint_overshoots=overshoots,
    )
    return evidence.model_copy(update={"provenance_hash": evidence.compute_hash()})


def _cmd_add(args: argparse.Namespace) -> dict[str, object]:
    archive = _build_archive(args, guide_llm=None)
    sha = archive.add_strategy(_load_summary(args), tuple(args.parent), StrategyKind(args.kind))
    return {"command": "add", "sha": sha, "kind": args.kind}


def _cmd_select(args: argparse.Namespace) -> dict[str, object]:
    archive = _build_archive(args, guide_llm=None)
    return {"command": "select", "k": args.k, "selected": archive.select_lineages(args.k)}


def _cmd_attribute_surprise(args: argparse.Namespace) -> dict[str, object]:
    guide_llm: GuideLLM | None = MockGuideLLM() if args.mock_mode else None
    archive = _build_archive(args, guide_llm=guide_llm)
    summary_md = _load_summary(args)
    sha = archive.add_strategy(summary_md, (), StrategyKind.NOVEL)
    evidence = _load_evidence(args, sha)
    surprise_bits = asyncio.run(archive.attribute_surprise(sha, evidence))
    return {
        "command": "attribute-surprise",
        "sha": sha,
        "surprise_bits": surprise_bits,
        "polarity_gated": surprise_bits == 0.0,
    }


def _cmd_attribute_reward(args: argparse.Namespace) -> dict[str, object]:
    archive = _build_archive(args, guide_llm=None)
    summary_md = _load_summary(args)
    sha = archive.add_strategy(summary_md, (), StrategyKind.NOVEL)
    evidence = _load_evidence(args, sha)
    reward = archive.attribute_reward(sha, evidence)
    return {"command": "attribute-reward", "sha": sha, "reward_observed": reward}


def _cmd_top_k(args: argparse.Namespace) -> dict[str, object]:
    archive = _build_archive(args, guide_llm=None)
    rows = archive.top_k(args.k)
    return {
        "command": "top-k",
        "k": args.k,
        "strategies": [
            {"sha": s.sha, "reward_ema": s.reward_ema, "feasible_count": s.feasible_count}
            for s in rows
        ],
    }


def _cmd_transfer_priors(args: argparse.Namespace) -> dict[str, object]:
    archive = _build_archive(args, guide_llm=None)
    archive.transfer_priors_from(args.source_experiment_id, args.k)
    return {
        "command": "transfer-priors",
        "source_experiment_id": args.source_experiment_id,
        "k": args.k,
    }


def _add_common(sub: argparse.ArgumentParser) -> None:
    """Register the flags shared by every subcommand."""
    sub.add_argument("--mock-mode", action="store_true", help="Use MockGuideLLM + in-memory DB")
    sub.add_argument("--db", default="runs/strategy.db", help="SQLite DB path (live mode)")
    sub.add_argument("--experiment-id", type=int, default=1)
    sub.add_argument("--problem-id", default="cli")


def _add_summary_flags(sub: argparse.ArgumentParser) -> None:
    """Register the mutually-exclusive strategy-summary source flags."""
    sub.add_argument("--summary", default=None, help="Inline strategy summary_md")
    sub.add_argument("--summary-file", default=None, help="Path to a strategy summary_md file")
    sub.add_argument(
        "--strategy-fixture", default="sample", help="Fixture name under fixtures/strategies"
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="factory.strategy", description="Strategy Archive CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_add = subparsers.add_parser("add", help="Author a strategy node")
    _add_common(p_add)
    _add_summary_flags(p_add)
    p_add.add_argument("--kind", choices=[k.value for k in StrategyKind], default="novel")
    p_add.add_argument("--parent", action="append", default=[], help="Parent SHA (repeatable)")
    p_add.set_defaults(func=_cmd_add)

    p_select = subparsers.add_parser("select", help="Select K parent lineages")
    _add_common(p_select)
    p_select.add_argument("--k", type=int, default=1)
    p_select.set_defaults(func=_cmd_select)

    p_surprise = subparsers.add_parser("attribute-surprise", help="Attribute Bayesian surprise")
    _add_common(p_surprise)
    _add_summary_flags(p_surprise)
    p_surprise.add_argument("--evidence-fixture", default="mid_cycle")
    p_surprise.add_argument("--cycle-id", default="cycle-cli")
    p_surprise.set_defaults(func=_cmd_attribute_surprise)

    p_reward = subparsers.add_parser("attribute-reward", help="Attribute reward / EMAs")
    _add_common(p_reward)
    _add_summary_flags(p_reward)
    p_reward.add_argument("--evidence-fixture", default="mid_cycle")
    p_reward.add_argument("--cycle-id", default="cycle-cli")
    p_reward.set_defaults(func=_cmd_attribute_reward)

    p_topk = subparsers.add_parser("top-k", help="Top-K productive strategies")
    _add_common(p_topk)
    p_topk.add_argument("--k", type=int, default=5)
    p_topk.set_defaults(func=_cmd_top_k)

    p_transfer = subparsers.add_parser("transfer-priors", help="Transfer priors from a sibling")
    _add_common(p_transfer)
    p_transfer.add_argument("--source-experiment-id", type=int, required=True)
    p_transfer.add_argument("--k", type=int, default=8)
    p_transfer.set_defaults(func=_cmd_transfer_priors)

    return parser


def main() -> None:
    """CLI entry point for the strategy module."""
    logger.info("main() called with args=%s", sys.argv[1:])
    parser = _build_parser()
    args = parser.parse_args()
    result = args.func(args)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
