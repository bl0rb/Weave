from tests.conftest import client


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
