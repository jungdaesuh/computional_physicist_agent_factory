"""Public-surface tests: factory.genver re-exports the run() entrypoint + result types."""

from __future__ import annotations

import factory.genver as genver
from factory.genver import api


def test_public_surface_exports_run_and_result_types() -> None:
    """W2-B consumes run, GenVerResult, GenVerOutcome from the package root."""
    for name in ("run", "GenVerResult", "GenVerOutcome", "GenVerError", "GenVerPurpose"):
        assert hasattr(genver, name), name
        assert name in genver.__all__, name


def test_api_module_reexports_match_package() -> None:
    """factory.genver.api mirrors the public surface (run + result types + contract)."""
    for name in ("run", "GenVerResult", "GenVerOutcome", "describe_contract"):
        assert hasattr(api, name), name
        assert name in api.__all__, name


def test_module_contract_now_truthful() -> None:
    """produced_outputs=('GenVerResult',) is no longer fiction — the type exists and is produced."""
    contract = api.describe_contract()
    assert contract.produces("GenVerResult")
    assert genver.GenVerResult.__name__ == "GenVerResult"
