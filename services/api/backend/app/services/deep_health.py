"""GET /health?deep=1: can this deployment answer a search right now, and with
what? For an integration that has to decide before it relies on it, such as a
voice bot before a call.

The route is public, so how often anybody is asked does not depend on how often
it is called: Weave-Retrieval at most once per _KEEP_SECONDS and process, and
the providers behind it even less (its app/services/provider_health.py). Only
one request asks; the others get the last answer while it is recent and wait for
the new one otherwise."""

import logging
import threading
import time

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.version import weave_version
from app.schemas.health import DeepHealthResponse
from app.services.retrieval_client import RetrievalClientError, providers_health

logger = logging.getLogger(__name__)

_KEEP_SECONDS = 10.0
# Older than this an answer says nothing any more, also not to a second request
# while the first one asks again.
_USABLE_SECONDS = 30.0

_asking = threading.Lock()
_last: tuple[float, DeepHealthResponse] | None = None


def reset() -> None:
    """Forget the last answer (tests)."""
    global _last
    _last = None


def _younger_than(seconds: float) -> DeepHealthResponse | None:
    last = _last
    return last[1] if last is not None and time.monotonic() - last[0] < seconds else None


def search_health(db: Session) -> DeepHealthResponse:
    global _last
    health = _younger_than(_KEEP_SECONDS)
    if health is not None:
        return health
    # Waited for only without a recent answer, so about once per idle period:
    # waiting requests hold worker threads, which the real ones need.
    recent = _younger_than(_USABLE_SECONDS)
    if not _asking.acquire(blocking=recent is None):
        return recent
    try:
        health = _younger_than(_KEEP_SECONDS)
        if health is None:
            health = _ask(db)
            _last = (time.monotonic(), health)
        return health
    finally:
        _asking.release()


def _ask(db: Session) -> DeepHealthResponse:
    health = {'version': weave_version(), 'search': 'ok', 'embeddings': 'unknown', 'reranker': 'unknown'}
    try:
        db.execute(text('SELECT 1'))
        db.rollback()  # gives the connection back while Weave-Retrieval is asked
        providers = providers_health() or {}
    except (SQLAlchemyError, RetrievalClientError) as exc:
        logger.warning('deep health check: no search possible: %s', type(exc).__name__)
        return DeepHealthResponse(**{**health, 'status': 'unavailable', 'search': 'unavailable'})
    for name, values in {'embeddings': ('ok', 'error'), 'reranker': ('ok', 'error', 'disabled')}.items():
        if providers.get(name) in values:
            health[name] = providers[name]
    working = health['embeddings'] == 'ok' and health['reranker'] in ('ok', 'disabled')
    return DeepHealthResponse(status='healthy' if working else 'degraded', **health)
