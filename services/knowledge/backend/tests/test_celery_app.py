"""ADR-0001 queue topology: this service's tasks must land on its own named
queue, never Celery's generic default -- see
app/workers/celery_app.py and Weave-Ingest's docs/adr/0001-queue-topologie.md.
"""

from app.workers.celery_app import celery_app
from app.workers.collection_sync_tasks import collection_sync_tick
from app.workers.tasks import index_document


def test_task_default_queue_is_the_service_specific_queue():
    assert celery_app.conf.task_default_queue == 'weave.knowledge.index'


def test_task_routes_send_weave_knowledge_tasks_to_the_named_queue():
    routes = celery_app.conf.task_routes
    assert routes['weave.knowledge.*']['queue'] == 'weave.knowledge.index'


def test_acks_late_and_prefetch_one_are_set():
    conf = celery_app.conf
    assert conf.task_acks_late is True
    assert conf.task_reject_on_worker_lost is True
    assert conf.worker_prefetch_multiplier == 1


def test_index_document_task_is_registered_under_the_expected_name():
    assert index_document.name == 'weave.knowledge.index_document'
    assert 'weave.knowledge.index_document' in celery_app.tasks


def test_collection_sync_tick_task_is_registered_under_the_expected_name():
    assert collection_sync_tick.name == 'weave.knowledge.collection_sync_tick'
    assert 'weave.knowledge.collection_sync_tick' in celery_app.tasks


def test_collection_sync_tick_falls_under_the_weave_knowledge_queue_wildcard():
    """No dedicated task_routes entry needed for the periodic tick -- its
    name shares the SAME 'weave.knowledge.' prefix the existing
    'weave.knowledge.*' route (asserted above) already matches, so it lands
    on this service's one named queue without any routing change."""
    assert collection_sync_tick.name.startswith('weave.knowledge.')


def test_weave_version_control_command_is_registered(monkeypatch):
    """GET /workers broadcasts 'weave_version'; the worker (which imports
    celery_app via app.workers.tasks) must answer it with its image version."""
    from celery.worker.control import Panel

    from app.workers.celery_app import weave_version

    assert Panel.data['weave_version'] is weave_version
    assert Panel.meta['weave_version'].type == 'inspect'
    monkeypatch.setenv('WEAVE_VERSION', '0.7.39')
    # No consumer state (as in this call): queues unknown (P3-11).
    assert weave_version(None) == {'version': '0.7.39', 'queues': None}
    monkeypatch.delenv('WEAVE_VERSION')
    assert weave_version(None) == {'version': None, 'queues': None}


def test_publish_stamps_enqueued_at():
    # P3-01: same publish stamp as Weave-Ingest (header weave_enqueued_at),
    # set once.
    from datetime import datetime, timedelta, timezone

    from celery.signals import before_task_publish

    from app.workers.celery_app import ENQUEUED_AT_HEADER

    assert ENQUEUED_AT_HEADER == 'weave_enqueued_at'
    headers = {'id': 'task-1', 'task': 'weave.knowledge.index_document'}
    before_task_publish.send(sender='weave.knowledge.index_document', headers=headers, body=((), {}, {}))
    stamped = headers[ENQUEUED_AT_HEADER]
    parsed = datetime.fromisoformat(stamped)
    assert parsed.tzinfo is not None
    assert abs(datetime.now(timezone.utc) - parsed) < timedelta(seconds=60)
    before_task_publish.send(sender='weave.knowledge.index_document', headers=headers, body=((), {}, {}))
    assert headers[ENQUEUED_AT_HEADER] == stamped



def test_publish_path_stamps_new_and_retried_messages() -> None:
    # P3-01 through Celery's real publish path (in-memory broker): a new
    # message is stamped; a caller's stamp is kept; a retry (Celery's
    # retries header > 0, which carries the old request's headers along)
    # gets a fresh one.
    from datetime import datetime, timedelta, timezone

    from app.workers.celery_app import ENQUEUED_AT_HEADER, celery_app

    old = '2026-01-01T00:00:00+00:00'

    def publish(conn, **options) -> dict:
        celery_app.send_task('weave.knowledge.index_document', args=['x'], connection=conn, ignore_result=True, **options)
        message = conn.SimpleQueue('weave.knowledge.index').get(timeout=2)
        message.ack()
        return message.headers

    with celery_app.connection_for_write('memory://') as conn:
        fresh = publish(conn)
        kept = publish(conn, headers={ENQUEUED_AT_HEADER: old})
        retried = publish(conn, headers={ENQUEUED_AT_HEADER: old}, retries=1)

    stamp = datetime.fromisoformat(fresh[ENQUEUED_AT_HEADER])
    assert abs(datetime.now(timezone.utc) - stamp) < timedelta(seconds=60)
    assert kept[ENQUEUED_AT_HEADER] == old
    assert retried[ENQUEUED_AT_HEADER] != old
    assert abs(datetime.now(timezone.utc) - datetime.fromisoformat(retried[ENQUEUED_AT_HEADER])) < timedelta(seconds=60)


# --- P3-10: visibility timeout and time limits ------------------------------------


def test_visibility_timeout_outlasts_longest_countdown_plus_index_limit():
    """Redis hands an unacked message out again after the visibility
    timeout although a worker still holds it. The longest countdown is the
    embedding retry backoff (up to 3600 s); an index run may then take up
    to its hard limit. Anything shorter runs a retry twice."""
    from app.core.config import settings
    from app.workers.tasks import _EMBEDDING_BACKOFF_SECONDS

    visibility = celery_app.conf.broker_transport_options['visibility_timeout']
    assert visibility >= max(_EMBEDDING_BACKOFF_SECONDS) + index_document.time_limit + 300
    assert visibility >= settings.celery_broker_visibility_timeout_seconds
    assert settings.celery_broker_visibility_timeout_seconds == 7200


def test_visibility_timeout_is_raised_to_the_floor_when_configured_lower(monkeypatch):
    from app.core.config import settings
    from app.workers.celery_app import broker_visibility_timeout

    assert celery_app.conf.broker_transport_options['visibility_timeout'] == broker_visibility_timeout()
    monkeypatch.setattr(settings, 'celery_broker_visibility_timeout_seconds', 60)
    assert broker_visibility_timeout() == 3600 + settings.index_task_soft_time_limit_seconds + 60 + 300
    monkeypatch.setattr(settings, 'celery_broker_visibility_timeout_seconds', 9000)
    assert broker_visibility_timeout() == 9000


def test_task_time_limits():
    from app.core.config import settings
    from app.workers import collection_sync_tasks
    from app.workers.tasks import delete_vectors, post_index_document, reindex_all

    assert index_document.soft_time_limit == settings.index_task_soft_time_limit_seconds == 1800
    assert index_document.time_limit == index_document.soft_time_limit + 60
    # Their follow-up work swallows exceptions: only a hard backstop.
    assert (post_index_document.soft_time_limit, post_index_document.time_limit) == (None, 600)
    assert (delete_vectors.soft_time_limit, delete_vectors.time_limit) == (None, 600)
    # The tick stops before its leadership lock could lapse; no hard kill.
    assert collection_sync_tick.soft_time_limit == (
        collection_sync_tasks._sync_lock_ttl_seconds() - settings.collection_sync_tick_seconds
    )
    assert collection_sync_tick.time_limit is None
    # A bulk re-embedding runs as long as it needs (heartbeat, resumable).
    assert (reindex_all.soft_time_limit, reindex_all.time_limit) == (None, None)


# --- P3-11: background queue ------------------------------------------------------


def _queue_of(task_name: str) -> str:
    return celery_app.amqp.router.route({}, task_name)['queue'].name


def test_long_running_tasks_route_to_the_background_queue():
    """reindex_all (hours) and build_memory (up to an hour of model calls)
    must not hold the slots that index new releases."""
    from app.workers.memory_tasks import BUILD_TASK_NAME
    from app.workers.tasks import REINDEX_TASK_NAME

    assert _queue_of(REINDEX_TASK_NAME) == 'weave.knowledge.background'
    assert _queue_of(BUILD_TASK_NAME) == 'weave.knowledge.background'


def test_index_path_and_tick_stay_on_the_index_queue():
    from app.workers.tasks import DELETE_VECTORS_TASK_NAME, INDEX_TASK_NAME, POST_INDEX_TASK_NAME

    for name in (INDEX_TASK_NAME, POST_INDEX_TASK_NAME, DELETE_VECTORS_TASK_NAME, collection_sync_tick.name):
        assert _queue_of(name) == 'weave.knowledge.index', name
