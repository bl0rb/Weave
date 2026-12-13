from celery import Celery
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
# weave.ingest.ocr, ingest-worker-io on weave.ingest.default). A worker picks
# its queues with -Q (CELERY_QUEUES in worker.Dockerfile, default: both); the
# compose stack runs one worker consuming both, so there OCR and the rest
# share its slots (INGEST_WORKER_CONCURRENCY, default 1).
OCR_QUEUE = 'weave.ingest.ocr'
DEFAULT_QUEUE = 'weave.ingest.default'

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
