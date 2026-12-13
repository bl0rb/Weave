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
        'index_workers': 2, 'background_workers': 0,
    }
    assert version_broadcast.calls == [('weave_version', {'reply': True, 'timeout': 1.0})]

    monkeypatch.setattr(workers_endpoint, '_workers_cached', None)
    version_broadcast.replies = []
    resp = client.get('/workers', headers=ADMIN_HEADERS)
    assert resp.status_code == 503
    assert resp.json() == {'status': 'unavailable', 'workers': 0, 'versions': {}}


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
        'index_workers': 4, 'background_workers': 0,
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


def test_workers_broker_failure_is_unavailable(workers_endpoint, version_broadcast):
    version_broadcast.error = ConnectionError('broker down')
    resp = client.get('/workers', headers=ADMIN_HEADERS)
    assert resp.status_code == 503
    assert resp.json() == {'status': 'unavailable', 'workers': 0, 'versions': {}}


def test_workers_caches_the_broadcast(workers_endpoint, version_broadcast):
    version_broadcast.replies = [{'w1': {'ok': 'pong'}}]
    first = client.get('/workers', headers=ADMIN_HEADERS)
    second = client.get('/workers', headers=ADMIN_HEADERS)
    assert first.json() == second.json() == {
        'status': 'ok', 'workers': 1, 'versions': {'w1': None}, 'index_workers': 1, 'background_workers': 0,
    }
    assert len(version_broadcast.calls) == 1


def test_api_docs_are_not_served():
    # Internal service: Swagger UI, ReDoc and the OpenAPI schema are off.
    for path in ('/docs', '/redoc', '/openapi.json'):
        assert client.get(path).status_code == 404, path
