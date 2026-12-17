"""POST /rerank -- the one endpoint this service exists to provide. See
README.md for the full field-by-field contract trace back to
Weave-Retrieval's HttpReranker (backend/app/services/reranker.py in that
repo), the one caller this shape is built for.
"""

import asyncio
import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from app.api.deps import require_service_token
from app.core.config import settings
from app.schemas.rerank import RerankRequest, RerankResponse, RerankResultItem
from app.services.model import reranker_model

logger = logging.getLogger(__name__)

router = APIRouter()

# How long a request waits for a still-loading model before giving up.
# Deliberately about a second, not tens of seconds: a caller that gets a
# 503 here loses nothing but the reranking itself -- Weave-Retrieval
# catches the failure and answers with the untouched RRF order (see its
# reranker.py docstring). Waiting longer only makes that fallback slower.
# It compounds, too: HttpReranker retries a 503 once (two attempts in
# all) after a short pause, so every second spent blocking here is
# multiplied before the search finally gives up. A short wait still
# covers the one case worth covering -- a request arriving in the moment
# right after startup while the model is a heartbeat away from ready. The cold start itself (a
# cold weight download) is the healthcheck's job, not a request's.
_MODEL_WAIT_SECONDS = 1.0

# Same pattern as weave-embeddings after its 2026-09-22 OOM incident:
# Starlette's 40-thread pool alone would let a burst score in parallel on
# one CPU-bound onnxruntime session (each run already uses
# RERANKER_THREADS cores). RERANKER_MAX_CONCURRENT scorings at a time (one
# by default); a request that cannot get the slot within
# RERANKER_QUEUE_WAIT_SECONDS gets 503 + Retry-After instead of piling up
# -- the wait stays under Weave-Retrieval's rerank budget (3.5 s, one retry),
# and it falls back to the RRF order on failure anyway.
_RETRY_AFTER_SECONDS = 5

# A request that holds the slot only after more than queue wait plus this
# reserve since it arrived (a slow model warm-up before the queue, a
# congested event loop) frees it again with 503: its caller has spent its
# budget, and scoring it would only delay the next request.
_SCORING_RESERVE_SECONDS = 0.5

# Created lazily: an asyncio.Semaphore binds to the event loop that first
# waits on it, and this module is imported before uvicorn's loop exists.
# tests/test_rerank_api.py resets it per test for the same reason.
_rerank_semaphore: asyncio.Semaphore | None = None


def _get_rerank_semaphore() -> asyncio.Semaphore:
    global _rerank_semaphore
    if _rerank_semaphore is None:
        _rerank_semaphore = asyncio.Semaphore(settings.reranker_max_concurrent)
    return _rerank_semaphore


def _busy() -> HTTPException:
    return HTTPException(status_code=503, detail='reranker busy', headers={'Retry-After': str(_RETRY_AFTER_SECONDS)})


@router.post('/rerank', response_model=RerankResponse)
async def rerank(
    request: RerankRequest, response: Response, http_request: Request, _: None = Depends(require_service_token),
) -> RerankResponse:
    arrived = time.monotonic()
    # Checked BEFORE touching the model at all -- a cross-encoder scores
    # every document individually (see app/core/config.py's
    # reranker_max_documents docstring), so this is a CPU-latency guardrail,
    # not a memory one; 413 (Payload Too Large) rather than 422, since the
    # payload is well-formed, just too big for this deployment's configured
    # limit.
    if len(request.documents) > settings.reranker_max_documents:
        raise HTTPException(
            status_code=413,
            detail=(
                f'{len(request.documents)} documents exceeds RERANKER_MAX_DOCUMENTS '
                f'({settings.reranker_max_documents})'
            ),
        )

    if request.model is not None and request.model != settings.reranker_model:
        logger.warning(
            "rerank request named model %r but this process only ever loads %r -- scoring with the loaded model anyway",
            request.model, settings.reranker_model,
        )

    # Both the warm wait and scoring block: run them in worker threads so
    # the event loop (and /health, /ready) stays responsive.
    if not reranker_model.warm and not await run_in_threadpool(
        reranker_model.wait_until_warm, timeout=_MODEL_WAIT_SECONDS
    ):
        raise HTTPException(status_code=503, detail='reranker model is still loading; retry shortly')

    # queue_ms (waiting for the slot, after the warm wait) and score_ms go
    # into one log line per request and into Server-Timing, so a saturated
    # reranker shows up in `kubectl logs | grep queue_ms` without metrics.
    semaphore = _get_rerank_semaphore()
    queue_wait = settings.reranker_queue_wait_seconds
    queued = time.monotonic()
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=queue_wait)
    except TimeoutError as exc:
        logger.warning(
            'reranker busy, rejected documents=%d queue_ms=%.1f',
            len(request.documents), (time.monotonic() - queued) * 1000,
        )
        raise _busy() from exc
    started = time.monotonic()
    queue_ms = (started - queued) * 1000
    try:
        if started - arrived > queue_wait + _SCORING_RESERVE_SECONDS:
            logger.warning(
                'rerank request got the slot %.0f ms after it arrived; not scored documents=%d queue_ms=%.1f',
                (started - arrived) * 1000, len(request.documents), queue_ms,
            )
            raise _busy()
        # A search with a short deadline (Weave-Retrieval's timeout_ms) closes the
        # connection when it stops waiting. Scoring that has begun cannot be
        # interrupted, but a request nobody waits for must not begin.
        if await http_request.is_disconnected():
            logger.info(
                'rerank caller has gone; not scored documents=%d queue_ms=%.1f', len(request.documents), queue_ms,
            )
            raise _busy()
        scores = await run_in_threadpool(reranker_model.score, request.query, request.documents)
    finally:
        semaphore.release()
    score_ms = (time.monotonic() - started) * 1000
    logger.info('rerank scored documents=%d queue_ms=%.1f score_ms=%.1f', len(request.documents), queue_ms, score_ms)
    response.headers['Server-Timing'] = f'queue;dur={queue_ms:.1f}, score;dur={score_ms:.1f}'

    top_n = len(request.documents) if request.top_n is None else min(request.top_n, len(request.documents))
    ranked = sorted(enumerate(scores), key=lambda pair: pair[1], reverse=True)[:top_n]

    return RerankResponse(
        results=[RerankResultItem(index=index, relevance_score=score) for index, score in ranked]
    )
