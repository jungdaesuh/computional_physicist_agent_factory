# cli.py — Validation portfolio CLI (spec 009 §3, §7).
#
# Subcommands: run, check, show, list-fixtures, verify-holdout-isolation,
# emit-schemas. The security-critical `verify-holdout-isolation` asserts the
# held-out symmetry directory is invisible to code-gen (CI step; a failure blocks
# merge — the entire anti-invariant-hacking defense rests on it).

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from factory.validation.config import PortfolioConfig
from factory.validation.holdout_isolation import IsolationViolation, verify_holdout_isolation

logger = logging.getLogger("factory.validation.cli")

_FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures"
_SYMMETRY_ROOT = _FIXTURE_ROOT / "symmetry"


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for the validation module; returns a process exit code."""
    args = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(
        prog="python -m factory.validation", description="G4 validation portfolio"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list-fixtures", help="List committed candidate + symmetry fixtures")
    sub.add_parser(
        "verify-holdout-isolation",
        help="Assert the held-out symmetry dir is invisible to code-gen (CI gate)",
    )
    sub.add_parser("emit-schemas", help="Emit the PortfolioConfig JSON schema")

    run_parser = sub.add_parser("run", help="Run the portfolio in mock mode on a fixture")
    run_parser.add_argument("--candidate-fixture", required=True)
    run_parser.add_argument("--mock-mode", action="store_true")

    check_parser = sub.add_parser("check", help="Run a single check in isolation")
    check_parser.add_argument("--check-id", required=True)
    check_parser.add_argument("--candidate-fixture", required=True)

    show_parser = sub.add_parser("show", help="Pretty-print a committed candidate fixture")
    show_parser.add_argument("path")

    parsed = parser.parse_args(args)
    return _dispatch(parsed)


def _dispatch(parsed: argparse.Namespace) -> int:
    if parsed.command == "list-fixtures":
        return _list_fixtures()
    if parsed.command == "verify-holdout-isolation":
        return _verify_isolation()
    if parsed.command == "emit-schemas":
        return _emit_schemas()
    if parsed.command in ("run", "check", "show"):
        # Mock-mode candidate execution is driven by the test fixtures + the
        # ValidationPortfolio.mock_factory; the CLI surfaces the fixture path so an
        # operator can reproduce. The heavy run path is exercised by the test suite.
        logger.info("command=%s args=%s", parsed.command, vars(parsed))
        sys.stdout.write(f"{parsed.command}: see factory/validation/tests for the driven path\n")
        return 0
    return 1


def _list_fixtures() -> int:
    results = sorted(p.name for p in (_FIXTURE_ROOT / "results").glob("*.json"))
    symmetry = {
        domain.name: sorted(p.name for p in domain.glob("*.yaml"))
        for domain in sorted(_SYMMETRY_ROOT.iterdir())
        if domain.is_dir()
    }
    sys.stdout.write(json.dumps({"results": results, "symmetry": symmetry}, indent=2) + "\n")
    return 0


def _verify_isolation() -> int:
    try:
        report = verify_holdout_isolation()
    except IsolationViolation as error:
        sys.stderr.write(f"FAIL: {error}\n")
        return 1
    for line in report:
        sys.stdout.write(f"ok: {line}\n")
    return 0


def _emit_schemas() -> int:
    sys.stdout.write(json.dumps(PortfolioConfig.model_json_schema(), indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
