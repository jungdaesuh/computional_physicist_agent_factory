/**
 * @file client.ts
 * @description Single typed HTTP client for the operator API (SSOT/DRY for all
 * networking). Every view fetches through `apiGet`/`apiMutate` rather than
 * hand-rolling `fetch`, so URL construction, the request timeout, error
 * normalization, JSON parsing, and operator-token attachment live in exactly
 * one place.
 *
 * Contract:
 * - URLs are built as `${API_BASE}${path}` where API_BASE comes from
 *   `import.meta.env.VITE_API_BASE` (empty => same-origin, so the Vite dev proxy
 *   still works). No backend URL is hardcoded.
 * - Every request carries an AbortController timeout; a hung backend rejects
 *   with a typed timeout error instead of leaving a view stuck forever.
 * - Network failure, non-2xx, and malformed JSON all reject with a typed
 *   `ApiError`; success resolves to the parsed `T`.
 * - Mutations (`apiMutate`) attach `Authorization: Bearer <operator token>` from
 *   the session-scoped token store and JSON-encode the body. A mutation with no
 *   token set rejects locally (kind: 'auth') before hitting the network.
 */

import { getOperatorToken } from './operatorToken';

/** Default per-request timeout (ms). Long enough for cold live reads, short
 *  enough that a dead backend surfaces quickly instead of hanging a polling view. */
const DEFAULT_TIMEOUT_MS = 15_000;

/**
 * Origin of the operator backend, normalized to have no trailing slash so
 * `${API_BASE}${path}` (path begins with `/api/...`) is always well-formed.
 * Empty string => same-origin (dev proxy / reverse-proxy deployment).
 */
export const API_BASE: string = (import.meta.env.VITE_API_BASE ?? '').replace(/\/+$/, '');

/** Discriminates the failure modes a caller may want to treat differently. */
export type ApiErrorKind = 'network' | 'timeout' | 'http' | 'parse' | 'auth';

/**
 * The single error type every API failure rejects with. Carries a
 * human-presentable `message` (safe to render in an error panel) plus the
 * machine-readable `kind` and, for HTTP failures, the `status`.
 */
export class ApiError extends Error {
  readonly kind: ApiErrorKind;
  readonly status: number | null;

  constructor(kind: ApiErrorKind, message: string, status: number | null = null) {
    super(message);
    this.name = 'ApiError';
    this.kind = kind;
    this.status = status;
  }
}

/** Body accepted by a mutation: a JSON-serializable record. */
export type JsonBody = Record<string, unknown>;

/**
 * Attempt to extract a useful, sanitized message from a non-2xx response. The
 * operator API returns `{ "detail": "..." }` for handled errors; fall back to a
 * generic status line and never surface raw HTML/bodies.
 */
async function messageForHttpError(response: Response): Promise<string> {
  try {
    const text = await response.text();
    if (text) {
      const parsed: unknown = JSON.parse(text);
      if (
        typeof parsed === 'object' &&
        parsed !== null &&
        'detail' in parsed &&
        typeof (parsed as { detail: unknown }).detail === 'string'
      ) {
        return (parsed as { detail: string }).detail;
      }
    }
  } catch {
    // Non-JSON or unreadable error body: fall through to the generic message.
  }
  if (response.status === 401 || response.status === 503) {
    return 'Operator authorization failed. Set a valid operator token in Settings.';
  }
  return `Request failed (HTTP ${response.status}).`;
}

/**
 * Parse a 2xx response body as JSON, rejecting with a typed parse error when the
 * payload is malformed. This is the one place malformed JSON is handled.
 */
async function parseJson<T>(response: Response): Promise<T> {
  const text = await response.text();
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new ApiError('parse', 'The server returned a malformed response.', response.status);
  }
}

/**
 * Core request primitive shared by `apiGet` and `apiMutate`. Applies the
 * timeout, normalizes every failure to an `ApiError`, and parses the body.
 * @typeParam T Expected shape of the JSON response.
 * @param path Absolute API path beginning with `/` (e.g. `/api/telemetry`).
 * @param init Standard fetch init (method/headers/body/signal-less).
 * @param timeoutMs Per-request timeout override.
 * @returns The parsed response body typed as `T`.
 */
async function request<T>(
  path: string,
  init: RequestInit,
  timeoutMs: number = DEFAULT_TIMEOUT_MS,
): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);

  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, { ...init, signal: controller.signal });
  } catch {
    // fetch rejects on network failure and on abort; distinguish the timeout.
    if (controller.signal.aborted) {
      throw new ApiError('timeout', `The request timed out after ${timeoutMs / 1000}s.`);
    }
    throw new ApiError('network', 'Could not reach the operator backend.');
  } finally {
    clearTimeout(timer);
  }

  if (!response.ok) {
    const message = await messageForHttpError(response);
    const kind: ApiErrorKind =
      response.status === 401 || response.status === 503 ? 'auth' : 'http';
    throw new ApiError(kind, message, response.status);
  }

  return parseJson<T>(response);
}

/**
 * Typed GET against the operator API. Read routes are unauthenticated.
 * @typeParam T Expected shape of the JSON response.
 * @param path Absolute API path beginning with `/` (e.g. `/api/catalog`).
 * @param timeoutMs Optional per-request timeout override.
 */
export function apiGet<T>(path: string, timeoutMs?: number): Promise<T> {
  return request<T>(path, { method: 'GET' }, timeoutMs);
}

/**
 * Typed mutation (POST) against the operator API. Attaches the session operator
 * bearer token and JSON-encodes `body`. Rejects locally with `kind: 'auth'`
 * when no token has been supplied, so the UI can prompt for one before issuing
 * a request the server would reject with 401/503.
 * @typeParam T Expected shape of the JSON response.
 * @param path Absolute API path beginning with `/` (e.g. `/api/control`).
 * @param body JSON-serializable request body.
 * @param timeoutMs Optional per-request timeout override.
 */
export function apiMutate<T>(path: string, body: JsonBody, timeoutMs?: number): Promise<T> {
  const token = getOperatorToken();
  if (token === null) {
    return Promise.reject(
      new ApiError('auth', 'No operator token set. Add one in Settings to perform this action.'),
    );
  }
  return request<T>(
    path,
    {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify(body),
    },
    timeoutMs,
  );
}

/**
 * Normalize an unknown thrown value into a presentable message. Views catch
 * `unknown`; this keeps the "what do I show the operator" logic in one place and
 * preserves the curated `ApiError.message` when present.
 * @param err The caught value.
 * @returns A human-readable error string safe to render.
 */
export function toErrorMessage(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  if (err instanceof Error) return err.message;
  return 'An unexpected error occurred.';
}
