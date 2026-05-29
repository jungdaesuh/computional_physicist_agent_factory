# runner.py — the integrated factory.genver.run(...) entrypoint.
#
# The single composition point the W2-B G2.5/G4 dispatch adapter calls. Drives an
# LLM agent (mockable; never hits the network in tests) over the bounded ReAct
# loop + the spec-008 tool surface, generating CANDIDATE BOUNDARIES that drive the
# spec-006 adapter for the selected simulator_id (NOT a generic harness.py), and
# atomically promoting whatever it stages into the SQLite candidates ledger.
#
# Trust split (G-01): the agent's run_python code runs UNTRUSTED in the hardened
# sandbox (unchanged LLM-codegen allowlist) and only PROPOSES control-knob dicts;
# the TRUSTED parent then runs the real adapter/simulator on each proposal to
# compute the observable (factory.genver.candidates). The adapter's first-party
# solvers are never reachable from the untrusted child.
#
# Layering: this module imports artifacts/llm_client/budget/adapter only; it does
# NOT import state_machine/operator (genver sits below them in the import-linter
# layer contract). It exposes GenVerOutcome + terminal_status and lets the W2-B
# adapter own the GenVerOutcome -> GateOutcome mapping. The adapter import is
# function-local (factory.adapter transitively imports factory.genver.sandbox, so
# a module-level import would create a load cycle) — a normal deferred import, NOT
# a dynamic ``await import``.

from __future__ import annotations

import logging
import os
from pathlib import Path

from factory.artifacts import ArtifactHash, ExperimentSpec, HypothesisSpec
from factory.budget import BudgetTracker
from factory.genver.agent import LlmGenVerAgent, _CostCapReached, _ToolParseError
from factory.genver.candidates import (
    build_run_python_code,
    harvest_proposed_boundaries,
    run_codegen_in_sandbox,
    stage_boundaries,
)
from factory.genver.canonicalize import (
    candidate_filename,
    canonicalize_candidate,
    sanitize_candidate,
)
from factory.genver.config import GenVerConfig, load_genver_config, load_import_allowlist
from factory.genver.errors import (
    CandidateValidationError,
    GenVerError,
    SandboxLaunchError,
)
from factory.genver.promote import (
    PromotionResult,
    connect_candidates_db,
    open_readonly_candidates_db,
    promote_atomic,
    wipe_staging,
)
from factory.genver.result import (
    GeneratedFile,
    GenVerOutcome,
    GenVerResult,
    ProgressKind,
    StageOutcome,
    derive_progress_kind,
)
from factory.genver.sandbox import detect_isolation_level
from factory.genver.tools import GenVerToolName, ToolCall, validate_python_safety, validate_sql
from factory.genver.turn_loop import (
    MAX_TURNS,
    TurnLoopResult,
    TurnObservation,
    TurnStatus,
    run_turn_loop,
)
from factory.genver.types import GenVerPurpose, SandboxLimits
from factory.llm_client import DecisionClient

logger = logging.getLogger("factory.genver.runner")

_RESULT_FILENAME = "genver_result.json"
_CANDIDATES_DB_NAME = "candidates.db"
_STAGING_DIRNAME = "staging"
_PARENTS_DIRNAME = "parents"
_RUN_PYTHON_FILENAME = "run_python.py"
_ZERO_HASH: ArtifactHash = "0" * 64
_SQL_RESULT_ROW_CAP = 1000


class _ToolExecutor:
    """Stateful dispatcher for the spec-008 ReAct tool surface.

    Closes over the cycle dirs + the candidate-generation pipeline. Accumulates
    staged candidates (each driven through the real adapter) and the run_python
    execution outcomes that populate the GenVerResult. ``run_python`` and
    ``write_candidate`` are the only mutating tools; ``query_db`` is read-only;
    ``done``/``stop_run`` are terminal.
    """

    def __init__(
        self,
        experiment_spec: ExperimentSpec,
        *,
        sandbox_dir: Path,
        staging_dir: Path,
        parents_dir: Path,
        db_path: Path,
        allowed_imports: frozenset[str],
        limits: SandboxLimits,
        allowlist_path: Path,
        isolation_level: str,
        notes_bytes_cap: int,
        read_bytes_cap: int,
        mock_mode: bool,
    ) -> None:
        self._spec = experiment_spec
        self._sandbox_dir = sandbox_dir
        self._staging_dir = staging_dir
        self._parents_dir = parents_dir
        self._db_path = db_path
        self._allowed = allowed_imports
        self._limits = limits
        self._allowlist_path = allowlist_path
        self._isolation_level = isolation_level
        self._notes_bytes_cap = notes_bytes_cap
        self._read_bytes_cap = read_bytes_cap
        self._mock_mode = mock_mode
        # accumulators read by the runner when assembling the result
        self.staged_count = 0
        self.staged_shas: list[str] = []
        self.best_feasibility: float | None = None
        self.stage_outcomes: list[StageOutcome] = []
        self.notes: str = ""
        self.tool_failure_count = 0
        self.sandbox_failed = False
        self.done_reason: str | None = None
        self.stop_run = False

    def __call__(self, call: ToolCall) -> TurnObservation:
        handler = {
            GenVerToolName.RUN_PYTHON: self._run_python,
            GenVerToolName.WRITE_CANDIDATE: self._write_candidate,
            GenVerToolName.QUERY_DB: self._query_db,
            GenVerToolName.READ_FILE: self._read_file,
            GenVerToolName.LIST_FILES: self._list_files,
            GenVerToolName.WRITE_NOTES: self._write_notes,
            GenVerToolName.DONE: self._done,
            GenVerToolName.STOP_RUN: self._stop_run,
        }[call.name]
        return handler(call)

    # --- run_python: untrusted codegen -> trusted adapter run --------------

    def _run_python(self, call: ToolCall) -> TurnObservation:
        code = call.arguments.get("code", "")
        safety = validate_python_safety(code, self._allowed)
        if not safety.valid:
            # Integrity boundary: loud, never executed.
            logger.warning("genver run_python blocked by safety gate: %s", safety.diagnostic)
            self.tool_failure_count += 1
            return TurnObservation(
                content=f"run_python rejected by safety gate: {safety.diagnostic}"
            )

        code_file = self._sandbox_dir / _RUN_PYTHON_FILENAME
        code_file.write_text(build_run_python_code(code), encoding="utf-8")
        result = run_codegen_in_sandbox(
            code_file,
            self._sandbox_dir,
            self._limits,
            allowlist_path=self._allowlist_path,
            isolation_level=self._isolation_level,
        )
        self.stage_outcomes.append(
            StageOutcome.build_stage(
                stage_name=f"run_python:turn_{len(self.stage_outcomes)}",
                passed=result.ok,
                exit_code=result.exit_code,
                timed_out=result.timed_out,
                truncated_stdout_sha256=result.stdout_sha256,
                isolation_level=result.isolation_level,
            )
        )
        if result.harden_failed:
            self.sandbox_failed = True
        if not result.ok:
            self.tool_failure_count += 1
            return TurnObservation(
                content=(
                    f"run_python failed: exit={result.exit_code} timed_out={result.timed_out} "
                    f"stderr={result.stderr.strip()[:512]}"
                )
            )

        boundaries = harvest_proposed_boundaries(self._sandbox_dir)
        if not boundaries:
            return TurnObservation(
                content=(
                    "run_python ran but proposed no candidates "
                    f"(stdout={result.stdout.strip()[:256]}); call propose_candidate(dict)."
                )
            )
        staged, errors = stage_boundaries(
            self._spec,
            boundaries,
            start_index=self.staged_count,
            staging_dir=self._staging_dir,
            parents_dir=self._parents_dir,
            mock_mode=self._mock_mode,
        )
        self._record_staged(staged)
        if errors:
            self.tool_failure_count += 1
        return TurnObservation(
            content=(
                f"run_python staged {len(staged)} candidate(s) "
                f"(adapter failures: {len(errors)}); best_feasibility={self.best_feasibility}"
            )
        )

    def _write_candidate(self, call: ToolCall) -> TurnObservation:
        raw = call.arguments.get("boundary", "")
        import json as _json

        try:
            parsed = _json.loads(raw)
            boundary = canonicalize_candidate(parsed)
            sanitize_candidate(boundary, name="write_candidate")
        except (_json.JSONDecodeError, CandidateValidationError) as exc:
            self.tool_failure_count += 1
            return TurnObservation(content=f"write_candidate rejected: {exc}")
        staged, errors = stage_boundaries(
            self._spec,
            [boundary],
            start_index=self.staged_count,
            staging_dir=self._staging_dir,
            parents_dir=self._parents_dir,
            mock_mode=self._mock_mode,
        )
        self._record_staged(staged)
        if errors:
            self.tool_failure_count += 1
            return TurnObservation(content=f"write_candidate adapter run failed: {errors[0]}")
        return TurnObservation(
            content=f"write_candidate staged {staged[0].staged_path.name}"
            if staged
            else "write_candidate staged nothing"
        )

    def _record_staged(self, staged: list) -> None:  # type: ignore[type-arg]
        for candidate in staged:
            self.staged_count += 1
            self.staged_shas.append(candidate.sha256)
            if self.best_feasibility is None or candidate.best_feasibility > self.best_feasibility:
                self.best_feasibility = candidate.best_feasibility

    # --- query_db: read-only SQLite over the candidates ledger -------------

    def _query_db(self, call: ToolCall) -> TurnObservation:
        sql = call.arguments.get("sql", "")
        gate = validate_sql(sql)
        if not gate.valid:
            self.tool_failure_count += 1
            return TurnObservation(content=f"query_db rejected: {gate.diagnostic}")
        conn = open_readonly_candidates_db(self._db_path)
        try:
            cursor = conn.execute(sql)
            columns = [str(c[0]) for c in cursor.description] if cursor.description else []
            rows = [list(r) for r in cursor.fetchmany(_SQL_RESULT_ROW_CAP)]
        except Exception as exc:  # noqa: BLE001 - surface any SQL error as ok=False
            self.tool_failure_count += 1
            return TurnObservation(content=f"query_db error: {exc}")
        finally:
            conn.close()
        import json as _json

        return TurnObservation(content=_json.dumps({"columns": columns, "rows": rows}, default=str))

    # --- read-only inspection ----------------------------------------------

    def _read_file(self, call: ToolCall) -> TurnObservation:
        relpath = call.arguments.get("path", "")
        target = self._resolve_in_sandbox(relpath)
        if target is None or not target.is_file():
            return TurnObservation(content=f"read_file: '{relpath}' not found in sandbox")
        try:
            fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError as exc:
            return TurnObservation(content=f"read_file refused for '{relpath}': {exc}")
        with os.fdopen(fd, "rb") as handle:
            text = handle.read(self._read_bytes_cap).decode("utf-8", errors="replace")
        return TurnObservation(content=text)

    def _list_files(self, call: ToolCall) -> TurnObservation:
        glob = call.arguments.get("glob", "*")
        import json as _json

        paths = sorted(
            str(p.relative_to(self._sandbox_dir))
            for p in self._sandbox_dir.glob(glob)
            if p.is_file() and not p.is_symlink()
        )
        return TurnObservation(content=_json.dumps({"paths": paths}))

    def _resolve_in_sandbox(self, relpath: str) -> Path | None:
        candidate = (self._sandbox_dir / relpath).resolve()
        if candidate == self._sandbox_dir or self._sandbox_dir in candidate.parents:
            return candidate
        return None

    # --- notes + terminals --------------------------------------------------

    def _write_notes(self, call: ToolCall) -> TurnObservation:
        content = call.arguments.get("content", "")[: self._notes_bytes_cap]
        self.notes = content
        (self._sandbox_dir / "notes.md").write_text(content, encoding="utf-8")
        return TurnObservation(content=f"notes updated ({len(content.encode('utf-8'))} bytes)")

    def _done(self, call: ToolCall) -> TurnObservation:
        self.done_reason = call.arguments.get("reason", "done")
        return TurnObservation(content=self.done_reason)

    def _stop_run(self, call: ToolCall) -> TurnObservation:
        self.stop_run = True
        self.done_reason = call.arguments.get("reason", "stop_run")
        (self._sandbox_dir / "STOP").write_text(self.done_reason, encoding="utf-8")
        return TurnObservation(content=f"stop_run acknowledged; STOP written ({self.done_reason})")


def run(
    experiment_spec: ExperimentSpec,
    sandbox_dir: Path,
    *,
    hypothesis_spec: HypothesisSpec | None = None,
    client: DecisionClient | None = None,
    budget_tracker: BudgetTracker | None = None,
    cost_cap_usd: float | None = None,
    max_turns: int = MAX_TURNS,
    mock_mode: bool = False,
    purpose: GenVerPurpose = GenVerPurpose.BUILD_HARNESS,
    config: GenVerConfig | None = None,
) -> GenVerResult:
    """Run the generator-verifier loop for an ExperimentSpec and return a GenVerResult.

    The agent drives the spec-006 adapter for ``experiment_spec.simulator_id`` to
    emit candidate boundaries (control-knob dicts), each run through the REAL
    simulator; surviving candidates are atomically promoted into the SQLite
    candidates ledger (all-or-none). Does NOT raise for normal failure modes
    (max-turns, tool failures, cost-capped, candidate-validation failure): those
    are encoded in ``GenVerResult.outcome`` / ``error_type``. Raises only for
    unrecoverable infrastructure (``SandboxLaunchError``, ``StagingPromoteRaced``,
    ``RollbackFailed``) or a re-raised hard budget exception, which the W2-B
    adapter maps to ``TerminalState.INTRACTABLE``.

    ``mock_mode`` is a TEST-ONLY deterministic path (no LLM, no real subprocess);
    it is dispatched OUT-OF-LINE in ``_run_mock_cycle`` so the always-pass hazard
    cannot leak into this production body, and it drives the REAL promotion
    pipeline with a mock adapter — it is NOT a hardcoded PROMOTED result. The live
    state machine never sets it (factory/operator/live.py passes
    ``genver_mock_mode=False`` and a real client), and the CLI cannot reach a
    synthetic pass either (it routes through this same real pipeline).
    """
    resolved_config = config if config is not None else load_genver_config()
    sandbox_dir = _prepare_sandbox_dir(sandbox_dir)
    sandbox_relpath = _sandbox_relpath(sandbox_dir)
    experiment_spec_hash = _spec_hash(experiment_spec)
    parent_hashes = _parent_hashes(experiment_spec_hash, hypothesis_spec)

    if mock_mode:
        return _run_mock_cycle(
            experiment_spec,
            sandbox_dir,
            experiment_spec_hash=experiment_spec_hash,
            parent_hashes=parent_hashes,
            sandbox_relpath=sandbox_relpath,
        )

    if client is None:
        raise GenVerError(
            "factory.genver.run requires a DecisionClient when mock_mode is False; "
            "inject a client (or pass mock_mode=True in tests)."
        )

    allowed_imports = load_import_allowlist(resolved_config.sandbox_imports_path)
    limits = _build_limits(resolved_config)
    isolation_level = detect_isolation_level()
    staging_dir = sandbox_dir / _STAGING_DIRNAME
    parents_dir = sandbox_dir / _PARENTS_DIRNAME
    db_path = _candidates_db_path(sandbox_dir)

    executor = _ToolExecutor(
        experiment_spec,
        sandbox_dir=sandbox_dir,
        staging_dir=staging_dir,
        parents_dir=parents_dir,
        db_path=db_path,
        allowed_imports=allowed_imports,
        limits=limits,
        allowlist_path=resolved_config.sandbox_imports_path,
        isolation_level=isolation_level,
        notes_bytes_cap=resolved_config.notes_bytes_cap,
        read_bytes_cap=resolved_config.read_bytes_cap,
        mock_mode=False,
    )
    agent = _build_agent(
        experiment_spec,
        hypothesis_spec,
        client=client,
        config=resolved_config,
        budget_tracker=budget_tracker,
        cost_cap_usd=cost_cap_usd,
        allowed_imports=allowed_imports,
        purpose=purpose,
    )

    cost_capped = False
    try:
        loop_result = run_turn_loop(
            _initial_prompt(experiment_spec, purpose),
            agent,
            executor,
            max_turns=max_turns,
        )
    except _CostCapReached as halt:
        logger.warning("genver run cost-capped: %s", halt)
        cost_capped = True
        loop_result = TurnLoopResult(TurnStatus.MAX_TURNS_EXHAUSTED, (), str(halt))
    except _ToolParseError as exc:
        loop_result = TurnLoopResult(TurnStatus.TOOL_REJECTED, (), f"unparseable response: {exc}")

    promotion, validation_error = _promote(
        executor, experiment_spec=experiment_spec, db_path=db_path, staging_dir=staging_dir
    )
    outcome, diagnostic, error_type = _classify(
        loop_result,
        executor,
        promotion=promotion,
        validation_error=validation_error,
        cost_capped=cost_capped,
    )
    progress_kind, feasibility_delta = _progress(executor, promotion)
    generated = _promoted_manifest(staging_dir, promotion) if promotion is not None else ()

    result = GenVerResult.build(
        hypothesis_id=experiment_spec.hypothesis_id,
        experiment_spec_hash=experiment_spec_hash,
        outcome=outcome,
        generated_files=generated,
        stage_outcomes=tuple(executor.stage_outcomes),
        iteration_count=len(loop_result.records),
        cost_usd=agent.spent_usd,
        total_tokens=agent.spent_tokens,
        sandbox_relpath=sandbox_relpath,
        diagnostic=diagnostic,
        isolation_level="kernel" if isolation_level == "kernel" else "degraded",
        parent_hashes=parent_hashes,
        promoted_candidate_shas=tuple(promotion.inserted_shas) if promotion else (),
        skipped_duplicate_count=promotion.skipped_duplicate_count if promotion else 0,
        skipped_invalid_count=_invalid_count(validation_error),
        progress_kind=progress_kind,
        feasibility_delta=feasibility_delta,
        error_type=error_type,
    )
    _persist_result(sandbox_dir, result)
    return result


def _run_mock_cycle(
    experiment_spec: ExperimentSpec,
    sandbox_dir: Path,
    *,
    experiment_spec_hash: ArtifactHash,
    parent_hashes: tuple[ArtifactHash, ...],
    sandbox_relpath: str,
) -> GenVerResult:
    """TEST-ONLY deterministic cycle: drive the REAL promotion pipeline, no LLM.

    Proposes one fixed candidate boundary, runs the MOCK adapter
    (``load(mock_mode=True)``) through the SAME ``stage_boundaries`` +
    ``promote_atomic`` machinery the live path uses, and returns the honest
    outcome. This is structurally NOT an always-pass: if the simulator has no
    registered mock adapter the candidate fails to stage and the result is
    ``PROMOTED_NO_CANDIDATES``; promotion happens only through the real SQLite
    all-or-none gate. No hardcoded PROMOTED, no synthetic stdout sha.
    """
    staging_dir = sandbox_dir / _STAGING_DIRNAME
    parents_dir = sandbox_dir / _PARENTS_DIRNAME
    db_path = _candidates_db_path(sandbox_dir)
    boundary = canonicalize_candidate(dict(experiment_spec.control_definition.baseline_config))
    sanitize_candidate(boundary, name="mock_candidate")

    staged, errors = stage_boundaries(
        experiment_spec,
        [boundary] if boundary else [],
        start_index=0,
        staging_dir=staging_dir,
        parents_dir=parents_dir,
        mock_mode=True,
    )
    if not staged:
        result = GenVerResult.build(
            hypothesis_id=experiment_spec.hypothesis_id,
            experiment_spec_hash=experiment_spec_hash,
            outcome=GenVerOutcome.PROMOTED_NO_CANDIDATES,
            generated_files=(),
            stage_outcomes=(),
            iteration_count=1,
            cost_usd=0.0,
            total_tokens=0,
            sandbox_relpath=sandbox_relpath,
            diagnostic=f"mock cycle staged no candidate ({'; '.join(errors) or 'no mock adapter'})",
            isolation_level="degraded",
            parent_hashes=parent_hashes,
        )
        _persist_result(sandbox_dir, result)
        return result

    conn = connect_candidates_db(db_path)
    try:
        promotion = promote_atomic(
            conn=conn,
            staging_dir=staging_dir,
            experiment_id=_experiment_id(experiment_spec),
            problem=str(experiment_spec.simulator_id),
            cycle_id=_cycle_id(staging_dir),
            model="mock",
        )
        conn.commit()
    finally:
        conn.close()
    wipe_staging(promotion.staging_dir)

    best = staged[0].best_feasibility
    result = GenVerResult.build(
        hypothesis_id=experiment_spec.hypothesis_id,
        experiment_spec_hash=experiment_spec_hash,
        outcome=GenVerOutcome.PROMOTED,
        generated_files=_promoted_manifest(staging_dir, promotion),
        stage_outcomes=(),
        iteration_count=1,
        cost_usd=0.0,
        total_tokens=0,
        sandbox_relpath=sandbox_relpath,
        diagnostic=f"mock cycle promoted {len(promotion.inserted_ids)} candidate(s)",
        isolation_level="degraded",
        parent_hashes=parent_hashes,
        promoted_candidate_shas=tuple(promotion.inserted_shas),
        skipped_duplicate_count=promotion.skipped_duplicate_count,
        progress_kind=derive_progress_kind(None, best),
    )
    _persist_result(sandbox_dir, result)
    return result


def _promote(
    executor: _ToolExecutor,
    *,
    experiment_spec: ExperimentSpec,
    db_path: Path,
    staging_dir: Path,
) -> tuple[PromotionResult | None, CandidateValidationError | None]:
    """Atomically promote staged candidates inside an open SQLite transaction.

    Commit-then-wipe (spec 008 §5.6): on full success commit THEN wipe staging;
    on CandidateValidationError rollback + preserve staging for forensics.
    Returns (promotion_result | None, validation_error | None). Infra errors
    (StagingPromoteRaced, RollbackFailed) propagate uncaught.
    """
    if executor.staged_count == 0:
        return None, None
    conn = connect_candidates_db(db_path)
    try:
        try:
            promotion = promote_atomic(
                conn=conn,
                staging_dir=staging_dir,
                experiment_id=_experiment_id(experiment_spec),
                problem=str(experiment_spec.simulator_id),
                cycle_id=_cycle_id(staging_dir),
                model="google/gemini-3.5-flash",
            )
        except CandidateValidationError as exc:
            conn.rollback()
            return None, exc
        conn.commit()
    finally:
        conn.close()
    # Wipe staging ONLY after the commit succeeded (RollbackFailed if the FS errors).
    wipe_staging(promotion.staging_dir)
    return promotion, None


def _classify(
    loop_result: TurnLoopResult,
    executor: _ToolExecutor,
    *,
    promotion: PromotionResult | None,
    validation_error: CandidateValidationError | None,
    cost_capped: bool,
) -> tuple[GenVerOutcome, str, str | None]:
    """Derive (outcome, diagnostic, error_type) from the loop + promotion state."""
    if cost_capped:
        return GenVerOutcome.COST_CAPPED, loop_result.diagnostic, None
    if executor.sandbox_failed:
        return (
            GenVerOutcome.INTRACTABLE_SANDBOX_FAILED,
            "sandbox could not execute run_python",
            None,
        )
    if validation_error is not None:
        return (
            GenVerOutcome.INTRACTABLE_STAGE_FAILED,
            f"candidate validation failed: {'; '.join(validation_error.failures)}",
            "candidate_validation_failed",
        )
    if loop_result.status is TurnStatus.TOOL_REJECTED:
        return GenVerOutcome.INTRACTABLE_TOOL_REJECTED, loop_result.diagnostic, None
    if executor.stop_run:
        return GenVerOutcome.STOPPED_BY_AGENT, executor.done_reason or "stop_run", None
    if loop_result.status is TurnStatus.MAX_TURNS_EXHAUSTED:
        error = "max_turns_no_output" if promotion is None else None
        return GenVerOutcome.INTRACTABLE_MAX_TURNS, loop_result.diagnostic, error
    # FINISHED (done):
    if promotion is None or not promotion.inserted_ids:
        if executor.tool_failure_count > 0 and executor.staged_count == 0:
            return (
                GenVerOutcome.PROMOTED_NO_CANDIDATES,
                "agent finished with no promoted candidate after tool failures",
                "empty_output_done",
            )
        return (
            GenVerOutcome.PROMOTED_NO_CANDIDATES,
            "agent finished with no promoted candidate",
            None,
        )
    return (
        GenVerOutcome.PROMOTED,
        f"promoted {len(promotion.inserted_ids)} candidate(s)",
        None,
    )


def _progress(
    executor: _ToolExecutor,
    promotion: PromotionResult | None,
) -> tuple[ProgressKind, float | None]:
    """Derive progress_kind + feasibility_delta (spec 008 §4.6).

    Phase A has no pre-cycle ledger snapshot wired into the loop (the state
    machine owns the G0 dedup read), so ``pre`` is None: a cycle that promotes its
    first feasible candidate is ``first_feasible``; one that promotes none is
    ``flat``. ``feasibility_delta`` is None when there is no pre baseline.
    """
    post = executor.best_feasibility if promotion and promotion.inserted_ids else None
    return derive_progress_kind(None, post), None


def _promoted_manifest(
    staging_dir: Path, promotion: PromotionResult
) -> tuple[GeneratedFile, ...]:
    """Build the GeneratedFile manifest for the candidates that were promoted.

    Staging is wiped after commit, so the manifest entries are content-addressed
    from the canonical boundary bytes captured at promotion time (the candidate
    sha256 is already the content hash; the manifest binds the file name + size).
    """
    del staging_dir  # staging is wiped after commit; sha256 is the content key
    return tuple(
        GeneratedFile.build_promoted(
            relpath=f"{_STAGING_DIRNAME}/{candidate_filename(index)}",
            sha256=sha,
            size_bytes=0,
        )
        for index, sha in enumerate(promotion.inserted_shas)
    )


def _invalid_count(validation_error: CandidateValidationError | None) -> int:
    return len(validation_error.failures) if validation_error is not None else 0


def _build_agent(
    experiment_spec: ExperimentSpec,
    hypothesis_spec: HypothesisSpec | None,
    *,
    client: DecisionClient,
    config: GenVerConfig,
    budget_tracker: BudgetTracker | None,
    cost_cap_usd: float | None,
    allowed_imports: frozenset[str],
    purpose: GenVerPurpose,
) -> LlmGenVerAgent:
    from factory.genver.observation import build_system_prompt

    system_prompt = build_system_prompt(
        experiment_spec,
        hypothesis_spec,
        purpose=purpose,
        allowed_imports=allowed_imports,
    )
    return LlmGenVerAgent(
        client,
        system_prompt=system_prompt,
        model=config.model_id,
        hypothesis_id=experiment_spec.hypothesis_id,
        max_tokens_per_call=config.max_tokens_per_call,
        token_limit=config.auto_compact_token_limit,
        preserve_turns=config.preserve_turns,
        budget_tracker=budget_tracker,
        cost_cap_usd=cost_cap_usd,
    )


def _initial_prompt(experiment_spec: ExperimentSpec, purpose: GenVerPurpose) -> str:
    return (
        f"Begin a {purpose.value} cycle for hypothesis {experiment_spec.hypothesis_id} "
        f"on simulator {experiment_spec.simulator_id} (success_metric: "
        f"{experiment_spec.success_metric}). Propose candidate boundaries via run_python "
        "(call propose_candidate(dict)) or write_candidate, then call done."
    )


def _build_limits(config: GenVerConfig) -> SandboxLimits:
    return SandboxLimits(
        cpu_seconds=config.cpu_seconds,
        address_space_bytes=config.address_space_bytes,
        file_size_bytes=config.file_size_bytes,
        open_files=config.open_files,
        max_processes=config.max_processes,
        wall_clock_seconds=float(config.run_python_timeout_s),
        output_byte_cap=config.output_byte_cap,
    )


def _prepare_sandbox_dir(sandbox_dir: Path) -> Path:
    """Validate + create the sandbox dir. Refuse symlinks; record realpath."""
    if sandbox_dir.is_symlink():
        raise SandboxLaunchError(f"sandbox_dir must not be a symlink: {sandbox_dir}")
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    resolved = sandbox_dir.resolve()
    if resolved.is_symlink():  # pragma: no cover - resolve() already canonicalizes
        raise SandboxLaunchError(f"sandbox_dir resolved to a symlink: {resolved}")
    return resolved


def _sandbox_relpath(sandbox_dir: Path) -> str:
    """Return 'sandbox/NNN' relative to runs/<cycle-id>/ when discernible, else the dir name."""
    parts = sandbox_dir.parts
    if "sandbox" in parts:
        idx = len(parts) - 1 - parts[::-1].index("sandbox")
        return "/".join(parts[idx:])
    return sandbox_dir.name


def _candidates_db_path(sandbox_dir: Path) -> Path:
    """Locate the cycle's candidates ledger (runs/<cycle-id>/candidates.db).

    Placed at the cycle root (the parent of sandbox/) so candidates from every
    sandbox/NNN/ iteration in a cycle share one ledger; falls back to the sandbox
    dir when the layout is non-standard.
    """
    parts = sandbox_dir.parts
    if "sandbox" in parts:
        idx = len(parts) - 1 - parts[::-1].index("sandbox")
        return Path(*parts[:idx]) / _CANDIDATES_DB_NAME
    return sandbox_dir / _CANDIDATES_DB_NAME


def _cycle_id(staging_dir: Path) -> int:
    """Derive an integer cycle id from the sandbox/NNN/ index (0 when absent)."""
    for part in staging_dir.parts[::-1]:
        if part.isdigit():
            return int(part)
    return 0


def _experiment_id(experiment_spec: ExperimentSpec) -> int:
    """A stable integer experiment id from the spec hash (the ledger FK)."""
    digest = experiment_spec.provenance_hash or _spec_hash(experiment_spec)
    return int(digest[:12], 16)


def _spec_hash(experiment_spec: ExperimentSpec) -> ArtifactHash:
    if experiment_spec.provenance_hash and experiment_spec.provenance_hash != _ZERO_HASH:
        return experiment_spec.provenance_hash
    return experiment_spec.compute_hash()


def _parent_hashes(
    experiment_spec_hash: ArtifactHash,
    hypothesis_spec: HypothesisSpec | None,
) -> tuple[ArtifactHash, ...]:
    if hypothesis_spec is not None and hypothesis_spec.provenance_hash != _ZERO_HASH:
        return (experiment_spec_hash, hypothesis_spec.provenance_hash)
    return (experiment_spec_hash,)


def _persist_result(sandbox_dir: Path, result: GenVerResult) -> None:
    (sandbox_dir / _RESULT_FILENAME).write_text(
        result.model_dump_json(indent=2), encoding="utf-8"
    )


__all__ = ["run"]
