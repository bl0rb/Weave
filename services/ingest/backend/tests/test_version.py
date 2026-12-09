import re
from pathlib import Path

from fastapi.testclient import TestClient

from app.core import version
from app.main import app
from app.workers import celery_app as celery_app_module


def test_app_version_reads_env_per_call(monkeypatch):
    monkeypatch.delenv('WEAVE_VERSION', raising=False)
    assert version.app_version() is None
    monkeypatch.setenv('WEAVE_VERSION', '  ')
    assert version.app_version() is None
    monkeypatch.setenv('WEAVE_VERSION', ' 0.7.39 ')
    assert version.app_version() == '0.7.39'


def test_parse_release_and_normalize():
    parse = version.parse_release
    assert parse('dev') is None and parse('') is None and parse(None) is None and parse('0.7') is None
    assert parse('v0.7.38') == parse('0.7.38')
    assert parse('0.7.38') < parse('0.7.39-rc.1') < parse('0.7.39-rc.2') < parse('0.7.39-rc.10') < parse('0.7.39')
    assert parse('0.7.39-1') < parse('0.7.39-alpha') < parse('0.7.39')
    assert parse('0.10.0') > parse('0.9.99')
    assert version.normalize(' v0.7.38 ') == '0.7.38'
    assert version.normalize('dev') == 'dev'
    assert version.normalize('vnext') == 'vnext'
    assert version.normalize('') is None and version.normalize(None) is None and version.normalize(7) is None


def test_code_db_head_is_newest_migration():
    versions_dir = Path(__file__).resolve().parents[1] / 'alembic' / 'versions'
    newest = max(
        (path for path in versions_dir.glob('*.py') if re.match(r'^\d+_', path.name)),
        key=lambda path: int(path.name.split('_', 1)[0]),
    )
    assert version.code_db_head() == newest.stem


def test_code_db_head_without_alembic(monkeypatch, tmp_path):
    version.code_db_head.cache_clear()
    monkeypatch.setattr(version, '_ALEMBIC_VERSIONS', tmp_path / 'missing')
    try:
        assert version.code_db_head() is None
    finally:
        version.code_db_head.cache_clear()


def test_public_health_does_not_reveal_the_version(monkeypatch):
    # Only admins see versions (admin system status); no release fingerprint for anonymous callers.
    monkeypatch.setenv('WEAVE_VERSION', '0.7.39')
    assert TestClient(app).get('/api/v1/health').json() == {'status': 'healthy'}


def test_code_db_head_is_unknown_when_the_newest_number_is_ambiguous(monkeypatch, tmp_path):
    (tmp_path / '0002_a.py').write_text("revision = '0002_a'\n")
    (tmp_path / '0002_b.py').write_text("revision = '0002_b'\n")
    version.code_db_head.cache_clear()
    monkeypatch.setattr(version, '_ALEMBIC_VERSIONS', tmp_path)
    try:
        assert version.code_db_head() is None
    finally:
        version.code_db_head.cache_clear()


def test_worker_inspect_command_reports_env_version(monkeypatch):
    from celery.worker.control import Panel

    assert Panel.data['weave_version'] is celery_app_module.weave_version
    assert Panel.meta['weave_version'].type == 'inspect'
    monkeypatch.setenv('WEAVE_VERSION', '0.7.39')
    assert celery_app_module.weave_version(None) == {'version': '0.7.39'}
    monkeypatch.delenv('WEAVE_VERSION')
    assert celery_app_module.weave_version(None) == {'version': None}
