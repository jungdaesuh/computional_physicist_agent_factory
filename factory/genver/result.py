# result.py — GenVerResult artifact + outcome taxonomy for the generator-verifier.
#
# GenVerResult is an _ArtifactBase subclass (NOT a frozen dataclass) so the
# generator-verifier output joins the content-addressed provenance chain: it is
# hashed over its content, links to its parent ExperimentSpec via parent_hashes,
# and exposes verify_self() as the integrity gate the consuming adapter calls on
# read. This overrides spec 008's "not a top-level artifact" note (reconciled in
# the W2-C docs PR) in favor of auditability.
#
# Layering: genver sits BELOW state_machine in the import-linter layer contract,
# so this module exposes only the genver-local GenVerOutcome enum + a string
# terminal_status. The GenVerOutcome -> GateOutcome mapping is owned by the W2-B
# dispatch adapter, which legally lives above genver. There is intentionally no
# to_gate_outcome() here (it would require importing factory.state_machine and
# invert the layer).

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import StrEnum
from typing import Literal, Self

from factory.artifacts import ArtifactHash, HypothesisId, _ArtifactBase

ProgressKind = Literal["first_feasible", "improved", "regressed", "flat"]


def derive_progress_kind(
    pre_best_feasibility: float | None,
    post_best_feasibility: float | None,
) -> ProgressKind:
    """Classify cycle progress from pre/post best-feasibility (spec 008 §4.6)."""
    if pre_best_feasibility is None and post_best_feasibility is not None:
        return "first_feasible"
    if pre_best_feasibility is None or post_best_feasibility is None:
        return "flat"
    delta = post_best_feasibility - pre_best_feasibility
    if delta > 0:
        return "improved"
    if delta < 0:
        return "regressed"
    return "flat"

# Content-addressed placeholder; replaced by compute_hash() at construction time
# via model_copy(update=...). Mirrors factory/literature/miner.py:20.
_ZERO_HASH: ArtifactHash = "0" * 64


class GenVerOutcome(StrEnum):
    """Terminal outcome of a genver run (genver-local; W2-B maps to GateOutcome).

    Eight values. The W2-B G2.5/G4 dispatch adapter owns the canonical
    GenVerOutcome -> GateOutcome table (see w2g-genver-contract.md).
    """

    PROMOTED = "promoted"  # >=1 candidate boundary atomically promoted to the ledger
    PROMOTED_NO_CANDIDATES = "promoted_no_candidates"  # agent finished cleanly, nothing to promote
    INTRACTABLE_MAX_TURNS = "intractable_max_turns"  # loop hit max_turns with no terminal
    INTRACTABLE_TOOL_REJECTED = "intractable_tool_rejected"  # a tool call failed validation
    INTRACTABLE_STAGE_FAILED = "intractable_stage_failed"  # a verification stage failed
    INTRACTABLE_SANDBOX_FAILED = "intractable_sandbox_failed"  # sandbox could not execute
    COST_CAPPED = "cost_capped"  # cost cap / budget headroom would be breached
    STOPPED_BY_AGENT = "stopped_by_agent"  # agent voluntarily stopped the run


class GeneratedFile(_ArtifactBase):
    """One promoted candidate file: relative path + content sha256 + size."""

    artifact_type: Literal["GeneratedFile"] = "GeneratedFile"
    relpath: str  # path relative to sandbox_dir (POSIX, no leading slash, no '..')
    sha256: str  # sha256 hex of the promoted file's bytes
    size_bytes: int

    @classmethod
    def build_entry(cls, *, relpath: str, data: bytes) -> Self:
        """Construct a content-addressed manifest entry from a file's raw bytes."""
        entry = cls(
            created_at=datetime.now(),
            provenance_hash=_ZERO_HASH,
            relpath=relpath,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
        )
        return entry.model_copy(update={"provenance_hash": entry.compute_hash()})

    @classmethod
    def build_promoted(cls, *, relpath: str, sha256: str, size_bytes: int) -> Self:
        """Construct a manifest entry from an already-computed candidate sha256.

        Used after atomic promotion, where the candidate's content sha256 (the
        ledger dedup key) is already known and the staging file has been wiped.
        """
        entry = cls(
            created_at=datetime.now(),
            provenance_hash=_ZERO_HASH,
            relpath=relpath,
            sha256=sha256,
            size_bytes=size_bytes,
        )
        return entry.model_copy(update={"provenance_hash": entry.compute_hash()})


class StageOutcome(_ArtifactBase):
    """Result of one verification stage run inside the sandbox."""

    artifact_type: Literal["StageOutcome"] = "StageOutcome"
    stage_name: str
    passed: bool
    exit_code: int | None
    timed_out: bool = False
    truncated_stdout_sha256: str | None = None  # sha256 of (truncated) stdout; no raw blob stored
    isolation_level: Literal["kernel", "degraded"] | None = None

    @classmethod
    def build_stage(
        cls,
        *,
        stage_name: str,
        passed: bool,
        exit_code: int | None,
        timed_out: bool = False,
        truncated_stdout_sha256: str | None = None,
        isolation_level: Literal["kernel", "degraded"] | None = None,
    ) -> Self:
        """Construct a content-addressed verification stage outcome."""
        stage = cls(
            created_at=datetime.now(),
            provenance_hash=_ZERO_HASH,
            stage_name=stage_name,
            passed=passed,
            exit_code=exit_code,
            timed_out=timed_out,
            truncated_stdout_sha256=truncated_stdout_sha256,
            isolation_level=isolation_level,
        )
        return stage.model_copy(update={"provenance_hash": stage.compute_hash()})


class GenVerResult(_ArtifactBase):
    """Content-addressed result of a generator-verifier run.

    Inherits ``created_at``, ``provenance_hash``, ``parent_hashes``,
    ``schema_version`` from _ArtifactBase. The hash covers all content fields
    below (each GeneratedFile binds its file bytes via ``sha256``), so the
    result is reproducible and tamper-evident. ``parent_hashes`` links to the
    ExperimentSpec this run built for.
    """

    artifact_type: Literal["GenVerResult"] = "GenVerResult"
    hypothesis_id: HypothesisId
    experiment_spec_hash: ArtifactHash  # parent: the ExperimentSpec it built a harness for
    outcome: GenVerOutcome
    terminal_status: str  # granular forensic mirror of outcome (== outcome.value here)
    generated_files: tuple[GeneratedFile, ...]  # promoted candidate manifest + per-file sha256
    stage_outcomes: tuple[StageOutcome, ...]  # sandbox run_python execution outcomes
    iteration_count: int  # turns executed (len(records))
    cost_usd: float
    total_tokens: int
    sandbox_relpath: str  # sandbox/NNN relative to runs/<cycle-id>/
    diagnostic: str  # human-readable terminal reason
    isolation_level: Literal["kernel", "degraded"]  # sandbox isolation actually applied
    # --- spec 008 recorder schema (FIX_PLAN §27.1) --------------------------
    promoted_candidate_shas: tuple[str, ...] = ()  # candidates enqueued this cycle
    skipped_duplicate_count: int = 0  # sha-collision duplicates (tracked separately)
    skipped_invalid_count: int = 0  # candidates that failed validation (all-or-none)
    progress_kind: ProgressKind = "flat"  # first_feasible / improved / regressed / flat
    feasibility_delta: float | None = None  # post - pre best_feasibility (None if pre is None)
    error_type: str | None = None  # taxonomized error_type (spec 008 §6), None on success

    @classmethod
    def build(
        cls,
        *,
        hypothesis_id: HypothesisId,
        experiment_spec_hash: ArtifactHash,
        outcome: GenVerOutcome,
        generated_files: tuple[GeneratedFile, ...],
        stage_outcomes: tuple[StageOutcome, ...],
        iteration_count: int,
        cost_usd: float,
        total_tokens: int,
        sandbox_relpath: str,
        diagnostic: str,
        isolation_level: Literal["kernel", "degraded"],
        parent_hashes: tuple[ArtifactHash, ...] = (),
        created_at: datetime | None = None,
        promoted_candidate_shas: tuple[str, ...] = (),
        skipped_duplicate_count: int = 0,
        skipped_invalid_count: int = 0,
        progress_kind: ProgressKind = "flat",
        feasibility_delta: float | None = None,
        error_type: str | None = None,
    ) -> Self:
        """Construct a GenVerResult and stamp its content-addressed provenance hash.

        ``terminal_status`` mirrors ``outcome.value`` (the granular forensic
        string). ``parent_hashes`` defaults to ``(experiment_spec_hash,)`` so the
        lineage links the input ExperimentSpec to this output; callers may pass
        additional parents (e.g. a HypothesisSpec hash) explicitly. The
        spec-008 recorder fields default to a no-candidate, flat-progress cycle.
        """
        parents = parent_hashes if parent_hashes else (experiment_spec_hash,)
        result = cls(
            created_at=created_at if created_at is not None else datetime.now(),
            provenance_hash=_ZERO_HASH,
            parent_hashes=parents,
            hypothesis_id=hypothesis_id,
            experiment_spec_hash=experiment_spec_hash,
            outcome=outcome,
            terminal_status=outcome.value,
            generated_files=generated_files,
            stage_outcomes=stage_outcomes,
            iteration_count=iteration_count,
            cost_usd=cost_usd,
            total_tokens=total_tokens,
            sandbox_relpath=sandbox_relpath,
            diagnostic=diagnostic,
            isolation_level=isolation_level,
            promoted_candidate_shas=promoted_candidate_shas,
            skipped_duplicate_count=skipped_duplicate_count,
            skipped_invalid_count=skipped_invalid_count,
            progress_kind=progress_kind,
            feasibility_delta=feasibility_delta,
            error_type=error_type,
        )
        return result.model_copy(update={"provenance_hash": result.compute_hash()})


__all__ = [
    "GeneratedFile",
    "GenVerOutcome",
    "GenVerResult",
    "ProgressKind",
    "StageOutcome",
    "derive_progress_kind",
]
