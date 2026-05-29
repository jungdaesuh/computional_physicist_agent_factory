# test_health.py — Per-vendor startup health check (spec §9, §10)
#
# The startup catalog check fetches GET /api/v1/models once and fails FAST when any
# canonical lineup model ID has been retired/renamed (catalog drift), instead of
# discovering it mid-deliberation. The catalog fetch is exercised through an
# injected in-memory opener so CI never touches the network.

from __future__ import annotations

import json

import pytest

from factory.council.api import Council, verify_lineup_health
from factory.council.errors import OpenRouterError
from factory.llm_client.pricing import UrlOpener


def _catalog_payload(model_ids: list[str]) -> str:
    return json.dumps({"data": [{"id": model_id} for model_id in model_ids]})


def _const_opener(body: str) -> UrlOpener:
    """An in-memory UrlOpener that returns ``body`` for any URL (no network)."""

    def opener(url: str) -> str:
        del url
        return body

    return opener


def test_health_check_passes_when_all_canonical_ids_resolve() -> None:
    """All four lineup IDs present in the catalog -> no error."""
    lineup = Council.mock_lineup()
    catalog = _catalog_payload(
        [m.openrouter_id for m in lineup.models] + ["google/gemini-3.5-flash"]
    )
    verify_lineup_health(lineup, opener=_const_opener(catalog))


def test_health_check_fails_fast_on_catalog_drift() -> None:
    """A retired lineup model ID raises OpenRouterError naming the missing ID."""
    lineup = Council.mock_lineup()
    # Drop x-ai/grok-4.3 from the catalog to simulate a retired model.
    catalog = _catalog_payload(
        [m.openrouter_id for m in lineup.models if m.vendor != "x-ai"]
    )
    with pytest.raises(OpenRouterError, match="x-ai/grok-4.3"):
        verify_lineup_health(lineup, opener=_const_opener(catalog))


def test_health_check_reports_every_missing_id() -> None:
    """Multiple retired IDs are all reported, not just the first."""
    lineup = Council.mock_lineup()
    catalog = _catalog_payload(["openai/gpt-5.5", "anthropic/claude-opus-4.7"])
    with pytest.raises(OpenRouterError) as excinfo:
        verify_lineup_health(lineup, opener=_const_opener(catalog))
    message = str(excinfo.value)
    assert "google/gemini-3.1-pro-preview" in message
    assert "x-ai/grok-4.3" in message


def test_health_check_raises_on_malformed_catalog() -> None:
    """A payload without a data[] array is a loud failure (untrustworthy catalog)."""
    lineup = Council.mock_lineup()
    with pytest.raises(OpenRouterError, match="data"):
        verify_lineup_health(lineup, opener=_const_opener(json.dumps({"models": []})))


def test_health_check_wraps_fetch_failure() -> None:
    """A network/opener failure surfaces as a council OpenRouterError, not a raw error."""
    lineup = Council.mock_lineup()

    def _boom(url: str) -> str:
        del url
        raise ConnectionError("connection refused")

    with pytest.raises(OpenRouterError, match="catalog"):
        verify_lineup_health(lineup, opener=_boom)
