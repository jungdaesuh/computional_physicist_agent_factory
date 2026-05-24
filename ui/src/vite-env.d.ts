/// <reference types="vite/client" />

/**
 * Typed contract for the build-time environment variables this app consumes.
 *
 * `VITE_API_BASE` is the origin of the operator backend that serves `/api/...`.
 * - In dev it is left empty (`''`) so requests stay relative and the Vite dev
 *   proxy (`vite.config.ts`) forwards `/api` to the local operator.
 * - In production it is the backend origin (e.g. `https://factory.internal`),
 *   or empty when the static bundle is served behind a reverse proxy that
 *   already forwards `/api` to the operator on the same origin.
 *
 * It is intentionally optional: a missing value resolves to same-origin, which
 * is the safe default for the reverse-proxy deployment. No backend URL is ever
 * hardcoded in source — the origin is configured here at build time.
 */
interface ImportMetaEnv {
  readonly VITE_API_BASE?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
