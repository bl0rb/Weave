from datetime import datetime, timezone

from celery import Celery
from celery.exceptions import WorkerShutdown
from celery.signals import before_task_publish, worker_init, worker_process_init, worker_process_shutdown
from celery.worker.control import inspect_command

from app.core import telemetry
from app.core.config import settings
from app.core.version import weave_version as _weave_version

celery_app = Celery('weave_knowledge_worker', broker=settings.redis_url, backend=settings.redis_url)


def broker_visibility_timeout() -> int:
    """Redis hands an unacked message out again after this long,
    although the worker that reserved it still holds it (kombu's restore of
    unacked messages). The longest countdown is the embedding retry backoff
    (app/workers/tasks.py, up to 3600 s), and the index run it triggers may
    take up to its hard limit; with the former 1 h default such a retry ran
    twice. Not imported from tasks.py (it imports this module);
    tests/test_celery_app.py pins the coupling."""
    return max(
        int(settings.celery_broker_visibility_timeout_seconds),
        3600 + int(settings.index_task_soft_time_limit_seconds) + 60 + 300,
    )

# ADR-0001 (Weave-Ingest docs/adr/0001-queue-topologie.md): every Weave
# service gets its own named Celery queue -- even though every service
# shares one Redis instance today -- so worker pools scale independently and
# never cross-consume another service's tasks. task_routes mirrors the
# ADR's own example (a wildcard on the service's task-name prefix); with
# only one task family so far this is equivalent to task_default_queue
# alone, but it's the shape every future weave.knowledge.* task should fall
# into without needing its own route entry.
_QUEUE_NAME = 'weave.knowledge.index'
INDEX_QUEUE = _QUEUE_NAME
# reindex_all (hours) and build_memory (up to an hour of model calls)
# run on their own queue and worker pool, so they never hold the slots that
# index new releases. Exact names are matched before the glob below.
BACKGROUND_QUEUE_NAME = 'weave.knowledge.background'

celery_app.conf.update(
    task_serializer='json',
    result_serializer='json',
    accept_content=['json'],
    # Same acks-late/prefetch discipline as Weave-Ingest's celery_app.py: a
    # worker that dies mid-task must not silently drop it (acks_late +
    # reject_on_worker_lost -> redelivered to another worker), and prefetch=1
    # keeps one in-flight task per worker slot instead of hoarding a batch.
    # index_document, post_index, delete_vectors and the
    # collection_sync_tick chain share weave.knowledge.index; reindex_all
    # and build_memory run on weave.knowledge.background. Time limits are set per task (app/workers/tasks.py,
    # collection_sync_tasks.py), not globally.
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    task_track_started=True,
    task_default_queue=_QUEUE_NAME,
    task_routes={
        'weave.knowledge.reindex_all': {'queue': BACKGROUND_QUEUE_NAME},
        'weave.knowledge.build_memory': {'queue': BACKGROUND_QUEUE_NAME},
        'weave.knowledge.*': {'queue': _QUEUE_NAME},
    },
    broker_transport_options={'visibility_timeout': broker_visibility_timeout()},
)


# Same publish stamp as Weave-Ingest -- the message header
# weave_enqueued_at (ISO 8601, UTC); a worker reads it as
# self.request.weave_enqueued_at. A redelivered message keeps it; a
# task.retry() (index_document waiting for a stale lock) is published anew
# and gets a fresh one, although Celery copies the old headers into it.
ENQUEUED_AT_HEADER = 'weave_enqueued_at'


@before_task_publish.connect(weak=False, dispatch_uid='weave_knowledge_enqueued_at')
def _stamp_enqueued_at(sender=None, headers=None, **kwargs) -> None:
    if not isinstance(headers, dict):
        return
    now = datetime.now(timezone.utc).isoformat()
    if headers.get('retries'):
        headers[ENQUEUED_AT_HEADER] = now
    else:
        headers.setdefault(ENQUEUED_AT_HEADER, now)


@worker_init.connect(weak=False, dispatch_uid='weave_knowledge_telemetry_config_check')
def _check_telemetry_config(**kwargs) -> None:
    if not telemetry.enabled():
        return
    problem = telemetry.config_problem()
    if problem:
        raise WorkerShutdown(f'{problem} -- refusing to start.')


@worker_process_init.connect(weak=False, dispatch_uid='weave_knowledge_telemetry_init')
def _init_telemetry(**kwargs) -> None:
    telemetry.init()


@worker_process_shutdown.connect(weak=False, dispatch_uid='weave_knowledge_telemetry_shutdown')
def _shutdown_telemetry(**kwargs) -> None:
    telemetry.shutdown()


# Release version of this worker for Weave-Ingest's admin system status,
# fetched by GET /workers (app/main.py) via
# control.broadcast('weave_version', reply=True). Registered here because
# every worker entry point (`celery -A app.workers.tasks`) imports this
# module at startup. Workers predating this command answer with
# {'error': "KeyError('weave_version')"} instead -- callers treat that as an
# unknown version, not as a dead worker.
@inspect_command(name='weave_version')
def weave_version(state) -> dict:
    # And the queues this worker consumes, so GET /workers can tell
    # the index pool from the background pool.
    return {'version': _weave_version(), 'queues': _consumed_queues(state)}


def _consumed_queues(state) -> list[str] | None:
    try:
        return sorted(queue.name for queue in state.consumer.task_consumer.queues)
    except Exception:  # noqa: BLE001 - consumer not started yet; unknown
        return None
