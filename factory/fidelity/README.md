# Fidelity Module (Spec 017)

Implements the multi-fidelity **ladder-dispatching scheduler** from
`docs/specs/017-fidelity-scheduler.md`. `FidelityLadderScheduler` walks an
`ExperimentSpec.fidelity_ladder` cheapest-first and *actually dispatches* each tier to
its substrate — `dry_run`/`mid_fidelity`/`oracle`/`cross_simulator` to the injected
`adapter.run`, `surrogate` to the injected cheap probe — promoting on a promising
result, killing early on a clear failure, and stopping at the oracle (SPEC §1.5). It is
distinct from spec 006's `Discretizer` (which chooses the grid *within* one run).

## Quick Start

```python
from pathlib import Path
from factory.fidelity import FidelityLadderScheduler, MockSurrogate, mock_adapter_run

scheduler = FidelityLadderScheduler(
    experiment=experiment_spec,
    surrogate=MockSurrogate("pass"),
    adapter_run_fn=mock_adapter_run,
    sandbox_root=Path("runs/fidelity"),
)
while not scheduler.is_complete():
    result = scheduler.run_next_tier(experiment_spec.hypothesis_id)
    print(result.tier.name, result.promoted, result.cost_usd, result.escalated)
```

`run_next_tier` returns a `TierResult` carrying the real measured `cost_usd` /
`wall_clock_seconds`, the `promoted` / `escalated` flags, the `kill_reason` (when
killed), and the `underlying_artifact_hash`. Accessors: `is_complete()`,
`kill_reason()`, `remaining_tiers()`, `history()`.

## CLI

```bash
python -m factory.fidelity inspect --experiment-fixture typical
python -m factory.fidelity kill-criteria --experiment-fixture typical
python -m factory.fidelity run-ladder --experiment-fixture typical   # real traversal w/ mocks
```

## Injection seam (production)

The state machine (G4) binds the real substrate: `adapter_run_fn =
factory.adapter.load(simulator_id).run`, `surrogate` = a closure over
`factory.surrogate.run_surrogate_probe`, and an optional `BudgetTracker`. See
`docs/runbooks/fidelity-ladder.md` for the kill-threshold / escalation / budget-recovery
flows and the exact G4 wiring.

## Typical Usage

See `tests/test_dispatching_scheduler.py` (the spec-017 dispatching contract) and
`tests/test_scheduler.py` / `tests/test_api.py` (the legacy planner facade still
consumed by the G4 driver).
