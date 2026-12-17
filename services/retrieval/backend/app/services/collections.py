"""Read-authority for the Collections registry (`collections` table --
app/models/models.py's `Collection`, a mirror Weave-Knowledge itself
periodically syncs from Weave-Ingest's own canonical registry, see that
model's docstring and the chunk-store contract's "Tabelle `collections`"
section).

Weave-Retrieval owns none of these rows -- it never writes a single one --
but the Collections contract (point 4) still names it the READ AUTHORITY
for "which collections may team X read": Weave-Ingest and Weave-Knowledge
both stop at storing/mirroring `visibility`/`read_teams`/`read_users`, and
it is this module, `readable_collections()`, that is the one place in the
whole system that actually evaluates what those fields mean for a given
caller. GET /api/v1/collections (app/api/collections.py) is the HTTP surface built on
top of it; app/services/search.py's `allowed_collections` enforcement is a
separate, independent HARD boundary that does not call through here at
all -- a caller (Weave-Runtime, ultimately Weave-API) is expected to call
this endpoint first to learn what a team may read, then pass that same list
back as `SearchRequest.allowed_collections` on the actual search call.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session, undefer

from app.models.models import Collection, Document, DocumentStatus
from app.schemas.collections import IndexedDocumentOut

# Weave-Knowledge's own reserved frontmatter key for the release a document
# row was indexed from (its app/api/events.py `_RELEASE_ID_KEY`).
_RELEASE_ID_KEY = '_weave_release_id'

# Maximum age of the permission mirror. Weave-Knowledge
# re-syncs every row at least once a minute (its collection sync tick) and
# right after every registry change; a row not refreshed for this long means
# the sync is broken, and its grants may already be revoked at Weave-Ingest.
# Such a space is readable by nobody until the mirror is fresh again.
MIRROR_MAX_AGE = timedelta(minutes=15)


def _aware_utc(value: datetime) -> datetime:
    # SQLite returns naive datetimes; every write is UTC.
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def readable_collections(
    db: Session,
    team: str | None = None,
    *,
    teams: list[str] | None = None,
    user: str | None = None,
    explicit: bool = False,
    include_chat_only: bool = False,
) -> list[Collection]:
    """Every `Collection` row the caller is allowed to read, per the
    contract's three-part rule: a collection is readable when it is PUBLIC
    (`visibility == 'public'`, the contract's own authoritative
    public/restricted flag -- see `Collection.visibility`'s docstring), OR
    the caller's team memberships intersect its `read_teams`, OR the
    caller's Weave-Ingest user id is named in its `read_users`. A
    `restricted` collection with both ACLs empty is therefore readable by
    nobody via this rule -- fail-closed, not a "public" sentinel.

    `team`/`teams` give the caller's team memberships (same as before);
    `user` is the caller's Weave-Ingest user id, checked against
    `read_users`. `team=None`/`teams=None` and `user=None` (no context at
    all -- an anonymous or otherwise unscoped caller) return only the public
    rows, same as passing a team/user that matches none of the
    restricted rows' ACLs -- a missing id is never treated as a wildcard
    match against `read_users`.

    `explicit=True` drops the PUBLIC rule: only collections whose
    `read_teams`/`read_users` actually name the caller (an explicit person
    or team grant, whatever the visibility). Weave-API uses it to turn away
    non-admins who hold no grant at all -- a public space alone does not
    count as access there.

    Spaces flagged `chat_only` ("Nur im Chat") are left out unless
    `include_chat_only=True` -- fail closed, so only the callers that serve
    the Weave chat itself (Weave-Runtime's chat turn, Weave-API's chat
    routes, delegated agents) ask for them, never the search API, MCP or
    tool REST.

    A row whose mirror is older than `MIRROR_MAX_AGE` is readable by nobody
    (fail closed): its grants may have been revoked upstream.

    `read_teams`/`read_users` are JSON columns (see app/models/models.py's
    Collection), so "does it list `team`/`user`" can't be expressed as a
    single portable SQL predicate across both dialects the way
    apply_filters()'s plain-column `allowed_teams`/`allowed_collections`
    checks can (see app/services/search.py for that contrast) -- filtered in
    Python instead, over every registry row. The `collections` table is
    expected to stay small (one row per named collection, not per
    document/chunk), so unlike apply_filters() this is not a hot,
    high-cardinality path that would need to push the check down into SQL.
    """
    memberships = set(teams if teams is not None else ([team] if team else []))
    collections = db.execute(select(Collection).options(undefer(Collection.chat_only))).scalars().all()
    fresh_since = datetime.now(timezone.utc) - MIRROR_MAX_AGE
    return [
        collection
        for collection in collections
        if _aware_utc(collection.synced_at) >= fresh_since
        and (include_chat_only or not collection.chat_only)
        and (
            (not explicit and collection.visibility == 'public')
            or memberships.intersection(collection.read_teams or [])
            or (user is not None and user in (collection.read_users or []))
        )
    ]


def lookup_collections(db: Session, slugs: list[str]) -> list[Collection]:
    """The `Collection` rows of exactly the named `slugs`, in request order,
    each once. For a caller whose grant is a list of slugs rather than a team
    or a person (technical identities, contracts/technical-identities.md):
    `readable_collections()` cannot answer for them, since no ACL of a
    restricted space names them. The grant itself is decided by the caller --
    this only says which of the spaces exist and may be used right now, so
    `visibility`, `read_teams` and `read_users` play no role.

    Two rules of `readable_collections()` still hold, both fail closed: a row
    whose mirror is older than `MIRROR_MAX_AGE` is left out, and so is every
    "Nur im Chat" space -- such a caller is never the Weave chat, so unlike
    there this is not an option. No slugs name no rows; a slug that is no
    space (NO_COLLECTION_SENTINEL included) is simply missing."""
    if not slugs:
        return []
    fresh_since = datetime.now(timezone.utc) - MIRROR_MAX_AGE
    rows = db.execute(
        select(Collection).options(undefer(Collection.chat_only)).where(Collection.slug.in_(slugs))
    ).scalars()
    usable = {
        collection.slug: collection for collection in rows
        if _aware_utc(collection.synced_at) >= fresh_since and not collection.chat_only
    }
    return [usable[slug] for slug in dict.fromkeys(slugs) if slug in usable]


def mirror_is_stale(db: Session) -> bool:
    """True when the permission mirror as a whole has gone stale: rows exist
    and the OLDEST `synced_at` is older than `MIRROR_MAX_AGE`. One
    Weave-Knowledge sync stamps every row it upserts with the same
    `synced_at` (its app/services/collection_sync.py), so the oldest row says
    whether the sync is still running -- no per-caller scan needed.

    An EMPTY mirror is not stale: on a fresh install with no spaces the
    explicit-grant list is legitimately empty and Weave-API must keep
    answering its 403 "no knowledge access". GET /api/v1/collections
    (app/api/collections.py) uses this to turn an empty `explicit=true`
    answer into a 503 instead, so a lagging sync reads as "authority
    unavailable" (retryable) rather than as "you hold no grant".
    `readable_collections()` itself stays fail-closed either way."""
    oldest = db.scalar(select(func.min(Collection.synced_at)))
    return oldest is not None and _aware_utc(oldest) < datetime.now(timezone.utc) - MIRROR_MAX_AGE


# Bounds what one call reads and sends; a space rarely has more.
MAX_INDEXED_DOCUMENTS = 10_000


def indexed_documents(
    db: Session, slugs: list[str], lineage_ids: list[str] | None = None
) -> tuple[list[IndexedDocumentOut], bool]:
    """The indexed documents of exactly the named spaces, the longest indexed
    first, and whether that is all of them. `lineage_ids` narrows to these."""
    stmt = (
        select(
            Document.id, Document.lineage_id, Document.collection_slug, Document.original_filename,
            # Not the whole frontmatter: there may be thousands of rows.
            Document.frontmatter['title'].as_string().label('title'), Document.indexed_at,
        )
        .where(Document.collection_slug.in_(slugs), Document.status == DocumentStatus.INDEXED)
        .order_by(Document.indexed_at, Document.id)
        .limit(MAX_INDEXED_DOCUMENTS + 1)
    )
    if lineage_ids is not None:
        stmt = stmt.where(Document.lineage_id.in_(lineage_ids))
    rows = db.execute(stmt).all()
    documents = [
        IndexedDocumentOut(
            document_id=str(row.id), lineage_id=row.lineage_id, collection=row.collection_slug,
            title=row.title or row.original_filename,
            indexed_at=row.indexed_at and _aware_utc(row.indexed_at),
        )
        for row in rows[:MAX_INDEXED_DOCUMENTS]
    ]
    return documents, len(rows) <= MAX_INDEXED_DOCUMENTS


def release_document(db: Session, release_id: str) -> Document | None:
    """The document row indexed from release `release_id` (Weave-Ingest's
    DocumentRelease id, canonical lowercase UUID string), or `None` -- also
    for a release since superseded by a newer one of the same document,
    whose row now carries the newer id. Callers deny access on `None`.

    Only `indexed` rows resolve, the same status gate apply_filters() puts on
    search: a pending, failed or quality-blocked release never appears in a
    search or citation, so its artifacts are not readable through Weave-API
    either."""
    return db.execute(
        select(Document)
        .where(Document.frontmatter[_RELEASE_ID_KEY].as_string() == release_id)
        .where(Document.status == DocumentStatus.INDEXED)
        .limit(1)
    ).scalar_one_or_none()
