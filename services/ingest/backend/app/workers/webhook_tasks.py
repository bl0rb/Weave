"""Outbound webhook delivery Celery task: sends one WebhookDelivery row's
event payload to its connection's URL, with retry/backoff for
transport-level and 5xx failures.

Webhooks are per-task opt-in, not a fan-out: dispatch_job_event/
dispatch_run_event below fire only when the job/import run was itself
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

WebhookDelivery.status has no 'running' state (just 'pending' | 'sent' |
'failed' -- see app/models/models.py's docstring), so
there is no claim/reclaim dance here: a delivery simply stays 'pending'
across retries (each retry re-sends the same row, bumping `attempts`) until
it lands on a terminal 'sent' or 'failed'. Retries are self-re-enqueues with
a countdown -- the same `self.app.send_task(..., countdown=...)` pattern
app/workers/refresh_tasks.py uses for its tick chain -- rather than Celery's
built-in `self.retry`, since a countdown-based re-send is all a delivery
needs and this keeps the task's own return path linear (no exception-driven
control flow).
"""

import logging
from datetime import datetime, timezone

from sqlalchemy import func, select

from app.core.config import settings
from app.database.session import SessionLocal
from app.models.models import Collection, CollectionRole, Job, User, WebhookConnection, WebhookDelivery
from app.services import security
from app.services.collection_access import collection_role, role_at_least
from app.services.webhooks import (
    build_document_processed_payload,
    build_job_payload,
    build_review_due_payload,
    build_run_payload,
    send_webhook_request,
)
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


def _finish(db, delivery: WebhookDelivery, *, status: str, http_status: int | None, error_message: str | None) -> None:
    delivery.status = status
    delivery.http_status = http_status
    delivery.error_message = _truncate(error_message, _ERROR_MESSAGE_MAX_CHARS) if error_message else None
    delivery.updated_at = datetime.now(timezone.utc)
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
    try:
        delivery = db.get(WebhookDelivery, delivery_id)
        if delivery is None:
            return
        if delivery.status != 'pending':
            # Already terminal (a duplicate/redelivered task execution) --
            # nothing left to do.
            return

        connection = db.get(WebhookConnection, delivery.connection_id) if delivery.connection_id else None
        if connection is None:
            _finish(
                db, delivery, status='failed', http_status=None,
                error_message='webhook connection was deleted; the delivery cannot continue',
            )
            return
        if not connection.enabled:
            _finish(
                db, delivery, status='failed', http_status=None,
                error_message='webhook connection is disabled',
            )
            return

        secret: str | None = None
        if connection.secret_encrypted:
            try:
                secret = security.decrypt_webhook_secret(connection.secret_encrypted)
            except ValueError as exc:
                _finish(db, delivery, status='failed', http_status=None, error_message=str(exc))
                return

        try:
            if delivery.job_id:
                job = db.get(Job, delivery.job_id)
                if job is None:
                    _finish(
                        db, delivery, status='failed', http_status=None,
                        error_message='job was deleted; the delivery cannot continue',
                    )
                    return
                if not _recipient_allowed(db, delivery.owner_id, job):
                    _finish(
                        db, delivery, status='failed', http_status=None,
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
                        db, delivery, status='failed', http_status=None,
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
                    delivery,
                    status='failed',
                    http_status=None,
                    error_message='generic collection registry exports are retired',
                )
                return
            else:
                _finish(
                    db, delivery, status='failed', http_status=None,
                    error_message='delivery has neither a job, an import run, nor a collection to build a payload from',
                )
                return
        except Exception as exc:  # pragma: no cover - defensive, payload building should not raise
            logger.exception('webhook delivery %s: failed to build payload: %s', delivery_id, exc)
            _finish(db, delivery, status='failed', http_status=None, error_message=str(exc))
            return

        allowed_hosts = frozenset(settings.webhook_private_host_allowlist)
        http_status, error_message = send_webhook_request(connection.url, payload, secret, allowed_hosts)

        attempts = delivery.attempts + 1
        delivery.attempts = attempts
        delivery.connection_name = connection.name  # keep the snapshot fresh in case it was just renamed

        if error_message is None:
            _finish(db, delivery, status='sent', http_status=http_status, error_message=None)
            return

        # http_status == 0 is send_webhook_request's sentinel for a
        # transport-level failure (never got a real response); 4xx is a
        # receiving-endpoint rejection that a retry cannot fix (bad URL,
        # auth, payload shape, ...) and is final immediately. Everything
        # else (0, or 5xx) is retried with backoff up to _MAX_ATTEMPTS.
        is_final_client_error = 400 <= http_status < 500
        if is_final_client_error or attempts >= _MAX_ATTEMPTS:
            delivery.updated_at = datetime.now(timezone.utc)
            delivery.status = 'failed'
            delivery.http_status = http_status or None
            delivery.error_message = _truncate(error_message, _ERROR_MESSAGE_MAX_CHARS)
            db.commit()
            return

        # Retryable failure with attempts remaining: stay 'pending', record
        # this attempt's detail so GET /webhooks/deliveries shows progress,
        # and self-re-enqueue after a backoff -- same
        # self.app.send_task(..., countdown=...) pattern as
        # refresh_tasks.confluence_refresh_tick's chain.
        delivery.updated_at = datetime.now(timezone.utc)
        delivery.http_status = http_status or None
        delivery.error_message = _truncate(error_message, _ERROR_MESSAGE_MAX_CHARS)
        db.commit()
        self.app.send_task(DELIVER_TASK_NAME, args=[delivery_id], countdown=_backoff_seconds(attempts))
    except Exception as exc:  # pragma: no cover - defensive terminal transition
        logger.exception('webhook delivery %s failed: %s', delivery_id, exc)
        db.rollback()
        delivery = db.get(WebhookDelivery, delivery_id)
        if delivery is not None:
            delivery.status = 'failed'
            delivery.error_message = _truncate(str(exc), _ERROR_MESSAGE_MAX_CHARS)
            delivery.updated_at = datetime.now(timezone.utc)
            db.commit()
    finally:
        db.close()


# --- Dispatch: create+enqueue a delivery for a just-finished job/run -------
#
# Called from the two real completion hooks (app/workers/tasks.py's
# process_job, right after a terminal FINISHED/FAILED commit, and
# app/workers/import_tasks.py's _finalize_run, right after the run's
# FINISHED commit) -- both already hold an open `db` session at that point,
# so these take it rather than opening their own. Both hook call sites wrap
# their call to these in try/except+logger.exception per the feature
# contract: a webhook dispatch failure must never take down a job/run
# completion that has already succeeded and committed.
#
# Per-task opt-in, not a fan-out: a job/run only ever gets a delivery if it
# was itself configured with a webhook_connection_id (see the module
# docstring), so there is at most one WebhookDelivery created per event here
# -- never a loop over "every connection subscribed to this event".
#
# This only ever creates a pending WebhookDelivery row and enqueues
# deliver_webhook by name (celery_app.send_task) -- no network call happens
# here, matching app/api/webhook_routes.send_webhook's own dispatch shape.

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


def _dispatch(
    db, owner_id: str | None, event: str, *, connection_id: str | None, job_id: str | None, import_run_id: str | None
) -> None:
    if not settings.webhooks_enabled or not owner_id or not connection_id:
        return
    connection = _configured_connection(db, owner_id, connection_id, event)
    if connection is None:
        return

    # Cap checked once up front, same shape as webhook_routes.send_webhook's
    # cap check -- there is only ever one connection to create a delivery
    # for now, so no more per-connection loop/decrement is needed.
    pending = _pending_delivery_count(db, owner_id)
    cap = settings.webhook_max_pending_deliveries_per_user
    if pending >= cap:
        logger.warning(
            'webhook dispatch: pending-delivery cap reached for user %s (event %s); skipping connection %s (%s)',
            owner_id, event, connection.id, connection.name,
        )
        return

    delivery = WebhookDelivery(
        connection_id=connection.id,
        connection_name=connection.name,
        owner_id=owner_id,
        event=event,
        job_id=job_id,
        import_run_id=import_run_id,
        status='pending',
    )
    db.add(delivery)
    db.commit()
    celery_app.send_task(DELIVER_TASK_NAME, args=[delivery.id])


def dispatch_job_event(db, job: Job, event: str) -> None:
    """event is 'job.finished', 'job.failed', or 'document.processed' (the
    latter dispatched by app/workers/tasks.py right alongside 'job.finished'
    -- see contracts/events/document.processed.md -- never on its own and
    never for job.failed). Per-task opt-in (see the module docstring): no-op
    unless WEBHOOKS_ENABLED is on, the job has an owner, AND the job itself
    carries a non-empty webhook_connection_id under
    job.processing_info['settings'] -- even then, that connection still has
    to be enabled and subscribed to `event` (_configured_connection) for a
    delivery to actually get created. This is also why benchmark variant
    jobs (app/api/benchmarks.py's create_benchmark) never receive
    document.processed either: they never stamp a webhook_connection_id into
    settings in the first place, the exact same exclusion job.finished
    already relies on."""
    info = job.processing_info if isinstance(job.processing_info, dict) else {}
    settings_info = info.get('settings')
    connection_id = settings_info.get('webhook_connection_id') if isinstance(settings_info, dict) else None
    connection_id = connection_id if isinstance(connection_id, str) and connection_id else None
    if connection_id and not _recipient_allowed(db, job.owner_id, job):
        return
    _dispatch(db, job.owner_id, event, connection_id=connection_id, job_id=job.id, import_run_id=None)


def dispatch_run_event(db, run) -> None:
    """event is always 'import_run.finished'. Same per-task opt-in as
    dispatch_job_event above, but the webhook_connection_id lives in
    run.options (app/schemas/import_.py's ImportRunOptions) instead of
    processing_info['settings']."""
    options = run.options if isinstance(run.options, dict) else {}
    connection_id = options.get('webhook_connection_id')
    connection_id = connection_id if isinstance(connection_id, str) and connection_id else None
    _dispatch(db, run.owner_id, 'import_run.finished', connection_id=connection_id, job_id=None, import_run_id=run.id)


REVIEW_DUE_EVENT = 'document.review_due'


def dispatch_review_due_event(db, job: Job, collection: Collection) -> int:
    """Create+enqueue one 'document.review_due' delivery per enabled
    connection subscribed to that event whose owner is active and an
    owner/member of `collection` (admins included) -- the knowledge owners'
    reminder (app/services/document_freshness.py's tick, once per task
    creation). Unlike dispatch_job_event this is a fan-out over the
    subscribed connections, because a due review belongs to no single
    processing task; the per-user pending cap still applies, and
    deliver_webhook re-checks the owner's access at send time
    (_recipient_allowed). Commits; returns the number of deliveries."""
    if not settings.webhooks_enabled or collection.chat_only:
        # "Nur im Chat": no outside system hears about such a space.
        return 0
    deliveries: list[WebhookDelivery] = []
    pending: dict[str, int] = {}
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
        if owner.id not in pending:
            pending[owner.id] = _pending_delivery_count(db, owner.id)
        if pending[owner.id] >= settings.webhook_max_pending_deliveries_per_user:
            logger.warning(
                'webhook dispatch: pending-delivery cap reached for user %s (event %s); skipping connection %s',
                owner.id, REVIEW_DUE_EVENT, connection.id,
            )
            continue
        pending[owner.id] += 1
        delivery = WebhookDelivery(
            connection_id=connection.id,
            connection_name=connection.name,
            owner_id=owner.id,
            event=REVIEW_DUE_EVENT,
            job_id=job.id,
            status='pending',
        )
        db.add(delivery)
        deliveries.append(delivery)
    if not deliveries:
        return 0
    db.commit()
    for delivery in deliveries:
        try:
            celery_app.send_task(DELIVER_TASK_NAME, args=[delivery.id])
        except Exception:  # pragma: no cover - broker outage: the row stays pending
            logger.exception('webhook dispatch: enqueue failed for delivery %s', delivery.id)
    return len(deliveries)
