"""What is kept of each POST /v1/search for the statistics (ADR 0013), how it is
deleted again, and the ratings of its hits. The report made of it is
app/services/search_report.py.

Recording never touches the search: the route only fills a `SearchRecord`, and
`SearchStatisticsMiddleware` stores it once the answer has been sent, whatever
that was -- hits, none, an error, a crash. If storing fails, the statistics lack
one search and nothing else happens.

A technical identity is recorded by its id. A person is not: nothing stored
says who it was, only how many different ones searched a space, because their
sums are shown from `MIN_PERSONS` on. A question is stored only for an identity
that has `log_search_questions`, only when the search found nothing, and only
masked (app/services/question_masking.py). It must never reach a log line.
"""

import hashlib
import hmac
import logging
import math
import threading
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

import anyio.to_thread
from fastapi import Request
from sqlalchemy import Select, delete, func, insert, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core import db as db_module
from app.core.config import settings
from app.models.models import SearchEvent, SearchEventHit, SearchEventSpace, SearchSpacePerson, User
from app.schemas.search import SearchHit
from app.services.question_masking import mask_question

logger = logging.getLogger(__name__)

RETENTION_DAYS = 30
# The searches of people count in the figures of a space once this many
# different people searched it within the retention period.
MIN_PERSONS = 5
# In place of a slug: the search covered no space.
NO_SPACE = ''
# Ten buckets each. RRF scores end at about 0.033; what is above counts as the last.
SCORE_BUCKET_SIZES = {'rerank': 0.1, 'rrf': 0.005}

_CLEANUP_INTERVAL_SECONDS = 3600.0
_STATE_KEY = 'search_record'
# Threads, and so database connections, that storing may take from the searches.
_STORE_LIMITER = anyio.CapacityLimiter(2)


def first_day(days: int) -> date:
    """The first of the last `days` days (UTC), today included."""
    return datetime.now(timezone.utc).date() - timedelta(days=days - 1)


def _tag(*parts: str) -> str:
    return hmac.new(settings.secret_key.encode(), ':'.join(('search', *parts)).encode(), hashlib.sha256).hexdigest()


def _caller_tag(event_id: uuid.UUID, user_id: uuid.UUID) -> str:
    return _tag('event', event_id.hex, user_id.hex)


@dataclass
class SearchRecord:
    event_id: uuid.UUID
    user_id: uuid.UUID
    # None for a person.
    identity_id: uuid.UUID | None
    identity_name: str | None
    # As it was asked, and only if it may be stored at all.
    question: str | None
    spaces: list[str] = field(default_factory=list)
    # Stays 'error' when the route fails before it knows better.
    status: str = 'error'
    degraded: str | None = None
    duration_ms: float = 0.0
    # As answered, each with the `lineage_id` Weave-Retrieval sent for it.
    hits: list[tuple[SearchHit, object]] = field(default_factory=list)


def start_record(request: Request, user: User, question: str, *, kept: bool = True) -> SearchRecord:
    """The record of this request; stored once the answer is out."""
    grant = user.technical
    record = SearchRecord(
        event_id=uuid.UUID(request.state.request_id),
        user_id=user.id,
        identity_id=None if grant is None else user.id,
        identity_name=None if grant is None else grant.name,
        question=question if kept and grant is not None and grant.log_search_questions else None,
    )
    if kept:
        setattr(request.state, _STATE_KEY, record)
    return record


def _hit_row(event_id: uuid.UUID, hit: SearchHit, lineage_id: object) -> dict:
    basis = 'rerank' if hit.scores.rerank is not None else 'rrf'
    score = getattr(hit.scores, basis)
    bucket = None
    if score is not None and math.isfinite(score):
        # 0.3 / 0.1 is slightly less than 3.
        bucket = min(9, max(0, int(score / SCORE_BUCKET_SIZES[basis] + 1e-9)))
    return {
        'event_id': event_id, 'rank': hit.rank, 'collection': hit.source.collection or NO_SPACE,
        # An older Weave-Retrieval does not send it.
        'lineage_id': lineage_id if isinstance(lineage_id, str) and lineage_id else hit.source.document_id,
        'score_basis': None if bucket is None else basis, 'score_bucket': bucket,
    }


def _insert(db: Session, record: SearchRecord) -> None:
    today = first_day(1)
    # Sorted: two parallel searches must not lock the rows below crosswise.
    spaces = sorted(set(record.spaces)) or [NO_SPACE]
    question = None
    # A search that had to do without something proves no gap in the documents.
    if record.question is not None and record.status == 'ok' and record.degraded is None and not record.hits:
        question = mask_question(record.question)
    db.execute(insert(SearchEvent).values(
        id=record.event_id, day=today, identity_id=record.identity_id, identity_name=record.identity_name,
        caller_tag=None if record.identity_id else _caller_tag(record.event_id, record.user_id),
        status=record.status, degraded=record.degraded, duration_ms=round(record.duration_ms),
        result_count=len(record.hits), question=question,
    ))
    db.execute(insert(SearchEventSpace), [{'event_id': record.event_id, 'collection': slug} for slug in spaces])
    if record.hits:
        db.execute(insert(SearchEventHit), [_hit_row(record.event_id, *hit) for hit in record.hits])
    if record.identity_id is None:
        dialect_insert = postgresql_insert if db.get_bind().dialect.name == 'postgresql' else sqlite_insert
        seen = dialect_insert(SearchSpacePerson).values([
            {'collection': slug, 'person_tag': _tag('space', slug, record.user_id.hex), 'last_day': today}
            for slug in spaces
        ])
        db.execute(seen.on_conflict_do_update(
            index_elements=['collection', 'person_tag'], set_={'last_day': seen.excluded.last_day},
            where=SearchSpacePerson.last_day < seen.excluded.last_day,
        ))


def _store(record: SearchRecord) -> None:
    try:
        with db_module.SessionLocal() as db:
            _insert(db, record)
            db.commit()
    except Exception as exc:
        # Only what kind of error: the text of a database error repeats the
        # values of the statement, the question among them.
        logger.warning('search: request_id=%s not in the statistics: %s', record.event_id.hex, type(exc).__name__)


class SearchStatisticsMiddleware:
    """Stores the record of a search after the last byte of its answer. Pure
    ASGI and the outermost one, so that this also holds for a crash, which
    RequestIdMiddleware answers."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await self.app(scope, receive, send)
        finally:
            # What `request.state` writes to; made by RequestIdMiddleware.
            record = scope.get('state', {}).get(_STATE_KEY)
            if record is not None:
                await anyio.to_thread.run_sync(_store, record, limiter=_STORE_LIMITER)


def delete_expired(db: Session) -> None:
    expired = select(SearchEvent.id).where(SearchEvent.day < first_day(RETENTION_DAYS))
    # Explicit: SQLite does not act on ON DELETE CASCADE here.
    for model in (SearchEventHit, SearchEventSpace):
        db.execute(delete(model).where(model.event_id.in_(expired)))
    db.execute(delete(SearchEvent).where(SearchEvent.day < first_day(RETENTION_DAYS)))
    db.execute(delete(SearchSpacePerson).where(SearchSpacePerson.last_day < first_day(RETENTION_DAYS)))
    db.commit()


def _clean_up_until(stopped: threading.Event) -> None:
    while True:
        try:
            with db_module.SessionLocal() as db:
                delete_expired(db)
        except Exception as exc:
            # The next round tries again; until then no report shows these rows.
            logger.warning('search statistics: expired rows not deleted: %r', exc)
        if stopped.wait(_CLEANUP_INTERVAL_SECONDS):
            return


def start_cleanup() -> threading.Event:
    """Deletes what has expired, now and every hour, until the returned event is
    set. A thread and not the searches themselves: without any traffic the rows
    have to go as well. Several replicas doing so do no harm."""
    stopped = threading.Event()
    threading.Thread(target=_clean_up_until, args=(stopped,), name='search-statistics-cleanup', daemon=True).start()
    return stopped


def spaces_with_enough_people() -> Select:
    """Judged over the whole retention period. A report about a shorter one has
    no searches of people at all: the difference of two periods could be the
    searches of a single person."""
    return (
        select(SearchSpacePerson.collection)
        .where(SearchSpacePerson.last_day >= first_day(RETENTION_DAYS))
        .group_by(SearchSpacePerson.collection)
        .having(func.count() >= MIN_PERSONS)
    )


def rate_hits(db: Session, request_id: str, user: User, ratings: dict[int, str]) -> bool:
    """Stores `ratings` (rank -> rating) for a search `user` made. False, with
    nothing stored, if there is no such search of theirs, it has expired, or one
    of the hits is not part of it -- deliberately not told apart."""
    try:
        event = db.get(SearchEvent, uuid.UUID(request_id))
    except ValueError:
        return False
    if event is None or event.day < first_day(RETENTION_DAYS):
        return False
    if user.technical is not None:
        own = event.identity_id == user.id
    else:
        own = event.caller_tag is not None and hmac.compare_digest(event.caller_tag, _caller_tag(event.id, user.id))
    if not own:
        return False
    hits = db.scalars(
        select(SearchEventHit).where(SearchEventHit.event_id == event.id, SearchEventHit.rank.in_(ratings))
    ).all()
    if len(hits) < len(ratings):
        return False
    for hit in hits:
        hit.rating = ratings[hit.rank]
    db.commit()
    return True
