"""Shared package entrypoint behavior for module-isolation smoke checks."""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable

logger = logging.getLogger("factory.module_entrypoint")


def run_module_entrypoint(module_name: str, main: Callable[[], None]) -> None:
    """Run a module CLI, reserving root --mock-mode for isolation checks."""
    if sys.argv[1:] == ["--mock-mode"]:
        logger.info("%s mock mode ready", module_name)
        return
    main()


__all__ = ["run_module_entrypoint"]
