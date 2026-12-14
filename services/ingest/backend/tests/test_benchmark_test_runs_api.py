"""Contract of the admin benchmark test run (app/api/benchmark_test_runs.py).

The settings are implemented; the run routes already carry their final
paths, parameters and response models but answer 501 until the backend
of the test run lands.
"""

import logging
import uuid

import pytest

from app.main import app
from app.models.models import RuntimeSetting, UserRole
from app.services import benchmark_test_runs, paddle_service
from app.services.security import rate_limiter
from conftest import TestingSessionLocal, client, create_test_user, login_as

URL = '/api/v1/admin/benchmark/test-runs'
DEFAULTS = {'enabled': False, 'max_jobs_per_run': 120, 'daily_job_quota': 240}
BOUNDS = {'max_jobs_per_run': {'min': 1, 'max': 500}, 'daily_job_quota': {'min': 1, 'max': 2880}}
STUBS = (
    ('get', '/preflight', {}),
    ('get', '/runs', {}),
    ('post', '/runs', {'data': {'profile_ids': ['ppocrv6_tiny'], 'repetitions': '1', 'use_test_set': 'true'}}),
    ('post', '/runs', {
        'data': {'profile_ids': ['ppocrv6_tiny', 'ppocrv6_small'], 'use_test_set': 'false'},
        'files': [('files', ('a.pdf', b'%PDF-1.4', 'application/pdf')), ('files', ('b.png', b'png', 'image/png'))],
    }),
    ('post', '/runs/some-run/cancel', {}),
)


@pytest.fixture(autouse=True)
def _clean():
    rate_limiter.reset()
    with TestingSessionLocal() as db:
        db.query(RuntimeSetting).filter(RuntimeSetting.key == benchmark_test_runs.SETTINGS_KEY).delete()
        db.commit()
    yield
    rate_limiter.reset()


def _admin(name='testrun-admin'):
    # Users outlive a test; parametrized tests log in again with a fresh one.
    name = f'{name}-{uuid.uuid4().hex[:8]}'
    create_test_user(username=name, email=f'{name}@example.com', role=UserRole.ADMIN)
    return login_as(name)


def _store(value):
    with TestingSessionLocal() as db:
        db.add(RuntimeSetting(key=benchmark_test_runs.SETTINGS_KEY, value=value))
        db.commit()


def test_only_admins_reach_any_route():
    user = create_test_user(username='testrun-user', email='testrun-user@example.com')
    bot_admin = create_test_user(username='testrun-bots', email='testrun-bots@example.com', role=UserRole.BOT_ADMIN)
    routes = [('get', '/settings', {}), ('put', '/settings', {'json': {**DEFAULTS, 'enabled': True}}), *STUBS]
    for who in (user, bot_admin):
        session = login_as(who.username)
        for method, path, kwargs in routes:
            assert getattr(session, method)(f'{URL}{path}', **kwargs).status_code == 403, (who.username, path)
    for method, path, kwargs in routes:
        assert getattr(client, method)(f'{URL}{path}', **kwargs).status_code == 401, path


def test_settings_default_to_off_until_an_admin_saves_them():
    body = _admin().get(f'{URL}/settings').json()
    assert body == {**DEFAULTS, 'bounds': BOUNDS, 'updated_at': None}


def test_saved_settings_live_in_runtime_settings_and_are_audited(caplog):
    session = _admin('testrun-saver')
    wanted = {'enabled': True, 'max_jobs_per_run': 60, 'daily_job_quota': 300}
    with caplog.at_level(logging.INFO, logger='app.audit'):
        response = session.put(f'{URL}/settings', json=wanted)
    assert response.status_code == 200, response.text
    body = response.json()
    assert {key: body[key] for key in wanted} == wanted
    assert body['bounds'] == BOUNDS and body['updated_at'] is not None
    with TestingSessionLocal() as db:
        assert db.get(RuntimeSetting, 'benchmark_test_runs').value == wanted
    assert session.get(f'{URL}/settings').json() == body
    lines = [record.getMessage() for record in caplog.records if record.name == 'app.audit']
    assert len(lines) == 1
    assert lines[0].startswith('benchmark_test_run_audit action=settings outcome=ok ')
    assert 'username=testrun-saver-' in lines[0] and 'enabled=True' in lines[0] and 'max_jobs_per_run=60' in lines[0]


@pytest.mark.parametrize('change', [
    {'max_jobs_per_run': 0}, {'max_jobs_per_run': 501}, {'daily_job_quota': 0}, {'daily_job_quota': 2881},
    {'enabled': 'vielleicht'}, {'max_jobs_per_run': 1.5},
    # Only strict mode refuses these.
    {'enabled': 'true'}, {'enabled': 1}, {'max_jobs_per_run': '60'}, {'max_jobs_per_run': 60.0},
    {'daily_job_quota': True},
])
def test_settings_out_of_bounds_are_refused(change):
    session = _admin('testrun-bounds')
    response = session.put(f'{URL}/settings', json={**DEFAULTS, **change})
    assert response.status_code == 422
    with TestingSessionLocal() as db:
        assert db.get(RuntimeSetting, 'benchmark_test_runs') is None


def test_saving_again_moves_updated_at_and_a_lost_first_insert_still_saves(monkeypatch):
    session = _admin('testrun-resave')
    first = session.put(f'{URL}/settings', json=DEFAULTS).json()
    second = session.put(f'{URL}/settings', json=DEFAULTS).json()
    assert second['updated_at'] > first['updated_at']

    # Another request inserted the row between our read and our commit.
    real_row = benchmark_test_runs.settings_row
    calls = []

    def stale_first_read(db):
        calls.append(1)
        return None if len(calls) == 1 else real_row(db)

    monkeypatch.setattr(benchmark_test_runs, 'settings_row', stale_first_read)
    wanted = {'enabled': True, 'max_jobs_per_run': 7, 'daily_job_quota': 9}
    response = session.put(f'{URL}/settings', json=wanted)
    assert response.status_code == 200, response.text
    with TestingSessionLocal() as db:
        assert db.get(RuntimeSetting, 'benchmark_test_runs').value == wanted


def test_settings_need_every_field():
    session = _admin('testrun-partial')
    assert session.put(f'{URL}/settings', json={'enabled': True}).status_code == 422


def test_daily_quota_must_cover_one_full_run():
    session = _admin('testrun-cross')
    response = session.put(f'{URL}/settings', json={'enabled': True, 'max_jobs_per_run': 200, 'daily_job_quota': 199})
    assert response.status_code == 422
    assert response.json()['detail'] == (
        'Das Tageskontingent muss mindestens so groß sein wie die Höchstzahl je Testlauf.'
    )
    equal = session.put(f'{URL}/settings', json={'enabled': True, 'max_jobs_per_run': 200, 'daily_job_quota': 200})
    assert equal.status_code == 200, equal.text


def test_settings_are_saved_only_from_our_own_origin():
    session = _admin('testrun-origin')
    response = session.put(f'{URL}/settings', json=DEFAULTS, headers={'Origin': 'https://evil.example'})
    assert response.status_code == 403
    with TestingSessionLocal() as db:
        assert db.get(RuntimeSetting, 'benchmark_test_runs') is None


@pytest.mark.parametrize('stored, expected', [
    ('kaputt', DEFAULTS),
    ({}, DEFAULTS),
    ({'enabled': 'true', 'max_jobs_per_run': 'viele', 'daily_job_quota': None}, DEFAULTS),
    ({'enabled': True, 'max_jobs_per_run': 0, 'daily_job_quota': 99999}, {**DEFAULTS, 'enabled': True}),
    ({'enabled': True, 'max_jobs_per_run': True, 'daily_job_quota': 5.0}, {**DEFAULTS, 'enabled': True}),
    # A pair that breaks the cross rule raises the quota to one full run.
    ({'enabled': True, 'max_jobs_per_run': 300, 'daily_job_quota': 100},
     {'enabled': True, 'max_jobs_per_run': 300, 'daily_job_quota': 300}),
])
def test_a_malformed_stored_value_reads_safely(stored, expected):
    _store(stored)
    with TestingSessionLocal() as db:
        assert benchmark_test_runs.load_settings(db) == expected
    body = _admin('testrun-malformed').get(f'{URL}/settings').json()
    assert {key: body[key] for key in expected} == expected
    assert body['updated_at'] is not None


@pytest.mark.parametrize('method, path, kwargs', STUBS)
def test_run_routes_answer_501_until_the_backend_lands(method, path, kwargs):
    response = getattr(_admin('testrun-stub'), method)(f'{URL}{path}', **kwargs)
    assert response.status_code == 501
    assert response.json()['detail'] == 'Testläufe sind in dieser Version noch nicht verfügbar.'


def test_start_form_is_validated_before_the_route_runs():
    session = _admin('testrun-form')
    assert session.post(f'{URL}/runs', data={'repetitions': '1'}).status_code == 422
    for repetitions in ('0', '51'):
        data = {'profile_ids': ['ppocrv6_tiny'], 'repetitions': repetitions}
        assert session.post(f'{URL}/runs', data=data).status_code == 422


def test_the_profile_allowlist_holds_only_static_cpu_profiles_in_capability_order():
    offered = [option['value'] for option in paddle_service.get_paddle_capabilities()['profiles']]
    assert benchmark_test_runs.PROFILE_ALLOWLIST == tuple(
        value for value in offered if value.startswith('ppocrv6_')
    )
    assert len(benchmark_test_runs.PROFILE_ALLOWLIST) == 6


def test_openapi_lists_the_contract():
    paths = app.openapi()['paths']
    assert set(paths[f'{URL}/settings']) == {'get', 'put'}
    assert set(paths[f'{URL}/preflight']) == {'get'}
    assert set(paths[f'{URL}/runs']) == {'get', 'post'}
    assert set(paths[f'{URL}/runs/{{run_id}}/cancel']) == {'post'}
    assert paths[f'{URL}/runs']['post']['responses'].keys() >= {'201'}
    start = paths[f'{URL}/runs']['post']['requestBody']['content']
    assert 'multipart/form-data' in start

