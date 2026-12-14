"""GET /api/v1/admin/gates and POST /api/v1/admin/gates/{id}/measure (app/api/gates.py).

The suite runs on SQLite, where the gate SQL (PostgreSQL) is not run: a
measurement answers "unsupported". The queries themselves run in
test_gates_postgres.py.
"""

import json
from datetime import datetime

import pytest
import redis as redis_lib

from app.models.models import UserRole
from app.services import gate_catalog, gate_measurements, security
from app.services.security import rate_limiter
from conftest import BROWSER_HEADERS, TestingSessionLocal, create_test_user, login_as

URL = '/api/v1/admin/gates'


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    # The suite's own database, whatever DATABASE_URL the shell exported.
    monkeypatch.setattr(gate_measurements, '_session_factory', TestingSessionLocal)
    rate_limiter.reset()
    client = security._rate_limit_redis()
    keys = [gate_measurements.cache_key(gate.id) for gate in gate_catalog.GATES]
    client.delete(*keys)
    yield client
    client.delete(*keys)
    rate_limiter.reset()


def _admin(name='gates-admin'):
    create_test_user(username=name, email=f'{name}@example.com', role=UserRole.ADMIN)
    return login_as(name)


def test_only_admins_see_and_measure_gates():
    user = create_test_user(username='gates-user', email='gates-user@example.com')
    client = login_as(user.username)
    assert client.get(URL).status_code == 403
    assert client.post(f'{URL}/bulk_vs_bulk/measure', headers=BROWSER_HEADERS).status_code == 403


def test_lists_the_catalog_in_order_with_cached_results(_clean):
    stored = {'gate_id': 'bulk_vs_bulk', 'status': 'triggered', 'values': {'warten_p95_min': 41.0},
              'rows': [[{'kleine_auftraege': 3, 'warten_p95_min': 41.0}]], 'measured_at': '2026-12-14T10:00:00+00:00',
              'duration_ms': 12, 'detail': None}
    _clean.set(gate_measurements.cache_key('bulk_vs_bulk'), json.dumps(stored))
    body = _admin().get(URL).json()
    assert [gate['id'] for gate in body['gates']] == [gate.id for gate in gate_catalog.GATES]
    gates = {gate['id']: gate for gate in body['gates']}
    result = gates['bulk_vs_bulk']['result']
    assert datetime.fromisoformat(result.pop('measured_at').replace('Z', '+00:00')) == datetime.fromisoformat(
        stored.pop('measured_at'))
    assert result == stored
    assert gates['bulk_vs_bulk']['plan'] == ['P5-13'] and gates['bulk_vs_bulk']['measurable'] is True
    assert gates['embedding_errors'] == {
        'id': 'embedding_errors', 'group': 'chat', 'plan': ['P5-09', 'P5-18'], 'kind': 'command',
        'section': '`embedding_error` und `rerank_error`', 'measurable': False, 'result': None,
    }
    assert gates['queue_age']['kind'] == 'sampler' and gates['queue_age']['measurable'] is False
    assert body['statement_timeout_ms'] == gate_measurements.statement_timeout_ms()


def test_measuring_on_sqlite_answers_unsupported_and_caches_nothing(_clean):
    client = _admin('gates-sqlite')
    response = client.post(f'{URL}/bulk_vs_bulk/measure', headers=BROWSER_HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'unsupported'
    assert _clean.get(gate_measurements.cache_key('bulk_vs_bulk')) is None


def test_unknown_and_unmeasurable_gates(_clean):
    client = _admin('gates-unknown')
    assert client.post(f'{URL}/nope/measure', headers=BROWSER_HEADERS).status_code == 404
    response = client.post(f'{URL}/embedding_errors/measure', headers=BROWSER_HEADERS)
    assert response.status_code == 409
    assert 'betrieb.md' in response.json()['detail']


def test_measure_needs_the_origin_of_the_portal(_clean):
    client = _admin('gates-origin')
    assert client.post(f'{URL}/bulk_vs_bulk/measure', headers={'Origin': 'https://evil.example'}).status_code == 403


def test_measurements_are_rate_limited(_clean, monkeypatch):
    monkeypatch.setattr(gate_measurements, 'measure', lambda gate_id: {
        'gate_id': gate_id, 'status': 'ok', 'values': {}, 'rows': [], 'measured_at': '2026-12-14T10:00:00+00:00',
        'duration_ms': 1})
    client = _admin('gates-rate')
    codes = [client.post(f'{URL}/bulk_vs_bulk/measure', headers=BROWSER_HEADERS).status_code
             for _ in range(gate_measurements.MEASURE_PER_MINUTE + 1)]
    assert codes[:-1] == [200] * gate_measurements.MEASURE_PER_MINUTE and codes[-1] == 429


def test_a_broken_cache_leaves_the_list_readable(_clean, monkeypatch):
    def broken(*args, **kwargs):
        raise redis_lib.ConnectionError('redis gone')

    monkeypatch.setattr(_clean, 'mget', broken)
    response = _admin('gates-redis').get(URL)
    assert response.status_code == 200
    assert all(gate['result'] is None for gate in response.json()['gates'])


def test_an_unreadable_cache_entry_hides_only_its_own_gate(_clean):
    good = {'gate_id': 'fallback_share', 'status': 'ok', 'values': {}, 'rows': [],
            'measured_at': '2026-12-14T10:00:00+00:00', 'duration_ms': 3, 'detail': None}
    _clean.set(gate_measurements.cache_key('fallback_share'), json.dumps(good))
    _clean.set(gate_measurements.cache_key('bulk_vs_bulk'), json.dumps({'gate_id': 'bulk_vs_bulk'}))
    _clean.set(gate_measurements.cache_key('vl_share'), '[1, 2]')
    _clean.set(gate_measurements.cache_key('losses'), 'not json')
    response = _admin('gates-stale').get(URL)
    assert response.status_code == 200
    gates = {gate['id']: gate['result'] for gate in response.json()['gates']}
    assert gates['bulk_vs_bulk'] is None and gates['vl_share'] is None and gates['losses'] is None
    assert gates['fallback_share']['status'] == 'ok'


class _PostgresLikeSession:
    """Looks like PostgreSQL to measure() and fails the way the test needs."""

    def __init__(self, error):
        self.error = error

    def get_bind(self):
        return type('Bind', (), {'dialect': type('Dialect', (), {'name': 'postgresql'})()})()

    def execute(self, *args, **kwargs):
        raise self.error

    def rollback(self):
        pass

    def close(self):
        pass


def test_a_pool_timeout_is_a_result_not_a_500(_clean, monkeypatch):
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    monkeypatch.setattr(gate_measurements, '_session_factory', lambda: _PostgresLikeSession(PoolTimeout('pool exhausted')))
    response = _admin('gates-pool').post(f'{URL}/bulk_vs_bulk/measure', headers=BROWSER_HEADERS)
    assert response.status_code == 200
    assert (response.json()['status'], response.json()['detail']) == ('error', 'TimeoutError')


def test_an_evaluation_bug_is_a_result_not_a_500(_clean, monkeypatch):
    class _Rows:
        def mappings(self):
            return [{'kleine_auftraege': 'three', 'warten_p95_min': 1.0}]

    class _Session(_PostgresLikeSession):
        def execute(self, statement, *args, **kwargs):
            return type('Scalar', (), {'scalar': lambda self: True})() if 'advisory' in str(statement) else _Rows()

    monkeypatch.setattr(gate_measurements, '_session_factory', lambda: _Session(None))
    response = _admin('gates-eval').post(f'{URL}/bulk_vs_bulk/measure', headers=BROWSER_HEADERS)
    assert response.status_code == 200
    assert (response.json()['status'], response.json()['detail']) == ('error', 'ValueError')
