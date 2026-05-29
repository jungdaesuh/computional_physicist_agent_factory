# errors.py — Module-specific error re-exports for budget.
#
# SSOT: the canonical FactoryError lives in factory.artifacts.core and the budget
# exception hierarchy is defined in factory.budget.api. This module previously
# redefined a *duplicate* FactoryError/BudgetError pair that diverged from those
# canonical classes (a class raised by api.py would not have been caught by an
# `except errors.BudgetError`). It now re-exports the single canonical definitions
# so there is exactly one BudgetError type across the module.

from __future__ import annotations

from factory.artifacts import FactoryError
from factory.budget.api import BudgetError

__all__ = [
    "BudgetError",
    "FactoryError",
]
