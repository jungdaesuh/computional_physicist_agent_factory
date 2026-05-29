# factory.validation — G4 Validation Portfolio (spec 009)

The deterministic G4 firewall between code-gen optimism and the Evidence Ledger.
It runs **nine orthogonal checks** over a candidate's `RunArtifacts` (spec 006) and
emits one immutable, **fail-closed** `ValidationResult`. No LLM is ever called here
(enforced by the import-linter `Validation portfolio is LLM-free` contract).

The nine checks (cheap → expensive; none short-circuits the others) and the real
`RunArtifacts` field each consumes:

| # | check | consumes |
| - | --- | --- |
| C0 | held-out-leak pre-flight | `candidate_context_paths` (abort if a symmetry fixture path leaked) |
| 1 | conservation | `diagnostics.conservation_diagnostics` + per-`<inv>_reference` |
| 2 | convergence | `residuals.solver_residual_norm` + `solver_iterations_used/_cap` |
| 3 | refinement / Richardson | `diagnostics.refinement_grid_values` (coarse→fine series) |
| 4 | CFL | `diagnostics.dt/dx_min/v_max` (time-dependent codes; equilibrium codes skip) |
| 5 | symmetry held-out | `diagnostics.symmetry_holdout_observable` vs held-out fixtures |
| 6 | limiting case | `diagnostics.limiting_case_observable` vs the analytic λ→0 answer |
| 7 | statistical | `seed_values` ensemble; metric == `HypothesisSpec.pre_registered_metric` |
| 8 | cross-simulator | re-runs the shared observable on the catalog sibling |
| 9 | provenance | the 7 provenance hashes/ids/versions (SSOT for the ledger block) |

**Fail-closed verdict:** PASS requires ALL nine `check_id`s present AND every
non-skipped check passing. A missing/failed/inapplicable-without-justification
check yields FAIL — the aggregate never silently absorbs an incomplete portfolio.

## Mock-mode example

```python
from factory.artifacts import CycleId
from factory.validation import ValidationPortfolio
from factory.validation.candidate import candidate_from_artifacts
from factory.validation.mock import AgreeingCrossSimulatorRunner
# ... build hypothesis, experiment, and candidate from a RunArtifacts fixture ...
runner = AgreeingCrossSimulatorRunner(primary_value=candidate.pre_registered_metric_value)
portfolio = ValidationPortfolio.mock_factory(cross_runner=runner)
result = portfolio.run(hypothesis, experiment, candidate, CycleId("cycle-1"))
assert result.verdict.value == "pass"
```

CLI: `python -m factory.validation {run,check,show,list-fixtures,verify-holdout-isolation,emit-schemas}`.
`verify-holdout-isolation` is the CI gate that keeps the symmetry fixtures invisible
to code-gen (the anti-invariant-hacking defense, SPEC.md §10.3).

The functional entry point the state machine (W4) wires G4 to call is
`factory.validation.run_portfolio(...)`; `gate_outcome_for(result)` is the SSOT for
the §5.11 pass/fail/inconclusive mapping.
