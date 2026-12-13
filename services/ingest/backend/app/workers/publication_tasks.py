"""Durable portal publication delivery and its non-blocking reconciler."""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

from redis import Redis
from sqlalchemy import or_, select, update

from app.core.config import settings
from app.database.session import SessionLocal
from app.models.models import DocumentRelease, ImportRun, ImportRunStatus, Job, JobStatus, KnowledgeWithdrawal, User
from app.services.publications import (
    PublicationValidationError,
    build_collection_registry_changed_payload,
    canonical_snapshot,
    publication_configured,
    release_endpoint,
)
from app.services import document_freshness, object_store
from app.services.webhooks import send_knowledge_event
from app.workers.celery_app import celery_app, enqueued_at, parse_utc

logger = logging.getLogger(__name__)

DELIVERY_TASK_NAME = 'deliver_release'
COLLECTION_NOTIFICATION_TASK_NAME = 'notify_collection_registry_changed'
TICK_TASK_NAME = 'publication_tick'
_LOCK_KEY = 'worker:portal-publication:tick-lock'
_MAX_ERROR_CHARS = 2000
_BACKOFF_SECONDS = (30, 60, 120, 240)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _forced_reimport(job: Job | None) -> bool:
    info = job.processing_info if job is not None and isinstance(job.processing_info, dict) else {}
    job_settings = info.get('settings') if isinstance(info.get('settings'), dict) else {}
    import_info = job_settings.get('import') if isinstance(job_settings.get('import'), dict) else {}
    return bool(import_info.get('forced_reimport'))


def auto_release_import_jobs(db, run_id: str, job_ids: list[str] | None = None) -> int:
    """Release the finished documents of an import run whose configuration
    asks for it (options.auto_release), as if the run's owner had approved
    each one in the portal. Every portal check still applies: a document the
    owner may not release, one with quality grade C (needs an explicit
    confirmation) or one the quality gate blocks stays in review. Returns
    the number of documents released; never raises.
    """
    # Lazy: the API modules import the workers.
    from app.api.portal import _collection_for_job, release_portal_document
    from app.schemas.portal import PortalReleaseRequest
    from fastapi import HTTPException

    run = db.get(ImportRun, run_id)
    options = run.options if run is not None and isinstance(run.options, dict) else {}
    if run is None or run.status != ImportRunStatus.FINISHED or not options.get('auto_release') or not run.owner_id:
        return 0
    if not publication_configured():
        return 0
    owner = db.get(User, run.owner_id)
    if owner is None:
        return 0
    query = select(Job.id).where(Job.import_run_id == run.id, Job.status == JobStatus.FINISHED)
    if job_ids is not None:
        query = query.where(Job.id.in_(job_ids))
    candidates = db.scalars(query.where(~Job.id.in_(select(DocumentRelease.job_id)))).all()
    released = 0
    for job_id in candidates:
        try:
            job = db.get(Job, job_id)
            if _forced_reimport(job):
                # Converted again by an admin re-ingest, which releases only
                # what was released before (app/services/reingest.py);
                # auto-releasing would also publish pages a reviewer skipped,
                # parked or never approved. New and changed pages of the same
                # run are auto-released as usual.
                continue
            collection = _collection_for_job(db, job) if job is not None else None
            if collection is None:
                continue
            digest = canonical_snapshot(db, job, collection)[1]
            release_portal_document(job_id, PortalReleaseRequest(markdown_sha256=digest), db, owner)
            released += 1
        except (HTTPException, PublicationValidationError) as exc:
            db.rollback()
            logger.info('auto-release skipped job %s of import run %s: %s', job_id, run_id, getattr(exc, 'detail', exc))
        except Exception:
            db.rollback()
            logger.exception('auto-release failed for job %s of import run %s', job_id, run_id)
    return released


def _backoff(attempt: int) -> int:
    return _BACKOFF_SECONDS[min(max(attempt - 1, 0), len(_BACKOFF_SECONDS) - 1)]


def _claim(db, release_id: str) -> tuple[DocumentRelease | None, str | None]:
    token = str(uuid.uuid4())
    now = _now()
    lease_until = now + timedelta(seconds=max(1, settings.publication_lease_seconds))
    result = db.execute(
        update(DocumentRelease)
        .where(
            DocumentRelease.id == release_id,
            DocumentRelease.status == 'pending',
            or_(DocumentRelease.lease_until.is_(None), DocumentRelease.lease_until <= now),
            or_(DocumentRelease.next_attempt_at.is_(None), DocumentRelease.next_attempt_at <= now),
        )
        .values(lease_token=token, lease_until=lease_until, updated_at=now)
    )
    db.commit()
    if not result.rowcount:
        return None, None
    return db.get(DocumentRelease, release_id), token


def _finish(db, release_id: str, token: str, values: dict) -> None:
    values = {**values, 'updated_at': _now(), 'lease_token': None, 'lease_until': None}
    db.execute(
        update(DocumentRelease)
        .where(DocumentRelease.id == release_id, DocumentRelease.lease_token == token)
        .values(**values)
    )
    db.commit()


@celery_app.task(name=DELIVERY_TASK_NAME, bind=True, acks_late=True, reject_on_worker_lost=True)
def deliver_release(self, release_id: str) -> None:
    db = SessionLocal()
    try:
        release, token = _claim(db, release_id)
        if release is None or token is None:
            return
        if not publication_configured():
            _finish(db, release_id, token, {
                'status': 'failed',
                'error_message': 'Portal publication is not configured',
            })
            return

        job = db.get(Job, release.job_id)
        if job is None or document_freshness.has_newer_release(db, job):
            # A newer version of the lineage was released meanwhile: this one
            # must never reach Knowledge again. Not retried.
            _finish(db, release_id, token, {
                'status': 'failed',
                'error_message': 'Superseded by a newer released version of this document',
                'next_attempt_at': None,
            })
            return
        payload = dict(release.payload)
        # The lineage identity comes from the job, the single owner of it --
        # also for payloads frozen before contract v2.
        payload['lineage_id'] = job.lineage_id
        http_status, error_message = send_knowledge_event(
            release_endpoint(),
            payload,
            settings.portal_knowledge_webhook_secret,
            frozenset(settings.webhook_private_host_allowlist),
        )
        attempt = release.attempts + 1
        if error_message is None:
            _finish(db, release_id, token, {
                'status': 'sent', 'attempts': attempt, 'error_message': None,
                'next_attempt_at': None,
            })
            return

        final = 400 <= http_status < 500 or attempt >= max(1, settings.publication_max_attempts)
        _finish(db, release_id, token, {
            'status': 'failed' if final else 'pending',
            'attempts': attempt,
            'error_message': str(error_message)[:_MAX_ERROR_CHARS],
            'next_attempt_at': None if final else _now() + timedelta(seconds=_backoff(attempt)),
        })
        if not final:
            try:
                self.app.send_task(DELIVERY_TASK_NAME, args=[release_id], countdown=_backoff(attempt))
            except Exception:
                logger.exception('failed to schedule retry for release %s', release_id)
    except Exception:
        db.rollback()
        logger.exception('release delivery %s failed before durable result', release_id)
        # The lease expires and the reconciler will reclaim the row after a
        # crash or an unexpected local failure.
    finally:
        db.close()


@celery_app.task(
    name=COLLECTION_NOTIFICATION_TASK_NAME,
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def notify_collection_registry_changed(self, slug: str, attempt: int = 0) -> None:
    """Tell Knowledge to re-fetch the Collection registry.

    This dedicated service-to-service channel replaces the former fan-out to
    arbitrary user webhooks. It carries no ACL and periodic registry polling
    remains the fallback if this best-effort notification cannot be sent.
    """
    if not publication_configured():
        logger.warning('collection registry changed, but Knowledge publication is not configured')
        return

    http_status, error_message = send_knowledge_event(
        release_endpoint(),
        build_collection_registry_changed_payload(slug),
        settings.portal_knowledge_webhook_secret,
        frozenset(settings.webhook_private_host_allowlist),
    )
    if error_message is None:
        return

    next_attempt = attempt + 1
    final = 400 <= http_status < 500 or next_attempt >= max(1, settings.publication_max_attempts)
    if final:
        logger.error(
            'collection registry notification for %s failed after %s attempt(s): %s',
            slug,
            next_attempt,
            error_message,
        )
        return
    try:
        self.app.send_task(
            COLLECTION_NOTIFICATION_TASK_NAME,
            args=[slug, next_attempt],
            countdown=_backoff(next_attempt),
        )
    except Exception:
        logger.exception('failed to schedule collection registry notification retry for %s', slug)


def _lock_ttl() -> int:
    return max(60, settings.publication_tick_seconds * 3)


def _acquire_or_renew(token: str | None) -> str | None:
    client = Redis.from_url(settings.redis_url, decode_responses=True)
    if token is None or client.get(_LOCK_KEY) != token:
        # SH-01: no carried token, or the carried one is no longer the
        # current holder (TTL expiry, Redis restart/eviction) -- try a
        # fresh NX acquisition instead of ending the chain here. None means
        # another replica already holds it live, so this execution stands
        # down and exactly one chain survives.
        candidate = str(uuid.uuid4())
        return candidate if client.set(_LOCK_KEY, candidate, nx=True, ex=_lock_ttl()) else None
    client.expire(_LOCK_KEY, _lock_ttl())
    return token


_REENQUEUE_MAX_ATTEMPTS = 3
_REENQUEUE_RETRY_SECONDS = (1, 2)


def _reenqueue_tick(self, token: str | None) -> None:
    """SH-01: this self-re-enqueue is what keeps the publication tick chain
    alive -- a transient broker error here must not silently end it. Retry
    a bounded number of times with a short backoff before giving up; log
    at ERROR on final failure so operators can see the chain died."""
    for attempt in range(1, _REENQUEUE_MAX_ATTEMPTS + 1):
        try:
            self.app.send_task(TICK_TASK_NAME, args=[token], countdown=settings.publication_tick_seconds)
            return
        except Exception:
            if attempt >= _REENQUEUE_MAX_ATTEMPTS:
                logger.error(
                    'SH-01: publication tick chain ended -- failed to re-enqueue next tick after %s attempt(s)',
                    attempt,
                    exc_info=True,
                )
                return
            time.sleep(_REENQUEUE_RETRY_SECONDS[min(attempt - 1, len(_REENQUEUE_RETRY_SECONDS) - 1)])


@celery_app.task(name='deliver_knowledge_withdrawal', acks_late=True, reject_on_worker_lost=True)
def deliver_knowledge_withdrawal(job_id: str) -> None:
    with SessionLocal() as db:
        entry = db.scalar(select(KnowledgeWithdrawal).where(KnowledgeWithdrawal.job_id == job_id).with_for_update())
        if entry is None or entry.status != 'pending':
            return
        if not publication_configured():
            entry.error_message = 'Knowledge publication is not configured'
            entry.next_attempt_at = _now() + timedelta(seconds=60)
            db.commit()
            return
        try:
            http_status, error = send_knowledge_event(
                release_endpoint(), {'event': 'document.withdrawn', 'job_id': job_id},
                settings.portal_knowledge_webhook_secret, frozenset(settings.webhook_private_host_allowlist),
            )
        except Exception:
            http_status, error = 0, 'Knowledge withdrawal delivery failed'
        entry.attempts += 1
        if error is None and http_status == 200:
            entry.status = 'sent'
            entry.error_message = None
            entry.next_attempt_at = None
        else:
            entry.error_message = str(error or f'Unexpected Knowledge response: {http_status}')[:_MAX_ERROR_CHARS]
            entry.next_attempt_at = _now() + timedelta(seconds=_backoff(entry.attempts))
        db.commit()


def reconcile_due_releases() -> int:
    db = SessionLocal()
    try:
        now = _now()
        ids = list(db.scalars(
            select(DocumentRelease.id)
            .where(DocumentRelease.status == 'pending')
            .where(or_(DocumentRelease.next_attempt_at.is_(None), DocumentRelease.next_attempt_at <= now))
            .where(or_(DocumentRelease.lease_until.is_(None), DocumentRelease.lease_until <= now))
            .order_by(DocumentRelease.created_at)
            .limit(100)
        ).all())
    finally:
        db.close()
    for release_id in ids:
        try:
            celery_app.send_task(DELIVERY_TASK_NAME, args=[release_id])
        except Exception:
            logger.exception('failed to enqueue pending release %s', release_id)
    with SessionLocal() as db:
        withdrawals = db.scalars(select(KnowledgeWithdrawal.job_id).where(
            KnowledgeWithdrawal.status == 'pending',
            or_(KnowledgeWithdrawal.next_attempt_at.is_(None), KnowledgeWithdrawal.next_attempt_at <= _now()),
        ).limit(100)).all()
    for job_id in withdrawals:
        try:
            celery_app.send_task('deliver_knowledge_withdrawal', args=[job_id])
        except Exception:
            logger.exception('failed to enqueue Knowledge withdrawal %s', job_id)
    return len(ids)


def _tick_lateness(request, now: datetime) -> float | None:
    """P3-01: seconds a tick started after it was due -- its eta for the
    chain's countdown ticks, its publish stamp for a kickstarted one. None
    if neither is known; never negative (clock skew between hosts)."""
    due = parse_utc(getattr(request, 'eta', None)) or enqueued_at(request)
    if due is None:
        return None
    return max(0.0, (now - due).total_seconds())


@celery_app.task(name=TICK_TASK_NAME, bind=True, acks_late=True, reject_on_worker_lost=True)
def publication_tick(self, lock_token: str | None = None) -> None:
    lateness = _tick_lateness(self.request, _now())
    try:
        token = _acquire_or_renew(lock_token)
    except Exception:
        logger.exception('publication tick lock failed; retrying next tick')
        _reenqueue_tick(self, lock_token)
        return
    if token is None:
        return
    if lateness is not None and lateness > settings.publication_tick_seconds:
        # Only the chain's leader reports: a duplicate kickstart stands down
        # above. Usual causes: the default queue is backed up or no I/O
        # worker is free; or the tick was redelivered after its worker was
        # lost (up to the broker's visibility timeout). Reapers, reconcilers
        # and deliveries run late by as much.
        logger.warning(
            'publication tick started %.0f s late (tick interval %s s): default queue backed up, '
            'no free I/O worker, or a redelivered tick',
            lateness,
            settings.publication_tick_seconds,
        )
    try:
        reconcile_due_releases()
        _housekeeping()
    finally:
        _reenqueue_tick(self, token)


def _housekeeping() -> None:
    """Piggybacks on this tick's single-leader chain: requeue jobs whose
    worker died (about job_stale_seconds after their last heartbeat plus up
    to one tick, rather than at the next worker restart), re-send stale
    import runs, re-send webhook deliveries whose message was lost, advance admin re-ingest runs and delete stored objects
    nothing references any more. A failure here must never end the tick
    chain."""
    # Imported lazily: app.workers.tasks imports this module at load time.
    from app.workers.tasks import reap_stale_import_runs, reap_stale_running_jobs, requeue_lost_pending_jobs

    try:
        reap_stale_running_jobs()
    except Exception:
        logger.exception('stale job reaper failed; retrying next tick')
    try:
        requeue_lost_pending_jobs()
    except Exception:
        logger.exception('PENDING sweep failed; retrying next tick')
    try:
        reap_stale_import_runs()
    except Exception:
        logger.exception('stale import-run reaper failed; retrying next tick')
    try:
        # Imported lazily like the reapers: webhook_tasks loads with the
        # worker entrypoint, after this module.
        from app.workers import webhook_tasks

        webhook_tasks.reconcile_pending_webhooks()
    except Exception:
        logger.exception('webhook reconciler failed; retrying next tick')
    try:
        with SessionLocal() as db:
            object_store.collect_garbage(db)
    except Exception:
        logger.exception('stored object garbage collection failed; retrying next tick')
    try:
        # Safety net of the admin re-ingest: a run whose nudges were lost
        # still advances every tick.
        from app.services.reingest import nudge_active_runs

        nudge_active_runs()
    except Exception:
        logger.exception('re-ingest step failed; retrying next tick')
