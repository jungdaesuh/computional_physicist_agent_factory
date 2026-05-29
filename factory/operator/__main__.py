"""Executable module entry point for `python -m factory.operator`."""

import sys

from factory.module_entrypoint import run_module_entrypoint
from factory.operator.cli import main


def _main() -> None:
    """Adapt the exit-code-returning CLI ``main`` to the entrypoint's ``() -> None``.

    The console-script entry (``factory = factory.operator.cli:main``) uses the int
    return as the process exit code; ``python -m factory.operator`` goes through
    ``run_module_entrypoint`` (which expects ``() -> None``), so this thin adapter
    propagates the exit code via ``sys.exit``.
    """
    sys.exit(main())


if __name__ == "__main__":
    run_module_entrypoint("operator", _main)
