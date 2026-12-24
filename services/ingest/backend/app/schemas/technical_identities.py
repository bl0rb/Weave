"""Schemas for TechnicalIdentity admin CRUD and the service-facing
internal introspection endpoint (app/api/technical_identities.py). Mirrors
the ApiToken* split in app/schemas/auth.py: exactly one response ever
carries the raw token value, and only at creation/rotation time.
"""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from app.schemas.client_certificates import ClientCertificateSummary
from app.schemas.jobs import MAX_LIST_ITEMS

# How a connection authenticates on the MCP surface, see
# TechnicalIdentity.auth_mode.
AuthMode = Literal['bearer', 'mtls', 'bearer_mtls']

# What an identity may use: search and space list (MCP, REST, Weave-API),
# chat with `allowed_bots`, and this service's document APIs. Everything else
# -- administration, users, tokens -- is never open to an identity.
IdentityScope = Literal['search', 'chat', 'documents:read', 'documents:write', 'benchmark']


def _sendable(text: str) -> str:
    # Weave-API refuses both. With a surrogate stored, no answer that contains
    # the identity could be sent any more.
    if '\x00' in text or any('\ud800' <= character <= '\udfff' for character in text):
        raise ValueError('must not contain NUL or unpaired surrogate characters')
    return text


SearchText = Annotated[str, AfterValidator(_sendable)]


class SearchDefaultFilters(BaseModel):
    """Same types and bounds as Weave-API's SearchFilters, without its
    `document_ids` and `valid_at`: they belong to a single question."""

    model_config = ConfigDict(extra='forbid')

    tags: list[SearchText] | None = Field(default=None, max_length=100)
    document_type: SearchText | None = Field(default=None, max_length=255)
    language: SearchText | None = Field(default=None, max_length=255)
    source: SearchText | None = Field(default=None, max_length=2000)
    # Not a mere default: the stricter of this and the caller's value applies.
    max_classification: Literal['public', 'internal', 'confidential'] | None = None


class SearchDefaults(BaseModel):
    """What Weave-API's POST /v1/search uses for fields an identity's request
    does not send. Same names, bounds and combination rules as its
    SearchRequest (services/api/backend/app/schemas/search.py) and never wider:
    the gateway ignores a stored default it cannot use. Unknown fields are a
    422, so nothing without effect is ever saved. None is the same as not set."""

    model_config = ConfigDict(extra='forbid')

    top_k: int | None = Field(default=None, ge=1, le=50)
    final_k: int | None = Field(default=None, ge=1, le=50)
    rerank: bool | None = None
    # Always the rerank score: `score_basis` is the caller's choice.
    min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    mode: Literal['hybrid', 'semantic', 'lexical'] | None = None
    semantic_weight: float | None = Field(default=None, ge=0.0, le=1.0)
    dedupe: Literal['document', 'none'] | None = None
    max_chars_per_hit: int | None = Field(default=None, ge=50, le=10_000)
    snippet: bool | None = None
    timeout_ms: int | None = Field(default=None, ge=100, le=10_000)
    filters: SearchDefaultFilters | None = None

    @model_validator(mode='after')
    def _combinations(self) -> 'SearchDefaults':
        if self.top_k is not None and self.final_k is not None and self.final_k > self.top_k:
            raise ValueError('final_k must be less than or equal to top_k')
        if self.min_score is not None and self.rerank is False:
            raise ValueError('min_score needs rerank')
        if self.semantic_weight is not None and self.mode not in (None, 'hybrid'):
            raise ValueError("semantic_weight needs mode 'hybrid'")
        return self

    def stored(self) -> dict:
        """Only what is set; `{}` for nothing. An empty filter counts
        as not set: no tags filter nothing, and an empty text finds nothing."""
        values = self.model_dump(exclude_none=True)
        filters = {name: value for name, value in values.pop('filters', {}).items() if value}
        return {**values, 'filters': filters} if filters else values


# Per minute, over all /v1 routes of Weave-API together.
IdentityRateLimit = Annotated[int, Field(ge=1, le=6000)]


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
    # These three apply to Weave-API only, not to Weave-Tools (MCP and REST).
    search_defaults: SearchDefaults | None = None
    # None: the limit every caller of Weave-API has.
    rate_limit_per_minute: IdentityRateLimit | None = None
    # Whether Weave-API may store this identity's questions that found nothing.
    log_search_questions: bool = False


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
    # Not sent = unchanged. Sent, `search_defaults` replaces the whole object;
    # `{}` or null removes all of it, and a null limit removes the limit.
    search_defaults: SearchDefaults | None = None
    rate_limit_per_minute: IdentityRateLimit | None = None
    log_search_questions: bool | None = None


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
    # The set fields of SearchDefaults only. Validated on write, not again here:
    # a value restored from another release must not break the whole list.
    search_defaults: dict[str, Any] = Field(default_factory=dict)
    rate_limit_per_minute: int | None = None
    log_search_questions: bool = False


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
    # Contract version 3, for Weave-API; an older consumer ignores all three.
    search_defaults: dict[str, Any] | None = None
    rate_limit_per_minute: int | None = None
    log_search_questions: bool | None = None
