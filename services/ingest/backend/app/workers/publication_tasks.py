"""Durable portal publication delivery and its non-blocking reconciler."""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

from redis import Redis
from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.orm import aliased

from app.core.config import settings
from app.database.session import SessionLocal
from app.models.models import (
    DocumentRelease,
    ImportRun,
    ImportRunStatus,
    Job,
    JobStatus,
    KnowledgeMetadataUpdate,
    KnowledgeWithdrawal,
    User,
)
from app.services.publications import (
    PublicationValidationError,
    build_collection_registry_changed_payload,
    canonical_snapshot,
    publication_configured,
    release_endpoint,
)
from app.services import document_freshness, object_store
from app.services.webhooks import RELEASE_REFUSALS, send_knowledge_event
from app.workers import tick_lock
from app.workers.celery_app import celery_app, enqueued_at, parse_utc

logger = logging.getLogger(__name__)

DELIVERY_TASK_NAME = 'deliver_release'
COLLECTION_NOTIFICATION_TASK_NAME = 'notify_collection_registry_changed'
METADATA_TASK_NAME = 'deliver_document_metadata'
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


def auto_release_import_jobs(
    db, run_id: str, job_ids: list[str] | None = None, errors: set[str] | None = None,
) -> int:
    """Release the finished documents of an import run whose configuration
    asks for it (options.auto_release), as if the run's owner had approved
    each one in the portal. Every portal check still applies: a document the
    owner may not release, one with quality grade C (needs an explicit
    confirmation) or one the quality gate blocks stays in review. Returns
    the number of documents released; never raises. `errors` (optional)
    collects the jobs that failed with an unexpected error (a database
    blip, an object-store timeout), as opposed to a portal refusal: the
    sweep tries those again.
    """
    # Lazy: the API modules import the workers.
    from app.api.portal import _DECIDED_REVIEW_STATES, _collection_for_job, _review_decision, release_portal_document
    from app.schemas.portal import PortalReleaseRequest
    from fastapi import HTTPException

    run = db.get(ImportRun, run_id)
    options = run.options if run is not None and isinstance(run.options, dict) else {}
    if run is None or run.status != ImportRunStatus.FINISHED or not options.get('auto_release') or not run.owner_id:
        return 0
    if not publication_configured():
        return 0
    owner = db.get(User, run.owner_id)
    if owner is None or not owner.is_active:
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
            if job is not None and _review_decision(job) in _DECIDED_REVIEW_STATES:
                # A reviewer skipped or parked this document before the
                # (catch-up) release reached it: it stays in review until
                # someone releases it by hand. A later upstream version does
                # not inherit the decision (only forced re-imports carry it,
                # import_tasks._carried_review, and those are skipped above).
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
            if errors is not None:
                errors.add(job_id)
    return released


_AUTO_RELEASE_SWEEP_KEY = 'worker:portal-publication:auto-release-sweep'
# Candidates a sweep tried and the release still refused (owner lost control,
# no collection, invalid frontmatter, ...): never tried again inside the
# window, so they cannot hold the head of the queue.
_AUTO_RELEASE_REFUSED_KEY = 'worker:portal-publication:auto-release-refused'
# Candidates whose release failed with an unexpected error, per job: tried
# again by the next sweeps, and refused like the above after this many.
_AUTO_RELEASE_ERRORS_KEY = 'worker:portal-publication:auto-release-errors'
_AUTO_RELEASE_MAX_ERRORS = 3
_AUTO_RELEASE_SWEEP_SECONDS = 300
_AUTO_RELEASE_SWEEP_LIMIT = 20
# Measured from when the inline release should have run: the end of the
# import run, or the end of process_job for a document finished after its
# run (execution.finished_at). Younger ones may still be in that inline
# call; older ones were released, held back by a portal check, or are left
# over from before this sweep existed -- never swept.
_AUTO_RELEASE_MIN_AGE = timedelta(minutes=5)
_AUTO_RELEASE_MAX_AGE = timedelta(hours=1)


def _auto_release_candidates(db, now: datetime, skip: frozenset[str] = frozenset()) -> list[tuple[str, str]]:
    """(run id, job id) of documents of FINISHED auto_release runs whose
    inline release is overdue, oldest first, at most
    _AUTO_RELEASE_SWEEP_LIMIT + 1. What auto_release_import_jobs or the
    portal would hold back anyway (forced re-import, reviewer skipped or
    parked, quality grade C or a blocking gate, a newer version, a
    withdrawal) is filtered out here, so it never takes a slot; so are the
    job ids in `skip` (refused by an earlier sweep). A document adopted from
    a profile comparison carries the variant's finished_at but never had an
    inline release: it is not overdue and stays in review.
    Portable between PostgreSQL and SQLite: JSON is read as text (a JSON
    true is 'true' on PostgreSQL and '1' on SQLite), timestamps in
    execution are ISO 8601 UTC and compare as text."""
    # Lazy: the API modules import the workers.
    from app.api.portal import _DECIDED_REVIEW_STATES
    from app.services.document_freshness import newer_version_exists, withdrawn_exists

    young = now - _AUTO_RELEASE_MIN_AGE
    old = now - _AUTO_RELEASE_MAX_AGE
    previous = aliased(Job)
    job_finished = Job.processing_info['execution']['finished_at'].as_string()
    decision = Job.processing_info['portal_review']['decision'].as_string()
    grade = Job.processing_info['execution']['quality_gate']['grade'].as_string()
    recommendation = Job.processing_info['execution']['quality_gate']['recommendation'].as_string()
    forced = Job.processing_info['settings']['import']['forced_reimport'].as_string()
    adopted = Job.processing_info['execution']['adopted_from_comparison'].as_string()
    auto_release = ImportRun.options['auto_release'].as_string()
    job_filter = (
        Job.import_run_id == ImportRun.id,
        Job.status == JobStatus.FINISHED,
        or_(job_finished.is_(None), job_finished <= young.isoformat()),
        # Column pre-filter: updated_at is never older than the finish write.
        or_(ImportRun.finished_at > old, Job.updated_at > old),
        or_(ImportRun.finished_at > old, job_finished > old.isoformat()),
        ~exists().where(DocumentRelease.job_id == Job.id),
        ~withdrawn_exists(),
        ~newer_version_exists(),
        # A portal edit or an admin re-ingest version stays in its
        # predecessor's run; a person or the re-ingest releases it.
        ~exists().where(previous.id == Job.previous_job_id, previous.import_run_id == Job.import_run_id),
        or_(forced.is_(None), forced.not_in(('true', '1'))),
        or_(decision.is_(None), func.lower(decision).not_in(_DECIDED_REVIEW_STATES)),
        or_(grade.is_(None), func.lower(grade) != 'c'),
        or_(recommendation.is_(None), func.lower(recommendation) != 'block'),
        adopted.is_(None),
    )
    if skip:
        job_filter = (*job_filter, Job.id.not_in(sorted(skip)))
    run_filter = (
        ImportRun.status == ImportRunStatus.FINISHED,
        auto_release.in_(('true', '1')),
        ImportRun.finished_at.is_not(None),
        ImportRun.finished_at <= young,
    )
    # Runs first: only auto_release runs with an overdue document (the
    # Python check repeats the flag as a guard).
    runs = db.execute(
        select(ImportRun.id, ImportRun.options).where(*run_filter, exists().where(*job_filter))
    ).all()
    run_ids = [run_id for run_id, options in runs if isinstance(options, dict) and options.get('auto_release')]
    if not run_ids:
        return []
    return [tuple(row) for row in db.execute(
        select(Job.import_run_id, Job.id)
        .join(ImportRun, ImportRun.id == Job.import_run_id)
        .where(ImportRun.id.in_(run_ids), *run_filter, *job_filter)
        .order_by(Job.created_at, Job.id)
        .limit(_AUTO_RELEASE_SWEEP_LIMIT + 1)
    ).all()]


def sweep_auto_release() -> int:
    """Safety net for auto_release_import_jobs. Its inline calls run
    once, after the commit that finished an import run or a document that
    finished after its run; a worker lost in between left the documents
    waiting for a review nobody planned.

    At most once per _AUTO_RELEASE_SWEEP_SECONDS across all replicas (Redis
    SET NX), releases up to _AUTO_RELEASE_SWEEP_LIMIT documents whose inline
    release is 5 to 60 minutes overdue (_auto_release_candidates). Every
    check of auto_release_import_jobs and of a manual release still
    applies. Returns the number of documents released."""
    if not publication_configured():
        return 0
    client = Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2)
    if not client.set(_AUTO_RELEASE_SWEEP_KEY, '1', nx=True, ex=_AUTO_RELEASE_SWEEP_SECONDS):
        return 0
    released: list[str] = []
    refused: list[str] = []
    failed: list[str] = []
    skip = frozenset(client.smembers(_AUTO_RELEASE_REFUSED_KEY) or ())
    with SessionLocal() as db:
        rows = _auto_release_candidates(db, _now(), skip)
        if len(rows) > _AUTO_RELEASE_SWEEP_LIMIT:
            rows = rows[:_AUTO_RELEASE_SWEEP_LIMIT]
            logger.warning(
                'auto-release sweep: more than %s documents of auto-release runs are overdue; '
                'the rest follow in the next sweeps', _AUTO_RELEASE_SWEEP_LIMIT,
            )
        by_run: dict[str, list[str]] = {}
        for run_id, job_id in rows:
            by_run.setdefault(run_id, []).append(job_id)
        for run_id, job_ids in by_run.items():
            errors: set[str] = set()
            auto_release_import_jobs(db, run_id, job_ids, errors)
            done = set(db.scalars(select(DocumentRelease.job_id).where(DocumentRelease.job_id.in_(job_ids))).all())
            for job_id in job_ids:
                if job_id in done:
                    released.append(job_id)
                    logger.warning('auto-release sweep released job %s of import run %s (inline release was missed)', job_id, run_id)
                elif job_id in errors:
                    failed.append(job_id)
                else:
                    refused.append(job_id)
    window = int((_AUTO_RELEASE_MAX_AGE + timedelta(seconds=_AUTO_RELEASE_SWEEP_SECONDS)).total_seconds())
    for job_id in failed:
        # A transient error is no refusal: the next sweeps try again, a few
        # times, before the document is refused like any other.
        if client.hincrby(_AUTO_RELEASE_ERRORS_KEY, job_id, 1) >= _AUTO_RELEASE_MAX_ERRORS:
            refused.append(job_id)
    if failed:
        client.expire(_AUTO_RELEASE_ERRORS_KEY, window)
    if refused:
        client.sadd(_AUTO_RELEASE_REFUSED_KEY, *refused)
        client.expire(_AUTO_RELEASE_REFUSED_KEY, window)
    return len(released)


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


def _release_as_new_version(db, release: DocumentRelease, token: str, job: Job) -> None:
    from app.api.portal import _collection_for_job, _new_edit_version, release_portal_document
    from app.schemas.portal import PortalReleaseRequest
    from fastapi import HTTPException

    release_id = release.id
    try:
        owner = db.get(User, release.owner_id) if release.owner_id else None
        collection = _collection_for_job(db, job)
        if owner is None or not owner.is_active or collection is None:
            raise PublicationValidationError('Nobody can release this document as a new version; edit it in the portal')
        if document_freshness.has_newer_version(db, job):
            raise PublicationValidationError('A newer version of this document exists; only the current version can be released')
        version = _new_edit_version(db, job)
        version.result_markdown = job.result_markdown
        db.flush()
        digest = canonical_snapshot(db, version, collection)[1]
        quality_override = bool(release.payload.get('quality_override'))
        release.status, release.error_message, release.next_attempt_at = 'sent', None, None
        release.lease_token, release.lease_until = None, None
        release_portal_document(
            version.id, PortalReleaseRequest(markdown_sha256=digest, accept_quality_warning=quality_override), db, owner,
        )
    except (HTTPException, PublicationValidationError) as exc:
        db.rollback()
        _finish(db, release_id, token, {
            'status': 'failed', 'error_message': str(getattr(exc, 'detail', exc))[:_MAX_ERROR_CHARS],
            'next_attempt_at': None,
        })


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
        if release.error_message in RELEASE_REFUSALS:
            _release_as_new_version(db, release, token, job)
            return
        payload = dict(release.payload)
        # The lineage identity comes from the job, the single owner of it --
        # also for payloads frozen before contract v2.
        payload['lineage_id'] = job.lineage_id
        # Live as well: they may change after the release.
        payload.update(document_freshness.metadata_payload(job))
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

        final = (
            error_message in RELEASE_REFUSALS or 400 <= http_status < 500
            or attempt >= max(1, settings.publication_max_attempts)
        )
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
    return tick_lock.lock_ttl(settings.publication_tick_seconds)


def _acquire_or_renew(token: str | None, prev_token: str | None = None) -> str | None:
    client = Redis.from_url(settings.redis_url, decode_responses=True)
    # Renews the lock, or completes the predecessor's hand-over if it never
    # happened (tick_lock.renew_or_take_over).
    if token is None or not tick_lock.renew_or_take_over(client, _LOCK_KEY, token, prev_token, _lock_ttl()):
        # SH-01: no carried token, or the carried one is no longer the
        # current holder (TTL expiry, Redis restart/eviction) -- try a
        # fresh NX acquisition instead of ending the chain here. None means
        # another replica already holds it live, so this execution stands
        # down and exactly one chain survives.
        candidate = str(uuid.uuid4())
        return candidate if client.set(_LOCK_KEY, candidate, nx=True, ex=_lock_ttl()) else None
    return token


def _hand_over(token: str, next_token: str) -> bool:
    """Moves the chain's lock to the token of the next tick (tick_lock)."""
    client = Redis.from_url(settings.redis_url, decode_responses=True)
    return tick_lock.hand_over(client, _LOCK_KEY, token, next_token, _lock_ttl())


_REENQUEUE_MAX_ATTEMPTS = 3
_REENQUEUE_RETRY_SECONDS = (1, 2)


def _reenqueue_tick(self, token: str | None, prev_token: str | None = None, due_at: str | None = None, countdown: int | None = None) -> bool:
    """SH-01: this self-re-enqueue is what keeps the publication tick chain
    alive -- a transient broker error here must not silently end it. Retry
    a bounded number of times with a short backoff before giving up; log
    at ERROR on final failure so operators can see the chain died."""
    for attempt in range(1, _REENQUEUE_MAX_ATTEMPTS + 1):
        try:
            self.app.send_task(
                TICK_TASK_NAME, args=[token], headers=tick_lock.headers(prev_token, due_at),
                countdown=countdown if countdown is not None else tick_lock.cadence(settings.publication_tick_seconds),
            )
            return True
        except Exception:
            if attempt >= _REENQUEUE_MAX_ATTEMPTS:
                logger.error(
                    'SH-01: publication tick chain ended -- failed to re-enqueue next tick after %s attempt(s)',
                    attempt,
                    exc_info=True,
                )
                return False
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


@celery_app.task(name=METADATA_TASK_NAME, acks_late=True, reject_on_worker_lost=True)
def deliver_document_metadata(job_id: str) -> None:
    """Send a document's current classification and review dates to Knowledge
    and drop its outbox row. Only HTTP 200 counts: an older Knowledge answers
    204 to the unknown event, one that does not have the document yet 404 --
    both are tried again until it does, without a last attempt."""
    with SessionLocal() as db:
        token, now = str(uuid.uuid4()), _now()
        row = KnowledgeMetadataUpdate
        claimed = db.execute(
            update(row)
            .where(
                row.job_id == job_id,
                or_(row.next_attempt_at.is_(None), row.next_attempt_at <= now),
                or_(row.lease_until.is_(None), row.lease_until <= now),
            )
            .values(lease_token=token, lease_until=now + timedelta(seconds=max(1, settings.publication_lease_seconds)))
        ).rowcount
        db.commit()
        if not claimed:
            return
        held = (row.job_id == job_id, row.lease_token == token)
        # Before the job: a change after this read moves requested_at.
        seen = db.execute(select(row.requested_at, row.attempts).where(*held)).one_or_none()
        if seen is None:
            return
        job = db.get(Job, job_id)
        if job is None or db.get(KnowledgeWithdrawal, job_id) is not None:
            db.execute(delete(row).where(*held))
            db.commit()
            return
        payload = {'event': 'document.metadata', 'job_id': job_id, **document_freshness.metadata_payload(job)}
        db.commit()  # no open transaction during the request
        if not publication_configured():
            http_status, error = 0, 'Knowledge publication is not configured'
        else:
            try:
                http_status, error = send_knowledge_event(
                    release_endpoint(), payload,
                    settings.portal_knowledge_webhook_secret, frozenset(settings.webhook_private_host_allowlist),
                )
            except Exception:
                logger.exception('document metadata delivery failed for job %s', job_id)
                http_status, error = 0, 'Document metadata delivery failed'
        delivered = error is None and http_status == 200
        if http_status == 404:
            # Never delivered: a superseded version no longer will be, and the
            # retry of a failed release carries the current values itself.
            failed = db.scalar(select(DocumentRelease.status).where(DocumentRelease.job_id == job_id)) in (None, 'failed')
            delivered = failed or document_freshness.has_newer_release(db, job)
        if not (delivered and db.execute(delete(row).where(*held, row.requested_at == seen.requested_at)).rowcount):
            # Not delivered, or changed meanwhile: then due at once.
            values = {} if delivered else {
                'attempts': seen.attempts + 1,
                'error_message': str(error or f'Unexpected Knowledge response: {http_status}')[:_MAX_ERROR_CHARS],
                'next_attempt_at': _now() + timedelta(seconds=_backoff(seen.attempts + 1)),
            }
            db.execute(update(row).where(*held).values(lease_token=None, lease_until=None, **values))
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
    with SessionLocal() as db:
        row = KnowledgeMetadataUpdate
        metadata_updates = db.scalars(
            select(row.job_id)
            .where(
                or_(row.next_attempt_at.is_(None), row.next_attempt_at <= _now()),
                or_(row.lease_until.is_(None), row.lease_until <= _now()),
            )
            # A change made now goes before a backlog, e.g. the one of 0082.
            .order_by(row.attempts, row.requested_at.desc())
            .limit(100)
        ).all()
    for job_id in metadata_updates:
        try:
            celery_app.send_task(METADATA_TASK_NAME, args=[job_id])
        except Exception:
            logger.exception('failed to enqueue document metadata of %s', job_id)
    return len(ids)


def _tick_lateness(request, now: datetime) -> float | None:
    """Seconds a tick started after it was due -- its eta for the
    chain's countdown ticks, its publish stamp for a kickstarted one. None
    if neither is known; never negative (clock skew between hosts)."""
    due = parse_utc(getattr(request, 'eta', None)) or enqueued_at(request)
    if due is None:
        return None
    return max(0.0, (now - due).total_seconds())


@celery_app.task(name=TICK_TASK_NAME, bind=True, acks_late=True, reject_on_worker_lost=True)
def publication_tick(self, lock_token: str | None = None, prev_token: str | None = None, due_at: str | None = None) -> None:
    lateness = _tick_lateness(self.request, _now())
    prev_token, due_at = tick_lock.from_request(self.request, prev_token, due_at)
    try:
        token = _acquire_or_renew(lock_token, prev_token)
    except Exception:
        logger.exception('publication tick lock failed; retrying next tick')
        _reenqueue_tick(self, lock_token, prev_token, due_at)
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
    run, next_due, countdown = tick_lock.schedule(settings.publication_tick_seconds, due_at)
    try:
        if run:
            reconcile_due_releases()
            _housekeeping()
    finally:
        tick_lock.continue_chain(
            TICK_TASK_NAME, token, lambda next_token: _reenqueue_tick(self, next_token, token, next_due, countdown), _hand_over,
        )


def _housekeeping() -> None:
    """Piggybacks on this tick's single-leader chain, in this order:
    requeue jobs whose worker died (about job_stale_seconds after their
    last heartbeat plus up to one tick, rather than at the next worker
    restart), re-send dispatched PENDING jobs whose message was lost,
    re-send stale import runs, re-send webhook deliveries whose
    message was lost, release documents of auto_release runs whose inline
    release was missed, delete stored objects nothing references
    any more and advance admin re-ingest runs. A failure here must never end the tick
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
        sweep_auto_release()
    except Exception:
        logger.exception('auto-release sweep failed; retrying next tick')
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
