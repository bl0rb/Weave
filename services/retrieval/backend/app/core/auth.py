"""Service-to-service authentication for this API.

Every route except `/health` sits behind `require_caller` (see
app/api/search.py, collections.py, memory.py) -- this service is only ever
called by other Weave services (Weave-API, Weave-Runtime, Weave-Tools),
never directly by an end user, so one static Bearer token per caller is
enough here (ADR-0002's "Bearer-Token (wie in PaddleDoc)" pattern for
machine callers -- see docs/adr/0002-auth-strategie.md), not a per-caller
PAT registry with its own storage/rotation/audit-logging concerns.

Weave-API's gateway is still the one enforcing end-user authn/authz
(ADR-0002: "Nicht bei: Einzelnen Services nicht replizieren") -- the
`allowed_teams` field on SearchRequest (app/schemas/search.py) is how that
gateway's per-user team membership is propagated down to this service's own
metadata filtering, not a second authentication layer.
"""

import hmac
import logging

from fastapi import Header, HTTPException, status

from app.core.config import settings

logger = logging.getLogger(__name__)

_BEARER_PREFIX = 'Bearer '


# One static token per calling service, each
# accepted only on the routes that caller needs. Caller -> setting.
_CALLER_TOKENS = {
    'api': 'retrieval_api_token',  # RETRIEVAL_API_TOKEN
    'runtime': 'runtime_retrieval_token',  # RUNTIME_RETRIEVAL_TOKEN
    'tools': 'tools_retrieval_token',  # TOOLS_RETRIEVAL_TOKEN
}


def require_caller(*callers: str):
    """FastAPI dependency enforcing `Authorization: Bearer <token>` where the
    token is that of one of `callers` (the matrix in
    contracts/technical-identities.md).

    Checked in this order:

    1. None of these callers' tokens configured (all empty) is refused with
       503, never treated as "auth disabled". An unconfigured token is
       never compared at all: `hmac.compare_digest('', '')` would succeed
       for a caller that also sends an empty bearer token, silently turning
       a deployment misconfiguration into an open endpoint -- 503 tells the
       operator "fix your deployment", never 200. One caller's missing
       token never locks out another caller.
    2. A missing or non-Bearer `Authorization` header -> 401.
    3. A Bearer token that matches none of them, compared with
       `hmac.compare_digest` against every configured one (constant-time,
       so response latency can't be used to brute-force a token byte by
       byte) -> 401.
    """
    names = tuple(_CALLER_TOKENS[caller] for caller in callers)

    def require(authorization: str | None = Header(default=None)) -> None:
        expected = [getattr(settings, name) for name in names]
        if not any(expected):
            logger.error('no service token of this route is configured; refusing the request')
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail='service token not configured',
            )

        if not authorization or not authorization.startswith(_BEARER_PREFIX):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='missing or malformed bearer token')

        provided = authorization[len(_BEARER_PREFIX):].encode()
        matched = False
        for value in expected:
            matched |= bool(provided and value) and hmac.compare_digest(provided, value.encode())
        if not matched:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='invalid service token')

    return require
