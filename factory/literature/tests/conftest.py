# conftest.py — pytest fixtures for literature

from __future__ import annotations

import pytest

_OPENALEX_ENV_VARS = (
    "OPENALEX_API_KEY",
    "OPENALEX_MAILTO",
    "OPENALEX_EMAIL",
    "OPENALEX_BASE_URL",
    "OPENALEX_TIMEOUT_SECONDS",
    "OPENALEX_MAX_RETRIES",
    "OPENALEX_BACKOFF_BASE_SECONDS",
    "OPENALEX_BACKOFF_CAP_SECONDS",
)


@pytest.fixture(autouse=True)
def _isolate_openalex_env(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strip ambient OpenAlex config so non-live tests are hermetic.

    The developer shell legitimately exports OPENALEX_MAILTO / OPENALEX_API_KEY;
    leaving them visible would let auth-contract tests pass by accident and make
    redaction/backoff assertions depend on the machine. Each non-live test opts
    its own values back in explicitly. Tests marked `live` keep the real
    environment because they intentionally exercise it.
    """

    if request.node.get_closest_marker("live") is not None:
        return
    for name in _OPENALEX_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
