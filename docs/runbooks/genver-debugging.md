# Runbook: Debugging the Generator-Verifier Loop

> What this covers: triaging genver cycles that did not promote a candidate —
> max-turns exhaustion, soft cost-cap / hard budget exhaustion, sandbox resource
> overruns, tool-call rejection, candidate-validation (all-or-none) failures,
> adapter failures, and atomic-promote races — across the bounded ReAct loop
> owned by spec 008. · When to use: a `GenVerResult.outcome` in the
> `intractable_*` / `cost_capped` / `promoted_no_candidates` set, a `run_python`
> sandbox subprocess returned non-zero, or the operator alert raised
> `StagingPromoteRaced` / `RollbackFailed`. · Estimated time: ~15 minutes.

## 1. Mental model

**The loop owns generating candidate boundaries and getting them through the real
simulator; it does NOT own whether the science is right.** Spec 008 §1/§5.10:
numerical gullibility and invariant hacking are downstream defenses (G3 surrogate,
G4 portfolio). If the failure is "the candidate ran but produced physically wrong
output", you are in the wrong runbook — see `validation-debugging.md`.

Two trust levels (the security split, G-01):
- **`run_python` agent code is UNTRUSTED** and runs in the hardened subprocess
  sandbox under the LLM-codegen import allowlist (`config/sandbox_imports.yaml`).
  It only calls `propose_candidate(boundary_dict)` to emit control-knob dicts.
- **The adapter run is TRUSTED**: the parent calls
  `factory.adapter.load(simulator_id).run(spec_with_candidate, sandbox/parents/<n>)`
  on each proposal. The adapter's first-party solvers use a SEPARATE allowlist
  (`config/adapter_sandbox_imports.yaml`) and are never reachable from the
  untrusted child.

## 2. Terminal outcomes (`GenVerResult.outcome`, 8 values)

`run()` never raises for these normal modes — they are encoded in the result:

| `GenVerOutcome` | meaning | `error_type` (when set) |
| :--- | :--- | :--- |
| `promoted` | ≥1 candidate enqueued in the SQLite ledger | — |
| `promoted_no_candidates` | agent called done/stop_run with nothing staged | `empty_output_done` if it staged nothing after tool failures |
| `intractable_max_turns` | hit `max_turns` (25) with no terminal | `max_turns_no_output` |
| `intractable_tool_rejected` | a tool call failed `validate_tool_call` | — |
| `intractable_stage_failed` | candidate validation failed (all-or-none) | `candidate_validation_failed` |
| `intractable_sandbox_failed` | the sandbox could not execute (hardening fail-closed) | — |
| `cost_capped` | soft `cost_cap_usd` / hypothesis headroom would be breached | — |
| `stopped_by_agent` | the agent called `stop_run` (wrote `runs/<cycle>/STOP`) | — |

`run()` DOES raise (uncaught) only for unrecoverable infrastructure:
`SandboxLaunchError` (e.g. a symlinked `sandbox_dir`, or Linux netns/seccomp that
cannot be applied), `StagingPromoteRaced`, `RollbackFailed`, and the hard budget
trio (`BudgetExhausted` / `AggregateCapTriggered` / `ReservationExpired`,
including the spec-008 `iteration_cap` enforced via `record_iteration`). The state
machine maps these to `terminate_intractable`.

## 3. On-disk layout

```
runs/<cycle-id>/
├── candidates.db                # SQLite candidates ledger (the promotion target)
└── sandbox/<NNN>/
    ├── run_python.py            # the last preamble-wrapped agent code that ran
    ├── staging/                 # per-cycle staging; wiped only AFTER conn.commit()
    │   ├── _proposed/           # proposed_<n>.json the run_python child emitted
    │   └── candidate_<n>.json   # canonicalized boundary + computed observable
    ├── parents/candidate_<n>/   # the adapter's per-candidate output tree
    │   └── adapter_outputs/<seed>/run_artifacts.json
    ├── notes.md                 # write_notes scratchpad (≤64 KB; survives errors)
    ├── STOP                     # written by stop_run; outer state machine polls it
    └── genver_result.json       # the persisted GenVerResult (model_dump_json)
```

The pre-spec-008 per-iteration `blueprint.py` / `MANIFEST.json` layout is
**deprecated and gone** — there is no `blueprint.py`, no `harness.py`, no
`MANIFEST.json`. A turn is not an iteration; turns share one staging dir.

## 4. Steps

### 4.1 Read the result

```bash
cat runs/<cycle-id>/sandbox/<NNN>/genver_result.json
```

Key fields: `outcome`, `terminal_status`, `error_type`, `diagnostic`,
`promoted_candidate_shas`, `skipped_duplicate_count`, `skipped_invalid_count`,
`progress_kind`, `iteration_count` (turns executed), `cost_usd`, `total_tokens`,
`isolation_level` (`kernel` on the prod Linux container, `degraded` on macOS dev).

### 4.2 Inspect the candidates ledger

```bash
sqlite3 runs/<cycle-id>/candidates.db \
  "SELECT id, sha256, problem, model_route, seed, operator_family FROM candidates;"
```

`problem` is the `simulator_id`. `sha256` is the canonical content hash (the dedup
key) and matches `promoted_candidate_shas`. The agent's own `query_db` tool reads
this same table read-only.

### 4.3 Inspect a `run_python` execution

`run_python` writes the (preamble-wrapped) agent code to `sandbox/<NNN>/run_python.py`
and runs it in the sandbox. Each execution appends a `StageOutcome` to
`genver_result.json` (`stage_name="run_python:turn_<k>"`). Check `passed`,
`exit_code`, `timed_out`, `isolation_level`. If `passed=false`, the agent code
crashed, timed out, OOM'd, or hit a policy violation (disallowed import / write
escape) — the loop continues and the agent may retry.

### 4.4 Categorize the failure

- **`promoted_no_candidates` + `empty_output_done`** — the agent finished after
  its tool calls failed (e.g. every `run_python` was rejected by the safety gate,
  or every proposed boundary failed its adapter run). Read the per-turn
  observations; the most common causes are an unsafe import in `run_python`
  (rejected loudly by `validate_python_safety`) or a `simulator_id` with no
  registered adapter.
- **`intractable_stage_failed` + `candidate_validation_failed`** — at least one
  staged `candidate_<n>.json` failed canonicalization/sanitization (non-JSON
  scalar, or NaN/Inf). All-or-none fires: NOTHING was promoted and `staging/` is
  preserved. The `diagnostic` lists every failing candidate. Inspect
  `runs/<cycle-id>/sandbox/<NNN>/staging/candidate_*.json`.
- **`intractable_max_turns`** — the agent never called `done`/`stop_run` within
  `max_turns`. Inspect the per-turn observations in the message history; usually
  the agent kept proposing without converging, or never proposed at all.
- **`intractable_tool_rejected`** — a tool call was missing a required arg (e.g.
  `run_python` with no `code`). The agent emitted a malformed tool call.
- **`cost_capped`** — `cost_cap_usd` or the per-hypothesis dollar headroom would
  be breached before the next LLM round-trip. Not an error; a budget halt.
- **`intractable_sandbox_failed`** — the sandbox child could not apply its
  required hardening (on Linux: netns/seccomp could not be installed; fail-closed
  rather than run with network). Infrastructure, not loop config.

### 4.5 Budget accounting

Each LLM round-trip records via `budget_tracker.record(...)` and bumps the
iteration counter via `record_iteration(...)`. The spec-008 `iteration_cap` is
enforced inside `record_iteration` (raises `BudgetExhausted` when the
per-hypothesis iteration budget is spent — propagates uncaught to the state
machine). The compaction summarizer also records its cost (same model, spec §5.3).

### 4.6 `StagingPromoteRaced` / `RollbackFailed` (hard halts)

- `StagingPromoteRaced` — a staged candidate file vanished between the validation
  listing and the read (another process touched `staging/`). A bug, not a
  recoverable runtime. Confirm only one factory process owns the cycle dir.
- `RollbackFailed` — `wipe_staging` raised a filesystem error AFTER
  `conn.commit()` succeeded. The cycle is durably recorded but `staging/` leaks.
  Most common cause: a stale file lock (`lsof | grep runs/<cycle-id>/sandbox/`).
  Close the offending process; clean up manually once forensics is complete. Do
  NOT hand-edit `candidates.db`.

## 5. Verification

After any fix, confirm in mock mode (drives the REAL pipeline with a mock adapter):

```bash
python -m factory.genver run --experiment-fixture sample --mock-mode
```

Then:
1. The terminal `outcome` changed as expected (`cat .../genver_result.json`).
2. The candidates ledger reflects the promotion
   (`sqlite3 runs/<cycle>/candidates.db "SELECT COUNT(*) FROM candidates;"`).
3. `config/genver.yaml`: `max_turns: 25`, `auto_compact_token_limit: 200000`,
   `preserve_turns: 5`, `notes_bytes_cap: 65536` — these are spec-fixed; do not
   auto-tune them.
4. The sandbox gate still rejects unsafe code:
   `pytest factory/genver/tests/test_ast_safety.py factory/genver/tests/test_sandbox.py -q`.
5. The all-or-none + query_db paths still hold:
   `pytest factory/genver/tests/test_promote_and_budget.py factory/genver/tests/test_compaction_and_query.py -q`.

## 6. Related

- Spec 008 (Generator-Verifier Loop) — owns the loop, the 8-tool surface, the
  sandbox, the promotion-gate verifier (canonicalize + sanitize), and the SQLite
  atomic-promote contract.
- Spec 006 (Domain Adapter) — owns the abstract solver interface the candidates
  drive. If the failure is "the adapter raised", that spec is where the fix lives.
- Spec 013 (Budget Tracker) — owns the running ledger, the cost/iteration caps,
  and the hard budget trio that propagates uncaught.
- Spec 003 (Gate State Machine) — owns the G2.5/G3.5 dispatch into and out of this
  loop; maps `GenVerOutcome` to `GateOutcome` (genver does not import
  state_machine).
- `factory/genver/tests/test_genver_typical_usage.py` — the canonical
  adapter-driven candidate-generation + atomic-promotion trace.
