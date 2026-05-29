# AI Co-Computational Physicist Factory — Repository Flow Analysis

This document details the architecture, component mappings, and execution flow of the AI Co-Computational Physicist Factory.

---

## 1. System Flow Diagram

The diagram below outlines the sequential gates (G0 to G6) and operations of the factory control loop:

![AI Co-Computational Physicist Factory Flow](factory_flow_diagram.png)

---

## 2. Core Gate Sequencer & File Mapping

The research factory operates as a state machine that drives a candidate research hypothesis through nine sequential gates. Below is the mapping of each execution gate to its respective modules in the codebase:

### Phase 0: Literature Discovery & Gap Mining
- **Gate / Process**: **G0 — Literature Discovery**
- **Action**: Crawls and traverses publication graphs using OpenAlex citation networks, filters and ranks papers, and parses research gaps into structural holes or methodological transfers.
- **Outputs**: `GapCandidate` (Immutable Artifact)
- **Key Modules**:
  - [factory/literature/](file:///Users/suhjungdae/code/2026_google/factory/literature) — Handles graph traversal, citation queries, and paper ranking.
  - [factory/state_machine/literature.py](file:///Users/suhjungdae/code/2026_google/factory/state_machine/literature.py) — Bridges G0 execution in the state machine.

### Phase 1: Feasibility & Worthiness Filtering
- **Gate / Process**: **G1 — Falsifiability Filter & G1.5 — Simulability Filter**
- **Action**: Verifies that the candidate gap can be represented as a falsifiable, measurable hypothesis. Checks if there is a matching open-source simulator in the catalog to model the target observables.
- **Outputs**: `HypothesisSpec` & `ExperimentSpec` (Immutable Artifacts)
- **Key Modules**:
  - [factory/catalog/](file:///Users/suhjungdae/code/2026_google/factory/catalog) — Curated database of verified, open-source physics simulators, container recipes, and dependency graphs.
  - [factory/selector/](file:///Users/suhjungdae/code/2026_google/factory/selector) — Matches hypothesis observables to simulator capabilities, estimates cost, and scores candidate simulators.

- **Gate / Process**: **G2 — Worthiness Deliberation Council**
- **Action**: Executes a multi-model (≥4 frontier LLMs) peer-review council with diverse personas (Visionary, Pessimist, Pragmatist) to rank/approve candidate hypotheses. Runs anonymized cross-critiques and checks synthesis for omitted dissent.
- **Outputs**: `CouncilVerdict` (with preserved dissents)
- **Key Modules**:
  - [factory/council/](file:///Users/suhjungdae/code/2026_google/factory/council) — Implements Karpathy's 3-stage council protocol (opinions, anonymous critiques, synthesis), chairman policies, and NLI semantic-entailment checks.

### Phase 2: Tractability & Sandbox Execution
- **Gate / Process**: **G2.5 — Tractability Filter**
- **Action**: Runs a single-iteration execution dry-run of the proposed solver mutation on a toy configuration to prevent halting-problem traps.
- **Key Modules**:
  - [factory/operator/live.py](file:///Users/suhjungdae/code/2026_google/factory/operator/live.py) — Enforces G2.5 checks and interacts with physical runtime boundaries.

- **Gate / Process**: **G3 — Cheap-Probe / Surrogate Gate**
- **Action**: Evaluates candidate mutations on cheap ML surrogates first. Implements an Out-Of-Distribution (OOD) distance detector to force full simulation on highly novel regimes.
- **Key Modules**:
  - [factory/surrogate/](file:///Users/suhjungdae/code/2026_google/factory/surrogate) — Pre-screens mutations, computes kNN distance bounds, and scores viability.

- **Gate / Process**: **Generator-Verifier Mutation Loop**
- **Action**: Executes the main ReAct code-mutation loop, proposing edits to the solver blueprint (targeting abstract interfaces like Discretizer, UpdateStep, RestartController), running them in a sandboxed runtime, and correcting tracebacks.
- **Key Modules**:
  - [factory/genver/](file:///Users/suhjungdae/code/2026_google/factory/genver) — Bounded ReAct loops, AST verifiers, and compactors.
  - [factory/adapter/](file:///Users/suhjungdae/code/2026_google/factory/adapter) — Decouples code-gen from simulator-specific configurations by translating abstract solver operations.

### Phase 3: Physics Validation & Claim Publishing
- **Gate / Process**: **G4 — Physics Validation Portfolio**
- **Action**: Runs deterministic checks on the simulation results: magnetic conservation ($\nabla \cdot \mathbf{B} = 0$, energy residuals), mesh refinement convergence (via Richardson Extrapolation), symmetry holds, and cross-simulator validations.
- **Key Modules**:
  - [factory/validation/](file:///Users/suhjungdae/code/2026_google/factory/validation) — Core physics solvers, residuals estimators, and statistical validation suite.

- **Gate / Process**: **G5 — Claim Interpretation & G6 — Human Gate**
- **Action**: C3/C4 councils compile the strongest defensible claim, drafting a LaTeX paper (`RunReport`) using RAG over the local paper store. External publication requires an explicit operator sign-off at G6.
- **Key Modules**:
  - [factory/writer/](file:///Users/suhjungdae/code/2026_google/factory/writer) — Compiles papers and matches BibTeX references.
  - [factory/operator/live.py](file:///Users/suhjungdae/code/2026_google/factory/operator/live.py) — Handles G6 human-in-the-loop approvals.

---

## 3. Supporting Infrastructure Modules

Beyond the main gate flow, three system-wide modules handle resources, telemetry, and the user interface:

### 1. Budget Tracker & Ledger
- **Location**: [factory/budget/](file:///Users/suhjungdae/code/2026_google/factory/budget) & [factory/ledger/](file:///Users/suhjungdae/code/2026_google/factory/ledger)
- **Role**: Tracks API tokens, USD costs, iterations, and wall-clock times. Installs a global halt cap sentinel (`runs/_control/HALT_AGGREGATE_CAP`) that shuts down concurrent cycles if breached. Writes all outcomes to the SQLite database `runs/ledger.db`.

### 2. Event Telemetry & Logging
- **Location**: [factory/telemetry/](file:///Users/suhjungdae/code/2026_google/factory/telemetry)
- **Role**: Thread-safe event emitter logging structured lifecycle JSONL lines to `runs/<cycle_id>/cycle.jsonl` with advisory lock management. Provides query utilities to extract sycophancy risk and OOD frequencies.

### 3. Operator Interface (FastAPI & React Dashboards)
- **Location**: [factory/operator/](file:///Users/suhjungdae/code/2026_google/factory/operator) & [ui/](file:///Users/suhjungdae/code/2026_google/ui)
- **Role**: The Operator CLI exposes `start` and `serve` commands (FastAPI endpoint provider). The React GUI consumes these endpoints to display the research dashboard:
  - **Mission Control**: Shows active pipeline gate statuses, cycle run-times, and cost sparklines.
  - **Deliberation View**: Visualizes the three stages of council peer-review and highlights preserved dissents (marked with violet left borders).
  - **Manuscript Reader**: Allows the operator to review generated LaTeX and execute G6 approvals.
