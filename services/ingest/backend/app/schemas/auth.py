import enum
import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from app.models.models import UserRole
from app.schemas.jobs import MAX_LIST_ITEMS


class SetupRequest(BaseModel):
    username: str = Field(min_length=1, max_length=255)
    email: EmailStr
    password: str = Field(min_length=8, max_length=200)


class LoginRequest(BaseModel):
    # Reachable without a session: bounded like any other request text
    # (320 = the longest valid e-mail address).
    identifier: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=1024)


class UserResponse(BaseModel):
    id: str
    username: str
    email: str
    role: UserRole
    team_id: str | None = None
    team_ids: list[str] = Field(default_factory=list)
    team_roles: dict[str, str] = Field(default_factory=dict)
    is_active: bool
    oidc_provider_id: str | None = None
    oidc_provider_missing: bool = False
    oidc_assignment_pending: bool = False
    # The role comes from the provider's admin/bot-admin group.
    role_from_oidc: bool = False
    created_at: datetime
    locale: Literal['de', 'en'] | None = None
    # Personal "Enable Advanced Options": the portal shows every processing
    # profile the server offers. A UI preference, it grants nothing.
    advanced_options_enabled: bool = False
    # Set only on GET/PATCH /auth/me: false for a non-admin without any
    # explicit knowledge-space grant, who is turned away from the portal.
    knowledge_access: bool | None = None
    # Set only on GET/PATCH /auth/me: whether the account has a local
    # password, so the backup UI asks for it as step-up.
    has_password: bool | None = None

    model_config = {'from_attributes': True}


class LocaleUpdateRequest(BaseModel):
    """Body of PUT /auth/handoff/identity/{id}/locale -- the only field the
    handoff secret may change. `locale` is required (not defaulted) so
    omitting it is a 422 like any other invalid value, and `None` explicitly
    clears a previously-set preference."""

    locale: Literal['de', 'en'] | None


class MeUpdateRequest(BaseModel):
    """Body of PATCH /auth/me: the caller's own preferences. A field left out
    stays unchanged; at least one must be sent. `locale: null` clears the
    language preference, `advanced_options_enabled` takes true or false only."""

    locale: Literal['de', 'en'] | None = None
    advanced_options_enabled: bool | None = None

    @model_validator(mode='after')
    def _something_to_change(self) -> 'MeUpdateRequest':
        if not self.model_fields_set:
            raise ValueError('send locale and/or advanced_options_enabled')
        if 'advanced_options_enabled' in self.model_fields_set and self.advanced_options_enabled is None:
            raise ValueError('advanced_options_enabled must be true or false')
        return self


class ProviderPublic(BaseModel):
    slug: str
    display_name: str
    # What the login page shows after this provider's access group turned
    # someone away (`?denied=<slug>`); None = the frontend's default text.
    access_denied_message: str | None = None


class ProvidersPublicResponse(BaseModel):
    items: list[ProviderPublic]


# --- Admin: users -----------------------------------------------------------

class AdminUserCreateRequest(BaseModel):
    username: str = Field(min_length=1, max_length=255)
    email: EmailStr
    # Omit to create an OIDC-only account (no local password login possible).
    password: str | None = Field(default=None, min_length=8, max_length=200)
    role: UserRole = UserRole.USER
    team_id: str | None = None
    team_ids: list[str] | None = Field(default=None, max_length=MAX_LIST_ITEMS)
    team_roles: dict[str, str] | None = Field(default=None, max_length=MAX_LIST_ITEMS)
    is_active: bool = True


class AdminUserUpdateRequest(BaseModel):
    email: EmailStr | None = None
    password: str | None = Field(default=None, min_length=8, max_length=200)
    role: UserRole | None = None
    team_id: str | None = None
    team_ids: list[str] | None = Field(default=None, max_length=MAX_LIST_ITEMS)
    team_roles: dict[str, str] | None = Field(default=None, max_length=MAX_LIST_ITEMS)
    # team_id=None is ambiguous ("unchanged" vs "clear it"); this makes
    # clearing explicit.
    clear_team: bool = False
    is_active: bool | None = None
    oidc_provider_id: str | None = None


class AdminUserListResponse(BaseModel):
    items: list[UserResponse]


# --- Admin: teams ------------------------------------------------------------

class TeamCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class TeamUpdateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class TeamResponse(BaseModel):
    id: str
    name: str
    created_at: datetime
    # Set for teams synced from an OIDC groups claim (AuthProvider.sync_groups).
    oidc_provider_id: str | None = None
    oidc_group: str | None = None

    model_config = {'from_attributes': True}


class TeamListResponse(BaseModel):
    items: list[TeamResponse]


class OwnedItem(BaseModel):
    id: str
    name: str
    # True when nobody else owns it -- deleting the person then needs a
    # successor (ADR 0008).
    sole_owner: bool = False


class UserOwnershipResponse(BaseModel):
    """What a person owns, shown before deleting them."""

    collections: list[OwnedItem] = []
    bots: list[OwnedItem] = []


class TeamUsageItem(BaseModel):
    id: str
    name: str
    role: str | None = None


class TeamUsageResponse(BaseModel):
    """Where a team is used, shown before deleting it: its grants go with
    it, and it stops being the responsible team."""

    member_count: int
    collections: list[TeamUsageItem] = []
    responsible_for: list[TeamUsageItem] = []
    bots: list[TeamUsageItem] = []


# --- Admin: OIDC providers ----------------------------------------------------

# The admin form's own `pattern` (providers-tab.tsx): the slug becomes a
# URL path segment (/auth/oidc/<slug>/...), so no '/', '?' or '#'. Enforced
# only on creation; existing providers keep their slug.
_PROVIDER_SLUG_RE = re.compile(r'^[a-z0-9-]+$')


class ProviderCreateRequest(BaseModel):
    slug: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=255)
    issuer_url: str = Field(min_length=1, max_length=1024)
    client_id: str = Field(min_length=1, max_length=255)
    client_secret: str = Field(min_length=1)
    enabled: bool = False
    scopes: str = 'openid profile email'
    # See AuthProvider.use_email_as_username.
    use_email_as_username: bool = False
    # See AuthProvider.sync_groups / groups_claim.
    sync_groups: bool = False
    groups_claim: str = Field(default='groups', min_length=1, max_length=255)
    # See AuthProvider.admin_group / bot_admin_group; empty = off.
    admin_group: str | None = Field(default=None, max_length=255)
    bot_admin_group: str | None = Field(default=None, max_length=255)
    # See AuthProvider.access_group; empty = everyone may log in.
    access_group: str | None = Field(default=None, max_length=255)
    access_denied_message: str | None = Field(default=None, max_length=2000)

    @field_validator('slug')
    @classmethod
    def _slug_is_url_safe(cls, value: str) -> str:
        # Same normalization as create_provider, which stores it lowercased.
        slug = value.strip().lower()
        if not _PROVIDER_SLUG_RE.fullmatch(slug):
            raise ValueError('slug may only contain lowercase letters, digits and hyphens')
        return slug


class ProviderUpdateRequest(BaseModel):
    display_name: str | None = None
    issuer_url: str | None = None
    client_id: str | None = None
    # Write-only: omit to keep the existing stored secret unchanged.
    client_secret: str | None = None
    enabled: bool | None = None
    scopes: str | None = None
    use_email_as_username: bool | None = None
    sync_groups: bool | None = None
    groups_claim: str | None = Field(default=None, min_length=1, max_length=255)
    # Empty string clears the group.
    admin_group: str | None = Field(default=None, max_length=255)
    bot_admin_group: str | None = Field(default=None, max_length=255)
    # See AuthProvider.access_group; empty = everyone may log in.
    access_group: str | None = Field(default=None, max_length=255)
    access_denied_message: str | None = Field(default=None, max_length=2000)


class ProviderAdminResponse(BaseModel):
    id: str
    slug: str
    display_name: str
    issuer_url: str
    client_id: str
    # Never the secret itself -- just whether one is on file.
    client_secret_set: bool
    enabled: bool
    scopes: str
    use_email_as_username: bool
    sync_groups: bool
    groups_claim: str
    admin_group: str | None = None
    bot_admin_group: str | None = None
    access_group: str | None = None
    access_denied_message: str | None = None
    created_at: datetime
    updated_at: datetime


class ProviderListResponse(BaseModel):
    items: list[ProviderAdminResponse]


class ProviderTestResponse(BaseModel):
    ok: bool
    detail: str | None = None
    issuer: str | None = None
    authorization_endpoint: str | None = None
    token_endpoint: str | None = None


class VlConnectionCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    base_url: str = Field(min_length=1, max_length=1024)
    model: str = Field(min_length=1, max_length=255)
    api_key: str = Field(min_length=1, max_length=4096)
    system_prompt: str = Field(default='', max_length=8000)
    enabled: bool = True


class VlConnectionUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    base_url: str | None = Field(default=None, min_length=1, max_length=1024)
    model: str | None = Field(default=None, min_length=1, max_length=255)
    # Write-only: omit or leave null to keep the existing stored key unchanged.
    api_key: str | None = Field(default=None, min_length=1, max_length=4096)
    system_prompt: str | None = Field(default=None, max_length=8000)
    enabled: bool | None = None


class VlConnectionAdminResponse(BaseModel):
    id: str
    name: str
    base_url: str
    model: str
    # Never the key itself -- just whether one is on file.
    has_api_key: bool
    system_prompt: str
    enabled: bool
    created_at: datetime
    updated_at: datetime


class VlConnectionAdminListResponse(BaseModel):
    items: list[VlConnectionAdminResponse]


class VlConnectionTestResponse(BaseModel):
    ok: bool
    detail: str | None = None
    latency_ms: int | None = None


class ClaimOwnerlessRequest(BaseModel):
    owner_id: str = Field(min_length=1)


class ClaimOwnerlessResponse(BaseModel):
    claimed: int


# --- Admin: worker logs --------------------------------------------------------

class WorkerLogLevel(str, enum.Enum):
    """Query-param floor for GET /auth/admin/worker-logs -- 'WARNING' means
    WARNING and everything more severe (WARNING, ERROR, CRITICAL). Storage
    (WorkerLogEntry.level, see app/workers/log_capture.py) is a plain string
    column, not a DB enum, so a level the capture-side stdlib logging module
    knows about but this list doesn't (a custom level name) is still stored
    -- it just cannot be used as a floor value in this filter.
    """

    DEBUG = 'DEBUG'
    INFO = 'INFO'
    WARNING = 'WARNING'
    ERROR = 'ERROR'
    CRITICAL = 'CRITICAL'


class WorkerLogEntryResponse(BaseModel):
    id: str
    created_at: datetime
    level: str
    service: str
    logger_name: str
    worker_name: str
    task_id: str | None = None
    task_name: str | None = None
    # The job the record's task worked on (process_job and friends); None
    # outside a job and for records written before 0079.
    job_id: str | None = None
    message: str
    exc_text: str | None = None


class WorkerLogListResponse(BaseModel):
    items: list[WorkerLogEntryResponse]
    total: int


# --- Personal API bearer tokens -----------------------------------------------

class ApiTokenCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class ApiTokenCreateResponse(BaseModel):
    """The only response that ever carries the raw token value -- every
    other read of an api_tokens row (GET /tokens) exposes token_prefix
    only."""

    id: str
    name: str
    token: str
    token_prefix: str
    created_at: datetime
    expires_at: datetime | None = None


class ApiTokenResponse(BaseModel):
    id: str
    name: str
    token_prefix: str
    created_at: datetime
    last_used_at: datetime | None = None
    expires_at: datetime | None = None


class ApiTokenListResponse(BaseModel):
    items: list[ApiTokenResponse]


# --- cross-service login handoff ---------------------------------------------

class HandoffExchangeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=512)
    # The `handoff_state` the caller's own login started with.
    state: str = Field(min_length=1, max_length=256)


class HandoffExchangeResponse(BaseModel):
    """The identity behind a redeemed handoff code.

    `subject` is this service's own user id and is what the consuming
    service must key its local account on -- never `username` or `email`,
    both of which an admin can change here without meaning to hand the
    account to somebody else.

    `team` (the primary team) and `teams` (every membership) are team IDS,
    never names: a collection's `read_teams`, a bot's
    `permissions.teams` and a document's `team` all carry the same stable
    id, so a renamed team keeps and a recreated namesake never gains access.
    """

    subject: str
    username: str
    email: str
    team: str | None = None
    teams: list[str] = Field(default_factory=list)
    is_admin: bool
    locale: Literal['de', 'en'] | None = None
