# __init__.py — Public exports for the council module
#
# This file exports the public API of the council module. Other modules should
# only import from `factory.council`, not from internal files.

from __future__ import annotations

import logging

from factory.council.api import (
    BudgetTokenUsageMissing,
    CalibrationReport,
    ChairmanDissentOmission,
    Council,
    CouncilBudgetExceeded,
    CouncilContext,
    CouncilContextValue,
    CouncilError,
    CouncilLineup,
    CouncilSycophancyDetected,
    CouncilThresholds,
    ModelSpec,
    ModelTimeout,
    OpenRouterError,
    PersonaRefusal,
    ProbeResult,
    verify_lineup_health,
)

logger = logging.getLogger("factory.council")

# Public exports
__all__ = [
    "Council",
    "CouncilContext",
    "CouncilContextValue",
    "CouncilThresholds",
    "ModelSpec",
    "CouncilLineup",
    "CalibrationReport",
    "ProbeResult",
    "verify_lineup_health",
    "CouncilError",
    "CouncilSycophancyDetected",
    "ChairmanDissentOmission",
    "PersonaRefusal",
    "ModelTimeout",
    "CouncilBudgetExceeded",
    "BudgetTokenUsageMissing",
    "OpenRouterError",
]
