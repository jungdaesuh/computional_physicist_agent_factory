# health.py — Per-vendor startup health check for the council lineup
#
# Spec 001 §9 (model-catalog drift) and §10 TODOs: before any deliberation, hit
# OpenRouter's GET /api/v1/models once and verify that every canonical model ID in
# the lineup still resolves in the live catalog. Vendor model IDs migrate
# (`gpt-5.5` -> `gpt-5-5-preview`, etc.); a retired ID must fail FAST at startup
# rather than being discovered mid-deliberation on the first live call.

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from urllib.request import Request, urlopen

from factory.council.errors import OpenRouterError
from factory.council.types import CouncilLineup
from factory.llm_client.pricing import OPENROUTER_MODELS_URL, UrlOpener

logger = logging.getLogger("factory.council.health")


def _default_opener(url: str) -> str:
    """Fetch a URL body using the OPENROUTER_API_KEY bearer token.

    The single real network path for the catalog check. Tests inject their own
    ``UrlOpener`` so CI never touches the network. A missing key is a loud
    configuration fault, not a silent skip — the health check exists precisely to
    fail loudly.
    """
    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        raise OpenRouterError(
            "OPENROUTER_API_KEY is required for the council startup health check "
            "(GET /api/v1/models). Set the environment variable."
        )
    request = Request(url, headers={"Authorization": f"Bearer {api_key}"})
    with urlopen(request, timeout=30) as response:  # noqa: S310 - fixed https OpenRouter URL
        body = response.read()
    return body.decode("utf-8") if isinstance(body, bytes | bytearray) else str(body)


def _catalog_model_ids(payload: str | Mapping[str, object]) -> frozenset[str]:
    """Extract the set of model IDs advertised by an OpenRouter /models payload.

    Loud on a malformed payload (``OpenRouterError``): a catalog we cannot parse
    is indistinguishable from one we cannot trust, so we never let a deliberation
    proceed on it.
    """
    root = json.loads(payload) if isinstance(payload, str) else payload
    if not isinstance(root, Mapping):
        raise OpenRouterError("OpenRouter /models payload is not a JSON object.")
    data = root.get("data")
    if not isinstance(data, list):
        raise OpenRouterError("OpenRouter /models payload is missing a data[] array.")
    ids: set[str] = set()
    for item in data:
        if isinstance(item, Mapping):
            model_id = item.get("id")
            if isinstance(model_id, str):
                ids.add(model_id)
    return frozenset(ids)


def verify_lineup_health(
    lineup: CouncilLineup,
    *,
    opener: UrlOpener | None = None,
) -> None:
    """Verify every lineup model ID resolves in the live OpenRouter catalog.

    Fetches ``GET /api/v1/models`` once and checks that each
    ``ModelSpec.openrouter_id`` (the four canonical frontier IDs) is present.
    Raises ``OpenRouterError`` listing every missing ID on catalog drift, so a
    retired/renamed vendor model is caught at startup, not mid-deliberation.

    Args:
        lineup: The validated 4-vendor lineup whose IDs must resolve.
        opener: URL opener for the catalog fetch. Defaults to a urllib opener that
            authenticates with ``OPENROUTER_API_KEY``; tests inject an in-memory
            opener so CI stays offline.

    Raises:
        OpenRouterError: The catalog could not be fetched/parsed, or one or more
            canonical lineup model IDs are absent from the catalog (drift).
    """
    resolved_opener = opener if opener is not None else _default_opener
    logger.info(
        "verify_lineup_health: checking %d lineup model IDs against the OpenRouter catalog",
        len(lineup.models),
    )
    try:
        payload = resolved_opener(OPENROUTER_MODELS_URL)
    except OpenRouterError:
        raise
    except Exception as exc:
        raise OpenRouterError(
            f"Failed to fetch the OpenRouter model catalog for the startup health "
            f"check ({OPENROUTER_MODELS_URL}): {exc}"
        ) from exc

    catalog_ids = _catalog_model_ids(payload)
    required_ids = [model.openrouter_id for model in lineup.models]
    missing = sorted(model_id for model_id in required_ids if model_id not in catalog_ids)
    if missing:
        raise OpenRouterError(
            "Council lineup model-catalog drift: the following canonical model ID(s) "
            f"no longer resolve in the OpenRouter catalog: {missing}. The deliberation "
            "is aborted at startup; update config/council/lineup.yaml to the current "
            "OpenRouter model IDs (no silent vendor substitution)."
        )
    logger.info("verify_lineup_health: all %d lineup model IDs resolve.", len(required_ids))
