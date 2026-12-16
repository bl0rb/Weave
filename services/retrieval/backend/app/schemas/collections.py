"""Request/response shapes for GET /api/v1/collections, POST
/api/v1/collections/lookup and GET /api/v1/releases/{release_id}/collection
(app/api/collections.py)."""

from pydantic import BaseModel, Field

from app.schemas.search import MAX_LIST_ITEMS


class CollectionOut(BaseModel):
    slug: str
    name: str
    description: str | None = None
    # Derived from `Collection.visibility` (never exposed directly): `True`
    # exactly when `visibility == 'public'` -- see
    # app/services/collections.py:readable_collections(). A caller has no
    # legitimate use for the raw team-id/user-id ACLs of a collection it
    # can read for a DIFFERENT reason (team or user membership), only for
    # whether reading it required membership at all.
    public: bool
    # "Nur im Chat": only ever `True` for a caller that asked with
    # `include_chat_only=true` -- everyone else never receives such a row.
    chat_only: bool = False


class CollectionLookupRequest(BaseModel):
    # Required on purpose: an empty list names no space at all, it is never
    # "no filter".
    slugs: list[str] = Field(max_length=MAX_LIST_ITEMS)


class ReleaseCollectionOut(BaseModel):
    # The space a released document currently belongs to, `None` for a
    # document without one -- lets Weave-API check a caller's read access
    # before proxying that release's images (ADR 0008).
    collection: str | None = None
