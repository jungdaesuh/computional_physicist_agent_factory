# cli.py — Command line interface for genver.
#
# Subcommands:
#   run      Run the generator-verifier for an ExperimentSpec fixture. Defaults
#            to --mock-mode (no LLM, no network); live mode requires the caller
#            to wire a DecisionClient programmatically (the CLI never constructs
#            an OpenRouter client itself, so it can never make a live call).
#   inspect  Print a persisted genver_result.json from a sandbox directory.
#
# `python -m factory.genver --help` lists these; `--mock-mode` alone (no
# subcommand) prints a readiness line for the module-isolation smoke check.

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from factory.artifacts import ExperimentSpec
from factory.genver.runner import run

logger = logging.getLogger("factory.genver.cli")

_RESULT_FILENAME = "genver_result.json"


def _cmd_run(args: argparse.Namespace) -> int:
    if not args.mock_mode:
        # The CLI deliberately does NOT build a live DecisionClient — that path
        # is driven programmatically by the state-machine adapter so no live
        # OpenRouter call can originate from the CLI.
        print(
            "genver run: live mode is not available from the CLI; "
            "pass --mock-mode (live runs are driven by the state-machine adapter).",
            file=sys.stderr,
        )
        return 2
    spec = ExperimentSpec.from_fixture(args.experiment_fixture)
    sandbox_dir = (
        Path(args.sandbox_dir)
        if args.sandbox_dir
        else Path("runs/_genver_cli/sandbox/000")
    )
    result = run(spec, sandbox_dir, mock_mode=True)
    print(
        json.dumps(
            {
                "outcome": result.outcome.value,
                "terminal_status": result.terminal_status,
                "generated_files": [f.relpath for f in result.generated_files],
                "iteration_count": result.iteration_count,
                "isolation_level": result.isolation_level,
                "sandbox_relpath": result.sandbox_relpath,
                "provenance_hash": result.provenance_hash,
            },
            indent=2,
        )
    )
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    result_path = Path(args.sandbox_dir) / _RESULT_FILENAME
    if not result_path.is_file():
        print(f"genver inspect: no {_RESULT_FILENAME} at {result_path}", file=sys.stderr)
        return 1
    print(result_path.read_text(encoding="utf-8"))
    return 0


def main() -> None:
    """CLI entry point for the genver module."""
    logger.info("main() called with args=%s", sys.argv[1:])
    parser = argparse.ArgumentParser(prog="factory.genver", description="Genver CLI")
    sub = parser.add_subparsers(dest="command")

    run_parser = sub.add_parser("run", help="Run genver for an ExperimentSpec fixture.")
    run_parser.add_argument(
        "--experiment-fixture",
        default="typical",
        help="ExperimentSpec fixture name (default: typical).",
    )
    run_parser.add_argument(
        "--sandbox-dir", default=None, help="Sandbox directory (default: runs/_genver_cli/...)."
    )
    run_parser.add_argument("--mock-mode", action="store_true", help="Deterministic mock run.")
    run_parser.set_defaults(func=_cmd_run)

    inspect_parser = sub.add_parser("inspect", help="Print a persisted genver_result.json.")
    inspect_parser.add_argument("sandbox_dir", help="Sandbox directory containing the result.")
    inspect_parser.set_defaults(func=_cmd_inspect)

    args = parser.parse_args()
    if args.command is None:
        parser.print_help()
        return
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
