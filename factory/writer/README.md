# Writer Module (spec 011) — RAG Run Report Generator

Turns a closed `HypothesisSpec` + its `EvidenceLedgerEntry` + C3/C4
`CouncilVerdict`s + figures into a `RunReport` artifact (LaTeX + BibTeX + embedded
verdict hashes + ordered `section_index`). **Local-only RAG**: every citation
comes from the spec-007 Paper Store (the only legal source) or the spec-012 Ledger
(internal cross-references); a fabricated `\cite` is a build-breaking integrity
failure. Every hypothesis — including falsified — produces a report; the
Negative-Result Discussion is the anti-p-hacking defense (`SPEC.md` §10 #4).

## Pipeline (`Writer.write_report`)
1. Build the retrieval query from the hypothesis (if/then, metric, relitigation).
2. Retrieve from the Paper Store → rerank → context-fit bundle (`ContextOverflow`).
3. Draft sections with the LLM in dependency order; Negative-Result Discussion is
   mandatory when `result != passed` or C4 rejected.
4. Audit every `\cite` against Paper Store + Ledger; re-draft once, then raise
   `CitationFabrication`.
5. Synthesize BibTeX from `PaperStore.get_bibtex` only.
6. Embed C3/C4 verdict hashes + render preserved-dissent margin notes.
7. Emit the immutable `RunReport` (and the on-disk bundle when `artifacts_root` is
   given).

## Mock-mode example (no API key)
```python
from factory.writer import Writer
from factory.writer.fixtures import load_fixture

fx = load_fixture("sample_falsified")
writer = Writer.mock_writer()              # 20-paper PaperStore.mock + MockLLMClient
report = writer.write_report(
    fx.hypothesis, fx.evidence, fx.c3_verdict, fx.c4_verdict,
    figure_paths=(), cycle_id="demo",
)
assert any(s.kind == "negative_result" for s in report.section_index)
```

## CLI
```bash
python -m factory.writer write --hypothesis-fixture sample_passed
python -m factory.writer show-bundle --hypothesis-fixture sample_falsified
python -m factory.writer audit-citations --hypothesis-fixture sample_passed --tex report.tex --bib references.bib
python -m factory.writer replay --hypothesis-fixture sample_inconclusive
```

## Errors (spec §6)
`PaperStoreEmpty` · `CitationFabrication` · `ContextOverflow` ·
`NoCouncilVerdictsToEmbed` · `LatexCompileFailed` — all subclass `WriterError`
(→ `FactoryError`). Debugging: `docs/runbooks/writer-debugging.md`.
