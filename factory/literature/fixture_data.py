"""Loaders for the deterministic literature fixtures (spec 007 §10).

The fixtures under ``factory/literature/fixtures/`` are the single source of mock
data for CLI ``--mock-mode``, the state-machine mock path, and tests:

  - ``graph.json``            — a typed OpenAlex graph snippet (two citation-
                                disconnected clusters + a contradiction pair + a
                                null-result paper) that exercises all four gap
                                detectors against REAL analysis.
  - ``evidence_transcript.json`` — a ``FileClient`` transcript that replays an LLM
                                gap-judge confirmation without a live call.
  - ``bibtex.bib``            — a canned synthesized BibTeX entry for reference.

Loading is deterministic and never touches the network.
"""

from __future__ import annotations

import json
from pathlib import Path

from factory.literature.client import OpenAlexAuthor, OpenAlexWork

_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
GRAPH_FIXTURE_PATH = _FIXTURES_DIR / "graph.json"
EVIDENCE_TRANSCRIPT_PATH = _FIXTURES_DIR / "evidence_transcript.json"
BIBTEX_FIXTURE_PATH = _FIXTURES_DIR / "bibtex.bib"


def load_fixture_works() -> dict[str, OpenAlexWork]:
    """Return the fixture graph as an ``{work_id: OpenAlexWork}`` mapping."""
    document = _read_graph_document()
    works = _list(document.get("works"))
    parsed = [_work_from_fixture(item) for item in works]
    return {work.work_id: work for work in parsed}


def fixture_seed_work_id() -> str:
    """Return the canonical seed Work ID for the fixture graph."""
    document = _read_graph_document()
    seed = document.get("seed_work_id")
    if not isinstance(seed, str) or seed == "":
        raise ValueError("graph fixture missing string seed_work_id")
    return seed


def _read_graph_document() -> dict[str, object]:
    payload: object = json.loads(GRAPH_FIXTURE_PATH.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("graph fixture must be a JSON object")
    return payload


def _work_from_fixture(item: object) -> OpenAlexWork:
    if not isinstance(item, dict):
        raise ValueError("graph fixture work must be an object")
    return OpenAlexWork(
        work_id=_str(item, "work_id"),
        title=_str(item, "title"),
        abstract=_str(item, "abstract", allow_empty=True),
        referenced_work_ids=_str_tuple(item.get("referenced_work_ids")),
        related_work_ids=_str_tuple(item.get("related_work_ids")),
        is_open_access=_bool(item, "is_open_access"),
        doi=_opt_str(item.get("doi")),
        citation_count=_int(item, "citation_count"),
        publication_year=_opt_int(item.get("publication_year")),
        authors=_authors(item.get("authors")),
        venue=_opt_str(item.get("venue")),
        pdf_url=_opt_str(item.get("pdf_url")),
        landing_page_url=_opt_str(item.get("landing_page_url")),
    )


def _authors(value: object) -> tuple[OpenAlexAuthor, ...]:
    authors: list[OpenAlexAuthor] = []
    for item in _list(value):
        if not isinstance(item, dict):
            raise ValueError("graph fixture author must be an object")
        authors.append(
            OpenAlexAuthor(
                name=_str(item, "name"),
                openalex_id=_opt_str(item.get("openalex_id")),
                orcid=_opt_str(item.get("orcid")),
            )
        )
    return tuple(authors)


def _list(value: object) -> tuple[object, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError("graph fixture list field must be a list")
    return tuple(value)


def _str(payload: dict[str, object], key: str, *, allow_empty: bool = False) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or (value == "" and not allow_empty):
        raise ValueError(f"graph fixture field {key} must be a non-empty string")
    return value


def _opt_str(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("graph fixture optional string field must be a string")
    return value


def _str_tuple(value: object) -> tuple[str, ...]:
    items: list[str] = []
    for item in _list(value):
        if not isinstance(item, str):
            raise ValueError("graph fixture id list must contain strings")
        items.append(item)
    return tuple(items)


def _bool(payload: dict[str, object], key: str) -> bool:
    value = payload.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"graph fixture field {key} must be a bool")
    return value


def _int(payload: dict[str, object], key: str) -> int:
    value = payload.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"graph fixture field {key} must be an integer")
    return value


def _opt_int(value: object) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError("graph fixture optional int field must be an integer")
    return value


__all__ = [
    "BIBTEX_FIXTURE_PATH",
    "EVIDENCE_TRANSCRIPT_PATH",
    "GRAPH_FIXTURE_PATH",
    "fixture_seed_work_id",
    "load_fixture_works",
]
