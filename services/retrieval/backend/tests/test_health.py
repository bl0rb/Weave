import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.core.config import settings
from app.services import embeddings, provider_health
from app.services.embeddings import EmbeddingProviderError
from tests.conftest import AUTH_HEADERS, client


def test_health_returns_healthy_without_auth(monkeypatch):
    # /health carries no Authorization header at all -- it must still
    # succeed, since a liveness/readiness probe has no service token to
    # present (see app/main.py's healthcheck docstring/comment).
    monkeypatch.delenv('WEAVE_VERSION', raising=False)
    resp = client.get('/health')
    assert resp.status_code == 200
    assert resp.json() == {'status': 'healthy', 'version': None}


def test_health_reports_the_weave_version(monkeypatch):
    # Read per request (app/core/version.py), so Weave-Ingest's admin
    # system status can compare it with the other components.
    monkeypatch.setenv('WEAVE_VERSION', ' 0.7.39 ')
    resp = client.get('/health')
    assert resp.status_code == 200
    assert resp.json() == {'status': 'healthy', 'version': '0.7.39'}
    monkeypatch.setenv('WEAVE_VERSION', '')
    assert client.get('/health').json()['version'] is None


def test_api_docs_are_not_served():
    # Internal service: Swagger UI, ReDoc and the OpenAPI schema are off.
    for path in ('/docs', '/redoc', '/openapi.json'):
        assert client.get(path).status_code == 404, path


# --- GET /api/v1/health/providers -------------------------------------------------


@pytest.fixture
def providers(monkeypatch):
    """Both providers as counters; set an entry to an exception or a delay."""
    class Providers:
        embedding: object = None
        rerank: object = None
        calls: list[str] = []

        def ask(self, what: str):
            self.calls.append(what)
            behaviour = getattr(self, what)
            if isinstance(behaviour, Exception):
                raise behaviour
            time.sleep(behaviour or 0)

        def embed_query(self, _text):
            self.ask('embedding')
            return [1.0]

        def rerank_(self, _query, candidates):
            self.ask('rerank')
            return [(candidate, 0.5) for candidate in candidates]

    fake = Providers()
    fake.calls = []
    monkeypatch.setattr(settings, 'rerank_provider', 'api')
    monkeypatch.setattr(provider_health, 'get_provider', lambda: fake)
    monkeypatch.setattr(
        provider_health, 'get_reranker', lambda **_: type('Reranker', (), {'rerank': staticmethod(fake.rerank_)})
    )
    provider_health.reset()
    yield fake
    provider_health.reset()


def _providers_health() -> dict:
    response = client.get('/api/v1/health/providers', headers=AUTH_HEADERS)
    assert response.status_code == 200
    return response.json()


def test_the_providers_are_asked_once_however_often_the_route_is_called(providers, monkeypatch):
    with ThreadPoolExecutor(8) as pool:
        answers = list(pool.map(lambda _: _providers_health(), range(30)))
    assert answers == [{'embeddings': 'ok', 'reranker': 'ok'}] * 30
    assert sorted(providers.calls) == ['embedding', 'rerank']
    providers.embedding = EmbeddingProviderError('down')
    assert _providers_health() == {'embeddings': 'ok', 'reranker': 'ok'}
    monkeypatch.setattr(provider_health, '_CHECK_EVERY_SECONDS', 0)
    assert _providers_health() == {'embeddings': 'error', 'reranker': 'ok'}


def test_a_failed_check_is_remembered_too_and_starts_no_cooldown(providers):
    providers.embedding, providers.rerank = EmbeddingProviderError('down'), ValueError('unknown provider')
    for _ in range(3):
        assert _providers_health() == {'embeddings': 'error', 'reranker': 'error'}
    assert len(providers.calls) == 2
    assert embeddings.query_vector_at_hand('something') is None  # raises during a cooldown


def test_slow_providers_are_an_error_within_the_time_of_one(providers, monkeypatch):
    monkeypatch.setattr(provider_health, '_CHECK_SECONDS', 0.3)
    providers.embedding = providers.rerank = 1.0
    started = time.monotonic()
    assert _providers_health() == {'embeddings': 'error', 'reranker': 'error'}
    assert time.monotonic() - started < 0.6


def test_no_configured_reranker_is_not_an_error(providers, monkeypatch):
    monkeypatch.setattr(settings, 'rerank_provider', 'none')
    assert _providers_health() == {'embeddings': 'ok', 'reranker': 'disabled'}
    assert providers.calls == ['embedding']


def test_the_probe_of_this_service_asks_no_provider(providers):
    assert client.get('/health').json()['status'] == 'healthy'
    assert providers.calls == []
