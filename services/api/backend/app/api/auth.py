"""OIDC login/callback + session logout for this gateway's own browser-
session auth path (ADR-0002). Personal-API-Tokens (app/core/auth.py,
app/cli.py) remain the only auth path for machine callers; this router adds
a SECOND path for a human sitting in a browser, backed by a server-side
Session row (app/models/models.py) instead of a bearer token -- see
app/core/auth.py's `get_current_user` for how a request authenticates with
EITHER credential from here on.

One statically-configured OIDC provider via env vars (`OIDC_ISSUER`/
`OIDC_CLIENT_ID`/..., app/core/config.py), unlike Weave-Ingest's own
admin-managed, DB-backed multi-provider table (that service's
app/models/models.py `AuthProvider`) -- this gateway has exactly one
identity provider to talk to per deployment, not a tenant-configurable
list, so there is no admin CRUD surface here, just config. Otherwise
follows that service's approach and libraries (authlib for the
state/PKCE/nonce authorize dance, joserfc for ID-token verification against
the provider's JWKS) rather than inventing something new -- see
app/services/oidc.py for the discovery/token-exchange/validation helpers
this router calls.

This gateway has TWO browser login methods, and an operator picks one:
the statically-configured OIDC provider described above, or -- the
recommended one -- federating to Weave-Ingest, which already administers
local users, teams and a whole table of OIDC connections (see the
"federated login via Weave-Ingest" section further down).

With NEITHER configured the whole router 404s
(`require_browser_login_enabled`, applied at the router level): an
unconfigured deployment must look exactly like this router was never
mounted, not like a feature that exists but always fails, and
Personal-API-Tokens remain the only way in (README's OIDC-setup section).
The routes of each individual method additionally gate on THEIR own
method being configured, so enabling one never exposes the other's; the
shared tail (`/session/exchange`, `/logout`) serves whichever is on.

Security properties, all deliberately NOT abbreviated relative to
Weave-Ingest's own template:

- `state` + PKCE `code_verifier` + `nonce` are generated in `oidc_login`,
  bundled into one JSON payload, HMAC-signed (app/core/security.py's
  `sign_value`) and stored in a short-lived, httpOnly, SameSite=Lax cookie
  -- never in server-side storage, so there is nothing to clean up if a
  login is abandoned before reaching the callback. `oidc_callback` verifies
  the signature, then the `state` value itself, before doing anything else;
  the cookie is deleted (`delete_cookie`) on every path out of the callback
  that got far enough to read it, success or failure, making both `state`
  and `nonce` effectively single-use -- a replayed callback request finds
  no cookie and fails at the very first check.
- The ID token's signature (against the provider's own JWKS), issuer,
  audience, and expiry are all verified by `validate_id_token`
  (app/services/oidc.py) -- never skipped, never optional.
- The post-login redirect target is the fixed constant
  `_POST_LOGIN_REDIRECT` below UNLESS the login carries a `return_to` that
  matches `OIDC_POST_LOGIN_ALLOWED_URLS` (app/core/config.py) -- see
  `_resolve_return_to`/`_return_to_matches_base` below for exactly how that
  allowlist check works, and the "cross-origin handoff" section further
  down for what happens instead of a plain redirect when it matches. Any
  `return_to` that does NOT match is silently ignored, never surfaced as an
  error -- there is no response shape here that would tell a caller whether
  their candidate URL was well-formed but merely disallowed, which is
  exactly the information an open-redirect probe would want.
- The session cookie is httpOnly + SameSite=Lax always, and Secure whenever
  the request itself is HTTPS (`_is_https_request` below) -- which in any
  real deployment behind TLS means always, and only ever false for local
  plain-HTTP development. Behind an https WEAVE_API_PUBLIC_BASE_URL every
  cookie here also carries a `__Host-`/`__Secure-` name prefix.
- Neither the client secret nor any token (access/id/session) is ever
  logged -- see app/services/oidc.py's own `exchange_code_for_tokens`
  docstring for the one place the client secret passes through. The
  cross-origin handoff's own one-time `code` (see below) gets the same
  treatment: never passed to `logger`, never included in any exception
  message this router raises.

Cross-origin post-login handoff (`return_to`, GET /v1/auth/oidc/login +
GET /v1/auth/oidc/callback, POST /v1/auth/session/exchange):

The session cookie `_create_session` sets is scoped to THIS gateway's own
origin -- exactly what a caller on the SAME origin needs and nothing else.
A chat UI served from a DIFFERENT origin can't read that cookie at all, so
it has no way to end up authenticated against this gateway just by having
its user's browser bounce through the OIDC dance above. `return_to` closes
that gap without ever putting a bearer credential in front of that UI's own
browser-side JavaScript:

1. The UI sends its user to `GET /v1/auth/oidc/login?return_to=<its own
   URL>`. `_resolve_return_to` checks that URL against
   `OIDC_POST_LOGIN_ALLOWED_URLS` (app/core/config.py) -- scheme/host/port
   compared EXACTLY, path as a boundary-respecting prefix only afterwards,
   dot-segments rejected outright (`_return_to_matches_base`, mirroring
   Weave-Runtime's own `_base_url_matches`/N8N_ALLOWED_BASE_URLS -- see that
   function's docstring for why a raw `str.startswith()` here would be an
   open-redirect bypass). A match is folded into the SAME signed, httpOnly
   OIDC state cookie payload as `state`/`nonce`/`code_verifier` -- there
   is no separate cookie or server-side row for it, so it's exactly as
   tamper-proof and exactly as single-use as those three already are. A
   non-match (or no `return_to` at all) is silently dropped; nothing
   downstream ever sees a difference between "no return_to was given" and
   "one was given but didn't match".
2. On a successful callback, `oidc_callback` mints a `SessionExchangeCode`
   (app/models/models.py) -- a single-use, 60-second-lived, sha256-at-rest
   code -- and redirects to `<return_to>?code=<code>` INSTEAD of
   `_POST_LOGIN_REDIRECT`. That code is the ONLY credential such a login
   produces: no gateway session cookie is set on this response. The UI
   can't read this origin's cookie jar anyway, and the UI's own logout
   only ever revokes the session it exchanged the code for -- a second,
   7-day session left behind on the gateway origin would survive that
   logout on a shared machine. A same-origin login that never sends
   `return_to` gets the cookie exactly as before. The callback also
   re-checks the stashed `return_to` against the same rules `/login` used
   (`_state_return_to`) before minting the code, so a forged state cookie
   (a leaked SECRET_KEY) still can't send a code anywhere the allowlist
   doesn't cover.
3. The UI's OWN backend calls `POST /v1/auth/session/exchange {code}`
   SERVER-SIDE (never from browser JS) to trade that code for a real
   `{session_token, expires_at}` -- see that endpoint's own docstring for
   the atomic, race-free redemption and the deliberately generic failure
   response (unknown/expired/already-used codes are indistinguishable).
   The UI then sets `session_token` in its OWN httpOnly cookie, exactly as
   it would have handled a Personal-API-Token.
"""

import hmac
import json
import logging
import random
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from authlib.common.security import generate_token
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.auth import SESSION_LIFETIME, public_base_url_is_https, session_cookie_name
from app.core.config import settings
from app.core.db import get_db
from app.core.ratelimit import enforce_exchange_rate_limit, enforce_login_rate_limit, trusted_login_proxy
from app.core.security import (
    generate_exchange_code,
    generate_session_token,
    hash_exchange_code,
    hash_session_token,
    sign_value,
    unsign_value,
)
from app.models.models import Session as SessionModel
from app.models.models import SessionExchangeCode, User
from app.schemas.auth import SessionExchangeRequest, SessionExchangeResponse
from app.services.ingest_identity import (
    INGEST_SUBJECT_PREFIX,
    IngestIdentity,
    IngestIdentityError,
    exchange_handoff_code,
)
from app.services.oidc import (
    OIDCError,
    exchange_code_for_tokens,
    fetch_jwks,
    get_discovery_document,
    validate_id_token,
)

logger = logging.getLogger(__name__)

_OIDC_STATE_TTL = timedelta(minutes=10)
# Scoped to the OIDC endpoints only -- this cookie has no business being
# sent on every other request the way the session cookie (path='/') is.
_OIDC_STATE_COOKIE_PATH = '/v1/auth/oidc'

# Fixed lifetime, not a sliding window -- see app/models/models.py's
# Session docstring for why that's enough here. 12 hours
# (app/core/auth.py's SESSION_LIFETIME).
_SESSION_LIFETIME = SESSION_LIFETIME

# The fallback post-login redirect target: used whenever the login carries
# no `return_to` at all, or one that doesn't match
# `OIDC_POST_LOGIN_ALLOWED_URLS` (see `_resolve_return_to` below) -- i.e.
# this gateway's original, and still default, behaviour before that setting
# existed. Never itself derived from caller input.
_POST_LOGIN_REDIRECT = '/'

# Lifetime of a cross-origin handoff code (`SessionExchangeCode`,
# app/models/models.py) -- long enough for the UI's own backend to receive
# the callback redirect and immediately call POST /v1/auth/session/exchange
# server-side (a same-process round trip, not a human-paced one), short
# enough that a code sitting unredeemed in a browser's address bar/history/
# a proxy access log stops being worth anything within the time it'd take
# to notice and copy it.
_EXCHANGE_CODE_TTL = timedelta(seconds=60)

# Expired `Session`/`SessionExchangeCode` rows are otherwise only removed
# lazily (a presented expired session cookie, logout, user deletion). Same
# probabilistic pruning as app/core/ratelimit.py's DatabaseRateLimiter: a
# small share of logins/exchanges deletes them, no background worker.
_AUTH_PRUNE_PROBABILITY = 0.01


def _maybe_prune_expired_auth_rows(db: Session, now: datetime) -> None:
    """With `_AUTH_PRUNE_PROBABILITY`, delete expired sessions (same test
    as `get_current_user`'s lazy delete) and exchange codes expired for at
    least one more TTL -- used codes included, since every code expires
    `_EXCHANGE_CODE_TTL` after minting. The extra TTL keeps a concurrent
    exchange that just claimed a code from losing the row before it reads
    it back. The caller commits."""
    if random.random() >= _AUTH_PRUNE_PROBABILITY:
        return
    db.execute(
        delete(SessionExchangeCode)
        .where(SessionExchangeCode.expires_at < now - _EXCHANGE_CODE_TTL)
        .execution_options(synchronize_session=False)
    )
    db.execute(
        delete(SessionModel)
        .where(or_(SessionModel.expires_at <= now, SessionModel.created_at <= now - SESSION_LIFETIME))
        .execution_options(synchronize_session=False)
    )


def oidc_enabled() -> bool:
    """OIDC is considered configured exactly when both an issuer and a
    client id are set (app/core/config.py's own docstring on these two
    settings) -- `OIDC_CLIENT_SECRET`/`OIDC_REDIRECT_URL` are validated
    lazily, by the provider itself rejecting a malformed authorize/token
    request, rather than gating this flag.

    Never alongside the Weave-Ingest handoff (ADR 0006: one or the other):
    direct OIDC would take team values from IdP claims unchecked, and
    Weave-Ingest grants spaces to its own teams by team id (ADR 0008)
    -- an IdP group carrying an Ingest team id would otherwise
    read that team's spaces without any Ingest membership or deactivation
    check."""
    return bool(settings.oidc_issuer and settings.oidc_client_id) and not ingest_login_enabled()


def ingest_login_enabled() -> bool:
    """Federated login is configured exactly when both a browser-reachable
    Weave-Ingest login URL and a server-to-server API URL are set (see
    app/core/config.py) -- same all-or-nothing rule as `oidc_enabled()`."""
    return bool(settings.ingest_login_url and settings.ingest_api_url)


def require_oidc_enabled() -> None:
    """Per-route dependency on the `/oidc/*` endpoints: they 404 exactly as
    if they were never registered unless `oidc_enabled()`. Deliberately
    re-evaluated on every request (not cached at import/startup time) so
    tests can toggle `settings.oidc_issuer`/`oidc_client_id` per-test
    against the one shared app instance (tests/conftest.py) without
    needing a process restart."""
    if not oidc_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


def require_ingest_login_enabled() -> None:
    """The same, for the `/ingest/*` endpoints."""
    if not ingest_login_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


def require_browser_login_enabled() -> None:
    """Router-level dependency: with no browser login method configured at
    all, nothing under /v1/auth exists -- including the shared
    `/session/exchange` and `/logout`, which have nothing to serve. Either
    method being configured is enough to expose that shared tail; the
    method-specific routes still gate on their own."""
    if not (oidc_enabled() or ingest_login_enabled()):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


router = APIRouter(prefix='/v1/auth', tags=['auth'], dependencies=[Depends(require_browser_login_enabled)])


def _is_https_request(request: Request) -> bool:
    return (public_base_url_is_https()
            or request.url.scheme == 'https'
            or (trusted_login_proxy(request) and request.headers.get('x-forwarded-proto', '').lower() == 'https'))


# The path-scoped flow cookies cannot carry `__Host-` (that
# requires Path=/), so they get `__Secure-` behind an https public base URL
# -- same configuration-only rule as app/core/auth.py's session_cookie_name.
def _oidc_state_cookie_name() -> str:
    return '__Secure-weave_api_oidc_state' if public_base_url_is_https() else 'weave_api_oidc_state'


def _ingest_state_cookie_name() -> str:
    return '__Secure-weave_api_ingest_state' if public_base_url_is_https() else 'weave_api_ingest_state'


def _delete_cookie(response: Response, request: Request, key: str, path: str) -> None:
    # A browser ignores a Set-Cookie for a prefixed name without Secure --
    # including the expiring one that deletes it.
    response.delete_cookie(key=key, path=path, secure=_is_https_request(request), httponly=True, samesite='lax')


def _set_session_cookie(response: Response, token: str, request: Request) -> None:
    response.set_cookie(
        key=session_cookie_name(),
        value=token,
        httponly=True,
        samesite='lax',
        secure=_is_https_request(request),
        path='/',
        max_age=int(_SESSION_LIFETIME.total_seconds()),
    )


def _create_session(db: Session, request: Request, response: Response, user: User) -> None:
    token = generate_session_token()
    now = datetime.now(timezone.utc)
    session = SessionModel(
        user_id=user.id,
        token_hash=hash_session_token(token),
        created_at=now,
        expires_at=now + _SESSION_LIFETIME,
    )
    db.add(session)
    _maybe_prune_expired_auth_rows(db, now)
    db.commit()
    _set_session_cookie(response, token, request)


# --- OIDC: claim resolution ---------------------------------------------------
#
# Weave-API's User has no `email` column at all (unlike Weave-Ingest's own
# User) -- just `username`, so there is only one thing to resolve out of the
# ID token's claims: a readable username seed, in the same priority order
# Weave-Ingest's own `_username_base_from_claims` uses (minus the
# email-specific branches that don't apply here), falling back to the
# claim guaranteed to exist at all, `sub`.


def _username_base_from_claims(claims: dict) -> str:
    preferred_username = claims.get('preferred_username')
    if isinstance(preferred_username, str) and preferred_username:
        return preferred_username
    upn = claims.get('upn')
    if isinstance(upn, str) and upn:
        return upn
    unique_name = claims.get('unique_name')
    if isinstance(unique_name, str) and unique_name:
        return unique_name
    name = claims.get('name')
    if isinstance(name, str) and name:
        return name
    return str(claims['sub'])


def _generate_unique_username(db: Session, base: str) -> str:
    """`base`, or `base-2`/`base-3`/... on collision -- mirrors
    Weave-Ingest's own `_generate_unique_username` (that service's
    app/api/auth.py). `User.username` is unique, and unlike an OIDC
    subject, a claim-derived display name has no reason to be globally
    unique on its own."""
    candidate = base
    suffix = 2
    while db.scalar(select(User.id).where(User.username == candidate)) is not None:
        candidate = f'{base}-{suffix}'
        suffix += 1
    return candidate


# --- Cross-origin handoff: return_to allowlist --------------------------------
#
# Same scheme/host/port-exact + boundary-respecting-path-prefix matching as
# Weave-Runtime's own N8N_ALLOWED_BASE_URLS check (that service's
# app/services/botconfig.py `_base_url_matches`) -- ported here rather than
# imported (these are two separate services/deployments with no shared
# dependency between them) but deliberately kept behaviourally identical,
# dot-segment rejection included, since it's solving the exact same
# "a raw str.startswith() lets a merely-string-prefixed host/port through"
# problem, just for a UI origin instead of an n8n webhook base.


def _has_unambiguous_url_syntax(url: str) -> bool:
    """Whether `url` is safe to hand to `urlsplit` (RFC 3986) AT ALL for an
    allowlist decision -- i.e. it contains nothing that a real browser
    (WHATWG URL spec) could read differently than RFC 3986 does. This
    check exists because `_return_to_matches_base` below is an
    open-redirect gate: a server-side "yes" is worthless if the browser
    that actually navigates afterwards ends up somewhere else entirely.

    The concrete, exploitable divergence: for a special scheme (http/https
    among them) WHATWG treats a backslash '\\' exactly like a forward
    slash '/' -- a real authority/path separator a browser navigates
    through -- while RFC 3986 (and therefore `urlsplit`) treats '\\' as an
    ordinary, structurally meaningless character. Concretely:
    `https://evil.example\\@allowed.example/path` -- `urlsplit` sees no
    delimiter before the '@', so it reads the WHOLE
    `evil.example\\@allowed.example` span as one netloc and returns
    hostname `allowed.example`, an allowlist MATCH -- while a browser
    treats the backslash as '/', terminates the authority there, and
    navigates to host `evil.example`, never going near `allowed.example`
    at all. There is no placement of '\\' (single, repeated, mixed with
    '/') this check could prove safe, so every one is disqualifying.

    ASCII tab/newline/carriage-return are rejected outright too, rather
    than trusted to whatever stripping a given Python/urllib version
    happens to perform internally -- this check has to hold on its own,
    not depend on `urlsplit`'s own incidental behaviour (see this module's
    "Cross-origin handoff" docstring section).

    Used for BOTH the `return_to` candidate and each configured allowlist
    `base` (`_split_or_none` below applies it unconditionally to whatever
    it's given) -- a check that only distrusted caller input while
    trusting config to already be well-formed would stop being correct the
    moment that assumption changed.
    """
    return not any(character in url for character in ('\\', '\t', '\n', '\r'))


def _split_or_none(url: str):
    """`urlsplit(url)`, except: (1) `url` is rejected outright, before
    `urlsplit` ever sees it, when `_has_unambiguous_url_syntax` flags it --
    see that function's docstring for exactly which byte sequences that
    covers and why; (2) a netloc whose port isn't a plain non-negative
    integer raises `ValueError` only once `.port` is actually read --
    forced here so that failure becomes `None` too. Either way, `None`
    means "doesn't parse into something with a well-defined, unambiguous
    host/port at all", exactly as disqualifying for the allowlist as any
    other mismatch, and never reaches the caller as an exception."""
    if not _has_unambiguous_url_syntax(url):
        return None
    try:
        split = urlsplit(url)
        _ = split.port
    except ValueError:
        return None
    return split


def _return_to_matches_base(candidate: str, base: str) -> bool:
    """Whether `candidate` (a `return_to` query value) is covered by one
    `base` entry from `settings.oidc_post_login_allowed_urls`. See this
    module's own "Cross-origin handoff" docstring section and
    Weave-Runtime's `_base_url_matches` (referenced there) for the full
    reasoning; summarised:

    1. scheme compared case-insensitively;
    2. hostname compared EXACTLY (already lowercased by `urlsplit`, and
       critically the part of the netloc AFTER any `user:pass@` userinfo
       prefix has been stripped -- `https://allowed.example:443@evil.
       example/` has `.hostname == 'evil.example'`, not the allowed host);
    3. port compared EXACTLY as the parsed integer (never as a netloc
       substring, which is what lets `:5678` match `:56789...`);
    4. only once 1-3 all agree, `candidate`'s path is checked as a
       boundary-respecting prefix of `base`'s own path (a `/` immediately
       after where `base`'s path ends, or nothing at all) -- and dot-
       segments in `candidate`'s path are rejected outright, since a
       browser/HTTP client normalising `/ui/../../evil` before actually
       requesting it would otherwise let a path-scoped allowlist entry be
       satisfied by a candidate that ends up somewhere else entirely.
    """
    parsed = _split_or_none(candidate)
    base_parsed = _split_or_none(base)
    if parsed is None or base_parsed is None:
        return False

    if parsed.scheme.lower() != base_parsed.scheme.lower():
        return False

    if parsed.hostname is None or base_parsed.hostname is None or parsed.hostname != base_parsed.hostname:
        return False

    if parsed.port != base_parsed.port:
        return False

    base_path = base_parsed.path or '/'
    candidate_path = parsed.path or '/'
    # Decode before testing for dot-segments: a browser normalises
    # '/ui/%2e%2e/evil' down to '/evil' before it ever navigates, so a check
    # against the still-encoded path would read the segment as literal
    # '%2e%2e', wave it through, and leave the path scope of this allowlist
    # entry defeated on the same host -- delivering the one-time exchange
    # code to a path the operator never allowed. Weave-Runtime's
    # `_base_url_matches`, which this was ported from, decodes here too;
    # the port had dropped that step.
    if any(segment in ('.', '..') for segment in unquote(candidate_path).split('/')):
        return False
    if not candidate_path.startswith(base_path):
        return False
    remainder = candidate_path[len(base_path):]
    return base_path.endswith('/') or remainder == '' or remainder.startswith('/')


def _resolve_return_to(candidate: str | None) -> str | None:
    """`candidate` itself, if it matches at least one entry in
    `settings.oidc_post_login_allowed_urls`; `None` otherwise (including
    when `candidate` is `None`/empty, or the allowlist itself is empty --
    which is the setting's default, so the handoff is opt-in per
    deployment). Never raises and never distinguishes "malformed" from
    "well-formed but not allowlisted" -- both collapse into "ignore it" (see
    this module's docstring on why)."""
    if not candidate:
        return None
    if any(_return_to_matches_base(candidate, base) for base in settings.oidc_post_login_allowed_urls):
        return candidate
    return None


_PKCE_CHALLENGE = re.compile(r'^[A-Za-z0-9_-]{43}$')
_NATIVE_LOOPBACK_HOSTS = ('127.0.0.1', '::1')
_NATIVE_CALLBACK_PATH = '/callback'


def _valid_code_challenge(code_challenge: str | None) -> str | None:
    """`code_challenge` if it has the shape of an S256 challenge (base64url
    of a sha256 digest, no padding), else `None`."""
    if code_challenge and _PKCE_CHALLENGE.match(code_challenge):
        return code_challenge
    return None


def _is_native_loopback_return_to(candidate: str) -> bool:
    """Exactly `http://127.0.0.1:<port>/callback` or `http://[::1]:<port>/
    callback` -- the loopback redirect RFC 8252 section 7.3 describes. Any
    port, because the OS assigns it per login; nothing else varies: no
    userinfo, no query, no fragment, no other path."""
    parsed = _split_or_none(candidate)
    if parsed is None:
        return False
    return (
        parsed.scheme == 'http'
        and parsed.hostname in _NATIVE_LOOPBACK_HOSTS
        and parsed.port is not None
        and '@' not in parsed.netloc
        and parsed.path == _NATIVE_CALLBACK_PATH
        and not parsed.query
        and not parsed.fragment
    )


def _resolve_login_target(return_to: str | None, code_challenge: str | None) -> tuple[str | None, str | None]:
    """`(return_to, code_challenge)` to store in the login state cookie.

    An allowlisted `return_to` works as before; a valid `code_challenge`
    alongside it binds the one-time code to that challenge too. A loopback
    `return_to` (NATIVE_LOGIN_ENABLED) is accepted ONLY with a valid
    challenge -- without one, any local process listening on a port could
    redeem the code. Everything else collapses to `(None, None)`, same
    silence as `_resolve_return_to`."""
    challenge = _valid_code_challenge(code_challenge)
    resolved = _resolve_return_to(return_to)
    if resolved is None and return_to and challenge and settings.native_login_enabled:
        if _is_native_loopback_return_to(return_to):
            resolved = return_to
    if resolved is None:
        return None, None
    return resolved, challenge


def _state_code_challenge(state_payload: dict) -> str | None:
    value = state_payload.get('code_challenge')
    return value if isinstance(value, str) and value else None


def _state_return_to(state_payload: dict) -> str | None:
    """The `return_to` a login's signed state cookie carries, re-checked
    against exactly the rules `_resolve_login_target` applied at /login --
    or `None` if the login never resolved one.

    The signature already proves the cookie came from a holder of
    SECRET_KEY; this is defence in depth for the day that key leaks: a
    forged cookie could otherwise point the one-time code (and, with it, a
    session token) at any URL at all. A value that no longer validates --
    forged, or the allowlist shrank while the login was in flight -- is a
    400, never a silent fallback to `_POST_LOGIN_REDIRECT`: the login was
    meant for that `return_to`, and quietly landing it somewhere else
    would be just as surprising."""
    return_to = state_payload.get('return_to')
    if return_to is None or return_to == '':
        return None
    if not isinstance(return_to, str):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Invalid login state')
    resolved, _ = _resolve_login_target(return_to, _state_code_challenge(state_payload))
    if resolved != return_to:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Invalid login state')
    return return_to


def _append_query(url: str, params: dict[str, str]) -> str:
    """`url` with `params` merged into its query string -- preserving what
    it already carries rather than clobbering it, since a UI's own landing
    route (or an operator's login URL) is free to have a query of its
    own."""
    split = urlsplit(url)
    query_pairs = parse_qsl(split.query, keep_blank_values=True)
    query_pairs.extend(params.items())
    return urlunsplit((split.scheme, split.netloc, split.path, urlencode(query_pairs), split.fragment))


def _append_code_param(return_to: str, code: str) -> str:
    """`<return_to>?code=<code>`. The contract only ever names the
    no-existing-query case explicitly; `_append_query` covers both."""
    return _append_query(return_to, {'code': code})


# --- public: OIDC login/callback + logout -------------------------------------


@router.get('/oidc/login', dependencies=[Depends(require_oidc_enabled), Depends(enforce_login_rate_limit)])
def oidc_login(
    request: Request, return_to: str | None = None, code_challenge: str | None = None
) -> RedirectResponse:
    """Starts the authorization-code + PKCE dance: fetches the provider's
    discovery document, generates `state`/`nonce`/PKCE `code_verifier`,
    redirects the browser to the provider's `authorization_endpoint`, and
    stashes the three generated values -- plus `return_to`, resolved
    against `OIDC_POST_LOGIN_ALLOWED_URLS` right here (`_resolve_return_to`)
    rather than deferred to the callback, so a later allowlist change can
    never retroactively change what an in-flight login resolves to (the
    callback only re-checks it, `_state_return_to`, and refuses rather than
    redirects elsewhere) -- in a signed, short-lived, httpOnly cookie for
    `oidc_callback` below to verify and consume."""
    resolved_return_to, client_challenge = _resolve_login_target(return_to, code_challenge)
    try:
        discovery = get_discovery_document(settings.oidc_issuer)
    except OIDCError as exc:
        # The raw error carries httpx/joserfc text (internal addresses,
        # connection errors) -- logged here, never handed to an
        # unauthenticated caller.
        logger.warning('oidc discovery failed: %s', exc)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail='OIDC provider unreachable') from exc

    authorization_endpoint = discovery.get('authorization_endpoint')
    if not authorization_endpoint:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail='Provider discovery is missing authorization_endpoint'
        )

    state = generate_token(32)
    nonce = generate_token(32)
    code_verifier = generate_token(64)
    code_challenge = create_s256_code_challenge(code_verifier)

    query = urlencode(
        {
            'response_type': 'code',
            'client_id': settings.oidc_client_id,
            'redirect_uri': settings.oidc_redirect_url,
            'scope': settings.oidc_scopes,
            'state': state,
            'nonce': nonce,
            'code_challenge': code_challenge,
            'code_challenge_method': 'S256',
        }
    )

    redirect_response = RedirectResponse(url=f'{authorization_endpoint}?{query}', status_code=status.HTTP_302_FOUND)
    state_payload = json.dumps(
        {
            'state': state,
            'nonce': nonce,
            'code_verifier': code_verifier,
            'return_to': resolved_return_to,
            'code_challenge': client_challenge,
        }
    )
    redirect_response.set_cookie(
        key=_oidc_state_cookie_name(),
        value=sign_value(state_payload),
        httponly=True,
        samesite='lax',
        secure=_is_https_request(request),
        path=_OIDC_STATE_COOKIE_PATH,
        max_age=int(_OIDC_STATE_TTL.total_seconds()),
    )
    return redirect_response


@router.get('/oidc/callback', dependencies=[Depends(require_oidc_enabled), Depends(enforce_login_rate_limit)])
def oidc_callback(
    request: Request,
    db: Session = Depends(get_db),
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    """Verifies `state`, exchanges `code` for tokens (with the matching PKCE
    `code_verifier`), fully validates the returned ID token (signature
    against the provider's JWKS, issuer, audience, expiry, nonce -- see
    app/services/oidc.py's `validate_id_token`), resolves the local `User`
    by `oidc_subject` (provisioning a new one on first login), creates a
    Session (cookie) and redirects to `_POST_LOGIN_REDIRECT` -- or, if the
    login's own `return_to` (stashed in the state cookie by `oidc_login`,
    allowlist-checked there and re-checked here) resolved to something,
    redirects to that URL instead with a fresh `SessionExchangeCode`
    appended as its `code` query param and sets NO session cookie (see this
    module's "Cross-origin handoff" docstring section).

    Everything from the `try` below to the end of the function is one
    block: the state cookie was just proven present (the check right
    above this docstring is the only exit that ISN'T inside it, precisely
    because it's the one path that never actually read the cookie). Every
    other exit -- the happy path's own `redirect_response`, or any
    `HTTPException` raised anywhere below for a state mismatch, a
    provider error, an invalid id_token, a disabled user, a missing
    `code`, ... -- deletes the cookie before returning, exactly as this
    module's own docstring already promises ("deleted on every path out
    of the callback that got far enough to read it, success or failure").
    Without this, a failed attempt would leave `state`/`nonce`/
    `code_verifier` (and any resolved `return_to`) sitting in a still-valid
    cookie for the rest of `_OIDC_STATE_TTL`, letting a second, later
    request reuse exactly what the first, failed one already stashed.
    """
    raw_state_cookie = request.cookies.get(_oidc_state_cookie_name())
    if not raw_state_cookie:
        # No state cookie means this request didn't originate from our own
        # /oidc/login redirect -- the classic IdP-initiated login pattern,
        # or a replay of an already-consumed callback (the cookie is
        # deleted below on every path out of a first, successful pass).
        # Fail closed: there's no state/nonce to validate against, so there
        # is nothing safe to do here. Nothing was read yet, so there is
        # nothing to delete either.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Missing OIDC state (IdP-initiated login is not supported)',
        )

    try:
        unsigned = unsign_value(raw_state_cookie, max_age_seconds=_OIDC_STATE_TTL.total_seconds())
        if unsigned is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Invalid OIDC state cookie')

        try:
            state_payload = json.loads(unsigned)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Invalid OIDC state cookie')

        if not isinstance(state_payload, dict) or not state or state_payload.get('state') != state:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='OIDC state mismatch')
        # Re-checked before the provider's code is even redeemed, so a
        # rejected `return_to` costs nothing and provisions nothing.
        return_to = _state_return_to(state_payload)

        if error:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=f'OIDC provider returned an error: {error}'
            )
        if not code:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Missing authorization code')

        try:
            discovery = get_discovery_document(settings.oidc_issuer)
            # The configured issuer is the trust anchor, not whatever the
            # discovery document claims.
            if discovery.get('issuer') != settings.oidc_issuer:
                raise OIDCError('discovery issuer does not match OIDC_ISSUER')
            tokens = exchange_code_for_tokens(
                discovery['token_endpoint'],
                grant_type='authorization_code',
                code=code,
                redirect_uri=settings.oidc_redirect_url,
                client_id=settings.oidc_client_id,
                client_secret=settings.oidc_client_secret,
                code_verifier=state_payload['code_verifier'],
            )
            id_token = tokens.get('id_token')
            if not id_token:
                raise OIDCError('token response did not include an id_token')
            key_set = fetch_jwks(discovery['jwks_uri'])
            claims = validate_id_token(
                id_token,
                key_set=key_set,
                issuer=settings.oidc_issuer,
                audience=settings.oidc_client_id,
                nonce=state_payload['nonce'],
            )
        except (OIDCError, KeyError, ValueError) as exc:
            # Same as oidc_login: details go to the log, not the response.
            logger.warning('oidc callback failed: %s', exc)
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail='OIDC login failed') from exc

        subject = claims.get('sub')
        if not subject:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail='ID token is missing sub claim')
        if not isinstance(subject, str) or subject.startswith(INGEST_SUBJECT_PREFIX):
            # That namespace belongs to accounts provisioned via Weave-Ingest:
            # such a sub would take over that account's identity and grants.
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail='OIDC login failed: invalid sub claim')

        user = db.scalar(select(User).where(User.oidc_subject == subject))
        if user is None:
            # No silent linking onto an existing local account by username or
            # any other claim -- a brand-new (provider is fixed/singular here,
            # so just) subject always provisions a brand-new User, exactly like
            # Weave-Ingest's own oidc_callback: linking an OIDC identity onto a
            # pre-existing account is not something a login flow should ever do
            # implicitly.
            username_base = _username_base_from_claims(claims)
            user = User(
                username=_generate_unique_username(db, username_base),
                oidc_subject=subject,
                disabled=False,
            )
            db.add(user)
            try:
                db.commit()
            except IntegrityError:
                # Concurrent first-login callback for the same OIDC identity:
                # fall back to the row that won the race instead of surfacing a
                # 500.
                db.rollback()
                user = db.scalar(select(User).where(User.oidc_subject == subject))
                if user is None:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT, detail='OIDC account could not be provisioned'
                    )

        if user.disabled:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Account is disabled')

        # No team from the IdP's group names: rights are never
        # assigned because a group happens to be named like a Weave-Ingest
        # team. Team rights come only through the Weave-Ingest login (ADR 0006).
        user.team = None
        user.teams = None
        # The provider confirmed this person just now.
        user.oidc_validated_at = datetime.now(timezone.utc)
        db.commit()
        logger.info('oidc login succeeded for user %s', user.id)

        # `return_to` was resolved by oidc_login before it went into this
        # signed cookie and re-checked above (`_state_return_to`).
        if return_to:
            raw_exchange_code = generate_exchange_code()
            now = datetime.now(timezone.utc)
            db.add(
                SessionExchangeCode(
                    user_id=user.id,
                    code_hash=hash_exchange_code(raw_exchange_code),
                    created_at=now,
                    expires_at=now + _EXCHANGE_CODE_TTL,
                    code_challenge=_state_code_challenge(state_payload),
                )
            )
            db.commit()
            redirect_target = _append_code_param(return_to, raw_exchange_code)
        else:
            redirect_target = _POST_LOGIN_REDIRECT

        redirect_response = RedirectResponse(url=redirect_target, status_code=status.HTTP_302_FOUND)
        _delete_cookie(redirect_response, request, _oidc_state_cookie_name(), _OIDC_STATE_COOKIE_PATH)
        # Only the same-origin login (no `return_to`) gets a gateway cookie.
        # A handoff login's one credential is the exchange code above: a
        # second session here would be unreadable for the UI and outlive its
        # logout (see module docstring, "Cross-origin post-login handoff").
        if not return_to:
            _create_session(db, request, redirect_response, user)
        return redirect_response
    except HTTPException as exc:
        # Rebuilds the exact response shape FastAPI's own default
        # HTTPException handler would have produced -- same status code,
        # same `{"detail": ...}` body, any caller-supplied headers -- and
        # just adds the state cookie's deletion to it (see this function's
        # own docstring above for why every exit from here down needs
        # that). Returning a plain Response from a route whose declared
        # return type is `RedirectResponse` is fine: FastAPI passes an
        # already-constructed Response through untouched, exactly as it
        # does for the success `redirect_response` right above.
        error_response = JSONResponse(status_code=exc.status_code, content={'detail': exc.detail}, headers=exc.headers)
        _delete_cookie(error_response, request, _oidc_state_cookie_name(), _OIDC_STATE_COOKIE_PATH)
        return error_response


# --- public: federated login via Weave-Ingest ---------------------------------
#
# The recommended alternative to the single OIDC provider configured above.
# Weave-Ingest already administers local users, teams, and a whole table of
# OIDC connections; rather than asking an operator to configure identity a
# second time here -- and a person to hold a second account -- this gateway
# borrows that one. The consequence is the point: whatever sign-in methods
# exist over there, including ones added later, work for the chat UI
# immediately, and this service never learns that any of them exist.
#
# The chain, three hops and two one-time codes:
#
#   1. GET /v1/auth/ingest/login  -- browser leaves for Weave-Ingest's login
#      page. `return_to` is resolved against the allowlist HERE, before the
#      browser goes anywhere, and stored in a signed cookie together with a
#      `state` the callback will have to echo.
#   2. Weave-Ingest signs the person in (password, any OIDC connection, ...)
#      and redirects back to /v1/auth/ingest/callback with a one-time code,
#      which this service redeems server-to-server for the identity behind
#      it (app/services/ingest_identity.py).
#   3. From there it rejoins the existing path exactly: a SessionExchangeCode
#      for the UI, redeemed by POST /v1/auth/session/exchange below.
#
# The `state` echo is not ceremony. Without it, anyone who could get a
# victim's browser to fetch this callback with a code of their own choosing
# would silently sign that browser into THEIR account -- and everything the
# victim then typed into the chat would land in the attacker's conversation
# history.

# Scoped like the OIDC state cookie above: these two endpoints only.
_INGEST_STATE_COOKIE_PATH = '/v1/auth/ingest'
_INGEST_STATE_TTL = timedelta(minutes=10)


def _provision_ingest_user(db: Session, identity: IngestIdentity) -> User:
    """The local mirror of a Weave-Ingest account, keyed on that service's
    user id and nothing else.

    Team and the admin bit are re-read on every single login: they are
    Weave-Ingest's to decide, and a change there -- moving somebody into a
    team, revoking admin -- must take effect on their next sign-in without
    anybody remembering to touch this database.

    `username` deliberately does NOT follow along after the first login.
    It is unique here and may have been suffixed on creation to avoid a
    collision; re-syncing it would either fail or quietly rename the wrong
    account. It is a display name here, never an identity."""
    subject = INGEST_SUBJECT_PREFIX + identity.subject
    user = db.scalar(select(User).where(User.oidc_subject == subject))
    if user is None:
        user = User(
            username=_generate_unique_username(db, identity.username),
            team=identity.team,
            teams=identity.effective_teams,
            is_admin=identity.is_admin,
            locale=identity.locale,
            oidc_subject=subject,
            disabled=False,
        )
        db.add(user)
        try:
            db.commit()
        except IntegrityError:
            # Two callbacks for the same identity racing their first login:
            # take the row that won rather than surfacing a 500.
            db.rollback()
            user = db.scalar(select(User).where(User.oidc_subject == subject))
            if user is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT, detail='Account could not be provisioned'
                )
        return user

    if (
        user.team != identity.team
        or user.teams != identity.effective_teams
        or user.is_admin != identity.is_admin
        or user.locale != identity.locale
    ):
        user.team = identity.team
        user.teams = identity.effective_teams
        user.is_admin = identity.is_admin
        user.locale = identity.locale
        db.commit()
    return user


@router.get('/ingest/login', dependencies=[Depends(require_ingest_login_enabled), Depends(enforce_login_rate_limit)])
def ingest_login(
    request: Request, return_to: str | None = None, code_challenge: str | None = None
) -> RedirectResponse:
    """Step 1. `return_to` is resolved against OIDC_POST_LOGIN_ALLOWED_URLS
    right here rather than at the callback -- same reasoning as
    `oidc_login` above: a later allowlist change must not retroactively
    change where an in-flight login lands (the callback only re-checks it
    and refuses on a mismatch)."""
    resolved_return_to, client_challenge = _resolve_login_target(return_to, code_challenge)
    state = generate_token(32)

    redirect_response = RedirectResponse(
        url=_append_query(settings.ingest_login_url, {'handoff': '1', 'handoff_state': state}),
        status_code=status.HTTP_302_FOUND,
    )
    state_payload = json.dumps(
        {'state': state, 'return_to': resolved_return_to, 'code_challenge': client_challenge}
    )
    redirect_response.set_cookie(
        key=_ingest_state_cookie_name(),
        value=sign_value(state_payload),
        httponly=True,
        samesite='lax',
        secure=_is_https_request(request),
        path=_INGEST_STATE_COOKIE_PATH,
        max_age=int(_INGEST_STATE_TTL.total_seconds()),
    )
    return redirect_response


@router.get('/ingest/callback', dependencies=[Depends(require_ingest_login_enabled), Depends(enforce_login_rate_limit)])
def ingest_callback(
    request: Request,
    db: Session = Depends(get_db),
    code: str | None = None,
    state: str | None = None,
) -> RedirectResponse:
    """Step 2. Every exit from here clears the state cookie -- a stale one
    would make the next attempt fail on a mismatch that has nothing to do
    with that attempt (same discipline as `oidc_callback` above)."""
    try:
        if not settings.ingest_handoff_secret:
            # Without the secret the exchange below would go out
            # unauthenticated and be rejected anyway; say so plainly
            # instead of reporting it as a failed login.
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='service misconfigured'
            )

        raw_state_cookie = request.cookies.get(_ingest_state_cookie_name())
        if not raw_state_cookie:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Missing login state')
        unsigned = unsign_value(raw_state_cookie)
        if unsigned is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Invalid login state')
        try:
            state_payload = json.loads(unsigned)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Invalid login state')
        if not isinstance(state_payload, dict):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Invalid login state')

        expected_state = state_payload.get('state')
        if (
            not state
            or not isinstance(expected_state, str)
            or not hmac.compare_digest(expected_state.encode(), state.encode())
        ):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Login state mismatch')
        # Re-checked before the handoff code is redeemed (same as
        # `oidc_callback`).
        return_to = _state_return_to(state_payload)
        if not code:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Missing handoff code')

        try:
            identity = exchange_handoff_code(code, state)
        except IngestIdentityError as exc:
            # The reason stays in this service's log, never in the
            # response: unknown code, replayed code and wrong shared secret
            # must look identical from outside.
            logger.warning('ingest handoff exchange failed: %s', exc)
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Login failed')

        user = _provision_ingest_user(db, identity)
        if user.disabled:
            # Disabled HERE, independently of Weave-Ingest -- this gateway
            # keeps its own kill switch.
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Account is disabled')

        logger.info('ingest federated login succeeded for user %s', user.id)

        # `return_to` was resolved by ingest_login before it went into the
        # signed cookie and re-checked above (`_state_return_to`).
        if return_to:
            raw_exchange_code = generate_exchange_code()
            now = datetime.now(timezone.utc)
            db.add(
                SessionExchangeCode(
                    user_id=user.id,
                    code_hash=hash_exchange_code(raw_exchange_code),
                    created_at=now,
                    expires_at=now + _EXCHANGE_CODE_TTL,
                    code_challenge=_state_code_challenge(state_payload),
                )
            )
            db.commit()
            redirect_target = _append_code_param(return_to, raw_exchange_code)
        else:
            redirect_target = _POST_LOGIN_REDIRECT

        redirect_response = RedirectResponse(url=redirect_target, status_code=status.HTTP_302_FOUND)
        _delete_cookie(redirect_response, request, _ingest_state_cookie_name(), _INGEST_STATE_COOKIE_PATH)
        # Same rule as `oidc_callback`: a gateway cookie only for the
        # same-origin login; a handoff login gets the exchange code alone.
        if not return_to:
            _create_session(db, request, redirect_response, user)
        return redirect_response
    except HTTPException as exc:
        error_response = JSONResponse(status_code=exc.status_code, content={'detail': exc.detail}, headers=exc.headers)
        _delete_cookie(error_response, request, _ingest_state_cookie_name(), _INGEST_STATE_COOKIE_PATH)
        return error_response


@router.post('/session/exchange', response_model=SessionExchangeResponse)
def exchange_session_code(payload: SessionExchangeRequest, request: Request, db: Session = Depends(get_db)) -> SessionExchangeResponse:
    """Trades a cross-origin handoff's one-time `code` (this module's
    "Cross-origin handoff" docstring section; minted by `oidc_callback`
    above) for a real session token -- meant to be called SERVER-SIDE by
    the UI's own backend, never from browser JS: the raw token this returns
    is exactly as sensitive as the value `_set_session_cookie` puts in this
    gateway's own cookie.

    Redemption is one atomic `UPDATE ... WHERE used_at IS NULL AND
    expires_at > now()`, not a read-then-write -- two concurrent requests
    presenting the SAME code race for that single UPDATE; at most one can
    ever affect a row; the loser's WHERE clause simply no longer matches
    once the winner's update is visible (ordinary read-committed-or-
    stronger isolation, the same "claim atomically via an UPDATE, check
    rowcount" pattern as any other single-use-token redemption), so there
    is no window in which both requests could observe "not yet used" and
    both go on to mint a session from the same code.

    An unknown `code_hash`, an expired row, and an already-used one all
    fail that WHERE clause identically -- `rowcount != 1` can't tell them
    apart, and deliberately never tries to: every failure gets the exact
    same generic 400 below, never revealing which of the three applied
    (the same non-enumeration discipline app/core/auth.py's own credential
    checks already follow for a bad Bearer token / session cookie).

    A hash-then-equality DB lookup, exactly like `Session.token_hash`/
    `ApiToken.token_sha256` elsewhere in this codebase -- no additional
    constant-time comparison layered on top of that: unlike
    `require_introspection_service_token`'s `hmac.compare_digest` (a fixed
    secret compared byte-for-byte against caller input in Python), nothing
    here ever compares the raw code itself in application code -- only its
    already-collapsed sha256 digest is used as an index lookup key, same as
    every other hashed credential this service resolves.
    """
    code_hash = hash_exchange_code(payload.code)
    now = datetime.now(timezone.utc)

    # A code bound to a PKCE challenge (native-app login, the chat's SSO
    # handoff) only redeems with the matching verifier, and a client that
    # presents a verifier only ever redeems a code bound to it. Accepting an
    # UNBOUND code alongside a verifier would void the chat's login-CSRF
    # binding: an attacker starts their own login with an allowlisted
    # return_to and no challenge, then lands the victim on the chat callback
    # with that code -- the callback always forwards the victim's own
    # verifier cookie, so "any verifier" would let the attacker's code log
    # the victim into the attacker's account. A code-only redeem (no
    # verifier) still works for unbound codes, as before. Part of the same
    # atomic WHERE, so a wrong verifier fails exactly like an unknown code.
    if payload.code_verifier:
        challenge_matches = SessionExchangeCode.code_challenge == create_s256_code_challenge(payload.code_verifier)
    else:
        challenge_matches = SessionExchangeCode.code_challenge.is_(None)

    redeemable = (
        SessionExchangeCode.code_hash == code_hash,
        SessionExchangeCode.used_at.is_(None),
        SessionExchangeCode.expires_at > now,
        challenge_matches,
    )
    try:
        enforce_exchange_rate_limit(request)
    except HTTPException as exc:
        # Chat redeems on behalf of many users from one address. Above its
        # budget, only an indexed read precedes rejection; a genuine code
        # with the matching verifier still reaches the atomic claim.
        if exc.status_code != 429 or db.scalar(select(SessionExchangeCode.id).where(*redeemable)) is None:
            raise

    result = db.execute(
        update(SessionExchangeCode)
        .where(*redeemable)
        .values(used_at=now)
    )
    db.commit()

    if result.rowcount != 1:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='invalid or expired code')

    record = db.scalar(select(SessionExchangeCode).where(SessionExchangeCode.code_hash == code_hash))
    user = db.get(User, record.user_id) if record is not None else None
    if user is None or user.disabled or user.kind != 'user':
        # The code is already burned (used_at set above) regardless, so
        # this branch -- account deleted/disabled in the few seconds
        # between the callback minting it and it being redeemed -- can
        # never be retried into success either. Same generic response as
        # every other failure above; a caller can't distinguish "no such
        # code" from "that code's account is now disabled".
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='invalid or expired code')

    token = generate_session_token()
    session = SessionModel(
        user_id=user.id,
        token_hash=hash_session_token(token),
        created_at=now,
        expires_at=now + _SESSION_LIFETIME,
    )
    db.add(session)
    _maybe_prune_expired_auth_rows(db, now)
    db.commit()

    return SessionExchangeResponse(session_token=token, expires_at=session.expires_at)


@router.post('/logout')
def logout(request: Request, response: Response, db: Session = Depends(get_db)) -> dict[str, str]:
    """Deletes the Session row behind the caller's session cookie (if any)
    and clears the cookie either way -- a caller with no cookie, or one
    that no longer matches any row, still gets a clean `{"status": "ok"}`
    and a cleared cookie rather than a 401, since the end state ("this
    browser is logged out") is identical to actually finding and deleting a
    live session."""
    token = request.cookies.get(session_cookie_name())
    if token:
        session = db.scalar(select(SessionModel).where(SessionModel.token_hash == hash_session_token(token)))
        if session is not None:
            db.delete(session)
            db.commit()

    _delete_cookie(response, request, session_cookie_name(), '/')
    return {'status': 'ok'}
