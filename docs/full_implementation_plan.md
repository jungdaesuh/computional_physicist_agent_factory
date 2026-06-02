# Full Implementation Plan — Remaining SPEC Surface (C1 + C2 + Engineering)

> Created 2026-06-01 · Branch base: `prod-readiness-rebuild` (after commit `bdb219d`)
> Tracker: task list #1–#7 (see session). Companion to `docs/phase_bc_followups_implementation_plan.md` (T1–T8, landed).

## Purpose

`docs/SPEC.md` §11 Phase A/B/C and the T1–T8 follow-ups are implemented and green. This file
tracks the **remaining work to reach "full implementation"** as scoped by the operator on
2026-06-01: the open-research carve-outs (C1, C2) plus the genuine engineering items that were
deferred behind Phase-B flags/stubs. It is the SSOT for sequencing, grounding, and validation of
that build. The operator's four scoping decisions are baked in (see Current Context).

## Goals

- Fidelity-ladder tier-transition telemetry is recorded to `cycle.jsonl` (no longer dropped).
- The Strategy Archive can carry priors across runs when configured for Phase B, without changing
  Phase-A canonical defaults.
- Project docs (per-spec checklists, followups plan, INDEX) truthfully reflect what is landed.
- The G3 surrogate cheap-probe offers real MLP and Gaussian-Process backends, not stubs.
- The `Budget` artifact enforces a rate-of-spend ceiling (SPEC §10 cost-escalation defense),
  not just hard caps + an 80% warning.
- The catalog can **propose** a manifest from upstream natural-language docs (C1), with every
  proposed field still gated by the existing human-verify + license + smoke-test checks.
- A cross-domain generator-verifier path (C2) exists and its generalization quality is **measured**
  by an evaluation harness, not asserted.

## Non-Goals

- **G6 cryptographic operator-binding.** Operator decision: keep the Phase-A access-control trust
  boundary (the autonomous loop cannot write `runs/_control/` or hold the operator token). No
  forge-proof signature work this cycle (`factory/state_machine/gates.py:1370–1373`).
- **Auto-submitting to arXiv.** SPEC §1 #6 / §4 G6 — the upload stays a human action.
- **Authoring ~30 real catalog manifests.** Operational/human-curated onboarding; C1 builds the
  *proposal mechanism*, not the manifests themselves.
- **torch / gpytorch dependency stack** (see Open Question ①; default is sklearn, zero new deps).

## Current Context

- **Build is green:** `ruff` clean · `mypy --strict` clean · `import-linter` 3/3 · `pytest` 1120
  collected. Verified 2026-06-01.
- **Operator scoping decisions (2026-06-01):** (1) full impl **includes C1 + C2**; (2) **add
  rate-of-spend throttle**; (3) **add MLP + GP** surrogate backends; (4) G6 **stays access-control**.
- **Stream 1 (fidelity telemetry) is landed this session:** `factory/telemetry/api.py:88` now lists
  `"factory.fidelity"` in `KNOWN_NAMESPACES`; the stale W5 note in `factory/fidelity/events.py:7`
  is corrected; regression test `factory/telemetry/tests/test_api.py::test_fidelity_namespace_registered_and_emittable`.
  60 passed, ruff + mypy clean.
- **Streams 2–3 are landed this session:** Stream 2 added `StrategyArchiveConfig.phase_b()` +
  end-to-end cross-run-transfer coverage through the public archive method (full strategy suite 61
  passed, ruff + mypy clean). Stream 3 marked the followups plan complete, ticked Streams 1–2 here,
  and added the authoritative `INDEX.md` note on historical per-spec checklists.
- **Strategy config:** `StrategyArchiveConfig` (`factory/strategy/strategy_config.py:21`) defaults are
  Phase-A canonical (`surprise_mode="binary"`, `parallel_lineages_k=1`, `cross_run_transfer_k=0`).
  Phase-B values are documented in the docstring but there is **no preset** and **no Phase-B
  construction site** — all three callers build `StrategyArchiveConfig()` with defaults
  (`operator/live.py:728`, `operator/live.py:937`, `strategy/cli.py:48`). `transfer_priors_from`
  exists at `factory/strategy/archive.py:800`.
- **Surrogate backends:** `factory/surrogate/models.py` ships a real `RandomForestBackend`; `MLPBackend`
  (`:94`) and `GaussianProcessBackend` (`:114`) raise `NotImplementedError`. SSOT factory
  `build_backend(kind)` (`:134`); `SurrogateKind = Literal["random_forest","mlp","gaussian_process"]`.
- **Budget:** the SSOT spend gate is `BudgetTracker.check_and_deduct` (`factory/budget/api.py:641`),
  which already raises `BudgetExhausted` / `AggregateCapTriggered`. A 24h daily window
  (`_DAY_WINDOW`, `:52`) with roll-forward logic (`_lazy_reset_day`, `:465`) already exists — the
  velocity check slots alongside it. Warning fraction `_CAP_WARNING_FRACTION = 0.8` (`:58`).
- **C1:** `propose_manifest_from_documentation` (`factory/catalog/onboard.py:290`) raises
  `NotImplementedError`; the Phase-B repo-metadata sibling `propose_manifest_from_repo` exists; the
  human-verify gate uses `DRAFT_SENTINEL = "TODO-HUMAN-VERIFY"` (`:198`). LLM substrate is
  `from factory.llm_client import OpenRouterClient`.
- **C2:** the `methodology_transfer` gap type is detected (`factory/literature/analysis.py:259`); the cross-domain
  scope gate is enforced at **G1.5** (`_run_g1_5` → `_cross_domain_out_of_scope`, `factory/state_machine/gates.py:594`/`:646`; it PARKs the cross-domain *proposal* and explicitly scopes out code-gen generalization at `:603–605`); cross-domain crossover
  lineage is already tagged in `BehaviorDescriptor.cell_id` (T5, `archive.py:458`). The actual
  cross-domain *generator* is not built (`factory/artifacts/specifications.py:194` — "deliberately
  NOT modeled").

## Rationale

Sequenced by tractability × value. Stream 1 (done) closes a real telemetry-dropping bug for one
line. Streams 2–3 are bounded and unblock observability/cost-safety. Stream 4 completes a spec'd
surface with zero new dependencies. Stream 5 (budget) is a cost-**integrity** change, so it carries
the heaviest gate (Tier 4 sign-off). Streams 6–7 are SPEC §13 open research; the design choice that
makes them honest is to **build the mechanism and route its outputs through deterministic gates /
measurement**, so a hallucinating LLM or a non-generalizing code-gen is *caught/measured*, never
trusted. C2 is sequenced last because it is the least bounded.

## Assumptions

- sklearn (already a dependency) is sufficient for MLP + GP backends at Phase-A data sizes
  (10²–10³ points). [Open Question ① — operator may override to torch/gpytorch.]
- Rate-of-spend breach should **pause the cycle loudly** (mirror `BudgetExhausted`), not slow or
  alert-only. [Open Question ② — operator confirms before Stream 5 wiring.]
- `transfer_priors_from` (`archive.py:800`) is correct as written and only needs a non-zero
  `cross_run_transfer_k` + a real source archive to exercise; **must be verified** in Stream 2,
  not assumed.
- C1's existing license/smoke-test/human-verify gates are strong enough to catch a hallucinated
  manifest field — i.e., C1 needs no *new* gate, only the proposal generator. **Verify** the gate
  path rejects a `DRAFT_SENTINEL`-bearing draft before relying on it.

## Implementation Plan

### Phase 1 — Bounded, no external decision (tasks #1–#3)

1. **Stream 1 — Wire `factory.fidelity` telemetry (task #1)** — ✅ DONE 2026-06-01
   - [x] Add `"factory.fidelity"` to `KNOWN_NAMESPACES` (`factory/telemetry/api.py:88`).
   - [x] Correct the stale W5 "dormant" comment (`factory/fidelity/events.py:7`).
   - [x] Regression test: fidelity tier events register + land in `cycle.jsonl`.

2. **Stream 2 — Strategy cross-run prior transfer, Phase-B preset (task #2)**
   - [x] Add a `StrategyArchiveConfig.phase_b()` classmethod (NOT a default change): sets
     `surprise_mode="graded"`, `parallel_lineages_k=4` (operator-tunable, spec 016 §open),
     `cross_run_transfer_k=8`, reusing the existing `__post_init__` invariant checks (`strategy_config.py:53`).
   - [x] Verify `transfer_priors_from` (`archive.py:800`) end-to-end through the PUBLIC
     `StrategyArchive.transfer_priors_from` over the real schema (top-K `LIMIT` + `reward_ema`-DESC
     ordering; imported rows carry `transferred_from_exp_<id>` provenance + reset EMAs).
   - [x] **Decided:** `phase_b()` IS the activation surface; the three callers stay on
     `StrategyArchiveConfig()` (Phase-A byte-identical), so no operator-facing switch is wired —
     entering Phase B is a one-line `.phase_b()` swap, deferred as an operational-policy decision (YAGNI).
   - [x] Tests: `test_strategy_config.py::{test_phase_a_defaults_are_canonical, test_phase_b_preset_invariants}`,
     `test_transfer.py::test_archive_transfer_priors_carries_top_k_through_public_method`.

3. **Stream 3 — Reconcile stale doc checkboxes (task #3)**
   - [x] Mark `docs/phase_bc_followups_implementation_plan.md` complete — T1–T8 landed in
     `d51721c` / `bdb219d`; all boxes ticked + a completion banner added.
   - [x] Do NOT mass-tick the ~416 per-spec `- [ ]` build-checklist boxes (would overclaim without
     per-item evidence and would wrongly tick genuine carve-outs — e.g. spec 010's Phase-B
     active-learning hook, the C1/C2 stubs). Instead: one authoritative `INDEX.md` note that per-spec
     `## TODO Checklist` sections are historical build logs; canonical per-spec status is the §2 ☑.
   - [x] Keep `INDEX.md` truthful (the only genuinely-open milestone line is the human arXiv upload).

### Phase 2 — MLP + GP surrogate backends (task #4) — Open Question ①

4. **Stream 4 — Real MLP + GP backends behind the existing `SurrogateBackend` Protocol**
   - [ ] Implement `GaussianProcessBackend` with `sklearn.gaussian_process.GaussianProcessRegressor`;
     `predict_with_uncertainty` returns `(mean, std)` via `predict(x, return_std=True)`. Fixed
     `random_state` for determinism (mirror `_RANDOM_STATE`, `models.py:31`).
   - [ ] Implement `MLPBackend` as a deep ensemble of `sklearn.neural_network.MLPRegressor`
     (N members, distinct fixed seeds); `y_pred = mean`, `sigma = std` across members.
   - [ ] Keep `build_backend` (`models.py:134`) dispatch + `kind` attributes unchanged; remove the
     `NotImplementedError` stubs; ensure joblib-serializable (registry persists `model.bin`).
   - [ ] Tests: determinism (same data+kind → same fit/predict), uncertainty sanity (σ ≥ 0; σ shrinks
     with more training density), registry round-trip, OOD path still escalates.

### Phase 3 — Budget rate-of-spend throttle (task #5) — Open Question ②; Tier-4 sign-off

5. **Stream 5 — Trailing-window spend-velocity enforcement (cost integrity boundary)**
   - [ ] Add `BudgetRateExceeded(BudgetError)` (`factory/budget/api.py`), loud, mirroring
     `BudgetExhausted` (`:71`).
   - [ ] Add a trailing-window velocity check inside `check_and_deduct` (`:641`) — the SSOT spend
     gate — alongside the existing daily-cap logic; reuse the window machinery at `:465`.
   - [ ] Externalize `max_spend_rate` ($/window) + window length as infrastructure config (NOT an
     internally-owned knob); document + type + test the surface.
   - [ ] Wire honoring into the orchestrator: a `BudgetRateExceeded` pauses the cycle + emits an
     auditable `factory.budget.*` event; never silent. Confirm the genver/council spend sites route
     through `check_and_deduct`.
   - [ ] Rollback + observability plan written into the PR description (Tier-4 gate).
   - [ ] Tests: breach raises + pauses; under-rate passes; window roll resets velocity; aggregate +
     per-hypothesis caps still fire independently.

### Phase 4 — C1 autonomous NL-from-docs onboarding (task #6) — research; checkpoint first

6. **Stream 6 — `propose_manifest_from_documentation` as a gated LLM extractor**
   - [ ] Implement the extractor over `documentation_text` using `OpenRouterClient`, returning a
     `ManifestProposal` whose unverifiable fields carry `DRAFT_SENTINEL`.
   - [ ] Route the proposal through the **existing** Phase-B gates (license audit, container
     smoke-test, human-verify) — no new gate; verify a `DRAFT_SENTINEL`-bearing draft cannot activate.
   - [ ] Honest in-code framing: autonomous *proposal*, gate-verified *activation* (Pattern-64 / no
     overclaim).
   - [ ] Tests: extractor produces a well-formed proposal from a fixture doc; the gate path **refuses**
     a draft with unverified fields; a fully-human-verified draft activates.

### Phase 5 — C2 cross-domain code-gen path + eval harness (task #7) — hard research; checkpoint; last

7. **Stream 7 — Cross-domain generator-verifier path + measured pass-rate**
   - [ ] Build the cross-domain code-gen path: given a `methodology_transfer` hypothesis
     (source-domain method → target-domain simulator), assemble adapter-targeted prompts with
     retrieved source-domain exemplars; run through the existing genver loop + G4 validation.
   - [ ] Attribute via the existing crossover lineage tag (`archive.py:458`, T5).
   - [ ] Build an **evaluation harness** measuring cross-domain pass-rate across the seeded domain
     pairs; report the number — do not assert generalization.
   - [ ] Tests: the path runs E2E on ≥1 seeded source→target pair through `run_portfolio`; the
     harness emits a pass-rate artifact.

## Validation Plan

- [ ] Per-stream targeted tests pass (paths listed above).
- [ ] `.venv/bin/ruff check .` clean.
- [ ] `.venv/bin/mypy --strict factory/` clean.
- [ ] `.venv/bin/lint-imports` → 3 contracts kept, 0 broken (esp. Streams 5/6 touching budget/catalog).
- [ ] `.venv/bin/python -m pytest factory/ -q` green (must not regress from the current 1120-collected baseline (1119 passed, 1 skipped)).
- [ ] Stream 4: no new entries in the dependency lockfile (sklearn-only) — confirms zero new deps.
- [ ] Streams 2/5 schema/contract touches: hash-stability + back-compat of any touched artifact;
      existing fixtures still `verify_self()`.
- [ ] Crucible adversarial pass on each stream's diff before merge (reviewer-until-PASS).

## Risks and Mitigations

- Risk: Stream 2 flips a default and silently changes Phase-A archive behavior.
  Mitigation: a `phase_b()` **preset** + an explicit construction switch; Phase-A defaults untouched;
  a test asserting off-switch behavior is byte-identical.
- Risk: Stream 5 over-throttles and stalls a legitimate burst, or under-throttles and lets cost run.
  Mitigation: externalized rate/window config; loud auditable pause (never silent); Tier-4 sign-off
  + rollback plan before wiring; per-hypothesis and aggregate caps remain independent backstops.
- Risk: Stream 4 GP/MLP uncertainty is mis-calibrated and weakens the G3 OOD gate.
  Mitigation: σ-sanity tests; OOD escalation path unchanged; RF stays the `default_backend()`.
- Risk: C1 extractor hallucinates manifest facts (license, base image) that reach activation.
  Mitigation: zero new trust — every field passes the existing license/smoke-test/human-verify gates;
  a test proves a `DRAFT_SENTINEL` draft cannot activate.
- Risk: C2 does not generalize (the SPEC §13 open problem).
  Mitigation: the deliverable is the mechanism + a **measured** pass-rate, framed as an empirical
  result; no claim of success is encoded.

## Completion Criteria

- [ ] Streams 1–5 landed with targeted tests; full suite green; ruff/mypy/import-linter clean.
- [ ] Fidelity telemetry observable in `cycle.jsonl` during a real cycle. (Stream 1 ✅)
- [ ] MLP + GP selectable via `build_backend` with zero new dependencies.
- [ ] A rate-of-spend breach is demonstrably caught and pauses a cycle with an audit event.
- [ ] C1 proposes a manifest from a fixture doc and the gate path refuses an unverified draft.
- [ ] C2 runs E2E on ≥1 seeded source→target pair and emits a cross-domain pass-rate artifact.
- [ ] `docs/INDEX.md` + per-spec checklists reflect reality.

## Open Questions

- **① Surrogate backend deps (Stream 4):** sklearn (default, zero new deps, exact GP — better at
  Phase-A sizes) vs the spec-anticipated torch/gpytorch stack? — decision owner: operator. Default
  stands unless overridden.
- **② Rate-of-spend action (Stream 5):** pause-on-breach (default, mirrors hard caps) vs slow
  (inject delay, keep running) vs alert-only? — decision owner: operator; confirm before wiring.
- **Stream 7 scope:** does retirement/attribution need to propagate into the Strategy Archive beyond
  the existing crossover tag, or is the eval-harness pass-rate the sole C2 deliverable this cycle?
