from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

GlossaryStatus = Literal['proposed', 'approved', 'rejected']

TERM_MAX_CHARS = 64
# Same bound as the runtime prompt line (chat.py _GLOSSARY_MEANING_CHARS), so
# the bot always sees the whole stored meaning.
MEANING_MAX_CHARS = 300
NOTE_MAX_CHARS = 4000
# Upper bound for one space's selection (PUT) and the runtime's slug list.
MAX_SPACE_SELECTION = 500
MAX_INTERNAL_COLLECTIONS = 1000


class GlossaryEntryCreateRequest(BaseModel):
    term: str = Field(min_length=1, max_length=TERM_MAX_CHARS)
    meaning: str = Field(min_length=1, max_length=MEANING_MAX_CHARS)
    note: str = Field(default='', max_length=NOTE_MAX_CHARS)
    # Admins only: add the entry approved right away instead of proposing it.
    approve: bool = False


class GlossaryEntryUpdateRequest(BaseModel):
    term: str | None = Field(default=None, min_length=1, max_length=TERM_MAX_CHARS)
    meaning: str | None = Field(default=None, min_length=1, max_length=MEANING_MAX_CHARS)
    note: str | None = Field(default=None, max_length=NOTE_MAX_CHARS)


class GlossaryEntryResponse(BaseModel):
    id: str
    term: str
    meaning: str
    note: str
    status: GlossaryStatus
    # Whether the caller proposed this entry (their own proposals stay
    # visible to them in every status).
    own: bool = False
    # Who proposed it; reviewers only, empty for everyone else.
    proposed_by_name: str = ''
    reviewed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class GlossaryListResponse(BaseModel):
    items: list[GlossaryEntryResponse]
    # Whether the caller may approve, reject, edit and delete entries (admins).
    can_review: bool = False


class CollectionGlossaryItem(BaseModel):
    entry_id: str
    term: str
    meaning: str
    note: str = ''
    override_meaning: str | None = None
    # override_meaning when set, else the catalog meaning.
    effective_meaning: str


class CollectionGlossaryResponse(BaseModel):
    items: list[CollectionGlossaryItem]
    # Whether the caller may change the selection (space owners and admins).
    can_edit: bool = False


class CollectionGlossarySelectionInput(BaseModel):
    entry_id: str = Field(min_length=1, max_length=36)
    override_meaning: str | None = Field(default=None, max_length=MEANING_MAX_CHARS)


class CollectionGlossaryUpdateRequest(BaseModel):
    items: list[CollectionGlossarySelectionInput] = Field(default_factory=list, max_length=MAX_SPACE_SELECTION)


class GlossaryInternalItem(BaseModel):
    collection: str
    collection_name: str
    term: str
    # The effective meaning for this space.
    meaning: str
    overridden: bool = False


class GlossaryInternalResponse(BaseModel):
    items: list[GlossaryInternalItem]
