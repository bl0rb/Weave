from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

LlmAccessMode = Literal['own', 'global', 'none']
GlobalStatus = Literal['none', 'requested', 'approved', 'denied', 'revoked']
_NOTE_MAX = 1000
# Spaces one request may name, in a decision as on the internal route.
MAX_SPACES = 2000


class OwnLlmAccess(BaseModel):
    """The space's own endpoint; the key itself is never returned."""

    configured: bool
    enabled: bool
    base_url: str
    model: str
    has_api_key: bool
    timeout_seconds: float
    temperature: float | None
    # Why the stored access cannot be used (key unreadable, address no longer
    # allowed); `effective` is then 'none' while it is enabled.
    problem: str | None = None


class SpaceLlmAccess(BaseModel):
    collection_id: str
    effective: LlmAccessMode
    own: OwnLlmAccess
    global_status: GlobalStatus
    requested_by: str | None = None
    requested_at: datetime | None = None
    request_note: str | None = None
    decided_by: str | None = None
    decided_at: datetime | None = None
    decision_note: str | None = None


class AdminSpaceLlmAccess(SpaceLlmAccess):
    slug: str
    name: str


class AdminSpaceLlmAccessList(BaseModel):
    items: list[AdminSpaceLlmAccess]


class OwnLlmAccessUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    enabled: bool = True
    base_url: str = Field(default='', max_length=1024)
    model: str = Field(default='', max_length=255)
    # Write-only: absent or blank keeps the stored key, unless the address changes.
    api_key: str | None = Field(default=None, max_length=8192)
    clear_api_key: bool = False
    timeout_seconds: float = Field(default=60.0, ge=5, le=600)
    temperature: float | None = Field(default=None, ge=0, le=2)

    @model_validator(mode='after')
    def _complete(self) -> 'OwnLlmAccessUpdate':
        if self.api_key and self.clear_api_key:
            raise ValueError('api_key and clear_api_key cannot be used together')
        if not self.base_url.strip() or not self.model.strip():
            raise ValueError('base_url and model are required')
        return self


class GlobalAccessRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    note: str | None = Field(default=None, max_length=_NOTE_MAX)


class GlobalAccessDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')

    collection_ids: list[str] = Field(min_length=1, max_length=MAX_SPACES)
    approved: bool
    note: str | None = Field(default=None, max_length=_NOTE_MAX)


class InternalLlmAccess(BaseModel):
    """What Runtime and Knowledge act on; endpoint fields only for mode 'own'."""

    collection: str
    mode: LlmAccessMode
    base_url: str = ''
    model: str = ''
    api_key: str = ''
    timeout_seconds: float = 60.0
    temperature: float | None = None
    # True: an admin allowlisted this host and port; otherwise the caller may
    # only connect to public addresses.
    allow_private: bool = False


class InternalLlmAccessList(BaseModel):
    items: list[InternalLlmAccess]
    # The saved knowledge-memory mode, as in the chat-provider projection: a
    # turn that uses only own access never asks for the global provider.
    knowledge_memory_mode: str | None = None
