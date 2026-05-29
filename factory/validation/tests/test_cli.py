"""CLI (spec 009 §3, §7): verify-holdout-isolation, list-fixtures, emit-schemas."""

from __future__ import annotations

import json

from factory.validation.cli import main


def test_verify_holdout_isolation_passes_on_healthy_repo(capsys) -> None:  # type: ignore[no-untyped-def]
    """No code-gen-visible surface references the symmetry directory -> exit 0, ok lines."""
    code = main(["verify-holdout-isolation"])
    captured = capsys.readouterr()
    assert code == 0
    assert "ok: symmetry fixture dir not in code-gen allowlist" in captured.out


def test_list_fixtures_emits_results_and_symmetry(capsys) -> None:  # type: ignore[no-untyped-def]
    """list-fixtures reports the committed result fixtures and per-domain symmetry cases."""
    code = main(["list-fixtures"])
    captured = capsys.readouterr()
    assert code == 0
    payload = json.loads(captured.out)
    assert "passing_candidate.json" in payload["results"]
    assert len(payload["symmetry"]["quantum-1d"]) == 5


def test_emit_schemas_emits_portfolio_config_schema(capsys) -> None:  # type: ignore[no-untyped-def]
    """emit-schemas prints the PortfolioConfig JSON schema with its declared fields."""
    code = main(["emit-schemas"])
    captured = capsys.readouterr()
    assert code == 0
    schema = json.loads(captured.out)
    assert "conservation_tolerances" in schema["properties"]
    assert "require_cross_simulator" in schema["properties"]
