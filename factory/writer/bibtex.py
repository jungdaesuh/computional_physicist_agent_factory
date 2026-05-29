"""BibTeX synthesis from frozen Paper Store records (spec 011 §5.7).

The bibliography is assembled *only* from ``PaperStore.get_bibtex(work_id)`` — the
frozen, cached OpenAlex record the literature module owns. The writer never mints
or mutates a BibTeX entry: doing so would let a citation drift from the corpus
(SSOT violation) or fabricate a reference. Internal Ledger cross-references are
NOT bibliography entries (they are not peer-reviewed literature; §5.6) and are
deliberately excluded here — they render as plain-text provenance notes.
"""

from __future__ import annotations

import re

from factory.literature import PaperStore
from factory.writer.types import RetrievedChunk

_KEY_RE = re.compile(r"@(\w+)\{([^,]+),")


def _rekey(bibtex_entry: str, expected_key: str) -> str:
    """Force the entry's cite-key to ``expected_key`` (the key the prose cites).

    The Paper Store mints the key from the work id; the writer cites that same key
    (see ``retrieval._citation_key``), so they normally agree. This guards the edge
    where they differ by rewriting only the key token, leaving every field value
    untouched (the writer still never mutates field *content* — §5.7).
    """
    match = _KEY_RE.search(bibtex_entry)
    if match is None or match.group(2).strip() == expected_key:
        return bibtex_entry
    start, end = match.span(2)
    return bibtex_entry[:start] + expected_key + bibtex_entry[end:]


def synthesize_bibliography(
    paper_store: PaperStore, chunks: tuple[RetrievedChunk, ...]
) -> str:
    """Return the BibTeX bibliography for the bundle's papers, key-sorted + deduped.

    Pulls each cited paper's frozen entry via ``PaperStore.get_bibtex(work_id)``.
    A paper the store has no BibTeX for is omitted (the citation audit, not this
    function, decides whether a missing key is a fabrication). Deterministic:
    entries are unique by cite-key and sorted, so the same bundle always produces
    byte-identical BibTeX (stable RunReport hash).
    """
    by_key: dict[str, str] = {}
    for chunk in chunks:
        if not paper_store.has_bibtex(chunk.work_id):
            continue
        entry = _rekey(paper_store.get_bibtex(chunk.work_id).strip(), chunk.citation_key)
        by_key[chunk.citation_key] = entry
    return "\n\n".join(by_key[key] for key in sorted(by_key))


def bibtex_keys(bibtex: str) -> tuple[str, ...]:
    """Every cite-key declared in a BibTeX string (for the citation audit)."""
    return tuple(match.group(2).strip() for match in _KEY_RE.finditer(bibtex))


# --------------------------------------------------------------------------
# LEGACY (transitional) — consumed only by the pre-W4b G5 template path
# (``factory.writer.rag_compiler``). The real Writer uses
# ``synthesize_bibliography`` above (Paper Store-sourced). This helper, the
# ``rag_compiler`` template, and ``related.py`` are removed by W4b when G5 cuts
# over to ``Writer.write_report``; kept now so the state-machine seam (which this
# module must not edit) and the suite stay green. See the W4b flag in the build
# report.
# --------------------------------------------------------------------------


def extract_bibtex(records: tuple[object, ...]) -> str:
    """Legacy BibTeX from caller ``PaperRecord``s (pre-W4b G5 template path only).

    Rejects records lacking a DOI or citation key. The real Writer never uses this;
    ``synthesize_bibliography`` pulls from ``PaperStore.get_bibtex`` instead.
    """
    from factory.writer.errors import WriterError
    from factory.writer.related import PaperRecord

    entries: list[str] = []
    typed = tuple(record for record in records if isinstance(record, PaperRecord))
    for record in sorted(typed, key=lambda item: item.citation_key or item.paper_id):
        if record.doi is None or record.doi.strip() == "":
            raise WriterError(f"BibTeX record missing DOI: {record.paper_id}")
        if record.citation_key is None or record.citation_key.strip() == "":
            raise WriterError(f"BibTeX record missing citation key: {record.paper_id}")
        authors = " and ".join(record.authors) if record.authors else "Unknown"
        entries.append(
            "\n".join(
                (
                    f"@article{{{record.citation_key},",
                    f"  title = {{{record.title}}},",
                    f"  author = {{{authors}}},",
                    f"  year = {{{record.year}}},",
                    f"  doi = {{{record.doi}}}",
                    "}",
                )
            )
        )
    return "\n\n".join(entries)
