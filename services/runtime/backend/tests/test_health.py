"""GET /health -- unauthenticated on purpose (see app/main.py's docstring
comment), so every test here calls it with no Authorization header at all.
"""

from app.core.config import settings
from tests.conftest import REPO_BOTS_DIR, client


def test_health_is_healthy_and_reports_the_real_bot_roster():
    # No Authorization header sent, and it must still succeed.
    resp = client.get('/health')
    assert resp.status_code == 200
    body = resp.json()
    assert body['status'] == 'healthy'
    # bots/general-assistant.yaml + bots/legal-support.yaml -- both must
    # validate against BotConfig for this to be 2, not merely "the directory
    # has 2 files in it".
    assert body['bots'] == 2
    assert body['invalid_bot_configs'] == 0


def test_health_is_degraded_when_bots_dir_is_missing(monkeypatch, tmp_path):
    monkeypatch.delenv('WEAVE_VERSION', raising=False)
    monkeypatch.setattr(settings, 'bots_dir', str(tmp_path / 'does-not-exist'))
    resp = client.get('/health')
    assert resp.status_code == 200
    body = resp.json()
    assert body['status'] == 'degraded'
    assert body == {'status': 'degraded', 'bots': 0, 'invalid_bot_configs': 0, 'version': None}
    assert 'does-not-exist' not in resp.text


def test_health_is_degraded_when_a_bot_yaml_is_malformed(monkeypatch, tmp_path):
    # Unclosed flow-sequence bracket -- genuinely invalid YAML syntax, not
    # merely a schema violation, so this exercises the yaml.YAMLError branch
    # of app/services/botconfig.py's _load_bot_file().
    (tmp_path / 'broken.yaml').write_text('name: [unclosed\n', encoding='utf-8')
    monkeypatch.setattr(settings, 'bots_dir', str(tmp_path))
    monkeypatch.delenv('WEAVE_VERSION', raising=False)

    resp = client.get('/health')
    assert resp.status_code == 200
    body = resp.json()
    assert body['status'] == 'degraded'
    assert body == {'status': 'degraded', 'bots': 0, 'invalid_bot_configs': 1, 'version': None}


def test_health_is_degraded_when_a_bot_yaml_fails_schema_validation(monkeypatch, tmp_path):
    # Syntactically valid YAML, but missing every required BotConfig field.
    (tmp_path / 'incomplete.yaml').write_text('id: incomplete\n', encoding='utf-8')
    monkeypatch.setattr(settings, 'bots_dir', str(tmp_path))
    monkeypatch.delenv('WEAVE_VERSION', raising=False)

    resp = client.get('/health')
    assert resp.status_code == 200
    body = resp.json()
    # Only the count -- never the validation error, which echoes the
    # file's own values.
    assert body == {'status': 'degraded', 'bots': 0, 'invalid_bot_configs': 1, 'version': None}
    assert 'incomplete' not in resp.text


def test_health_counts_every_invalid_bot_config(monkeypatch, tmp_path):
    (tmp_path / 'broken.yaml').write_text('name: [unclosed\n', encoding='utf-8')
    (tmp_path / 'incomplete.yaml').write_text('id: secret-value\n', encoding='utf-8')
    monkeypatch.setattr(settings, 'bots_dir', str(tmp_path))
    monkeypatch.delenv('WEAVE_VERSION', raising=False)

    resp = client.get('/health')
    assert resp.json() == {'status': 'degraded', 'bots': 0, 'invalid_bot_configs': 2, 'version': None}
    assert 'secret-value' not in resp.text


def test_health_reflects_only_the_real_bots_dir_again_after_override(monkeypatch):
    # Regression guard for the monkeypatch fixtures above: they must not
    # leak into other tests (monkeypatch auto-reverts at teardown, but
    # confirming it here catches a future test that swaps monkeypatch for a
    # plain `settings.bots_dir = ...` assignment).
    assert settings.bots_dir == str(REPO_BOTS_DIR)
    resp = client.get('/health')
    assert resp.json()['bots'] == 2


def test_health_stays_healthy_when_managed_bot_control_plane_is_unavailable(monkeypatch):
    monkeypatch.setattr('app.services.botconfig.fetch_managed_bots', lambda: (_ for _ in ()).throw(RuntimeError('down')))
    resp = client.get('/health')
    assert resp.status_code == 200
    assert resp.json()['status'] == 'healthy'
    assert resp.json()['bots'] == 2


def test_health_reports_the_weave_version(monkeypatch, tmp_path):
    # Read per request (app/core/version.py), so Weave-Ingest's admin
    # system status can compare it with the other components -- on the
    # degraded body too, a broken bot file must not hide a stale release.
    monkeypatch.delenv('WEAVE_VERSION', raising=False)
    assert client.get('/health').json()['version'] is None

    monkeypatch.setenv('WEAVE_VERSION', ' 0.7.39 ')
    body = client.get('/health').json()
    assert body['status'] == 'healthy'
    assert body['version'] == '0.7.39'

    monkeypatch.setattr(settings, 'bots_dir', str(tmp_path / 'does-not-exist'))
    assert client.get('/health').json() == {'status': 'degraded', 'bots': 0, 'invalid_bot_configs': 0, 'version': '0.7.39'}


def test_api_docs_are_not_served():
    # Internal service: Swagger UI, ReDoc and the OpenAPI schema are off.
    for path in ('/docs', '/redoc', '/openapi.json'):
        assert client.get(path).status_code == 404, path
