"""Auth endpoints: setup, local login/logout, session introspection, public
OIDC provider list + authorize/callback, and the /auth/admin/* management
surface (users, teams, providers, ownerless-job claiming).

Three routers, matching the enforcement architecture in the auth design
doc:
  - `router_public`      -- no session required (setup, login, provider
                             discovery, OIDC redirect dance). Still runs
                             `origin_guard` at the router level so the CSRF
                             check covers these state-changing POSTs too.
  - `router_authenticated` -- requires a valid session (logout, me).
  - `router_admin`        -- requires an admin session, enforced at the
                             router level (not per-endpoint) via
                             `dependencies=[Depends(require_admin)]`.
"""

import hmac
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urljoin, urlsplit
from uuid import UUID

from authlib.common.security import generate_token
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy import and_, delete, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import (
    NO_KNOWLEDGE_ACCESS_DETAIL,
    SESSION_LIFETIME,
    aware_utc,
    get_current_user,
    https_deployment,
    identity_is_current,
    origin_guard,
    require_admin,
    require_bot_admin,
    require_session_admin,
    session_cookie_name,
)
from app.core.config import settings
from app.database.session import get_db
from app.models.models import (
    ApiToken,
    AuthProvider,
    BotGrant,
    BotRole,
    Collection,
    CollectionGrant,
    CollectionRole,
    Job,
    ManagedBot,
    LoginHandoffCode,
    Session as SessionModel,
    Team,
    User,
    UserRole,
    user_teams,
    VlConnection,
    WorkerLogEntry,
)
from app.schemas.auth import (
    AdminUserCreateRequest,
    AdminUserListResponse,
    AdminUserUpdateRequest,
    ApiTokenCreateRequest,
    ApiTokenCreateResponse,
    ApiTokenListResponse,
    ApiTokenResponse,
    ClaimOwnerlessRequest,
    HandoffExchangeRequest,
    HandoffExchangeResponse,
    ClaimOwnerlessResponse,
    LocaleUpdateRequest,
    LoginRequest,
    MeUpdateRequest,
    ProviderAdminResponse,
    ProviderCreateRequest,
    ProviderListResponse,
    ProviderPublic,
    ProviderTestResponse,
    ProviderUpdateRequest,
    ProvidersPublicResponse,
    SetupRequest,
    OwnedItem,
    TeamCreateRequest,
    TeamListResponse,
    TeamResponse,
    TeamUpdateRequest,
    TeamUsageItem,
    TeamUsageResponse,
    UserOwnershipResponse,
    UserResponse,
    VlConnectionAdminListResponse,
    VlConnectionAdminResponse,
    VlConnectionCreateRequest,
    VlConnectionTestResponse,
    VlConnectionUpdateRequest,
    WorkerLogEntryResponse,
    WorkerLogLevel,
    WorkerLogListResponse,
)
from app.services import paddle_service
from app.services.collection_access import has_explicit_grant, team_grant_collection_slugs
from app.services.oidc import (
    OIDCError,
    exchange_code_for_tokens,
    fetch_jwks,
    fetch_userinfo,
    get_discovery_document,
    token_kid,
    validate_id_token,
)
from app.services.security import (
    decrypt_client_secret,
    decrypt_vl_api_key,
    encrypt_client_secret,
    encrypt_vl_api_key,
    DUMMY_PASSWORD_HASH,
    enforce_rate_limit,
    generate_session_token,
    hash_password,
    hash_session_token,
    is_trusted_proxy_peer,
    sign_value,
    unsign_value,
    verify_password,
)
from app.workers import publication_tasks

logger = logging.getLogger(__name__)

router_public = APIRouter(prefix='/api/v1/auth', tags=['auth'], dependencies=[Depends(origin_guard)])
router_authenticated = APIRouter(
    prefix='/api/v1/auth', tags=['auth'], dependencies=[Depends(get_current_user), Depends(origin_guard)]
)
# Identity administration: browser session of an admin only.
router_admin = APIRouter(
    prefix='/api/v1/auth/admin', tags=['auth-admin'], dependencies=[Depends(require_session_admin), Depends(origin_guard)]
)
# Read-only lists the bot editor needs (team grants); bot admins may see them too.
router_bot_admin = APIRouter(
    prefix='/api/v1/auth/admin', tags=['auth-admin'], dependencies=[Depends(require_bot_admin), Depends(origin_guard)]
)

# Fixed bigint constant (NOT python hash(), which is salted per-process and
# would defeat the whole point of a shared lock key across replicas).
# Arbitrary -- just needs to be the same constant everywhere this runs.
_SETUP_ADVISORY_LOCK_KEY = 918273645

# A fixed, valid bcrypt digest of a random string nobody knows. Used to spend
# the same ~bcrypt time on logins for unknown/OIDC-only accounts as for real
# ones, closing the username-enumeration timing side-channel. Re-exported via
# app.services.security so the job-password check can use the same constant
# without importing this endpoint module.
_DUMMY_PASSWORD_HASH = DUMMY_PASSWORD_HASH

# --- Per-account login throttling -------------------------------------------
#
# The general rate limiter (enforce_rate_limit) caps REQUESTS per client; it
# does nothing about one attacker grinding a single known username from many
# addresses, and it deliberately fails open when Redis is unavailable. These
# thresholds cap FAILED ATTEMPTS per account and live in the database, so the
# brake also holds during a Redis outage.
#
# Deliberately not keyed by IP: behind NAT or a reverse proxy every member
# shares one address, and an IP-scoped account lock would let one person's
# typos lock out everyone else.
_LOGIN_MAX_FAILED_ATTEMPTS = 10
_LOGIN_FAILURE_WINDOW = timedelta(minutes=15)
_LOGIN_LOCKOUT_DURATION = timedelta(minutes=15)

_OIDC_STATE_TTL = timedelta(minutes=10)
_OIDC_STATE_COOKIE_PATH = '/api/v1/auth/oidc'


def _oidc_state_cookie_name() -> str:
    # Path-scoped, so `__Host-` is not possible; `__Secure-` still makes the
    # browser refuse it from a plain-http response. Decided by
    # configuration only, like the session cookie's name.
    return '__Secure-weave_ingest_oidc_state' if https_deployment() else 'weave_ingest_oidc_state'

_RETURN_TO_MAX_LENGTH = 2048
# Placeholder origin used only to resolve a relative path; never navigated to.
_RETURN_TO_BASE = 'http://return-to.invalid'


def _safe_return_to(value: str | None) -> str | None:
    """A post-login target as a same-origin `path?query#fragment`, or None.

    Same rule as the frontend's `safeReturnTo` (lib/return-to.ts): it must
    start with `/` and resolve against a dummy origin without changing that
    origin. Backslashes and ASCII control characters are rejected outright,
    because browsers read `/\\evil.com` or `/<tab>/evil.com` as another host
    while `urlsplit` does not."""
    if not value or len(value) > _RETURN_TO_MAX_LENGTH or not value.startswith('/') or '\\' in value:
        return None
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        return None
    parsed = urlsplit(urljoin(f'{_RETURN_TO_BASE}/', value))
    # A path that normalises to a leading `//` (`////evil.com`) would be read
    # as another host wherever it is used without an origin in front.
    if f'{parsed.scheme}://{parsed.netloc}' != _RETURN_TO_BASE or parsed.path.startswith('//'):
        return None
    query = f'?{parsed.query}' if parsed.query else ''
    fragment = f'#{parsed.fragment}' if parsed.fragment else ''
    return f'{parsed.path or "/"}{query}{fragment}'


# --- shared helpers -----------------------------------------------------------

def _is_https_request(request: Request) -> bool:
    # X-Forwarded-Proto is only honoured when the direct TCP peer is a
    # configured trusted proxy -- otherwise a client on a plain-HTTP
    # connection could set the header itself and make us mark the session
    # cookie Secure (same header-trust class as _client_id_from_request).
    # A deployment whose PUBLIC_API_URL is https always sets Secure
    #Behind a TLS proxy that is not (yet) in
    # TRUSTED_PROXY_IPS the request itself only looks like plain http.
    if https_deployment():
        return True
    peer_ip = request.client.host if request.client and request.client.host else None
    if is_trusted_proxy_peer(peer_ip) and request.headers.get('x-forwarded-proto', '').lower() == 'https':
        return True
    return request.url.scheme == 'https'


def _set_session_cookie(response: Response, token: str, request: Request) -> None:
    response.set_cookie(
        key=session_cookie_name(),
        value=token,
        httponly=True,
        samesite='lax',
        secure=_is_https_request(request),
        path='/',
        max_age=int(SESSION_LIFETIME.total_seconds()),
    )


def _clear_session_cookie(response: Response) -> None:
    # Same attributes as the setter: browsers refuse a `__Host-` deletion
    # that is not Secure.
    response.delete_cookie(key=session_cookie_name(), path='/', secure=https_deployment(), httponly=True, samesite='lax')


def _create_session(db: Session, request: Request, response: Response, user: User) -> None:
    token = generate_session_token()
    now = datetime.now(timezone.utc)
    session = SessionModel(
        token_hash=hash_session_token(token),
        user_id=user.id,
        created_at=now,
        last_seen_at=now,
        expires_at=now + SESSION_LIFETIME,
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get('user-agent'),
    )
    db.add(session)
    db.commit()
    _set_session_cookie(response, token, request)


def _user_response(user: User, db: Session) -> UserResponse:
    roles = dict(db.execute(select(user_teams.c.team_id, user_teams.c.role).where(user_teams.c.user_id == user.id)).all())
    # Primary-team assignments created by older versions remain memberships.
    # Never replace an explicit reader role with the legacy member default.
    if user.team_id:
        roles.setdefault(user.team_id, 'member')
    return UserResponse(
        id=user.id,
        username=user.username,
        email=user.email,
        role=user.role,
        team_id=user.team_id,
        team_ids=list(roles),
        team_roles=roles,
        is_active=user.is_active,
        oidc_provider_id=user.oidc_provider_id,
        oidc_provider_missing=user.oidc_subject is not None and user.oidc_provider_id is None,
        oidc_assignment_pending=user.oidc_assignment_pending,
        role_from_oidc=user.role_from_oidc,
        created_at=user.created_at,
        locale=user.locale,
        advanced_options_enabled=user.advanced_options_enabled,
    )


def _team_response(team: Team) -> TeamResponse:
    return TeamResponse(
        id=team.id, name=team.name, created_at=team.created_at,
        oidc_provider_id=team.oidc_provider_id, oidc_group=team.oidc_group,
    )


def _provider_response(provider: AuthProvider) -> ProviderAdminResponse:
    return ProviderAdminResponse(
        id=provider.id,
        slug=provider.slug,
        display_name=provider.display_name,
        issuer_url=provider.issuer_url,
        client_id=provider.client_id,
        client_secret_set=bool(provider.client_secret_encrypted),
        enabled=provider.enabled,
        scopes=provider.scopes,
        use_email_as_username=provider.use_email_as_username,
        sync_groups=provider.sync_groups,
        groups_claim=provider.groups_claim,
        admin_group=provider.admin_group,
        bot_admin_group=provider.bot_admin_group,
        access_group=provider.access_group,
        access_denied_message=provider.access_denied_message,
        created_at=provider.created_at,
        updated_at=provider.updated_at,
    )


def _count_active_admins(
    db: Session, *, exclude_user_id: str | None = None, exclude_provider_id: str | None = None
) -> int:
    query = (
        select(func.count()).select_from(User).outerjoin(AuthProvider, AuthProvider.id == User.oidc_provider_id)
        .where(
            User.role == UserRole.ADMIN, User.is_active.is_(True),
            or_(
                and_(User.oidc_subject.is_(None), User.password_hash.is_not(None)),
                and_(AuthProvider.enabled.is_(True), User.oidc_validated_at.is_not(None)),
            ),
        )
    )
    if exclude_user_id:
        query = query.where(User.id != exclude_user_id)
    if exclude_provider_id:
        query = query.where(or_(AuthProvider.id.is_(None), AuthProvider.id != exclude_provider_id))
    return db.scalar(query) or 0


def _require_admin_without_provider(db: Session, provider: AuthProvider) -> None:
    linked = db.scalar(select(User.id).where(User.oidc_provider_id == provider.id).limit(1))
    if linked is not None and _count_active_admins(db, exclude_provider_id=provider.id) < 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='No active admin could sign in without this provider. Set up another admin account first.',
        )


def _log_auth_event(db: Session, level: str, message: str) -> None:
    """Write one auth-related row into worker_log_entries via the request's
    own session, so login/provisioning/claim-resolution events show up in
    the same admin Logs tab that already tails Celery worker output (read
    side: GET /auth/admin/worker-logs below). logger_name='app.auth'
    distinguishes these from worker-emitted rows, worker_name='backend'
    from the pod/container name a Celery worker replica would report.

    Unlike app.workers.log_capture.WorkerLogDBHandler (a logging.Handler
    with its own dedicated engine/session, since it runs outside any
    request), this just adds to the caller's already-open, request-scoped
    `db` session -- the caller commits, at whatever point it already
    commits its own change, so the log line rides along in the same
    transaction instead of needing one of its own.

    Never call this with a password, token, or full `sub` claim -- see the
    callers below for what's safe to include (identifiers/usernames yes,
    secrets no, `sub` truncated if ever needed).

    Retention: WorkerLogDBHandler._prune deletes by created_at across the
    whole table with no logger_name/worker_name filter, so these rows age
    out under the same cap as worker-emitted ones -- no separate retention
    logic needed here.
    """
    db.add(
        WorkerLogEntry(
            level=level,
            logger_name='app.auth',
            worker_name='backend',
            task_id=None,
            task_name=None,
            message=message,
        )
    )


def _generate_unique_username(db: Session, base: str) -> str:
    # '@' is allowed alongside the usual username punctuation so a full
    # email address (see AuthProvider.use_email_as_username) survives intact
    # instead of losing its separator between localpart and domain.
    cleaned = ''.join(ch for ch in (base or '').lower() if ch.isalnum() or ch in ('.', '-', '_', '@')) or 'user'
    candidate = cleaned
    suffix = 1
    while db.scalar(select(User.id).where(User.username == candidate)) is not None:
        suffix += 1
        candidate = f'{cleaned}{suffix}'
    return candidate


# --- first administrator: deployment bootstrap only ----------------
# There is no anonymous setup route: the first admin comes from
# BOOTSTRAP_ADMIN_* at startup (main.py lifespan).

def bootstrap_admin(db: Session) -> None:
    values = (settings.bootstrap_admin_username, settings.bootstrap_admin_email, settings.bootstrap_admin_password)
    if not any(values):
        return
    if not all(values):
        raise RuntimeError('All BOOTSTRAP_ADMIN fields must be configured together')
    try:
        payload = SetupRequest(username=values[0], email=values[1], password=values[2])
        if not payload.username.strip():
            raise ValueError('empty username')
    except ValueError:
        raise RuntimeError('Invalid BOOTSTRAP_ADMIN configuration') from None
    if db.bind.dialect.name == 'postgresql':
        db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': _SETUP_ADVISORY_LOCK_KEY})
    if db.scalar(select(func.count()).select_from(User)):
        return
    db.add(User(
        username=payload.username.strip().lower(),
        email=str(payload.email).strip(),
        password_hash=hash_password(payload.password),
        role=UserRole.ADMIN,
        is_active=True,
    ))
    _log_auth_event(db, 'INFO', 'first administrator provisioned by deployment bootstrap')
    db.commit()


def _login_locked(user: User | None, now: datetime) -> bool:
    """Is this account currently in a lockout window?"""
    if user is None or user.locked_until is None:
        return False
    return aware_utc(user.locked_until) > now


def _register_failed_login(db: Session, user: User, now: datetime) -> None:
    """Count one failed attempt and lock the account once the threshold is hit.

    The streak restarts when the previous failure is older than the window, so
    occasional typos spread over a day never accumulate into a lockout.

    The row is re-read under a row lock first: parallel wrong
    passwords would otherwise all count from the same stale value and the
    lockout threshold would never be reached.
    """
    db.execute(
        select(User).where(User.id == user.id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one()
    if _login_locked(user, now):  # a parallel attempt just locked it
        db.commit()
        return
    last_failure = aware_utc(user.last_failed_login_at) if user.last_failed_login_at else None
    if last_failure is None or now - last_failure > _LOGIN_FAILURE_WINDOW:
        user.failed_login_count = 0

    user.failed_login_count += 1
    user.last_failed_login_at = now

    if user.failed_login_count >= _LOGIN_MAX_FAILED_ATTEMPTS:
        user.locked_until = now + _LOGIN_LOCKOUT_DURATION
        user.failed_login_count = 0
        logger.warning('login locked for user %s until %s', user.id, user.locked_until)
        _log_auth_event(db, 'WARNING', f'account locked for user {user.username} until {user.locked_until.isoformat()}')

    db.commit()


def _clear_failed_logins(db: Session, user: User) -> None:
    """Reset the counter after a successful login."""
    if user.failed_login_count or user.last_failed_login_at or user.locked_until:
        user.failed_login_count = 0
        user.last_failed_login_at = None
        user.locked_until = None
        db.commit()


# --- public: local login -------------------------------------------------------

@router_public.post('/login', response_model=UserResponse)
def login(payload: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)) -> UserResponse:
    enforce_rate_limit(request)

    identifier = payload.identifier.strip().lower()
    user = db.scalar(select(User).where((User.username == identifier) | (func.lower(User.email) == identifier)))

    # Always perform one bcrypt verification, even for unknown/OIDC-only/
    # inactive accounts, so the response time can't be used to enumerate
    # which identifiers correspond to real, local-password accounts. The
    # dummy hash is a fixed valid bcrypt digest that never matches.
    password_hash = user.password_hash if user is not None and user.password_hash is not None else _DUMMY_PASSWORD_HASH
    password_ok = verify_password(payload.password, password_hash)

    now = datetime.now(timezone.utc)
    locked = _login_locked(user, now)

    # One generic 401 for every failure mode (unknown identifier, wrong
    # password, inactive account, OIDC-only account with no local password,
    # locked account) -- never reveal which one applies. In particular a
    # lockout must not be announced, or it would answer "does this account
    # exist?" for anyone willing to fail ten times.
    if user is None or not user.is_active or user.password_hash is None or not password_ok or locked:
        # Only count attempts against a real, unlocked account: an unknown
        # identifier has no row to count on (the per-client rate limiter
        # covers spraying), and re-counting during an active lockout would
        # extend it indefinitely.
        if user is not None and not locked:
            _register_failed_login(db, user, now)  # commits its own change (and a lockout log line, if triggered)
        # The identifier itself is safe to log (it's exactly what the
        # client just submitted); never the password. _register_failed_login
        # already committed above for a known account, but that commit
        # doesn't cover an unknown identifier or an already-locked account
        # -- commit explicitly here so this line is never lost.
        _log_auth_event(db, 'WARNING', f'failed sign-in for identifier {identifier}')
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Invalid credentials')

    if not identity_is_current(user, now):
        _log_auth_event(
            db, 'WARNING', f'sign-in refused for user {user.username}: not confirmed by the identity provider recently'
        )
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Invalid credentials')

    _clear_failed_logins(db, user)
    _log_auth_event(db, 'INFO', f'user {user.username} signed in')
    _create_session(db, request, response, user)  # commits, carrying the log line above along with it
    return _user_response(user, db)


# --- authenticated: logout / me ------------------------------------------------

@router_authenticated.post('/logout')
def logout(request: Request, response: Response, db: Session = Depends(get_db)) -> dict[str, str]:
    token = request.cookies.get(session_cookie_name())
    if token:
        token_hash = hash_session_token(token)
        session = db.scalar(select(SessionModel).where(SessionModel.token_hash == token_hash))
        if session is not None:
            db.delete(session)
            db.commit()
    _clear_session_cookie(response)
    return {'status': 'logged_out'}


@router_authenticated.get('/me', response_model=UserResponse)
def me(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> UserResponse:
    return _me_response(user, db)


def _me_response(user: User, db: Session) -> UserResponse:
    # Only the caller's own view carries `knowledge_access`: the portal shows
    # its "no access" screen on false (deps.require_knowledge_access).
    response = _user_response(user, db)
    response.knowledge_access = has_explicit_grant(db, user)
    response.has_password = user.password_hash is not None
    return response


@router_authenticated.patch('/me', response_model=UserResponse)
def update_me(
    payload: MeUpdateRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserResponse:
    """Self-service preference update: `locale` and `advanced_options_enabled`
    are the only fields this endpoint lets a user change about their own
    account -- everything else (email, role, team, ...) stays admin-only via
    /auth/admin/users. Fields left out of the body stay unchanged."""
    fields = payload.model_fields_set
    if 'advanced_options_enabled' in fields:
        # A portal preference: set from a browser session, not by a script
        # holding a personal API token.
        auth_header = request.headers.get('authorization') or ''
        if auth_header.lower().startswith('bearer '):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail='API tokens cannot change advanced options; use a browser session',
            )
        user.advanced_options_enabled = bool(payload.advanced_options_enabled)
    if 'locale' in fields:
        user.locale = payload.locale
    db.commit()
    return _me_response(user, db)


# --- authenticated: personal API bearer tokens ---------------------------------
#
# Programmatic (non-cookie) access: 'pd_' + 32 bytes of urlsafe randomness,
# stored as sha256(token) (see app/models/models.ApiToken and
# deps.get_current_user's bearer path). The raw value is only ever returned
# here, at creation time -- GET /tokens exposes token_prefix only.

_API_TOKEN_PREFIX = 'pd_'
_API_TOKEN_PREFIX_LEN = 8
_API_TOKEN_MAX_PER_USER = 50


def _api_token_response(token: ApiToken) -> ApiTokenResponse:
    return ApiTokenResponse(
        id=token.id,
        name=token.name,
        token_prefix=token.token_prefix,
        created_at=token.created_at,
        last_used_at=token.last_used_at,
        expires_at=token.expires_at,
    )


def _reject_bearer_token_management(request: Request) -> None:
    """Token management (create/list/delete) requires a browser session: a
    stolen bearer token must not be able to mint its own replacements or
    delete the owner's other tokens. Detected off the raw header rather than
    how `user` ended up resolved, since that's what actually distinguishes
    the two credential kinds here."""
    auth_header = request.headers.get('authorization') or ''
    if auth_header.lower().startswith('bearer '):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='API tokens cannot manage tokens; use a browser session',
        )


@router_authenticated.post('/tokens', response_model=ApiTokenCreateResponse, status_code=status.HTTP_201_CREATED)
def create_api_token(
    payload: ApiTokenCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ApiTokenCreateResponse:
    enforce_rate_limit(request)
    _reject_bearer_token_management(request)
    # Deny by default: an account without any knowledge-space grant
    # has nothing a token could be used for, so it gets none.
    if not has_explicit_grant(db, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=NO_KNOWLEDGE_ACCESS_DETAIL)

    existing_count = db.scalar(select(func.count()).select_from(ApiToken).where(ApiToken.user_id == user.id)) or 0
    if existing_count >= _API_TOKEN_MAX_PER_USER:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f'Token limit reached ({_API_TOKEN_MAX_PER_USER} per user)',
        )

    raw_token = f'{_API_TOKEN_PREFIX}{secrets.token_urlsafe(32)}'
    expires_at = (
        datetime.now(timezone.utc) + timedelta(days=payload.expires_in_days)
        if payload.expires_in_days is not None
        else None
    )
    token = ApiToken(
        user_id=user.id,
        name=payload.name.strip(),
        token_hash=hash_session_token(raw_token),
        token_prefix=raw_token[:_API_TOKEN_PREFIX_LEN],
        expires_at=expires_at,
    )
    db.add(token)
    db.commit()
    return ApiTokenCreateResponse(
        id=token.id,
        name=token.name,
        token=raw_token,
        token_prefix=token.token_prefix,
        created_at=token.created_at,
        expires_at=token.expires_at,
    )


@router_authenticated.get('/tokens', response_model=ApiTokenListResponse)
def list_api_tokens(
    request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> ApiTokenListResponse:
    enforce_rate_limit(request)
    _reject_bearer_token_management(request)

    tokens = db.scalars(
        select(ApiToken).where(ApiToken.user_id == user.id).order_by(ApiToken.created_at.desc())
    ).all()
    return ApiTokenListResponse(items=[_api_token_response(token) for token in tokens])


@router_authenticated.delete('/tokens/{token_id}', status_code=status.HTTP_204_NO_CONTENT)
def delete_api_token(
    token_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> Response:
    enforce_rate_limit(request)
    _reject_bearer_token_management(request)

    # (token_id AND user_id) binding lives in the query itself: another
    # user's token_id must 404, never be deletable by guessing/enumerating
    # ids (IDOR), same discipline as the job-artifact content endpoint.
    token = db.scalar(select(ApiToken).where(ApiToken.id == token_id, ApiToken.user_id == user.id))
    if token is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Token not found')
    db.delete(token)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- public: OIDC providers + redirect dance -----------------------------------

@router_public.get('/providers', response_model=ProvidersPublicResponse)
def list_public_providers(db: Session = Depends(get_db)) -> ProvidersPublicResponse:
    providers = db.scalars(select(AuthProvider).where(AuthProvider.enabled.is_(True)).order_by(AuthProvider.slug)).all()
    return ProvidersPublicResponse(items=[
        ProviderPublic(slug=p.slug, display_name=p.display_name, access_denied_message=p.access_denied_message)
        for p in providers
    ])


@router_public.get('/oidc/{slug}/authorize')
def oidc_authorize(
    slug: str,
    request: Request,
    db: Session = Depends(get_db),
    handoff: bool = False,
    handoff_state: str | None = Query(default=None, max_length=256),
    return_to: str | None = None,
) -> RedirectResponse:
    """`handoff=1` means this login was started from another Weave service
    (the chat UI, via Weave-API): the callback then ends in a one-time code
    for that service instead of a redirect into this app's own frontend.
    The flag rides in the SIGNED state cookie rather than in the provider's
    `state` round-trip, so an IdP -- or anyone who can reach the callback
    URL -- cannot turn an ordinary login into a handoff.

    `return_to` (ordinary logins only) is the same-origin frontend path to
    land on afterwards. It rides in the same signed cookie; an invalid value
    is dropped (see `_safe_return_to`) and the login proceeds as usual."""
    enforce_rate_limit(request)

    provider = db.scalar(select(AuthProvider).where(AuthProvider.slug == slug, AuthProvider.enabled.is_(True)))
    if provider is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Provider not found')

    is_handoff = bool(handoff) and _handoff_enabled()
    return _oidc_authorize_redirect(
        request, db, provider,
        state_extra={
            'handoff': is_handoff,
            'handoff_state': handoff_state,
            'return_to': None if is_handoff else _safe_return_to(return_to),
        },
    )


# Re-authentication at the identity provider: an admin without a local password proves a NEW sign-in there
# before a backup export or restore. `prompt=login` + `max_age=0` ask the IdP
# for it; the proof is the signed ID token's `auth_time`, which must lie
# after the moment this flow started -- an IdP that ignores the request and
# reuses its single-sign-on session reports an older `auth_time`, one that
# sends none is refused. There is no fallback. Tolerance for the clock
# difference between IdP and this service:
_REAUTH_CLOCK_SKEW = 30  # seconds
_REAUTH_FAILED_DETAIL = 'OIDC re-authentication failed'


@router_public.get('/oidc/reauth')
def oidc_reauth(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_session_admin),
    return_to: str | None = None,
) -> RedirectResponse:
    """Starts the backup re-authentication for the signed-in admin's own
    identity provider. Browser session only (`require_session_admin` refuses
    API tokens); the flow is bound to this session and this account, and the
    callback marks only this session (`sessions.reauthenticated_at`)."""
    enforce_rate_limit(request)
    provider = db.get(AuthProvider, user.oidc_provider_id) if user.oidc_provider_id else None
    if provider is None or not provider.enabled or not user.oidc_subject:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_REAUTH_FAILED_DETAIL)
    reauth = {
        'user_id': user.id,
        'session': hash_session_token(request.cookies.get(session_cookie_name()) or ''),
        'requested_at': int(datetime.now(timezone.utc).timestamp()),
    }
    return _oidc_authorize_redirect(
        request, db, provider,
        extra_params={'prompt': 'login', 'max_age': '0'},
        state_extra={'handoff': False, 'handoff_state': None, 'return_to': _safe_return_to(return_to), 'reauth': reauth},
    )


def _oidc_authorize_redirect(
    request: Request, db: Session, provider: AuthProvider, *, state_extra: dict, extra_params: dict | None = None,
) -> RedirectResponse:
    """The redirect to the provider's authorization endpoint, with the
    signed state cookie the callback checks."""
    slug = provider.slug
    try:
        discovery = get_discovery_document(provider.issuer_url)
    except OIDCError as exc:
        # The browser gets a fixed text: the exception names the issuer URL
        # and upstream details. Operators find it in Logs.
        _log_auth_event(db, 'WARNING', f'oidc discovery failed for provider {slug}: {exc}')
        db.commit()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail='OIDC login failed') from exc

    authorization_endpoint = discovery.get('authorization_endpoint')
    if not authorization_endpoint:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail='Provider discovery is missing authorization_endpoint'
        )

    state = generate_token(32)
    nonce = generate_token(32)
    code_verifier = generate_token(64)
    code_challenge = create_s256_code_challenge(code_verifier)
    redirect_uri = f'{settings.public_api_url}/api/v1/auth/oidc/{slug}/callback'

    query = urlencode(
        {
            'response_type': 'code',
            'client_id': provider.client_id,
            'redirect_uri': redirect_uri,
            'scope': provider.scopes,
            'state': state,
            'nonce': nonce,
            'code_challenge': code_challenge,
            'code_challenge_method': 'S256',
            **(extra_params or {}),
        }
    )

    redirect_response = RedirectResponse(url=f'{authorization_endpoint}?{query}', status_code=status.HTTP_302_FOUND)
    state_payload = json.dumps(
        {'slug': slug, 'state': state, 'nonce': nonce, 'code_verifier': code_verifier, **state_extra}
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


# --- OIDC: claim resolution ------------------------------------------------
#
# Some IdPs simply don't put a usable email/username in the ID token.
# Observed in production: Microsoft Entra v1.0 tokens carry neither `email`
# nor `preferred_username` -- `upn`/`unique_name` is what's actually
# populated there, and `email` only shows up with the right scope/optional
# claims configuration -- so a naive `claims.get('email')` silently
# provisions users under a synthetic `sub@slug.oidc.invalid` address and a
# garbage sub-derived username. The helpers below widen claim resolution to
# cover that, in priority order, before falling back to userinfo and then
# to the synthetic address.

# Priority order for finding a real email address in the ID token, per the
# task: email, then upn, then unique_name, then preferred_username.
_EMAIL_CLAIM_PRIORITY = ('email', 'upn', 'unique_name', 'preferred_username')
# Same four claims, in the order surfaced in the login-success diagnostic
# log line below (matches how the issue was described/investigated).
_DIAGNOSTIC_CLAIM_KEYS = ('email', 'preferred_username', 'upn', 'unique_name')


def _usable_email(value: object) -> str | None:
    """A claim value only counts as a real email if it looks like one: an
    '@' present and no backslash. The backslash exclusion matters for
    Entra's `unique_name`, which can be a down-level logon name shaped like
    `DOMAIN\\user` rather than an address."""
    if not isinstance(value, str) or '@' not in value or '\\' in value:
        return None
    return value


def _resolve_email(claims: dict) -> str | None:
    """First usable email-shaped value across the claim priority order, or
    None if nothing in `claims` qualifies."""
    for key in _EMAIL_CLAIM_PRIORITY:
        candidate = _usable_email(claims.get(key))
        if candidate:
            return candidate
    return None


def _username_base_from_claims(claims: dict, resolved_email: str | None) -> str:
    """Best-effort readable username seed, in priority order:
    preferred_username, then a UPN-shaped upn, then a usable unique_name,
    then the `name` claim, then the resolved email's localpart, then
    finally the raw sub -- the only thing guaranteed to exist at all.
    Called after use_email_as_username's own (higher-priority) full-email
    check has already been tried by the caller."""
    preferred_username = claims.get('preferred_username')
    if preferred_username:
        return preferred_username
    upn = claims.get('upn')
    if isinstance(upn, str) and '@' in upn:
        return upn
    unique_name = _usable_email(claims.get('unique_name'))
    if unique_name:
        return unique_name
    name = claims.get('name')
    if name:
        return name
    if resolved_email:
        return resolved_email.split('@')[0]
    return claims['sub']


# --- OIDC: group -> team sync ----------------------------------------------

def _claimed_groups(value: object) -> list[str] | None:
    """The groups claim as a clean list; None when it is absent or not a
    string list -- unknown, which is not the same as "no groups"."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return None
    groups = [item.strip() for item in value if isinstance(item, str) and item.strip() and len(item.strip()) <= 255]
    return list(dict.fromkeys(groups))


def _groups_overage(claims: dict, claim: str) -> bool:
    claim_names = claims.get('_claim_names')
    return (isinstance(claim_names, dict) and claim in claim_names) or (claim == 'groups' and bool(claims.get('hasgroups')))


def _unique_team_name(db: Session, base: str, provider: AuthProvider) -> str:
    candidate = base
    suffix = 1
    while db.scalar(select(Team.id).where(Team.name == candidate)) is not None:
        suffix += 1
        tail = f' ({provider.slug})' if suffix == 2 else f' ({provider.slug} {suffix - 1})'
        candidate = base[: 255 - len(tail)] + tail
    return candidate


def _sync_oidc_groups(db: Session, provider: AuthProvider, user: User, claims: dict) -> None:
    """Map the provider's groups claim to teams and keep the user's synced
    memberships in line with it (AuthProvider.sync_groups).

    A group's team is found by its link (provider, group), else a new team
    is created for it -- never adopted from an existing team by a matching
    name: a group of the same name at the IdP must not inherit
    that team's grants. A team is linked to a group only by this sync. Only
    memberships this provider synced are ever removed; hand-assigned ones
    stay. Unknown groups (e.g. Entra's groups overage) leave everything
    as it is instead of emptying the user's teams."""
    groups = _claimed_groups(claims.get(provider.groups_claim))
    if groups is None:
        _log_auth_event(
            db, 'WARNING',
            f'oidc group sync skipped for user {user.username}: claim {provider.groups_claim!r} missing',
        )
        db.commit()
        return

    teams = {
        team.oidc_group: team
        for team in db.scalars(
            select(Team).where(Team.oidc_provider_id == provider.id, Team.oidc_group.in_(groups))
        ).all()
    } if groups else {}
    for group in groups:
        if group in teams:
            continue
        # Keycloak sends full group paths ("/sales"); the team name drops the slash.
        name = group.lstrip('/') or group
        team = Team(name=_unique_team_name(db, name, provider))
        db.add(team)
        _log_auth_event(db, 'INFO', f'oidc group sync created team {team.name} (provider {provider.slug})')
        team.oidc_provider_id = provider.id
        team.oidc_group = group
        teams[group] = team
    db.flush()

    wanted = {team.id for team in teams.values()}
    current = dict(db.execute(
        select(user_teams.c.team_id, user_teams.c.oidc_provider_id).where(user_teams.c.user_id == user.id)
    ).all())
    stale = [team_id for team_id, source in current.items() if source == provider.id and team_id not in wanted]
    added = [team_id for team_id in wanted if team_id not in current]
    if stale:
        db.execute(delete(user_teams).where(user_teams.c.user_id == user.id, user_teams.c.team_id.in_(stale)))
        if user.team_id in stale:
            user.team_id = next((team_id for team_id in current if team_id not in stale), None) or next(iter(added), None)
    if added:
        db.execute(user_teams.insert(), [
            {'user_id': user.id, 'team_id': team_id, 'role': 'member', 'oidc_provider_id': provider.id}
            for team_id in added
        ])
    if stale or added:
        _log_auth_event(
            db, 'INFO',
            f'oidc group sync for user {user.username}: +{len(added)} -{len(stale)} team memberships',
        )
    try:
        db.commit()
    except IntegrityError:
        # A concurrent login created the same team first; the next login syncs.
        db.rollback()
        _log_auth_event(db, 'WARNING', f'oidc group sync for user {user.username} deferred: concurrent update')
        db.commit()


_ROLE_RANK = {UserRole.USER: 0, UserRole.BOT_ADMIN: 1, UserRole.ADMIN: 2}


def _sync_oidc_role(db: Session, provider: AuthProvider, user: User, claims: dict) -> None:
    """Derive the role from the provider's admin/bot-admin group.

    A role set by hand is only ever raised, never lowered; a role the
    provider granted (User.role_from_oidc) follows the groups both ways.
    Unknown groups change nothing, and the last active admin is never
    demoted, so a misconfigured IdP cannot lock everyone out."""
    groups = _claimed_groups(claims.get(provider.groups_claim))
    if groups is None:
        _log_auth_event(
            db, 'WARNING',
            f'oidc role sync skipped for user {user.username}: claim {provider.groups_claim!r} missing',
        )
        db.commit()
        return
    if provider.admin_group and provider.admin_group in groups:
        target = UserRole.ADMIN
    elif provider.bot_admin_group and provider.bot_admin_group in groups:
        target = UserRole.BOT_ADMIN
    else:
        target = UserRole.USER
    if target == user.role or (not user.role_from_oidc and _ROLE_RANK[target] < _ROLE_RANK[user.role]):
        return
    if user.role == UserRole.ADMIN and _count_active_admins(db, exclude_user_id=user.id) < 1:
        _log_auth_event(
            db, 'WARNING', f'oidc role sync kept admin role of user {user.username}: last active admin',
        )
        db.commit()
        return
    _log_auth_event(
        db, 'INFO', f'oidc role sync for user {user.username}: {user.role.value} -> {target.value}',
    )
    user.role = target
    user.role_from_oidc = target != UserRole.USER
    db.commit()


def _oidc_access_denial(provider: AuthProvider, claims: dict) -> str | None:
    """Why `claims` do NOT admit this person through `provider.access_group`
    -- a member of the access, admin or bot-admin group gets None. Fails
    closed: a missing or malformed groups claim is a reason, never a yes.
    Shared by the login callback and the MCP token introspection
    (app/api/mcp_oauth.py), so a person the group keeps out of the portal
    cannot slip in by token, and both log the same reason."""
    groups = _claimed_groups(claims.get(provider.groups_claim))
    if groups is None:
        return f'claim {provider.groups_claim!r} missing'
    allowed = {group for group in (provider.access_group, provider.admin_group, provider.bot_admin_group) if group}
    if allowed.isdisjoint(groups):
        return f'not a member of access group {provider.access_group!r}'
    return None


def _deny_oidc_access(
    db: Session, provider: AuthProvider, subject: str, email: str, reason: str, existing: User | None, state_payload: dict
) -> RedirectResponse:
    """The access group kept this person out: nothing is created for a
    newcomer, and an existing account keeps its row but loses every
    session and personal API token right here -- the group decides who
    may use Weave, and a token minted while they were still a member
    must not outlive the membership. The browser lands on the login page
    (`?denied=<slug>`, the handoff context preserved so a retry still
    returns to the chat), which shows the provider's own
    `access_denied_message` or its default wording."""
    revoked = ''
    if existing is not None:
        existing.oidc_validated_at = None
        sessions = db.execute(delete(SessionModel).where(SessionModel.user_id == existing.id)).rowcount
        tokens = db.execute(delete(ApiToken).where(ApiToken.user_id == existing.id)).rowcount
        revoked = f' (user {existing.username}: {sessions} sessions and {tokens} api tokens revoked)'
    _log_auth_event(
        db, 'WARNING', f'oidc login denied: provider={provider.slug} sub={subject} email={email} {reason}{revoked}'
    )
    db.commit()
    params = {'denied': provider.slug}
    if state_payload.get('handoff') is True:
        params['handoff'] = '1'
        handoff_state = state_payload.get('handoff_state')
        if isinstance(handoff_state, str):
            params['handoff_state'] = handoff_state
    base = (settings.cors_origins[0] if settings.cors_origins else '').rstrip('/')
    response = RedirectResponse(url=f'{base}/login?{urlencode(params)}', status_code=status.HTTP_302_FOUND)
    response.delete_cookie(
        key=_oidc_state_cookie_name(), path=_OIDC_STATE_COOKIE_PATH, secure=https_deployment(), httponly=True, samesite='lax'
    )
    return response


def _verified_reauth(
    db: Session, request: Request, provider: AuthProvider, subject: str, claims: dict, reauth: object,
) -> datetime:
    """The IdP's `auth_time` of a backup re-authentication, or a 403.

    Bound to the session and account that started the flow (both in the
    signed state cookie): the callback must arrive with that same, still
    valid session cookie, and the ID token must name that account's own
    (provider, sub). `auth_time` must lie after the flow started."""
    def refuse(reason: str):
        _log_auth_event(db, 'WARNING', f'oidc re-authentication refused: provider={provider.slug} sub={subject} {reason}')
        db.commit()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_REAUTH_FAILED_DETAIL)

    now = datetime.now(timezone.utc)
    if not isinstance(reauth, dict):
        refuse('malformed state')
    token = request.cookies.get(session_cookie_name()) or ''
    session = db.scalar(select(SessionModel).where(SessionModel.token_hash == hash_session_token(token))) if token else None
    if (
        session is None
        or session.token_hash != reauth.get('session')
        or session.user_id != reauth.get('user_id')
        or aware_utc(session.expires_at) <= now
        or aware_utc(session.created_at) + SESSION_LIFETIME <= now
    ):
        refuse('session missing or not the one that started the flow')
    user = db.get(User, session.user_id)
    if user is None or not user.is_active or user.oidc_provider_id != provider.id or user.oidc_subject != subject:
        refuse('identity is not the account that started the flow')
    auth_time = claims.get('auth_time')
    requested_at = reauth.get('requested_at')
    if isinstance(auth_time, bool) or not isinstance(auth_time, (int, float)) or not isinstance(requested_at, int):
        refuse('auth_time missing')
    if not requested_at - _REAUTH_CLOCK_SKEW <= auth_time <= now.timestamp() + _REAUTH_CLOCK_SKEW:
        refuse('authentication not fresh')
    return datetime.fromtimestamp(min(auth_time, now.timestamp()), timezone.utc)


@router_public.get('/oidc/{slug}/callback')
def oidc_callback(
    slug: str,
    request: Request,
    db: Session = Depends(get_db),
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    enforce_rate_limit(request)

    raw_state_cookie = request.cookies.get(_oidc_state_cookie_name())
    if not raw_state_cookie:
        # No state cookie means this request didn't originate from our own
        # /authorize redirect -- the classic IdP-initiated login pattern.
        # Fail closed rather than trying to recover: there's no state/nonce
        # to validate against, so there is nothing safe to do here.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Missing OIDC state (IdP-initiated login is not supported)',
        )

    unsigned = unsign_value(raw_state_cookie)
    if unsigned is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Invalid OIDC state cookie')

    try:
        state_payload = json.loads(unsigned)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Invalid OIDC state cookie')

    if not isinstance(state_payload, dict) or state_payload.get('slug') != slug or not state or state_payload.get('state') != state:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='OIDC state mismatch')

    if error:
        # Never echo the query parameter: anyone can put text there.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='OIDC provider returned an error')
    if not code:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Missing authorization code')

    provider = db.scalar(select(AuthProvider).where(AuthProvider.slug == slug, AuthProvider.enabled.is_(True)))
    if provider is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Provider not found')

    try:
        discovery = get_discovery_document(provider.issuer_url)
        # The configured issuer is the trust anchor, not whatever the
        # discovery document claims (same rule as the MCP path).
        if discovery.get('issuer') != provider.issuer_url:
            raise OIDCError('discovery issuer does not match the configured issuer')
        redirect_uri = f'{settings.public_api_url}/api/v1/auth/oidc/{slug}/callback'
        tokens = exchange_code_for_tokens(
            discovery['token_endpoint'],
            grant_type='authorization_code',
            code=code,
            redirect_uri=redirect_uri,
            client_id=provider.client_id,
            client_secret=decrypt_client_secret(provider.client_secret_encrypted),
            code_verifier=state_payload['code_verifier'],
        )
        id_token = tokens.get('id_token')
        if not id_token:
            raise OIDCError('token response did not include an id_token')
        key_set = fetch_jwks(discovery['jwks_uri'], kid=token_kid(id_token))
        claims = validate_id_token(
            id_token,
            key_set=key_set,
            issuer=provider.issuer_url,
            audience=provider.client_id,
            nonce=state_payload['nonce'],
        )
    except (OIDCError, KeyError, ValueError) as exc:
        # Token-endpoint bodies, fetch errors and JWT details stay
        # server-side; the browser gets a fixed text.
        _log_auth_event(db, 'WARNING', f'oidc login failed for provider {slug}: {type(exc).__name__}: {exc}')
        db.commit()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail='OIDC login failed') from exc

    verified_object_id = claims.get('oid')
    subject = claims.get('sub')
    if not subject:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail='ID token is missing sub claim')

    # Checked on the signed ID token alone, before userinfo is merged in.
    reauth = state_payload.get('reauth')
    reauthenticated_at = _verified_reauth(db, request, provider, subject, claims, reauth) if reauth is not None else None

    # Which of the diagnostic claims the ID token itself carried, captured
    # *before* any userinfo merge below -- this is the exact information
    # that would have immediately explained the sub-as-username /
    # sub@...oidc.invalid production incident this resolution logic fixes.
    id_token_claim_keys = [key for key in _DIAGNOSTIC_CLAIM_KEYS if claims.get(key)]
    resolved_email = _resolve_email(claims)

    userinfo_endpoint = discovery.get('userinfo_endpoint')
    access_token = tokens.get('access_token')
    userinfo_fetched = False
    uses_groups = provider.sync_groups or bool(provider.access_group or provider.admin_group or provider.bot_admin_group)
    groups_missing = uses_groups and claims.get(provider.groups_claim) is None
    if (
        (not resolved_email or not claims.get('preferred_username') or groups_missing)
        and userinfo_endpoint and access_token
    ):
        try:
            userinfo_claims = fetch_userinfo(userinfo_endpoint, access_token)
        except OIDCError as exc:
            # Best effort: userinfo is a fallback, never a hard dependency
            # -- a flaky/misconfigured userinfo endpoint must not turn an
            # otherwise-successful login into a failure. Log the exception
            # class only, never the endpoint URL or the access token.
            _log_auth_event(
                db, 'WARNING', f'oidc userinfo fetch failed for provider {slug}: {type(exc).__name__}'
            )
            db.commit()
        else:
            # UserInfo of another subject is never merged (OIDC
            # Core 5.3.2): it must carry the ID token's own `sub`.
            if not isinstance(userinfo_claims, dict) or userinfo_claims.get('sub') != subject:
                _log_auth_event(db, 'WARNING', f'oidc userinfo for provider {slug} discarded: sub missing or different')
                db.commit()
                userinfo_claims = {}
            else:
                userinfo_fetched = True
            # ID token claims win on overlap -- userinfo only fills gaps the
            # ID token left empty. Filtering out None values before the
            # overlay (rather than a plain dict-merge) matters because a
            # claim can be present with an explicit null, not just absent;
            # a null must not out-rank a real userinfo value.
            claims = {**userinfo_claims, **{k: v for k, v in claims.items() if v is not None}}
            resolved_email = _resolve_email(claims)

    # Synthetic last resort, same as before -- now only reached once email,
    # upn, unique_name, preferred_username, *and* userinfo have all come up
    # empty.
    email = resolved_email or f'{subject}@{slug}.oidc.invalid'

    diagnostic_claims = ','.join(id_token_claim_keys) or 'none'
    login_diagnostic = f'id_token_claims=[{diagnostic_claims}] userinfo_fetched={userinfo_fetched}'

    user = db.scalar(select(User).where(User.oidc_provider_id == provider.id, User.oidc_subject == subject))

    denial = _oidc_access_denial(provider, claims) if provider.access_group else None
    if denial is not None:
        # Same safety net as _sync_oidc_role: the last active admin is never
        # shut out -- a mistyped group name must stay fixable from inside.
        if (
            user is not None and user.is_active and user.role == UserRole.ADMIN
            and _count_active_admins(db, exclude_user_id=user.id) < 1
        ):
            _log_auth_event(
                db, 'WARNING',
                f'oidc access group ignored for user {user.username}: last active admin ({denial})',
            )
            db.commit()
        else:
            return _deny_oidc_access(db, provider, subject, email, denial, user, state_payload)

    if user is not None:
        if not user.is_active:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Account is inactive')

        # Self-heal accounts provisioned before claim resolution covered
        # upn/unique_name/userinfo (the sub@slug.oidc.invalid + garbage-
        # username accounts this fixes): if this login resolved a real
        # email that differs from what's stored, adopt it -- as long as no
        # *other* user already owns it. This is purely a same-account data
        # refresh, not account linking: the row being updated was already
        # selected above strictly by (provider, sub), and that's the only
        # thing that ever decides which account an OIDC login lands on.
        if resolved_email and resolved_email != user.email:
            email_taken = (
                db.scalar(select(User.id).where(func.lower(User.email) == resolved_email.lower(), User.id != user.id))
                is not None
            )
            if email_taken:
                _log_auth_event(
                    db, 'WARNING',
                    f'oidc email update skipped for user {user.username}: {resolved_email} already in use',
                )
            else:
                old_email = user.email
                user.email = resolved_email
                _log_auth_event(
                    db, 'INFO', f'oidc email updated for user {user.username}: {old_email} -> {resolved_email}'
                )

        if provider.use_email_as_username and resolved_email and resolved_email != user.username:
            # Never clobber a different, already-existing user's
            # username -- silently skip the rename and let login proceed
            # rather than failing an otherwise-successful login over a
            # cosmetic username sync.
            username_taken = (
                db.scalar(select(User.id).where(User.username == resolved_email, User.id != user.id)) is not None
            )
            if username_taken:
                _log_auth_event(
                    db, 'WARNING',
                    f'oidc username update skipped for user {user.id}: {resolved_email} already in use',
                )
            else:
                old_username = user.username
                user.username = resolved_email
                _log_auth_event(
                    db, 'INFO', f'oidc username updated for user {user.id}: {old_username} -> {resolved_email}'
                )
    else:
        # No silent email auto-link: a brand-new local user is always
        # created for an unrecognized (provider, sub) pair, even if the
        # claimed email matches an existing local account -- linking an
        # OIDC identity onto an existing account is an explicit admin-only
        # action (silent auto-link by email is an account-takeover vector:
        # anyone who controls that email address at the IdP could hijack a
        # pre-existing local account).
        if provider.use_email_as_username and resolved_email:
            # Full address, not just the localpart -- the whole point is a
            # readable, stable identifier for IdPs whose preferred_username
            # is a UPN (e.g. Microsoft Entra).
            username_base = resolved_email
        else:
            username_base = _username_base_from_claims(claims, resolved_email)
        user = User(
            username=_generate_unique_username(db, username_base),
            email=email,
            password_hash=None,
            role=UserRole.USER,
            team_id=None,
            oidc_provider_id=provider.id,
            oidc_subject=subject,
            is_active=True,
        )
        db.add(user)
        try:
            db.commit()
        except IntegrityError:
            # Concurrent first-login callback for the same OIDC identity (or
            # an email already taken): fall back to the row that won the race
            # instead of surfacing a 500.
            db.rollback()
            user = db.scalar(
                select(User).where(User.oidc_provider_id == provider.id, User.oidc_subject == subject)
            )
            if user is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail='OIDC account could not be provisioned (email may already be in use)',
                )
            if not user.is_active:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Account is inactive')
        else:
            _log_auth_event(db, 'INFO', f'created user {user.username} (provider {slug})')
            db.commit()

    # Capture Entra's cross-client identity only from the signature-checked
    # ID token, before userinfo was merged. Never link accounts by email.
    if isinstance(verified_object_id, str):
        try:
            object_id = str(UUID(verified_object_id))
        except ValueError:
            raise HTTPException(status_code=401, detail='Invalid OIDC object identity') from None
        if user.oidc_object_id is not None and user.oidc_object_id != object_id:
            raise HTTPException(status_code=401, detail='OIDC object identity changed')
        user.oidc_object_id = object_id
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(status_code=409, detail='OIDC object identity already assigned') from None

    if (
        (provider.sync_groups or provider.admin_group or provider.bot_admin_group)
        and claims.get(provider.groups_claim) is None
        and (userinfo_fetched or not userinfo_endpoint)
        and not _groups_overage(claims, provider.groups_claim)
    ):
        _log_auth_event(
            db, 'WARNING', f'oidc login of user {user.username} without claim {provider.groups_claim!r}: treated as no groups',
        )
        claims = {**claims, provider.groups_claim: []}
    if provider.sync_groups:
        _sync_oidc_groups(db, provider, user, claims)
    if provider.admin_group or provider.bot_admin_group:
        _sync_oidc_role(db, provider, user, claims)
    # The identity provider confirmed this person just now: their
    # credentials are honoured for the next revalidation window.
    user.oidc_validated_at = datetime.now(timezone.utc)
    user.oidc_assignment_pending = False
    db.commit()

    _log_auth_event(db, 'INFO', f'oidc login succeeded: provider={slug} user={user.username} {login_diagnostic}')

    if reauthenticated_at is not None:
        # No new session -- the proof goes onto the session the flow
        # was started from (verified in _verified_reauth).
        db.execute(
            update(SessionModel)
            .where(SessionModel.token_hash == reauth['session'], SessionModel.user_id == user.id)
            .values(reauthenticated_at=reauthenticated_at)
        )
        _log_auth_event(db, 'INFO', f'oidc re-authentication succeeded: provider={slug} user={user.username}')
        db.commit()
        redirect_target = settings.cors_origins[0] if settings.cors_origins else '/'
        return_to = state_payload.get('return_to')
        return_to = _safe_return_to(return_to) if isinstance(return_to, str) else None
        if return_to:
            redirect_target = f'{redirect_target.rstrip("/")}{return_to}'
        redirect_response = RedirectResponse(url=redirect_target, status_code=status.HTTP_302_FOUND)
        redirect_response.delete_cookie(
            key=_oidc_state_cookie_name(), path=_OIDC_STATE_COOKIE_PATH, secure=https_deployment(), httponly=True,
            samesite='lax',
        )
        return redirect_response

    # `handoff` was decided by oidc_authorize and has been inside a signed
    # cookie ever since, so it is exactly what THIS service put there.
    if state_payload.get('handoff') is True and _handoff_enabled():
        handoff_state = state_payload.get('handoff_state')
        redirect_response = _issue_handoff_redirect(
            db, user, state=handoff_state if isinstance(handoff_state, str) else None
        )
    else:
        redirect_target = settings.cors_origins[0] if settings.cors_origins else '/'
        # Re-validated although the cookie is signed: cheap, and keeps the
        # rule in one place.
        return_to = state_payload.get('return_to')
        return_to = _safe_return_to(return_to) if isinstance(return_to, str) else None
        if return_to:
            origin = settings.cors_origins[0].rstrip('/') if settings.cors_origins else ''
            redirect_target = f'{origin}{return_to}'
        redirect_response = RedirectResponse(url=redirect_target, status_code=status.HTTP_302_FOUND)
    redirect_response.delete_cookie(
        key=_oidc_state_cookie_name(), path=_OIDC_STATE_COOKIE_PATH, secure=https_deployment(), httponly=True, samesite='lax'
    )
    # Set in both cases: after a handoff the user is signed in HERE too, so
    # following a link into this app afterwards does not ask again.
    _create_session(db, request, redirect_response, user)
    return redirect_response


# --- cross-service login handoff -----------------------------------------------
#
# Two steps, and the split is the point.
#
#   1. The browser, already signed in here, is sent to HANDOFF_CALLBACK_URL
#      carrying a one-time code (`/handoff/start`, or the tail of the OIDC
#      callback above when the login began at the chat).
#   2. Weave-API redeems that code server-to-server (`/handoff/exchange`),
#      holding the shared secret, and gets the identity behind it.
#
# The code alone is therefore worth nothing: whoever reads it out of an
# access log or a Referer header still cannot exchange it without the
# secret, and cannot use it twice. Weave-API then mints its OWN one-time
# code for the last hop into the chat UI -- the same pattern, one link
# further along the chain (services/api/backend/app/api/auth.py's
# SessionExchangeCode).

_HANDOFF_SECRET_HEADER = 'X-Weave-Handoff-Secret'


def _handoff_enabled() -> bool:
    return bool(settings.handoff_callback_url)


def _issue_handoff_redirect(db: Session, user: User, state: str | None) -> RedirectResponse:
    """Mint a one-time code for `user` and send the browser to the
    configured callback with it.

    The target is `settings.handoff_callback_url` and nothing else -- no
    part of the request can influence it -- so there is no open redirect to
    get wrong here, and none of the URL-parsing subtleties Weave-API's own
    `return_to` allowlist has to survive (see `_has_unambiguous_url_syntax`
    there: a WHATWG parser reads `https://evil.example\\@allowed.host` as a
    request to evil.example, an RFC 3986 one does not).

    `state` is opaque here and echoed back untouched. This service makes no
    decision on it: it belongs to the caller that started the flow, which
    compares it against its own signed cookie to know that this callback
    answers a login IT started -- without which a forged callback URL could
    sign a victim's browser into the attacker's account. Echoing it is safe
    precisely because the destination is fixed.

    The code is also bound to that state (ADR 0006): only
    sha256(`code.state`) is stored, so the exchange succeeds only for the
    caller that presents the state its own login started with. A handoff
    without state is refused."""
    if not state:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Missing handoff state')
    raw_code = generate_token(32)
    now = datetime.now(timezone.utc)
    db.add(
        LoginHandoffCode(
            code_hash=_handoff_code_hash(raw_code, state),
            user_id=user.id,
            created_at=now,
            expires_at=now + timedelta(seconds=settings.handoff_code_ttl_seconds),
        )
    )
    db.commit()
    params = {'code': raw_code, 'state': state}
    separator = '&' if urlsplit(settings.handoff_callback_url).query else '?'
    return RedirectResponse(
        url=f'{settings.handoff_callback_url}{separator}{urlencode(params)}',
        status_code=status.HTTP_302_FOUND,
    )


def _handoff_code_hash(code: str, state: str) -> str:
    # `generate_token` codes are alphanumeric, so the first '.' separates
    # code and state unambiguously.
    return hash_session_token(f'{code}.{state}')


@router_authenticated.get('/handoff/start')
def handoff_start(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    state: str | None = Query(default=None, max_length=256),
) -> RedirectResponse:
    """Step 1. Requires an ordinary session here, so it does not care in the
    slightest HOW that session came about -- a local password, any of the
    configured OIDC providers, a future third method. That is the whole
    reason the chat can accept every login this service supports without
    knowing that any of them exist."""
    enforce_rate_limit(request)
    if not _handoff_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Login handoff is not configured')
    if (request.headers.get('authorization') or '').lower().startswith('bearer '):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail='API tokens cannot start a chat sign-in; use a browser session'
        )
    _log_auth_event(db, 'INFO', f'login handoff started for user {user.username}')
    return _issue_handoff_redirect(db, user, state=state)


@router_public.post('/handoff/exchange', response_model=HandoffExchangeResponse)
def handoff_exchange(
    payload: HandoffExchangeRequest, request: Request, db: Session = Depends(get_db)
) -> HandoffExchangeResponse:
    """Step 2, service to service. Never reachable from a browser in any
    useful way: it needs the shared secret in a header, which a
    cross-origin page cannot obtain.

    Only a caller WITHOUT the secret is charged to the per-IP rate limit:
    every legitimate exchange comes from Weave-API's one peer
    address, so charging those would let anyone flooding Weave-API's
    anonymous callback with junk codes exhaust that shared bucket and
    block every real login."""
    if not _handoff_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Login handoff is not configured')

    secret = settings.handoff_secret
    if not secret:
        # Fail closed. With an empty secret every caller's (equally empty)
        # header would compare equal and this endpoint would hand out
        # identities to anyone holding a code -- the failure mode is an
        # open identity oracle, not a broken feature, so it must never be
        # reachable by forgetting a variable.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='service misconfigured'
        )
    # Compared as bytes, like the two endpoints below: `compare_digest` on
    # two str raises TypeError for any non-ASCII character, which would turn
    # a garbage header into a 500 instead of the 401 it deserves.
    if not hmac.compare_digest(request.headers.get(_HANDOFF_SECRET_HEADER, '').encode(), secret.encode()):
        enforce_rate_limit(request)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Invalid handoff credentials')

    now = datetime.now(timezone.utc)
    entry = db.scalar(
        select(LoginHandoffCode).where(
            LoginHandoffCode.code_hash == _handoff_code_hash(payload.code, payload.state)
        )
    )
    # One generic 401 for every failure below (unknown code, already
    # redeemed, expired, user since deactivated): a caller that got this
    # far already has the secret, but there is still nothing useful to tell
    # it apart from "no".
    if entry is None or entry.used_at is not None or aware_utc(entry.expires_at) <= now:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Invalid or expired handoff code')

    # Single use is decided by the database, not by the check above: two
    # exchanges of the same code arriving together both pass it, and
    # exactly one of them gets rowcount 1 here.
    claimed = db.execute(
        update(LoginHandoffCode)
        .where(LoginHandoffCode.id == entry.id, LoginHandoffCode.used_at.is_(None))
        .values(used_at=now)
    ).rowcount
    db.commit()
    if claimed != 1:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Invalid or expired handoff code')

    user = db.get(User, entry.user_id)
    if user is None or not identity_is_current(user):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Invalid or expired handoff code')

    _log_auth_event(db, 'INFO', f'login handoff redeemed for user {user.username}')
    db.commit()
    return _handoff_identity(user)


def _handoff_identity(user: User) -> HandoffExchangeResponse:
    return HandoffExchangeResponse(
        subject=user.id,
        username=user.username,
        email=user.email,
        team=user.team_id,
        teams=user.team_ids,
        is_admin=user.role == UserRole.ADMIN,
        locale=user.locale,
    )


@router_public.get('/handoff/identity/{user_id}', response_model=HandoffExchangeResponse)
def current_handoff_identity(user_id: str, request: Request, db: Session = Depends(get_db)) -> HandoffExchangeResponse:
    secret = settings.handoff_secret
    if not secret:
        raise HTTPException(status_code=503, detail='service misconfigured')
    if not hmac.compare_digest(request.headers.get(_HANDOFF_SECRET_HEADER, '').encode(), secret.encode()):
        raise HTTPException(status_code=401, detail='Invalid handoff credentials')
    user = db.get(User, user_id)
    # Weave-API asks on every chat request: an OIDC account whose last IdP
    # login is older than the revalidation window is unavailable.
    if user is None or not identity_is_current(user):
        raise HTTPException(status_code=404, detail='Identity unavailable')
    return _handoff_identity(user)


@router_public.put('/handoff/identity/{user_id}/locale', status_code=status.HTTP_204_NO_CONTENT)
def update_handoff_identity_locale(
    user_id: str, payload: LocaleUpdateRequest, request: Request, db: Session = Depends(get_db)
) -> Response:
    """Server-to-server locale sync -- lets Weave-API push a locale change
    made on its side back onto the Weave-Ingest identity it's mirroring.

    Authenticated exactly like GET /handoff/identity/{user_id} above (same
    shared-secret header, constant-time compare, 503 if unconfigured, 401 on
    a wrong secret, 404 for an unknown/inactive user). The handoff secret
    authorizes ONLY this one write -- setting `locale` -- nothing else about
    the user row, and no other endpoint.
    """
    secret = settings.handoff_secret
    if not secret:
        raise HTTPException(status_code=503, detail='service misconfigured')
    if not hmac.compare_digest(request.headers.get(_HANDOFF_SECRET_HEADER, '').encode(), secret.encode()):
        raise HTTPException(status_code=401, detail='Invalid handoff credentials')
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=404, detail='Identity unavailable')
    user.locale = payload.locale
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- admin: users --------------------------------------------------------------

@router_admin.get('/users', response_model=AdminUserListResponse)
def admin_list_users(db: Session = Depends(get_db)) -> AdminUserListResponse:
    users = db.scalars(select(User).order_by(User.created_at)).all()
    return AdminUserListResponse(items=[_user_response(u, db) for u in users])


@router_admin.post('/users', response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def admin_create_user(payload: AdminUserCreateRequest, db: Session = Depends(get_db)) -> UserResponse:
    username = payload.username.strip().lower()
    email = payload.email.strip()
    if db.scalar(select(User.id).where(User.username == username)) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Username already exists')
    if db.scalar(select(User.id).where(func.lower(User.email) == email.lower())) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Email already exists')
    if payload.team_id and db.get(Team, payload.team_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Team not found')

    user = User(
        username=username,
        email=email,
        password_hash=hash_password(payload.password) if payload.password else None,
        role=payload.role,
        team_id=payload.team_id,
        is_active=payload.is_active,
    )
    _set_user_teams(db, user, payload.team_ids, payload.team_id, payload.team_roles)
    db.add(user)
    db.commit()
    return _user_response(user, db)


@router_admin.patch('/users/{user_id}', response_model=UserResponse)
def admin_update_user(
    user_id: str,
    payload: AdminUserUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> UserResponse:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='User not found')

    if user.role == UserRole.ADMIN and user.is_active:
        would_demote = payload.role is not None and payload.role != UserRole.ADMIN
        would_deactivate = payload.is_active is False
        if (would_demote or would_deactivate) and _count_active_admins(db, exclude_user_id=user.id) < 1:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail='Cannot demote or deactivate the last active admin'
            )

    if payload.email is not None:
        email = payload.email.strip()
        conflict = db.scalar(select(User.id).where(func.lower(User.email) == email.lower(), User.id != user.id))
        if conflict is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Email already exists')
        user.email = email
    provider_missing = user.oidc_subject is not None and (user.oidc_provider_id is None or user.oidc_assignment_pending)
    if payload.oidc_provider_id is not None:
        if not provider_missing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail='Only an account without a confirmed provider can be assigned to a provider'
            )
        if db.get(AuthProvider, payload.oidc_provider_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Provider not found')
        if db.scalar(select(User.id).where(
            User.id != user.id,
            User.oidc_provider_id == payload.oidc_provider_id,
            or_(
                User.oidc_subject == user.oidc_subject,
                and_(User.oidc_object_id.is_not(None), User.oidc_object_id == user.oidc_object_id),
            ),
        )) is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail='This identity already belongs to another account of the provider'
            )
        user.oidc_provider_id = payload.oidc_provider_id
        user.oidc_validated_at = None
        user.oidc_assignment_pending = True
    if payload.password is not None:
        if provider_missing and payload.oidc_provider_id is None:
            user.oidc_provider_id = None
            user.oidc_subject = None
            user.oidc_object_id = None
            user.oidc_validated_at = None
            user.oidc_assignment_pending = False
            user.role_from_oidc = False
        user.password_hash = hash_password(payload.password)
        # A reset password signs the person out everywhere and revokes their
        # personal API tokens (same transaction). An admin resetting their
        # own password keeps the session this request came in on.
        sessions = delete(SessionModel).where(SessionModel.user_id == user.id)
        current_token = request.cookies.get(session_cookie_name())
        if user.id == admin.id and current_token:
            sessions = sessions.where(SessionModel.token_hash != hash_session_token(current_token))
        db.execute(sessions)
        db.execute(delete(ApiToken).where(ApiToken.user_id == user.id))
    if payload.role is not None:
        user.role = payload.role
        user.role_from_oidc = False
    if payload.clear_team:
        _set_user_teams(db, user, [], None, {})
    elif payload.team_ids is not None or payload.team_id is not None:
        _set_user_teams(db, user, payload.team_ids, payload.team_id, payload.team_roles)
    if payload.is_active is not None:
        user.is_active = payload.is_active

    db.commit()
    return _user_response(user, db)


def _set_user_teams(db: Session, user: User, team_ids: list[str] | None, primary: str | None, roles: dict[str, str] | None = None) -> None:
    selected = list(dict.fromkeys(
        team_ids if team_ids is not None else
        [member_id for member_id in user.team_ids if member_id != user.team_id] + ([primary] if primary else [])
    ))
    if primary and primary not in selected:
        raise HTTPException(status_code=422, detail='Primary team must be a membership')
    teams = db.scalars(select(Team).where(Team.id.in_(selected))).all() if selected else []
    if len(teams) != len(selected):
        raise HTTPException(status_code=404, detail='Team not found')
    if roles is None:
        roles = dict(db.execute(select(user_teams.c.team_id, user_teams.c.role).where(user_teams.c.user_id == user.id)).all())
        roles = {team_id: role for team_id, role in roles.items() if team_id in selected}
    if set(roles) - set(selected) or any(role not in {'member', 'reader'} for role in roles.values()):
        raise HTTPException(status_code=422, detail='Team roles must be member or reader and reference memberships')
    # A synced membership the admin keeps stays synced (see _sync_oidc_groups).
    sources = dict(db.execute(
        select(user_teams.c.team_id, user_teams.c.oidc_provider_id).where(user_teams.c.user_id == user.id)
    ).all())
    db.execute(delete(user_teams).where(user_teams.c.user_id == user.id))
    if teams:
        db.execute(user_teams.insert(), [
            {'user_id': user.id, 'team_id': team.id, 'role': roles.get(team.id, 'member'),
             'oidc_provider_id': sources.get(team.id)}
            for team in teams
        ])
    user.team_id = primary or (user.team_id if user.team_id in selected else next(iter(selected), None))


def _owned(db: Session, user_id: str) -> UserOwnershipResponse:
    """Every collection and bot ``user_id`` owns, flagging where nobody else does."""
    collections = []
    for grant in db.scalars(
        select(CollectionGrant).where(CollectionGrant.user_id == user_id, CollectionGrant.role == CollectionRole.OWNER)
    ).all():
        others = [g for g in grant.collection.grants if g.role == CollectionRole.OWNER and g.user_id != user_id]
        collections.append(OwnedItem(id=grant.collection_id, name=grant.collection.name, sole_owner=not others))
    bots = []
    for grant in db.scalars(select(BotGrant).where(BotGrant.user_id == user_id, BotGrant.role == BotRole.OWNER)).all():
        others = [g for g in grant.bot.grants if g.role == BotRole.OWNER and g.user_id != user_id]
        bots.append(OwnedItem(id=grant.bot_id, name=grant.bot.name, sole_owner=not others))
    return UserOwnershipResponse(
        collections=sorted(collections, key=lambda item: item.name.lower()),
        bots=sorted(bots, key=lambda item: item.name.lower()),
    )


@router_admin.get('/users/{user_id}/ownership', response_model=UserOwnershipResponse)
def admin_user_ownership(user_id: str, db: Session = Depends(get_db)) -> UserOwnershipResponse:
    if db.get(User, user_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='User not found')
    return _owned(db, user_id)


def _transfer_ownership(db: Session, user: User, successor: User) -> None:
    """The successor becomes owner wherever ``user`` was (ADR 0008)."""
    for grant in db.scalars(
        select(CollectionGrant).where(CollectionGrant.user_id == user.id, CollectionGrant.role == CollectionRole.OWNER)
    ).all():
        existing = next((g for g in grant.collection.grants if g.user_id == successor.id), None)
        if existing is not None:
            existing.role = CollectionRole.OWNER
        else:
            grant.collection.grants.append(CollectionGrant(user_id=successor.id, role=CollectionRole.OWNER))
    for grant in db.scalars(select(BotGrant).where(BotGrant.user_id == user.id, BotGrant.role == BotRole.OWNER)).all():
        existing = next((g for g in grant.bot.grants if g.user_id == successor.id), None)
        if existing is not None:
            existing.role = BotRole.OWNER
        else:
            grant.bot.grants.append(BotGrant(user_id=successor.id, role=BotRole.OWNER))


@router_admin.delete('/users/{user_id}')
def admin_delete_user(user_id: str, successor_id: str | None = None, db: Session = Depends(get_db)) -> dict[str, str]:
    """Delete an account. Its grants go with it; where it is the last owner
    of a knowledge space or bot, `successor_id` names the person who takes
    over all of its owner roles (409 without one, ADR 0008)."""
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='User not found')
    if user.role == UserRole.ADMIN and user.is_active and _count_active_admins(db, exclude_user_id=user.id) < 1:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Cannot delete the last active admin')
    owned = _owned(db, user.id)
    sole = [item.name for item in owned.collections + owned.bots if item.sole_owner]
    if successor_id:
        successor = db.get(User, successor_id)
        if successor is None or successor.id == user.id or not successor.is_active:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Successor must be another active user')
        _transfer_ownership(db, user, successor)
    elif sole:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f'Last owner of: {", ".join(sole)}. Choose a successor.',
        )
    # Every space the person was named in changes its registry entry.
    changed_slugs = list(db.scalars(
        select(Collection.slug)
        .join(CollectionGrant, CollectionGrant.collection_id == Collection.id)
        .where(CollectionGrant.user_id == user.id)
        .distinct()
    ).all())
    db.delete(user)
    db.commit()
    try:
        if publication_tasks.publication_configured():
            for slug in changed_slugs:
                publication_tasks.notify_collection_registry_changed.delay(slug)
    except Exception:  # pragma: no cover - notification must never break a delete
        logger.exception('Knowledge registry notification failed after user delete %s', user_id)
    return {'status': 'deleted'}


# --- admin: teams ----------------------------------------------------------------

@router_bot_admin.get('/teams', response_model=TeamListResponse)
def admin_list_teams(db: Session = Depends(get_db)) -> TeamListResponse:
    teams = db.scalars(select(Team).order_by(Team.name)).all()
    return TeamListResponse(items=[_team_response(t) for t in teams])


@router_admin.post('/teams', response_model=TeamResponse, status_code=status.HTTP_201_CREATED)
def admin_create_team(payload: TeamCreateRequest, db: Session = Depends(get_db)) -> TeamResponse:
    name = payload.name.strip()
    if db.scalar(select(Team.id).where(Team.name == name)) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Team already exists')
    team = Team(name=name)
    db.add(team)
    db.commit()
    return _team_response(team)


@router_admin.patch('/teams/{team_id}', response_model=TeamResponse)
def admin_update_team(team_id: str, payload: TeamUpdateRequest, db: Session = Depends(get_db)) -> TeamResponse:
    team = db.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Team not found')
    name = payload.name.strip()
    conflict = db.scalar(select(Team.id).where(Team.name == name, Team.id != team.id))
    if conflict is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Team already exists')
    team.name = name
    # Other services know teams only by id, so a rename changes
    # neither the collection registry nor Runtime's bot permissions.
    db.commit()
    return _team_response(team)


@router_admin.get('/teams/{team_id}/usage', response_model=TeamUsageResponse)
def admin_team_usage(team_id: str, db: Session = Depends(get_db)) -> TeamUsageResponse:
    team = db.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Team not found')
    members = db.scalar(
        select(func.count(func.distinct(User.id))).where(
            or_(User.team_id == team.id, User.id.in_(select(user_teams.c.user_id).where(user_teams.c.team_id == team.id)))
        )
    ) or 0
    grants = db.scalars(select(CollectionGrant).where(CollectionGrant.team_id == team.id)).all()
    responsible = db.scalars(select(Collection).where(Collection.responsible_team_id == team.id)).all()
    bots = db.scalars(select(ManagedBot).join(BotGrant, BotGrant.bot_id == ManagedBot.id).where(BotGrant.team_id == team.id)).all()
    return TeamUsageResponse(
        member_count=int(members),
        collections=[TeamUsageItem(id=g.collection_id, name=g.collection.name, role=g.role.value) for g in grants],
        responsible_for=[TeamUsageItem(id=c.id, name=c.name) for c in responsible],
        bots=[TeamUsageItem(id=b.id, name=b.name) for b in bots],
    )


@router_admin.delete('/teams/{team_id}')
def admin_delete_team(team_id: str, db: Session = Depends(get_db)) -> dict[str, str]:
    team = db.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Team not found')
    # The team's collection grants go with it (FK cascade); Knowledge must
    # re-pull the registry of every space it was named in.
    changed_collection_slugs = team_grant_collection_slugs(db, team.id)
    db.delete(team)
    db.commit()
    try:
        if publication_tasks.publication_configured():
            for slug in changed_collection_slugs:
                publication_tasks.notify_collection_registry_changed.delay(slug)
    except Exception:  # pragma: no cover - notification must never break a delete
        logger.exception('Knowledge registry notification failed after team delete %s', team_id)
    return {'status': 'deleted'}


# --- admin: OIDC providers ---------------------------------------------------------

@router_admin.get('/providers', response_model=ProviderListResponse)
def admin_list_providers(db: Session = Depends(get_db)) -> ProviderListResponse:
    providers = db.scalars(select(AuthProvider).order_by(AuthProvider.slug)).all()
    return ProviderListResponse(items=[_provider_response(p) for p in providers])


@router_admin.post('/providers', response_model=ProviderAdminResponse, status_code=status.HTTP_201_CREATED)
def admin_create_provider(payload: ProviderCreateRequest, db: Session = Depends(get_db)) -> ProviderAdminResponse:
    slug = payload.slug.strip().lower()
    if db.scalar(select(AuthProvider.id).where(AuthProvider.slug == slug)) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Provider slug already exists')
    provider = AuthProvider(
        slug=slug,
        display_name=payload.display_name.strip(),
        issuer_url=payload.issuer_url.strip(),
        client_id=payload.client_id.strip(),
        client_secret_encrypted=encrypt_client_secret(payload.client_secret),
        enabled=payload.enabled,
        scopes=payload.scopes.strip() or 'openid profile email',
        use_email_as_username=payload.use_email_as_username,
        sync_groups=payload.sync_groups,
        groups_claim=payload.groups_claim.strip() or 'groups',
        admin_group=(payload.admin_group or '').strip() or None,
        bot_admin_group=(payload.bot_admin_group or '').strip() or None,
        access_group=(payload.access_group or '').strip() or None,
        access_denied_message=(payload.access_denied_message or '').strip() or None,
    )
    db.add(provider)
    db.commit()
    return _provider_response(provider)


@router_admin.patch('/providers/{provider_id}', response_model=ProviderAdminResponse)
def admin_update_provider(
    provider_id: str, payload: ProviderUpdateRequest, db: Session = Depends(get_db)
) -> ProviderAdminResponse:
    provider = db.get(AuthProvider, provider_id)
    if provider is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Provider not found')
    if payload.enabled is False and provider.enabled:
        _require_admin_without_provider(db, provider)
    if payload.display_name is not None:
        provider.display_name = payload.display_name.strip()
    if payload.issuer_url is not None:
        issuer_url = payload.issuer_url.strip()
        if issuer_url.rstrip('/') != provider.issuer_url.rstrip('/') and not payload.client_secret:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='A new issuer URL requires the client secret to be re-entered'
            )
        provider.issuer_url = issuer_url
    if payload.client_id is not None:
        provider.client_id = payload.client_id.strip()
    if payload.client_secret is not None:
        provider.client_secret_encrypted = encrypt_client_secret(payload.client_secret)
    if payload.enabled is not None:
        provider.enabled = payload.enabled
    if payload.scopes is not None:
        provider.scopes = payload.scopes.strip() or 'openid profile email'
    if payload.use_email_as_username is not None:
        provider.use_email_as_username = payload.use_email_as_username
    if payload.sync_groups is not None:
        provider.sync_groups = payload.sync_groups
    if payload.groups_claim is not None:
        provider.groups_claim = payload.groups_claim.strip() or 'groups'
    if payload.admin_group is not None:
        provider.admin_group = payload.admin_group.strip() or None
    if payload.bot_admin_group is not None:
        provider.bot_admin_group = payload.bot_admin_group.strip() or None
    if payload.access_group is not None:
        provider.access_group = payload.access_group.strip() or None
    if payload.access_denied_message is not None:
        provider.access_denied_message = payload.access_denied_message.strip() or None
    db.commit()
    return _provider_response(provider)


@router_admin.delete('/providers/{provider_id}')
def admin_delete_provider(provider_id: str, db: Session = Depends(get_db)) -> dict[str, str]:
    provider = db.get(AuthProvider, provider_id)
    if provider is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Provider not found')
    _require_admin_without_provider(db, provider)
    db.delete(provider)
    db.commit()
    return {'status': 'deleted'}


@router_admin.post('/providers/{provider_id}/test', response_model=ProviderTestResponse)
def admin_test_provider(provider_id: str, db: Session = Depends(get_db)) -> ProviderTestResponse:
    provider = db.get(AuthProvider, provider_id)
    if provider is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Provider not found')
    try:
        discovery = get_discovery_document(provider.issuer_url)
    except OIDCError as exc:
        return ProviderTestResponse(ok=False, detail=str(exc))
    return ProviderTestResponse(
        ok=True,
        issuer=discovery.get('issuer'),
        authorization_endpoint=discovery.get('authorization_endpoint'),
        token_endpoint=discovery.get('token_endpoint'),
    )


# --- admin: VL connections -------------------------------------------------------
#
# Admin-managed OpenAI-compatible vision-API endpoints, selectable as
# 'vl:<id>' profiles, also as variants of the portal profile comparison
# (see app/api/portal_benchmark.py, app/models/models.VlConnection).
# Mirrors the OIDC-providers admin block above 1:1, PUT instead of PATCH for
# the update verb per the API contract.

def _normalize_vl_base_url(raw: str) -> str:
    """Same shape rules as import_routes._normalize_base_url (scheme must be
    http/https, host present, no embedded credentials, no query/fragment,
    trailing slash stripped) -- duplicated locally rather than imported from
    import_routes.py to avoid a cross-feature import into this otherwise
    unrelated router module. Deliberately does NOT apply import_routes'
    SSRF host-blocking: admin-entered VL endpoints are expected to be
    internal/private (self-hosted vLLM/Ollama/etc.)."""
    value = raw.strip()
    try:
        parts = urlsplit(value)
        if parts.port == 0 or parts.netloc.endswith(':'):
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='base_url has an invalid port') from None
    if parts.scheme not in ('http', 'https'):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='base_url must use http or https')
    if not parts.hostname:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='base_url must include a host')
    if parts.username or parts.password:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='base_url must not embed credentials'
        )
    if parts.query or parts.fragment:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='base_url must not contain a query or fragment'
        )
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"


def _vl_connection_response(connection: VlConnection) -> VlConnectionAdminResponse:
    return VlConnectionAdminResponse(
        id=connection.id,
        name=connection.name,
        base_url=connection.base_url,
        model=connection.model,
        has_api_key=bool(connection.api_key_encrypted),
        system_prompt=connection.system_prompt,
        enabled=connection.enabled,
        created_at=connection.created_at,
        updated_at=connection.updated_at,
    )


@router_admin.get('/vl-connections', response_model=VlConnectionAdminListResponse)
def admin_list_vl_connections(request: Request, db: Session = Depends(get_db)) -> VlConnectionAdminListResponse:
    enforce_rate_limit(request)
    connections = db.scalars(select(VlConnection).order_by(VlConnection.name)).all()
    return VlConnectionAdminListResponse(items=[_vl_connection_response(c) for c in connections])


@router_admin.post('/vl-connections', response_model=VlConnectionAdminResponse, status_code=status.HTTP_201_CREATED)
def admin_create_vl_connection(
    payload: VlConnectionCreateRequest, request: Request, db: Session = Depends(get_db)
) -> VlConnectionAdminResponse:
    enforce_rate_limit(request)
    connection = VlConnection(
        name=payload.name.strip(),
        base_url=_normalize_vl_base_url(payload.base_url),
        model=payload.model.strip(),
        api_key_encrypted=encrypt_vl_api_key(payload.api_key),
        system_prompt=payload.system_prompt,
        enabled=payload.enabled,
    )
    db.add(connection)
    db.commit()
    return _vl_connection_response(connection)


@router_admin.put('/vl-connections/{connection_id}', response_model=VlConnectionAdminResponse)
def admin_update_vl_connection(
    connection_id: str, payload: VlConnectionUpdateRequest, request: Request, db: Session = Depends(get_db)
) -> VlConnectionAdminResponse:
    enforce_rate_limit(request)
    connection = db.get(VlConnection, connection_id)
    if connection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='VL connection not found')
    if payload.name is not None:
        connection.name = payload.name.strip()
    if payload.base_url is not None:
        base_url = _normalize_vl_base_url(payload.base_url)
        if base_url != connection.base_url and not payload.api_key:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='A new base URL requires the API key to be re-entered'
            )
        connection.base_url = base_url
    if payload.model is not None:
        connection.model = payload.model.strip()
    # Write-only update contract: omitted or null api_key keeps the stored one.
    if payload.api_key:
        connection.api_key_encrypted = encrypt_vl_api_key(payload.api_key)
    if payload.system_prompt is not None:
        connection.system_prompt = payload.system_prompt
    if payload.enabled is not None:
        connection.enabled = payload.enabled
    db.commit()
    return _vl_connection_response(connection)


@router_admin.delete('/vl-connections/{connection_id}')
def admin_delete_vl_connection(connection_id: str, request: Request, db: Session = Depends(get_db)) -> dict[str, str]:
    enforce_rate_limit(request)
    connection = db.get(VlConnection, connection_id)
    if connection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='VL connection not found')
    # No cascade needed: Job only holds a loose vl_connection_id string in
    # processing_info.settings, not a FK, so a still-referenced connection
    # simply produces the graceful 'VL connection is no longer available'
    # job failure in app/workers/tasks.py, not an integrity error.
    db.delete(connection)
    db.commit()
    return {'status': 'deleted'}


@router_admin.post('/vl-connections/{connection_id}/test', response_model=VlConnectionTestResponse)
def admin_test_vl_connection(
    connection_id: str, request: Request, db: Session = Depends(get_db)
) -> VlConnectionTestResponse:
    enforce_rate_limit(request)
    connection = db.get(VlConnection, connection_id)
    if connection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='VL connection not found')

    try:
        api_key = decrypt_vl_api_key(connection.api_key_encrypted)
    except ValueError:
        return VlConnectionTestResponse(
            ok=False,
            detail='Stored API key could not be decrypted (SECRET_KEY changed?); the key must be re-entered',
            latency_ms=None,
        )

    result = paddle_service.test_vl_connection(
        connection.base_url, connection.model, api_key, connection.system_prompt
    )
    return VlConnectionTestResponse(**result)


# --- admin: legacy job claiming ---------------------------------------------------

@router_admin.post('/jobs/claim-ownerless', response_model=ClaimOwnerlessResponse)
def admin_claim_ownerless_jobs(payload: ClaimOwnerlessRequest, db: Session = Depends(get_db)) -> ClaimOwnerlessResponse:
    target_user = db.get(User, payload.owner_id)
    if target_user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='User not found')
    # A technical identity's upload has no owner_id either, but is not ownerless.
    result = db.execute(
        update(Job)
        .where(Job.owner_id.is_(None), Job.technical_identity_id.is_(None))
        .values(owner_id=payload.owner_id)
    )
    db.commit()
    return ClaimOwnerlessResponse(claimed=result.rowcount or 0)


# --- admin: worker logs ------------------------------------------------------
#
# Read side of app/workers/log_capture.py's WorkerLogDBHandler, which is the
# only writer (see that module for how/why records land in
# worker_log_entries). `level` is a floor, not an exact match -- e.g.
# level=WARNING returns WARNING, ERROR, and CRITICAL rows.

_WORKER_LOG_LEVEL_ORDER = ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')
_WORKER_LOG_PAGE_LIMIT_DEFAULT = 200
_WORKER_LOG_PAGE_LIMIT_MAX = 500


def _worker_log_response(entry: WorkerLogEntry) -> WorkerLogEntryResponse:
    return WorkerLogEntryResponse(
        id=entry.id,
        created_at=entry.created_at,
        level=entry.level,
        service=entry.service,
        logger_name=entry.logger_name,
        worker_name=entry.worker_name,
        task_id=entry.task_id,
        task_name=entry.task_name,
        job_id=entry.job_id,
        message=entry.message,
        exc_text=entry.exc_text,
    )


@router_admin.get('/worker-logs', response_model=WorkerLogListResponse)
def admin_list_worker_logs(
    db: Session = Depends(get_db),
    level: WorkerLogLevel | None = None,
    worker: str | None = None,
    service: str | None = None,
    job_id: str | None = None,
    q: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = Query(default=_WORKER_LOG_PAGE_LIMIT_DEFAULT, ge=1, le=_WORKER_LOG_PAGE_LIMIT_MAX),
    offset: int = Query(default=0, ge=0),
) -> WorkerLogListResponse:
    conditions = []
    if level is not None:
        floor_idx = _WORKER_LOG_LEVEL_ORDER.index(level.value)
        conditions.append(WorkerLogEntry.level.in_(_WORKER_LOG_LEVEL_ORDER[floor_idx:]))
    if worker:
        conditions.append(WorkerLogEntry.worker_name == worker)
    if service:
        conditions.append(WorkerLogEntry.service == service)
    if job_id:
        conditions.append(WorkerLogEntry.job_id == job_id)
    if q:
        conditions.append(WorkerLogEntry.message.ilike(f'%{q}%'))
    if since is not None:
        conditions.append(WorkerLogEntry.created_at >= since)
    if until is not None:
        conditions.append(WorkerLogEntry.created_at <= until)

    total = db.scalar(select(func.count(WorkerLogEntry.id)).where(*conditions)) or 0
    rows = db.scalars(
        select(WorkerLogEntry)
        .where(*conditions)
        # id DESC as a tiebreak keeps ordering deterministic across pages
        # when several records share a created_at (same-millisecond writes).
        .order_by(WorkerLogEntry.created_at.desc(), WorkerLogEntry.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return WorkerLogListResponse(items=[_worker_log_response(row) for row in rows], total=total)
