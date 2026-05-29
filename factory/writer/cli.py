"""Command-line interface for the RAG Writer (spec 011 §2, ENTRY POINTS).

Subcommands:
  write            draft a RunReport from a fixture hypothesis (mock mode).
  audit-citations  audit a .tex/.bib pair against a fixture's retrieved bundle.
  show-bundle      print the retrieval bundle a fixture would draft over.
  replay           re-draft a fixture and print the report summary (prompt/audit
                   iteration without re-orchestrating).

Every subcommand runs against the bundled fixtures + ``MockLLMClient`` so the CLI
works on a fresh checkout with no API key (the live writer is driven by the state
machine at G5, not this debug CLI).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from factory.writer.api import Writer
from factory.writer.fixtures import (
    FIXTURE_NAMES,
    WriterFixture,
    build_fixture_paper_store,
    load_fixture,
)
from factory.writer.mock import MockLLMClient
from factory.writer.retrieval import retrieve_bundle
from factory.writer.types import ContextBundle

logger = logging.getLogger("factory.writer.cli")


def _writer() -> Writer:
    """Build a mock-mode Writer over the bundled 20-paper fixture Paper Store."""
    from factory.ledger import Ledger

    return Writer(
        paper_store=build_fixture_paper_store(),
        ledger=Ledger(mock_mode=True),
        llm=MockLLMClient(),
        mock_mode=True,
    )


def _bundle_for(writer: Writer, fixture: WriterFixture) -> ContextBundle:
    return retrieve_bundle(
        paper_store=writer._paper_store,  # noqa: SLF001 — CLI is in-module debug tooling
        ledger=writer._ledger,  # noqa: SLF001
        hypothesis=fixture.hypothesis,
        evidence=fixture.evidence,
        config=writer.config.retrieval,
        allow_empty=writer.config.allow_empty_related_work,
    )


def _cmd_write(args: argparse.Namespace) -> None:
    fixture = load_fixture(args.hypothesis_fixture)
    writer = _writer()
    out_root = Path(args.out) if args.out else None
    report = writer.write_report(
        fixture.hypothesis,
        fixture.evidence,
        fixture.c3_verdict,
        fixture.c4_verdict,
        figure_paths=(),
        cycle_id=args.cycle_id,
        artifacts_root=out_root,
    )
    print(
        json.dumps(
            {
                "report_hash": report.provenance_hash,
                "sections": [s.kind for s in report.section_index],
                "has_negative_result": any(
                    s.kind == "negative_result" for s in report.section_index
                ),
                "bibtex_entries": report.bibtex.count("@"),
                "embedded_verdicts": list(report.embedded_council_verdict_hashes),
                "persisted_to": str(out_root / f"runreport_{report.provenance_hash}")
                if out_root
                else None,
            },
            indent=2,
        )
    )


def _cmd_audit_citations(args: argparse.Namespace) -> None:
    fixture = load_fixture(args.hypothesis_fixture)
    writer = _writer()
    bundle = _bundle_for(writer, fixture)
    report = writer.audit_citations(
        Path(args.tex).read_text(encoding="utf-8"),
        Path(args.bib).read_text(encoding="utf-8") if args.bib else "",
        hypothesis=fixture.hypothesis,
        bundle=bundle,
    )
    print(
        json.dumps(
            {
                "passed": report.passed,
                "cited": list(report.cited_keys),
                "fabricated": list(report.fabricated_keys),
                "internal": list(report.internal_keys),
                "orphan": list(report.orphan_keys),
            },
            indent=2,
        )
    )
    if not report.passed:
        sys.exit(1)


def _cmd_show_bundle(args: argparse.Namespace) -> None:
    fixture = load_fixture(args.hypothesis_fixture)
    writer = _writer()
    bundle = _bundle_for(writer, fixture)
    print(
        json.dumps(
            {
                "query_terms": list(bundle.query_terms),
                "total_tokens": bundle.total_tokens,
                "papers": [
                    {"work_id": c.work_id, "citation_key": c.citation_key, "score": c.score}
                    for c in bundle.chunks
                ],
                "internal_references": [r.citation_key[:7] for r in bundle.internal_references],
                "dropped": list(bundle.dropped_work_ids),
            },
            indent=2,
        )
    )


def _cmd_replay(args: argparse.Namespace) -> None:
    # Replay re-drafts the fixture and reports the outcome; useful when iterating on
    # prompt templates or audit logic before re-orchestrating.
    args.out = None
    args.cycle_id = f"replay-{args.hypothesis_fixture}"
    _cmd_write(args)


def main(argv: Sequence[str] = tuple(sys.argv[1:])) -> None:
    """Writer CLI entry point (spec 011 §2)."""
    parser = argparse.ArgumentParser(description="RAG Writer CLI")
    parser.add_argument("--mock-mode", action="store_true", help="(always on for this CLI)")
    sub = parser.add_subparsers(dest="command", required=True)

    write = sub.add_parser("write", help="draft a RunReport from a fixture hypothesis")
    write.add_argument("--hypothesis-fixture", choices=FIXTURE_NAMES, required=True)
    write.add_argument("--cycle-id", default="cli-cycle")
    write.add_argument("--out", help="artifacts root to persist the report bundle under")

    audit = sub.add_parser("audit-citations", help="audit a .tex/.bib pair")
    audit.add_argument("--hypothesis-fixture", choices=FIXTURE_NAMES, required=True)
    audit.add_argument("--tex", required=True)
    audit.add_argument("--bib")

    show = sub.add_parser("show-bundle", help="print the retrieval bundle for a fixture")
    show.add_argument("--hypothesis-fixture", choices=FIXTURE_NAMES, required=True)

    replay = sub.add_parser("replay", help="re-draft a fixture and print the summary")
    replay.add_argument("--hypothesis-fixture", choices=FIXTURE_NAMES, required=True)

    args = parser.parse_args(list(argv))
    if args.command == "write":
        _cmd_write(args)
    elif args.command == "audit-citations":
        _cmd_audit_citations(args)
    elif args.command == "show-bundle":
        _cmd_show_bundle(args)
    elif args.command == "replay":
        _cmd_replay(args)


if __name__ == "__main__":
    main()
