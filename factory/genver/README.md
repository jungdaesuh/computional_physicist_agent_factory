# Genver Module (Spec 008 — Generator-Verifier Loop)

This module implements the Generator-Verifier loop described in
`docs/specs/008-generator-verifier.md`. It is the factory's code-execution
substrate: a bounded ReAct loop that drives an LLM agent to propose **candidate
boundaries** which drive the spec-006 domain adapter for the selected
`simulator_id`, runs the real simulator on each, and atomically promotes the
surviving candidates into a SQLite candidates ledger.

It owns *getting code to run and emitting candidates* — NOT whether the science
is correct (that is decided downstream at G3 surrogate / G4 validation portfolio).

## What it does

- Drives `google/gemini-3.5-flash` (via the shared OpenRouter client, spec 018)
  through a bounded ReAct loop over the 8-tool surface
  (`query_db / read_file / list_files / run_python / write_candidate /
  write_notes / done / stop_run`).
- `run_python` runs UNTRUSTED agent code in a hardened subprocess sandbox
  (`setrlimit` + wall-clock + import allowlist + FS write-shim + Linux
  netns/seccomp); the code only *proposes* control-knob dicts via
  `propose_candidate(...)`. The TRUSTED parent then runs the real
  adapter/simulator on each proposal — the adapter's first-party solvers are
  never reachable from the untrusted child.
- Atomic all-or-none promotion: every staged `candidate_<n>.json` is
  canonicalized + sanitized; if any fails, NOTHING is promoted and staging is
  preserved for forensics. If all pass, candidates are enqueued inside one SQLite
  transaction; staging is wiped only after `conn.commit()` succeeds.

## Quick Start

Run this module in mock mode (no LLM, no network; drives the REAL promotion
pipeline with a mock adapter — it is NOT an always-pass):

```bash
python -m factory.genver run --experiment-fixture sample --mock-mode
```

Live runs are driven programmatically by the state-machine adapter at G2.5/G3.5;
the CLI never constructs an OpenRouter client (so it can never make a live call).

## Typical Usage

See `tests/test_genver_typical_usage.py` for a complete adapter-driven
candidate-generation + atomic-promotion example using a scripted-transcript
client (no live LLM) that runs a real simulator.

## Debugging

See `docs/runbooks/genver-debugging.md`.
