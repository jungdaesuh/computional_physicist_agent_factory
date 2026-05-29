"""SQLite all-or-none promotion + budget-trio propagation (W1-C contract).

Covers: promote_atomic enqueues a validated candidate; a single invalid staged
candidate blocks the WHOLE promotion (all-or-none); the deterministic mock cycle
is NOT an always-pass reachable from the production path; and the hard budget
trio raised in .record() propagates uncaught.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import factory.genver as genver
from factory.artifacts import ExperimentSpec
from factory.budget import BudgetExhausted, BudgetTracker
from factory.genver.canonicalize import candidate_filename
from factory.genver.errors import CandidateValidationError
from factory.genver.promote import (
    connect_candidates_db,
    open_readonly_candidates_db,
    promote_atomic,
)

from .conftest import PROPOSE_ONE, ScriptedClient, fenced

# --- promote_atomic: all-or-none over a staging dir -----------------------


def _stage(staging: Path, index: int, body: str) -> None:
    staging.mkdir(parents=True, exist_ok=True)
    (staging / candidate_filename(index)).write_text(body, encoding="utf-8")


def test_promote_atomic_enqueues_validated_candidates(tmp_path: Path) -> None:
    """Two valid staged candidates are enqueued inside one transaction."""
    staging = tmp_path / "staging"
    _stage(staging, 0, '{"omega": 1.0}')
    _stage(staging, 1, '{"omega": 2.0}')
    conn = connect_candidates_db(tmp_path / "candidates.db")
    try:
        result = promote_atomic(
            conn=conn,
            staging_dir=staging,
            experiment_id=42,
            problem="quantum1d-schrodinger-fd",
            cycle_id=0,
            model="m",
        )
        conn.commit()
        assert len(result.inserted_ids) == 2
        assert result.skipped_invalid_count == 0
        rows = conn.execute("SELECT COUNT(*) AS n FROM candidates").fetchone()
        assert rows["n"] == 2
    finally:
        conn.close()


def test_promote_atomic_all_or_none_on_invalid_candidate(tmp_path: Path) -> None:
    """A single non-finite candidate blocks promotion of the WHOLE batch (all-or-none)."""
    staging = tmp_path / "staging"
    _stage(staging, 0, '{"omega": 1.0}')
    _stage(staging, 1, '{"omega": NaN}')  # invalid: non-finite (JSON allows NaN literal)
    conn = connect_candidates_db(tmp_path / "candidates.db")
    try:
        with pytest.raises(CandidateValidationError):
            promote_atomic(
                conn=conn,
                staging_dir=staging,
                experiment_id=42,
                problem="p",
                cycle_id=0,
                model="m",
            )
        conn.rollback()
        # Nothing was enqueued — the valid candidate did NOT slip through.
        assert conn.execute("SELECT COUNT(*) AS n FROM candidates").fetchone()["n"] == 0
    finally:
        conn.close()


def test_failed_candidate_does_not_promote_through_run(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """An adapter-failing candidate (bad simulator) stages nothing -> not PROMOTED.

    write_candidate proposes a boundary for a simulator with no adapter; the
    trusted adapter run fails, the candidate is not staged, and the cycle is
    PROMOTED_NO_CANDIDATES (never a fabricated promote).
    """
    spec = experiment_spec.model_copy(
        update={"simulator_id": "no-such-simulator"}
    )
    spec = spec.model_copy(update={"provenance_hash": spec.compute_hash()})
    client = ScriptedClient(
        [
            fenced("write_candidate", {"boundary": {"omega": 1.0}}),
            fenced("done", {"reason": "tried"}),
        ]
    )
    result = genver.run(spec, sandbox_dir, client=client, cost_cap_usd=10.0)
    assert result.outcome is genver.GenVerOutcome.PROMOTED_NO_CANDIDATES
    assert result.promoted_candidate_shas == ()


# --- mock is NOT an always-pass reachable from the production path --------


def test_mock_is_not_always_pass_for_unregistered_simulator(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """mock_mode drives the REAL pipeline: an unregistered sim yields no promote.

    The old always-pass mock returned a hardcoded PROMOTED for any spec. The new
    mock runs the real adapter+promotion machinery, so a simulator with no mock
    adapter honestly yields PROMOTED_NO_CANDIDATES — there is no synthetic pass.
    """
    spec = experiment_spec.model_copy(update={"simulator_id": "no-such-simulator"})
    spec = spec.model_copy(update={"provenance_hash": spec.compute_hash()})
    result = genver.run(spec, sandbox_dir, mock_mode=True)
    assert result.outcome is genver.GenVerOutcome.PROMOTED_NO_CANDIDATES
    assert result.cost_usd == 0.0


def test_mock_promotes_via_real_pipeline_for_registered_simulator(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """For a registered mock adapter, mock_mode promotes through the REAL SQLite gate."""
    result = genver.run(experiment_spec, sandbox_dir, mock_mode=True)
    assert result.outcome is genver.GenVerOutcome.PROMOTED
    assert len(result.promoted_candidate_shas) == 1
    # The promotion went through the real candidates ledger, not a hardcoded result.
    db = sandbox_dir.parent.parent / "candidates.db"
    conn = open_readonly_candidates_db(db)
    assert conn.execute("SELECT COUNT(*) AS n FROM candidates").fetchone()["n"] == 1
    conn.close()


def test_run_has_no_hardcoded_promoted_constant() -> None:
    """Structural guard: the mock module no longer ships an always-pass run_mock."""
    import factory.genver.mock as mock_module

    assert not hasattr(mock_module, "run_mock")
    assert not hasattr(mock_module, "_MOCK_HARNESS")


# --- budget-trio propagation (W1-C contract #2) ---------------------------


class _SimpleClient:
    """A client returning one valid run_python response. No network."""

    def invoke(  # type: ignore[no-untyped-def]
        self,
        messages: object,
        *,
        model: str,
        max_tokens: int = 4096,
        response_format: object | None = None,
    ):
        from factory.llm_client import OpenRouterResponse

        del messages, max_tokens, response_format
        return OpenRouterResponse(
            text=fenced("run_python", {"code": PROPOSE_ONE}),
            model_id_actual=model,
            input_tokens=10,
            output_tokens=10,
            cost_usd=0.01,
        )


class _RaisingTracker:
    """A BudgetTracker stand-in whose record() exercises the hard-stop path.

    record() raises BudgetExhausted (a BudgetError). run() must let it propagate
    UNCAUGHT (W1-C contract #2): the only exceptions run() intercepts are the
    soft _CostCapReached and _ToolParseError, never a BudgetError.
    """

    def remaining(self, hypothesis_id: object):  # type: ignore[no-untyped-def]
        from factory.budget import HypothesisCaps, RemainingBudget, TimeWindowCaps

        del hypothesis_id
        caps = HypothesisCaps(
            dollars=100.0, tokens=1_000_000, wall_clock_seconds=1e9, iterations=10
        )
        window = TimeWindowCaps(dollars=100.0, tokens=1_000_000, wall_clock_seconds=1e9)
        return RemainingBudget(hypothesis=caps, day=window, aggregate=window)

    def record(self, **kwargs: object):  # type: ignore[no-untyped-def]
        del kwargs
        raise BudgetExhausted("hypothesis", "dollars", 0.01, 0.0)

    def record_iteration(self, *args: object, **kwargs: object) -> None:
        del args, kwargs


def test_budget_error_propagates_uncaught(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """A hard BudgetError raised from .record() propagates out of run() (W1-C contract #2)."""
    from factory.budget import BudgetError

    with pytest.raises(BudgetError):
        genver.run(
            experiment_spec,
            sandbox_dir,
            client=_SimpleClient(),
            budget_tracker=_RaisingTracker(),  # type: ignore[arg-type]
            cost_cap_usd=100.0,
        )


def test_remaining_zero_halts_with_cost_capped(
    experiment_spec: ExperimentSpec, sandbox_dir: Path, tmp_path: Path
) -> None:
    """When the hypothesis budget headroom is exhausted, the agent halts COST_CAPPED (soft)."""
    tracker = BudgetTracker(
        config_path=tmp_path / "budget.yaml",
        state_path=tmp_path / "state.json",
        ledger_path=tmp_path / "ledger.jsonl",
    )
    tracker._default_hyp_dollars = 0.0
    result = genver.run(
        experiment_spec,
        sandbox_dir,
        client=_SimpleClient(),
        budget_tracker=tracker,
        cost_cap_usd=100.0,
    )
    assert result.outcome is genver.GenVerOutcome.COST_CAPPED
    assert result.iteration_count == 0


def test_iteration_cap_propagates_uncaught(
    experiment_spec: ExperimentSpec, sandbox_dir: Path, tmp_path: Path
) -> None:
    """The spec-008 iteration_cap raises BudgetExhausted from record_iteration (uncaught)."""
    from factory.budget import BudgetError, HypothesisCaps

    tracker = BudgetTracker(
        config_path=tmp_path / "budget.yaml",
        state_path=tmp_path / "state.json",
        ledger_path=tmp_path / "ledger.jsonl",
    )
    # Register a hypothesis cap with a 0-iteration budget so record_iteration trips.
    tracker._hypotheses_caps[experiment_spec.hypothesis_id] = HypothesisCaps(
        dollars=100.0, tokens=1_000_000, wall_clock_seconds=1e9, iterations=0
    )
    with pytest.raises(BudgetError):
        genver.run(
            experiment_spec,
            sandbox_dir,
            client=_SimpleClient(),
            budget_tracker=tracker,
            cost_cap_usd=100.0,
        )
