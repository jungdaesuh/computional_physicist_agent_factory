# Runbook: Container Deployment (single host)

> What this covers: Building the production container image, configuring the environment contract, running the operator service with persistent state, fronting it with a reverse proxy, and the day-2 operations (logs, state location, backup, upgrade) for a **single-container / single-host** deployment.
> When to use: Standing up the factory operator on a server (not a developer checkout); any time you build or ship the image.
> Scope boundary: This is the locked Phase-A topology — one container, one host, SQLite on a mounted volume, loopback bind + reverse proxy. It is deliberately **not** a multi-replica / HA setup: the state of record is SQLite, a single-writer store (see [State and persistence](#5-state-and-persistence)).

This runbook is load-bearing. If a step does not produce the documented signal, **stop** and resolve the discrepancy before continuing.

---

## 1. Prerequisites

- A container runtime: Docker Engine 24+ with Compose v2 (`docker compose version`) **or** Podman 5+ with `podman compose`.
- A clean checkout of the repository (the image builds the UI and installs the package from the committed `uv.lock` — no network re-resolution).
- Outbound HTTPS from the host to OpenRouter (`openrouter.ai`) and OpenAlex (`api.openalex.org`) for live operation. **No inbound ports other than the reverse proxy's are required.**
- Secrets to hand: an `OPENROUTER_API_KEY`, an operator bearer token you generate, and an OpenAlex contact email. See the env contract below.
- Disk: budget several GB for the image (it includes `sentence-transformers`/torch CPU wheels — a known weight, tracked separately) plus growth headroom under the state volume for per-cycle artifacts and the SQLite stores.

---

## 2. Build the image

The build is a two-stage `Dockerfile` at the repo root:

1. **`ui-build`** (Node 22 LTS): `npm ci` + `npm run build` compiles the React/Vite dashboard to static `ui/dist/`.
2. **`runtime`** (`python:3.12-slim`): installs `uv` (copied from a digest-pinned distroless image — no `curl | sh`), runs `uv sync --frozen` against the committed `uv.lock` (immutable resolution; the build fails rather than re-resolving if the lock is stale), copies `factory/` + `config/` + the built `ui/dist/`, creates a non-root `factory` user, and serves via the `factory serve` console script.

Both base images are **digest-pinned** (`@sha256:...`) so a rebuild is reproducible.

```bash
# From the repository root:
docker compose build
# or, without compose:
docker build -t computational-physicist-factory:local .
```

Expected signal: the build completes with both stages, and the final image runs as UID 10001 (non-root). Verify:

```bash
docker run --rm --entrypoint id computational-physicist-factory:local
# -> uid=10001(factory) gid=10001(factory) ...
```

> Split-origin UI: if the dashboard will be served from a different origin than the API, bake the API base in at build time with `--build-arg VITE_API_BASE=https://factory.example.com/api` (or the `args:` block in `docker-compose.yml`). Left unset, the UI calls the API same-origin under `/api`, which is correct for the reverse-proxy topology in §6.

---

## 3. Configure the environment (`.env`)

All runtime configuration — secrets, bind address, tuning — is supplied via environment variables. The complete, authoritative contract is `.env.example` (every variable the code reads, each marked REQUIRED or OPTIONAL with a one-line comment).

```bash
cp .env.example .env     # .env is gitignored and never baked into the image
# Edit .env and fill in the REQUIRED values.
```

**Minimum required for a live deployment:**

| Variable | Why |
|---|---|
| `OPENROUTER_API_KEY` | Authenticates every LLM council call. Live cycles fail without it. |
| `FACTORY_OPERATOR_TOKEN` | Bearer token for mutation routes. The control plane **fails closed (HTTP 503)** until set (see §7). |
| `OPENALEX_MAILTO` (or `OPENALEX_EMAIL`) | Contact email for OpenAlex's polite pool. Live literature discovery raises without it. |

Generate a strong operator token:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Everything else has a sane default baked into the image (host `0.0.0.0`, port `8765`, state at `/data/runs`, config at `/app/config`). Override only what your environment needs; consult `.env.example` for the full list including the OpenRouter/OpenAlex retry-and-timeout knobs and the per-cycle budget caps.

> Mock mode: set `FACTORY_MOCK=1` to run fully offline (no external calls, mutation routes need no token, all writes isolated to a mock workspace). Use it to smoke-test the container without spending budget — never for a real run.

---

## 4. Run the service

```bash
docker compose up -d
docker compose logs -f factory
```

Expected startup signal in the logs:

```
Starting operator HTTP server on 0.0.0.0:8765 (mock_mode=False)...
```

The container binds `FACTORY_HOST:FACTORY_PORT` (default `0.0.0.0:8765`) **inside** the container; Compose publishes it to host loopback only (`127.0.0.1:8765`). Quick liveness check from the host:

```bash
curl -s http://127.0.0.1:8765/api/provenance | head
```

To stop and drain (Compose sends SIGTERM, then SIGKILL after `stop_grace_period`):

```bash
docker compose stop      # graceful
docker compose down      # stop + remove container (named volume is preserved)
```

---

## 5. State and persistence

The operator's state of record is **SQLite on disk** under `FACTORY_RUNS_DIR` (the image default `/data/runs`):

- `runs/ledger.db` — the EvidenceLedger.
- `runs/catalog/registry.sqlite` — the simulator/adapter catalog.
- `runs/_graph_store/openalex.sqlite` — the literature graph.
- Per-cycle directories: cycle journals, council transcripts, control events, and telemetry JSONL.

`docker-compose.yml` mounts the named volume `factory-runs` at `/data`, so this state **survives container restarts and image upgrades**. If you run the image without that volume, all state is lost on restart — do not do this for a real deployment.

Inspect or back up the volume:

```bash
# Where Docker stores it:
docker volume inspect factory-runs

# Cold backup (stop first so SQLite is quiescent — single-writer store):
docker compose stop
docker run --rm -v factory-runs:/data -v "$PWD":/backup busybox \
  tar czf /backup/factory-runs-$(date +%Y%m%d).tar.gz -C /data .
docker compose start
```

> Single-writer caveat: SQLite backs exactly one writer. This topology is one container by design. Do **not** scale this service to multiple replicas against the same volume — concurrent writers will corrupt or lock the database. Horizontal scale requires externalizing to a server database, which is out of scope for Phase A.

---

## 6. Reverse proxy

The container is meant to sit **behind a reverse proxy** (nginx, Caddy, Traefik, or your cloud's ingress) that terminates TLS and is the public network boundary. Compose publishes the port to host loopback (`127.0.0.1:8765`) precisely so nothing but the proxy can reach it.

The proxy should:

- Terminate HTTPS and forward to `http://127.0.0.1:8765`.
- Serve the UI and the API from the **same origin** so the dashboard's same-origin `/api` calls work without CORS or a `VITE_API_BASE` rebuild. Route `/api/*` to the operator; serve the built `ui/dist/` assets for everything else (either from the operator or directly by the proxy from a shared mount).
- Forward `X-Forwarded-For` / `X-Forwarded-Proto`.

If the dashboard is served from a different origin, set `FACTORY_CORS_ORIGINS` to that origin in `.env` (it defaults to `http://localhost:3000`) and rebuild the UI with the matching `VITE_API_BASE`.

Minimal nginx sketch:

```nginx
server {
    listen 443 ssl;
    server_name factory.example.com;
    # ssl_certificate / ssl_certificate_key ...

    location /api/ {
        proxy_pass http://127.0.0.1:8765;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
    location / {
        root /srv/factory-ui/dist;   # the built UI assets
        try_files $uri /index.html;  # SPA fallback
    }
}
```

---

## 7. Authentication (operator token)

Mutation routes — `POST /api/control`, `/api/start`, `/api/approve`, `/api/reject` — require an `Authorization: Bearer <token>` header matching `FACTORY_OPERATOR_TOKEN`. The policy is fail-closed:

- Token set + correct → allowed (constant-time comparison; the token is never echoed).
- Token set + missing/wrong → **401**.
- Token **unset** and not in mock mode → **503** (the control plane refuses to mutate at all).
- Mock mode (`FACTORY_MOCK=1`) → mutations allowed without a token (writes are isolated to a mock workspace).

GET (read) routes are open at this milestone, which is why the service must stay behind the reverse proxy and not be exposed directly to the internet. Example authenticated call:

```bash
curl -X POST http://127.0.0.1:8765/api/start \
  -H "Authorization: Bearer ${FACTORY_OPERATOR_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"seed": "your-research-seed"}'
```

Rotate the token by updating `.env` and restarting the container (`docker compose up -d`). The token is read at startup.

---

## 8. Upgrade

```bash
git pull                      # get the new source + uv.lock
docker compose build          # rebuild (frozen install from the new lock)
docker compose up -d          # recreate the container; the factory-runs volume persists
```

Because base images are digest-pinned and dependencies come from `uv.lock`, a rebuild from the same commit is reproducible. To deliberately refresh a base image or `uv`, update the pinned digest in the `Dockerfile` (re-resolve the tag → digest) — never float back to a mutable tag.

---

## 9. Troubleshooting

| Symptom | Likely cause | Action |
|---|---|---|
| Mutations return `503 operator token not configured` | `FACTORY_OPERATOR_TOKEN` unset and not in mock mode | Set the token in `.env`, `docker compose up -d`. |
| Live cycle fails deep in a gate with an auth error | `OPENROUTER_API_KEY` or `OPENALEX_MAILTO` missing | Populate `.env`; restart. The server only **warns** about a missing OpenRouter key at boot. |
| State gone after restart | Ran without the `factory-runs` volume | Use `docker compose` (which mounts it) or add `-v factory-runs:/data`. |
| Container exits immediately citing a non-loopback bind | Running an older operator that rejects non-loopback hosts | The image binds `0.0.0.0` by design; this requires the env-driven `serve` (W4-D). Ensure the image is built from current source. |
| `database is locked` | A second writer touched the volume | Only ever run one container against the volume. |
| Config file not found at startup | `config/` not present at the working directory | The image ships `config/` at `/app/config` and runs with `WORKDIR=/app`; do not override the working directory. |
