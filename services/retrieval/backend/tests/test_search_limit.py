import threading
import time
from concurrent.futures import ThreadPoolExecutor

import anyio.to_thread
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api import memory as memory_api
from app.api import search as search_api
from app.core import search_limit
from app.core.config import Settings, settings
from app.main import app
from tests.conftest import RUNTIME_HEADERS

LIMIT = 2
QUERY = {'query': 'Frage', 'allowed_collections': []}


class _Searches:
    def __init__(self) -> None:
        self.running = threading.Semaphore(0)
        self.release = threading.Event()

    def __call__(self, *_args, **_kwargs):
        self.running.release()
        assert self.release.wait(20)
        raise RuntimeError('released')


@pytest.fixture
def searches(monkeypatch):
    fake = _Searches()
    monkeypatch.setattr(settings, 'search_max_concurrent', LIMIT)
    monkeypatch.setattr(search_limit, 'SLOT_WAIT_SECONDS', 0.3)
    monkeypatch.setattr(search_api, 'run_search', fake)
    monkeypatch.setattr(memory_api, 'memory_search', fake)
    monkeypatch.setattr(app, 'middleware_stack', None)
    yield fake
    fake.release.set()


@pytest.fixture
def retrieval(searches):
    with TestClient(app, headers=RUNTIME_HEADERS, raise_server_exceptions=False) as retrieval:
        yield retrieval


@pytest.mark.parametrize('path', ['/api/v1/search', '/api/v1/memory'])
def test_running_searches_leave_health_alone_and_further_searches_get_503(retrieval, searches, path):
    async def only_threads_for_the_searches() -> None:
        anyio.to_thread.current_default_thread_limiter().total_tokens = LIMIT

    retrieval.portal.call(only_threads_for_the_searches)
    with ThreadPoolExecutor(LIMIT + 1) as pool:
        try:
            running = [pool.submit(retrieval.post, path, json=QUERY) for _ in range(LIMIT)]
            for _ in running:
                assert searches.running.acquire(timeout=10)

            started = time.monotonic()
            assert pool.submit(retrieval.get, '/health').result(timeout=5).status_code == 200
            assert time.monotonic() - started < 1

            refused = [retrieval.post(path, json=QUERY) for path in ('/api/v1/search', '/api/v1/memory')]
        finally:
            searches.release.set()
        assert [response.result().status_code for response in running] == [500] * LIMIT

    for response in refused:
        assert response.status_code == 503
        assert int(response.headers['Retry-After']) > 0
        assert set(response.json()) == {'detail'}
    assert not searches.running.acquire(blocking=False)
    assert retrieval.post(path, json=QUERY).status_code == 500


def test_a_search_waits_for_a_free_slot(retrieval, searches, monkeypatch):
    monkeypatch.setattr(search_limit, 'SLOT_WAIT_SECONDS', 10)
    with ThreadPoolExecutor(LIMIT + 1) as pool:
        try:
            requests = [pool.submit(retrieval.post, '/api/v1/search', json=QUERY) for _ in range(LIMIT + 1)]
            for _ in range(LIMIT):
                assert searches.running.acquire(timeout=10)
            assert not searches.running.acquire(timeout=0.3)
            assert retrieval.get('/api/v1/collections').status_code == 200
        finally:
            searches.release.set()
        assert searches.running.acquire(timeout=10)
        assert [request.result().status_code for request in requests] == [500] * (LIMIT + 1)


def test_other_routes_keep_their_threads(retrieval):
    async def threads() -> float:
        return anyio.to_thread.current_default_thread_limiter().total_tokens

    assert retrieval.portal.call(threads) == LIMIT + 40


def test_the_limit_is_configurable_and_at_least_one(monkeypatch):
    monkeypatch.delenv('SEARCH_MAX_CONCURRENT', raising=False)
    assert Settings(_env_file=None).search_max_concurrent == 40
    monkeypatch.setenv('SEARCH_MAX_CONCURRENT', '3')
    assert Settings(_env_file=None).search_max_concurrent == 3
    with pytest.raises(ValidationError):
        Settings(_env_file=None, search_max_concurrent=0)
