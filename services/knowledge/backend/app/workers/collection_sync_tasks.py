"""Collection-registry sync scheduler: a self-re-enqueuing Celery task
(`collection_sync_tick`) that periodically pulls Weave-Ingest's
authoritative collection registry into this service's own `collections`
mirror (see app/services/collection_sync.py, app/models/models.py's
`Collection` docstring).

Same architecture as Weave-Ingest's own app/workers/session_cleanup_tasks.py
/ app/workers/refresh_tasks.py (this service's sibling repo -- see those
modules' docstrings for the full design rationale this one only summarizes):
there is deliberately no Celery Beat in this deployment, so periodic work is
a chain of self-re-enqueued tasks (`self.app.send_task(..., countdown=...)`),
kicked off once by the `worker_ready` hook in app/workers/tasks.py and
registered with the Celery app via an explicit import at the bottom of that
same module.

Singleton discipline (nothing else guarantees only one chain is ever running
across N worker replicas) is the same Redis SET-NX-EX lock idiom, held and
renewed for the chain's entire lifetime, with the winning token threaded
through the self-re-enqueue chain exactly like the Weave-Ingest tick tasks'.

Like session_cleanup_tick's sweep (and unlike confluence_refresh_tick's
crawl-dispatch), the work itself -- fetch the registry, upsert the mirror --
is trivially idempotent and side-effect-free if run twice concurrently, so
the lock here exists purely to stop every replica in a multi-replica
deployment from redundantly re-syncing on its own clock, not because a
double-run would corrupt anything.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

from celery.exceptions import SoftTimeLimitExceeded
from redis import Redis
from sqlalchemy import select, text

from app.core.config import settings
from app.core.db import SessionLocal
from app.models.models import Document, DocumentStatus
from app.services.collection_sync import sync_collections
from app.workers import memory_tasks
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

TICK_TASK_NAME = 'weave.knowledge.collection_sync_tick'

_SYNC_LOCK_KEY = 'worker:collection-sync:tick-lock'
# Same "generous multiple of the tick interval, floor for a fast tick"
# reasoning as Weave-Ingest's _REFRESH_LOCK_TTL_MULTIPLIER/_FLOOR: comfortably
# outlives one tick (so a healthy chain's own renewal always lands well
# before expiry) while still reclaiming a genuinely dead chain in bounded
# time.
_SYNC_LOCK_TTL_MULTIPLIER = 3
_SYNC_LOCK_TTL_FLOOR_SECONDS = 60


def _sync_lock_ttl_seconds() -> int:
    return max(settings.collection_sync_tick_seconds * _SYNC_LOCK_TTL_MULTIPLIER, _SYNC_LOCK_TTL_FLOOR_SECONDS)


def _try_acquire_sync_lock() -> str | None:
    """SET NX EX -- same lock idiom as Weave-Ingest's
    session_cleanup_tasks._try_acquire_cleanup_lock. Returns the winning
    token, or None if another live chain already holds it (the caller must
    stand down, not start a second chain)."""
    token = str(uuid.uuid4())
    client = Redis.from_url(settings.redis_url, decode_responses=True)
    acquired = client.set(_SYNC_LOCK_KEY, token, nx=True, ex=_sync_lock_ttl_seconds())
    return token if acquired else None


def _renew_sync_lock(token: str) -> bool:
    """Per-tick heartbeat for the chain's leadership. False means the
    carried token is no longer the holder -- the caller (_acquire_or_renew)
    then tries a fresh acquisition and stands down only if another chain
    holds the lock, so at most one chain ever survives."""
    client = Redis.from_url(settings.redis_url, decode_responses=True)
    if client.get(_SYNC_LOCK_KEY) != token:
        return False
    client.expire(_SYNC_LOCK_KEY, _sync_lock_ttl_seconds())
    return True


def _acquire_or_renew(lock_token: str | None) -> str | None:
    """Returns the token this execution owns the lock with going forward, or
    None when it must stand down (sync only if issued a token; never
    re-enqueue without one)."""
    if lock_token is None:
        return _try_acquire_sync_lock()
    if _renew_sync_lock(lock_token):
        return lock_token
    # SH-01: a failed renewal alone doesn't mean another chain took over --
    # the key may simply have expired/been lost with no live holder. Try a
    # fresh NX acquire before standing down, so an orphaned lock is reclaimed
    # here instead of stranding the chain until worker_ready restarts it.
    return _try_acquire_sync_lock()


_REENQUEUE_MAX_ATTEMPTS = 3
_REENQUEUE_BACKOFF_SECONDS = 1


def _reenqueue_next_tick(token: str | None) -> None:
    """SH-01: bounded retries around the self-re-enqueue send -- a transient
    broker hiccup must not silently end the chain (previously an uncaught
    send_task exception here just died, same as a truly lost lock)."""
    for attempt in range(1, _REENQUEUE_MAX_ATTEMPTS + 1):
        try:
            celery_app.send_task(TICK_TASK_NAME, args=[token], countdown=settings.collection_sync_tick_seconds)
            return
        except Exception:
            if attempt >= _REENQUEUE_MAX_ATTEMPTS:
                logger.error(
                    'SH-01: collection sync failed to re-enqueue the next tick after %d attempt(s); '
                    'chain will stop until worker_ready restarts it', attempt,
                )
                return
            logger.warning('collection sync: re-enqueue attempt %d/%d failed, retrying', attempt, _REENQUEUE_MAX_ATTEMPTS)
            try:
                time.sleep(_REENQUEUE_BACKOFF_SECONDS)
            except SoftTimeLimitExceeded:
                # P3-10: the tick's soft limit must not end the chain here.
                pass


# Slack on top of one lock TTL before the kickstart's single retry, so a
# dead chain's lock has surely expired by the time the retry runs.
_KICKSTART_RETRY_SLACK_SECONDS = 5


def _retry_kickstart_once() -> None:
    """A token-less kickstart (worker_ready, app/workers/tasks.py) that
    finds the lock held cannot tell a live chain from a dead one whose lock
    simply has not expired yet -- e.g. right after a hard worker kill, when
    the dead chain's queued tick may only be redelivered by the broker much
    later. Re-send the kickstart ONCE, after the lock TTL: a live chain
    renews within one TTL, so if the lock is still held then, the retry
    stands down for good; if it expired, the retry takes over the chain.
    Never loops -- the retry carries `kickstart_retried=True`. Without this
    the permission mirror could go stale for every user (Weave-Retrieval's
    MIRROR_MAX_AGE) until the broker redelivers the dead chain's tick."""
    try:
        celery_app.send_task(
            TICK_TASK_NAME, args=[None, True], countdown=_sync_lock_ttl_seconds() + _KICKSTART_RETRY_SLACK_SECONDS
        )
    except Exception:
        logger.exception('collection sync: failed to schedule the kickstart retry; standing down')


_REDRIVE_MAX_PER_TICK = 50
_REDRIVE_CANDIDATE_LIMIT = 200
# P3-12: a PENDING document that never made progress (both attempt counters
# 0) this long after its last change had its index message lost (Redis
# restarted without persistence, a send that failed after the commit).
# Code default like the other redrive constants.
_PENDING_REDRIVE_SECONDS = 3600
_INDEX_QUEUE = 'weave.knowledge.index'


def _aware_utc(value: datetime) -> datetime:
    # Same naive-vs-aware sqlite fixup as Weave-Ingest's own
    # app/api/deps._aware_utc / import_tasks._aware_utc (a local copy --
    # workers here have no reason to import the API module).
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _redrive_counter(
    *, status: DocumentStatus, counter, max_attempts: int, backoff_fn, reindex: bool,
) -> int:
    """One redrive pass for a single (status, attempt-counter) combination --
    see _redrive_stalled_index_retries below for why there are three of
    these (incident 2026-09-22 added the embedding-failure counter/backoff
    on top of the pre-existing fetch-failure one). `counter` is a mapped
    Document column (Document.index_attempts or Document.embedding_attempts);
    `reindex` is threaded into the redriven task so a stalled REINDEX
    request (status stays INDEXED while embedding_attempts>0, see
    app/workers/tasks.py's _run_pipeline) resumes as a reindex, not a no-op
    against an already-INDEXED document.

    A document is due when it's still in `status`, has failed at least once
    but not exhausted `max_attempts`, and has sat untouched longer than
    `backoff_fn`'s own schedule for its attempt count *plus* a full extra
    tick of grace -- i.e. its originally-scheduled retry should have clearly
    already fired by now, not merely be about to.

    Local import of app.workers.tasks avoids the circular import (that
    module imports this one at the bottom to register collection_sync_tick).

    SH-03: the extra tick of grace matters because the row lock taken in
    _index_document_unlocked is released by the interim commit in the
    retry branch *before* that branch's own retry send_task runs, so a
    redrive racing a still-in-flight legitimate retry is not a safe no-op --
    it can acquire the row first and trigger a second real attempt and
    attempt-count increment for one logical failure. Checking staleness
    against exactly the retry's own backoff (rather than backoff + a tick of
    margin) would make that race the common case, not a rare one, under the
    default settings. A redriven document's `updated_at` is also bumped
    immediately so a delayed legitimate retry isn't redriven again on every
    subsequent tick.

    SH-03 fix 2: the grace margin above narrows but doesn't close the race
    with a still-in-flight legitimate retry (broker/worker delay bigger
    than backoff + margin). So before dispatching, each document is claimed
    with a conditional UPDATE ... WHERE id=:id AND updated_at=:observed AND
    counter=:observed_attempts (same targeted-UPDATE idiom as the
    post-redrive bump below) -- if a concurrent legitimate retry's own
    commit (which bumps updated_at via the model's onupdate, and always
    bumps its counter too) or another redrive already touched the row, the
    CAS affects zero rows and this dispatch is skipped instead of causing a
    second attempt + attempt-count increment for one logical failure.
    Requiring the counter to still match (not just updated_at) catches a
    concurrent legitimate commit that raced in between our candidate read
    and our claim -- updated_at alone would not, since both columns are set
    in the same commit.

    NOTE: this CAS only guards the instant of claiming/dispatch. It does
    not prevent an already in-flight legitimate retry (claimed before this
    redrive's UPDATE runs) from independently completing after the redrive
    has also been sent -- if that retry too fails transiently, both
    invocations will each increment the counter once the row lock in
    _index_document_unlocked is released by the other's commit, burning two
    attempts for one real stall event. This is a real, currently open gap
    in the retry-budget guarantee (not a closed no-op) during a sustained
    outage; closing it fully would need a per-document in-process/cross-
    replica reservation beyond this CAS. The claim itself is
    _claim_and_dispatch.
    """
    now = datetime.now(timezone.utc)
    db = SessionLocal()
    try:
        candidates = db.execute(
            select(Document.id, counter, Document.updated_at)
            .where(Document.status == status)
            .where(counter > 0)
            .where(counter < max_attempts)
            .order_by(Document.updated_at)
            .limit(_REDRIVE_CANDIDATE_LIMIT)
        ).all()
    finally:
        db.close()

    # SH-03: the original retry's own countdown already uses backoff_fn --
    # checking staleness against that exact same threshold can't tell a
    # genuinely stalled retry apart from one that is simply still
    # queued/in-flight and due to fire imminently. Require a full extra
    # tick of grace beyond the retry's own schedule so we only redrive once
    # it has clearly had time to run and hasn't.
    due = [
        (document_id, updated_at, attempts) for document_id, attempts, updated_at in candidates
        if _aware_utc(updated_at) <= now - timedelta(
            seconds=backoff_fn(attempts) + settings.collection_sync_tick_seconds,
        )
    ][:_REDRIVE_MAX_PER_TICK]

    redriven = _claim_and_dispatch(
        [(document_id, updated_at, {counter: attempts}) for document_id, updated_at, attempts in due],
        status=status, reindex=reindex,
    )
    if redriven:
        logger.info('SH-03: re-drove %d stalled index retry(ies) (status=%s)', redriven, status.value)
    return redriven


def _claim_and_dispatch(due, *, status: DocumentStatus, reindex: bool) -> int:
    """Claim each due document with a conditional UPDATE (its updated_at,
    status and the given counter values still as read) and send
    index_document for the ones claimed. `due` holds (id, observed
    updated_at, {counter column: observed value}).

    SH-03 fix 2: the claim keeps a concurrent legitimate retry or a second
    redrive from causing a duplicate attempt (see _redrive_counter). P3-12:
    on PostgreSQL the claim waits at most 2 s for the row lock
    (SET LOCAL lock_timeout): a running index_document holds it until its
    commit, and the tick must not hang behind it -- such a document is
    skipped this tick."""
    from app.workers.tasks import INDEX_TASK_NAME

    redriven = 0
    for document_id, observed_updated_at, observed_counters in due:
        db = SessionLocal()
        try:
            if db.bind.dialect.name == 'postgresql':
                db.execute(text("SET LOCAL lock_timeout = '2s'"))
            update = (
                Document.__table__.update()
                .where(Document.id == document_id)
                .where(Document.status == status)
                .where(Document.updated_at == observed_updated_at)
            )
            for column, value in observed_counters.items():
                update = update.where(column == value)
            result = db.execute(update.values(updated_at=datetime.now(timezone.utc)))
            db.commit()
            claimed = result.rowcount == 1
        except Exception:
            db.rollback()
            logger.warning('SH-03: could not claim document %s for a redrive this tick', document_id, exc_info=True)
            claimed = False
        finally:
            db.close()
        if not claimed:
            logger.info(
                'SH-03: skipping redrive for document %s; already claimed by a concurrent retry or redrive',
                document_id,
            )
            continue
        try:
            celery_app.send_task(INDEX_TASK_NAME, args=[str(document_id)], kwargs={'reindex': reindex})
        except Exception:
            logger.exception('SH-03: failed to re-drive stalled index retry for document %s', document_id)
            continue
        redriven += 1
    return redriven


def _index_queue_backlog() -> int | None:
    """Messages waiting in weave.knowledge.index; None if Redis does not
    answer within 2 s."""
    try:
        client = Redis.from_url(settings.redis_url, socket_timeout=2, socket_connect_timeout=2)
        return int(client.llen(_INDEX_QUEUE))
    except Exception:
        logger.warning('lost PENDING sweep: index queue length unknown (Redis unreachable); skipped this tick')
        return None


def _redrive_lost_pending() -> int:
    """P3-12: re-send index_document for PENDING documents that never made
    progress (index_attempts and embedding_attempts both 0) and have not
    changed for _PENDING_REDRIVE_SECONDS -- their message was lost. Runs
    only while the index queue is empty (under a steady backlog, never; a
    document may simply still be waiting) and not at all if Redis cannot
    say. A duplicate send is harmless: index_document of an indexed
    document is a no-op. Each send bumps updated_at, so a document is
    re-sent at most once per window. Legacy PENDING rows without release
    metadata are re-sent too and stay no-ops (docs/betrieb.md has the SQL
    to find them)."""
    backlog = _index_queue_backlog()
    if backlog != 0:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=_PENDING_REDRIVE_SECONDS)
    db = SessionLocal()
    try:
        candidates = db.execute(
            select(Document.id, Document.updated_at)
            .where(Document.status == DocumentStatus.PENDING)
            .where(Document.index_attempts == 0)
            .where(Document.embedding_attempts == 0)
            .where(Document.updated_at <= cutoff)
            .order_by(Document.updated_at)
            .limit(_REDRIVE_MAX_PER_TICK)
        ).all()
    finally:
        db.close()
    redriven = _claim_and_dispatch(
        [
            (document_id, updated_at, {Document.index_attempts: 0, Document.embedding_attempts: 0})
            for document_id, updated_at in candidates
        ],
        status=DocumentStatus.PENDING, reindex=False,
    )
    if redriven:
        logger.warning('lost PENDING sweep: re-sent %d document(s) whose index message was lost', redriven)
    return redriven


def _redrive_stalled_index_retries() -> int:
    """SH-03: durable re-drive for a retry whose own self-re-enqueue
    send_task never reached the broker (see app/workers/tasks.py's
    TransientFetchError and EmbeddingProviderError retry branches) -- both
    deliberately leave the document retry-eligible instead of marking it
    FAILED, so this periodic sweep is what actually resends them. Runs
    four passes, one per (status, attempt-counter) combination a stalled
    retry can be sitting in (incident 2026-09-22 added the second, third
    and fourth on top of the original fetch-retry pass):

    1. PENDING + index_attempts: a stalled markdown-fetch retry (original
       behaviour, unchanged).
    2. PENDING + embedding_attempts: a stalled embedding retry for a
       document's FIRST index (status never advances past PENDING until a
       successful commit -- see _run_pipeline).
    3. INDEXED + embedding_attempts: a stalled embedding retry for a
       REINDEX of an already-INDEXED document (status stays INDEXED
       throughout a reindex attempt -- see _run_pipeline's reindex-aware
       skip check) -- redriven with reindex=True so it resumes as a
       reindex rather than a no-op.
    4. INDEXED + index_attempts: a stalled markdown-FETCH retry for a
       REINDEX of an already-INDEXED document (reindex=True skips the
       early-return in _run_pipeline, so a TransientFetchError there
       increments index_attempts while status stays INDEXED -- none of
       passes 1-3 match this combination, so without this pass such a
       stalled reindex is invisible to the redrive and can get stuck
       forever if its own retry send_task is also lost) -- redriven with
       reindex=True for the same reason as pass 3.
    """
    from app.workers.tasks import _MAX_ATTEMPTS, _backoff_seconds, _embedding_backoff_seconds

    embedding_max_attempts = settings.embedding_max_attempts
    redriven = _redrive_counter(
        status=DocumentStatus.PENDING, counter=Document.index_attempts,
        max_attempts=_MAX_ATTEMPTS, backoff_fn=_backoff_seconds, reindex=False,
    )
    redriven += _redrive_counter(
        status=DocumentStatus.PENDING, counter=Document.embedding_attempts,
        max_attempts=embedding_max_attempts, backoff_fn=_embedding_backoff_seconds, reindex=False,
    )
    redriven += _redrive_counter(
        status=DocumentStatus.INDEXED, counter=Document.embedding_attempts,
        max_attempts=embedding_max_attempts, backoff_fn=_embedding_backoff_seconds, reindex=True,
    )
    redriven += _redrive_counter(
        status=DocumentStatus.INDEXED, counter=Document.index_attempts,
        max_attempts=_MAX_ATTEMPTS, backoff_fn=_backoff_seconds, reindex=True,
    )
    return redriven


def _run_sync() -> int:
    """One sync pass in its own short-lived session -- standalone (not
    gated on the leadership lock) so it stays directly testable/callable,
    same shape as the Weave-Ingest tick tasks' own dispatch/sweep
    functions."""
    db = SessionLocal()
    try:
        return sync_collections(db)
    finally:
        db.close()


@celery_app.task(
    name=TICK_TASK_NAME, bind=True, acks_late=True, reject_on_worker_lost=True,
    # P3-10: stop the work before the leadership lock (TTL three ticks)
    # could lapse under this tick; each step catches it and the chain
    # re-enqueues. No hard limit: a kill would end the chain.
    soft_time_limit=_sync_lock_ttl_seconds() - settings.collection_sync_tick_seconds,
)
def collection_sync_tick(self, lock_token: str | None = None, kickstart_retried: bool = False) -> None:
    """One fetch-and-upsert cycle, then self-re-enqueue -- see the module
    docstring for the singleton design. `lock_token=None` is the sentinel
    the worker_ready kickstart uses (it doesn't hold the lock yet, unlike
    every self-re-enqueued continuation, which always passes its held
    token); acks_late+reject_on_worker_lost means a hard worker kill
    mid-tick gets redelivered, which -- combined with the lock still being
    valid -- keeps the chain alive across that crash instead of silently
    dying with it.

    A token-less kickstart that finds the lock held re-sends itself once
    (`kickstart_retried=True`, see _retry_kickstart_once); the default keeps
    old `args=[None]` / `args=[token]` messages valid.
    """
    try:
        token = _acquire_or_renew(lock_token)
    except Exception:
        # A Redis error here (unlike a clean None return) is transient, not
        # a legitimate loss of leadership -- re-enqueue with the SAME token
        # this execution was called with (never a freshly acquired one,
        # since acquire/renew itself is what just failed) so the next tick
        # simply retries instead of the whole chain silently dying on one
        # Redis blip.
        logger.exception('collection sync: acquire/renew of the leadership lock failed; retrying next tick')
        _reenqueue_next_tick(lock_token)
        return
    if token is None:
        if lock_token is None and not kickstart_retried:
            logger.info('collection sync: kickstart found the leadership lock held; re-checking once after its TTL')
            _retry_kickstart_once()
            return
        logger.info('collection sync: leadership lock unavailable (already held elsewhere, or lease lost); standing down')
        return
    # One outer finally (P3-10): the soft time limit may fire anywhere, also
    # inside an except handler below; the next tick is sent regardless.
    try:
        try:
            count = _run_sync()
            logger.info('collection sync: synced %d collection(s)', count)
        except Exception:
            logger.exception('collection sync tick failed')
        try:
            # SH-03: durable re-drive for stalled index retries, piggybacked on
            # this already-periodic tick -- see _redrive_stalled_index_retries.
            _redrive_stalled_index_retries()
        except Exception:
            logger.exception('collection sync: stalled index retry re-drive failed')
        try:
            # P3-12: PENDING documents whose index message was lost.
            _redrive_lost_pending()
        except Exception:
            logger.exception('collection sync: lost PENDING sweep failed')
        try:
            # ADR-0009: rebuild the knowledge memory of collections that changed.
            memory_tasks.schedule_memory_builds()
        except Exception:
            logger.exception('collection sync: scheduling knowledge memory builds failed')
    finally:
        _reenqueue_next_tick(token)
