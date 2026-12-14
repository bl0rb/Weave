import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.core.db import get_db
from app.main import app
from tests.conftest import client


@pytest.fixture(autouse=True)
def _no_weave_version(monkeypatch):
    monkeypatch.delenv('WEAVE_VERSION', raising=False)


def test_health_returns_healthy():
    resp = client.get('/health')
    assert resp.status_code == 200
    assert resp.json() == {'status': 'healthy', 'version': None}


def test_health_reports_the_image_version(monkeypatch):
    monkeypatch.setenv('WEAVE_VERSION', ' 0.7.39 ')
    assert client.get('/health').json() == {'status': 'healthy', 'version': '0.7.39'}
    monkeypatch.setenv('WEAVE_VERSION', '  ')
    assert client.get('/health').json()['version'] is None


def test_readiness_ok():
    resp = client.get('/ready')
    assert resp.status_code == 200
    assert resp.json() == {'status': 'ready', 'version': None}


def test_readiness_reports_the_image_version(monkeypatch):
    monkeypatch.setenv('WEAVE_VERSION', '0.7.39')
    assert client.get('/ready').json() == {'status': 'ready', 'version': '0.7.39'}


def test_readiness_reports_database_failure(monkeypatch):
    monkeypatch.setenv('WEAVE_VERSION', '0.7.39')
    # AV-03: a dead DB must flip readiness without touching liveness.
    class _BrokenSession:
        def execute(self, *args, **kwargs):
            raise SQLAlchemyError('db is down')

    def _broken_get_db():
        yield _BrokenSession()

    app.dependency_overrides[get_db] = _broken_get_db
    try:
        resp = client.get('/ready')
    finally:
        from tests.conftest import override_get_db

        app.dependency_overrides[get_db] = override_get_db
    assert resp.status_code == 503
    assert resp.json() == {'status': 'unavailable', 'reason': 'database', 'version': '0.7.39'}


ADMIN_SECRET = 'knowledge-admin-secret'
ADMIN_HEADERS = {'Authorization': f'Bearer {ADMIN_SECRET}'}


@pytest.fixture
def workers_endpoint(monkeypatch):
    import app.main as main_module
    from app.core.config import settings

    monkeypatch.setattr(settings, 'knowledge_admin_token', ADMIN_SECRET)
    monkeypatch.setattr(main_module, '_workers_cached', None)
    return main_module


@pytest.fixture
def version_broadcast(monkeypatch):
    """Stub the `weave_version` control broadcast; set `.replies` (or
    `.error`) per test and inspect `.calls`."""
    from app.workers.celery_app import celery_app

    class _Broadcast:
        replies: list = []
        error: Exception | None = None
        calls: list = []

    def broadcast(command, **kwargs):
        _Broadcast.calls.append((command, kwargs))
        if _Broadcast.error is not None:
            raise _Broadcast.error
        return _Broadcast.replies

    _Broadcast.calls = []
    monkeypatch.setattr(celery_app.control, 'broadcast', broadcast)
    return _Broadcast


class _BrokerLists:
    """Stands in for redis.Redis on the broker: queue lists as Kombu's Redis
    transport keeps them (LPUSH on publish, so index -1 is the oldest)."""

    def __init__(self) -> None:
        self.lists: dict[str, list] = {}
        self.error: Exception | None = None
        self.opened: list[tuple[str, dict]] = []
        self.closed = 0

    def from_url(self, url, **kwargs):
        self.opened.append((url, kwargs))
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        self.closed += 1
        return False

    def lpush(self, name: str, value) -> None:
        self.lists.setdefault(name, []).insert(0, value)

    def llen(self, name: str) -> int:
        if self.error is not None:
            raise self.error
        return len(self.lists.get(name, []))

    def lindex(self, name: str, index: int):
        items = self.lists.get(name, [])
        return items[index] if -len(items) <= index < len(items) else None

    def pipeline(self, transaction: bool = True):
        assert transaction is False, 'a plain pipeline: one round trip, no MULTI/EXEC'
        return _BrokerPipeline(self)


class _BrokerPipeline:
    def __init__(self, lists: _BrokerLists) -> None:
        self._lists = lists
        self._calls: list = []

    def llen(self, name: str) -> None:
        self._calls.append((self._lists.llen, name))

    def lindex(self, name: str, index: int) -> None:
        self._calls.append((lambda n: self._lists.lindex(n, index), name))

    def execute(self) -> list:
        return [call(name) for call, name in self._calls]


EMPTY_QUEUES = [
    {'name': 'weave.knowledge.index', 'depth': 0, 'oldest_age_seconds': None},
    {'name': 'weave.knowledge.background', 'depth': 0, 'oldest_age_seconds': None},
]


@pytest.fixture(autouse=True)
def broker_lists(monkeypatch):
    """/workers reads the queue depths from the broker (P4-05); never a real Redis."""
    import app.main as main_module

    lists = _BrokerLists()
    monkeypatch.setattr(main_module, 'Redis', lists)
    return lists


@pytest.fixture(autouse=True)
def _no_ping(monkeypatch):
    """/workers must not ping: a ping plus the version broadcast each wait
    out their timeout, together past Ingest's 2 s probe timeout."""
    from app.workers.celery_app import celery_app

    def ping(*args, **kwargs):
        raise AssertionError('/workers sends a single weave_version broadcast, no ping')

    monkeypatch.setattr(celery_app.control, 'ping', ping)


def test_workers_requires_admin_token(workers_endpoint, version_broadcast):
    version_broadcast.error = AssertionError('broadcast without credential')
    assert client.get('/workers').status_code == 401
    assert client.get('/workers', headers={'Authorization': 'Bearer wrong'}).status_code == 401
    assert version_broadcast.calls == []


def test_workers_counts_broadcast_replies(workers_endpoint, version_broadcast, monkeypatch):
    version_broadcast.replies = [{'w1': {'version': '0.7.39'}}, {'w2': {'version': '0.7.39'}}]
    resp = client.get('/workers', headers=ADMIN_HEADERS)
    assert resp.status_code == 200
    assert resp.json() == {
        'status': 'ok', 'workers': 2, 'versions': {'w1': '0.7.39', 'w2': '0.7.39'},
        'index_workers': 2, 'background_workers': 0, 'queues': EMPTY_QUEUES,
    }
    assert version_broadcast.calls == [('weave_version', {'reply': True, 'timeout': 1.0})]

    monkeypatch.setattr(workers_endpoint, '_workers_cached', None)
    version_broadcast.replies = []
    resp = client.get('/workers', headers=ADMIN_HEADERS)
    assert resp.status_code == 503
    # No worker answered, but the broker did: the waiting queue is what matters now.
    assert resp.json() == {'status': 'unavailable', 'workers': 0, 'versions': {}, 'queues': EMPTY_QUEUES}


def test_workers_counts_old_workers_with_a_null_version(workers_endpoint, version_broadcast):
    version_broadcast.replies = [
        {'new': {'version': '0.7.39'}},
        # A worker predating the command (kombu pidbox's unknown-command reply): alive.
        {'old': {'error': "KeyError('weave_version')"}},
        {'odd': 'unexpected'},
        {'empty': {'version': ''}},
    ]
    resp = client.get('/workers', headers=ADMIN_HEADERS)
    assert resp.status_code == 200
    assert resp.json() == {
        'status': 'ok',
        'workers': 4,
        'versions': {'new': '0.7.39', 'old': None, 'odd': None, 'empty': None},
        'index_workers': 4, 'background_workers': 0, 'queues': EMPTY_QUEUES,
    }


def test_workers_needs_a_worker_on_the_index_queue(workers_endpoint, version_broadcast, monkeypatch):
    """P3-11: the background pool answers too; only a worker consuming
    weave.knowledge.index keeps the row healthy."""
    version_broadcast.replies = [{'bg': {'version': '0.8.0', 'queues': ['weave.knowledge.background']}}]
    resp = client.get('/workers', headers=ADMIN_HEADERS)
    assert resp.status_code == 503
    assert resp.json()['status'] == 'unavailable'
    assert (resp.json()['index_workers'], resp.json()['background_workers']) == (0, 1)
    assert resp.json()['versions'] == {'bg': '0.8.0'}

    monkeypatch.setattr(workers_endpoint, '_workers_cached', None)
    version_broadcast.replies = [
        {'bg': {'version': '0.8.0', 'queues': ['weave.knowledge.background']}},
        {'ix': {'version': '0.8.0', 'queues': ['weave.knowledge.index']}},
    ]
    resp = client.get('/workers', headers=ADMIN_HEADERS)
    assert resp.status_code == 200
    assert (resp.json()['index_workers'], resp.json()['background_workers']) == (1, 1)


def test_weave_version_reports_the_consumed_queues():
    from types import SimpleNamespace

    from app.workers.celery_app import weave_version

    queues = [SimpleNamespace(name='weave.knowledge.index'), SimpleNamespace(name='weave.knowledge.background')]
    state = SimpleNamespace(consumer=SimpleNamespace(task_consumer=SimpleNamespace(queues=queues)))
    assert weave_version(state)['queues'] == ['weave.knowledge.background', 'weave.knowledge.index']
    assert weave_version(SimpleNamespace(consumer=None))['queues'] is None


def test_workers_broker_failure_is_unavailable(workers_endpoint, version_broadcast, broker_lists):
    version_broadcast.error = ConnectionError('broker down')
    resp = client.get('/workers', headers=ADMIN_HEADERS)
    assert resp.status_code == 503
    # The queue read ran alongside the failed broadcast; it is not reported.
    assert resp.json() == {'status': 'unavailable', 'workers': 0, 'versions': {}}


def _message(enqueued_at: datetime | None) -> str:
    headers = {'task': 'weave.knowledge.index_document', 'id': 'task-1'}
    if enqueued_at is not None:
        headers['weave_enqueued_at'] = enqueued_at.isoformat()
    return json.dumps({'body': 'W1tdLCB7fSwge31d', 'headers': headers, 'properties': {}})


def test_workers_reports_queue_depth(workers_endpoint, version_broadcast, broker_lists):
    from app.core.config import settings

    now = datetime.now(timezone.utc)
    broker_lists.lpush('weave.knowledge.index', _message(now - timedelta(seconds=90)))
    broker_lists.lpush('weave.knowledge.index', _message(now - timedelta(seconds=5)))
    broker_lists.lpush('weave.knowledge.index', _message(now))
    # Published by a release without the P3-01 stamp: counted, no age.
    broker_lists.lpush('weave.knowledge.background', _message(None))
    version_broadcast.replies = [{'w1': {'version': '0.8.0', 'queues': ['weave.knowledge.index']}}]

    resp = client.get('/workers', headers=ADMIN_HEADERS)
    assert resp.status_code == 200
    index, background = resp.json()['queues']
    assert (index['name'], index['depth']) == ('weave.knowledge.index', 3)
    assert 90 <= index['oldest_age_seconds'] <= 95
    assert background == {'name': 'weave.knowledge.background', 'depth': 1, 'oldest_age_seconds': None}
    # Its own short-lived client on the broker, bounded well below Ingest's 2 s probe timeout.
    [(url, options)] = broker_lists.opened
    assert url == settings.redis_url
    assert options['socket_timeout'] == options['socket_connect_timeout'] == 0.3
    assert broker_lists.closed == 1


def test_workers_age_covers_a_message_requeued_to_the_far_end(workers_endpoint, version_broadcast, broker_lists):
    """A lost worker child rejects its message back with LPUSH: it lands at
    LINDEX 0, behind newer messages, and keeps its old stamp."""
    now = datetime.now(timezone.utc)
    broker_lists.lpush('weave.knowledge.index', _message(now - timedelta(seconds=20)))
    broker_lists.lpush('weave.knowledge.index', _message(now - timedelta(seconds=600)))
    version_broadcast.replies = [{'w1': {'version': '0.8.0'}}]
    index = client.get('/workers', headers=ADMIN_HEADERS).json()['queues'][0]
    assert index['depth'] == 2
    assert 600 <= index['oldest_age_seconds'] <= 605


def test_workers_unreadable_stamps_keep_the_depth(workers_endpoint, version_broadcast, broker_lists):
    now = datetime.now(timezone.utc)
    broker_lists.lpush('weave.knowledge.index', 'not json')
    broker_lists.lpush('weave.knowledge.index', json.dumps(['no', 'envelope']))
    broker_lists.lpush('weave.knowledge.index', json.dumps({'headers': {'weave_enqueued_at': 'yesterday'}}))
    # A naive stamp counts as UTC.
    naive = (now - timedelta(seconds=120)).replace(tzinfo=None).isoformat()
    broker_lists.lpush('weave.knowledge.background', json.dumps({'headers': {'weave_enqueued_at': naive}}))
    broker_lists.lpush('weave.knowledge.background', json.dumps({'headers': {'weave_enqueued_at': 7}}))
    version_broadcast.replies = [{'w1': {'version': '0.8.0'}}]
    index, background = client.get('/workers', headers=ADMIN_HEADERS).json()['queues']
    assert index == {'name': 'weave.knowledge.index', 'depth': 3, 'oldest_age_seconds': None}
    assert background['depth'] == 2 and 120 <= background['oldest_age_seconds'] <= 125


def test_workers_skips_queue_when_broker_down(workers_endpoint, version_broadcast, broker_lists):
    broker_lists.error = TimeoutError('broker read timed out')
    version_broadcast.replies = [{'w1': {'version': '0.8.0'}}]
    resp = client.get('/workers', headers=ADMIN_HEADERS)
    assert resp.status_code == 200
    assert resp.json() == {
        'status': 'ok', 'workers': 1, 'versions': {'w1': '0.8.0'}, 'index_workers': 1, 'background_workers': 0,
    }


def test_workers_caches_the_broadcast(workers_endpoint, version_broadcast):
    version_broadcast.replies = [{'w1': {'ok': 'pong'}}]
    first = client.get('/workers', headers=ADMIN_HEADERS)
    second = client.get('/workers', headers=ADMIN_HEADERS)
    assert first.json() == second.json() == {
        'status': 'ok', 'workers': 1, 'versions': {'w1': None}, 'index_workers': 1, 'background_workers': 0,
        'queues': EMPTY_QUEUES,
    }
    assert len(version_broadcast.calls) == 1


def test_api_docs_are_not_served():
    # Internal service: Swagger UI, ReDoc and the OpenAPI schema are off.
    for path in ('/docs', '/redoc', '/openapi.json'):
        assert client.get(path).status_code == 404, path


def test_workers_reads_the_queues_alongside_the_broadcast(workers_endpoint, broker_lists, monkeypatch):
    """The queue read overlaps the 1 s broadcast: one after the other would
    push a slow broker past Ingest's 2 s probe timeout. Each side waits for
    the other, so a sequential implementation fails in either order."""
    import threading

    from app.workers.celery_app import celery_app

    broadcasting, read = threading.Event(), threading.Event()
    real_execute = _BrokerPipeline.execute

    def execute(self):
        assert broadcasting.wait(2.0), 'the queue read ran before the broadcast started'
        read.set()
        return real_execute(self)

    def broadcast(command, **kwargs):
        broadcasting.set()
        assert read.wait(2.0), 'the queue read waited for the broadcast to finish'
        return [{'w1': {'version': '0.8.0'}}]

    monkeypatch.setattr(_BrokerPipeline, 'execute', execute)
    monkeypatch.setattr(celery_app.control, 'broadcast', broadcast)
    resp = client.get('/workers', headers=ADMIN_HEADERS)
    assert resp.status_code == 200
    assert resp.json()['queues'] == EMPTY_QUEUES
