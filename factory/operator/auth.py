"""Bearer-token trust boundary for the operator control plane.

This module owns the operator API's authentication policy — the single decision
of who may invoke a *mutation* route. It is an integrity boundary: failures are
loud (HTTP 401/503), the expected token is never echoed to the client, and the
comparison is constant-time (``secrets.compare_digest``) so a rejected token
leaks no timing signal.

Policy (Wave 1, shared-bearer-token milestone):

* **Mutation routes** (``POST /api/control``, ``/api/start``, ``/api/approve``,
  ``/api/reject``) require ``Authorization: Bearer <token>`` matching the env
  secret ``FACTORY_OPERATOR_TOKEN``.
* **Fail-closed:** if ``FACTORY_OPERATOR_TOKEN`` is unset AND the server is not
  in mock mode, mutations return ``503`` (auth not configured) — never an open
  door.
* **Mock mode** (``FACTORY_MOCK=1``) allows mutations without a token for
  dev/test ergonomics. This is only safe because mutations in mock mode are
  side-effect-isolated to a mock workspace (see ``live.mutation_runs_dir``); a
  mock deployment can never write the real ``runs/`` state.
* **Read (GET) routes stay open** for this milestone (local dashboards). Revisit
  before any internet-facing deployment; the loopback bind (``cli._run_serve``)
  is the current network boundary for reads.
"""

from __future__ import annotations

import os
import secrets

from fastapi import Header, HTTPException, status

_OPERATOR_TOKEN_ENV = "FACTORY_OPERATOR_TOKEN"  # noqa: S105 — env var NAME, not a secret


def is_mock_mode() -> bool:
    """Return True when the operator is forced into offline mock mode.

    Single source of truth for the ``FACTORY_MOCK`` flag across the operator
    module (HTTP routing, auth policy, and mutation workspace isolation all read
    it through here).
    """
    return os.environ.get("FACTORY_MOCK") == "1"


def require_operator_token(authorization: str | None = Header(default=None)) -> None:
    """FastAPI dependency guarding every mutation route.

    Allows the request when the bearer token matches ``FACTORY_OPERATOR_TOKEN``
    (constant-time), or unconditionally in mock mode. Raises ``401`` for a
    missing/malformed/incorrect token and ``503`` when the server has no token
    configured outside mock mode. The expected token is never disclosed.
    """
    if is_mock_mode():
        return

    expected = os.environ.get(_OPERATOR_TOKEN_ENV)
    if not expected:
        # Fail closed: an unconfigured control plane must refuse mutations
        # rather than silently accept them.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="operator token not configured",
        )

    presented = _extract_bearer(authorization)
    if presented is None or not secrets.compare_digest(presented, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid or missing operator credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _extract_bearer(authorization: str | None) -> str | None:
    """Return the token from an ``Authorization: Bearer <token>`` header.

    Returns None for any header that is absent, not the Bearer scheme, or carries
    an empty token — every such case is an authentication failure for the caller.
    """
    if authorization is None:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or token.strip() == "":
        return None
    return token.strip()
