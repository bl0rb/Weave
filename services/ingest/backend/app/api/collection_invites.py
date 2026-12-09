"""Invitation links to knowledge spaces ("Einladungslinks", migration 0076).

An owner creates a reusable link that names one role, `member` or
`reader`. Whoever holds the link can register a new account or, signed in,
ask to join. Either way, using the link only records a *pending* join
request: it grants nothing until an owner approves it, and an owner may
reject it instead. Revoking (deleting) a link makes it unusable at once;
requests already made through it stay for the owners to decide.

Who may do what, and why (all checked here, on the server):

- Creating, listing and revoking links, and deciding on requests: owners
  of the space, and admins (owners everywhere, see collection_role()). In
  ADR 0008 only owners manage a space's grants (PATCH /collections/{id}),
  and a link is a way of handing out a grant. If a member could create
  one, the member role would gain a right it does not have today. So
  members and readers cannot create links at all. That also means no one
  can create a link granting more than they hold themselves; the creation
  check below asserts this anyway.
- A link never grants `owner`: the request schema, this module and a
  database check constraint all refuse it. Owner rights are only given by
  hand, by an owner, through the space's access list.
- Creating a link needs a browser session: a link is a credential, and,
  as with API tokens, a personal API token must not be able to mint one.
- The token is 256 bits from `secrets`, carried in the link's URL
  fragment (never sent to a server by the browser), and stored only as its
  sha256 like session and API tokens. Optional lifetime: 1-365 days.
"""

import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.auth import _create_session, _log_auth_event
from app.api.deps import aware_utc, get_current_user, origin_guard
from app.api.routes import (
    _require_collection_owner_control,
    _require_visible_collection,
)
from app.database.session import get_db
from app.models.models import (
    INVITE_ROLES,
    Collection,
    CollectionGrant,
    CollectionInvite,
    CollectionJoinRequest,
    CollectionRole,
    JoinRequestStatus,
    User,
    UserRole,
)
from app.schemas.collection_invites import (
    InviteCreateRequest,
    InviteCreateResponse,
    InviteListResponse,
    InvitePreviewResponse,
    InviteRegisterRequest,
    InviteResponse,
    InviteTokenRequest,
    JoinDecisionRequest,
    JoinRequestListResponse,
    JoinRequestResponse,
    JoinResult,
    OwnJoinRequestListResponse,
    OwnJoinRequestResponse,
)
from app.services.collection_access import (
    collection_role,
    role_at_least,
    user_team_roles,
)
from app.services.security import enforce_rate_limit, hash_password, hash_session_token
from app.workers import publication_tasks

logger = logging.getLogger(__name__)

# Owner side: mounted behind require_knowledge_access + origin_guard (main.py).
router = APIRouter(prefix='/api/v1', tags=['collection-invites'])
# Invitee side: no knowledge access needed -- the person has none yet.
router_public = APIRouter(prefix='/api/v1/auth/invites', tags=['auth'], dependencies=[Depends(origin_guard)])
router_authenticated = APIRouter(
    prefix='/api/v1/auth', tags=['auth'], dependencies=[Depends(get_current_user), Depends(origin_guard)]
)

# Recognisable to secret scanners; the random part is 256 bits.
INVITE_TOKEN_PREFIX = 'wsi_'
# One answer for every unusable token (unknown, revoked, expired, malformed):
# the response never says which.
INVALID_INVITE_DETAIL = 'Invitation link is invalid or has expired'
# Accounts registered through a link get no real address (see
# InviteRegisterRequest): `<username>@invite.invalid`, a reserved TLD that no
# identity provider ever asserts, so it can never collide with an SSO login.
INVITE_EMAIL_DOMAIN = 'invite.invalid'
# Uses of a link per client and minute, on top of the general rate limit.
_INVITE_USES_PER_MINUTE = 20


def generate_invite_token() -> str:
    return f'{INVITE_TOKEN_PREFIX}{secrets.token_urlsafe(32)}'


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _expired(invite: CollectionInvite, now: datetime) -> bool:
    return invite.expires_at is not None and aware_utc(invite.expires_at) <= now


def _valid_invite(db: Session, token: str) -> CollectionInvite:
    token = token.strip()
    invite = None
    if token.startswith(INVITE_TOKEN_PREFIX):
        invite = db.scalar(select(CollectionInvite).where(CollectionInvite.token_hash == hash_session_token(token)))
    if invite is None or _expired(invite, _now()) or invite.role not in INVITE_ROLES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=INVALID_INVITE_DETAIL)
    return invite


def _owned_collection(db: Session, collection_id: str, user: User) -> Collection:
    """404 for a space the caller cannot see, 403 for one they see but do
    not own -- the same answers as PATCH /collections/{id}."""
    collection = db.get(Collection, collection_id)
    if collection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Collection not found')
    _require_visible_collection(db, collection, user)
    _require_collection_owner_control(db, collection, user)
    return collection


def _notify_registry(collection: Collection) -> None:
    """Same nudge as PATCH /collections/{id}: Knowledge pulls the registry,
    whose `read_users` now names the approved person."""
    try:
        if publication_tasks.publication_configured():
            publication_tasks.notify_collection_registry_changed.delay(collection.slug)
    except Exception:  # pragma: no cover - notification must never break the decision
        logger.exception('Knowledge registry notification failed for collection %s', collection.id)


def _invite_response(invite: CollectionInvite, pending: int, now: datetime) -> InviteResponse:
    return InviteResponse(
        id=invite.id,
        collection_id=invite.collection_id,
        role=invite.role,
        created_at=invite.created_at,
        expires_at=invite.expires_at,
        expired=_expired(invite, now),
        created_by=invite.created_by.username if invite.created_by else None,
        pending_count=pending,
    )


def _join_request_response(db: Session, join_request: CollectionJoinRequest) -> JoinRequestResponse:
    person = join_request.user
    decided_by = db.get(User, join_request.decided_by_id) if join_request.decided_by_id else None
    return JoinRequestResponse(
        id=join_request.id,
        collection_id=join_request.collection_id,
        collection_name=join_request.collection.name,
        user_id=person.id,
        username=person.username,
        team=person.team.name if person.team else None,
        account_type='sso' if person.oidc_provider_id or person.oidc_subject else 'local',
        registered_via_invite=join_request.registered_via_invite,
        role=join_request.role,
        status=join_request.status,
        created_at=join_request.created_at,
        decided_at=join_request.decided_at,
        decided_by=decided_by.username if decided_by else None,
    )


def _own_response(join_request: CollectionJoinRequest) -> OwnJoinRequestResponse:
    return OwnJoinRequestResponse(
        id=join_request.id,
        collection_name=join_request.collection.name,
        role=join_request.role,
        status=join_request.status,
        created_at=join_request.created_at,
        decided_at=join_request.decided_at,
    )


def _open_request(
    db: Session, invite: CollectionInvite, user: User, *, registered_via_invite: bool
) -> CollectionJoinRequest:
    """Record (or reopen) the person's pending request for the link's role.
    One row per person and space: a later link wins, an earlier decision is
    cleared -- it is a new request that an owner decides afresh."""
    join_request = db.scalar(
        select(CollectionJoinRequest).where(
            CollectionJoinRequest.collection_id == invite.collection_id,
            CollectionJoinRequest.user_id == user.id,
        )
    )
    if join_request is None:
        # The hint belongs to the account: one created through any link stays
        # marked in every space it asks to join.
        registered_via_invite = registered_via_invite or db.scalar(
            select(CollectionJoinRequest.id)
            .where(CollectionJoinRequest.user_id == user.id, CollectionJoinRequest.registered_via_invite.is_(True))
            .limit(1)
        ) is not None
        join_request = CollectionJoinRequest(
            collection_id=invite.collection_id, user_id=user.id, registered_via_invite=registered_via_invite
        )
        db.add(join_request)
    join_request.invite_id = invite.id
    join_request.role = invite.role
    join_request.status = JoinRequestStatus.PENDING
    join_request.created_at = _now()
    join_request.decided_at = None
    join_request.decided_by_id = None
    join_request.collection = invite.collection
    join_request.user = user
    return join_request


# --- owner side ---------------------------------------------------------------

@router.get('/collections/{collection_id}/invites', response_model=InviteListResponse)
def list_invites(collection_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> InviteListResponse:
    collection = _owned_collection(db, collection_id, user)
    invites = db.scalars(
        select(CollectionInvite)
        .where(CollectionInvite.collection_id == collection.id)
        .order_by(CollectionInvite.created_at.desc())
    ).all()
    pending = dict(db.execute(
        select(CollectionJoinRequest.invite_id, func.count(CollectionJoinRequest.id))
        .where(
            CollectionJoinRequest.collection_id == collection.id,
            CollectionJoinRequest.status == JoinRequestStatus.PENDING,
            CollectionJoinRequest.invite_id.is_not(None),
        )
        .group_by(CollectionJoinRequest.invite_id)
    ).all())
    now = _now()
    return InviteListResponse(items=[_invite_response(invite, pending.get(invite.id, 0), now) for invite in invites])


@router.post(
    '/collections/{collection_id}/invites', response_model=InviteCreateResponse, status_code=status.HTTP_201_CREATED
)
def create_invite(
    collection_id: str,
    payload: InviteCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> InviteCreateResponse:
    if (request.headers.get('authorization') or '').lower().startswith('bearer '):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='API tokens cannot create invitation links; use a browser session',
        )
    enforce_rate_limit(request)
    collection = _owned_collection(db, collection_id, user)
    role = CollectionRole(payload.role)
    # Defense in depth behind the schema: never owner, and never more than
    # the creator holds (an owner holds every invitable role).
    if role not in INVITE_ROLES or not role_at_least(collection_role(db, collection, user), role):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='This role cannot be granted by a link')
    token = generate_invite_token()
    now = _now()
    invite = CollectionInvite(
        collection_id=collection.id,
        token_hash=hash_session_token(token),
        role=role,
        created_by_id=user.id,
        created_at=now,
        expires_at=now + timedelta(days=payload.expires_in_days) if payload.expires_in_days else None,
    )
    db.add(invite)
    _log_auth_event(db, 'INFO', f'user {user.username} created a {role.value} invitation link for collection {collection.slug}')
    db.commit()
    db.refresh(invite)
    return InviteCreateResponse(invite=_invite_response(invite, 0, now), token=token)


@router.delete('/collections/{collection_id}/invites/{invite_id}', status_code=status.HTTP_204_NO_CONTENT)
def delete_invite(
    collection_id: str,
    invite_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    enforce_rate_limit(request)
    collection = _owned_collection(db, collection_id, user)
    invite = db.scalar(
        select(CollectionInvite).where(CollectionInvite.id == invite_id, CollectionInvite.collection_id == collection.id)
    )
    if invite is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Invitation link not found')
    db.delete(invite)
    _log_auth_event(db, 'INFO', f'user {user.username} revoked an invitation link for collection {collection.slug}')
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get('/collections/{collection_id}/join-requests', response_model=JoinRequestListResponse)
def list_collection_join_requests(
    collection_id: str,
    request_status: Literal['pending', 'all'] = Query(default='pending', alias='status'),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> JoinRequestListResponse:
    collection = _owned_collection(db, collection_id, user)
    query = select(CollectionJoinRequest).where(CollectionJoinRequest.collection_id == collection.id)
    if request_status == 'pending':
        query = query.where(CollectionJoinRequest.status == JoinRequestStatus.PENDING)
    rows = db.scalars(query.order_by(CollectionJoinRequest.created_at.desc())).all()
    return JoinRequestListResponse(items=[_join_request_response(db, row) for row in rows])


@router.get('/join-requests', response_model=JoinRequestListResponse)
def list_pending_join_requests(
    db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> JoinRequestListResponse:
    """Every pending request on a space the caller owns (admins: all) --
    the owners' overview of what waits for a decision."""
    rows = db.scalars(
        select(CollectionJoinRequest)
        .where(CollectionJoinRequest.status == JoinRequestStatus.PENDING)
        .order_by(CollectionJoinRequest.created_at.desc())
    ).all()
    team_roles = user_team_roles(db, user) if user.role != UserRole.ADMIN else {}
    owned: dict[str, bool] = {}
    items = []
    for row in rows:
        if row.collection_id not in owned:
            owned[row.collection_id] = role_at_least(
                collection_role(db, row.collection, user, team_roles=team_roles), CollectionRole.OWNER
            )
        if owned[row.collection_id]:
            items.append(_join_request_response(db, row))
    return JoinRequestListResponse(items=items)


def _decide(
    collection_id: str,
    request_id: str,
    expected_role: CollectionRole | None,
    request: Request,
    db: Session,
    user: User,
) -> JoinRequestResponse:
    approve = expected_role is not None
    enforce_rate_limit(request)
    collection = _owned_collection(db, collection_id, user)
    join_request = db.scalar(
        select(CollectionJoinRequest)
        .where(CollectionJoinRequest.id == request_id, CollectionJoinRequest.collection_id == collection.id)
        .with_for_update()
    )
    if join_request is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Join request not found')
    if join_request.status != JoinRequestStatus.PENDING:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='This request has already been decided')
    person = join_request.user
    if approve:
        if not person.is_active:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='The account is deactivated')
        # Defense in depth behind the check constraint: a request never
        # carries owner, whatever the row says.
        if join_request.role not in INVITE_ROLES:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='This role cannot be granted by a link')
        if join_request.role != expected_role:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail='The request has changed; reload it and decide again'
            )
        grant = next((grant for grant in collection.grants if grant.user_id == person.id), None)
        if grant is None:
            collection.grants.append(CollectionGrant(user_id=person.id, role=join_request.role))
        elif not role_at_least(grant.role, join_request.role):
            # Raise a lower grant; never lower an existing one (an owner stays owner).
            grant.role = join_request.role
    join_request.status = JoinRequestStatus.APPROVED if approve else JoinRequestStatus.REJECTED
    join_request.decided_at = _now()
    join_request.decided_by_id = user.id
    _log_auth_event(
        db,
        'INFO',
        f'user {user.username} {"approved" if approve else "rejected"} the {join_request.role.value} join request '
        f'of {person.username} for collection {collection.slug}',
    )
    db.commit()
    if approve:
        _notify_registry(collection)
    return _join_request_response(db, join_request)


@router.post('/collections/{collection_id}/join-requests/{request_id}/approve', response_model=JoinRequestResponse)
def approve_join_request(
    collection_id: str,
    request_id: str,
    payload: JoinDecisionRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> JoinRequestResponse:
    return _decide(collection_id, request_id, CollectionRole(payload.role), request, db, user)


@router.post('/collections/{collection_id}/join-requests/{request_id}/reject', response_model=JoinRequestResponse)
def reject_join_request(
    collection_id: str,
    request_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> JoinRequestResponse:
    return _decide(collection_id, request_id, None, request, db, user)


# --- invitee side ---------------------------------------------------------------

@router_public.post('/inspect', response_model=InvitePreviewResponse)
def inspect_invite(payload: InviteTokenRequest, request: Request, db: Session = Depends(get_db)) -> InvitePreviewResponse:
    """What a valid link offers, for the join page. Reveals nothing about
    an invalid one beyond the generic 404."""
    enforce_rate_limit(request, bucket='invite', per_minute=_INVITE_USES_PER_MINUTE)
    invite = _valid_invite(db, payload.token)
    return InvitePreviewResponse(
        collection_name=invite.collection.name,
        collection_description=invite.collection.description,
        role=invite.role,
        expires_at=invite.expires_at,
    )


@router_public.post('/register', response_model=JoinResult, status_code=status.HTTP_201_CREATED)
def register_with_invite(
    payload: InviteRegisterRequest, request: Request, response: Response, db: Session = Depends(get_db)
) -> JoinResult:
    """Create a local account (username and password; no email, see
    InviteRegisterRequest) through a valid link and record its pending
    request. The account is signed in but holds no grant, so every portal
    and chat route still turns it away (deps.require_knowledge_access) until
    an owner approves. Only possible with a valid link: there is no open
    self-registration."""
    enforce_rate_limit(request, bucket='invite', per_minute=_INVITE_USES_PER_MINUTE)
    invite = _valid_invite(db, payload.token)
    username = payload.username.strip().lower()
    email = f'{username}@{INVITE_EMAIL_DOMAIN}'
    taken = db.scalar(
        select(User.id).where((User.username == username) | (func.lower(User.email) == email)).limit(1)
    )
    if taken is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Username already in use')
    user = User(
        username=username,
        email=email,
        password_hash=hash_password(payload.password),
        role=UserRole.USER,
        is_active=True,
    )
    db.add(user)
    db.flush()
    join_request = _open_request(db, invite, user, registered_via_invite=True)
    _log_auth_event(
        db, 'INFO', f'user {username} registered through an invitation link for collection {invite.collection.slug}'
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Username already in use')
    result = JoinResult(status='pending', request=_own_response(join_request))
    _create_session(db, request, response, user)
    return result


@router_authenticated.post('/invites/join', response_model=JoinResult)
def join_with_invite(
    payload: InviteTokenRequest, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> JoinResult:
    """A signed-in person (local or SSO) asks to join through a valid link.
    Someone who already holds at least the link's role through a grant gets
    `active` and nothing changes; anyone else gets a pending request."""
    enforce_rate_limit(request, bucket='invite', per_minute=_INVITE_USES_PER_MINUTE)
    invite = _valid_invite(db, payload.token)
    if role_at_least(collection_role(db, invite.collection, user, include_public=False), invite.role):
        return JoinResult(status='active')
    join_request = _open_request(db, invite, user, registered_via_invite=False)
    _log_auth_event(
        db, 'INFO', f'user {user.username} asked to join collection {invite.collection.slug} through an invitation link'
    )
    try:
        db.commit()
    except IntegrityError:
        # A concurrent request of the same person won the unique constraint.
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='A request is already being recorded')
    return JoinResult(status='pending', request=_own_response(join_request))


@router_authenticated.get('/join-requests', response_model=OwnJoinRequestListResponse)
def list_own_join_requests(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> OwnJoinRequestListResponse:
    """The caller's own requests, newest first -- what the "waiting for
    approval" screen shows."""
    rows = db.scalars(
        select(CollectionJoinRequest)
        .where(CollectionJoinRequest.user_id == user.id)
        .order_by(CollectionJoinRequest.created_at.desc())
    ).all()
    return OwnJoinRequestListResponse(items=[_own_response(row) for row in rows])
