"""Evidence ledger command line interface (spec 012 §3/§10, runbook ledger-audit.md).

Subcommands (spec §ENTRY POINTS): ``insert``, ``get``, ``query``, ``audit``,
``verify``, ``export``, ``restore``, ``evaluate-triggers``, ``mark-stale``, plus the
``queries check-strategy-surprise`` health probe. ``--mock-mode`` opens an in-memory
ledger pre-seeded from the fixtures (factory.ledger.mock).

Read-only inspection commands (``get``/``query``/``audit``/``verify``) open the ledger
read-only (``query_only=True``, §5.4 rule 2); mutating commands
(``insert``/``mark-stale``/``evaluate-triggers``/``restore``) open a writer connection.
Output is JSON on stdout so the runbook's ``jq`` pipelines work verbatim.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from factory.artifacts.api import ArtifactHash, EvidenceLedgerEntry, EvidenceResult
from factory.ledger.api import Ledger, LedgerQuery

logger = logging.getLogger("factory.ledger.cli")


def _open_ledger(args: argparse.Namespace, *, query_only: bool) -> Ledger:
    """Open the ledger per the CLI flags: mock, or live at --db (read-only or writer)."""
    if getattr(args, "mock_mode", False):
        from factory.ledger.mock import build_mock_ledger

        return build_mock_ledger()
    db_path = Path(args.db) if getattr(args, "db", None) else Path("runs/ledger.db")
    root = Path(args.artifact_root) if getattr(args, "artifact_root", None) else db_path.parent
    return Ledger(db_path=db_path, artifact_root=root, query_only=query_only)


def _emit(payload: object) -> None:
    """Write one JSON object/array to stdout (sorted keys for deterministic output)."""
    print(json.dumps(payload, sort_keys=True))


def _entry_summary(entry: EvidenceLedgerEntry) -> dict[str, Any]:
    """The compact projection of an entry the CLI prints (full body lives in the JSON)."""
    return {
        "entry_hash": entry.provenance_hash,
        "hypothesis_id": str(entry.hypothesis_id),
        "result": entry.result.value,
        "terminal_state": entry.terminal_state,
        "simulator_id": entry.provenance.simulator_id,
        "created_at": entry.created_at.isoformat(),
        "run_report_hash": entry.run_report_hash,
        "surprise_bits": entry.surprise_bits,
    }


def _cmd_insert(args: argparse.Namespace) -> None:
    raw = json.loads(Path(args.from_path).read_text(encoding="utf-8"))
    entry = EvidenceLedgerEntry.from_json(raw)
    with _open_ledger(args, query_only=False) as ledger:
        entry_hash = ledger.insert_entry(entry)
    _emit({"inserted": entry_hash})


def _cmd_get(args: argparse.Namespace) -> None:
    with _open_ledger(args, query_only=True) as ledger:
        entry = ledger.get_by_hash(ArtifactHash(args.hash), allow_stale=args.include_stale)
        if args.verify == "deep":
            ledger.verify(ArtifactHash(args.hash), deep=True)
        _emit(entry.model_dump(mode="json"))


def _cmd_query(args: argparse.Namespace) -> None:
    q = LedgerQuery(
        hypothesis_id=args.hypothesis_id,
        result=EvidenceResult(args.result) if args.result else None,
        simulator_id=args.simulator_id,
        created_after=datetime.fromisoformat(args.created_after) if args.created_after else None,
        include_stale=args.include_stale,
        limit=args.limit,
        order_by=args.order,
    )
    with _open_ledger(args, query_only=True) as ledger:
        entries = ledger.query(q)
        _emit([_entry_summary(e) for e in entries])


def _cmd_audit(args: argparse.Namespace) -> None:
    with _open_ledger(args, query_only=True) as ledger:
        result: dict[str, Any] = {}
        if args.top_cited is not None:
            result["top_cited"] = [
                {
                    "entry_hash": r.entry_hash,
                    "hypothesis_id": str(r.hypothesis_id),
                    "citation_count": r.citation_count,
                    "max_downstream_uncertainty": r.max_downstream_uncertainty,
                    "is_stale": r.is_stale,
                }
                for r in ledger.top_cited_entries(
                    k=args.top_cited, min_uncertainty=args.min_uncertainty
                )
            ]
        if args.high_uncertainty is not None:
            result["high_uncertainty"] = [
                {
                    "entry_hash": r.entry_hash,
                    "hypothesis_id": str(r.hypothesis_id),
                    "primary_uncertainty": r.primary_uncertainty,
                    "downstream_dependent_count": r.downstream_dependent_count,
                    "is_stale": r.is_stale,
                }
                for r in ledger.high_uncertainty_with_dependents(
                    args.high_uncertainty, min_dependents=args.min_dependents
                )
            ]
        if args.high_surprise is not None:
            result["high_surprise"] = [
                {
                    "entry_hash": r.entry_hash,
                    "hypothesis_id": str(r.hypothesis_id),
                    "surprise_bits": r.surprise_bits,
                    "downstream_citation_count": r.downstream_citation_count,
                    "composite_score": r.composite_score,
                    "is_stale": r.is_stale,
                }
                for r in ledger.top_high_surprise_with_dependents(args.high_surprise)
            ]
        _emit(result)


def _cmd_verify(args: argparse.Namespace) -> None:
    with _open_ledger(args, query_only=True) as ledger:
        if args.orphans:
            _emit({"orphans": [str(p) for p in ledger.find_orphan_artifacts()]})
            return
        ledger.verify(ArtifactHash(args.hash), deep=args.deep)
        _emit({"verified": args.hash, "deep": args.deep})


def _cmd_export(args: argparse.Namespace) -> None:
    with _open_ledger(args, query_only=True) as ledger:
        count = ledger.export(Path(args.dst))
    _emit({"exported": count, "dst": args.dst})


def _cmd_restore(args: argparse.Namespace) -> None:
    with _open_ledger(args, query_only=False) as ledger:
        count = ledger.restore(Path(args.src))
    _emit({"restored": count, "src": args.src})


def _cmd_evaluate_triggers(args: argparse.Namespace) -> None:
    entry_hashes = (
        tuple(ArtifactHash(h) for h in args.entry_hashes) if args.entry_hashes else None
    )
    with _open_ledger(args, query_only=False) as ledger:
        reports = ledger.evaluate_triggers(entry_hashes)
        _emit(
            [
                {
                    "entry_hash": r.entry_hash,
                    "trigger_index": r.trigger_index,
                    "condition": r.condition,
                    "previous_state": r.previous_state,
                    "new_state": r.new_state,
                    "error": r.error,
                }
                for r in reports
            ]
        )


def _cmd_mark_stale(args: argparse.Namespace) -> None:
    with _open_ledger(args, query_only=False) as ledger:
        ledger.mark_stale(ArtifactHash(args.hash), reason=args.reason, marked_by=args.marked_by)
    _emit({"marked_stale": args.hash})


def _check_strategy_surprise(args: argparse.Namespace) -> None:
    """Health probe: confirm the strategy-surprise audit query executes (kept stable)."""
    db_path = Path(args.db) if args.db is not None else None
    ledger = (
        Ledger(mock_mode=True, verify_on_read=False)
        if db_path is None
        else Ledger(db_path=db_path, verify_on_read=False, query_only=True)
    )
    with ledger:
        rows = ledger.top_high_surprise_with_dependents(k=args.limit)
        print(
            json.dumps(
                {"check": "strategy-surprise", "status": "ok", "row_count": len(rows)},
                sort_keys=True,
            )
        )


def _build_parser() -> argparse.ArgumentParser:
    # Global connection flags live on a shared parent parser so they are accepted both
    # before AND after the subcommand (the spec example trails `--mock-mode`):
    #   python -m factory.ledger query --result falsified --limit 5 --mock-mode
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--mock-mode", action="store_true", help="Use the in-memory seeded ledger")
    common.add_argument("--db", help="Ledger SQLite database path (live mode)")
    common.add_argument("--artifact-root", help="Artifact root (defaults to the DB's parent dir)")

    # The global flags live ONLY on the subparsers (via `common`), never on the
    # top-level parser too — sharing a dest across both clobbers a leading flag with
    # the subparser default. The bare `python -m factory.ledger` (no subcommand) is a
    # no-op that just logs, so it needs no global flags.
    parser = argparse.ArgumentParser(description="Evidence Ledger CLI")
    sub = parser.add_subparsers(dest="command")

    p_insert = sub.add_parser("insert", parents=[common], help="Insert an entry from a JSON file")
    p_insert.add_argument("--from", dest="from_path", required=True, help="Path to the entry JSON")

    p_get = sub.add_parser("get", parents=[common], help="Fetch one entry by hash")
    p_get.add_argument("--hash", required=True)
    p_get.add_argument("--verify", choices=["shallow", "deep"], default="shallow")
    p_get.add_argument("--include-stale", action="store_true")

    p_query = sub.add_parser("query", parents=[common], help="Filtered entry query")
    p_query.add_argument("--hypothesis-id")
    p_query.add_argument("--result", choices=[r.value for r in EvidenceResult])
    p_query.add_argument("--simulator-id")
    p_query.add_argument("--created-after")
    p_query.add_argument("--include-stale", action="store_true")
    p_query.add_argument("--limit", type=int, default=100)
    p_query.add_argument(
        "--order",
        choices=["created_at_desc", "created_at_asc", "citation_count_desc"],
        default="created_at_desc",
    )

    p_audit = sub.add_parser("audit", parents=[common], help="C5 audit shortlists")
    p_audit.add_argument("--top-cited", type=int)
    p_audit.add_argument("--min-uncertainty", type=float, default=0.0)
    p_audit.add_argument("--high-uncertainty", type=float)
    p_audit.add_argument("--min-dependents", type=int, default=1)
    p_audit.add_argument("--high-surprise", type=int)

    p_verify = sub.add_parser("verify", parents=[common], help="Verify an entry (or list orphans)")
    p_verify.add_argument("--hash")
    p_verify.add_argument("--deep", action="store_true")
    p_verify.add_argument("--orphans", action="store_true")

    p_export = sub.add_parser("export", parents=[common], help="Export all entries to JSONL")
    p_export.add_argument("--dst", required=True)

    p_restore = sub.add_parser(
        "restore", parents=[common], help="Restore entries from a JSONL dump"
    )
    p_restore.add_argument("--src", required=True)

    p_trig = sub.add_parser(
        "evaluate-triggers", parents=[common], help="Re-evaluate relitigation triggers"
    )
    p_trig.add_argument("--entry-hashes", nargs="*", help="Restrict to these entry hashes")

    p_stale = sub.add_parser("mark-stale", parents=[common], help="Quarantine an entry")
    p_stale.add_argument("--hash", required=True)
    p_stale.add_argument("--reason", required=True)
    p_stale.add_argument("--marked-by", required=True)

    p_queries = sub.add_parser("queries", parents=[common], help="Audit query checks")
    q_sub = p_queries.add_subparsers(dest="query")
    p_surprise = q_sub.add_parser(
        "check-strategy-surprise", help="Verify the strategy-surprise audit query can execute"
    )
    p_surprise.add_argument("--db", help="Ledger SQLite database path")
    p_surprise.add_argument("--limit", type=int, default=20, help="Maximum rows to read")
    return parser


_DISPATCH = {
    "insert": _cmd_insert,
    "get": _cmd_get,
    "query": _cmd_query,
    "audit": _cmd_audit,
    "verify": _cmd_verify,
    "export": _cmd_export,
    "restore": _cmd_restore,
    "evaluate-triggers": _cmd_evaluate_triggers,
    "mark-stale": _cmd_mark_stale,
}


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entry point for the ledger module."""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    logger.info("main() called with args=%s", raw_args)
    parser = _build_parser()
    args = parser.parse_args(raw_args)

    if args.command == "queries":
        if args.query == "check-strategy-surprise":
            _check_strategy_surprise(args)
            return
        parser.error("unsupported queries subcommand")
    if args.command in _DISPATCH:
        _DISPATCH[args.command](args)
        return
    if args.command is not None:
        parser.error(f"unsupported command: {args.command}")

    # Bare invocation (no subcommand): nothing to do but report mode and exit.
    mode = "mock" if getattr(args, "mock_mode", False) else "live"
    logger.info("Running ledger in %s mode.", mode)


if __name__ == "__main__":
    main()
