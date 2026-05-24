from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from factory.literature.api import (
    OpenAlexClient,
    OpenAlexResponse,
    OpenAlexTransport,
    RecordingOpenAlexTransport,
    ReplayOpenAlexTransport,
    TraversalPolicy,
    traverse_openalex,
)
from factory.literature.errors import OpenAlexAPIError

_MAILTO = "tester@example.edu"


class ScriptedTransport(OpenAlexTransport):
    def __init__(self, responses: tuple[OpenAlexResponse, ...]) -> None:
        self._responses = list(responses)
        self.requests: list[tuple[str, dict[str, str]]] = []

    def get_json(self, endpoint: str, params: Mapping[str, str]) -> OpenAlexResponse:
        self.requests.append((endpoint, dict(params)))
        return self._responses.pop(0)


def test_recording_then_replay_round_trips_offline(tmp_path: Path) -> None:
    fixture = tmp_path / "openalex.json"
    inner = ScriptedTransport((_ok(_work_payload("W1")),))
    recorder = RecordingOpenAlexTransport(fixture, inner=inner)
    recorded_work = OpenAlexClient(
        api_key="premium-key", mailto=_MAILTO, transport=recorder
    ).get_work("W1")
    recorder.close()

    # Replay serves the same logical request with no inner transport at all.
    replay_client = OpenAlexClient(mailto=_MAILTO, transport=ReplayOpenAlexTransport(fixture))
    replayed_work = replay_client.get_work("W1")

    assert replayed_work == recorded_work


def test_recorded_fixture_never_persists_secrets(tmp_path: Path) -> None:
    fixture = tmp_path / "openalex.json"
    recorder = RecordingOpenAlexTransport(
        fixture, inner=ScriptedTransport((_ok(_work_payload("W1")),))
    )
    OpenAlexClient(api_key="super-secret-key", mailto=_MAILTO, transport=recorder).get_work("W1")
    recorder.close()

    raw = fixture.read_text(encoding="utf-8")
    assert "super-secret-key" not in raw
    assert _MAILTO not in raw
    # The fixture key is the endpoint plus non-secret params only.
    document = json.loads(raw)
    assert all("api_key" not in key and "mailto" not in key for key in document)


def test_replay_traversal_runs_without_live_calls(tmp_path: Path) -> None:
    fixture = tmp_path / "openalex.json"
    # One seed work with no edges -> a single /works/<id> request.
    recorder = RecordingOpenAlexTransport(
        fixture, inner=ScriptedTransport((_ok(_leaf_payload("W-SEED")),))
    )
    record_client = OpenAlexClient(mailto=_MAILTO, transport=recorder)
    record_result = asyncio.run(
        traverse_openalex(
            ("W-SEED",),
            record_client,
            TraversalPolicy(
                max_depth=0,
                branch_factor=1,
                require_open_access=True,
                include_forward_citations=False,
            ),
        )
    )
    recorder.close()

    replay_client = OpenAlexClient(mailto=_MAILTO, transport=ReplayOpenAlexTransport(fixture))
    replay_result = asyncio.run(
        traverse_openalex(
            ("W-SEED",),
            replay_client,
            TraversalPolicy(
                max_depth=0,
                branch_factor=1,
                require_open_access=True,
                include_forward_citations=False,
            ),
        )
    )

    assert tuple(w.work_id for w in replay_result) == ("W-SEED",)
    assert replay_result == record_result


def test_replay_missing_entry_fails_loudly(tmp_path: Path) -> None:
    fixture = tmp_path / "openalex.json"
    fixture.write_text("{}\n", encoding="utf-8")
    client = OpenAlexClient(mailto=_MAILTO, transport=ReplayOpenAlexTransport(fixture))

    with pytest.raises(OpenAlexAPIError, match="No recorded OpenAlex response"):
        client.get_work("W-UNKNOWN")


def _ok(payload: Mapping[str, object]) -> OpenAlexResponse:
    return OpenAlexResponse(200, {}, payload)


def _leaf_payload(work_id: str) -> dict[str, object]:
    payload = _work_payload(work_id)
    payload["referenced_works"] = []
    payload["related_works"] = []
    return payload


def _work_payload(work_id: str) -> dict[str, object]:
    return {
        "id": f"https://openalex.org/{work_id}",
        "doi": "https://doi.org/10.0000/example",
        "title": f"Title {work_id}",
        "display_name": f"Title {work_id}",
        "publication_year": 2026,
        "cited_by_count": 7,
        "abstract_inverted_index": {"alpha": [0], "beta": [1]},
        "referenced_works": ["https://openalex.org/W2"],
        "related_works": ["https://openalex.org/W3"],
        "open_access": {"is_oa": True},
        "authorships": [
            {"author": {"display_name": "Ada Lovelace", "id": "https://openalex.org/A1"}}
        ],
        "primary_location": {
            "landing_page_url": "https://example.test/work",
            "pdf_url": "https://example.test/work.pdf",
            "is_oa": True,
            "source": {"display_name": "Example Journal"},
        },
        "best_oa_location": None,
    }
