"""POST /api/v1/search -- the hybrid-search endpoint -- and its companion
POST /api/v1/passage (a cited chunk plus its neighbours, see
app/services/passage.py).

Both routes sit behind `require_caller` (see app/core/auth.py): /search
for Weave-API, Weave-Runtime and Weave-Tools, /passage for Weave-API only.
The passage lookup enforces the very same apply_filters()
visibility rules as search itself.

The actual pipeline (parallel pgvector KNN + tsvector fulltext search
against contracts/chunk-store.md's `chunks` table,
Reciprocal Rank Fusion, optional reranking via settings.rerank_provider,
metadata access-control filtering) lives in app/services/search.py -- this
module is just the HTTP shell around it: request validation, the
`final_k > top_k` guard below, and turning `search()`'s `(results, trace)`
pair into a SearchResponse. That guard still matters even though
`search()` itself also trims to `final_k` after reranking: a reranker can
narrow a candidate pool, it can never be asked to produce MORE final
results than the `top_k` candidates it was actually given, so an EXPLICIT
`final_k > top_k` is rejected as a 400 up front rather than silently
clamped. An omitted `final_k` falls back to settings.search_final_k clamped
to the effective top_k (resolve_final_k()), so sending only a small
`top_k` never trips this guard; an omitted `top_k` is raised to an
explicit `final_k` (resolve_top_k()), so sending only `final_k` never
trips it either.
"""

import time

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.auth import require_caller
from app.core.db import get_db
from app.schemas.search import PassageRequest, PassageResponse, SearchRequest, SearchResponse
from app.services import response_cache
from app.services.passage import get_passage
from app.services.search import (
    SEND_RESERVE_SECONDS,
    check_document_metadata_again,
    index_state,
    refresh_control_plane,
    refresh_control_plane_within,
    resolve_final_k,
    resolve_top_k,
)
from app.services.search import search as run_search

router = APIRouter(prefix='/api/v1')


@router.post(
    '/search', response_model=SearchResponse, dependencies=[Depends(require_caller('api', 'runtime', 'tools'))]
)
def search(request: SearchRequest, db: Session = Depends(get_db)) -> SearchResponse:
    deadline = None if request.timeout_ms is None else time.monotonic() + request.timeout_ms / 1000
    # 422 for a structurally invalid body (e.g. an empty `query`) is already
    # handled by FastAPI/pydantic before this function body ever runs --
    # SearchRequest.query's `min_length=1` (app/schemas/search.py) is enough
    # on its own. The one validation rule pydantic can't express (it depends
    # on TWO fields' resolved values, each of which may fall back to a
    # settings default) is checked here instead: a reranker can narrow a
    # candidate set down, it can never be asked to hand back MORE final
    # results than it was given candidates for. Refresh first so the guard
    # sees the same central top_k/final_k defaults the search will run with.
    if deadline is None:
        refresh_control_plane()
    else:
        refresh_control_plane_within(deadline)
    top_k = resolve_top_k(request)
    final_k = resolve_final_k(request)
    if final_k > top_k:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'final_k ({final_k}) must not exceed top_k ({top_k})',
        )

    lookup = response_cache.look_up(db, request, deadline) if request.cache else None
    if lookup is not None and lookup.response is not None:
        return lookup.response
    try:
        results, trace = run_search(db, request, refresh=False, deadline=deadline)
    except DBAPIError:
        check_document_metadata_again()
        raise
    if lookup is not None:
        trace.indexed_at, trace.index_version = lookup.indexed_at, lookup.index_version
    else:
        # Here and not in search(): only this route's callers show it, and last, so
        # that it never takes time from the hits nor from sending them.
        trace.indexed_at, trace.index_version = index_state(
            db, request.allowed_teams, request.allowed_collections,
            None if deadline is None else deadline - SEND_RESERVE_SECONDS,
        )
    response = SearchResponse(query=request.query, results=results, trace=trace)
    if lookup is not None:
        response_cache.remember(lookup, request, response)
    return response


@router.post('/passage', response_model=PassageResponse, dependencies=[Depends(require_caller('api'))])
def passage(request: PassageRequest, db: Session = Depends(get_db)) -> PassageResponse:
    # One uniform 404 for "malformed id", "no such document/chunk", "chunk of
    # another document", "superseded/blocked" and "not visible to this
    # caller" -- the response must never reveal that a document exists
    # outside the caller's allowed_teams/allowed_collections.
    result = get_passage(db, request)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Passage not found')
    return result
