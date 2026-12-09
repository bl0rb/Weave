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
