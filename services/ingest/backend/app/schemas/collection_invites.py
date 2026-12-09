"""Invitation links to knowledge spaces and the join requests they create
(app/api/collection_invites.py, migration 0076)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.models.models import CollectionRole, JoinRequestStatus

# What a link may hand out. Never 'owner' (rejected with 422 here, and the
# database refuses it too): owner rights are only given by hand.
InviteRole = Literal['member', 'reader']


class InviteCreateRequest(BaseModel):
    role: InviteRole
    # Optional lifetime; omitted = valid until revoked.
    expires_in_days: int | None = Field(default=None, ge=1, le=365)


class InviteResponse(BaseModel):
    id: str
    collection_id: str
    role: CollectionRole
    created_at: datetime
    expires_at: datetime | None = None
    expired: bool = False
    created_by: str | None = None
    # Requests through this link that still wait for a decision.
    pending_count: int = 0


class InviteCreateResponse(BaseModel):
    invite: InviteResponse
    # The raw token, shown exactly once: only its hash is stored. The portal
    # builds the link as `<portal>/join#<token>`.
    token: str


class InviteListResponse(BaseModel):
    items: list[InviteResponse]


class JoinRequestResponse(BaseModel):
    """A request as its space's owners see it. The person is named by
    username and primary team only -- never email or any other personal
    field, same discipline as the grants and directory endpoints."""

    id: str
    collection_id: str
    collection_name: str
    user_id: str
    username: str
    team: str | None = None
    # 'sso' for an account of an identity provider, else 'local'.
    account_type: Literal['local', 'sso']
    # The account itself was created through the link (nobody vouches for it).
    registered_via_invite: bool
    role: CollectionRole
    status: JoinRequestStatus
    created_at: datetime
    decided_at: datetime | None = None
    decided_by: str | None = None


class JoinRequestListResponse(BaseModel):
    items: list[JoinRequestResponse]


# --- the invitee's side (no knowledge access needed) -------------------------

class InviteTokenRequest(BaseModel):
    # Reachable without a session: bounded like any other request text.
    token: str = Field(min_length=1, max_length=128)


class InvitePreviewResponse(BaseModel):
    """What the holder of a valid link is joining."""

    collection_name: str
    collection_description: str | None = None
    role: CollectionRole
    expires_at: datetime | None = None


class InviteRegisterRequest(InviteTokenRequest):
    """No email address: nothing verifies one, and an unverified address
    taken by a link holder would block the real owner's first SSO sign-in
    (users.email is unique). The account gets a reserved placeholder."""

    username: str = Field(min_length=3, max_length=64, pattern=r'^[A-Za-z0-9][A-Za-z0-9._-]*$')
    password: str = Field(min_length=8, max_length=200)


class JoinDecisionRequest(BaseModel):
    """Approval names the role the owner saw: a pending request reopened
    through another link meanwhile is refused (409), never granted unseen."""

    role: InviteRole


class OwnJoinRequestResponse(BaseModel):
    """A request as the person who made it sees it."""

    id: str
    collection_name: str
    role: CollectionRole
    status: JoinRequestStatus
    created_at: datetime
    decided_at: datetime | None = None


class OwnJoinRequestListResponse(BaseModel):
    items: list[OwnJoinRequestResponse]


class JoinResult(BaseModel):
    """Outcome of using a link. `pending`: waits for an owner; `active`:
    the person already holds at least the link's role -- nothing changed."""

    status: Literal['pending', 'active']
    request: OwnJoinRequestResponse | None = None
