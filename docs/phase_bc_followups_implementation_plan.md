# Phase B/C Follow-Ups — Implementation Plan

> Created 2026-05-30 · Owner: TBD · Branch base: `prod-readiness-rebuild` (after commit `dfacb3f`)
>
> **Status (2026-06-01): ✅ COMPLETE.** T1–T8 landed in `d51721c` + `bdb219d` (enforced per-domain
> cross-sim coverage, consequential C5 retirement, `mixed`-tolerance legs, cross-domain crossover
> lineage tag, G6 approval projection, expansion-criterion kind). Build green: `ruff` / `mypy --strict`
> / `import-linter` 3/3 / `pytest`. The checkboxes below are ticked and retained as a historical record.

## Purpose

The Phase B/C rollout of `docs/SPEC.md §11` is implemented, Crucible-reviewed (PASS), and committed (`dfacb3f`, 43 files). This file tracks the **remaining implementable engineering work** the gap-analysis and Crucible passes surfaced but intentionally deferred. It excludes SPEC-declared open research (C1 NL-onboarding, C2 cross-domain code-gen) and operational/human work (catalog growth to ~30 entries, the human arXiv upload), which are not code tasks.

## Goals

- Turn `Catalog.cross_simulator_coverage()` from a queryable accessor into an **enforced** per-active-domain invariant (SPEC §11 Phase B "cross-sim enabled for ≥1 observable in each active domain").
- Prove cross-simulator validation **end-to-end through `run_portfolio`** for all three seeded domains, not just quantum-1d.
- Make C5 cluster-retirement **consequential** — a retired saturated cluster is suppressed from G0 re-litigation (today it is only recorded).
- Close the remaining latent/low-risk artifact gaps (`mixed` tolerance legs, cross-domain crossover lineage tag, G6 approval projection).
- Keep `docs/INDEX.md` status truthful.

## Non-Goals

- C1 autonomous NL-from-documentation onboarding (SPEC §5.4 — open research; stub stays).
- C2 cross-domain **code-gen** generalization (SPEC §13 — open research; only the proposal/scope surface exists).
- Authoring ~30 real catalog manifests (operational human-curated onboarding; SPEC §13 bottleneck).
- Auto-submitting to arXiv (SPEC §1 #6 / §4 G6 — human action by design).

## Current Context

- **Build is green:** `ruff` clean · `mypy --strict` clean (498 files) · `import-linter` 3/3 · `pytest` 1085 passed / 1 skipped.
- Cross-sim accessor exists: `factory/catalog/api.py:977` `cross_simulator_coverage() -> dict[DomainName, tuple[ObservableName, ...]]`. **No production consumer yet.**
- Three seeded cross-validatable domain pairs (manifests under `factory/catalog/manifests/`): `classical-orbit-rk ↔ classical-orbit-symplectic` (observable `orbital_energy_drift`), `fieldline-biotsavart ↔ fieldline-quadrature` (`rotational_transform`), `quantum1d-schrodinger-fd ↔ quantum1d-schrodinger-numerov` (`ground_state_energy`).
- Validation entry point: `factory/validation/portfolio.py:559` `run_portfolio(...)`; cross-sim runner `factory/validation/cross_runner.py`.
- C5 retirement: `factory/state_machine/c5.py` `Retire-cluster:` directive → `C5DecisionRecord.saturated_clusters[].retired` (persisted via `Ledger.list_c5_decisions`, `factory/ledger/api.py:1148`). Retirement is **recorded only**.
- G0 dedup pre-check runs in `StateMachine.run_cycle` (per `factory/state_machine/gates.py:419-431`), keyed on `gap_hypothesis_fingerprint(gap)` (`gates.py:512`) — the SAME `hypothesis_id` axis `retired` uses. Relitigation store: `relitigate_triggers` table (`factory/ledger/api.py:632,948,1289`).
- Expansion criteria SSOT: `factory/state_machine/expansion_criteria.py:46` `_STRUCTURED_KINDS = ("max_saturated_clusters", "min_feasible_findings")`, `ExpansionSignals` (`:80`).
- Equivalence tolerance: `factory/catalog/api.py:248` `EquivalencePair` (single scalar `tolerance`); `factory/validation/cross_runner.py:85` `_split_tolerance` degenerates `mixed` to one scalar.
- Strategy crossover: `factory/strategy/archive.py:450` `StrategyKind.CROSSOVER` branch (arity-only); `BehaviorDescriptor.cell_id` (`archive.py:103,820`).
- G6 approval is event-derived: `factory/writer/api.py:395` always emits `g6_approved=False`; queue projection `factory/operator/live.py:1367` `get_live_approval_queue()`.

## Rationale

These are the gap items where the *deliverable is genuine engineering* (not research or ops). T1 + T7 are the high-value ones: T1 makes the SPEC §11 cross-sim guarantee enforced rather than aspirational; T7 makes the (now-correctly-measured, per mistake-book Pattern 64) retirement decision actually change factory behavior instead of being an audit label. The rest are low-risk closure of latent edges. The batching maximizes parallelism by assigning **disjoint file clusters** (the same discipline used for the Phase B/C waves), serializing only where two tasks share a hub file (`state_machine/api.py`, `ledger/api.py`).

## Assumptions

- `gap_hypothesis_fingerprint(gap)` (the G0 dedup key) equals the `hypothesis_id` recorded on `SaturatedCluster` / `C5SaturatedClusterDecision`. **Must be verified before T7** — if they differ, T7 needs an explicit cluster→fingerprint mapping.
- "Active domain" for T1 = the domains in the live `DomainScope.allowed_domains` (operational scope), reconciled against catalog-present domains.
- Encoding a cross-domain lineage tag in `BehaviorDescriptor.cell_id` (T5) avoids a `Strategy`/`BehaviorDescriptor` schema change (the schema portability is an open question, spec 016 §open).

## Implementation Plan

### Batch 1 — parallel (4 disjoint write-agents + 1 doc task)

1. **T1 — Enforce per-active-domain cross-sim coverage** *(owner: catalog+validation cluster; SPEC §11 Phase B, §8; gap B2-G1)*
   - [x] Add a coverage precondition that consumes `Catalog.cross_simulator_coverage()` (`factory/catalog/api.py:977`) inside `run_portfolio` (`factory/validation/portfolio.py:559`) or a dedicated `verify_domain_coverage(catalog, domain_scope)` in `factory/validation/`.
   - [x] Define the policy: a `DomainScope.allowed_domains` entry with **no** cross-validatable observable is flagged LOUD (warning event + `CheckOutcome.details`) — do not silently pass. Decide block-vs-warn with reference to SPEC §8 reweighting (when cross-sim unavailable, reweight; do not hard-fail).
   - [x] Expose the per-domain coverage as a typed signal so T3 can consume it (return shape: `dict[DomainName, tuple[ObservableName, ...]]`).
   - [x] Tests: `factory/validation/tests/test_domain_coverage_invariant.py::{test_active_domain_without_coverage_is_flagged, test_all_seeded_domains_have_coverage}`.

2. **T2 — Cross-sim E2E through `run_portfolio` for the two non-quantum domains** *(same cluster as T1; gap B2-G2)*
   - [x] Add `factory/validation/tests/test_cross_simulator_real.py::test_run_portfolio_cross_sim_present_for_classical_and_fieldline` driving `run_portfolio` with the real seeded catalog for `classical-orbit-rk↔symplectic` and `fieldline-biotsavart↔quadrature`; assert `result.cross_simulator_present is True` and `cross_sim_comparison.agreement is True`.
   - [x] (Optional) one real two-solve **disagreement** through `run_portfolio` (today disagreement is stub-only).

4. **T4 — `mixed` tolerance-kind: distinct relative+absolute legs** *(same cluster as T1; gap B2-G3)*
   - [x] Extend `EquivalencePair` (`factory/catalog/api.py:248`) with optional `tolerance_relative` / `tolerance_absolute`; migrate the `catalog_equivalence` sqlite schema idempotently.
   - [x] Fix `_split_tolerance` (`factory/validation/cross_runner.py:85`) to return both legs for `mixed` (ASME V&V 20 max-rule), falling back to the single scalar when the new fields are absent.
   - [x] Tests: `factory/validation/tests/test_cross_simulator_real.py::test_mixed_pair_uses_both_legs_via_runner`.

5. **T5 — Cross-domain crossover lineage tag** *(owner: strategy+artifacts cluster; gap C2-G5; spec 016 §open)*
   - [x] In `add_strategy(kind=CROSSOVER, ...)` (`factory/strategy/archive.py:450`), when parents span ≥2 domains, encode a cross-domain marker in `BehaviorDescriptor.cell_id` (string encoding — NO `Strategy`/`BehaviorDescriptor` schema change).
   - [x] Tests: `factory/strategy/tests/test_add_strategy_kind_invariants.py::test_cross_domain_crossover_tags_lineage`.

6. **T6 — Stamp G6 approval into the RunReport projection** *(owner: operator cluster; gap B4-G4)*
   - [x] In `get_live_approval_queue()` / the report-detail projection (`factory/operator/live.py:1367`), join the latest `approve` `FactoryControlEvent` so the projection surfaces `approved_by` / `approved_at` (the report artifact stays immutable with `g6_approved=False` at `factory/writer/api.py:395` — do NOT mutate the content-addressed artifact).
   - [x] Tests: `factory/operator/tests/test_release.py::test_projection_records_approver`.

7. **T7 — C5 retirement *enforcement* (suppress retired clusters at G0)** *(owner: state_machine+ledger cluster; SPEC §3.3, §7; follow-up to mistake-book Pattern 64)*
   - [x] **Verify the key-equality assumption first:** confirm `gap_hypothesis_fingerprint(gap)` (`factory/state_machine/gates.py:512`) == the `hypothesis_id` on `SaturatedCluster`. If not, add an explicit mapping.
   - [x] Persist the set of retired cluster ids when a `C5DecisionRecord` is written (source: `C5SaturatedClusterDecision.retired`) into a durable, queryable store (a `retired_clusters` table or reuse the ledger), additive — do not change `insert_entry`.
   - [x] Hook the G0 dedup pre-check in `StateMachine.run_cycle` (per `gates.py:419-431`) to PARK a hypothesis whose fingerprint is in the retired set, **unless** a `relitigate_if` trigger is satisfied (respect the existing `relitigate_triggers` machinery, `factory/ledger/api.py:948`).
   - [x] Update the in-code comments so retirement enforcement is described accurately (no overclaim, per Pattern 64).
   - [x] Tests: `factory/state_machine/tests/test_c5_retirement_enforcement.py::{test_retired_cluster_is_parked_at_g0, test_retired_cluster_revives_on_relitigate_trigger}`.

8. **T8 — Sync `docs/INDEX.md` status** *(owner: me/doc; trivial)*
   - [x] Update §2 spec/PRD status columns and §4 top-level TODO checkboxes to reflect Phase A/B/C completion (they currently show Phase-A items unchecked though A/B/C are done and green).

### Batch 2 — after Batch 1 (1 agent; depends on T1 signal + shares hub files with T7)

3. **T3 — `min_cross_sim_observables` expansion-criterion kind** *(owner: state_machine+ledger cluster; gap B5-G2; SPEC §11 Phase B)*
   - [x] Add a `min_cross_sim_observables` kind to `_STRUCTURED_KINDS` (`factory/state_machine/expansion_criteria.py:46`) + a coverage field on `ExpansionSignals` (`:80`) + its `_signal_for_kind` branch (`:222`).
   - [x] Assemble the signal in `C5Scheduler.tick` from T1's per-domain coverage accessor (new ledger/catalog read).
   - [x] Tests: `factory/state_machine/tests/test_expansion_criteria.py::test_cross_sim_coverage_criterion_reads_coverage_signal`.
   - [x] **Ordering:** run after T1 (needs its coverage signal) and after T7 (both edit `state_machine/api.py` + `ledger/api.py` — avoid the same-file collision).

## Validation Plan

- [x] Per-task targeted tests pass (paths listed above).
- [x] `ruff check .` clean.
- [x] `mypy --strict factory/` clean.
- [x] `lint-imports` → 3 contracts kept, 0 broken (esp. after T3/T7 touch the ledger — spec-012 "Evidence Ledger accessed only via typed API").
- [x] `python -m pytest factory/ -q` green (currently 1085 passed / 1 skipped — must not regress).
- [x] T4/T1 artifact/schema changes: hash-stability + back-compat of any touched schema (regenerate `docs/schemas/*` if an artifact field changes; assert existing fixtures still `verify_self()`).
- [x] Crucible adversarial pass on the combined diff before merge (reviewer-until-PASS).

## Risks and Mitigations

- **Risk:** T7's G0 suppression over-fires and silently kills hypotheses that should re-litigate.
  **Mitigation:** gate suppression behind the existing `relitigate_if` check; add the revive-on-trigger test; emit a loud `c5_retire_suppressed` event so it is auditable, never silent.
- **Risk:** T7 assumes `gap_hypothesis_fingerprint` == `hypothesis_id`; if false, suppression matches nothing (a repeat of the Pattern 64 wrong-axis bug).
  **Mitigation:** the first T7 checkbox verifies the key equality with a real-data example before building on it.
- **Risk:** T4 changes the `catalog_equivalence` sqlite schema and the `EquivalencePair` contract (spec 004).
  **Mitigation:** additive fields + idempotent migration (PRAGMA check before ALTER, mirroring `factory/catalog/api.py` `domain`-column migration); single scalar remains the default path; no active domain uses `mixed` today.
- **Risk:** T3 and T7 both edit `state_machine/api.py` + `ledger/api.py`; parallel edits would collide.
  **Mitigation:** T3 is sequenced into Batch 2 after T7; it codes against T7's landed surface.
- **Risk:** T1 hard-failing on missing coverage breaks domains where cross-sim legitimately doesn't exist (SPEC §8 says reweight, not fail).
  **Mitigation:** flag/warn + reweight (SPEC §8) rather than block; decide the policy explicitly in the first T1 checkbox.

## Completion Criteria

- [x] T1 enforced with a test proving an uncovered active domain is flagged, and all 3 seeded domains pass.
- [x] T2 proves cross-sim E2E through `run_portfolio` for classical-dynamics + plasma-fieldline.
- [x] T7 parks a retired cluster at G0 and revives it on a `relitigate_if` trigger (both tested); comments accurate.
- [x] T3/T4/T5/T6 land with targeted tests; latent edges closed.
- [x] `docs/INDEX.md` reflects A/B/C completion.
- [x] Full suite green; Crucible PASS on the combined diff.

## Open Questions

- **T1 policy:** flag-and-reweight vs hard-block when an active domain has no cross-validatable observable? (Leaning flag+reweight per SPEC §8.) — decision owner: maintainer.
- **T7 scope:** should retirement also propagate to the Strategy Archive (mark the lineage retired), or only gate G0 re-litigation? — affects whether T7 touches `factory/strategy/`.
- **T7 durability:** new `retired_clusters` table vs a flag on existing ledger rows — which fits the spec-012 typed-API contract more cleanly?
