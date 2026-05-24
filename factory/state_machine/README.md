# `factory.state_machine` — the gate orchestrator (spec 003)

The state machine is the factory's **only orchestrator**. It walks one hypothesis
through the gate sequence **G0 → G6**, calling other modules in order, persisting an
artifact after every gate, and routing on each gate's outcome to the next gate or a
terminal state. It owns three things and nothing else (spec 003 §1):

1. **Sequencing** — the linear G0→G6 walk with explicit recovery branches.
2. **Persistence after each gate** — one content-addressed artifact file per gate
   output, an event per transition, a manifest index per cycle.
3. **Routing on outcome** — a static `(gate, outcome) → successor` table.

It owns **no intelligence** (delegated to the Council, spec 001), **no execution**
(the adapter / Gen-Verifier, spec 008), and **no validation** (spec 009). Those live
behind the **dispatch seam** (`GateDispatcher` / `GateContext`).

Authoritative spec: [`docs/specs/003-state-machine.md`](../../docs/specs/003-state-machine.md).
Debugging guide: [`docs/runbooks/state-machine-debugging.md`](../../docs/runbooks/state-machine-debugging.md).

---

## The gate sequence + routing

A **cycle** is a single hypothesis traversing the gates. The seven gate outcomes are
`pass · fail · qualified · parked · intractable · inconclusive · ood_escalation`. Each
gate routes only the subset of outcomes it can emit; an emitted outcome with no route
raises `GateRouteUndefined` (never silently defaulted).

| Gate | Name | Implementing module | Emits | `pass` → | other routes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| G0 | Domain / dedup | `factory.literature` (+ ledger dedup) | — | G1 | `fail` → `terminate_parked_for_scope_expansion` |
| G1 | Falsifiability | `factory.council` (C1) | `HypothesisSpec` | G1.5 | `fail` → `terminate_discarded` |
| G1.5 | Simulability | `factory.selector` | — | G2 | `fail` → `terminate_parked_for_lack_of_tooling` |
| G2 | Worthiness | `factory.council` (C1) | `HypothesisSpec` | G2.5 | `qualified` → G2.5 (sets `qualified_track`); `fail` → `terminate_discarded` |
| G2.5 | Tractability | `factory.selector` + `factory.genver` | `ExperimentSpec` | G3 | `fail` → `terminate_intractable` |
| G3 | Surrogate | `factory.surrogate` | `SurrogateProbeResult` | G4 | `ood_escalation` → G4 (sets `skip_surrogate`); `fail` → `terminate_falsified` |
| G4 | Validation | `factory.fidelity` + adapter + `factory.validation` | `ValidationResult` | G5 | `fail` → `terminate_falsified`; `inconclusive` → `terminate_inconclusive` |
| G5 | Interpretation + review | `factory.council` (C3, C4) | `RunReport` | G6 | `fail` → `terminate_inconclusive` |
| G6 | Human approval | operator-signed control event | — | `terminate_published_external` | `fail` → `terminate_published_internal_only` |

The route table is the **single source of control flow**:
[`config/state_machine/gate_routes.yaml`](../../config/state_machine/gate_routes.yaml).
It is validated to be a **DAG** at startup (`RouteCycleDetected` on any cycle). Per-gate
config (timeouts, required artifacts, implementing module) lives in
[`config/state_machine/gates/<gate>.yaml`](../../config/state_machine/gates/).

**Cross-gate metadata** is carried on `GateResult.metadata`, not in the route table:
`qualified_track` (G2 `qualified` → G2.5 intensifies), `skip_surrogate` (G3
`ood_escalation` → G4 runs oracle-only), and `skip_dedup` (G0 re-litigation). The route
table is purely a `(gate, outcome) → successor` map.

### Terminal states → `EvidenceResult`

Each cycle ends in one of nine `TerminalState` values, mapped to the closed
four-valued `EvidenceResult` by the canonical §5.4 table (`terminal_to_evidence_result`).
The granular `TerminalState` is stored verbatim on `EvidenceLedgerEntry.terminal_state`;
`EvidenceResult` stays `{passed, falsified, intractable, inconclusive}`.

### On-disk cycle layout (`runs/<cycle-id>/`, spec §4.3)

```
runs/<cycle-id>/
├── MANIFEST.json     index: gate_sequence, terminal_state, result, ledger_entry_hash
├── cycle.jsonl       one event per line (gate_enter / gate_exit / cycle_complete / ...)
├── artifacts/
│   ├── <hash>.json   one content-addressed artifact per gate output
│   └── INDEX.json    hash → artifact_type (orchestrator-owned)
└── sandbox/NNN/      gen-verifier iteration outputs (one dir per iteration)
```

---

## Public API (`factory.state_machine.api`)

```python
from factory.state_machine.api import (
    StateMachine, C5Scheduler,                       # orchestrator + slow-cadence C5
    Gate, GateOutcome, TerminalState, GateResult,    # enums + result record
    GateContext, GateDispatcher,                      # the dispatch seam
    gap_hypothesis_fingerprint,                       # the SSOT dedup/G1 fingerprint
    load_routes, validate_routes, load_gate_config,   # config loaders
    terminal_to_evidence_result,                      # the §5.4 mapping
    GateError, GateTimeoutError, GateRouteUndefined,  # the §6 error hierarchy
    ArtifactNotFound, RouteCycleDetected, ImplementingModuleMissing,
)
```

`StateMachine(cycle_id, domain_scope, budget, run_dir, ledger, mock_mode=False, *,
dispatchers=None)`:

- `run_cycle(gap) -> EvidenceLedgerEntry` — walk G0→terminal; persist + return the
  terminal ledger entry. Budget-cap breaches and gate timeouts auto-route to
  `terminate_intractable`; a missing input artifact routes to `terminate_inconclusive`.
- `run_gate(gate, inputs, metadata=None) -> GateResult` — execute one gate under its
  timeout and resolve the successor from the route table (used by replay/step).
- `replay() -> list[GateResult]` — re-emit the persisted gate sequence with **no
  external calls** (verify-on-read of each modelled artifact).
- `handle_control_event(event)` — record an operator pause/resume/approve/reject/abort.

**Dispatcher resolution (the seam):** `dispatchers` given → live path (the operator
injects `factory.state_machine.gates.build_live_dispatchers(...)`); else `mock_mode=True`
→ scripted dispatchers from `fixtures/mock_outcomes.yaml`; else → no dispatchers (any
live gate dispatch raises `ImplementingModuleMissing`; `replay`/`handle_control_event`
still work). **The orchestrator never imports `gates.py`** — the live dispatchers are
injected, keeping the council/selector/genver weight out of the core.

---

## Running the CLI

`python -m factory.state_machine <subcommand>` (the eight spec-003 ENTRY POINTS). Text
output by default; `--format json` for scripting.

| Subcommand | What it does |
| :--- | :--- |
| `run-cycle` | Run one cycle end-to-end. **Mock by default**; `--live` is the opt-in. |
| `replay --cycle-id <id>` | Re-emit a persisted cycle's gate sequence (no external calls). |
| `inspect --cycle-id <id>` | Print a cycle's `MANIFEST.json` (gate sequence + terminal). |
| `step --pause-after <GATE>` | Run a cycle gate-by-gate, pausing after the named gate. |
| `submit-gaps` | Print the dedup hypothesis fingerprint(s) for gap candidate(s). |
| `run-gate --cycle-id <id> --gate <G>` | Execute a single gate over explicit `--inputs TYPE=HASH`. |
| `validate-routes` | Load `gate_routes.yaml` and run the DAG validator (OK / non-zero). |
| `force-terminate --cycle-id <id>` | Force a stuck cycle to a clean terminal (operator override). |

### Mock vs. live — and the spend guard

**Mock is the default and primary path.** Mock mode uses scripted per-gate outcomes
from `fixtures/mock_outcomes.yaml` and makes **no network / LLM / OpenAlex call**:

```bash
# The spec's documented example — a full mock cycle to terminate_published_external:
python -m factory.state_machine run-cycle --gap-fixture sample --mock-mode

# A mock cycle from a free-text seed:
python -m factory.state_machine run-cycle --mock-mode --seed-query "quasi-isodynamic stellarator"
```

**`--live` is the only path that builds the live dispatchers** (and so can spend real
budget). It is **required explicitly** — the CLI **never** triggers live LLM/OpenAlex
spend without it:

```bash
# Opt-in to a real cycle (builds live dispatchers via build_live_dispatchers):
python -m factory.state_machine run-cycle --live --seed-query "<topic>" --cost-cap-usd 25
```

The CLI builds the live dispatchers through
`factory.state_machine.gates.build_live_dispatchers` and does **not** import
`factory.operator` (the state-machine CLI sits *below* the operator in the import-linter
layer contract). Budget-cap breaches inside any live dispatcher propagate uncaught and
the orchestrator routes them to `terminate_intractable`.

### Debugging a stored cycle (no external calls)

```bash
python -m factory.state_machine inspect --cycle-id <id>          # manifest + terminal
python -m factory.state_machine replay  --cycle-id <id>          # re-walk persisted gates
python -m factory.state_machine step --pause-after G2.5 --gap-fixture sample --mock-mode
python -m factory.state_machine validate-routes                  # DAG check (OK / non-zero)
```

See the runbook ([`docs/runbooks/state-machine-debugging.md`](../../docs/runbooks/state-machine-debugging.md))
for the common error signatures (`GateTimeoutError`, `GateRouteUndefined`,
`ArtifactNotFound`, `RouteCycleDetected`) and their recovery paths.

---

## Typical usage

`tests/test_state_machine_typical_usage.py` runs a full mock cycle and asserts the
terminal `EvidenceLedgerEntry`, the `MANIFEST.json`, and the `cycle.jsonl` shape; it
reproduces the canonical reference trace in `fixtures/cycles/reference_cycle.json`.
