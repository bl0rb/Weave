"""GET /v1/collections -- the collections THIS authenticated caller may
read, resolved by asking Weave-Retrieval (the Collections read-authority,
Vertrag item 4) about the caller's own team via
app/services/retrieval_client.py. Behind the same auth+ratelimit dependency
as every other authenticated route (app/core/ratelimit.py's
enforce_rate_limit).

`team` is always `user.team` off the authenticated caller's own User row
(app/models/models.py) -- there is no request parameter a caller could use
to ask for a DIFFERENT team's readable collections; this route answers
"what can I read", never "what can team X read".

A technical identity (`wti_...`) has no team: it gets the metadata of exactly
the spaces an admin granted it.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.core.auth import authenticated_by_session
from app.core.ratelimit import enforce_rate_limit
from app.core.technical_audit import note_technical_call
from app.models.models import User
from app.services.ingest_identity import ingest_subject
from app.services.retrieval_client import RetrievalClientError, list_collections, lookup_collections

router = APIRouter(prefix='/v1', tags=['collections'])


@router.get('/collections')
def get_collections(request: Request, user: User = Depends(enforce_rate_limit)) -> list:
    grant = user.technical
    try:
        if grant is not None:
            note_technical_call(request, collections=grant.allowed_collections)
            return lookup_collections(grant.allowed_collections)
        # The chat's own space picker: lists "Nur im Chat" spaces too (names
        # only), but only for the browser session -- never for an API token.
        return list_collections(
            team=user.effective_teams,
            user=ingest_subject(user.oidc_subject),
            include_chat_only=authenticated_by_session(request),
        )
    except RetrievalClientError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
