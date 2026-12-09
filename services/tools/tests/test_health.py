from tests.conftest import client


def test_health_is_unauthenticated_and_reports_healthy(monkeypatch):
    monkeypatch.delenv('WEAVE_VERSION', raising=False)
    resp = client.get('/health')
    assert resp.status_code == 200
    assert resp.json() == {'status': 'healthy', 'version': None}


def test_health_reports_the_image_version(monkeypatch):
    # Weave-Ingest's admin system status compares this across components.
    monkeypatch.setenv('WEAVE_VERSION', ' 0.7.39 ')
    assert client.get('/health').json()['version'] == '0.7.39'
    monkeypatch.setenv('WEAVE_VERSION', '')
    assert client.get('/health').json()['version'] is None


def test_api_docs_are_not_served():
    # Internal service: Swagger UI, ReDoc and the OpenAPI schema are off.
    for path in ('/docs', '/redoc', '/openapi.json'):
        assert client.get(path).status_code == 404, path
