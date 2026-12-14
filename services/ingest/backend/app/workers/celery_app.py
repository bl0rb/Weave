from datetime import datetime, timezone

from celery import Celery
from celery.signals import before_task_publish
from celery.worker.control import inspect_command

from app.core.config import settings
from app.core.version import app_version

celery_app = Celery('paddle_web_pipeline_worker', broker=settings.redis_url, backend=settings.redis_url)

_soft_time_limit = max(1, int(settings.celery_task_soft_time_limit_seconds))
_hard_time_limit = max(_soft_time_limit, int(settings.celery_task_time_limit_seconds))
# Must be >= the hard time limit: otherwise Redis can consider a still-running
# task's delivery lost and redeliver it to another worker before the hard
# limit even has a chance to kill the original attempt, duplicating OCR work.
_visibility_timeout = max(_hard_time_limit, int(settings.celery_broker_visibility_timeout_seconds))

# ADR-0001: named queues. OCR holds a worker slot for minutes, so it gets its
# own queue; everything else (imports, webhooks, release delivery, the tick
# chains) runs on the default queue. Only a separate worker pool keeps that
# work from waiting behind OCR: the Helm chart runs two (ingest-worker on
# the OCR lanes, ingest-worker-io on weave.ingest.default), and Compose too
# (weave-ingest-worker and weave-ingest-worker-io, P3-21). A worker picks
# its queues with -Q (CELERY_QUEUES in worker.Dockerfile, default: all).
OCR_QUEUE = 'weave.ingest.ocr'
DEFAULT_QUEUE = 'weave.ingest.default'
# P3-20: a second OCR lane for jobs someone is waiting for (an upload that
# asks for it -- the portal does for up to three files --, a restart or
# reprocess, a retry with a lower profile, the variants of a profile
# comparison). Every OCR worker consumes both lanes (a
# celeryd_after_setup receiver in app/workers/tasks.py adds this one when
# the worker's queue list predates it); Kombu takes turns between them, so
# such a job gets at the latest the second slot that frees up per worker,
# instead of waiting behind a collection start of hundreds of documents.
OCR_INTERACTIVE_QUEUE = 'weave.ingest.ocr.interactive'

celery_app.conf.update(
	task_serializer='json',
	result_serializer='json',
	accept_content=['json'],
	worker_concurrency=max(1, int(settings.worker_concurrency)),
	worker_prefetch_multiplier=1,
	task_acks_late=True,
	task_reject_on_worker_lost=True,
	task_track_started=True,
	task_soft_time_limit=_soft_time_limit,
	task_time_limit=_hard_time_limit,
	task_default_queue=DEFAULT_QUEUE,
	task_routes={'process_job': {'queue': OCR_QUEUE}},
	broker_transport_options={
		# Ensure lost worker messages are re-delivered in a predictable
		# window, and stay >= task_time_limit (see _visibility_timeout above)
		# so in-flight long OCR tasks aren't redelivered/duplicated.
		'visibility_timeout': _visibility_timeout,
	},
)

# P3-01: every message carries the moment it was published (ISO 8601, UTC)
# as the message header weave_enqueued_at; a worker reads it as
# self.request.weave_enqueued_at. A redelivered message (visibility timeout,
# lost worker) is not published again and keeps its stamp, so its wait
# includes the previous attempt; P3-02 marks such attempts. A countdown
# message is stamped when sent, not when due. task.retry() publishes anew
# and carries the old request's headers along: it gets a fresh stamp
# (Celery's retries header is > 0), so a wait for a migration before the
# claim does not count as queue wait. Any other stamp a caller passes in
# headers is kept. Connected at import, so the API process stamps the jobs
# it enqueues too.
ENQUEUED_AT_HEADER = 'weave_enqueued_at'


@before_task_publish.connect(weak=False, dispatch_uid='weave_ingest_enqueued_at')
def _stamp_enqueued_at(sender=None, headers=None, **kwargs) -> None:
    if not isinstance(headers, dict):
        return
    now = datetime.now(timezone.utc).isoformat()
    if headers.get('retries'):
        headers[ENQUEUED_AT_HEADER] = now
    else:
        headers.setdefault(ENQUEUED_AT_HEADER, now)


def parse_utc(value) -> datetime | None:
    """ISO 8601 text as an aware UTC datetime (naive means UTC); None if
    missing or unreadable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def enqueued_at(request) -> datetime | None:
    """First publish time of the message behind a task request (P3-01)."""
    return parse_utc(getattr(request, ENQUEUED_AT_HEADER, None))


# Mirrors worker log records into worker_log_entries for the admin UI (see
# app/workers/log_capture.py). Import-time only: this connects an
# after_setup_logger signal receiver, it does not itself touch the DB, and
# must happen before celery's worker CLI runs its Logging bootstep -- i.e.
# before `celery -A app.workers.tasks worker` starts, which this module
# always is (celery_app.py is imported first, at the top of tasks.py).
import app.workers.log_capture  # noqa: E402,F401


# Release version of this worker for the admin system status
# (app/services/system_status.py), fetched via
# control.broadcast('weave_version', reply=True). Registered here because the
# worker entry point (`celery -A app.workers.tasks`) imports this module
# first; in the API process the registration is an inert table entry.
# Workers predating this command answer {'error': "KeyError('weave_version')"}
# instead -- alive, version unknown.
@inspect_command(name='weave_version')
def weave_version(state) -> dict:
    return {'version': app_version()}
