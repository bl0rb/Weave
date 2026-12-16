"""Schemas for TechnicalIdentity admin CRUD and the service-facing
internal introspection endpoint (app/api/technical_identities.py). Mirrors
the ApiToken* split in app/schemas/auth.py: exactly one response ever
carries the raw token value, and only at creation/rotation time.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.schemas.client_certificates import ClientCertificateSummary
from app.schemas.jobs import MAX_LIST_ITEMS

# How a connection authenticates on the MCP surface, see
# TechnicalIdentity.auth_mode.
AuthMode = Literal['bearer', 'mtls', 'bearer_mtls']

# What an identity may use: search and space list (MCP, REST, Weave-API),
# chat with `allowed_bots`, and this service's document APIs. Everything else
# -- administration, users, tokens -- is never open to an identity.
IdentityScope = Literal['search', 'chat', 'documents:read', 'documents:write']


class TechnicalIdentityCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=2000)
    # Collection slugs to grant. Omitted/empty = no knowledge access at all
    # (Step 5: new integrations get NO access until collections are granted).
    allowed_collections: list[str] = Field(default_factory=list, max_length=MAX_LIST_ITEMS)
    # Bot ids (managed or Runtime YAML) the identity may chat with.
    allowed_bots: list[str] = Field(default_factory=list, max_length=MAX_LIST_ITEMS)
    # An empty list is allowed and grants nothing.
    scopes: list[IdentityScope] = Field(default_factory=lambda: ['search'], max_length=MAX_LIST_ITEMS)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    # Optional, so existing clients keep creating bearer connections. The
    # mTLS modes require client_certificate_id (a stored certificate).
    auth_mode: AuthMode = 'bearer'
    client_certificate_id: str | None = Field(default=None, max_length=36)


class TechnicalIdentityUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=2000)
    allowed_collections: list[str] | None = Field(default=None, max_length=MAX_LIST_ITEMS)
    allowed_bots: list[str] | None = Field(default=None, max_length=MAX_LIST_ITEMS)
    scopes: list[IdentityScope] | None = Field(default=None, max_length=MAX_LIST_ITEMS)
    enabled: bool | None = None
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    # Explicit flag so "clear the expiry" (None) is distinguishable from
    # "the field was simply not sent" -- same reasoning as ManagedBotUpdate's
    # clear_auth_token.
    clear_expiry: bool = False
    # None = unchanged. Switching to 'bearer' clears the certificate; an
    # mTLS mode keeps the current certificate unless another one is sent.
    auth_mode: AuthMode | None = None
    client_certificate_id: str | None = Field(default=None, max_length=36)


class TechnicalIdentityResponse(BaseModel):
    """Admin-facing view -- token_prefix only, never the raw token."""

    id: str
    name: str
    description: str | None
    allowed_collections: list[str]
    allowed_bots: list[str]
    scopes: list[IdentityScope]
    enabled: bool
    token_prefix: str
    created_at: datetime
    updated_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None
    created_by: str | None
    auth_mode: AuthMode = 'bearer'
    client_certificate_id: str | None = None
    client_certificate: ClientCertificateSummary | None = None


class TechnicalIdentityCreateResponse(TechnicalIdentityResponse):
    """The only response that ever carries the raw token -- issued once, at
    creation or rotation time (see create_technical_identity /
    rotate_technical_identity)."""

    token: str


class TechnicalIdentityListResponse(BaseModel):
    items: list[TechnicalIdentityResponse]


class TechnicalIdentityAuditEntry(BaseModel):
    id: str
    event: str
    actor: str | None
    details: dict
    created_at: datetime


class TechnicalIdentityAuditListResponse(BaseModel):
    items: list[TechnicalIdentityAuditEntry]


# --- internal: the introspection call of Weave-Tools and Weave-API -----------

class TechnicalIdentityIntrospectionRequest(BaseModel):
    """At least one of both. `client_cert_fingerprint` is the lowercase hex
    SHA-256 over the DER of the client certificate an edge proxy verified
    -- computed by Weave-Tools itself, never taken from the MCP caller."""

    token: str | None = Field(default=None, min_length=1)
    client_cert_fingerprint: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')

    @model_validator(mode='after')
    def _token_or_certificate(self):
        if self.token is None and self.client_cert_fingerprint is None:
            raise ValueError('token or client_cert_fingerprint is required')
        return self


class TechnicalIdentityIntrospectionResponse(BaseModel):
    """Non-enumerating, mirrors Weave-API's own POST /internal/tokens/
    introspect contract exactly: unknown/disabled/revoked/expired all
    collapse into `{"active": false}` -- never a distinguishable error, so
    a caller of THIS endpoint gets no oracle over whether a given token
    string ever existed."""

    active: bool
    identity_id: str | None = None
    name: str | None = None
    allowed_collections: list[str] | None = None
    # Contract version 2; an older consumer ignores both.
    allowed_bots: list[str] | None = None
    scopes: list[IdentityScope] | None = None
    expires_at: datetime | None = None
    # What the identity requires; lets Weave-Tools double-check that the
    # credentials it presented match (defence in depth).
    auth_mode: AuthMode | None = None
