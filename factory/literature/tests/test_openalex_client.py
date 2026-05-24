from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass

import pytest

from factory.literature.client import OpenAlexClient, OpenAlexResponse, OpenAlexTransport
from factory.literature.errors import (
    OpenAlexAPIError,
    OpenAlexAuthError,
    OpenAlexPermanentError,
)

_MAILTO = "tester@example.edu"


@dataclass(frozen=True)
class RecordedRequest:
    endpoint: str
    params: Mapping[str, str]


class ScriptedTransport(OpenAlexTransport):
    def __init__(self, responses: tuple[OpenAlexResponse, ...]) -> None:
        self._responses = list(responses)
        self.requests: list[RecordedRequest] = []

    def get_json(self, endpoint: str, params: Mapping[str, str]) -> OpenAlexResponse:
        self.requests.append(RecordedRequest(endpoint=endpoint, params=dict(params)))
        return self._responses.pop(0)


def test_request_joins_polite_pool_with_mailto_and_no_api_key() -> None:
    transport = ScriptedTransport((_ok(_work_payload("W1")),))
    client = OpenAlexClient(mailto=_MAILTO, transport=transport)

    work = client.get_work("W1")

    assert work.work_id == "W1"
    # mailto is always sent (polite pool); api_key is absent when unset.
    assert transport.requests[0].params["mailto"] == _MAILTO
    assert "api_key" not in transport.requests[0].params


def test_api_key_attached_only_when_configured() -> None:
    with_key = ScriptedTransport((_ok(_work_payload("W1")),))
    OpenAlexClient(api_key="premium-key", mailto=_MAILTO, transport=with_key).get_work("W1")
    assert with_key.requests[0].params["api_key"] == "premium-key"
    assert with_key.requests[0].params["mailto"] == _MAILTO


def test_mailto_resolves_from_mailto_then_email_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENALEX_EMAIL", "fallback@example.edu")
    email_only = ScriptedTransport((_ok(_work_payload("W1")),))
    OpenAlexClient(transport=email_only).get_work("W1")
    assert email_only.requests[0].params["mailto"] == "fallback@example.edu"

    monkeypatch.setenv("OPENALEX_MAILTO", "primary@example.edu")
    mailto_wins = ScriptedTransport((_ok(_work_payload("W1")),))
    OpenAlexClient(transport=mailto_wins).get_work("W1")
    assert mailto_wins.requests[0].params["mailto"] == "primary@example.edu"


def test_api_key_resolves_from_env_when_not_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENALEX_MAILTO", _MAILTO)
    monkeypatch.setenv("OPENALEX_API_KEY", "env-premium-key")
    transport = ScriptedTransport((_ok(_work_payload("W1")),))
    OpenAlexClient(transport=transport).get_work("W1")
    assert transport.requests[0].params["api_key"] == "env-premium-key"


def test_missing_contact_email_fails_loudly() -> None:
    # No mailto arg and (via the env-isolation fixture) no OPENALEX_* env vars.
    with pytest.raises(OpenAlexAuthError, match="contact email"):
        OpenAlexClient(transport=ScriptedTransport(()))


def test_api_key_is_redacted_in_retry_log(caplog: pytest.LogCaptureFixture) -> None:
    transport = ScriptedTransport(
        (
            OpenAlexResponse(429, {"Retry-After": "0"}, {"message": "slow down"}),
            _ok(_work_payload("W1")),
        )
    )
    client = OpenAlexClient(
        api_key="super-secret-key",
        mailto=_MAILTO,
        transport=transport,
        max_retries=2,
        sleeper=lambda _seconds: None,
    )

    with caplog.at_level(logging.WARNING, logger="factory.literature.client"):
        client.get_work("W1")

    combined = " ".join(record.getMessage() for record in caplog.records)
    assert combined  # a retry warning was emitted
    assert "super-secret-key" not in combined
    assert _MAILTO not in combined


def test_parse_work_decodes_inverted_abstract_and_selected_fields() -> None:
    transport = ScriptedTransport((_ok(_work_payload("W1")),))
    client = OpenAlexClient(mailto=_MAILTO, transport=transport)

    work = client.get_work("W1")

    assert work.work_id == "W1"
    assert work.abstract == "alpha beta gamma"
    assert work.referenced_work_ids == ("W2",)
    assert work.related_work_ids == ("W3",)
    assert work.is_open_access is True
    assert work.authors[0].name == "Ada Lovelace"
    assert "abstract_inverted_index" in transport.requests[0].params["select"]


def test_parse_work_rejects_missing_required_live_fields() -> None:
    missing_title = _work_payload("W1")
    del missing_title["title"]
    del missing_title["display_name"]
    title_client = OpenAlexClient(
        mailto=_MAILTO,
        transport=ScriptedTransport((_ok(missing_title),)),
    )
    with pytest.raises(OpenAlexAPIError, match="missing title/display_name"):
        title_client.get_work("W1")

    missing_citations = _work_payload("W2")
    del missing_citations["cited_by_count"]
    citation_client = OpenAlexClient(
        mailto=_MAILTO,
        transport=ScriptedTransport((_ok(missing_citations),)),
    )
    with pytest.raises(OpenAlexAPIError, match="cited_by_count"):
        citation_client.get_work("W2")


def test_cursor_pagination_for_search_works() -> None:
    transport = ScriptedTransport(
        (
            _page((_work_payload("W1"),), next_cursor="cursor-2"),
            _page((_work_payload("W2"),), next_cursor=None),
        )
    )
    client = OpenAlexClient(mailto=_MAILTO, transport=transport)

    works = client.search_works("stellarator", {"open_access.is_oa": True}, limit=2)

    assert tuple(work.work_id for work in works) == ("W1", "W2")
    assert transport.requests[0].params["cursor"] == "*"
    assert transport.requests[1].params["cursor"] == "cursor-2"
    assert transport.requests[0].params["per_page"] == "2"
    assert transport.requests[0].params["filter"] == "open_access.is_oa:true"
    assert transport.requests[0].params["sort"] == "relevance_score:desc"


def test_forward_citations_use_cites_filter() -> None:
    transport = ScriptedTransport((_page((_work_payload("W9"),), next_cursor=None),))
    client = OpenAlexClient(mailto=_MAILTO, transport=transport)

    citations = client.get_forward_citations("W1", limit=10, max_pages=1)

    assert citations == ("W9",)
    assert transport.requests[0].endpoint == "/works"
    assert transport.requests[0].params["filter"] == "cites:W1"
    assert transport.requests[0].params["sort"] == "cited_by_count:desc"


def test_batch_get_works_splits_openalex_or_filter_at_one_hundred() -> None:
    first_page = tuple(_work_payload(f"W{i}") for i in range(100))
    second_page = (_work_payload("W100"),)
    transport = ScriptedTransport(
        (
            _page(first_page, next_cursor=None),
            _page(second_page, next_cursor=None),
        )
    )
    client = OpenAlexClient(mailto=_MAILTO, transport=transport)

    works = client.batch_get_works(tuple(f"W{i}" for i in range(101)))

    assert len(works) == 101
    assert transport.requests[0].params["filter"].count("|") == 99
    assert transport.requests[1].params["filter"] == "openalex:W100"


def test_retry_honors_retry_after_and_skips_permanent_status() -> None:
    # 429 then 500 are transient and retried; the third attempt succeeds.
    retry_transport = ScriptedTransport(
        (
            OpenAlexResponse(429, {"Retry-After": "2"}, {"message": "slow down"}),
            OpenAlexResponse(500, {}, {"message": "server"}),
            _ok(_work_payload("W1")),
        )
    )
    sleeps: list[float] = []
    retry_client = OpenAlexClient(
        mailto=_MAILTO,
        transport=retry_transport,
        max_retries=3,
        backoff_base_seconds=1.0,
        backoff_cap_seconds=30.0,
        sleeper=sleeps.append,
    )

    assert retry_client.get_work("W1").work_id == "W1"
    assert len(sleeps) == 2
    # First sleep obeys the Retry-After header exactly.
    assert sleeps[0] == 2.0
    # Second sleep falls back to capped exponential backoff with full jitter.
    assert 0.0 <= sleeps[1] <= 2.0


def test_permanent_forbidden_is_not_retried() -> None:
    forbidden = ScriptedTransport((OpenAlexResponse(403, {}, {"message": "forbidden"}),))
    sleeps: list[float] = []
    client = OpenAlexClient(
        mailto=_MAILTO,
        transport=forbidden,
        max_retries=4,
        sleeper=sleeps.append,
    )

    with pytest.raises(OpenAlexPermanentError, match="HTTP 403"):
        client.get_work("W1")
    # Permanent failure: a single request, zero backoff sleeps.
    assert len(forbidden.requests) == 1
    assert sleeps == []


def test_bad_request_is_not_retried() -> None:
    bad_request_transport = ScriptedTransport(
        (OpenAlexResponse(400, {}, {"message": "bad filter"}),)
    )
    bad_client = OpenAlexClient(mailto=_MAILTO, transport=bad_request_transport)
    with pytest.raises(OpenAlexPermanentError, match="HTTP 400"):
        bad_client.search_works("x", limit=1)
    assert len(bad_request_transport.requests) == 1


def test_not_found_is_transient_and_retried_then_raises() -> None:
    # 404 is a per-node miss (not a systematic auth/config fault): it stays an
    # ordinary OpenAlexAPIError, not a loud permanent error, so traversal can
    # record-and-skip it rather than abort the whole run.
    not_found = ScriptedTransport(
        (
            OpenAlexResponse(404, {}, {"message": "not found"}),
            OpenAlexResponse(404, {}, {"message": "not found"}),
        )
    )
    client = OpenAlexClient(
        mailto=_MAILTO,
        transport=not_found,
        max_retries=2,
        backoff_base_seconds=0.0,
        sleeper=lambda _seconds: None,
    )
    with pytest.raises(OpenAlexAPIError) as exc_info:
        client.get_work("missing")
    assert not isinstance(exc_info.value, OpenAlexPermanentError)


def test_invalid_backoff_env_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENALEX_MAILTO", _MAILTO)
    monkeypatch.setenv("OPENALEX_MAX_RETRIES", "not-a-number")
    with pytest.raises(OpenAlexAuthError, match="OPENALEX_MAX_RETRIES"):
        OpenAlexClient(transport=ScriptedTransport(()))


def _ok(payload: Mapping[str, object]) -> OpenAlexResponse:
    return OpenAlexResponse(200, {}, payload)


def _page(
    works: tuple[Mapping[str, object], ...],
    *,
    next_cursor: str | None,
) -> OpenAlexResponse:
    return OpenAlexResponse(
        200,
        {},
        {
            "meta": {"next_cursor": next_cursor, "per_page": 100, "count": len(works)},
            "results": list(works),
        },
    )


def _work_payload(work_id: str) -> dict[str, object]:
    return {
        "id": f"https://openalex.org/{work_id}",
        "doi": "https://doi.org/10.0000/example",
        "title": f"Title {work_id}",
        "display_name": f"Title {work_id}",
        "publication_year": 2026,
        "cited_by_count": 7,
        "abstract_inverted_index": {"alpha": [0], "beta": [1], "gamma": [2]},
        "referenced_works": ["https://openalex.org/W2"],
        "related_works": ["https://openalex.org/W3"],
        "open_access": {"is_oa": True},
        "authorships": [
            {
                "author": {
                    "display_name": "Ada Lovelace",
                    "id": "https://openalex.org/A1",
                    "orcid": None,
                }
            }
        ],
        "primary_location": {
            "landing_page_url": "https://example.test/work",
            "pdf_url": "https://example.test/work.pdf",
            "is_oa": True,
            "source": {"display_name": "Example Journal"},
        },
        "best_oa_location": None,
    }
