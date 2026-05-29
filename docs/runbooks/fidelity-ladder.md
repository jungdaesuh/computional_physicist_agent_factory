# Runbook: Multi-Fidelity Ladder Scheduler (spec 017)

The `FidelityLadderScheduler` (`factory/fidelity/scheduler.py`) walks an
`ExperimentSpec.fidelity_ladder` cheapest-tier-first and **actually dispatches** each
tier to its substrate, promoting on a promising result, killing early on a clear
failure, and stopping at the oracle. This is the runtime realisation of SPEC §1.5
("the cheap-probe ladder is mandatory"). It is distinct from spec 006's `Discretizer`,
which chooses the grid *within one run*; the scheduler chooses *which run is next*.

## Ladder configuration

The ladder is declared on the `ExperimentSpec` at C2 (spec 003) as a tuple of
`FidelityTier`s. Phase A is the 3-tier `[dry_run, surrogate, oracle]`; Phase B adds
`mid_fidelity` and `cross_simulator`. Construction validates (spec 017 §5.1):

- empty ladder -> `LadderEmpty`;
- length > `MAX_LADDER_TIERS` (8) -> `TierOutOfOrder`;
- a non-decreasing cost-rank order (`dry_run < surrogate < mid_fidelity < oracle`,
  `cross_simulator` only after `oracle`) -> else `TierOutOfOrder`;
- a `surrogate` tier with no surrogate seam **in dispatching mode** -> `TierOutOfOrder`.

Each tier's `kill_threshold` is the promote/kill bound; `cost_estimate_usd` and
`expected_runtime_seconds` feed the budget reservation.

## Driving the ladder (the W4 / state-machine seam)

The scheduler is injected with the real substrate and driven tier-by-tier:

```python
from pathlib import Path
from factory.adapter import load
from factory.fidelity import FidelityLadderScheduler

scheduler = FidelityLadderScheduler(
    experiment=experiment_spec,
    surrogate=surrogate_seam,                       # spec 010 probe (see below)
    adapter_run_fn=load(experiment_spec.simulator_id).run,
    budget=budget_tracker,                          # spec 013, optional
    sandbox_root=run_dir / "fidelity",
    success_metric_kind="lower_is_better",          # from the metric catalog
    second_simulator_resolver=catalog_resolver,     # for cross_simulator tiers
)
while not scheduler.is_complete():
    result = scheduler.run_next_tier(experiment_spec.hypothesis_id)
    # result: TierResult(metric_value, cost_usd, wall_clock_seconds, promoted,
    #                    kill_reason, escalated, underlying_artifact_hash)
verdict_inputs = scheduler.history()                # all TierResults, in order
```

- **DRY_RUN / MID_FIDELITY / ORACLE / CROSS_SIMULATOR** call `adapter_run_fn(spec,
  sandbox_dir, tier_name)`; `tier_name` selects the within-run discretization (coarse
  grid for `dry_run`, fine grid for `oracle`). The observed
  `observables[success_metric]` is graded against `kill_threshold`.
- **SURROGATE** calls the injected `surrogate.predict(observable=..., candidate=...,
  baseline_value=...)`. Production binds a closure over
  `factory.surrogate.run_surrogate_probe` (with the Evidence-Ledger training rows, as
  G3 already does); tests inject `MockSurrogate`.

### Surrogate -> oracle escalation

`SurrogateProbeResult.pass_vs_baseline` maps (spec 017 §5.2):

| `pass_vs_baseline` | decision |
| :--- | :--- |
| `pass` | promote (`escalated=False`) |
| `fail` | kill (`kill_reason="surrogate predicted miss vs baseline"`) |
| `escalate` | promote with `escalated=True` — defer judgment to the oracle; the surrogate's prediction is **not** re-graded against the kill threshold |

## Common errors -> recovery

| Error | Cause | Recovery |
| :--- | :--- | :--- |
| `TierBudgetExhausted` | spec 013 denied the per-tier reservation mid-ladder | operator raises the cap (`factory budget set`) and the state machine re-runs the hypothesis; the reservation that failed was never committed |
| `SurrogatePredictionUnavailable` | the surrogate seam raised a `FactoryError` (e.g. no trained model) | the ladder is NOT silently skipped; the state machine routes to the oracle with an "untrained surrogate" rationale (equivalent to `escalate`) |
| `AdapterRunFailed` | `adapter_run_fn` raised a `FactoryError` (`AdapterRuntimeFailure` / `SimulatorConfigInvalid`) | re-raised with the cause chained and the budget reservation cancelled; "adapter died" is a different verdict than "metric violated threshold" |
| `MetricMissing` | the adapter returned `RunArtifacts` with no `success_metric` observable | adapter contract bug (spec 006 §6 `AdapterContractViolation`); the scheduler never invents a value |
| `TierOutOfOrder` | invalid ladder (order/length/surrogate-seam/cross-sim resolver) | regenerate a valid `ExperimentSpec` upstream |
| `LadderEmpty` | empty ladder, or `run_next_tier` after `is_complete()` | configuration error in C2 |

## Telemetry

Per-transition events under `factory.fidelity.*` (`factory/fidelity/events.py`):
`tier_started`, `tier_promoted`, `tier_killed`, `ladder_complete`, `ladder_warning`.
They are emitted via `factory.telemetry.emit`. **Until W5 adds `factory.fidelity` to
telemetry's `KNOWN_NAMESPACES`, these emits resolve to a logged no-op** (the module-
global `emit` swallows the unknown-namespace taxonomy error rather than breaking the
scheduler) — the registry is correct-but-dormant by design.

## Kill-threshold tuning

`kill_threshold` is in the success-metric's units; directionality comes from
`success_metric_kind` (resolved by the caller from the metric catalog, never inferred).
For `lower_is_better`, a metric strictly above the threshold kills; the boundary is
inclusive (metric == threshold promotes). Set cheaper tiers' thresholds *looser* than
the oracle's so a promising candidate survives the cheap probes and only the oracle
makes the final call. `kill_threshold=None` promotes unconditionally (a pure cost gate).

## CLI

```bash
python -m factory.fidelity inspect --experiment-fixture typical        # ladder tiers
python -m factory.fidelity kill-criteria --experiment-fixture typical  # thresholds
python -m factory.fidelity run-ladder --experiment-fixture typical     # REAL traversal w/ mocks
```

`run-ladder` drives the real dispatching scheduler with `MockSurrogate` +
`mock_adapter_run` (fixture-backed `RunArtifacts`), printing each tier's real metric,
cost, and wall-clock — a true traversal, not a fabricated demo.

## W4 handoff: the G4 gate change

`factory/state_machine/gates.py` G4 (`_run_g4` / `_OracleTierRunner`) currently drives
the **legacy planner facade** and scores every non-oracle tier from a placeholder
(`baseline_config["metric_value"]`, `gates.py:758-765`). To run the real ladder, G4
must construct the scheduler with the real dispatch functions and execute it:

```python
scheduler = FidelityLadderScheduler(
    experiment=experiment_spec,
    surrogate=_surrogate_seam(ctx),                          # closure over run_surrogate_probe
    adapter_run_fn=load_adapter(str(experiment_spec.simulator_id),
                                mock_mode=ctx.mock_mode).run,
    budget=ctx.budget,
    sandbox_root=ctx.run_dir / "sandbox" / "g4",
    success_metric_kind=_metric_kind(experiment_spec.success_metric),
)
while not scheduler.is_complete():
    scheduler.run_next_tier(experiment_spec.hypothesis_id)
# Grade with run_validation_portfolio over the ORACLE tier's RunArtifacts (persist
# the per-tier RunArtifacts so the portfolio can read the primary run); RISK-7
# fixture-safety (force inconclusive on a ReferenceAdapter) is unchanged.
```

The planner facade (`result_for` / `schedule` / `next_decision` + the `tiers.py` free
functions) is retained until that migration lands so the repo stays green; it can be
retired afterwards.
