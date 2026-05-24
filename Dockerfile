# syntax=docker/dockerfile:1
#
# Production image for the Autonomous Co-Computational Physicist Factory.
#
# Multi-stage build:
#   1. ui-build  — Node LTS compiles the React/Vite dashboard to static assets.
#   2. runtime   — python:3.12-slim installs the package from the COMMITTED
#                  lockfile (immutable resolution) and serves the FastAPI
#                  operator, which also vends the built UI's static assets.
#
# Base images are digest-pinned (@sha256:...) so a rebuild resolves the exact
# same bits — per the project's immutable-dependency-resolution rule. Refresh a
# digest deliberately by re-resolving the tag, never by floating to the tag.
#
# Target deploy: single container / single host. SQLite state lives under
# FACTORY_RUNS_DIR (mount a volume there). Bind to the container interface and
# front with a reverse proxy / TLS terminator — see docs/runbooks/deployment.md.

# --------------------------------------------------------------------------
# Stage 1 — build the UI (static dist/)
# --------------------------------------------------------------------------
# node:22-bookworm-slim (Node 22 LTS "Jod"). Digest resolved from Docker Hub
# registry manifest list on 2026-05-24.
FROM node:22-bookworm-slim@sha256:7af03b14a13c8cdd38e45058fd957bf00a72bbe17feac43b1c15a689c029c732 AS ui-build

WORKDIR /ui

# Install deps from the committed package-lock.json first (better layer caching:
# this layer is reused unless the lockfile or manifest changes). `npm ci` is the
# immutable, lockfile-faithful install — it refuses to mutate package-lock.json.
COPY ui/package.json ui/package-lock.json ./
RUN npm ci

# Build the static bundle (`tsc && vite build`). The optional VITE_API_BASE is a
# build-time substitution; unset, the UI calls the API same-origin under /api,
# which is correct when served behind the reverse proxy alongside the operator.
COPY ui/ ./
ARG VITE_API_BASE
RUN npm run build

# --------------------------------------------------------------------------
# Stage 2 — runtime
# --------------------------------------------------------------------------
# python:3.12-slim. Digest resolved from Docker Hub registry manifest list on
# 2026-05-24 (currently the latest 3.12.x patch). Pinned by digest, so the patch
# label is irrelevant to reproducibility.
FROM python:3.12-slim@sha256:090ba77e2958f6af52a5341f788b50b032dd4ca28377d2893dcf1ecbdfdfe203 AS runtime

# - PYTHONUNBUFFERED: flush logs immediately so container stdout is live.
# - PYTHONDONTWRITEBYTECODE: no stray .pyc in a read-only-ish image layer.
# - UV_*: install into the system environment (no extra venv layer), never let
#   uv silently re-resolve, and read the project lock from /app.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/usr/local \
    UV_FROZEN=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

# uv is pinned by copying the binary from Astral's digest-pinned distroless
# image — no curl|sh of an unpinned installer at build time. Tag 0.11.16 matches
# the version that produced the committed uv.lock; digest resolved from GHCR on
# 2026-05-24. The binaries live at /uv and /uvx in this image.
COPY --from=ghcr.io/astral-sh/uv:0.11.16@sha256:440fd6477af86a2f1b38080c539f1672cd22acb1b1a47e321dba5158ab08864d /uv /uvx /usr/local/bin/

WORKDIR /app

# Resolve and install dependencies from the COMMITTED uv.lock BEFORE copying the
# source, so this expensive layer is cached across source-only changes. The lock
# is authoritative: --frozen makes uv error rather than re-resolve if the lock is
# stale. --no-install-project installs only third-party deps here; the project
# package itself is installed after its source is copied (next layer).
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev

# Copy the application source and the runtime config tree. config/ is NOT shipped
# inside the wheel (packages=["factory"]); the loaders read it CWD-relative, so it
# must live at /app/config and the process must run with WORKDIR=/app.
COPY factory/ ./factory/
COPY config/ ./config/

# Install the project package itself against the now-present source, still frozen.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

# Built UI assets from stage 1. Served as static files by the operator (or by the
# reverse proxy if it points at this path via a shared mount).
COPY --from=ui-build /ui/dist ./ui/dist

# --- Runtime defaults (override via --env-file / -e; see .env.sample) ---------
# FACTORY_HOST/FACTORY_PORT drive the bind address (W4-D env-driven serve). The
# container must bind a non-loopback interface to be reachable, so the default
# host is 0.0.0.0 here (the reverse proxy is the real network boundary). State
# defaults to /data/runs, a path intended to be a mounted, persistent volume.
ENV FACTORY_HOST=0.0.0.0 \
    FACTORY_PORT=8765 \
    FACTORY_RUNS_DIR=/data/runs \
    FACTORY_CONFIG_DIR=/app/config

EXPOSE 8765

# --- Non-root runtime user ----------------------------------------------------
# Create an unprivileged user and own the state dir so the process can write the
# SQLite ledger/catalog without running as root.
RUN groupadd --system --gid 10001 factory \
    && useradd --system --uid 10001 --gid factory --no-create-home --home-dir /app factory \
    && mkdir -p /data/runs \
    && chown -R factory:factory /app /data

USER factory

VOLUME ["/data"]

# Bind host/port from the environment so a single image works across deploys.
# `factory` is the console script (factory.operator.cli:main); `serve` launches
# uvicorn. Shell form is used deliberately so ${FACTORY_HOST}/${FACTORY_PORT}
# expand at container start.
CMD factory serve --host "${FACTORY_HOST}" --port "${FACTORY_PORT}"
