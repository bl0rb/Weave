"""Outbound webhook delivery Celery task: sends one WebhookDelivery row's
event payload to its connection's URL, with retry/backoff for
transport-level and 5xx failures.

Webhooks are per-task opt-in, not a fan-out: stage_job_event/
stage_run_event below fire only when the job/import run was itself
explicitly configured with a webhook_connection_id (job.processing_info
['settings'] / run.options -- see app/api/routes.py's POST /upload, POST
/collections/{id}/start, and app/api/import_routes.py's create_import_run
for where that id is set and validated). A connection subscribed to the
event but never selected on the task gets nothing; the connection's own
`events` list still filters which of finished/failed actually send once a
connection *is* configured.

Registered from app/workers/tasks.py (the `celery -A app.workers.tasks`
entrypoint) via an explicit import;
app/api/webhook_routes.py and the completion hooks in app/workers/tasks.py /
app/workers/import_tasks.py enqueue by name only (`deliver_webhook`).
The completion hooks stage the delivery row in the transaction that writes
the terminal status and enqueue only after that commit (outbox, see the
dispatch section below); a pending row whose message never arrived is
re-sent by reconcile_pending_webhooks.

WebhookDelivery.status has no 'running' state (just 'pending' | 'sent' |
'failed' -- see app/models/models.py's docstring). Instead a run claims the
row with a lease (lease_token/lease_until, webhook_delivery_lease_seconds),
the same way publication_tasks.deliver_release does: a duplicate message is
a no-op while the lease lives, a run only writes its result while it still
holds the row, and a worker killed mid-send gives the row back when the
lease runs out. A delivery stays 'pending' across retries (each retry
re-sends the same row, bumping `attempts`, with next_attempt_at set to when
the retry is due) until it lands on a terminal 'sent' or 'failed'.
reconcile_pending_webhooks, run by the publication tick's housekeeping,
re-sends a pending row whose message was lost (a failed enqueue, a broker
that dropped it, a killed worker) once its due time plus
webhook_reconcile_grace_seconds has passed, and fails rows pending longer
than webhook_pending_max_age_seconds as 'expired: queue message lost'.
Delivery is at least once: a send whose result could not be recorded is
sent again, so a receiver may see an event twice.
Retries are self-re-enqueues with
a countdown -- the same `self.app.send_task(..., countdown=...)` pattern
app/workers/refresh_tasks.py uses for its tick chain -- rather than Celery's
built-in `self.retry`, since a countdown-based re-send is all a delivery
needs and this keeps the task's own return path linear (no exception-driven
control flow).
"""

import functools
import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database.session import SessionLocal
from app.models.models import BenchmarkRun, Collection, CollectionRole, Job, User, WebhookConnection, WebhookDelivery
from app.services import security
from app.services.collection_access import collection_role, role_at_least
from app.services.webhooks import (
    build_document_processed_payload,
    build_job_payload,
    build_review_due_payload,
    build_run_payload,
    send_webhook_request,
)
from app.workers import schema_guard
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

DELIVER_TASK_NAME = 'deliver_webhook'

_ERROR_MESSAGE_MAX_CHARS = 2000
# Total attempts a delivery gets before it is left 'failed' for good
# (attempt 1 is the first send, not a "retry") -- "max ~5 Versuche" per the
# feature contract.
_MAX_ATTEMPTS = 5
# Backoff before each retry, indexed by the attempt number that just failed
# (attempt 1 failed -> wait _BACKOFF_SECONDS[0] before attempt 2, etc.).
# Capped/repeats its last entry if _MAX_ATTEMPTS ever grows past this list.
_BACKOFF_SECONDS = (30, 60, 120, 240)


def _truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 3] + '...'


def _backoff_seconds(attempt: int) -> int:
    index = min(attempt - 1, len(_BACKOFF_SECONDS) - 1)
    return _BACKOFF_SECONDS[max(index, 0)]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _claim(db, delivery_id: str) -> tuple[WebhookDelivery | None, str | None]:
    """Take the row for this run: still pending and no live lease of
    another run. No next_attempt_at gate: a message that arrives is worth
    processing (a countdown firing a little early, the reconciler's re-send),
    and duplicates are bounded by the lease and by _MAX_ATTEMPTS. Returns
    (None, None) for a terminal row or one another run holds."""
    token = str(uuid.uuid4())
    now = _now()
    result = db.execute(
        update(WebhookDelivery)
        .where(
            WebhookDelivery.id == delivery_id,
            WebhookDelivery.status == 'pending',
            or_(WebhookDelivery.lease_until.is_(None), WebhookDelivery.lease_until <= now),
        )
        .values(
            lease_token=token,
            lease_until=now + timedelta(seconds=max(1, settings.webhook_delivery_lease_seconds)),
            updated_at=now,
        )
    )
    db.commit()
    if not result.rowcount:
        return None, None
    return db.get(WebhookDelivery, delivery_id), token


def _finish(db, delivery_id: str, token: str, *, status: str, http_status: int | None, error_message: str | None,
            next_attempt_at: datetime | None = None, **values) -> None:
    """Write this run's result and give the lease back, only while this run
    still holds the row: a run whose lease ran out (stuck in a slow send)
    must not overwrite what the run that reclaimed the row writes."""
    db.execute(
        update(WebhookDelivery)
        .where(WebhookDelivery.id == delivery_id, WebhookDelivery.lease_token == token)
        .values(
            status=status,
            http_status=http_status,
            error_message=_truncate(error_message, _ERROR_MESSAGE_MAX_CHARS) if error_message else None,
            next_attempt_at=next_attempt_at,
            lease_token=None,
            lease_until=None,
            updated_at=_now(),
            **values,
        )
    )
    db.commit()


def _recipient_allowed(db, owner_id: str | None, job: Job | None) -> bool:
    """ADR 0008: deactivation and a lost grant take effect immediately. A
    delivery goes out only while its owner is active and -- for a job in a
    knowledge space -- still at least a member there; checked when the
    delivery is created and again when it is sent, since a restart by
    another member or a retry can come long after the setup."""
    owner = db.get(User, owner_id) if owner_id else None
    if owner is None or not owner.is_active:
        return False
    if job is not None and job.benchmark_run_id is not None:
        run = db.get(BenchmarkRun, job.benchmark_run_id)
        source = db.get(Job, run.source_job_id) if run is not None and run.source_job_id is not None else None
        return source is not None and source.benchmark_run_id is None and _recipient_allowed(db, owner_id, source)
    info = job.processing_info if job is not None and isinstance(job.processing_info, dict) else {}
    settings_info = info.get('settings') if isinstance(info.get('settings'), dict) else {}
    collection_id = settings_info.get('collection_id')
    collection = db.get(Collection, collection_id) if isinstance(collection_id, str) and collection_id else None
    if collection is not None and collection.chat_only:
        # "Nur im Chat": a webhook always goes to an outside system.
        return False
    return collection is None or role_at_least(collection_role(db, collection, owner), CollectionRole.MEMBER)


@celery_app.task(name=DELIVER_TASK_NAME, bind=True, acks_late=True, reject_on_worker_lost=True)
def deliver_webhook(self, delivery_id: str) -> None:
    db = SessionLocal()
    token: str | None = None
    try:
        delivery, token = _claim(db, delivery_id)
        if delivery is None or token is None:
            # Gone, already terminal, or held by another run (a duplicate or
            # redelivered message) -- nothing to do here.
            return

        connection = db.get(WebhookConnection, delivery.connection_id) if delivery.connection_id else None
        if connection is None:
            _finish(
                db, delivery_id, token, status='failed', http_status=None,
                error_message='webhook connection was deleted; the delivery cannot continue',
            )
            return
        if not connection.enabled:
            _finish(
                db, delivery_id, token, status='failed', http_status=None,
                error_message='webhook connection is disabled',
            )
            return

        secret: str | None = None
        if connection.secret_encrypted:
            try:
                secret = security.decrypt_webhook_secret(connection.secret_encrypted)
            except ValueError as exc:
                _finish(db, delivery_id, token, status='failed', http_status=None, error_message=str(exc))
                return

        try:
            if delivery.job_id:
                job = db.get(Job, delivery.job_id)
                if job is None:
                    _finish(
                        db, delivery_id, token, status='failed', http_status=None,
                        error_message='job was deleted; the delivery cannot continue',
                    )
                    return
                if not _recipient_allowed(db, delivery.owner_id, job):
                    _finish(
                        db, delivery_id, token, status='failed', http_status=None,
                        error_message='the delivery owner no longer has access to this job',
                    )
                    return
                if delivery.event == 'document.processed':
                    payload = build_document_processed_payload(job)
                elif delivery.event == 'document.review_due':
                    payload = build_review_due_payload(db, job)
                else:
                    payload = build_job_payload(
                        db, job, delivery.event, include_markdown=delivery.event != 'job.failed'
                    )
            elif delivery.import_run_id:
                from app.models.models import ImportRun

                run = db.get(ImportRun, delivery.import_run_id)
                if run is None:
                    _finish(
                        db, delivery_id, token, status='failed', http_status=None,
                        error_message='import run was deleted; the delivery cannot continue',
                    )
                    return
                payload = build_run_payload(run)
            elif delivery.collection_id:
                # Rows from the retired generic collection.updated fan-out
                # are never sent after this deployment. Registry changes now
                # use the dedicated signed Knowledge channel.
                _finish(
                    db,
                    delivery_id,
                    token,
                    status='failed',
                    http_status=None,
                    error_message='generic collection registry exports are retired',
                )
                return
            else:
                _finish(
                    db, delivery_id, token, status='failed', http_status=None,
                    error_message='delivery has neither a job, an import run, nor a collection to build a payload from',
                )
                return
        except Exception as exc:  # pragma: no cover - defensive, payload building should not raise
            logger.exception('webhook delivery %s: failed to build payload: %s', delivery_id, exc)
            _finish(db, delivery_id, token, status='failed', http_status=None, error_message=str(exc))
            return

        allowed_hosts = frozenset(settings.webhook_private_host_allowlist)
        http_status, error_message = send_webhook_request(
            connection.url, payload, secret, allowed_hosts, delivery_id=delivery_id,
        )

        attempts = delivery.attempts + 1
        # Keep the name snapshot fresh in case the connection was just renamed.
        progress = {'attempts': attempts, 'connection_name': connection.name}

        if error_message is None:
            _finish(db, delivery_id, token, status='sent', http_status=http_status, error_message=None, **progress)
            return

        # http_status == 0 is send_webhook_request's sentinel for a
        # transport-level failure (never got a real response); 4xx is a
        # receiving-endpoint rejection that a retry cannot fix (bad URL,
        # auth, payload shape, ...) and is final immediately. Everything
        # else (0, or 5xx) is retried with backoff up to _MAX_ATTEMPTS.
        is_final_client_error = 400 <= http_status < 500
        if is_final_client_error or attempts >= _MAX_ATTEMPTS:
            _finish(
                db, delivery_id, token, status='failed', http_status=http_status or None,
                error_message=error_message, **progress,
            )
            return

        # Retryable failure with attempts remaining: stay 'pending', record
        # this attempt's detail so GET /webhooks/deliveries shows progress
        # and when the retry is due, and self-re-enqueue after a backoff --
        # same self.app.send_task(..., countdown=...) pattern as
        # refresh_tasks.confluence_refresh_tick's chain. A failed enqueue
        # leaves the row to the reconciler, which re-sends it once the due
        # time plus webhook_reconcile_grace_seconds has passed.
        backoff = _backoff_seconds(attempts)
        _finish(
            db, delivery_id, token, status='pending', http_status=http_status or None,
            error_message=error_message, next_attempt_at=_now() + timedelta(seconds=backoff), **progress,
        )
        try:
            self.app.send_task(DELIVER_TASK_NAME, args=[delivery_id], countdown=backoff)
        except Exception:
            logger.exception(
                'webhook delivery %s: could not schedule the retry; the reconciler re-sends it', delivery_id
            )
    except Exception as exc:  # pragma: no cover - defensive terminal transition
        logger.exception('webhook delivery %s failed: %s', delivery_id, exc)
        db.rollback()
        if token is not None:
            try:
                _finish(db, delivery_id, token, status='failed', http_status=None, error_message=str(exc))
            except Exception:
                # The database is gone too: the lease runs out and the
                # reconciler re-sends the row.
                db.rollback()
                logger.exception('webhook delivery %s: could not record the failure', delivery_id)
    finally:
        db.close()


# --- Reconciler: pending rows whose queue message was lost ----------------
#
# Called from the publication tick's housekeeping (app/workers/
# publication_tasks.py's _housekeeping), which runs on one leader at a time
# every publication_tick_seconds.

_RECONCILE_BATCH = 100
_EXPIRED_MESSAGE = 'expired: queue message lost'


def reconcile_pending_webhooks() -> dict[str, int]:
    """Re-send pending deliveries nobody is working on and whose due time --
    the scheduled retry, or the creation for a row never tried -- is older
    than webhook_reconcile_grace_seconds: their message was lost (a failed
    enqueue, a broker that dropped it, a worker killed mid-send whose lease
    ran out). Setting next_attempt_at to now reserves the re-send, so each
    row is re-sent at most once per grace window; updated_at stays, so a row
    that keeps being re-sent without any worker picking it up still shows in
    "pending AND updated_at older than 15 minutes". Rows pending longer than
    webhook_pending_max_age_seconds fail as 'expired: queue message lost'
    instead. Off with the WEBHOOKS_ENABLED kill switch. Returns the counts."""
    if not settings.webhooks_enabled:
        return {'resent': 0, 'expired': 0}
    now = _now()
    lease_free = or_(WebhookDelivery.lease_until.is_(None), WebhookDelivery.lease_until <= now)
    max_age_cutoff = now - timedelta(seconds=max(1, settings.webhook_pending_max_age_seconds))
    due_cutoff = now - timedelta(seconds=max(1, settings.webhook_reconcile_grace_seconds))
    due = or_(
        WebhookDelivery.next_attempt_at <= due_cutoff,
        and_(
            WebhookDelivery.next_attempt_at.is_(None),
            or_(
                # Never tried: due since its creation.
                and_(WebhookDelivery.attempts == 0, WebhookDelivery.created_at <= due_cutoff),
                # Mid-retry when 0077 was deployed (the old code kept no due
                # time): its countdown message may still come, so allow for
                # the longest backoff after the last attempt.
                and_(
                    WebhookDelivery.attempts > 0,
                    WebhookDelivery.updated_at <= due_cutoff - timedelta(seconds=_BACKOFF_SECONDS[-1]),
                ),
            ),
        ),
    )
    resendable = (
        WebhookDelivery.status == 'pending',
        lease_free,
        WebhookDelivery.created_at >= max_age_cutoff,
        due,
    )
    resent: list[str] = []
    with SessionLocal() as db:
        expired = db.execute(
            update(WebhookDelivery)
            .where(WebhookDelivery.status == 'pending', lease_free, WebhookDelivery.created_at < max_age_cutoff)
            .values(
                status='failed', error_message=_EXPIRED_MESSAGE, next_attempt_at=None,
                lease_token=None, lease_until=None, updated_at=now,
            )
            .execution_options(synchronize_session=False)
        ).rowcount or 0
        db.commit()
        candidates = db.scalars(
            select(WebhookDelivery.id)
            .where(*resendable)
            .order_by(WebhookDelivery.created_at, WebhookDelivery.id)
            .limit(_RECONCILE_BATCH)
        ).all()
        for delivery_id in candidates:
            reserved = db.execute(
                update(WebhookDelivery)
                .where(WebhookDelivery.id == delivery_id, *resendable)
                # Explicit updated_at: the column's onupdate would bump it.
                .values(next_attempt_at=now, updated_at=WebhookDelivery.updated_at)
                .execution_options(synchronize_session=False)
            ).rowcount
            db.commit()
            if reserved:
                resent.append(delivery_id)
    for delivery_id in resent:
        try:
            celery_app.send_task(DELIVER_TASK_NAME, args=[delivery_id])
        except Exception:
            # Reserved already: tried again after the next grace window.
            logger.exception('webhook reconciler: could not re-send delivery %s', delivery_id)
    if resent or expired:
        logger.warning(
            'webhook reconciler: re-sent %d pending deliveries whose message was lost, expired %d', len(resent), expired
        )
    return {'resent': len(resent), 'expired': expired}


# --- Dispatch: stage, commit with the terminal status, then enqueue --------
#
# Called from the completion hooks (app/workers/tasks.py's process_job and
# reaper, app/workers/import_tasks.py's _finalize_run,
# app/api/portal_benchmark.py's adopt, app/workers/freshness_tasks.py) on
# the session that writes the terminal status. Every call site wraps the
# staging in try/except+logger.exception per the feature contract: a
# webhook problem must never take down a job/run completion. Each stage_*
# function runs in a savepoint (_in_savepoint), so on PostgreSQL a SQL error
# inside the staging rolls back only the staging, not the caller's
# terminal status.
#
# Per-task opt-in, not a fan-out: a job/run only ever gets a delivery if it
# was itself configured with a webhook_connection_id (see the module
# docstring), so there is at most one WebhookDelivery created per event here
# -- never a loop over "every connection subscribed to this event".
#
# Outbox: the stage_* functions only add the delivery row to the
# caller's session -- no flush, no commit, no network call. The caller
# commits it in the same transaction that writes the job's or run's terminal
# status (or, for document.review_due, the task's "sent" mark) and only then
# calls enqueue_deliveries. A worker that dies between the two, or a broker
# that refuses the message, therefore leaves a pending row that
# reconcile_pending_webhooks re-sends -- never a finished job without its
# delivery. The dispatch_* wrappers do stage + commit + enqueue in one call
# for callers that have nothing else to commit.

def _configured_connection(db, owner_id: str, connection_id: str, event: str) -> WebhookConnection | None:
    """The one connection a job/run was explicitly configured with, iff it
    still exists, is still owned by `owner_id`, is enabled, and still lists
    `event` among the events it should receive -- ownership/enabled/events
    are re-checked here rather than trusted from configuration time, since a
    connection can be deleted, disabled, reassigned, or have its events
    edited after a job/run was set up with it. Returns None in every other
    case: a fully silent no-op when the id doesn't resolve to an owned
    connection at all (routes.py/import_routes.py already reject that at
    configuration time, so this is just defense in depth), but a one-line
    logger.info when a real, owned connection is found and skipped anyway
    (disabled, or not subscribed to this event) -- worth a line in the
    worker logs since that's a configuration mismatch someone can act on.
    Never logs the connection's url or secret."""
    connection = db.get(WebhookConnection, connection_id)
    if connection is None or connection.owner_id != owner_id:
        return None
    if not connection.enabled:
        logger.info(
            'webhook dispatch: configured connection %s is disabled; skipping event %s', connection_id, event,
        )
        return None
    # Filtered in Python, not SQL: `events` is a JSON list column (no
    # portable containment operator across sqlite/postgres), same reasoning
    # as WebhookConnection.status/event being plain strings rather than a
    # queryable enum.
    if event not in (connection.events or []):
        logger.info(
            'webhook dispatch: configured connection %s is not subscribed to event %s; skipping',
            connection_id, event,
        )
        return None
    return connection


def _pending_delivery_count(db, owner_id: str) -> int:
    return db.scalar(
        select(func.count()).select_from(WebhookDelivery).where(
            WebhookDelivery.owner_id == owner_id,
            WebhookDelivery.status == 'pending',
        )
    ) or 0


# error_message of a delivery the per-user pending cap kept from being sent.
CAP_REACHED_MESSAGE = 'pending-delivery cap reached'


def _staged_pending_count(db, owner_id: str) -> int:
    """Pending rows staged in this session and not flushed yet: the caller's
    COUNT cannot see them (the sessions run with autoflush=False), but they
    count toward the cap all the same."""
    return sum(
        1 for obj in db.new
        if isinstance(obj, WebhookDelivery) and obj.owner_id == owner_id and obj.status == 'pending'
    )


def _references_locked(db, connection_id: str, owner_id: str) -> bool:
    """Hold FOR KEY SHARE on the connection and owner rows the staged INSERT
    references, until the caller commits. The INSERT only runs at the
    caller's terminal commit: a connection or user deleted in between would
    otherwise fail that commit with a foreign-key violation and take the
    job's FINISHED (or the run's) down with it. With the lock a concurrent
    DELETE waits for the commit instead. False when either row is already
    gone, then nothing is staged. (SQLite has no row locks; the re-check
    still covers a delete committed after the connection was loaded.)"""
    connection_ok = db.scalar(
        select(WebhookConnection.id).where(WebhookConnection.id == connection_id)
        .with_for_update(read=True, key_share=True)
    )
    owner_ok = db.scalar(select(User.id).where(User.id == owner_id).with_for_update(read=True, key_share=True))
    return connection_ok is not None and owner_ok is not None


def _stage(
    db, connection: WebhookConnection, owner_id: str, event: str, *,
    job_id: str | None = None, import_run_id: str | None = None,
) -> WebhookDelivery | None:
    """Add one delivery row to `db` (no flush, no commit). Over the
    per-user pending cap the row is added as 'failed' with
    CAP_REACHED_MESSAGE instead of being dropped, so the skipped event is
    visible in the delivery list; enqueue_deliveries only ever sends a
    pending row. None when the connection or its owner was deleted
    meanwhile."""
    if not _references_locked(db, connection.id, owner_id):
        return None
    pending = _pending_delivery_count(db, owner_id) + _staged_pending_count(db, owner_id)
    over_cap = pending >= settings.webhook_max_pending_deliveries_per_user
    if over_cap:
        logger.warning(
            'webhook dispatch: pending-delivery cap reached for user %s (event %s); connection %s gets a failed row',
            owner_id, event, connection.id,
        )
    delivery = WebhookDelivery(
        connection_id=connection.id,
        connection_name=connection.name,
        owner_id=owner_id,
        event=event,
        job_id=job_id,
        import_run_id=import_run_id,
        status='failed' if over_cap else 'pending',
        error_message=CAP_REACHED_MESSAGE if over_cap else None,
    )
    db.add(delivery)
    return delivery


def enqueue_deliveries(deliveries: list[WebhookDelivery]) -> None:
    """Send the deliver_webhook message for every pending row of a staged
    batch. Call only after the rows are committed. Never raises: a refused
    message leaves the row pending, and reconcile_pending_webhooks re-sends
    it."""
    for delivery in deliveries:
        if delivery.status != 'pending':
            continue
        try:
            celery_app.send_task(DELIVER_TASK_NAME, args=[delivery.id])
        except Exception:
            logger.exception(
                'webhook dispatch: could not enqueue delivery %s; the reconciler re-sends it', delivery.id,
            )


def _commit_staged(db) -> None:
    """Commit for the dispatch_* wrappers, which run on their caller's
    session. A failed INSERT -- e.g. a worker that is already on the new
    schema while the backend has not migrated yet -- must not leave that
    session unusable for the caller's remaining steps, so roll back before
    the error goes up to the caller's try/except."""
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise


def schema_behind(db) -> bool:
    """True while the database is behind this worker's newest migration
    (app/workers/schema_guard.py). The delivery INSERT names every column of
    this release, so on an older schema it fails -- and with it the
    caller's terminal commit it rides in (a reaper pass, an import run's
    FINISHED). In that rollout window the event is skipped with a warning,
    as it was lost before the outbox; app/workers/freshness_tasks.py checks
    it first and leaves review reminders unmarked for the next tick instead.
    Checked on a short session of its
    own: schema_lag rolls back on an error, which must never hit the
    caller's pending work. Once the schema is current the check is cached
    and costs nothing."""
    with Session(bind=db.get_bind()) as probe:
        lag = schema_guard.schema_lag(probe)
    if lag is not None:
        logger.warning(
            'webhook dispatch: database at %s, this worker expects %s; skipping the delivery until the backend '
            'has migrated', *lag,
        )
    return lag is not None


def _stage_configured(
    db, owner_id: str | None, event: str, *, connection_id: str | None, job_id: str | None, import_run_id: str | None
) -> list[WebhookDelivery]:
    if not settings.webhooks_enabled or not owner_id or not connection_id:
        return []
    connection = _configured_connection(db, owner_id, connection_id, event)
    if connection is None or schema_behind(db):
        return []
    delivery = _stage(db, connection, owner_id, event, job_id=job_id, import_run_id=import_run_id)
    return [delivery] if delivery is not None else []


def _in_savepoint(stage):
    """Run a stage_* function in a savepoint of the caller's transaction.
    The staging runs real SQL (owner and connection checks, FOR KEY SHARE
    locks, the pending count) in the transaction that also writes the
    job's or run's terminal status. On PostgreSQL a failing statement --
    say a lock_timeout on one of those locks -- aborts the whole
    transaction, and the terminal commit would fail with it. The savepoint
    rolls back only the staging; the error still reaches the caller's
    try/except, and the terminal status commits without that delivery.

    A savepoint on the connection, not Session.begin_nested(): that would
    flush the caller's pending terminal write and the staged rows first,
    while the outbox wants the INSERT at the caller's commit. Autoflush is
    off meanwhile, so nothing of the caller's is written inside the
    savepoint and lost with its rollback."""
    @functools.wraps(stage)
    def wrapper(db, *args, **kwargs):
        with db.no_autoflush:
            savepoint = db.connection().begin_nested()
            try:
                result = stage(db, *args, **kwargs)
            except BaseException:
                savepoint.rollback()
                raise
            savepoint.commit()
            return result
    return wrapper


@_in_savepoint
def stage_job_event(db, job: Job, event: str) -> list[WebhookDelivery]:
    """event is 'job.finished', 'job.failed', or 'document.processed' (the
    latter staged by app/workers/tasks.py right alongside 'job.finished'
    -- see contracts/events/document.processed.md -- never on its own and
    never for job.failed). Per-task opt-in (see the module docstring): no-op
    unless WEBHOOKS_ENABLED is on, the job has an owner, AND the job itself
    carries a non-empty webhook_connection_id under
    job.processing_info['settings'] -- even then, that connection still has
    to be enabled and subscribed to `event` (_configured_connection) for a
    delivery to actually get created. This is also why benchmark variant
    jobs (app/api/portal_benchmark.py's start_portal_benchmark) never receive
    document.processed either: they never stamp a webhook_connection_id into
    settings in the first place, the exact same exclusion job.finished
    already relies on. Stages only (see the outbox note above)."""
    info = job.processing_info if isinstance(job.processing_info, dict) else {}
    settings_info = info.get('settings')
    connection_id = settings_info.get('webhook_connection_id') if isinstance(settings_info, dict) else None
    connection_id = connection_id if isinstance(connection_id, str) and connection_id else None
    if connection_id and not _recipient_allowed(db, job.owner_id, job):
        return []
    return _stage_configured(db, job.owner_id, event, connection_id=connection_id, job_id=job.id, import_run_id=None)


@_in_savepoint
def stage_run_event(db, run) -> list[WebhookDelivery]:
    """event is always 'import_run.finished'. Same per-task opt-in as
    stage_job_event above, but the webhook_connection_id lives in
    run.options (app/schemas/import_.py's ImportRunOptions) instead of
    processing_info['settings']. Stages only."""
    options = run.options if isinstance(run.options, dict) else {}
    connection_id = options.get('webhook_connection_id')
    connection_id = connection_id if isinstance(connection_id, str) and connection_id else None
    return _stage_configured(
        db, run.owner_id, 'import_run.finished', connection_id=connection_id, job_id=None, import_run_id=run.id,
    )


def dispatch_job_event(db, job: Job, event: str) -> None:
    """stage_job_event + commit + enqueue, for a caller with nothing else
    to commit."""
    staged = stage_job_event(db, job, event)
    if staged:
        _commit_staged(db)
        enqueue_deliveries(staged)


def dispatch_run_event(db, run) -> None:
    """stage_run_event + commit + enqueue."""
    staged = stage_run_event(db, run)
    if staged:
        _commit_staged(db)
        enqueue_deliveries(staged)


REVIEW_DUE_EVENT = 'document.review_due'


@_in_savepoint
def stage_review_due_event(db, job: Job, collection: Collection) -> list[WebhookDelivery]:
    """Stage one 'document.review_due' delivery per enabled connection
    subscribed to that event whose owner is active and an owner/member of
    `collection` (admins included) -- the knowledge owners' reminder
    (app/workers/freshness_tasks.py commits them together with the review
    task's "sent" mark). Unlike stage_job_event this is a fan-out over the
    subscribed connections, because a due review belongs to no single
    processing task; the per-user pending cap still applies (a capped
    connection gets a failed row), and deliver_webhook re-checks the owner's
    access at send time (_recipient_allowed). Stages only."""
    if not settings.webhooks_enabled or collection.chat_only:
        # "Nur im Chat": no outside system hears about such a space.
        return []
    if schema_behind(db):
        return []
    staged: list[WebhookDelivery] = []
    connections = db.scalars(
        select(WebhookConnection)
        .where(WebhookConnection.enabled.is_(True), WebhookConnection.owner_id.is_not(None))
        .order_by(WebhookConnection.created_at, WebhookConnection.id)
    ).all()
    for connection in connections:
        if REVIEW_DUE_EVENT not in (connection.events or []):
            continue
        owner = db.get(User, connection.owner_id)
        if owner is None or not owner.is_active:
            continue
        if not role_at_least(collection_role(db, collection, owner), CollectionRole.MEMBER):
            continue
        delivery = _stage(db, connection, owner.id, REVIEW_DUE_EVENT, job_id=job.id)
        if delivery is not None:
            staged.append(delivery)
    return staged


def dispatch_review_due_event(db, job: Job, collection: Collection) -> int:
    """stage_review_due_event + commit + enqueue; returns the number of
    pending deliveries created (capped ones are not counted)."""
    staged = stage_review_due_event(db, job, collection)
    if not staged:
        return 0
    _commit_staged(db)
    enqueue_deliveries(staged)
    return sum(1 for delivery in staged if delivery.status == 'pending')
