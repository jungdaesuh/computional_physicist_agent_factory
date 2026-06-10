# AI Co-Computational Physicist Factory

An autonomous research loop that mines the literature for falsifiable hypotheses,
selects an open-source simulator from a curated catalog, runs a bounded
generator-verifier code experiment, validates the result with a deterministic
physics + statistics portfolio, and emits internally-published evidence — with a
human gate before any external release. A multi-LLM **council** is the judgment
gate for subjective decisions (worthiness, design, claim interpretation, peer
review); it never overrules a deterministic check. State lives in a small set of
immutable, content-hashed typed artifacts, so cycles are recoverable and
auditable. The factory is **not** a general physics AGI: it is bounded by its
`SimulatorCatalog`, and anything outside that catalog it refuses cleanly. See
[`docs/SPEC.md`](docs/SPEC.md) §0–§1 for the canonical definition.

## Status

Phase A + B are implemented and green on `prod-readiness-rebuild` — `ruff`,
`mypy --strict`, `import-linter`, and the full `pytest` suite all pass. The
remaining surface is two documented open-research carve-outs, intentionally left
as stubs, **not** bugs:

- **C1** — autonomous natural-language-from-documentation simulator onboarding
  (SPEC §5.4).
- **C2** — cross-domain generator-verifier code generalization (SPEC §13).

Growing the catalog toward ~30 manifests and the arXiv upload itself are
operational/human actions by design (SPEC §1 #6 / §4 G6), not code gaps. The
canonical, per-module status lives in [`docs/INDEX.md`](docs/INDEX.md).

## Quickstart

Prerequisites:

- [`uv`](https://docs.astral.sh/uv/) (the single source of truth for dependency
  resolution — do not mix `pip install` against the project venv).
- Python ≥ 3.12.

```bash
# 1. Install dependencies (creates .venv/ from the locked resolution).
uv sync

# 2. Configure the environment. .env is gitignored and never baked into the image.
cp .env.example .env          # then fill in REQUIRED values for live runs

# 3. Run one fully offline mock cycle (no API keys, no budget spent).
#    Walks G0 -> G6 and prints structured JSON events, ending in a durable
#    ledger entry.
uv run factory --mock-mode start --format json

# 4. Run the test suite.
uv run pytest -q
```

Mock mode (`--mock-mode`, or `FACTORY_MOCK=1`) needs no API keys, opens the
mutation routes without a token, and isolates all writes to a mock workspace —
use it to smoke-test without spending budget. Live cycles require the keys
documented in `.env.example` (`OPENROUTER_API_KEY`, `FACTORY_OPERATOR_TOKEN`,
`OPENALEX_MAILTO`).

### Serve the operator API + UI

The operator HTTP API (FastAPI) is API-only; the React/Vite dashboard is built
and served separately, typically same-origin behind a reverse proxy that routes
`/api/*` to the operator.

```bash
# API (defaults to 127.0.0.1:8765; honors $FACTORY_HOST / $FACTORY_PORT).
uv run factory serve --mock-mode

# UI dashboard (in ui/): build static assets, or run the Vite dev server.
cd ui && npm ci && npm run build      # emits ui/dist/
npm run dev                           # or: live dev server
```

See [`docs/runbooks/deployment.md`](docs/runbooks/deployment.md) for the
production container topology (Dockerfile, `docker compose`, reverse proxy, and
the same-origin `/api` contract).

## Where to go next

- [`docs/INDEX.md`](docs/INDEX.md) — canonical status, module map, dependency
  graph, and onboarding path (productive in ~40 minutes).
- [`docs/SPEC.md`](docs/SPEC.md) — the reference-free architectural
  specification (principles, gates G0–G6, councils C1–C5, failure modes, phased
  rollout). Per-component specs live in [`docs/specs/`](docs/specs/).
- [`docs/runbooks/`](docs/runbooks/) — operational guides, notably
  [`first-cycle.md`](docs/runbooks/first-cycle.md) (the PRD-003 first-autonomous-cycle
  acceptance run), [`operator-cli.md`](docs/runbooks/operator-cli.md) (full CLI
  surface), and [`deployment.md`](docs/runbooks/deployment.md).
