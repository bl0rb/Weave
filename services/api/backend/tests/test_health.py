import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from app.core import db as db_module
from app.services import deep_health, retrieval_client
from tests.conftest import client


def test_health_is_unauthenticated_and_pings_the_db(monkeypatch):
    monkeypatch.delenv('WEAVE_VERSION', raising=False)
    response = client.get('/health')
    assert response.status_code == 200
    assert response.json() == {'status': 'healthy', 'version': None}


def test_health_reports_the_weave_version(monkeypatch):
    # Read per request (app/core/version.py), so Weave-Ingest's admin
    # system status can compare it with the other components.
    monkeypatch.setenv('WEAVE_VERSION', ' 0.7.39 ')
    response = client.get('/health')
    assert response.status_code == 200
    assert response.json() == {'status': 'healthy', 'version': '0.7.39'}
    monkeypatch.setenv('WEAVE_VERSION', '')
    assert client.get('/health').json()['version'] is None


# --- GET /health?deep=1 -----------------------------------------------------------

_OK = {'embeddings': 'ok', 'reranker': 'ok'}


def _answer(status: int, body: object) -> httpx.Response:
    # As a stream: the answer is read against the clock.
    return httpx.Response(status, stream=httpx.ByteStream(json.dumps(body).encode()))


@pytest.fixture
def retrieval(monkeypatch):
    """Weave-Retrieval's GET /api/v1/health/providers; records the calls."""
    class Retrieval:
        answer: object = _OK
        status = 200

        def __init__(self):
            self.calls: list[str] = []

        def handle(self, request: httpx.Request) -> httpx.Response:
            self.calls.append(f'{request.method} {request.url.path}')
            if isinstance(self.answer, Exception):
                raise self.answer
            return _answer(self.status, self.answer)

    fake = Retrieval()
    monkeypatch.setattr(
        retrieval_client, '_client',
        lambda: httpx.Client(base_url='http://retrieval.test', transport=httpx.MockTransport(fake.handle)),
    )
    return fake


@pytest.mark.parametrize('query', ['', '?deep=0', '?deep=false', '?other=1'])
def test_the_plain_answer_is_unchanged_and_asks_nobody(retrieval, monkeypatch, query):
    monkeypatch.delenv('WEAVE_VERSION', raising=False)
    response = client.get(f'/health{query}')
    assert response.status_code == 200
    assert response.content == b'{"status":"healthy","version":null}'
    assert retrieval.calls == []


@pytest.mark.parametrize(('answer', 'status', 'providers'), [
    (_OK, 'healthy', _OK),
    ({'embeddings': 'ok', 'reranker': 'disabled'}, 'healthy', {'embeddings': 'ok', 'reranker': 'disabled'}),
    ({'embeddings': 'error', 'reranker': 'ok'}, 'degraded', {'embeddings': 'error', 'reranker': 'ok'}),
    ({'embeddings': 'ok', 'reranker': 'error'}, 'degraded', {'embeddings': 'ok', 'reranker': 'error'}),
    ({'embeddings': 'weird', 'reranker': 'ok'}, 'degraded', {'embeddings': 'unknown', 'reranker': 'ok'}),
    (['x'], 'degraded', {'embeddings': 'unknown', 'reranker': 'unknown'}),
])
def test_deep_reports_the_providers_without_authentication(retrieval, monkeypatch, answer, status, providers):
    monkeypatch.setenv('WEAVE_VERSION', '0.7.41')
    retrieval.answer = answer
    response = client.get('/health?deep=1')
    assert response.status_code == 200
    assert response.json() == {'status': status, 'version': '0.7.41', 'search': 'ok', **providers}
    assert retrieval.calls == ['GET /api/v1/health/providers']


def test_an_older_weave_retrieval_cannot_tell_but_can_search(retrieval):
    retrieval.status, retrieval.answer = 404, {'detail': 'Not Found'}
    response = client.get('/health?deep=1')
    assert (response.status_code, response.json()['status'], response.json()['embeddings']) == (200, 'degraded', 'unknown')


@pytest.mark.parametrize(('answer', 'status'), [
    (httpx.ConnectError('retrieval.internal:8002 refused'), 200), (httpx.ReadTimeout('late'), 200),
    ({'detail': 'service token not configured'}, 503), ({'detail': 'x'}, 401), ({'detail': 'x'}, 500),
])
def test_without_a_search_the_answer_is_503(retrieval, answer, status):
    retrieval.answer, retrieval.status = answer, status
    for _ in range(3):
        response = client.get('/health?deep=1')
        assert response.status_code == 503
        assert response.json() == {
            'status': 'unavailable', 'version': response.json()['version'], 'search': 'unavailable',
            'embeddings': 'unknown', 'reranker': 'unknown',
        }
    assert len(retrieval.calls) == 1


def test_without_its_database_the_gateway_is_unavailable(retrieval, monkeypatch):
    class Down:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def execute(self, *_args):
            raise OperationalError('SELECT 1', {}, Exception('db.internal refused'))

    with monkeypatch.context() as patch:
        patch.setattr(db_module, 'SessionLocal', Down)
        response = client.get('/health?deep=1')
    assert response.status_code == 503
    assert 'internal' not in response.text
    assert retrieval.calls == []


def test_weave_retrieval_is_asked_once_for_many_requests(retrieval, monkeypatch):
    with ThreadPoolExecutor(8) as pool:
        answers = list(pool.map(lambda _: client.get('/health?deep=1').json()['status'], range(40)))
    assert answers == ['healthy'] * 40
    assert len(retrieval.calls) == 1
    monkeypatch.setattr(deep_health, '_KEEP_SECONDS', 0)
    retrieval.answer = {'embeddings': 'error', 'reranker': 'ok'}
    assert client.get('/health?deep=1').json()['status'] == 'degraded'


def test_an_outdated_answer_is_never_given_while_another_request_asks_again(retrieval, monkeypatch):
    client.get('/health?deep=1')
    asked_at, answer = deep_health._last
    monkeypatch.setattr(deep_health, '_last', (asked_at - 8 * 3600, answer))
    release, asked = threading.Event(), threading.Event()

    def hangs(request):
        asked.set()
        release.wait(5)
        return _answer(200, {'embeddings': 'error', 'reranker': 'error'})

    monkeypatch.setattr(retrieval, 'handle', hangs)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(client.get, '/health?deep=1')
        assert asked.wait(5)
        second = pool.submit(client.get, '/health?deep=1')
        time.sleep(0.2)
        assert not second.done()
        release.set()
        assert [answer.result().json()['status'] for answer in (first, second)] == ['degraded'] * 2


def test_nobody_waits_for_a_new_answer_while_there_is_a_recent_one(retrieval, monkeypatch):
    client.get('/health?deep=1')
    monkeypatch.setattr(deep_health, '_KEEP_SECONDS', 0)
    release, asked = threading.Event(), threading.Event()

    def hangs(request):
        asked.set()
        release.wait(5)
        return _answer(200, _OK)

    monkeypatch.setattr(retrieval, 'handle', hangs)
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(client.get, '/health?deep=1')
        assert asked.wait(5)
        started = time.monotonic()
        assert [client.get('/health?deep=1').json()['status'] for _ in range(5)] == ['healthy'] * 5
        assert time.monotonic() - started < 1
        release.set()
        assert waiting.result().status_code == 200
