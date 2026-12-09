from tests.conftest import AUTH_HEADERS, FAKE_MODEL_NAME, client, install_fake_embedder


def test_health_requires_no_auth_and_reports_cold_state():
    # No Authorization header at all, and no install_fake_embedder() call --
    # /health must still answer 200 (see app/main.py's module docstring for
    # why an unauthenticated, always-200 health endpoint matters for a
    # container healthcheck during first-run model download).
    resp = client.get('/health')
    assert resp.status_code == 200
    body = resp.json()
    assert body['status'] == 'starting'
    assert body['warm'] is False
    assert body['dimension'] is None
    assert body['model'] == FAKE_MODEL_NAME
    assert isinstance(body['threads'], int) and body['threads'] >= 1


def test_health_reports_warm_state_once_model_is_loaded():
    install_fake_embedder(dimension=384, threads=4)
    resp = client.get('/health')
    body = resp.json()
    assert body['status'] == 'ok'
    assert body['warm'] is True
    assert body['dimension'] == 384
    assert body['threads'] == 4


def test_ready_is_503_while_cold():
    # AV-03: /health answers 200 during load, so readiness needs its own
    # endpoint that actually reflects `warm`.
    resp = client.get('/ready')
    assert resp.status_code == 503
    assert resp.json()['status'] == 'starting'


def test_ready_is_200_once_warm():
    install_fake_embedder(dimension=384, threads=4)
    resp = client.get('/ready')
    assert resp.status_code == 200
    assert resp.json()['status'] == 'ready'


def test_health_and_ready_report_no_version_without_env(monkeypatch):
    monkeypatch.delenv('WEAVE_VERSION', raising=False)
    assert client.get('/health').json()['version'] is None
    assert client.get('/ready').json() == {'status': 'starting', 'version': None}


def test_health_and_ready_report_the_image_version(monkeypatch):
    # Weave-Ingest's admin system status probes /ready and compares this
    # across components -- both the 503 and the 200 body carry it.
    monkeypatch.setenv('WEAVE_VERSION', '0.7.39')
    assert client.get('/health').json()['version'] == '0.7.39'
    cold = client.get('/ready')
    assert cold.status_code == 503 and cold.json() == {'status': 'starting', 'version': '0.7.39'}

    install_fake_embedder(dimension=384, threads=4)
    assert client.get('/health').json()['version'] == '0.7.39'
    warm = client.get('/ready')
    assert warm.status_code == 200 and warm.json() == {'status': 'ready', 'version': '0.7.39'}


def test_models_endpoint_requires_auth():
    resp = client.get('/v1/models')
    assert resp.status_code == 401


def test_models_endpoint_lists_configured_model():
    resp = client.get('/v1/models', headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()
    assert body['object'] == 'list'
    assert body['data'] == [{'id': FAKE_MODEL_NAME, 'object': 'model', 'owned_by': 'weave-tools'}]


def test_api_docs_are_not_served():
    # Internal service: Swagger UI, ReDoc and the OpenAPI schema are off.
    for path in ('/docs', '/redoc', '/openapi.json'):
        assert client.get(path).status_code == 404, path
