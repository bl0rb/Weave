"""Answers of POST /api/v1/search for a few seconds, for a caller that asks for
it (`SearchRequest.cache`) and may send the same question twice.

An answer is found again only under everything it depends on: the request with
the caller's rights, the effective settings, the day, and what is indexed in the
searched spaces. The latter is read before the search, never after it: a
document indexed meanwhile then belongs to a version nobody asks for again.
Whatever can change without a new version is read again for the hits of the
answer (search.still_current()). Only a document that a filter lets through just
now is missing until the answer expires.

Per process and in memory only; another replica simply searches."""

import hashlib
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import Collection
from app.schemas.search import SearchRequest, SearchResponse
from app.services.search import _if_possible, index_state, still_current

_TTL_SECONDS = 5.0
_MAX_ENTRIES = 256
# Most of a request's remaining time the look-up may use; it takes a few
# milliseconds. Later than that, the request searches without the cache.
_MAX_SHARE_OF_TIME = 0.2

_entries: OrderedDict[str, tuple[float, SearchResponse]] = OrderedDict()
_lock = threading.Lock()


@dataclass(frozen=True)
class Lookup:
    """What was read before the search; `response` is the answer, if there is one."""

    state: str
    key: str
    indexed_at: datetime | None
    index_version: str
    response: SearchResponse | None = None


def clear() -> None:
    with _lock:
        _entries.clear()


def _now() -> float:
    return time.monotonic()


def _key(request: SearchRequest, state: str) -> str:
    """Hashed, because the settings contain API keys. All of them, so that none
    that matters can be forgotten. Not `timeout_ms`: only complete answers are
    kept, and it does not change those."""
    today = datetime.now(timezone.utc).date().isoformat()
    parts = [request.model_dump_json(exclude={'timeout_ms', 'cache'}), settings.model_dump_json(), today, state]
    return hashlib.sha256('\n'.join(parts).encode()).hexdigest()


def look_up(db: Session, request: SearchRequest, deadline: float | None) -> Lookup | None:
    """The remembered answer to `request`, or what remember() needs after the
    search. None when the state of the index could not be read in time."""
    if deadline is None:
        # Without a free connection the search fails. Found out here and once:
        # both look-ups below would wait for one and go on without.
        db.connection()
    else:
        now = time.monotonic()
        deadline = now + (deadline - now) * _MAX_SHARE_OF_TIME
    indexed_at, index_version = index_state(db, request.allowed_teams, request.allowed_collections, deadline)
    # A space's classification also decides which of its documents are found,
    # and changing it indexes nothing.
    spaces = _if_possible(db, deadline, 'state of the spaces', lambda: db.execute(
        select(func.max(Collection.synced_at), func.count()).select_from(Collection)
    ).all())
    try:
        if index_version is None or not spaces:
            return None
        state = f'{index_version}|{spaces[0][0]}|{spaces[0][1]}'
        key = _key(request, state)
        with _lock:
            entry = _entries.get(key)
        if (
            entry is None or _now() - entry[0] >= _TTL_SECONDS
            or not still_current(db, request, entry[1].results, deadline)
        ):
            return Lookup(state, key, indexed_at, index_version)
        trace = entry[1].trace
        trace = trace.model_copy(update={'cached': True, 'timings_ms': dict.fromkeys(trace.timings_ms, 0.0)})
        return Lookup(state, key, indexed_at, index_version, entry[1].model_copy(update={'trace': trace}))
    finally:
        # Gives the connection back: the search may wait for a provider first.
        db.rollback()


def _is_complete(request: SearchRequest, response: SearchResponse) -> bool:
    """Whether nothing was missing, so that a new search would answer the same."""
    trace = response.trace
    no_rerank_score = (
        request.min_score is not None and request.score_basis == 'rerank'
        and bool(trace.reranked) and trace.rerank_provider is None
    )
    return not (
        trace.timed_out or trace.embedding_error or trace.rerank_error or trace.metadata_unavailable
        or trace.vector_backend in ('s3vectors-error', 'pgvector-fallback') or no_rerank_score
    )


def remember(lookup: Lookup, request: SearchRequest, response: SearchResponse) -> None:
    """Keep a complete answer. Not one during which the settings or the day
    changed: nobody knows which of the two it belongs to."""
    if not _is_complete(request, response) or _key(request, lookup.state) != lookup.key:
        return
    now = _now()
    with _lock:
        _entries[lookup.key] = (now, response)
        _entries.move_to_end(lookup.key)
        # In the order they were stored, so the expired ones come first.
        while _entries and (
            len(_entries) > _MAX_ENTRIES or now - next(iter(_entries.values()))[0] >= _TTL_SECONDS
        ):
            _entries.popitem(last=False)
