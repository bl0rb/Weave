"""Request/response bodies for GET /v1/me + PUT /v1/me/locale
(app/api/me.py)."""

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class MeResponse(BaseModel):
    username: str
    locale: Literal['de', 'en'] | None = None
    # Web chat origin (settings.chat_public_url); None when not configured.
    chat_url: str | None = None
    # Whether GET/POST/DELETE /v1/me/tokens are available
    # (settings.self_service_api_tokens_enabled).
    api_tokens_enabled: bool = False


class TechnicalMeResponse(BaseModel):
    """What GET /v1/me tells a technical identity (`wti_...` token): its
    rights and settings instead of a person's preferences. `username` repeats
    the name, because existing clients check for that field."""

    username: str
    name: str
    kind: Literal['technical']
    scopes: list[str]
    allowed_collections: list[str]
    allowed_bots: list[str]
    # What POST /v1/search uses for fields a request does not send, in the form
    # of its body; `filters.max_classification` is a limit instead.
    search_defaults: dict[str, Any]
    # The limit that applies, its own or the general one.
    rate_limit_per_minute: int
    # Whether questions of this identity may be stored.
    log_search_questions: bool


class LocaleUpdateRequest(BaseModel):
    locale: Literal['de', 'en'] | None


class LocaleResponse(BaseModel):
    locale: Literal['de', 'en'] | None = None


class ApiTokenCreateRequest(BaseModel):
    label: str = Field(min_length=1, max_length=100)
    # None = never expires.
    expires_in_days: int | None = Field(default=90, ge=1, le=3650)


class ApiTokenResponse(BaseModel):
    """A personal API token without its secret -- only its sha256 is stored."""

    id: uuid.UUID
    label: str
    created_at: datetime
    expires_at: datetime | None = None
    last_used_at: datetime | None = None


class ApiTokenCreateResponse(ApiTokenResponse):
    # The raw value, shown exactly once.
    token: str


class ApiTokenListResponse(BaseModel):
    items: list[ApiTokenResponse]
