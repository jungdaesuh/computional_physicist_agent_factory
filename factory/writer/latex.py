"""LaTeX document assembly + dissent side-notes + figures (spec 011 §5.8, §2).

Assembles the drafted sections into one LaTeX source, renders a margin side-note
for every preserved C3/C4 dissent anchored to the paragraph it most likely
contests (term-overlap heuristic — the local, embedding-free analogue of §5.8's
cosine match), and references the upstream figures via ``\\includegraphics``. The
UI consumes the verdict JSON (via ``embedded_council_verdict_hashes``), but the
side-notes make the dissent legible in the offline-readable source too.
"""

from __future__ import annotations

import re

from factory.artifacts import CouncilVerdict, DissentEntry
from factory.writer.drafting import SectionDraft

_WORD_RE = re.compile(r"[A-Za-z]{4,}")
# LaTeX-special characters that must be escaped in free-text evidence/dissent prose
# so the emitted source is compilable (the orchestrator owns the real compile, but
# the writer must not emit syntactically broken LaTeX). Order matters: backslash
# first so it does not double-escape the replacements that follow.
_LATEX_ESCAPES: tuple[tuple[str, str], ...] = (
    ("\\", r"\textbackslash{}"),
    ("&", r"\&"),
    ("%", r"\%"),
    ("$", r"\$"),
    ("#", r"\#"),
    ("_", r"\_"),
    ("{", r"\{"),
    ("}", r"\}"),
    ("~", r"\textasciitilde{}"),
    ("^", r"\textasciicircum{}"),
)


def escape_latex(text: str) -> str:
    """Escape LaTeX-special characters in free text (dissent/evidence prose)."""
    for raw, replacement in _LATEX_ESCAPES:
        text = text.replace(raw, replacement)
    return text


def _tokens(text: str) -> frozenset[str]:
    return frozenset(match.lower() for match in _WORD_RE.findall(text))


def _best_section_for_dissent(dissent: DissentEntry, sections: tuple[SectionDraft, ...]) -> int:
    """Index of the section whose body most overlaps the dissent text (§5.8 heuristic).

    Term-overlap (Jaccard-style intersection count) stands in for cosine similarity
    since the writer has no embedding model at write time. Ties and zero-overlap
    fall back to the Limitations section if present (dissent is a limitation), else
    the last section — the dissent is always anchored somewhere, never dropped.
    """
    dissent_tokens = _tokens(f"{dissent.view} {dissent.rationale}")
    best_index = -1
    best_overlap = 0
    for index, section in enumerate(sections):
        overlap = len(dissent_tokens & _tokens(section.body))
        if overlap > best_overlap:
            best_overlap = overlap
            best_index = index
    if best_index >= 0:
        return best_index
    for index, section in enumerate(sections):
        if section.kind == "limitations":
            return index
    return len(sections) - 1


def _dissent_marginpar(dissent: DissentEntry, council_id: str) -> str:
    """Render one preserved dissent as a LaTeX margin note (the violet UI marker)."""
    view = escape_latex(dissent.view)
    rationale = escape_latex(dissent.rationale)
    return (
        f"\\marginpar{{\\footnotesize\\textbf{{{council_id} dissent "
        f"({escape_latex(dissent.persona.value)})}}: {view} --- {rationale}}}"
    )


def _figures_block(figure_paths: tuple[str, ...]) -> str:
    """A figures section referencing each upstream figure via ``\\includegraphics``."""
    if not figure_paths:
        return ""
    lines = ["\\section{Figures}", "\\label{sec:figures}"]
    for index, raw in enumerate(figure_paths, start=1):
        name = raw.rsplit("/", 1)[-1]
        lines.append("\\begin{figure}[h]")
        lines.append(f"\\centering\\includegraphics[width=0.8\\linewidth]{{figures/{name}}}")
        lines.append(f"\\caption{{Figure {index}.}}\\label{{fig:{index}}}")
        lines.append("\\end{figure}")
    return "\n".join(lines)


def assemble_document(
    *,
    title: str,
    sections: tuple[SectionDraft, ...],
    c3_verdict: CouncilVerdict,
    c4_verdict: CouncilVerdict,
    figure_paths: tuple[str, ...],
) -> str:
    """Assemble the full LaTeX source (spec §5.8, §2).

    Sections are emitted in the order given (the document order from
    ``WriterConfig.sections``). Each preserved C3/C4 dissent is attached as a
    ``\\marginpar`` to the section it most likely contests, so the dissent rides
    next to the relevant prose. Figures follow as a trailing section.
    """
    dissent_notes: dict[int, list[str]] = {}
    verdicts = (
        (c3_verdict, c3_verdict.council_id.value),
        (c4_verdict, c4_verdict.council_id.value),
    )
    for verdict, council in verdicts:
        for dissent in verdict.preserved_dissents:
            index = _best_section_for_dissent(dissent, sections)
            dissent_notes.setdefault(index, []).append(_dissent_marginpar(dissent, council))

    parts: list[str] = [f"\\title{{{escape_latex(title)}}}", "\\maketitle"]
    for index, section in enumerate(sections):
        parts.append(f"\\section{{{section.title}}}")
        parts.append(f"\\label{{{section.anchor}}}")
        body = section.body
        for note in dissent_notes.get(index, ()):
            body = f"{body}\n{note}"
        parts.append(body)
    figures = _figures_block(figure_paths)
    if figures:
        parts.append(figures)
    return "\n\n".join(parts)
