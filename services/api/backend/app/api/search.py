"""POST /v1/search -- hybrid search over the collections THIS caller may
read, for clients that want hits instead of a bot answer (e.g. the Weave
desktop tray app). The response shape is this API's own (`api_version`);
Weave-Tools' REST `search` answers with fewer fields.

The scope comes from the caller's identity only, exactly like
GET /v1/collections: the readable collections are asked of Weave-Retrieval
for `user.effective_teams`, and `collection`/`collections`/`filters` can only
narrow that set. A space outside it returns an empty result -- no error, no hint that it
exists. "Nur im Chat" spaces are never part of it (no `include_chat_only`):
their content is answered in the chat only.

For a technical identity (`wti_...`) the granted spaces ARE the scope: they
are not looked up by team, and no team filter applies (`allowed_teams=None`,
as in Weave-Tools' search). Its search settings fill in what the request does
not send (`_with_identity_settings`); from there on both are one request.

With `query_rewrite` Weave-Runtime may turn the question into a search text
first. That text only replaces what is searched for, never spaces, rights or
filters, and the answer names the caller's own question.

Each search writes one log line with the request id, counts and the duration,
never the question, its rewritten text or the caller (a technical identity's own audit line
carries the same id); a failed one the line every error answer of this gateway gets
(app/core/request_id.py). What the statistics keep of it is stored after the answer
(app/services/search_statistics.py).
"""

import logging
from datetime import datetime, timezone
from typing import get_args

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import ValidationError

from app.core.benchmark import BenchmarkMarker, benchmark_marker
from app.core.ratelimit import enforce_rate_limit
from app.core.request_id import elapsed_ms
from app.core.technical_audit import note_technical_call
from app.models.models import User
from app.schemas.errors import documented_answers
from app.schemas.search import (
    Classification,
    SearchFilters,
    SearchHit,
    SearchRequest,
    SearchResponse,
    SearchScores,
    SearchSource,
    SearchTrace,
)
from app.services.ingest_identity import ingest_subject
from app.services.retrieval_client import (
    RetrievalClientError,
    RetrievalRequestRejected,
    RetrievalTimeout,
    list_collections,
    search,
)
from app.services.runtime_client import RuntimeClientError, search_query
from app.services.search_statistics import SearchRecord, start_record
from app.services.technical_identity import TechnicalGrant

logger = logging.getLogger(__name__)

router = APIRouter(prefix='/v1', tags=['search'])

# From the widest audience to the narrowest.
_CLASSIFICATIONS: tuple[Classification, ...] = get_args(Classification)

# Rewriting the question gets at most this (Weave-Runtime's own limit) and half of
# what `timeout_ms` leaves, the search at least _MIN_SEARCH_SECONDS of it. With
# less than _MIN_REWRITE_SECONDS an LLM would hardly answer: not tried.
_MAX_REWRITE_SECONDS = 5.0
_MIN_REWRITE_SECONDS = 0.3
_MIN_SEARCH_SECONDS = 0.6


def _with_identity_settings(payload: SearchRequest, grant: TechnicalGrant) -> SearchRequest:
    """The request with the identity's defaults for the fields it does not
    send; a value it does send wins, also null or the API's own default. The
    same goes for each filter, and `filters: null` is null for all of them.
    Only `max_classification` is a limit: the stricter value wins.

    The request was valid before. A default that does not go with the rest is
    dropped here, so that the caller is never refused for a value it neither
    sent nor can see."""
    defaults = {name: value for name, value in grant.search_defaults if name not in payload.model_fields_set}

    def effective(name: str):
        return defaults.get(name, getattr(payload, name))

    if payload.score_basis != 'rerank':
        # A default `min_score` is about the rerank score; RRF scores would never reach it.
        defaults.pop('min_score', None)
    top_k, final_k = effective('top_k'), effective('final_k')
    if top_k is not None and final_k is not None and final_k > top_k:
        defaults.pop('final_k' if 'final_k' in defaults else 'top_k')
    if effective('min_score') is not None and payload.score_basis == 'rerank' and not effective('rerank'):
        defaults.pop('rerank' if 'rerank' in defaults else 'min_score')
    if effective('semantic_weight') is not None and effective('mode') != 'hybrid':
        defaults.pop('mode' if 'mode' in defaults else 'semantic_weight')

    filters = payload.filters or SearchFilters()
    preset = {name: value for name, value in grant.preset_filters().items() if name not in filters.model_fields_set}
    if payload.filters is None and 'filters' in payload.model_fields_set:
        preset = {}
    if grant.max_classification is not None:
        preset['max_classification'] = min(
            filters.max_classification or grant.max_classification, grant.max_classification,
            key=_CLASSIFICATIONS.index,
        )
    if preset:
        defaults['filters'] = filters.model_copy(update=preset)
    return payload.model_copy(update=defaults)


def _effective_filters(filters: SearchFilters | None) -> dict:
    """The filters for Weave-Retrieval: `valid_at` is today unless the caller
    set it, also to null."""
    filters = filters or SearchFilters()
    effective = filters.model_dump(mode='json', exclude_none=True)
    if 'valid_at' not in filters.model_fields_set:
        effective['valid_at'] = datetime.now(timezone.utc).date().isoformat()
    return effective


def _classification(hit: dict) -> Classification:
    value = hit.get('classification')
    return value if value in _CLASSIFICATIONS else 'internal'


def _format_page(page_start: int | None, page_end: int | None) -> str | None:
    if page_start is None:
        return None
    if page_end is None or page_end == page_start:
        return str(page_start)
    return f'{page_start}-{page_end}'


def _parse_scores(raw: object) -> SearchScores:
    if not isinstance(raw, dict):
        return SearchScores()
    try:
        return SearchScores.model_validate(raw)
    except ValidationError:
        return SearchScores()


def _parse_trace(raw: object, payload: SearchRequest, request: Request) -> SearchTrace | None:
    """Best-effort copy of Weave-Retrieval's trace plus this gateway's own
    fields; an older/malformed one yields `None` rather than failing the
    search."""
    if not isinstance(raw, dict):
        return None
    try:
        trace = SearchTrace.model_validate({**raw, 'degraded': None})
    except ValidationError:
        return None
    late = raw.get('timed_out')
    late = late if isinstance(late, list) else []
    vector_missing = 'embedding' in late or 'vector' in late or raw.get('vector_backend') == 's3vectors-error'
    if 'fulltext' in late and (vector_missing or trace.embedding_error or payload.mode == 'lexical'):
        trace.degraded = 'timeout'
    elif trace.embedding_error:
        trace.degraded = 'embedding_error'
    elif vector_missing:
        trace.degraded = 'fulltext_only'
    elif 'fulltext' in late:
        trace.degraded = 'semantic_only'
    elif trace.rerank_error:
        trace.degraded = 'rerank_error'
    elif 'rerank' in late:
        trace.degraded = 'rerank_skipped_timeout'
    elif (
        payload.min_score is not None and payload.score_basis == 'rerank'
        and trace.reranked and raw.get('rerank_provider') is None
    ):
        trace.degraded = 'rerank_unavailable'
    elif raw.get('metadata_unavailable') is True:
        trace.degraded = 'metadata_unavailable'
    trace.request_id = request.state.request_id
    trace.timings_ms['total'] = elapsed_ms(request)
    return trace


def _seconds_left(payload: SearchRequest, request: Request) -> float | None:
    """What `timeout_ms` leaves of this request's time; RetrievalTimeout when
    that is nothing."""
    if payload.timeout_ms is None:
        return None
    left = (payload.timeout_ms - elapsed_ms(request)) / 1000
    if left <= 0:
        raise RetrievalTimeout('no time left')
    return left


def _rewritten(payload: SearchRequest, spaces: list[str], request: Request) -> str | None:
    """The question as a search text, None to search the question itself."""
    seconds, left = _MAX_REWRITE_SECONDS, _seconds_left(payload, request)
    if left is not None:
        seconds = min(seconds, left / 2, left - _MIN_SEARCH_SECONDS)
    if seconds < _MIN_REWRITE_SECONDS:
        return None
    try:
        return search_query(question=payload.query, collections=spaces, seconds=seconds)
    except RuntimeClientError as exc:
        logger.warning('search: request_id=%s question not rewritten: %s', request.state.request_id, exc)
        return None


@router.post('/search', response_model=SearchResponse, responses=documented_answers(
    200, {502: 'Weave-Retrieval is unreachable or failed'},
))
def post_search(
    payload: SearchRequest,
    request: Request,
    user: User = Depends(enforce_rate_limit),
    benchmark: BenchmarkMarker | None = Depends(benchmark_marker),
) -> SearchResponse:
    record = start_record(request, user, payload.query, kept=benchmark is None)
    try:
        return _search(payload, request, user, record)
    finally:
        record.duration_ms = elapsed_ms(request)


def _search(payload: SearchRequest, request: Request, user: User, record: SearchRecord) -> SearchResponse:
    """The search itself; notes in `record` what the statistics need."""
    grant = user.technical
    if grant is not None:
        payload = _with_identity_settings(payload, grant)
    teams = user.effective_teams if grant is None else None
    filters = _effective_filters(payload.filters)
    wanted = [payload.collection] if payload.collection is not None else payload.collections
    query_rewritten = False if payload.query_rewrite else None
    own_timings: dict[str, float] = {}

    def without_search(degraded: str | None, total: float) -> SearchResponse:
        return SearchResponse(query=payload.query, results=[], trace=SearchTrace(
            request_id=request.state.request_id, degraded=degraded, query_rewritten=query_rewritten,
            timings_ms={**own_timings, 'total': total},
        ))

    try:
        if grant is not None:
            readable = list(grant.allowed_collections)
        else:
            readable = [
                entry['slug']
                for entry in list_collections(
                    team=teams, user=ingest_subject(user.oidc_subject), timeout_seconds=_seconds_left(payload, request)
                )
                if isinstance(entry, dict) and isinstance(entry.get('slug'), str)
            ]
        if wanted is not None:
            readable = [slug for slug in readable if slug in wanted]
        note_technical_call(request, collections=readable)
        record.spaces = readable
        if not readable:
            record.status = 'no_space'
            logger.info('search: request_id=%s no readable space', request.state.request_id)
            return without_search(None, elapsed_ms(request))
        query = payload.query
        if payload.query_rewrite:
            before = elapsed_ms(request)
            query = _rewritten(payload, readable, request) or payload.query
            query_rewritten = query != payload.query
            own_timings['rewrite'] = elapsed_ms(request) - before
        body = search(
            query=query,
            allowed_collections=readable,
            allowed_teams=teams,
            top_k=payload.top_k,
            final_k=payload.final_k,
            filters=filters,
            rerank=payload.rerank,
            min_score=payload.min_score,
            score_basis=payload.score_basis,
            mode=payload.mode,
            semantic_weight=payload.semantic_weight,
            language=payload.language,
            dedupe=payload.dedupe,
            max_chars_per_hit=payload.max_chars_per_hit,
            snippet=payload.snippet,
            timeout_seconds=_seconds_left(payload, request),
        )
    except RetrievalTimeout:
        # The caller asked for an answer in time rather than for a complete one.
        record.status, record.degraded = 'ok', 'timeout'
        total = elapsed_ms(request)
        logger.info(
            'search: request_id=%s results=0 degraded=timeout total_ms=%.0f', request.state.request_id, total,
        )
        return without_search('timeout', total)
    except RetrievalRequestRejected as exc:
        record.status = 'rejected'
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except RetrievalClientError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    hits = body.get('results') or []
    trace = _parse_trace(body.get('trace'), payload, request)
    if trace is not None:
        trace.query_rewritten = query_rewritten
        trace.timings_ms.update(own_timings)
    if 'max_classification' in filters:
        # Checked again: an older Weave-Retrieval ignores a filter it does not know.
        # It sends no classification either, so that a hit without one may be
        # confidential.
        highest = _CLASSIFICATIONS.index(filters['max_classification'])
        allowed = [
            hit for hit in hits
            if _CLASSIFICATIONS.index(_classification(hit) if 'classification' in hit else 'confidential') <= highest
        ]
        if len(allowed) < len(hits):
            logger.warning(
                'search: request_id=%s dropped %d hits above max_classification', request.state.request_id,
                len(hits) - len(allowed),
            )
            hits = allowed
            if trace is not None:
                trace.returned = len(hits)
    logger.info(
        'search: request_id=%s results=%d filtered_below_min_score=%s degraded=%s total_ms=%.0f',
        request.state.request_id, len(hits), trace and trace.filtered_below_min_score, trace and trace.degraded,
        elapsed_ms(request),
    )
    results = [
        SearchHit(
            rank=hit.get('rank') or position,
            text=hit['text'],
            text_truncated=hit.get('text_truncated') or False,
            scores=_parse_scores(hit.get('scores')),
            source=SearchSource(
                document=hit.get('original_filename') or hit['document_id'],
                document_id=hit['document_id'],
                chunk_id=hit['chunk_id'],
                citation_id=hit.get('citation_id'),
                lineage_id=hit.get('lineage_id'),
                page=_format_page(hit.get('page_start'), hit.get('page_end')),
                collection=hit.get('collection'),
                source_url=hit.get('source_url'),
                section_url=hit.get('section_url'),
                heading_path=hit.get('heading_path') or [],
                document_version=hit.get('document_version'),
                page_start=hit.get('page_start'),
                page_end=hit.get('page_end'),
                chunk_index=hit.get('chunk_index'),
                title=hit.get('title'),
                language=hit.get('language'),
                document_type=hit.get('document_type'),
                tags=hit.get('tags') or [],
                source_kind=hit.get('source_kind'),
                uploaded_at=hit.get('uploaded_at'),
                fetched_at=hit.get('fetched_at'),
                legal_status=hit.get('legal_status'),
                quality_grade=hit.get('quality_grade'),
                space=hit.get('space'),
                confluence_path=hit.get('confluence_path') or [],
                classification=_classification(hit),
                review_state=hit.get('review_state'),
                last_reviewed_at=hit.get('last_reviewed_at'),
                review_due_at=hit.get('review_due_at'),
                valid_from=hit.get('valid_from'),
                valid_until=hit.get('valid_until'),
                document_status=hit.get('document_status'),
                answer_hint=hit.get('answer_hint'),
            ),
        )
        for position, hit in enumerate(hits, start=1)
    ]
    record.status, record.degraded = 'ok', trace and trace.degraded
    record.hits = [(result, hit.get('lineage_id')) for hit, result in zip(hits, results)]
    return SearchResponse(query=payload.query, results=results, trace=trace)
