from tests.conftest import client


def test_health_is_unauthenticated_and_reports_healthy():
    resp = client.get('/health')
    assert resp.status_code == 200
    assert resp.json() == {'status': 'healthy'}


def test_api_docs_are_not_served():
    # Internal service: Swagger UI, ReDoc and the OpenAPI schema are off.
    for path in ('/docs', '/redoc', '/openapi.json'):
        assert client.get(path).status_code == 404, path
