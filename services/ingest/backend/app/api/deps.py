"""Auth enforcement dependencies: session lookup, admin gating, and the CSRF
Origin check. Kept separate from app/api/auth.py (which owns the endpoints
that issue/consume these) so the main job/folder router in app/api/routes.py
can depend on `get_current_user`/`origin_guard` without importing the whole
auth endpoint module.
"""

import hmac
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database.session import get_db
from app.models.models import ApiToken
from app.models.models import Session as SessionModel
from app.models.models import User, UserRole
from app.services.collection_access import has_explicit_grant, mark_api_token_request
from app.services.security import hash_session_token

SESSION_COOKIE_NAME = 'weave_ingest_session'

# Sliding 7d expiry, touched at most once/hour (no DB write on every single
# request); absolute cap of 30d from session creation regardless of activity.
SESSION_TOUCH_THRESHOLD = timedelta(hours=1)
SESSION_SLIDING_WINDOW = timedelta(days=7)
SESSION_ABSOLUTE_CAP = timedelta(days=30)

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
    if user is None or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')

    if api_token.last_used_at is None or now - _aware_utc(api_token.last_used_at) > API_TOKEN_TOUCH_THRESHOLD:
        api_token.last_used_at = now
        db.commit()

    # Marked after the commit above: closes "Nur im Chat" spaces to this
    # request (app/services/collection_access.py's collection_role()).
    mark_api_token_request(user)
    return user


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    """Bearer token -> cookie/session lookup, in that order.

    An `Authorization: Bearer <token>` header, when present, is
    authenticated against api_tokens and the cookie path is skipped
    entirely -- a caller presenting a bearer credential never falls back to
    (or is confused with) a browser session. Absent that header, this is the
    original cookie -> session lookup, with sliding-expiry touch and lazy
    expiry deletion. Raises 401 if there's no session, it's expired, or the
    user behind it has been deactivated -- never distinguishes which for the
    caller.
    """
    auth_header = request.headers.get('authorization') or ''
    scheme, _, bearer_token = auth_header.partition(' ')
    if scheme.lower() == 'bearer' and bearer_token.strip():
        return _authenticate_api_token(db, bearer_token.strip())

    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')

    token_hash = hash_session_token(token)
    session = db.scalar(select(SessionModel).where(SessionModel.token_hash == token_hash))
    if session is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')

    now = datetime.now(timezone.utc)
    if _aware_utc(session.expires_at) <= now:
        # Lazy delete: this row is expired and can never become valid again.
        db.delete(session)
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Session expired')

    user = db.get(User, session.user_id)
    if user is None or not user.is_active:
        db.delete(session)
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')

    if now - _aware_utc(session.last_seen_at) > SESSION_TOUCH_THRESHOLD:
        session.last_seen_at = now
        session.expires_at = min(now + SESSION_SLIDING_WINDOW, _aware_utc(session.created_at) + SESSION_ABSOLUTE_CAP)
        db.commit()

    return user


# 403 detail for a browser session of a non-admin without any knowledge-space
# grant; the portal shows its "no access" screen on `knowledge_access: false`
# from GET /auth/me instead of relying on this string.
NO_KNOWLEDGE_ACCESS_DETAIL = 'No knowledge space access'


def require_knowledge_access(
    request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> User:
    """`get_current_user` plus the portal access gate: a browser session of
    a non-admin who holds no explicit grant on any knowledge space
    (`has_explicit_grant`; a public space alone is not enough) gets 403 on
    every portal router. Personal API tokens (`Authorization: Bearer pd_...`)
    are deliberately left as they are -- the gate is about the portal UI;
    Weave-API applies the same rule to chat sessions and chat API keys.
    /auth/* stays on plain `get_current_user`, so such a user can still see
    who they are (and that they have no access) and log out."""
    scheme, _, token = (request.headers.get('authorization') or '').partition(' ')
    if scheme.lower() == 'bearer' and token.strip():
        return user
    if not has_explicit_grant(db, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=NO_KNOWLEDGE_ACCESS_DETAIL)
    return user


def get_knowledge_reader(request: Request, db: Session = Depends(get_db)) -> User | None:
    scheme, _, token = (request.headers.get('authorization') or '').partition(' ')
    expected = settings.knowledge_ingest_api_token
    if expected and scheme.lower() == 'bearer' and hmac.compare_digest(token.strip().encode(), expected.encode()):
        return None
    return get_current_user(request, db)


def require_service_token(request: Request) -> None:
    """Service-to-service only: the same bearer credential
    `get_knowledge_reader` accepts (settings.knowledge_ingest_api_token),
    but WITHOUT its fallback to a user session or API token -- for
    endpoints only Weave services may call (POST /api/v1/quality/signals,
    app/api/review_tasks.py). Fail closed like
    technical_identities.py's `_require_tools_introspection_token`: 503
    when the token is unset (never an empty-string match), 401 for any
    other credential, compared in constant time."""
    expected = settings.knowledge_ingest_api_token
    if not expected:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='service misconfigured')
    scheme, _, token = (request.headers.get('authorization') or '').partition(' ')
    token = token.strip()
    if scheme.lower() != 'bearer' or not token or not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='invalid service token')


def require_knowledge_registry_reader(user: User | None = Depends(get_knowledge_reader)) -> User | None:
    if user is not None and user.role != UserRole.ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Admin privileges required')
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != UserRole.ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Admin privileges required')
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

    if request.cookies.get(SESSION_COOKIE_NAME):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Origin not allowed')
