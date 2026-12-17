"""End-user authentication for this gateway: EITHER `Authorization: Bearer
<token>` -> sha256 -> ApiToken lookup, OR a session cookie (set by a
successful OIDC login, app/api/auth.py) -> sha256 -> Session lookup, OR
`Authorization: Bearer wti_...`, a technical identity introspected at
Weave-Ingest (app/services/technical_identity.py) -- all of them
resolve to the exact same `current_user` dependency, and app/core/ratelimit.py's
`enforce_rate_limit` applies identically regardless of which one a given
request used (it only ever sees the resolved `User`, never which credential
got it there). Also holds the SEPARATE service-token check for
POST /internal/tokens/introspect (a different secret, a different caller
class -- see `require_introspection_service_token` below).

Mirrors Weave-Ingest's own dual-credential dependency (that service's
app/api/deps.py:get_current_user) -- Bearer, when present, is tried FIRST
and the cookie path is skipped entirely (a caller presenting a bearer
credential is never confused with a browser session); sha256(token) lookup
either way, reject an expired credential or a disabled user with the same
401 (never reveal which failure applies), opportunistically touch a
last-used/last-seen timestamp.
"""

import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.db import get_db
from app.core.security import hash_session_token
from app.core.technical_audit import note_technical_call, route_key, start_technical_call
from app.models.models import ApiToken, User
from app.models.models import Session as SessionModel
from app.services.ingest_identity import IngestIdentityError, fetch_identity, ingest_subject
from app.services.retrieval_client import RetrievalClientError, has_explicit_collection_access
from app.services.technical_identity import TOKEN_PREFIX as TECHNICAL_TOKEN_PREFIX
from app.services.technical_identity import (
    TechnicalGrant,
    TechnicalIdentityRejected,
    TechnicalIdentityUnavailable,
    resolve_technical_identity,
)

logger = logging.getLogger(__name__)

_BEARER_PREFIX = 'Bearer '

# Set by a successful OIDC login (app/api/auth.py's `_create_session`) and
# read here on every request that carries no Bearer token. Defined here
# (not in app/api/auth.py, which only WRITES it) so this module -- the one
# every authenticated route already depends on -- has no import-time
# dependency on the OIDC router module.
#
# The name is decided by configuration alone. Behind an https
# public base URL the `__Host-` prefix makes the browser refuse the cookie
# unless it is Secure, Path=/ and host-only, so a sibling subdomain or a
# plain-HTTP response cannot plant or shadow it. Plain-HTTP dev keeps the
# unprefixed name (a prefixed cookie could not be set there at all).
def public_base_url_is_https() -> bool:
    return settings.weave_api_public_base_url.lower().startswith('https://')


def session_cookie_name() -> str:
    return '__Host-weave_api_session' if public_base_url_is_https() else 'weave_api_session'


# A session lives a fixed 12 hours (then the
# person signs in again), and a direct-OIDC account's credentials are
# honoured only within 12 hours of its last OIDC login (`User.
# oidc_validated_at`). Weave-Ingest accounts are re-checked against
# Weave-Ingest on every request instead, which applies the same window.
SESSION_LIFETIME = timedelta(hours=12)
IDENTITY_REVALIDATION_WINDOW = SESSION_LIFETIME

# Bearer tokens touch last_used_at at most this often, to bound write volume
# for a token used on every request of a hot integration (same threshold
# Weave-Ingest's own API_TOKEN_TOUCH_THRESHOLD uses).
_LAST_USED_TOUCH_THRESHOLD = timedelta(seconds=60)


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode('utf-8')).hexdigest()


# 32 random bytes, url-safe base64 -- never contains a '.', which is how
# Weave-Tools tells a personal token apart from a delegation token.
_TOKEN_BYTES = 32


def issue_api_token(db: Session, user: User, *, label: str, expires_days: int | None) -> tuple[ApiToken, str]:
    """Add a personal API token for ``user`` (not committed) and return it
    with its raw value -- the only time that value exists; only its sha256
    is stored."""
    raw_token = secrets.token_urlsafe(_TOKEN_BYTES)
    expires_at = datetime.now(timezone.utc) + timedelta(days=expires_days) if expires_days is not None else None
    token = ApiToken(user_id=user.id, token_sha256=_hash_token(raw_token), label=label, expires_at=expires_at)
    db.add(token)
    return token, raw_token


def _aware_utc(value: datetime) -> datetime:
    """sqlite has no real tz-aware storage: DateTime(timezone=True) columns
    round-trip as naive datetimes on that dialect (every write in this
    codebase uses datetime.now(timezone.utc), so a naive value here is
    always implicitly UTC). Attach tzinfo before doing python-side
    arithmetic against datetime.now(timezone.utc), or the comparison below
    raises TypeError. No-op on postgres, which already returns aware
    datetimes for these columns.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _direct_oidc_identity_current(user: User) -> bool:
    """A direct-OIDC account counts only within the revalidation window
    after its last login at the provider."""
    if user.oidc_validated_at is None:
        return False
    return datetime.now(timezone.utc) - _aware_utc(user.oidc_validated_at) <= IDENTITY_REVALIDATION_WINDOW


def _refresh_ingest_identity(db: Session, user: User) -> User | None:
    # Nothing is pending: this only returns the connection that loaded `user`
    # to the pool before the calls to Weave-Ingest and Weave-Retrieval.
    db.commit()
    prefix = 'weave-ingest:'
    if not user.oidc_subject or not user.oidc_subject.startswith(prefix):
        if user.oidc_subject and settings.ingest_login_url and settings.ingest_api_url:
            # A direct-OIDC account next to the Ingest handoff (ADR 0006: one
            # or the other) fails closed.
            return None
        if user.oidc_subject and not _direct_oidc_identity_current(user):
            return None
        return user
    try:
        identity = fetch_identity(user.oidc_subject[len(prefix):])
    except IngestIdentityError:
        raise HTTPException(status_code=503, detail='Identity authority unavailable') from None
    if identity is None:
        return None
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


# 403 detail for a non-admin without any knowledge-space grant. The chat UI
# matches on this exact string (services/chat/src/lib/errors.ts) to show its
# "no access" screen instead of a generic error.
NO_KNOWLEDGE_ACCESS_DETAIL = 'No knowledge space access'


def has_knowledge_access(user: User) -> bool:
    """Admins always; everyone else only with at least one EXPLICIT grant
    (person or team) on a knowledge space -- a public space alone is not
    enough. Asked of Weave-Retrieval, the same read authority chat and
    search use, so this gate and what the user could actually read never
    disagree. Raises 503 when Retrieval cannot answer: fail closed, never
    "allowed because we could not check"."""
    if user.is_admin:
        return True
    try:
        return has_explicit_collection_access(team=user.effective_teams, user=ingest_subject(user.oidc_subject))
    except RetrievalClientError:
        raise HTTPException(status_code=503, detail='Access authority unavailable') from None


def resolve_api_token(db: Session, raw_token: str, *, refresh: bool = True) -> User | None:
    """Resolve a raw bearer token to its User, or `None` if it's unknown,
    expired, or belongs to a disabled user -- every failure mode collapsed
    into the same `None` on purpose (the same non-enumeration discipline
    Weave-Ingest's own auth path follows), so a caller can't distinguish
    "no such token" from "that token has expired" from "that account is
    disabled". Opportunistically touches `last_used_at` on success, exactly
    as this function's two callers previously did inline.

    Shared by `get_current_user` below (which turns `None` into a generic
    401 for THIS gateway's own end-user routes) and
    POST /internal/tokens/introspect (app/api/internal.py, which turns
    `None` into `{"active": false}` instead -- a different transport for
    the same "no" answer, never a different one for whether the token is
    valid).

    `refresh=False` skips the Weave-Ingest identity refresh -- only for
    `get_credential_user` below, whose callers MUST still run
    `refresh_credential_user` before trusting the user.
    """
    token = db.scalar(select(ApiToken).where(ApiToken.token_sha256 == _hash_token(raw_token)))
    if token is None:
        return None

    now = datetime.now(timezone.utc)
    if token.expires_at is not None and _aware_utc(token.expires_at) <= now:
        return None

    user = db.get(User, token.user_id)
    # A technical identity authenticates with its `wti_` token only, so that
    # Weave-Ingest alone decides about its rights and its revocation.
    if user is None or user.disabled or user.kind != 'user':
        return None

    if token.last_used_at is None or now - _aware_utc(token.last_used_at) > _LAST_USED_TOUCH_THRESHOLD:
        token.last_used_at = now
        db.commit()

    if not refresh:
        return user
    refreshed = _refresh_ingest_identity(db, user)
    # Only the refresh=True caller (POST /internal/tokens/introspect, i.e.
    # Weave-Tools/MCP) lands here: a token of a non-admin without any
    # knowledge-space grant is reported inactive, same as an unknown one.
    if refreshed is None or not has_knowledge_access(refreshed):
        return None
    return refreshed


def _authenticate_session_cookie(request: Request, db: Session) -> User:
    """The cookie counterpart to `resolve_api_token` above: sha256(cookie
    value) -> Session lookup, with lazy expiry deletion (this is the
    "periodically OR when checking" half of expired-session cleanup --
    there is no separate cron job here, every check that finds an expired
    row removes it on the spot) and the same disabled-user check
    `resolve_api_token` already does for a Bearer token. Every failure mode
    -- no cookie, unknown/expired session, disabled user -- raises the same
    401 with a generic detail message, never distinguishing which for the
    caller (same non-enumeration discipline as `get_current_user` below).
    """
    token = request.cookies.get(session_cookie_name())
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')

    session = db.scalar(select(SessionModel).where(SessionModel.token_hash == hash_session_token(token)))
    if session is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')

    now = datetime.now(timezone.utc)
    # Also against created_at: a session issued under the former 7-day rule
    # ends with the upgrade (hard cut).
    if _aware_utc(session.expires_at) <= now or _aware_utc(session.created_at) + SESSION_LIFETIME <= now:
        # Lazy delete: this row is expired and can never become valid again.
        db.delete(session)
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Session expired')

    user = db.get(User, session.user_id)
    if user is None or user.disabled or user.kind != 'user':
        db.delete(session)
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')

    # The Weave-Ingest identity refresh is NOT done here: see
    # `get_credential_user` / `refresh_credential_user` below.
    return user


def authenticated_by_session(request: Request) -> bool:
    """Whether this (already authenticated) request used the browser
    session cookie rather than an API token -- the same credential order as
    `get_credential_user` below: a Bearer header always wins. Only such a
    request is the Weave chat in the sense of "Nur im Chat" spaces; a
    personal API token is an integration (possibly an external service
    provider) and never reads them, not even through POST /v1/chat."""
    authorization = request.headers.get('authorization')
    return not (authorization and authorization.startswith(_BEARER_PREFIX))


# What a technical identity may call, and the scope each route needs (None:
# any identity). Everything not listed here is refused, so a new route stays
# closed to integrations until someone decides otherwise.
TECHNICAL_ROUTE_SCOPES: dict[tuple[str, str], str | None] = {
    ('GET', '/v1/me'): None,
    ('GET', '/v1/collections'): 'search',
    ('POST', '/v1/search'): 'search',
    ('PUT', '/v1/search/{request_id}/feedback'): 'search',
    ('GET', '/v1/bots'): 'chat',
    ('GET', '/v1/bots/{bot_id}'): 'chat',
    ('GET', '/v1/models'): 'chat',
    ('POST', '/v1/chat'): 'chat',
    ('POST', '/v1/chat/stream'): 'chat',
    ('POST', '/v1/chat/completions'): 'chat',
    ('GET', '/v1/conversations'): 'chat',
    ('DELETE', '/v1/conversations'): 'chat',
    ('GET', '/v1/conversations/{conversation_id}'): 'chat',
    ('DELETE', '/v1/conversations/{conversation_id}'): 'chat',
    ('PUT', '/v1/messages/{message_id}/feedback'): 'chat',
    ('DELETE', '/v1/messages/{message_id}/feedback'): 'chat',
}


def _technical_user(db: Session, grant: TechnicalGrant) -> User:
    """The `users` row that rate limit, conversations and feedback of this
    technical identity hang on, created on its first call, with `grant`
    attached for this request."""
    not_authenticated = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')
    user_id = uuid.UUID(grant.identity_id)
    user = db.get(User, user_id)
    if user is None:
        user = User(id=user_id, username=f'technical:{grant.identity_id}', kind='technical')
        db.add(user)
        try:
            db.commit()
        except IntegrityError:
            # A parallel first call created the row: use that one.
            db.rollback()
            user = db.get(User, user_id)
            if user is None:
                logger.error('the username for technical identity %s is taken by another account', grant.identity_id)
                raise not_authenticated from None
    # `disabled` is this gateway's own kill switch (app/cli.py disable-user).
    if user.kind != 'technical' or user.disabled:
        raise not_authenticated
    user.technical = grant
    return user


def _authenticate_technical_identity(request: Request, db: Session, raw_token: str) -> User:
    # ratelimit.py imports this module.
    from app.core.ratelimit import enforce_unknown_technical_token_limit

    try:
        grant = resolve_technical_identity(raw_token, lambda: enforce_unknown_technical_token_limit(request))
    except TechnicalIdentityRejected:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated') from None
    except TechnicalIdentityUnavailable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='Identity authority unavailable'
        ) from None
    user = _technical_user(db, grant)
    start_technical_call(request, caller=grant.identity_id)
    return user


def authorize_technical_route(request: Request, user: User) -> None:
    """403 for a technical identity on a route outside
    `TECHNICAL_ROUTE_SCOPES` or without the scope it needs. A person passes:
    their rights are checked by `refresh_credential_user` and the routes."""
    if user.kind == 'user':
        return
    if user.technical is None:
        # Never loaded through its own token: there are no rights to check.
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')
    key = route_key(request)
    if key not in TECHNICAL_ROUTE_SCOPES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail='not available for technical identities'
        )
    required = TECHNICAL_ROUTE_SCOPES[key]
    if required is not None and required not in user.technical.scopes:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='scope not granted')


def authorize_technical_bot(
    request: Request, user: User, bot_id: str, collections: list[str] | None = None
) -> None:
    """403 for a technical identity whose grant does not name `bot_id`. Chat
    routes call this before anything is stored. `collections` is the turn's
    own filter; the turn can reach at most the granted ones among them (only
    recorded here, Weave-Runtime enforces it)."""
    grant = user.technical
    if grant is None:
        return
    note_technical_call(
        request,
        bot=bot_id,
        collections=[slug for slug in grant.allowed_collections if collections is None or slug in collections],
    )
    if bot_id not in grant.allowed_bots:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='bot not available')


def get_credential_user(
    request: Request,
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User:
    """FastAPI dependency: the User a valid Bearer token OR a valid session
    cookie belongs to (in that order -- see module docstring), with every
    LOCAL check already applied (unknown/expired credential, disabled
    user -> 401) but WITHOUT the Weave-Ingest identity refresh.

    Split out of `get_current_user` so app/core/ratelimit.py can charge the
    per-user budget BEFORE that refresh: the refresh is an outbound HTTP
    call to Weave-Ingest on every request, and running it ahead of the rate
    limit let a throttled caller still push its full request volume through
    to Weave-Ingest. The user returned here is not yet authorised for
    anything -- team/admin may be stale, and the Ingest account may be
    gone -- so every caller must pass it through `refresh_credential_user`
    before using it.

    A well-formed `Authorization: Bearer <token>` header, when present, is
    tried first and any failure there (unknown token, expired token,
    disabled user) raises immediately, WITHOUT falling back to the cookie
    -- a caller presenting a bearer credential is never silently
    re-authenticated a different way. A missing or non-Bearer-shaped
    header (nothing at all, `Basic ...`, an empty value) falls through to
    `_authenticate_session_cookie` instead of raising here directly, so a
    browser request with no `Authorization` header at all still gets a
    chance to authenticate via its session cookie.

    A bearer token starting with `wti_` is a technical identity and only
    ever checked as one. The user returned for it carries its grant in
    `technical`; `authorize_technical_route` must run before it is used.
    """
    if authorization and authorization.startswith(_BEARER_PREFIX):
        raw_token = authorization[len(_BEARER_PREFIX):]
        if raw_token.startswith(TECHNICAL_TOKEN_PREFIX):
            user = _authenticate_technical_identity(request, db, raw_token)
        else:
            user = resolve_api_token(db, raw_token, refresh=False)
            if user is None:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')
    else:
        user = _authenticate_session_cookie(request, db)

    # Hand the connection that loaded the user back to the pool, here and not in
    # the next dependency: FastAPI runs each one as a job of its own, and a
    # request waiting for a worker thread with a connection in its hand blocks
    # the threads that wait for one, until the pool's timeout. Nothing is
    # pending, so this writes nothing, and `expire_on_commit=False` keeps `user`
    # usable.
    db.commit()
    return user


def refresh_credential_user(db: Session, user: User) -> User:
    """Second half of authentication for a `get_credential_user` result:
    re-read team/admin/locale from Weave-Ingest (per request, so a change
    there takes effect immediately) and reject an account Weave-Ingest no
    longer knows -- or a direct-OIDC account next to the Ingest handoff --
    with the same generic 401; then reject a non-admin without any
    knowledge-space grant with 403 (`has_knowledge_access`). Nothing to do
    for a technical identity: its rights came with the introspection, and
    one without any space may still call what its scopes allow."""
    if user.kind != 'user':
        if user.technical is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')
        return user
    refreshed = _refresh_ingest_identity(db, user)
    if refreshed is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')
    # Authenticated but not authorised for anything: a non-admin without a
    # single knowledge-space grant is turned away on every route behind this
    # dependency -- chat UI session and personal API token alike. 403, not
    # 401, so the chat UI can tell "no access" from "log in again".
    if not has_knowledge_access(refreshed):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=NO_KNOWLEDGE_ACCESS_DETAIL)
    return refreshed


def get_current_user(
    request: Request,
    user: User = Depends(get_credential_user),
    db: Session = Depends(get_db),
) -> User:
    """FastAPI dependency: resolve and return the fully authenticated User
    for a valid Bearer token OR a valid session cookie --
    `get_credential_user` (see there for the credential order) followed by
    `authorize_technical_route` and `refresh_credential_user`. Rate-limited routes use
    app/core/ratelimit.py's `enforce_rate_limit` instead, which runs the
    same steps with the limit check after the first.
    """
    authorize_technical_route(request, user)
    return refresh_credential_user(db, user)


def require_introspection_service_token(authorization: str | None = Header(default=None)) -> None:
    """FastAPI dependency enforcing `Authorization: Bearer
    <INTROSPECTION_SERVICE_TOKEN>` on POST /internal/tokens/introspect
    (app/api/internal.py). Mirrors Weave-Retrieval's own
    `require_service_token` (that service's app/core/auth.py) bit-for-bit:

    1. An unconfigured (empty) `settings.introspection_service_token` is
       refused with 503, never treated as "auth disabled" -- falling
       through to the comparison below would let
       `hmac.compare_digest('', '')` succeed for a caller that also sends
       an empty bearer token, silently turning a deployment misconfiguration
       into an open endpoint.
    2. A missing or non-Bearer `Authorization` header -> 401.
    3. A Bearer token that doesn't match, compared with
       `hmac.compare_digest` (constant-time, so response latency can't be
       used to brute-force the token byte-by-byte) -> 401.

    This is a SEPARATE secret from any end-user Personal-API-Token above --
    `get_current_user`/`resolve_api_token` are never consulted here, so a
    valid Personal-API-Token is just an arbitrary wrong string as far as
    this check is concerned and gets the same 401 as any other mismatch.
    This endpoint hands back OTHER users' identity information; a
    Personal-API-Token has no business unlocking that.
    """
    if not settings.introspection_service_token:
        logger.error('INTROSPECTION_SERVICE_TOKEN is not configured; refusing all introspection requests')
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='introspection service token not configured',
        )

    if not authorization or not authorization.startswith(_BEARER_PREFIX):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='missing or malformed bearer token')

    provided = authorization[len(_BEARER_PREFIX):]
    # Bytes, not str: compare_digest raises TypeError on non-ASCII str
    # input, which would surface as a 500 instead of this 401.
    if not hmac.compare_digest(provided.encode(), settings.introspection_service_token.encode()):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='invalid service token')
