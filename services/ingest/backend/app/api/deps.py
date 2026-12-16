"""Auth enforcement dependencies: session lookup, admin gating, and the CSRF
Origin check. Kept separate from app/api/auth.py (which owns the endpoints
that issue/consume these) so the main job/folder router in app/api/routes.py
can depend on `get_current_user`/`origin_guard` without importing the whole
auth endpoint module.
"""

import hmac
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.technical_audit import start_technical_call
from app.database.session import get_db
from app.models.models import ApiToken
from app.models.models import Session as SessionModel
from app.models.models import User, UserRole
from app.services import technical_identity
from app.services.collection_access import has_explicit_grant, mark_api_token_request
from app.services.security import hash_session_token

logger = logging.getLogger(__name__)


def https_deployment() -> bool:
    """Whether this deployment is served over https, decided ONLY by
    configuration (PUBLIC_API_URL), never per request."""
    return settings.public_api_url.lower().startswith('https://')


def session_cookie_name() -> str:
    """The session cookie's name. An https deployment uses the `__Host-`
    prefix, so the browser only accepts it Secure, for Path=/ and without
    Domain -- a sibling subdomain or a plain-http response cannot plant or
    shadow it. Unprefixed only for plain-HTTP dev."""
    return '__Host-weave_ingest_session' if https_deployment() else 'weave_ingest_session'


# A session lives a fixed 12 hours from the
# login that created it, whatever the activity -- then the person signs in
# again, and for an OIDC account the identity provider decides afresh.
# last_seen_at is touched at most once an hour (no DB write per request).
SESSION_TOUCH_THRESHOLD = timedelta(hours=1)
SESSION_LIFETIME = timedelta(hours=12)
# An OIDC account's credentials (session, personal API token, the chat's
# identity refresh) are only honoured within this window after its last
# successful login at the identity provider (`User.oidc_validated_at`): a
# person locked or removed there loses every access within it.
IDENTITY_REVALIDATION_WINDOW = SESSION_LIFETIME

# Bearer API tokens touch last_used_at at most this often, to bound write
# volume for a token used on every request of a hot script/integration.
API_TOKEN_TOUCH_THRESHOLD = timedelta(seconds=60)

_STATE_CHANGING_METHODS = frozenset({'POST', 'PUT', 'PATCH', 'DELETE'})


def _aware_utc(value: datetime) -> datetime:
    """sqlite has no real tz-aware storage: DateTime(timezone=True) columns
    round-trip as naive datetimes on that dialect (every write in this
    codebase uses datetime.now(timezone.utc), so naive values here are
    always implicitly UTC). Attach tzinfo before doing python-side
    arithmetic against datetime.now(timezone.utc), or the subtraction below
    raises TypeError. No-op on postgres, which already returns aware
    datetimes for these columns.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


# Public alias: app/api/auth.py needs the same naive->UTC normalisation for
# the login-lockout timestamps (same convention as security.py's
# is_trusted_proxy_peer).
aware_utc = _aware_utc


def identity_is_current(user: User, now: datetime | None = None) -> bool:
    """Whether `user` may act at all right now: active, and -- for an
    account linked to an identity provider -- confirmed by that provider
    within IDENTITY_REVALIDATION_WINDOW. Never-validated OIDC accounts
    (NULL, e.g. right after the upgrade) are not current until their next
    OIDC login."""
    if not user.is_active:
        return False
    if user.oidc_subject is None:
        return True
    if user.oidc_validated_at is None:
        return False
    now = now or datetime.now(timezone.utc)
    return now - _aware_utc(user.oidc_validated_at) <= IDENTITY_REVALIDATION_WINDOW


def _authenticate_api_token(db: Session, raw_token: str) -> User:
    """sha256 lookup against api_tokens, the bearer counterpart of the
    cookie session lookup below. Raises the exact same 401 'Not
    authenticated' for every failure mode (unknown/expired token, inactive
    user) -- never distinguishes which for the caller, same discipline as
    the cookie path."""
    token_hash = hash_session_token(raw_token)
    api_token = db.scalar(select(ApiToken).where(ApiToken.token_hash == token_hash))
    if api_token is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')

    now = datetime.now(timezone.utc)
    if api_token.expires_at is not None and _aware_utc(api_token.expires_at) <= now:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')

    user = db.get(User, api_token.user_id)
    if user is None or not identity_is_current(user, now):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')

    if api_token.last_used_at is None or now - _aware_utc(api_token.last_used_at) > API_TOKEN_TOUCH_THRESHOLD:
        api_token.last_used_at = now
        db.commit()

    # Marked after the commit above: closes "Nur im Chat" spaces to this
    # request (app/services/collection_access.py's collection_role()).
    mark_api_token_request(user)
    return user


# The only routes a technical identity (`wti_` token) may call, by method and
# route template, with the scopes of which ANY one suffices. Everything else
# answers 403 -- a new route is closed to it until somebody adds it here.
# Releasing, editing, deleting and (re)starting stay with people: that is the
# review workflow. Spaces and jobs are narrowed to the identity's grant by
# app/services/collection_access.py, like any other caller's.
_READ = frozenset({'documents:read'})
_WRITE = frozenset({'documents:write'})
_READ_OR_WRITE = _READ | _WRITE
TECHNICAL_IDENTITY_ROUTES: dict[tuple[str, str], frozenset[str]] = {
    # An upload needs the space's id and its job's progress.
    ('GET', '/api/v1/collections'): _READ_OR_WRITE,
    ('GET', '/api/v1/collections/{collection_id}'): _READ_OR_WRITE,
    ('GET', '/api/v1/jobs/{job_id}'): _READ_OR_WRITE,
    ('GET', '/api/v1/portal/indexing-status'): _READ_OR_WRITE,
    ('GET', '/api/v1/jobs'): _READ,
    ('GET', '/api/v1/jobs/{job_id}/versions'): _READ,
    ('GET', '/api/v1/jobs/{job_id}/download'): _READ,
    ('GET', '/api/v1/jobs/{job_id}/preview'): _READ,
    ('GET', '/api/v1/portal/documents'): _READ,
    ('GET', '/api/v1/portal/documents/{job_id}'): _READ,
    ('GET', '/api/v1/portal/releases/{release_id}/download'): _READ,
    ('GET', '/api/v1/portal/releases/{release_id}/artifacts/{filename}'): _READ,
    ('POST', '/api/v1/collections/{collection_id}/upload'): _WRITE,
    ('POST', '/api/v1/portal/documents/{job_id}/reindex'): _WRITE,
    ('POST', '/api/v1/portal/collections/{collection_id}/reindex'): _WRITE,
}


def _authenticate_technical_identity(request: Request, db: Session, raw_token: str) -> User:
    """A `wti_` token on the document APIs: the same verification as the
    introspection endpoint, then the route allowlist above. Returns a
    transient User without a row in `users` (app/services/
    technical_identity.py). An identity that requires a client certificate
    is refused, since nothing in front of this service verifies one.

    Denials are only logged, not written to technical_identity_audit: a
    client that keeps retrying a revoked token must not fill that table."""
    # The template, never the raw path. Missing (no match) = not listed.
    template = getattr(request.scope.get('route'), 'path', None)
    identity = technical_identity.find_by_token(db, raw_token)
    if identity is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')
    reasons = technical_identity.denial_reasons(identity, token_presented=True)
    if reasons is not None:
        logger.warning(
            'technical identity %s denied on the document api: %s',
            identity.id, ', '.join(reason for reason, failed in reasons.items() if failed),
        )
        start_technical_call(request, caller=identity.id, template=template, collections=[])
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')

    technical_identity.touch_last_used(db, identity)
    user = technical_identity.transient_user(db, identity)
    grant = technical_identity.technical_grant(user)
    required = TECHNICAL_IDENTITY_ROUTES.get((request.method, template))
    start_technical_call(
        request, caller=grant.identity_id, template=template, collections=sorted(grant.collections)
    )
    if required is None or required.isdisjoint(grant.scopes):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='not available for technical identities' if required is None else 'scope not granted',
        )
    return user


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    """Bearer token -> cookie/session lookup, in that order.

    An `Authorization: Bearer <token>` header, when present, is
    authenticated against api_tokens and the cookie path is skipped
    entirely -- a caller presenting a bearer credential never falls back to
    (or is confused with) a browser session. A `wti_` token is a technical
    identity and reaches only the routes in TECHNICAL_IDENTITY_ROUTES.
    Absent that header, this is the
    original cookie -> session lookup, with sliding-expiry touch and lazy
    expiry deletion. Raises 401 if there's no session, it's expired, or the
    user behind it has been deactivated -- never distinguishes which for the
    caller.
    """
    auth_header = request.headers.get('authorization') or ''
    scheme, _, bearer_token = auth_header.partition(' ')
    if scheme.lower() == 'bearer' and bearer_token.strip():
        if bearer_token.strip().startswith(technical_identity.TOKEN_PREFIX):
            return _authenticate_technical_identity(request, db, bearer_token.strip())
        return _authenticate_api_token(db, bearer_token.strip())

    token = request.cookies.get(session_cookie_name())
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')

    token_hash = hash_session_token(token)
    session = db.scalar(select(SessionModel).where(SessionModel.token_hash == token_hash))
    if session is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')

    now = datetime.now(timezone.utc)
    # The lifetime is checked against created_at too, so a session issued
    # under the former 7/30-day rule ends with the upgrade (hard cut).
    if _aware_utc(session.expires_at) <= now or _aware_utc(session.created_at) + SESSION_LIFETIME <= now:
        # Lazy delete: this row is expired and can never become valid again.
        db.delete(session)
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Session expired')

    user = db.get(User, session.user_id)
    if user is None or not identity_is_current(user, now):
        db.delete(session)
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')

    if now - _aware_utc(session.last_seen_at) > SESSION_TOUCH_THRESHOLD:
        session.last_seen_at = now
        db.commit()

    return user


# 403 detail for a browser session of a non-admin without any knowledge-space
# grant; the portal shows its "no access" screen on `knowledge_access: false`
# from GET /auth/me instead of relying on this string.
NO_KNOWLEDGE_ACCESS_DETAIL = 'No knowledge space access'


def require_knowledge_access(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> User:
    """`get_current_user` plus the portal access gate: a non-admin who holds
    no explicit grant on any knowledge space (`has_explicit_grant`; a public
    space alone is not enough) gets 403 on every portal router -- with a
    browser session and with a personal API token alike (no bearer
    exception). Weave-API applies the same rule to chat sessions
    and chat API keys. /auth/* stays on plain `get_current_user`, so such a
    user can still see who they are (and that they have no access) and log
    out."""
    if not has_explicit_grant(db, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=NO_KNOWLEDGE_ACCESS_DETAIL)
    return user


# Service-to-service bearer tokens: one static
# token per calling service, each accepted only on the routes that caller
# needs (contracts/technical-identities.md, "Dienst-Token-Matrix"). Caller ->
# the setting holding its token here.
_SERVICE_TOKENS = {
    'runtime': 'chat_config_service_token',  # CHAT_CONFIG_SERVICE_TOKEN
    'knowledge': 'knowledge_ingest_api_token',  # KNOWLEDGE_INGEST_API_TOKEN
    'api': 'api_ingest_token',  # API_INGEST_TOKEN
    'retrieval': 'retrieval_ingest_token',  # RETRIEVAL_INGEST_TOKEN
    'tools': 'tools_introspection_token',  # TOOLS_INTROSPECTION_TOKEN
}


def _bearer(request: Request) -> str:
    scheme, _, token = (request.headers.get('authorization') or '').partition(' ')
    return token.strip() if scheme.lower() == 'bearer' else ''


def _matches(token: str, expected: str) -> bool:
    return bool(token and expected) and hmac.compare_digest(token.encode(), expected.encode())


def require_service_caller(*callers: str):
    """Service-to-service only: the bearer must be the token of one of
    `callers`, never a user session or API token. Fail closed like
    technical_identities.py's `_require_tools_introspection_token`: an
    unset token never matches (no empty-string match), 503 while none of
    these callers' tokens is set, 401 for any other credential, compared in
    constant time. One caller's missing token never locks out another."""
    names = tuple(_SERVICE_TOKENS[caller] for caller in callers)

    def require(request: Request) -> None:
        expected = [getattr(settings, name) for name in names]
        if not any(expected):
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='service misconfigured')
        token = _bearer(request)
        matched = False
        for value in expected:
            matched |= _matches(token, value)
        if not matched:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='invalid service token')

    return require


def _service_or_user_reader(caller: str):
    """The token of `caller` reads as the service (None); anything else
    falls through to a user session or personal API token."""
    name = _SERVICE_TOKENS[caller]

    def reader(request: Request, db: Session = Depends(get_db)) -> User | None:
        if _matches(_bearer(request), getattr(settings, name)):
            return None
        return get_current_user(request, db)

    return reader


# Weave-Knowledge: collection registry and release markdown download.
get_knowledge_reader = _service_or_user_reader('knowledge')
# Weave-API: released document images on a chat user's behalf.
get_api_artifact_reader = _service_or_user_reader('api')


def require_knowledge_registry_reader(user: User | None = Depends(get_knowledge_reader)) -> User | None:
    if user is not None and user.role != UserRole.ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Admin privileges required')
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != UserRole.ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Admin privileges required')
    return user


def require_session_admin(request: Request, user: User = Depends(require_admin)) -> User:
    """Identity and credential administration (users, passwords, teams,
    identity providers, technical identities): an admin with a browser
    session only. A personal API token -- which may not mint tokens itself
    -- must not be able to do so indirectly, e.g. by resetting a password
    or issuing a technical identity."""
    if _bearer(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail='API tokens cannot administer identities; use a browser session'
        )
    return user


BOT_ADMIN_ROLES = frozenset({UserRole.ADMIN, UserRole.BOT_ADMIN})


def require_bot_admin(user: User = Depends(get_current_user)) -> User:
    """Admins and bot admins: the managed-bot surface and what it reads."""
    if user.role not in BOT_ADMIN_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Bot admin privileges required')
    return user


def origin_guard(request: Request) -> None:
    """CSRF defense-in-depth on top of SameSite=Lax: reject any
    state-changing request whose Origin (or, absent that, Referer) is not in
    our configured frontend list. Applied to the PUBLIC auth POSTs too
    (login/setup/OIDC) -- not just authenticated routes -- since those are
    exactly what a cross-site form/fetch would try to forge.

    When NEITHER header is present the decision hangs on the session cookie:
    browsers always send Origin on a cross-origin POST, so a cookie-carrying
    request without one did not come from a page of ours and is rejected. A
    bearer-token client (script, integration) sends no cookie and is
    unaffected -- it could not be a CSRF victim in the first place.
    """
    if request.method not in _STATE_CHANGING_METHODS:
        return

    origin = request.headers.get('origin')
    if origin:
        if origin not in settings.cors_origins:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Origin not allowed')
        return

    referer = request.headers.get('referer')
    if referer:
        referer_origin = urlsplit(referer)
        if f'{referer_origin.scheme}://{referer_origin.netloc}' not in settings.cors_origins:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Origin not allowed')
        return

    if request.cookies.get(session_cookie_name()):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Origin not allowed')
