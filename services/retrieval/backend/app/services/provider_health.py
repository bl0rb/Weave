"""Whether the embedding provider and the reranker answer right now, for
Weave-API's GET /health?deep=1 (app/api/health.py).

Asked directly, next to the caches and the cooldown of the search, and a failed
check starts none. At most once per _CHECK_EVERY_SECONDS and process, however
often it is asked for: the question comes from a public route, and an external
provider charges for every call."""

import logging
import threading
import time
from concurrent.futures import Future

from app.core import telemetry
from app.core.config import settings
from app.schemas.health import ProvidersHealth
from app.services.embeddings import get_provider
from app.services.reranker import RerankCandidate, get_reranker
from app.services.search import _stage_pools, _wait, refresh_control_plane_within

logger = logging.getLogger(__name__)

_CHECK_EVERY_SECONDS = 30.0
# For both together. Slower than this is no use to a search with a time limit.
_CHECK_SECONDS = 2.0
_PROBE = 'Weave'

_lock = threading.Lock()
_last: tuple[float, ProvidersHealth] | None = None


def reset() -> None:
    """Forget the last check (tests)."""
    global _last
    _last = None


def providers_health() -> ProvidersHealth:
    global _last
    with _lock:
        if _last is None or time.monotonic() - _last[0] >= _CHECK_EVERY_SECONDS:
            result = _check(time.monotonic() + _CHECK_SECONDS)
            _last = (time.monotonic(), result)
        return _last[1]


def _check(deadline: float) -> ProvidersHealth:
    refresh_control_plane_within(deadline)
    reranker = settings.rerank_provider.strip().lower() != 'none'
    embedding = _stage_pools['embedding'].submit(telemetry.bind(lambda: get_provider().embed_query(_PROBE)))
    rerank = _stage_pools['rerank'].submit(telemetry.bind(_rerank_probe)) if reranker else None
    return ProvidersHealth(
        embeddings=_outcome('embedding provider', embedding, deadline),
        reranker=_outcome('reranker', rerank, deadline) if rerank is not None else 'disabled',
    )


def _rerank_probe() -> None:
    get_reranker(budget_seconds=_CHECK_SECONDS).rerank(_PROBE, [RerankCandidate(chunk_id=0, text=_PROBE)])


def _outcome(what: str, future: Future, deadline: float) -> str:
    try:
        _wait(future, deadline)
    except Exception as exc:  # noqa: BLE001 - every failure, a misconfiguration included, is the finding
        logger.warning('health check: the %s does not answer: %s', what, exc or type(exc).__name__)
        return 'error'
    return 'ok'
