import httpx
import pytest

from app.core.config import settings
from app.models.models import User, UserRole
from app.services import system_status
from app.services.security import rate_limiter
from conftest import TestingSessionLocal, create_test_user, login_as


def _response(url: str, status_code: int, body=None) -> httpx.Response:
    return httpx.Response(status_code, json=body, request=httpx.Request('GET', url))


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    system_status.clear_cache()
    # Logins and status requests are rate-limited per client host, and
    # TestClient always presents as "testclient".
    rate_limiter.reset()
    monkeypatch.setattr(system_status, '_worker_check', lambda: ('ok', '1 worker'))
    # Never reach for a broker; tests that need worker versions set their own.
    monkeypatch.setattr(system_status, '_worker_versions', lambda: {})
    monkeypatch.delenv('WEAVE_VERSION', raising=False)
    yield
    system_status.clear_cache()
    rate_limiter.reset()


def _serve(monkeypatch, answers: dict[str, object]) -> list[str]:
    """Fake httpx.get: URL -> (status, body) or an exception to raise."""
    calls: list[str] = []

    def fake_get(url, headers=None, **_):
        calls.append(url)
        # Only Knowledge's /workers probe carries a credential.
        expected = {'Authorization': f'Bearer {settings.knowledge_admin_token}'} if url.endswith('/workers') else None
        assert headers == expected, url
        answer = answers.get(url, httpx.ConnectError('refused'))
        if isinstance(answer, Exception):
            raise answer
        return _response(url, *answer)

    monkeypatch.setattr(system_status.httpx, 'get', fake_get)
    return calls


def test_targets_parse_and_skip_malformed(monkeypatch):
    monkeypatch.setattr(settings, 'system_status_targets', ['knowledge=http://k:8000/', 'broken', '=http://x', 'api= '])
    assert system_status.targets() == {'knowledge': 'http://k:8000'}


def test_user_sees_areas_only_and_admin_sees_components(monkeypatch):
    monkeypatch.setattr(settings, 'system_status_targets', [
        'knowledge=http://k:8000', 'retrieval=http://r:8000', 'embeddings=http://e:8000', 'chat=http://c:3000',
    ])
    monkeypatch.setattr(settings, 'knowledge_admin_token', 'knowledge-admin-secret')
    _serve(monkeypatch, {
        'http://k:8000/ready': (200, {'status': 'ready'}),
        'http://k:8000/workers': (200, {'status': 'ok', 'workers': 2}),
        'http://r:8000/health': (503, {'status': 'unavailable'}),
        'http://e:8000/ready': (503, {'status': 'starting'}),
        'http://c:3000/': (404, None),
    })
    user = create_test_user(username='status-user', email='status-user@example.com')
    admin = create_test_user(username='status-admin', email='status-admin@example.com', role=UserRole.ADMIN)

    public = login_as(user.username).get('/api/v1/system-status')
    assert public.status_code == 200, public.text
    body = public.json()
    assert 'components' not in body and 'versions' not in body and 'http://' not in public.text
    assert body['status'] == 'down'
    assert {area['key']: area['status'] for area in body['areas']} == {
        'portal': 'ok', 'processing': 'degraded', 'chat': 'down',
    }
    assert login_as(user.username).get('/api/v1/auth/admin/system-status').status_code == 403

    detailed = login_as(admin.username).get('/api/v1/auth/admin/system-status').json()
    components = {item['key']: item for item in detailed['components']}
    # Unconfigured components are not part of this installation and not listed.
    assert set(components) == {
        'database', 'ingest-backend', 'broker', 'ingest-worker',
        'knowledge', 'knowledge-worker', 'embeddings', 'retrieval', 'chat',
    }
    assert components['knowledge-worker']['status'] == 'ok'
    assert components['knowledge-worker']['detail'] == '2 worker'
    assert components['knowledge-worker']['target'] == 'http://k:8000'
    assert components['embeddings'] == {**components['embeddings'], 'status': 'degraded', 'detail': 'starting'}
    assert components['retrieval']['status'] == 'down'
    assert components['retrieval']['detail'] == 'unavailable'
    # A frontend only has to answer at all.
    assert components['chat']['status'] == 'ok'


def test_unreachable_service_and_cache(monkeypatch):
    monkeypatch.setattr(settings, 'system_status_targets', ['api=http://a:8000'])
    calls = _serve(monkeypatch, {'http://a:8000/health': httpx.ReadTimeout('slow')})
    admin = create_test_user(username='status-cache', email='status-cache@example.com', role=UserRole.ADMIN)
    client = login_as(admin.username)

    first = client.get('/api/v1/auth/admin/system-status').json()
    assert {item['key']: item['detail'] for item in first['components']}['api'] == 'timeout'
    client.get('/api/v1/auth/admin/system-status')
    assert len(calls) == 1  # served from the cache
    client.get('/api/v1/auth/admin/system-status?refresh=true')
    assert len(calls) == 2


def test_worker_check_reports_missing_workers(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(system_status.celery_app.control, 'ping', lambda timeout: [])
    assert system_status._worker_check() == ('down', 'no worker answered')
    monkeypatch.setattr(system_status.celery_app.control, 'ping', lambda timeout: [{'w1': {'ok': 'pong'}}])
    assert system_status._worker_check() == ('ok', '1 worker')


def _admin_client():
    with TestingSessionLocal() as db:
        exists = db.query(User).filter_by(username='status-versions').first() is not None
    if not exists:
        create_test_user(username='status-versions', email='status-versions@example.com', role=UserRole.ADMIN)
    return login_as('status-versions')


def _versions(monkeypatch, *, backend='0.7.38', workers=None, answers=None, targets=(), revision=None, head=None,
              query='') -> dict:
    """The admin endpoint's ``versions`` block for one faked probe round."""
    if backend is None:
        monkeypatch.delenv('WEAVE_VERSION', raising=False)
    else:
        monkeypatch.setenv('WEAVE_VERSION', backend)
    monkeypatch.setattr(system_status, '_worker_versions', lambda: dict(workers or {}))
    monkeypatch.setattr(settings, 'system_status_targets', list(targets))
    monkeypatch.setattr(settings, 'knowledge_admin_token', 'knowledge-admin-secret')
    monkeypatch.setattr(system_status, '_current_alembic_revision', lambda db: revision)
    monkeypatch.setattr(system_status, 'code_db_head', lambda: head)
    _serve(monkeypatch, answers or {})
    response = _admin_client().get(f'/api/v1/auth/admin/system-status?refresh=true{query}')
    assert response.status_code == 200, response.text
    return response.json()['versions']


def _states(versions: dict) -> dict:
    return {(row['key'], row['instance']): (row['version'], row['state']) for row in versions['components']}


def test_versions_all_on_one_release(monkeypatch):
    versions = _versions(
        monkeypatch,
        workers={'worker-a': '0.7.38'},
        targets=['knowledge=http://k:8000', 'retrieval=http://r:8000', 'chat=http://c:3000'],
        answers={
            'http://k:8000/ready': (200, {'status': 'ready', 'version': '0.7.38'}),
            'http://k:8000/workers': (200, {'status': 'ok', 'workers': 1, 'versions': {'kw-1': 'v0.7.38'}}),
            'http://r:8000/health': (200, {'status': 'ok', 'version': 'v0.7.38'}),
            'http://c:3000/': (200, None),
        },
        revision='0075_mcp_client_certificates', head='0075_mcp_client_certificates',
        query='&frontend_version=0.7.38',
    )
    assert versions['expected'] == '0.7.38'
    assert versions['mismatch'] is False
    # Components without a JSON health route (chat) get no version row.
    assert _states(versions) == {
        ('ingest-backend', None): ('0.7.38', 'ok'),
        ('ingest-frontend', None): ('0.7.38', 'ok'),
        ('ingest-worker', 'worker-a'): ('0.7.38', 'ok'),
        ('knowledge', None): ('0.7.38', 'ok'),
        ('knowledge-worker', 'kw-1'): ('0.7.38', 'ok'),
        ('retrieval', None): ('0.7.38', 'ok'),
    }
    assert versions['database'] == {
        'revision': '0075_mcp_client_certificates', 'head': '0075_mcp_client_certificates', 'state': 'ok',
    }


def test_versions_backend_behind_worker_and_frontend(monkeypatch):
    # The incident: backend one release behind, its database without the worker's migration.
    versions = _versions(
        monkeypatch, backend='0.7.37', workers={'worker-a': '0.7.38', 'worker-b': '0.7.38'},
        revision='0071_x', head='0071_x', query='&frontend_version=0.7.38',
    )
    assert versions['expected'] == '0.7.38'
    assert versions['mismatch'] is True
    states = _states(versions)
    assert states[('ingest-backend', None)] == ('0.7.37', 'outdated')
    assert states[('ingest-frontend', None)] == ('0.7.38', 'ok')
    assert states[('ingest-worker', 'worker-a')] == ('0.7.38', 'ok')
    assert versions['database']['state'] == 'ok'


def test_versions_dev_builds_are_never_a_mismatch(monkeypatch):
    versions = _versions(monkeypatch, backend='dev', workers={'worker-a': 'dev', 'worker-b': None})
    assert versions['expected'] is None
    assert versions['mismatch'] is False
    assert _states(versions) == {
        ('ingest-backend', None): ('dev', 'dev'),
        ('ingest-frontend', None): (None, 'unknown'),
        ('ingest-worker', 'worker-a'): ('dev', 'dev'),
        # Alive without a version, but no release to be behind of.
        ('ingest-worker', 'worker-b'): (None, 'unknown'),
    }
    assert versions['database'] == {'revision': None, 'head': None, 'state': 'unknown'}

    # A dev build next to releases is listed, not counted.
    system_status.clear_cache()
    versions = _versions(monkeypatch, backend='0.7.38', workers={'worker-a': 'dev'})
    assert versions['mismatch'] is False
    assert _states(versions)[('ingest-worker', 'worker-a')] == ('dev', 'dev')


def test_versions_prerelease_sorts_below_its_release(monkeypatch):
    versions = _versions(monkeypatch, backend='0.7.39-rc.1', workers={'worker-a': '0.7.39'})
    assert versions['expected'] == '0.7.39'
    assert _states(versions)[('ingest-backend', None)] == ('0.7.39-rc.1', 'outdated')
    assert versions['mismatch'] is True


def test_versions_silent_but_reachable_is_outdated_and_down_is_unknown(monkeypatch):
    versions = _versions(
        monkeypatch,
        workers={'worker-a': '0.7.38', 'worker-old': None},
        targets=['knowledge=http://k:8000', 'retrieval=http://r:8000', 'api=http://a:8000', 'tools=http://t:8000'],
        answers={
            'http://k:8000/ready': (200, {'status': 'ready', 'version': '0.7.38'}),
            # A Knowledge predating version reporting, with live workers.
            'http://k:8000/workers': (200, {'status': 'ok', 'workers': 2}),
            'http://r:8000/health': (200, {'status': 'ok'}),
            'http://a:8000/health': httpx.ConnectError('refused'),
            'http://t:8000/health': (503, {'status': 'unavailable', 'version': '0.7.37'}),
        },
    )
    states = _states(versions)
    assert states[('ingest-worker', 'worker-old')] == (None, 'outdated')
    assert states[('knowledge-worker', None)] == (None, 'outdated')
    assert states[('retrieval', None)] == (None, 'outdated')
    assert states[('api', None)] == (None, 'unknown')
    # A reported version counts even when the service is unhealthy.
    assert states[('tools', None)] == ('0.7.37', 'outdated')
    assert versions['mismatch'] is True


def test_versions_without_any_worker_answer(monkeypatch):
    versions = _versions(
        monkeypatch,
        targets=['knowledge=http://k:8000'],
        answers={
            'http://k:8000/ready': (200, {'status': 'ready', 'version': '0.7.38'}),
            'http://k:8000/workers': (503, {'status': 'error', 'workers': 0, 'versions': {}}),
        },
    )
    states = _states(versions)
    assert states[('ingest-worker', None)] == (None, 'unknown')
    assert states[('knowledge-worker', None)] == (None, 'unknown')
    assert versions['mismatch'] is False


def test_frontend_version_param(monkeypatch):
    versions = _versions(monkeypatch, query='&frontend_version=0.7.38')
    assert _states(versions)[('ingest-frontend', None)] == ('0.7.38', 'ok')
    system_status.clear_cache()
    versions = _versions(monkeypatch)
    assert _states(versions)[('ingest-frontend', None)] == (None, 'unknown')
    client = _admin_client()
    for bad in ('0.7.38;drop', '0.7.38 ', 'x' * 65, ''):
        response = client.get('/api/v1/auth/admin/system-status', params={'frontend_version': bad})
        assert response.status_code == 422, bad


def test_frontend_version_is_per_request_and_not_cached(monkeypatch):
    _versions(monkeypatch, query='&frontend_version=0.7.37')
    client = _admin_client()
    second = client.get('/api/v1/auth/admin/system-status', params={'frontend_version': '0.7.38'}).json()
    assert _states(second['versions'])[('ingest-frontend', None)] == ('0.7.38', 'ok')
    assert _states(second['versions'])[('ingest-backend', None)] == ('0.7.38', 'ok')
    third = client.get('/api/v1/auth/admin/system-status').json()
    assert _states(third['versions'])[('ingest-frontend', None)] == (None, 'unknown')
    assert 'versions' not in system_status._cached[1]


def test_database_versions_and_pending_migration(monkeypatch):
    versions = _versions(monkeypatch, revision='0071_old', head='0072_new')
    assert versions['database'] == {'revision': '0071_old', 'head': '0072_new', 'state': 'pending'}
    assert versions['mismatch'] is True

    check = system_status._database_version
    assert check('0073_newer', '0072_new')['state'] == 'ahead'
    assert check('0072_other', '0072_new')['state'] == 'ahead'
    assert check('0072_new', '0072_new')['state'] == 'ok'
    assert check(None, '0072_new')['state'] == 'unknown'
    assert check('0072_new', None)['state'] == 'unknown'


def test_worker_versions_from_broadcast(monkeypatch):
    monkeypatch.undo()
    calls = []

    def broadcast(command, reply, timeout):
        calls.append((command, reply, timeout))
        return [
            {'worker-new': {'version': 'v0.7.38'}},
            # A worker predating the command still answers.
            {'worker-old': {'error': "KeyError('weave_version')"}},
            {'worker-dev': {'version': None}},
        ]

    monkeypatch.setattr(system_status.celery_app.control, 'broadcast', broadcast)
    assert system_status._worker_versions() == {'worker-new': '0.7.38', 'worker-old': None, 'worker-dev': None}
    assert calls == [('weave_version', True, 1.0)]


def test_broker_failure_during_version_broadcast_keeps_both_endpoints_up(monkeypatch):
    def broken():
        raise ConnectionError('broker down')

    monkeypatch.setattr(system_status, '_worker_versions', broken)
    monkeypatch.setenv('WEAVE_VERSION', '0.7.39')
    monkeypatch.setattr(settings, 'system_status_targets', [])
    client = _admin_client()
    response = client.get('/api/v1/auth/admin/system-status?refresh=true')
    assert response.status_code == 200, response.text
    assert _states(response.json()['versions'])[('ingest-worker', None)] == (None, 'unknown')
    assert client.get('/api/v1/system-status').status_code == 200


def test_database_down_skips_the_revision_read(monkeypatch):
    def down(db):
        raise RuntimeError('database gone')

    def unexpected(db):
        raise AssertionError('no revision read while the database check fails')

    monkeypatch.setattr(system_status, '_database_check', down)
    monkeypatch.setattr(system_status, '_current_alembic_revision', unexpected)
    monkeypatch.setattr(system_status, 'code_db_head', lambda: '0075_mcp_client_certificates')
    monkeypatch.setattr(settings, 'system_status_targets', [])
    response = _admin_client().get('/api/v1/auth/admin/system-status?refresh=true')
    assert response.status_code == 200, response.text
    assert response.json()['versions']['database'] == {
        'revision': None, 'head': '0075_mcp_client_certificates', 'state': 'unknown',
    }
