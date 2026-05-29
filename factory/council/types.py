# types.py — Module-local types for council
#
# Defines internal or local types specific to the council module.
# Do not store shared artifacts here; those live in factory/artifacts/

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

from factory.artifacts import ArtifactHash, HypothesisId, PersonaName
from factory.council.errors import CouncilError
from factory.paths import config_file

# A scalar permitted inside a legacy context mapping. Retained so the
# backward-compatible ``CouncilContext.from_mapping`` path keeps a precise type
# for the dict the state machine passes (spec 003 / W1-C) until W4b migrates it.
CouncilContextValue = str | int | float | bool | None

_ARTIFACT_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class CouncilContext:
    """Typed, immutable context envelope passed into deliberation prompts.

    The parent artifact is serialized once as canonical JSON so the council
    boundary never accepts an untyped mutable mapping (spec 001 §3). This is the
    single source of truth for the context a deliberation reasons over:
      - ``parent_artifact_type``: the artifact-kind label of the parent (e.g.
        ``"HypothesisSpec"``); ``""`` when no typed parent is supplied.
      - ``parent_artifact_hash``: the parent's 64-hex content hash, flowed into
        the verdict's provenance edges; ``None`` when there is no parent.
      - ``serialized_parent_json``: the parent rendered as JSON text; this is the
        exact ``{context}`` substituted into every persona prompt.
      - ``hypothesis_id``: the hypothesis this deliberation belongs to. Load-
        bearing: ``Council.deliberate`` keys per-hypothesis budget spend on it
        (W1-C contract §2). ``None`` runs the deliberation untracked.

    Construct directly, or via :meth:`from_mapping` for the legacy dict path the
    state machine still uses (migrated to typed construction in W4b).
    """

    parent_artifact_type: str
    parent_artifact_hash: ArtifactHash | None
    serialized_parent_json: str
    hypothesis_id: HypothesisId | None = None

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, CouncilContextValue]) -> CouncilContext:
        """Build a typed context from the legacy scalar mapping (backward-compat).

        The state machine (spec 003) and the CLI still pass an untyped
        ``{"hypothesis_id": ..., "gate": ...}`` dict per the W1-C contract. This
        adapter is the single conversion point: the whole mapping becomes the
        serialized parent JSON (so prompt rendering is unchanged), the
        ``hypothesis_id`` key drives budget keying, and a 64-hex
        ``parent_artifact_hash`` key — when present — becomes the typed provenance
        edge. ``parent_artifact_type`` is read from a ``parent_artifact_type`` key
        when supplied, else left empty. Removed once W4b migrates callers to
        construct :class:`CouncilContext` directly.
        """
        raw_hypothesis = mapping.get("hypothesis_id")
        hypothesis_id = (
            HypothesisId(str(raw_hypothesis)) if raw_hypothesis is not None else None
        )

        raw_hash = mapping.get("parent_artifact_hash")
        parent_artifact_hash: ArtifactHash | None = None
        if isinstance(raw_hash, str) and _ARTIFACT_HASH_RE.match(raw_hash):
            parent_artifact_hash = raw_hash

        raw_type = mapping.get("parent_artifact_type")
        parent_artifact_type = raw_type if isinstance(raw_type, str) else ""

        return cls(
            parent_artifact_type=parent_artifact_type,
            parent_artifact_hash=parent_artifact_hash,
            serialized_parent_json=json.dumps(dict(mapping), indent=2),
            hypothesis_id=hypothesis_id,
        )


@dataclass(frozen=True)
class ModelSpec:
    """One frontier model from one vendor, routed through OpenRouter."""

    openrouter_id: str  # e.g. "openai/gpt-5.5"
    vendor: Literal["openai", "anthropic", "google", "x-ai"]
    timeout_s: float = 60.0
    max_tokens: int = 4096


@dataclass(frozen=True)
class CouncilLineup:
    """A council lineup is a fixed 4-vendor frontier set + persona assignment.

    Heterogeneity requirements (enforced at construction):
      - len(models) == 4
      - {m.vendor for m in models} == {"openai", "anthropic", "google", "x-ai"}
        (exactly one model per vendor; vendor heterogeneity is the defense)
      - persona_assignment.keys() == {m.openrouter_id for m in models}
        (every model has an assigned persona)
      - len(set(persona_assignment.values())) >= 3
        (>=3 distinct personas across the 4 calls)
      - sum(1 for p in persona_assignment.values() if p == PersonaName.PESSIMIST) >= 2
        (Pessimist persona must be over-weighted - assigned to >=2 models)
    """

    models: Sequence[ModelSpec]  # exactly 4, one per vendor
    persona_assignment: dict[str, PersonaName]  # openrouter_id → persona
    chairman_policy: Literal["random", "round_robin", "weighted_by_cost"]

    def __post_init__(self) -> None:
        """Enforces lineup invariants."""
        if len(self.models) != 4:
            raise CouncilError(f"Lineup must contain exactly 4 models, got {len(self.models)}")

        vendors = {m.vendor for m in self.models}
        expected_vendors = {"openai", "anthropic", "google", "x-ai"}
        if vendors != expected_vendors:
            raise CouncilError(
                "Lineup must have exactly one model per vendor "
                f"in {expected_vendors}, got {vendors}"
            )

        model_ids = {m.openrouter_id for m in self.models}
        assigned_model_ids = set(self.persona_assignment.keys())
        if model_ids != assigned_model_ids:
            raise CouncilError(
                f"Persona assignment keys {assigned_model_ids} must match model IDs {model_ids}"
            )

        personas = set(self.persona_assignment.values())
        if len(personas) < 3:
            raise CouncilError(
                f"Lineup must cover >=3 distinct personas, got {len(personas)} ({personas})"
            )

        pessimist_count = sum(
            1 for p in self.persona_assignment.values() if p == PersonaName.PESSIMIST
        )
        if pessimist_count < 2:
            raise CouncilError(
                "Lineup must over-weight Pessimist persona "
                f"(assigned >= 2 times), got {pessimist_count}"
            )


@dataclass(frozen=True)
class FirstOpinion:
    """Stage 1 structured opinion from a council member."""

    openrouter_id: str
    vendor: str
    persona: PersonaName
    view: str
    self_rank: int


@dataclass(frozen=True)
class ProbeResult:
    """Outcome of running a single calibration probe."""

    probe_id: str
    question: str
    responses_by_model: dict[str, str]  # openrouter_id → response text
    responses_by_persona: dict[PersonaName, list[str]]  # persona → list of responses
    disagreement_rate: float  # 1 - max pairwise cosine similarity


@dataclass(frozen=True)
class CalibrationReport:
    """Aggregated calibration results across a probe set."""

    probe_results: list[ProbeResult]
    overall_disagreement_rate: float
    flagged_sycophancy: bool
    notes: list[str]


@dataclass(frozen=True)
class CouncilThresholds:
    """The three calibratable decision thresholds, loaded once from config.

    Each is calibrated against a pinned open-weight model (spec 001 §5.3–§5.5),
    so they are externally-owned behaviour config — externalizing them is what
    makes re-calibration possible without a code change. See
    ``config/council/thresholds.yaml`` for the per-field calibration provenance.

      - ``sycophancy_threshold``: max Stage-1 pairwise cosine that fires
        ``CouncilSycophancyDetected`` (default 0.85).
      - ``calibration_floor``: minimum overall disagreement-rate for a lineup to
        pass calibration (default 0.40).
      - ``nli_contradiction_threshold``: P(contradiction) at/above which a first
        opinion is a material dissent the chairman must preserve (default 0.60).
    """

    sycophancy_threshold: float = 0.85
    calibration_floor: float = 0.40
    nli_contradiction_threshold: float = 0.60

    @classmethod
    def load(cls, path: Path | None = None) -> CouncilThresholds:
        """Load the thresholds from ``config/council/thresholds.yaml``.

        A missing key falls back to the dataclass default; a present-but-non-
        numeric value is a loud configuration fault (``CouncilError``) rather
        than a silent default, because a miscalibrated threshold silently
        disables the anti-sycophancy defense.
        """
        resolved = path if path is not None else config_file("council", "thresholds.yaml")
        with open(resolved, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if not isinstance(data, Mapping):
            raise CouncilError(f"council thresholds config must be a mapping: {resolved}")

        def _read(key: str, default: float) -> float:
            if key not in data:
                return default
            value = data[key]
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise CouncilError(
                    f"council threshold {key!r} must be numeric, got {value!r}"
                )
            return float(value)

        return cls(
            sycophancy_threshold=_read("sycophancy_threshold", 0.85),
            calibration_floor=_read("calibration_floor", 0.40),
            nli_contradiction_threshold=_read("nli_contradiction_threshold", 0.60),
        )
