"""Document freshness ticks: `document_review_tick` (due reviews ->
`review_due` Prüfaufgaben + webhook event document.review_due, see
app/services/document_freshness.py) and `change_notification_tick` (new
releases -> topic-subscription notifications, see
app/services/change_feed.py).

Same architecture as app/workers/session_cleanup_tasks.py -- see that
module's docstring: no Celery Beat, each tick is a self-re-enqueuing chain
kicked off by the `worker_ready` hook in app/workers/tasks.py and registered
via an explicit import at the bottom of tasks.py; a Redis SET-NX-EX lock per
chain (held and renewed for the chain's lifetime, handed over to a fresh
token on every re-enqueue -- app/workers/tick_lock.py, which also keeps the
hourly review chain's countdowns below the broker's visibility timeout)
keeps exactly one chain alive across replicas.
Both passes are idempotent (one active task per document, one
notification per subscription and job, `subscribers_notified_at` marks
progress), so the lock only avoids redundant work.

`run_document_review_pass` / `run_change_notification_pass` are the
lock-free bodies, directly callable from tests.
"""

import logging
import time
import uuid

from redis import Redis

from app.core.config import settings
from app.database.session import SessionLocal
from app.models.models import Collection, Job
from app.services import change_feed, document_freshness
from app.workers import tick_lock
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

REVIEW_TICK_TASK_NAME = 'document_review_tick'
CHANGE_TICK_TASK_NAME = 'change_notification_tick'

_LOCK_KEYS = {
    REVIEW_TICK_TASK_NAME: 'worker:document-review:tick-lock',
    CHANGE_TICK_TASK_NAME: 'worker:change-notification:tick-lock',
}
_REENQUEUE_MAX_ATTEMPTS = 3
_REENQUEUE_RETRY_SECONDS = (1, 2)


def _interval(task_name: str) -> int:
    if task_name == REVIEW_TICK_TASK_NAME:
        return max(settings.document_review_tick_seconds, 1)
    return max(settings.change_notification_tick_seconds, 1)


def _lock_ttl(task_name: str) -> int:
    return tick_lock.lock_ttl(_interval(task_name))


def _client() -> Redis:
    return Redis.from_url(settings.redis_url, decode_responses=True)


def _acquire_or_renew(task_name: str, lock_token: str | None, prev_token: str | None = None) -> str | None:
    """The token this execution owns the chain's lock with, or None when
    another live chain holds it (stand down, do not re-enqueue). Also
    completes the predecessor's hand-over if it never happened."""
    client = _client()
    key = _LOCK_KEYS[task_name]
    if lock_token is not None and tick_lock.renew_or_take_over(client, key, lock_token, prev_token, _lock_ttl(task_name)):
        return lock_token
    token = str(uuid.uuid4())
    return token if client.set(key, token, nx=True, ex=_lock_ttl(task_name)) else None


def _hand_over(task_name: str, token: str, next_token: str) -> bool:
    """Moves the chain's lock to the token of the next tick (tick_lock)."""
    return tick_lock.hand_over(_client(), _LOCK_KEYS[task_name], token, next_token, _lock_ttl(task_name))


def _reenqueue(task, task_name: str, token: str | None, prev_token: str | None = None, due_at: str | None = None, countdown: int | None = None) -> bool:
    for attempt in range(1, _REENQUEUE_MAX_ATTEMPTS + 1):
        try:
            task.app.send_task(
                task_name, args=[token], headers=tick_lock.headers(prev_token, due_at),
                countdown=countdown if countdown is not None else tick_lock.cadence(_interval(task_name)),
            )
            return True
        except Exception:
            if attempt >= _REENQUEUE_MAX_ATTEMPTS:
                logger.error('%s chain ended -- failed to re-enqueue after %s attempt(s)', task_name, attempt, exc_info=True)
                return False
            time.sleep(_REENQUEUE_RETRY_SECONDS[min(attempt - 1, len(_REENQUEUE_RETRY_SECONDS) - 1)])


def run_document_review_pass() -> dict:
    """One review pass plus the webhook for every newly opened task."""
    db = SessionLocal()
    try:
        result = document_freshness.run_review_tick(db)
        from app.workers import webhook_tasks

        if result['pending_webhooks'] and webhook_tasks.schema_behind(db):
            # A new worker before the backend migrated: leave the reminders
            # unmarked, the first tick after the migration sends them.
            return {**result, 'webhooks': 0}
        sent = 0
        for task_id, job_id, collection_id in result['pending_webhooks']:
            try:
                job, collection = db.get(Job, job_id), db.get(Collection, collection_id)
                staged = (
                    webhook_tasks.stage_review_due_event(db, job, collection)
                    if job is not None and collection is not None else []
                )
                # The delivery rows and the "sent" mark commit together: a
                # failure (or a worker that dies before the commit) leaves
                # neither, and the next tick sends the reminder exactly once.
                document_freshness.mark_webhook_sent(db, task_id)
                db.commit()
            except Exception:  # noqa: BLE001 - the task exists; a webhook failure must not undo it
                logger.exception('document review: webhook dispatch failed for job %s', job_id)
                db.rollback()
                continue
            webhook_tasks.enqueue_deliveries(staged)
            sent += sum(1 for delivery in staged if delivery.status == 'pending')
        return {**result, 'webhooks': sent}
    finally:
        db.close()


def run_change_notification_pass() -> int:
    db = SessionLocal()
    try:
        return change_feed.process_pending_releases(db)
    finally:
        db.close()


def _tick(task, task_name: str, lock_token: str | None, body, prev_token: str | None = None, due_at: str | None = None) -> None:
    prev_token, due_at = tick_lock.from_request(task.request, prev_token, due_at)
    try:
        token = _acquire_or_renew(task_name, lock_token, prev_token)
    except Exception:
        logger.exception('%s: acquire/renew of the leadership lock failed; retrying next tick', task_name)
        _reenqueue(task, task_name, lock_token, prev_token, due_at)
        return
    if token is None:
        logger.info('%s: leadership lock held elsewhere; standing down', task_name)
        return
    # The work runs every interval; the chain ticks at most every half
    # visibility timeout in between (tick_lock.schedule).
    run, next_due, countdown = tick_lock.schedule(_interval(task_name), due_at)
    try:
        if run:
            body()
    except Exception:
        logger.exception('%s failed', task_name)
    finally:
        tick_lock.continue_chain(
            task_name, token, lambda next_token: _reenqueue(task, task_name, next_token, token, next_due, countdown),
            lambda current, next_token: _hand_over(task_name, current, next_token),
        )


@celery_app.task(name=REVIEW_TICK_TASK_NAME, bind=True, acks_late=True, reject_on_worker_lost=True)
def document_review_tick(self, lock_token: str | None = None, prev_token: str | None = None, due_at: str | None = None) -> None:
    def body() -> None:
        result = run_document_review_pass()
        if result['created'] or result['dismissed']:
            logger.info(
                'document review: %s task(s) opened, %s dismissed, %s webhook(s)',
                len(result['created']), result['dismissed'], result['webhooks'],
            )

    _tick(self, REVIEW_TICK_TASK_NAME, lock_token, body, prev_token, due_at)


@celery_app.task(name=CHANGE_TICK_TASK_NAME, bind=True, acks_late=True, reject_on_worker_lost=True)
def change_notification_tick(self, lock_token: str | None = None, prev_token: str | None = None, due_at: str | None = None) -> None:
    def body() -> None:
        created = run_change_notification_pass()
        if created:
            logger.info('change feed: %s notification(s) created', created)

    _tick(self, CHANGE_TICK_TASK_NAME, lock_token, body, prev_token, due_at)
