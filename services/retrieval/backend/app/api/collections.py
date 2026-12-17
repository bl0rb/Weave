"""GET /api/v1/collections -- the Collections read-authority endpoint.

Behind `require_caller` (see app/core/auth.py), exactly like
POST /api/v1/search (app/api/search.py): /collections and
/collections/lookup for Weave-API, Weave-Runtime and Weave-Tools, /releases/{id}/collection and /documents/indexed for Weave-API only -- this is a service-to-service
surface, never called directly by an end user. The actual "which
collections may this team read" logic lives in app/services/collections.py;
this module is just the HTTP shell around it, same split as search.py's own
relationship to app/services/search.py.

Callers (Weave-Runtime, ultimately on behalf of Weave-API's gateway) are
expected to call this endpoint to resolve a team's readable collection
slugs, then forward that same list as `SearchRequest.allowed_collections` on
the actual POST /api/v1/search call -- this endpoint does not itself gate
search results, it only answers "what's readable", app/services/search.py's
apply_filters() is the one hard boundary that actually enforces it.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.auth import require_caller
from app.core.db import get_db
from app.models.models import Collection
from app.schemas.collections import (
    CollectionLookupRequest,
    CollectionOut,
    IndexedDocumentsOut,
    IndexedDocumentsRequest,
    ReleaseCollectionOut,
)
from app.services.collections import (
    indexed_documents,
    lookup_collections,
    mirror_is_stale,
    readable_collections,
    release_document,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix='/api/v1')


@router.get(
    '/collections', response_model=list[CollectionOut], dependencies=[Depends(require_caller('api', 'runtime', 'tools'))]
)
def list_collections(
    team: str | None = Query(default=None),
    teams: list[str] | None = Query(default=None),
    user: str | None = Query(default=None),
    explicit: bool = Query(default=False),
    include_chat_only: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> list[CollectionOut]:
    # No `team` query param at all -- not merely an empty string -- means
    # "no team context", i.e. only PUBLIC collections (plus any matched via
    # `user`) come back (see readable_collections()'s own `team=None`
    # semantics). A caller that actually knows the requesting team's id
    # is expected to always pass it; this is not a way to escalate to
    # "every collection", only ever a narrower view than passing a real
    # team would give. `user`, when given, is the caller's Weave-Ingest
    # user id, checked against a restricted collection's `read_users`.
    # `explicit=true` leaves public collections out unless a grant names the
    # caller (Weave-API's "any knowledge access at all" check).
    # `include_chat_only=true` is for the chat's own callers only: without
    # it "Nur im Chat" spaces are left out (see readable_collections()).
    collections = readable_collections(
        db, team, teams=teams, user=user, explicit=explicit, include_chat_only=include_chat_only
    )
    # An empty explicit-grant list while the mirror is stale is not "no
    # grant": the caller's grant may just be sitting on a row the lagging
    # Weave-Knowledge sync has not refreshed (readable_collections() drops it,
    # fail closed). Answer 503 so Weave-API reports "authority unavailable"
    # (retryable) instead of its 403 "no knowledge access" -- still a denial.
    # An empty mirror is not stale (mirror_is_stale()), so a fresh install
    # keeps the legitimate empty answer.
    if explicit and not collections and mirror_is_stale(db):
        logger.warning('collections: explicit-grant lookup on a stale registry mirror; answering 503')
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='Collection registry mirror is stale'
        )
    return [_collection_out(collection) for collection in collections]


@router.post(
    '/collections/lookup', response_model=list[CollectionOut],
    dependencies=[Depends(require_caller('api', 'runtime', 'tools'))],
)
def lookup_collections_endpoint(request: CollectionLookupRequest, db: Session = Depends(get_db)) -> list[CollectionOut]:
    """The named spaces as GET /collections would list them, whoever may read
    them: for a caller whose grant IS a list of slugs (a technical identity).
    POST with a body, so an empty list cannot turn into "no filter" on the
    way and a long one fits. See lookup_collections() for what is left out."""
    return [_collection_out(collection) for collection in lookup_collections(db, request.slugs)]


def _collection_out(collection: Collection) -> CollectionOut:
    return CollectionOut(
        slug=collection.slug, name=collection.name, description=collection.description,
        public=collection.visibility == 'public', chat_only=collection.chat_only,
    )


@router.get(
    '/releases/{release_id}/collection', response_model=ReleaseCollectionOut,
    dependencies=[Depends(require_caller('api'))],
)
def get_release_collection(release_id: str, db: Session = Depends(get_db)) -> ReleaseCollectionOut:
    """The space the document released as `release_id` belongs to -- what
    Weave-API checks against the caller's readable collections (above)
    before proxying that release's images. 404 for an unknown release."""
    document = release_document(db, release_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Release not found')
    return ReleaseCollectionOut(collection=document.collection_slug)


@router.post(
    '/documents/indexed', response_model=IndexedDocumentsOut, dependencies=[Depends(require_caller('api'))],
)
def list_indexed_documents(request: IndexedDocumentsRequest, db: Session = Depends(get_db)) -> IndexedDocumentsOut:
    """The documents a search in the named spaces can find, for Weave-API's
    search statistics: their titles, and which of them no search ever found.
    Who may see them is decided by the caller, like for the lookup above."""
    documents, complete = indexed_documents(db, request.slugs, request.lineage_ids)
    return IndexedDocumentsOut(documents=documents, complete=complete)
