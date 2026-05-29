"""ExtractedEvidence v1 schema and content-derived extraction (spec 007 §4.3).

The ``ExtractedEvidence`` record is the structured slice of a promoted paper that
downstream gap mining (this module) and the RAG writer (spec 011) consume. It is
frozen and round-trips losslessly through ``to_json_object`` / ``from_json_object``
so it can be persisted in ``evidence.json`` and re-read by the PaperStore.

Two extraction paths share one output contract:

  - The deterministic extractor (:func:`extract_evidence`) parses methods,
    simulators, datasets, numerical results (value + unit), and limitation /
    negative-result sentences out of a paper's title + abstract + OCR text using
    physics-domain lexicons and bounded regular expressions. It needs no network
    and is the production floor — every promoted paper gets real evidence even
    when no LLM budget is available.
  - The LLM-assisted refiner (:class:`EvidenceExtractor` wrapping a
    ``GapJudge``) is layered on top when a budget-gated judge is supplied; it can
    add stated *claims* (which need natural-language understanding the regex floor
    deliberately does not fabricate). The judge call is gated by the shared cost
    ceiling, and tests replay it through ``FileClient`` — never a live call.

Numbers extracted here are evidence *about the literature*, not simulator
parameters: they never cross the hard boundary (spec §5.6). Gap mining reads them
to reason about HOW papers relate, not to seed WHERE to search.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field

# --------------------------------------------------------------------------
# Domain lexicons (SSOT for the deterministic extractor)
#
# Externally-owned vocabulary: the set of method/simulator/dataset terms a
# physics-literature extractor should recognise is a domain decision, kept here
# as one frozen table rather than scattered through the parsing code. Each entry
# is matched case-insensitively as a whole token sequence.
# --------------------------------------------------------------------------

_METHOD_TERMS: tuple[str, ...] = (
    "finite element",
    "finite difference",
    "finite volume",
    "spectral method",
    "monte carlo",
    "molecular dynamics",
    "density functional theory",
    "gradient descent",
    "bayesian optimization",
    "bayesian optimisation",
    "genetic algorithm",
    "neural network",
    "machine learning",
    "surrogate model",
    "adjoint method",
    "perturbation theory",
    "variational method",
    "stochastic optimization",
    "stochastic optimisation",
    "gyrokinetic",
    "magnetohydrodynamic",
)

_SIMULATOR_TERMS: tuple[str, ...] = (
    "vmec",
    "simsopt",
    "gx",
    "stella",
    "gene",
    "spec",
    "desc",
    "regcoil",
    "focus",
    "booz_xform",
    "terpsichore",
    "castor",
    "nimrod",
    "m3d-c1",
    "openmc",
    "lammps",
    "openfoam",
)

_DATASET_TERMS: tuple[str, ...] = (
    "imagenet",
    "materials project",
    "qm9",
    "iter",
    "w7-x",
    "ncsx",
    "hsx",
    "lhd",
    "diii-d",
    "jet",
    "mast",
    "openalex",
)

# A limitation / negative-result sentence is one that carries an explicit
# null/shortfall marker. The phrases are ordered most-specific first so the
# matched marker reported in evidence is the strongest signal present.
_LIMITATION_MARKERS: tuple[str, ...] = (
    "no significant",
    "not significant",
    "no statistically significant",
    "failed to",
    "does not",
    "did not",
    "could not",
    "without success",
    "remains unsolved",
    "remains an open",
    "limitation",
    "limited to",
    "negative result",
    "null result",
    "inconclusive",
    "unable to",
)

# value + unit: a signed decimal (optionally in scientific notation or with a %)
# immediately followed by a recognised physical unit token. Bounded and anchored
# so it cannot run away on adversarial text.
_NUMERIC_UNIT_PATTERN = re.compile(
    r"(?P<value>[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*"
    r"(?P<unit>%|tesla|kev|mev|gev|ev|kelvin|kg|km|cm|mm|nm|µm|um|hz|khz|mhz|ghz|"
    r"seconds|second|ms|µs|us|ns|tflops|teslas|amperes|ampere|watts|watt|joules|joule)\b",
    re.IGNORECASE,
)

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_WORD_SPLIT = re.compile(r"[a-z0-9µ_][a-z0-9µ\-_.]*")
_MAX_CLAIMS = 8
_MAX_LIMITATIONS = 8
_MAX_NUMERICS = 12


class NumericResult(BaseModel):
    """One numerical result extracted from paper text: a value, its unit, context."""

    model_config = ConfigDict(frozen=True)

    value: float
    unit: str
    context: str

    def to_json_object(self) -> dict[str, object]:
        return {"value": self.value, "unit": self.unit, "context": self.context}


class ExtractedEvidence(BaseModel):
    """v1 frozen evidence record carried on a PaperStoreEntry (spec 007 §3 / §4.3).

    Captures the structured slice of a paper that gap mining and the RAG writer
    rely on: stated ``claims``, ``methods`` used, ``simulators`` referenced,
    ``datasets`` referenced, ``numerical_results`` (value + unit), and explicit
    ``limitations`` / negative results. All collections are deduplicated and
    order-stable so two extractions of the same text are byte-identical (the
    PaperStore re-derives and compares evidence on read).
    """

    model_config = ConfigDict(frozen=True)

    work_id: str
    claims: tuple[str, ...] = Field(default_factory=tuple)
    methods: tuple[str, ...] = Field(default_factory=tuple)
    simulators: tuple[str, ...] = Field(default_factory=tuple)
    datasets: tuple[str, ...] = Field(default_factory=tuple)
    numerical_results: tuple[NumericResult, ...] = Field(default_factory=tuple)
    limitations: tuple[str, ...] = Field(default_factory=tuple)

    @property
    def has_negative_result(self) -> bool:
        """True iff the paper states at least one limitation / null result."""
        return bool(self.limitations)

    def to_json_object(self) -> dict[str, object]:
        """Stable JSON object for ``evidence.json`` (keys sorted on dump)."""
        return {
            "work_id": self.work_id,
            "claims": list(self.claims),
            "methods": list(self.methods),
            "simulators": list(self.simulators),
            "datasets": list(self.datasets),
            "numerical_results": [item.to_json_object() for item in self.numerical_results],
            "limitations": list(self.limitations),
        }

    @classmethod
    def from_json_object(cls, payload: dict[str, object]) -> ExtractedEvidence:
        """Load an evidence record written by :meth:`to_json_object`."""
        return cls(
            work_id=_required_str(payload, "work_id"),
            claims=_str_tuple(payload.get("claims")),
            methods=_str_tuple(payload.get("methods")),
            simulators=_str_tuple(payload.get("simulators")),
            datasets=_str_tuple(payload.get("datasets")),
            numerical_results=tuple(
                _numeric_from_json(item) for item in _list(payload.get("numerical_results"))
            ),
            limitations=_str_tuple(payload.get("limitations")),
        )


def extract_evidence(
    work_id: str,
    *,
    title: str,
    abstract: str,
    text: str,
    extra_claims: Sequence[str] = (),
) -> ExtractedEvidence:
    """Deterministically extract structured evidence from a paper's text.

    ``extra_claims`` lets an LLM refiner inject natural-language claims it parsed
    (the regex floor does not fabricate claims). Everything else is derived from
    ``title``/``abstract``/``text`` with the domain lexicons above, so the result
    is reproducible and content-dependent.
    """
    corpus = "\n".join(part for part in (title, abstract, text) if part)
    lowered = corpus.lower()
    tokens = set(_WORD_SPLIT.findall(lowered))
    methods = _match_terms(lowered, _METHOD_TERMS)
    simulators = _match_terms(lowered, _SIMULATOR_TERMS, tokens=tokens)
    datasets = _match_terms(lowered, _DATASET_TERMS, tokens=tokens)
    numerics = _extract_numeric_results(corpus)
    limitations = _extract_limitations(corpus)
    claims = _dedup(tuple(extra_claims))[:_MAX_CLAIMS]
    return ExtractedEvidence(
        work_id=work_id,
        claims=claims,
        methods=methods,
        simulators=simulators,
        datasets=datasets,
        numerical_results=numerics,
        limitations=limitations,
    )


def _match_terms(
    lowered: str,
    terms: tuple[str, ...],
    *,
    tokens: set[str] | None = None,
) -> tuple[str, ...]:
    """Return the lexicon terms present in ``lowered``, order-stable + deduped.

    Single-word terms are matched against the pre-split token set (so ``spec``
    matches the word ``spec`` but not ``specification``); multi-word terms are
    matched as substrings since they cannot collide with a longer single token.
    """
    found: list[str] = []
    for term in terms:
        is_multiword = " " in term or "-" in term or "_" in term
        if is_multiword:
            matched = term in lowered
        elif tokens is not None:
            matched = term in tokens
        else:
            matched = term in lowered
        if matched:
            found.append(term)
    return _dedup(tuple(found))


def _extract_numeric_results(corpus: str) -> tuple[NumericResult, ...]:
    """Extract bounded value+unit numeric results with their sentence context."""
    results: list[NumericResult] = []
    seen: set[tuple[float, str]] = set()
    for sentence in _SENTENCE_SPLIT.split(corpus):
        for match in _NUMERIC_UNIT_PATTERN.finditer(sentence):
            value = float(match.group("value"))
            unit = match.group("unit").lower()
            key = (value, unit)
            if key in seen:
                continue
            seen.add(key)
            results.append(NumericResult(value=value, unit=unit, context=sentence.strip()))
            if len(results) >= _MAX_NUMERICS:
                return tuple(results)
    return tuple(results)


def _extract_limitations(corpus: str) -> tuple[str, ...]:
    """Return sentences that carry an explicit limitation / null-result marker."""
    limitations: list[str] = []
    for sentence in _SENTENCE_SPLIT.split(corpus):
        stripped = sentence.strip()
        lowered = stripped.lower()
        if any(marker in lowered for marker in _LIMITATION_MARKERS):
            limitations.append(stripped)
            if len(limitations) >= _MAX_LIMITATIONS:
                break
    return _dedup(tuple(limitations))


def _dedup(values: tuple[str, ...]) -> tuple[str, ...]:
    """Order-preserving dedup of non-empty stripped strings."""
    return tuple(dict.fromkeys(value for value in values if value))


def _required_str(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or value == "":
        raise ValueError(f"ExtractedEvidence field {key} must be a non-empty string")
    return value


def _str_tuple(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError("ExtractedEvidence list field must be a list")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError("ExtractedEvidence list field must contain strings")
        items.append(item)
    return tuple(items)


def _list(value: object) -> tuple[object, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError("ExtractedEvidence numerical_results must be a list")
    return tuple(value)


def _numeric_from_json(payload: object) -> NumericResult:
    if not isinstance(payload, dict):
        raise ValueError("ExtractedEvidence numeric result must be an object")
    value = payload.get("value")
    unit = payload.get("unit")
    context = payload.get("context")
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError("numeric result value must be a number")
    if not isinstance(unit, str) or not isinstance(context, str):
        raise ValueError("numeric result unit/context must be strings")
    return NumericResult(value=float(value), unit=unit, context=context)


__all__ = ["ExtractedEvidence", "NumericResult", "extract_evidence"]
