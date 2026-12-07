import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.core.db import get_db
from app.main import app
from tests.conftest import client


def test_health_returns_healthy():
    resp = client.get('/health')
    assert resp.status_code == 200
    assert resp.json() == {'status': 'healthy'}


def test_readiness_ok():
    resp = client.get('/ready')
    assert resp.status_code == 200
    assert resp.json() == {'status': 'ready'}


def test_readiness_reports_database_failure():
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
    assert resp.json()['reason'] == 'database'


ADMIN_SECRET = 'knowledge-admin-secret'
ADMIN_HEADERS = {'Authorization': f'Bearer {ADMIN_SECRET}'}


@pytest.fixture
def workers_endpoint(monkeypatch):
    import app.main as main_module
    from app.core.config import settings

    monkeypatch.setattr(settings, 'knowledge_admin_token', ADMIN_SECRET)
    monkeypatch.setattr(main_module, '_workers_cached', None)
    return main_module


def test_workers_requires_admin_token(workers_endpoint, monkeypatch):
    from app.workers.celery_app import celery_app

    def fail(timeout):
        raise AssertionError('broadcast without credential')

    monkeypatch.setattr(celery_app.control, 'ping', fail)
    assert client.get('/workers').status_code == 401
    assert client.get('/workers', headers={'Authorization': 'Bearer wrong'}).status_code == 401


def test_workers_counts_ping_replies(workers_endpoint, monkeypatch):
    from app.workers.celery_app import celery_app

    monkeypatch.setattr(celery_app.control, 'ping', lambda timeout: [{'w1': {'ok': 'pong'}}, {'w2': {'ok': 'pong'}}])
    resp = client.get('/workers', headers=ADMIN_HEADERS)
    assert resp.status_code == 200
    assert resp.json() == {'status': 'ok', 'workers': 2}

    monkeypatch.setattr(workers_endpoint, '_workers_cached', None)
    monkeypatch.setattr(celery_app.control, 'ping', lambda timeout: [])
    resp = client.get('/workers', headers=ADMIN_HEADERS)
    assert resp.status_code == 503
    assert resp.json() == {'status': 'unavailable', 'workers': 0}


def test_workers_caches_the_broadcast(workers_endpoint, monkeypatch):
    from app.workers.celery_app import celery_app

    calls = []

    def ping(timeout):
        calls.append(timeout)
        return [{'w1': {'ok': 'pong'}}]

    monkeypatch.setattr(celery_app.control, 'ping', ping)
    first = client.get('/workers', headers=ADMIN_HEADERS)
    second = client.get('/workers', headers=ADMIN_HEADERS)
    assert first.json() == second.json() == {'status': 'ok', 'workers': 1}
    assert len(calls) == 1


def test_api_docs_are_not_served():
    # Internal service: Swagger UI, ReDoc and the OpenAPI schema are off.
    for path in ('/docs', '/redoc', '/openapi.json'):
        assert client.get(path).status_code == 404, path
