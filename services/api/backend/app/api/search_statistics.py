"""GET /v1/search/statistics -- how the searches of POST /v1/search went, and
PUT /v1/search/{request_id}/feedback -- which hits of one's own search were
useful (docs/adr/0013-such-statistik.md).

An admin sees the statistics of every space, anybody else only those of the
spaces they own, which Weave-Ingest alone knows. Asking for another space is a
404 whether it exists or not. Technical identities may rate their hits but not
read statistics (app/core/auth.py, TECHNICAL_ROUTE_SCOPES).
"""

import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.ratelimit import enforce_rate_limit
from app.models.models import User
from app.schemas.errors import documented_answers
from app.schemas.search_statistics import SearchFeedbackRequest, SearchStatistics
from app.services.ingest_identity import IngestIdentityError, ingest_subject, owned_collections
from app.services.retrieval_client import RetrievalClientError, indexed_documents
from app.services.search_report import add_documents, build_report
from app.services.search_statistics import RETENTION_DAYS, rate_hits

logger = logging.getLogger(__name__)

router = APIRouter(prefix='/v1', tags=['search'])


def _visible_spaces(user: User) -> list[str] | None:
    """The spaces whose statistics `user` may see, None for all of them. 503
    when Weave-Ingest cannot say: never "all", and never "none" either, which
    would look like a space nobody searches."""
    if user.is_admin:
        return None
    subject = ingest_subject(user.oidc_subject)
    if subject is None:
        # No account in Weave-Ingest, where spaces are owned.
        return []
    try:
        return owned_collections(subject)
    except IngestIdentityError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='Access authority unavailable'
        ) from None


@router.get('/search/statistics', response_model=SearchStatistics, responses=documented_answers(
    200, {404: 'No such knowledge space, or not one the caller owns'},
))
def get_search_statistics(
    collection: Annotated[str | None, Query(min_length=1, max_length=255)] = None,
    identity_id: UUID | None = None,
    days: Annotated[int, Query(ge=1, le=RETENTION_DAYS)] = RETENTION_DAYS,
    db: Session = Depends(get_db),
    user: User = Depends(enforce_rate_limit),
) -> SearchStatistics:
    spaces = _visible_spaces(user)
    if collection is not None and spaces is not None and collection not in spaces:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Collection not found')
    report, found = build_report(db, spaces=spaces, collection=collection, identity_id=identity_id, days=days)
    # Gives the connection back before the call to Weave-Retrieval.
    db.commit()
    try:
        if collection is not None:
            documents, complete = indexed_documents([collection])
            add_documents(report, documents, complete, found)
        elif report.found_documents:
            documents, complete = indexed_documents(
                sorted({document.collection for document in report.found_documents}),
                lineage_ids=sorted({document.lineage_id for document in report.found_documents}),
            )
            add_documents(report, documents, complete, None)
    except RetrievalClientError as exc:
        # The figures are worth having without titles.
        logger.warning('search statistics: no document titles: %s', exc)
    return report


@router.put('/search/{request_id}/feedback', status_code=status.HTTP_204_NO_CONTENT, responses=documented_answers(
    204, {404: 'No such search of this caller, or one of the hits is not part of it'},
))
def put_search_feedback(
    request_id: str,
    body: SearchFeedbackRequest,
    db: Session = Depends(get_db),
    user: User = Depends(enforce_rate_limit),
) -> None:
    """Rate hits of a search this caller made in the last 30 days. Rating a hit
    again replaces its rating. Somebody else's search, an unknown or expired one
    and a `rank` it did not have are all the same 404."""
    if not rate_hits(db, request_id, user, {hit.rank: hit.rating for hit in body.hits}):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Search not found')
