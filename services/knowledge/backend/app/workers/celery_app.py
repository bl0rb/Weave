from datetime import datetime, timezone

from celery import Celery
from celery.signals import before_task_publish
from celery.worker.control import inspect_command

from app.core.config import settings
from app.core.version import weave_version as _weave_version

celery_app = Celery('weave_knowledge_worker', broker=settings.redis_url, backend=settings.redis_url)

# ADR-0001 (Weave-Ingest docs/adr/0001-queue-topologie.md): every Weave
# service gets its own named Celery queue -- even though every service
# shares one Redis instance today -- so worker pools scale independently and
# never cross-consume another service's tasks. task_routes mirrors the
# ADR's own example (a wildcard on the service's task-name prefix); with
# only one task family so far this is equivalent to task_default_queue
# alone, but it's the shape every future weave.knowledge.* task should fall
# into without needing its own route entry.
_QUEUE_NAME = 'weave.knowledge.index'

celery_app.conf.update(
    task_serializer='json',
    result_serializer='json',
    accept_content=['json'],
    # Same acks-late/prefetch discipline as Weave-Ingest's celery_app.py: a
    # worker that dies mid-task must not silently drop it (acks_late +
    # reject_on_worker_lost -> redelivered to another worker), and prefetch=1
    # keeps one in-flight task per worker slot instead of hoarding a batch.
    # Unlike Weave-Ingest, no broker visibility_timeout and no task time
    # limits are set: kombu's Redis default visibility_timeout (1 h) applies
    # and no Celery limit cuts a task short. Every task (index, reindex_all,
    # build_memory, post_index, delete_vectors, the collection_sync_tick
    # chain) shares this one queue.
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    task_track_started=True,
    task_default_queue=_QUEUE_NAME,
    task_routes={
        'weave.knowledge.*': {'queue': _QUEUE_NAME},
    },
)


# P3-01: same publish stamp as Weave-Ingest -- the message header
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


# Release version of this worker for Weave-Ingest's admin system status,
# fetched by GET /workers (app/main.py) via
# control.broadcast('weave_version', reply=True). Registered here because
# every worker entry point (`celery -A app.workers.tasks`) imports this
# module at startup. Workers predating this command answer with
# {'error': "KeyError('weave_version')"} instead -- callers treat that as an
# unknown version, not as a dead worker.
@inspect_command(name='weave_version')
def weave_version(state) -> dict:
    return {'version': _weave_version()}
