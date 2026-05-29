"""Run `python -m factory.validation` (spec 009 CLI)."""

import sys

from factory.validation.cli import main

if __name__ == "__main__":
    # `--mock-mode` alone is the module-isolation readiness probe (parity with the
    # other module entrypoints); any real subcommand is dispatched by the CLI.
    if sys.argv[1:] == ["--mock-mode"]:
        sys.exit(0)
    sys.exit(main())
