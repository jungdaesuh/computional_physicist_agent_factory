/**
 * @file operatorToken.ts
 * @description Single source of truth for the operator bearer token the UI
 * presents on mutation requests (POST /api/control, /api/start, /api/approve,
 * /api/reject — guarded by `require_operator_token` server-side).
 *
 * The token is supplied by the operator at runtime (Settings) and held ONLY in
 * `sessionStorage`, scoped to the browser tab session. It is never hardcoded,
 * never baked into the bundle, and never written to disk or committed. Closing
 * the tab clears it. A tiny subscription lets views react to the token being
 * set or cleared without prop-drilling.
 */

/** sessionStorage key under which the operator token is held for the session. */
const STORAGE_KEY = 'factory.operatorToken';

type Listener = () => void;
const listeners = new Set<Listener>();

/** `sessionStorage` access can throw (private mode / disabled storage); treat as absent. */
function readStorage(): string | null {
  try {
    return window.sessionStorage.getItem(STORAGE_KEY);
  } catch {
    return null;
  }
}

/**
 * Return the operator token for this tab session, or null when none is set.
 * @returns The stored bearer token, or null.
 */
export function getOperatorToken(): string | null {
  const value = readStorage();
  return value && value.length > 0 ? value : null;
}

/** True when an operator token is present for this session. */
export function hasOperatorToken(): boolean {
  return getOperatorToken() !== null;
}

/**
 * Store (or, with an empty string, clear) the operator token for this session
 * and notify subscribers. Throws nothing: a storage failure is surfaced via the
 * boolean return so callers can warn the operator rather than crash.
 * @param token The bearer token to store; empty/blank clears it.
 * @returns True on success, false when sessionStorage is unavailable.
 */
export function setOperatorToken(token: string): boolean {
  const trimmed = token.trim();
  try {
    if (trimmed.length === 0) {
      window.sessionStorage.removeItem(STORAGE_KEY);
    } else {
      window.sessionStorage.setItem(STORAGE_KEY, trimmed);
    }
  } catch {
    return false;
  }
  listeners.forEach((listener) => listener());
  return true;
}

/** Clear the operator token for this session and notify subscribers. */
export function clearOperatorToken(): void {
  setOperatorToken('');
}

/**
 * Subscribe to token set/clear events for the lifetime of the returned
 * unsubscribe function. Used by Settings to reflect presence live.
 * @param listener Invoked after the stored token changes.
 * @returns An unsubscribe function.
 */
export function subscribeOperatorToken(listener: Listener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}
