"""API connections (kind 'api') at the HTTP surface: create/update with
api_config and kind-bound auth types, the connection test, the preview,
the presets, runs with scope 'api' (server-derived scope value, options.api
required and secret-free), sync PATCH rules and the options round trip --
and the credential is never echoed anywhere."""

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api import import_routes
from app.core.config import settings
from app.main import app
from app.models.models import ImportAuthType, ImportRun, ImportSource, ImportSync, Job, UserRole
from app.schemas.import_ import ApiEndpointConfig
from app.services import api_presets, api_source, security
from app.services.security import rate_limiter
from tests.conftest import BROWSER_HEADERS, TestingSessionLocal, add_legacy_collection, create_test_user, login_as
from tests.test_api_source_client import FakeFetch, json_response

BASE = 'https://kb.example.com/sabio-web/services'


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    rate_limiter.reset()
    yield


@pytest.fixture()
def sent(monkeypatch):
    captured: list[tuple[str, list]] = []
    monkeypatch.setattr(import_routes.celery_app, 'send_task', lambda name, args=None, **kw: captured.append((name, list(args or []))))
    return captured


@pytest.fixture()
def fetch(monkeypatch):
    fake = FakeFetch()
    monkeypatch.setattr(api_source, 'safe_fetch', fake)
    return fake


def _db():
    return TestingSessionLocal()


def _user(prefix: str, **kwargs):
    suffix = uuid.uuid4().hex[:8]
    return create_test_user(username=f'{prefix}-{suffix}', email=f'{prefix}-{suffix}@example.com', **kwargs)


def _collection(owner_id: str):
    with _db() as db:
        collection = add_legacy_collection(db, owner_id=owner_id, slug=f'api-{uuid.uuid4().hex[:8]}', name='API space')
        db.commit()
        return collection.id


def _preset():
    return api_presets.get_preset('serviceware_knowledge')


def _api_source(client, *, tested=True, auth_type='api_key', credential='KEY-SECRET-1', api_config=None, **extra):
    resp = client.post('/api/v1/import/sources', json={
        'name': 'Knowledge', 'kind': 'api', 'base_url': BASE, 'auth_type': auth_type, 'credential': credential,
        'api_config': api_config if api_config is not None else _preset()['connection'], **extra,
    })
    assert resp.status_code == 201, resp.text
    source = resp.json()
    if tested:
        with _db() as db:
            row = db.get(ImportSource, source['id'])
            row.server_kind = 'api'
            db.commit()
    return source


def _endpoint(**overrides):
    endpoint = _preset()['endpoint']
    endpoint.update(overrides)
    return endpoint


def _run_body(source_id, collection_id, endpoint=None, **options):
    endpoint = endpoint or _endpoint()
    return {
        'source_id': source_id,
        'scope': {'type': 'api', 'value': f"{endpoint['list']['request']['method']} {endpoint['list']['request']['path']}"},
        'options': {'collection_id': collection_id, 'api': endpoint, 'ocr_attachments': False, 'auto_release': False, **options},
        'sync': {'enabled': True, 'interval_seconds': 900},
    }


def _finish_runs(user_id):
    with _db() as db:
        for run in db.scalars(select(ImportRun).where(ImportRun.owner_id == user_id)).all():
            run.status = 'finished'
        db.commit()


# --- connections ----------------------------------------------------------------------------

def test_create_api_source_stores_config_and_never_echoes_the_credential():
    user = _user('api-src')
    client = login_as(user.username)
    source = _api_source(client, tested=False)
    assert source['kind'] == 'api' and source['auth_type'] == 'api_key' and source['has_credential'] is True
    assert source['auth_username'] == ''
    assert source['api_config']['preset'] == 'serviceware_knowledge'
    assert source['api_config']['api_key'] == {'location': 'header', 'name': 'sabio-auth-token', 'prefix': ''}
    assert 'KEY-SECRET-1' not in json.dumps(source) and 'credential' not in source
    listed = client.get('/api/v1/import/sources').json()['items']
    assert 'KEY-SECRET-1' not in json.dumps(listed)
    with _db() as db:
        row = db.get(ImportSource, source['id'])
        assert security.decrypt_import_credential(row.credential_encrypted) == 'KEY-SECRET-1'
        assert row.api_config['test_request']['path'] == '/text/search'


def test_api_config_is_required_for_api_and_refused_elsewhere():
    client = login_as(_user('api-cfg').username)
    base = {'name': 'x', 'kind': 'api', 'base_url': BASE, 'auth_type': 'api_key', 'credential': 'k'}
    resp = client.post('/api/v1/import/sources', json=base)
    assert resp.status_code == 422 and 'api_config is required' in resp.json()['detail']
    # The auth type needs its own sub-configuration.
    resp = client.post('/api/v1/import/sources', json={**base, 'api_config': {'preset': None}})
    assert resp.status_code == 422 and 'api_config.api_key' in resp.json()['detail']
    resp = client.post('/api/v1/import/sources', json={**base, 'auth_type': 'oauth2_client', 'auth_username': 'cid', 'api_config': {'api_key': {}}})
    assert resp.status_code == 422 and 'api_config.oauth2' in resp.json()['detail']
    # token_login and oauth2_client need a username (client id).
    resp = client.post('/api/v1/import/sources', json={**base, 'auth_type': 'token_login', 'api_config': _preset()['connection']})
    assert resp.status_code == 422 and 'auth_username' in resp.json()['detail']
    resp = client.post('/api/v1/import/sources', json={**base, 'auth_type': 'oauth2_client', 'api_config': {'oauth2': {'token_url': 'https://sso.example.com/token'}}})
    assert resp.status_code == 422
    # OAuth token URLs must be https.
    resp = client.post('/api/v1/import/sources', json={**base, 'auth_type': 'oauth2_client', 'auth_username': 'cid', 'api_config': {'oauth2': {'token_url': 'http://sso.example.com/token'}}})
    assert resp.status_code == 422
    resp = client.post('/api/v1/import/sources', json={**base, 'auth_type': 'oauth2_client', 'auth_username': 'cid', 'api_config': {'oauth2': {'token_url': 'https://sso.example.com/token'}}})
    assert resp.status_code == 201 and resp.json()['auth_username'] == 'cid'
    # A Confluence scheme is refused; api_config never applies to other kinds.
    resp = client.post('/api/v1/import/sources', json={**base, 'auth_type': 'pat_bearer', 'api_config': {}})
    assert resp.status_code == 422 and 'not supported for api' in resp.json()['detail']
    resp = client.post('/api/v1/import/sources', json={'name': 'w', 'kind': 'website', 'base_url': 'https://w.example.com', 'auth_type': 'none', 'api_config': {}})
    assert resp.status_code == 422 and 'API connections only' in resp.json()['detail']


@pytest.mark.parametrize('credential', ['ab\x01cd', 'schlüssel€', 'a\nb'])
def test_credentials_with_control_or_non_latin1_characters_are_refused_without_echo(credential):
    client = login_as(_user('api-ctl').username)
    resp = client.post('/api/v1/import/sources', json={
        'name': 'x', 'kind': 'api', 'base_url': BASE, 'auth_type': 'api_key', 'credential': credential, 'api_config': _preset()['connection'],
    })
    assert resp.status_code == 422
    assert credential not in resp.text
    # Surrounding whitespace is simply stripped.
    source = _api_source(client, credential='  KEY-2 \n', tested=False)
    with _db() as db:
        assert security.decrypt_import_credential(db.get(ImportSource, source['id']).credential_encrypted) == 'KEY-2'
    resp = client.patch(f"/api/v1/import/sources/{source['id']}", json={'credential': 'x\x00y'})
    assert resp.status_code == 422 and 'x\x00y' not in resp.text


def test_every_auth_type_fits_the_widened_column():
    assert all(len(item.value) <= 32 for item in ImportAuthType)
    assert ImportSource.__table__.c.auth_type.type.length == 32


def test_update_api_source_resets_validation_and_rechecks_the_config():
    client = login_as(_user('api-upd').username)
    source = _api_source(client)
    # Switching to token_login keeps the preset's login config, needs a username.
    resp = client.patch(f"/api/v1/import/sources/{source['id']}", json={'auth_type': 'token_login'})
    assert resp.status_code == 422
    resp = client.patch(f"/api/v1/import/sources/{source['id']}", json={'auth_type': 'token_login', 'auth_username': 'alice', 'credential': 'pw'})
    assert resp.status_code == 200 and resp.json()['auth_username'] == 'alice' and resp.json()['server_kind'] == ''
    with _db() as db:
        db.get(ImportSource, source['id']).server_kind = 'api'
        db.commit()
    # A changed api_config invalidates the previous test.
    config = _preset()['connection']
    config['test_request'] = {'method': 'GET', 'path': '/ping'}
    resp = client.patch(f"/api/v1/import/sources/{source['id']}", json={'api_config': config})
    assert resp.status_code == 200 and resp.json()['server_kind'] == '' and resp.json()['api_config']['test_request']['path'] == '/ping'
    # Dropping the sub-configuration the auth type needs is refused.
    config['token_login'] = None
    resp = client.patch(f"/api/v1/import/sources/{source['id']}", json={'api_config': config})
    assert resp.status_code == 422
    website = client.post('/api/v1/import/sources', json={'name': 'w', 'kind': 'website', 'base_url': 'https://w.example.com', 'auth_type': 'none'}).json()
    resp = client.patch(f"/api/v1/import/sources/{website['id']}", json={'api_config': config})
    assert resp.status_code == 422


def test_credential_material_in_api_config_is_refused_on_create_and_update():
    client = login_as(_user('api-secret-cfg').username)
    with_header = _preset()['connection']
    with_header['test_request'] = {'method': 'GET', 'path': '/ping', 'headers': {'X-Api-Key': 'leaked'}}
    for headers in ({'Authorization': 'Bearer leaked'}, {'X-Api-Key': 'leaked'}, {'Set-Cookie': 'sid=1'}):
        with_header['test_request']['headers'] = headers
        resp = client.post('/api/v1/import/sources', json={
            'name': 'k', 'kind': 'api', 'base_url': BASE, 'auth_type': 'api_key', 'credential': 'KEY', 'api_config': with_header,
        })
        assert resp.status_code == 422, headers
    source = _api_source(client)
    with_query = _preset()['connection']
    with_query['test_request'] = {'method': 'GET', 'path': '/ping', 'query': {'access_token': 'leaked'}}
    assert client.patch(f"/api/v1/import/sources/{source['id']}", json={'api_config': with_query}).status_code == 422
    with_query['test_request'] = {'method': 'GET', 'path': '/ping?api_key=leaked'}
    assert client.patch(f"/api/v1/import/sources/{source['id']}", json={'api_config': with_query}).status_code == 422
    # The login request names the slots its placeholders fill (the preset's
    # {'login': '{username}', 'key': '{password}'}), but no literal secret.
    login = _preset()['connection']
    login['token_login']['request'] = {'method': 'GET', 'path': '/login', 'query': {'user': '{username}', 'password': '{password}'}}
    resp = client.patch(f"/api/v1/import/sources/{source['id']}", json={
        'api_config': login, 'auth_type': 'token_login', 'auth_username': 'alice', 'credential': 'pw',
    })
    assert resp.status_code == 200, resp.text
    login['token_login']['request']['query']['password'] = 'hunter2'
    assert client.patch(f"/api/v1/import/sources/{source['id']}", json={'api_config': login}).status_code == 422
    with _db() as db:
        assert db.get(ImportSource, source['id']).api_config['token_login']['request']['query']['password'] == '{password}'


def test_private_target_for_api_is_admin_only_and_bound_to_the_token_url():
    admin = _user('api-admin', role=UserRole.ADMIN)
    owner = _user('api-owner')
    owner_client = login_as(owner.username)
    resp = owner_client.post('/api/v1/import/sources', json={
        'name': 'x', 'kind': 'api', 'base_url': 'https://kb.corp', 'auth_type': 'none', 'api_config': {}, 'allow_private_target': True,
    })
    assert resp.status_code == 403
    source = _api_source(
        owner_client, tested=False, auth_type='oauth2_client', credential='secret', auth_username='cid',
        api_config={'oauth2': {'token_url': 'https://kb.corp/token'}},
    )
    with _db() as db:
        row = db.get(ImportSource, source['id'])
        row.allow_private_target = True  # released by an admin
        row.base_url = 'https://kb.corp'
        db.commit()
        assert import_routes._private_hosts_for(row) == frozenset({'kb.corp:443'})
    # The client secret was issued for the old token URL: it never follows
    # a retargeted one unless re-entered.
    retarget = {'api_config': {'oauth2': {'token_url': 'https://kb.corp:8443/token'}}}
    resp = owner_client.patch(f"/api/v1/import/sources/{source['id']}", json=retarget)
    assert resp.status_code == 422 and 'credential' in resp.json()['detail']
    with _db() as db:
        row = db.get(ImportSource, source['id'])
        assert row.api_config['oauth2']['token_url'] == 'https://kb.corp/token'
        assert security.decrypt_import_credential(row.credential_encrypted) == 'secret'
    # An owner retargeting the token URL loses the release.
    resp = owner_client.patch(f"/api/v1/import/sources/{source['id']}", json={**retarget, 'credential': 'new-secret'})
    assert resp.status_code == 200 and resp.json()['allow_private_target'] is False
    admin_client = login_as(admin.username)
    resp = admin_client.post('/api/v1/import/sources', json={
        'name': 'x', 'kind': 'api', 'base_url': 'https://kb.corp', 'auth_type': 'none', 'api_config': {}, 'allow_private_target': True,
    })
    assert resp.status_code == 201 and resp.json()['allow_private_target'] is True


def test_connection_test_authenticates_and_runs_the_test_request(fetch):
    client = login_as(_user('api-test').username)
    source = _api_source(client, tested=False)
    fetch.routes[('POST', f'{BASE}/text/search')] = json_response({'success': True, 'data': {'total': 3, 'result': [{'id': 'T1'}]}})
    resp = client.post(f"/api/v1/import/sources/{source['id']}/test")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {'ok': True, 'detail': 'Verbunden (HTTP 200)', 'server_kind': 'api', 'code': None}
    call = fetch.calls[0]
    assert call['headers']['sabio-auth-token'] == 'KEY-SECRET-1'
    assert json.loads(call['body'])['limit'] == 1
    with _db() as db:
        row = db.get(ImportSource, source['id'])
        assert row.server_kind == 'api' and row.last_validated_at is not None

    other = _api_source(client, tested=False)
    fetch.routes[('POST', f'{BASE}/text/search')] = json_response({}, status=401)
    resp = client.post(f"/api/v1/import/sources/{other['id']}/test")
    assert resp.json()['ok'] is False and 'Anmeldung abgelehnt (HTTP 401)' in resp.json()['detail']
    assert 'KEY-SECRET-1' not in resp.text


def test_presets_need_a_session_and_validate():
    anonymous = TestClient(app, headers=BROWSER_HEADERS)
    assert anonymous.get('/api/v1/import/api-presets').status_code == 401
    client = login_as(_user('api-presets').username)
    resp = client.get('/api/v1/import/api-presets')
    assert resp.status_code == 200
    items = {item['id']: item for item in resp.json()['items']}
    sabio = items['serviceware_knowledge']
    assert sabio['default_auth_type'] == 'api_key' and 'token_login' in sabio['auth_types']
    assert sabio['connection']['api_key']['name'] == 'sabio-auth-token'
    assert sabio['endpoint']['list']['pagination']['page_size'] == 100
    assert sabio['endpoint']['detail']['skip_statuses'] == [403, 404, 410]
    assert sabio['endpoint']['attachments']['lookup']['filters'][0] == {'path': 'entityType', 'values': ['file']}
    assert items['generic']['endpoint']['detail']['request']['path'] == '/items/{id}'


def test_preview_returns_samples_shares_the_test_cooldown_and_writes_nothing(fetch):
    user = _user('api-prev')
    client = login_as(user.username)
    source = _api_source(client)
    fetch.routes[('POST', f'{BASE}/text/search')] = json_response({'success': True, 'data': {'total': 1234, 'result': [{'id': 'T1', 'title': 'Eins'}, {'id': 'T2', 'title': 'Zwei'}]}})
    fetch.routes[('GET', f'{BASE}/text/T1')] = json_response({'success': True, 'data': {'result': {'title': 'Eins', 'fragments': [{'id': 'F', 'content': '<p>Hallo <a data-sabio-file-id="9">Datei</a></p>', 'tags': ['t']}]}}})
    fetch.routes[('GET', f'{BASE}/text/T2')] = json_response({}, status=403)
    resp = client.post(f"/api/v1/import/sources/{source['id']}/api-preview", json={'api': _endpoint()})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body['ok'] is True and body['total'] == 1234 and body['items_on_first_page'] == 2
    first, second = body['samples']
    assert set(first) == {'id', 'title', 'version', 'source_url', 'markdown', 'metadata', 'tags', 'attachments', 'error'}
    assert first['id'] == 'T1' and first['title'] == 'Eins' and 'Hallo' in first['markdown'] and first['tags'] == ['t']
    assert first['attachments'] == [{'id': '9', 'filename': '', 'media_type': ''}]
    assert second['error'] and 'HTTP 403' in second['error']
    assert json.loads(fetch.calls[0]['body'])['limit'] == 10
    assert 'KEY-SECRET-1' not in resp.text
    with _db() as db:
        assert db.scalar(select(Job.id).where(Job.owner_id == user.id)) is None
    # Same DB cooldown as /test.
    resp = client.post(f"/api/v1/import/sources/{source['id']}/test")
    assert resp.status_code == 429


def test_preview_only_for_api_connections_and_with_a_valid_config():
    client = login_as(_user('api-prev2').username)
    website = client.post('/api/v1/import/sources', json={'name': 'w', 'kind': 'website', 'base_url': 'https://w.example.com', 'auth_type': 'none'}).json()
    resp = client.post(f"/api/v1/import/sources/{website['id']}/api-preview", json={'api': _endpoint()})
    assert resp.status_code == 409
    source = _api_source(client)
    endpoint = _endpoint()
    endpoint.pop('detail')
    resp = client.post(f"/api/v1/import/sources/{source['id']}/api-preview", json={'api': endpoint})
    assert resp.status_code == 422  # detail is required


# --- runs -----------------------------------------------------------------------------------

def test_create_api_run_derives_the_scope_and_persists_options(sent):
    user = _user('api-run')
    client = login_as(user.username)
    source = _api_source(client)
    collection_id = _collection(user.id)
    body = _run_body(source['id'], collection_id)
    resp = client.post('/api/v1/import/runs', json=body)
    assert resp.status_code == 201, resp.text
    run = resp.json()
    assert run['kind'] == 'api' and run['scope_type'] == 'api'
    assert run['scope_value'].startswith('POST /text/search #') and len(run['scope_value'].split('#')[1]) == 12
    assert sent == [('import_confluence', [run['id'], 0])]
    with _db() as db:
        row = db.get(ImportRun, run['id'])
        assert row.state['frontier'] == []
        assert row.options['api'] == ApiEndpointConfig.model_validate(body['options']['api']).model_dump(mode='json')
        assert row.options['include_attachments'] is True  # mirrors api.attachments.enabled
        sync = db.get(ImportSync, row.sync_id)
        assert sync.options['api'] == row.options['api']
        assert sync.interval_seconds == settings.import_api_min_interval_seconds  # API floor
    detail = client.get(f"/api/v1/import/runs/{run['id']}").json()
    assert detail['options']['api'] == row.options['api']
    assert 'KEY-SECRET-1' not in json.dumps(detail)

    # Round trip through the sync.
    sync_body = client.get(f"/api/v1/import/syncs/{row.sync_id}").json()
    assert sync_body['source_kind'] == 'api' and sync_body['options']['api'] == row.options['api']

    # Same request -> same sync; another filter body -> another sync.
    _finish_runs(user.id)
    assert client.post('/api/v1/import/runs', json=body).status_code == 201
    _finish_runs(user.id)
    other = _endpoint()
    other['list']['request']['body'] = {**other['list']['request']['body'], 'filters': [{'property': 'language', 'values': ['de']}]}
    resp = client.post('/api/v1/import/runs', json=_run_body(source['id'], collection_id, other))
    assert resp.status_code == 201
    assert resp.json()['scope_value'] != run['scope_value']
    with _db() as db:
        assert db.scalar(select(ImportSync.id).where(ImportSync.source_id == source['id']).where(ImportSync.id != row.sync_id)) is not None
        assert len(db.scalars(select(ImportSync).where(ImportSync.source_id == source['id'])).all()) == 2


def test_api_run_scope_and_options_rules(sent):
    user = _user('api-rules')
    client = login_as(user.username)
    source = _api_source(client)
    collection_id = _collection(user.id)
    body = _run_body(source['id'], collection_id)
    resp = client.post('/api/v1/import/runs', json={**body, 'scope': {'type': 'url', 'value': BASE}})
    assert resp.status_code == 422
    no_api = json.loads(json.dumps(body))
    no_api['options'].pop('api')
    resp = client.post('/api/v1/import/runs', json=no_api)
    assert resp.status_code == 422 and 'options.api is required' in resp.json()['detail']
    wiki = client.post('/api/v1/import/sources', json={'name': 'wiki', 'base_url': 'https://wiki.example.com', 'auth_type': 'pat_bearer', 'credential': 'pat'}).json()
    with _db() as db:
        db.get(ImportSource, wiki['id']).server_kind = 'cloud'
        db.commit()
    resp = client.post('/api/v1/import/runs', json={**body, 'source_id': wiki['id']})
    assert resp.status_code == 422 and 'API connections only' in resp.json()['detail']
    resp = client.post('/api/v1/import/runs', json={**body, 'source_id': wiki['id'], 'options': {'collection_id': collection_id}})
    assert resp.status_code == 422  # scope 'api' on Confluence
    assert sent == []


@pytest.mark.parametrize('mutate', [
    lambda e: e['list']['request'].update(query={'apikey': 'x'}),
    lambda e: e['detail']['request'].update(headers={'X-Auth-Token': 'x'}),
    lambda e: e['detail']['request'].update(path='/text/{id}?session=1'),
    lambda e: e['attachments']['download'].update(query={'signature': 'x'}),
    lambda e: e['attachments']['lookup']['request'].update(query={'jwt': 'x'}),
])
def test_secret_looking_names_in_options_api_are_refused(sent, mutate):
    user = _user('api-secret')
    client = login_as(user.username)
    source = _api_source(client)
    endpoint = _endpoint()
    mutate(endpoint)
    resp = client.post('/api/v1/import/runs', json=_run_body(source['id'], _collection(user.id), endpoint))
    assert resp.status_code == 422
    assert 'looks like a secret' in resp.text
    assert sent == []


def test_options_api_may_not_set_the_connection_credential_name(sent):
    user = _user('api-name')
    client = login_as(user.username)
    source = _api_source(client, api_config={**_preset()['connection'], 'api_key': {'location': 'header', 'name': 'X-Tenant'}})
    endpoint = _endpoint()
    endpoint['list']['request']['headers'] = {'X-Tenant': 'acme'}
    resp = client.post('/api/v1/import/runs', json=_run_body(source['id'], _collection(user.id), endpoint))
    assert resp.status_code == 422 and "credential name" in resp.json()['detail']


def test_patch_api_sync_requires_api_and_keeps_the_list_request(sent):
    user = _user('api-patch')
    client = login_as(user.username)
    source = _api_source(client)
    collection_id = _collection(user.id)
    run = client.post('/api/v1/import/runs', json=_run_body(source['id'], collection_id)).json()
    with _db() as db:
        sync_id = db.get(ImportRun, run['id']).sync_id
    resp = client.patch(f'/api/v1/import/syncs/{sync_id}', json={'options': {'collection_id': collection_id}})
    assert resp.status_code == 422 and 'options.api is required' in resp.json()['detail']
    changed = _endpoint()
    changed['list']['request']['body']['query'] = 'passwort'
    resp = client.patch(f'/api/v1/import/syncs/{sync_id}', json={'options': {'api': changed}})
    assert resp.status_code == 422 and 'neue Quelle' in resp.json()['detail']
    # Mapping, detail and attachment changes are fine.
    mapping = _endpoint(link_template='https://kb.example.com/ui/text/{id}', tags_path=None)
    mapping['attachments']['enabled'] = False
    resp = client.patch(f'/api/v1/import/syncs/{sync_id}', json={'options': {'api': mapping}, 'interval_seconds': 60})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body['options']['api']['link_template'] == 'https://kb.example.com/ui/text/{id}'
    assert body['options']['include_attachments'] is False
    assert body['interval_seconds'] == settings.import_api_min_interval_seconds
    assert client.get(f'/api/v1/import/syncs/{sync_id}').json()['options']['api'] == body['options']['api']


def test_api_runs_can_be_synced_again(sent):
    user = _user('api-sync')
    client = login_as(user.username)
    source = _api_source(client)
    run = client.post('/api/v1/import/runs', json=_run_body(source['id'], _collection(user.id))).json()
    _finish_runs(user.id)
    listed = client.get('/api/v1/import/runs').json()['items']
    entry = next(item for item in listed if item['id'] == run['id'])
    assert entry['can_sync'] is True and entry['can_edit'] is False
    resp = client.post(f"/api/v1/import/runs/{run['id']}/sync")
    assert resp.status_code == 202, resp.text
    assert resp.json()['scope_type'] == 'api' and resp.json()['kind'] == 'api'
    with _db() as db:
        new_run = db.get(ImportRun, resp.json()['id'])
        assert new_run.state['frontier'] == [] and new_run.options['is_refresh'] is True
        assert new_run.options['api'] == db.get(ImportRun, run['id']).options['api']


def test_preview_with_an_invalid_stored_connection_config_is_ok_false(fetch):
    """Regression: an api_config that no longer validates was a 500."""
    client = login_as(_user('api-prev3').username)
    source = _api_source(client)
    with _db() as db:
        db.get(ImportSource, source['id']).api_config = {'api_key': {'location': 'nowhere'}}
        db.commit()
    resp = client.post(f"/api/v1/import/sources/{source['id']}/api-preview", json={'api': _endpoint()})
    assert resp.status_code == 200, resp.text
    assert resp.json()['ok'] is False and 'api_config' in resp.json()['detail']
    assert fetch.calls == []


@pytest.mark.parametrize('name', ['keywords', 'author', 'authorId', 'sortKey', 'tokenizer', 'sort', 'q', 'order_key', 'SortKey', 'idempotency-key'])
def test_harmless_names_containing_secret_words_are_allowed(name):
    endpoint = _endpoint()
    endpoint['detail']['request']['query'] = {name: 'x'}
    ApiEndpointConfig.model_validate(endpoint)


@pytest.mark.parametrize('name', [
    'apikey', 'api_key', 'X-API-Key', 'apiKey', 'key', 'access_token', 'accesstoken', 'X-Auth-Token', 'Authorization2',
    'authentication', 'sessionId', 'password', 'client_secret', 'X-Amz-Signature', 'jwt', 'Cookie-Data', 'X-API-KeY', 'aPiKey', 'PassWord', 'access_ToKen', 'SeCret', 'CooKie', 'AuThorization', 'x-functions-key', 'user_key', 'DD-APPLICATION-KEY', 'masterkey', 'accesskeyid', 'pass', 'passphrase', 'PHPSESSID', 'consumer_key',
])
def test_secret_like_names_are_still_refused(name):
    endpoint = _endpoint()
    endpoint['detail']['request']['query'] = {name: 'x'}
    with pytest.raises(ValueError, match='looks like a secret'):
        ApiEndpointConfig.model_validate(endpoint)


def test_body_pagination_needs_a_post_list_request():
    endpoint = _endpoint()
    endpoint['list']['request'] = {'method': 'GET', 'path': '/text'}
    endpoint['list']['pagination']['location'] = 'body'
    with pytest.raises(ValueError, match="needs a POST list request"):
        ApiEndpointConfig.model_validate(endpoint)
    endpoint['list']['pagination']['location'] = 'query'
    ApiEndpointConfig.model_validate(endpoint)


def test_list_request_headers_are_part_of_the_scope():
    plain = ApiEndpointConfig.model_validate(_endpoint())
    assert import_routes._api_scope_value(plain).startswith('POST /text/search #')
    english, german, upper = (_endpoint() for _ in range(3))
    english['list']['request']['headers'] = {'Accept-Language': 'en'}
    german['list']['request']['headers'] = {'Accept-Language': 'de'}
    upper['list']['request']['headers'] = {'ACCEPT-LANGUAGE': 'en'}
    scopes = [import_routes._api_scope_value(ApiEndpointConfig.model_validate(item)) for item in (english, german, upper)]
    assert scopes[0] != scopes[1] and scopes[0] == scopes[2]
    assert import_routes._api_scope_value(plain) not in scopes


# --- record identity of API imports sharing a connection and space ----------------------------

def _filtered(endpoint=None, language='de'):
    """Another list request (another search filter): another API import."""
    endpoint = endpoint or _endpoint()
    endpoint['list']['request']['body'] = {**endpoint['list']['request']['body'], 'filters': [{'property': 'language', 'values': [language]}]}
    return endpoint


def test_api_imports_of_one_space_must_read_records_alike(sent):
    """Regression: two API imports of one connection and knowledge space with
    another detail endpoint or mapping overwrote each other's documents for
    equal record ids (the record state is shared per id)."""
    user = _user('api-ident')
    client = login_as(user.username)
    source = _api_source(client)
    collection_id = _collection(user.id)
    first = client.post('/api/v1/import/runs', json=_run_body(source['id'], collection_id))
    assert first.status_code == 201, first.text
    _finish_runs(user.id)

    other_detail = _filtered()
    other_detail['detail']['request']['path'] = '/faq/{id}'
    other_mapping = _filtered(_endpoint(link_template='https://kb.example.com/ui/faq/{id}'))
    other_version = _filtered()
    other_version['list']['version_path'] = 'modified'
    for endpoint in (other_detail, other_mapping, other_version):
        resp = client.post('/api/v1/import/runs', json=_run_body(source['id'], collection_id, endpoint))
        assert resp.status_code == 409, resp.text
        assert 'Datensatz-IDs' in resp.json()['detail']
    assert len(sent) == 1
    with _db() as db:
        assert len(db.scalars(select(ImportSync).where(ImportSync.source_id == source['id'])).all()) == 1

    # Another space, or only another list request (the Serviceware case of
    # several search filters against /text/{id}): allowed.
    resp = client.post('/api/v1/import/runs', json=_run_body(source['id'], _collection(user.id), other_detail))
    assert resp.status_code == 201, resp.text
    _finish_runs(user.id)
    resp = client.post('/api/v1/import/runs', json=_run_body(source['id'], collection_id, _filtered()))
    assert resp.status_code == 201, resp.text
    _finish_runs(user.id)
    # Re-saving the first import with its own (unchanged) request is fine.
    assert client.post('/api/v1/import/runs', json=_run_body(source['id'], collection_id)).status_code == 201


def test_patching_an_api_import_keeps_the_record_identity_of_its_space(sent):
    user = _user('api-ident-patch')
    client = login_as(user.username)
    source = _api_source(client)
    collection_id = _collection(user.id)
    client.post('/api/v1/import/runs', json=_run_body(source['id'], collection_id))
    _finish_runs(user.id)
    second = client.post('/api/v1/import/runs', json=_run_body(source['id'], collection_id, _filtered())).json()
    _finish_runs(user.id)
    with _db() as db:
        sync_id = db.get(ImportRun, second['id']).sync_id

    changed_detail = _filtered()
    changed_detail['detail']['request']['query'] = {'lang': 'de'}
    resp = client.patch(f'/api/v1/import/syncs/{sync_id}', json={'options': {'api': changed_detail}})
    assert resp.status_code == 409 and 'Datensatz-IDs' in resp.json()['detail']
    changed_mapping = _filtered(_endpoint(tags_path=None))
    resp = client.patch(f'/api/v1/import/syncs/{sync_id}', json={'options': {'api': changed_mapping}})
    assert resp.status_code == 409
    with _db() as db:
        assert db.get(ImportSync, sync_id).options['api'] == db.get(ImportRun, second['id']).options['api']
    # Settings outside the record identity stay editable.
    unrelated = _filtered()
    unrelated['max_items'] = 50
    resp = client.patch(f'/api/v1/import/syncs/{sync_id}', json={'options': {'api': unrelated}})
    assert resp.status_code == 200, resp.text


def test_api_imports_of_one_space_must_handle_attachments_alike(sent):
    """Regression: the attachment configuration feeds every record's
    attachments signature; two imports of one space where one had
    attachments off re-versioned the shared records back and forth."""
    user = _user('api-ident-att')
    client = login_as(user.username)
    source = _api_source(client)
    collection_id = _collection(user.id)
    assert client.post('/api/v1/import/runs', json=_run_body(source['id'], collection_id)).status_code == 201
    _finish_runs(user.id)

    without_files = _filtered()
    without_files['attachments'] = {**without_files['attachments'], 'enabled': False}
    other_download = _filtered()
    other_download['attachments'] = {**other_download['attachments'], 'max_per_record': 5}
    for endpoint in (without_files, other_download):
        resp = client.post('/api/v1/import/runs', json=_run_body(source['id'], collection_id, endpoint))
        assert resp.status_code == 409, resp.text
        assert 'Anhang-Einstellung' in resp.json()['detail']
    # The same attachment settings with another list request: allowed ...
    second = client.post('/api/v1/import/runs', json=_run_body(source['id'], collection_id, _filtered()))
    assert second.status_code == 201, second.text
    _finish_runs(user.id)
    with _db() as db:
        sync_id = db.get(ImportRun, second.json()['id']).sync_id
    # ... but switching its attachments off afterwards is not.
    resp = client.patch(f'/api/v1/import/syncs/{sync_id}', json={'options': {'api': without_files}})
    assert resp.status_code == 409 and 'Anhang-Einstellung' in resp.json()['detail']
    with _db() as db:
        assert db.get(ImportSync, sync_id).options['include_attachments'] is True


def test_imports_without_attachments_ignore_their_unused_attachment_settings(sent):
    user = _user('api-ident-att-off')
    client = login_as(user.username)
    source = _api_source(client)
    collection_id = _collection(user.id)
    off = _endpoint()
    off['attachments'] = {**off['attachments'], 'enabled': False}
    assert client.post('/api/v1/import/runs', json=_run_body(source['id'], collection_id, off)).status_code == 201
    _finish_runs(user.id)
    other_off = _filtered()
    other_off['attachments'] = {**other_off['attachments'], 'enabled': False, 'max_per_record': 5}
    resp = client.post('/api/v1/import/runs', json=_run_body(source['id'], collection_id, other_off))
    assert resp.status_code == 201, resp.text


def test_a_sync_saved_before_the_identity_check_cannot_start(sent):
    user = _user('api-ident-old')
    client = login_as(user.username)
    source = _api_source(client)
    collection_id = _collection(user.id)
    client.post('/api/v1/import/runs', json=_run_body(source['id'], collection_id))
    _finish_runs(user.id)
    other = _filtered()
    other['detail']['request']['path'] = '/faq/{id}'
    with _db() as db:
        legacy = ImportSync(
            source_id=source['id'], owner_id=user.id, scope_type='api',
            scope_value=import_routes._api_scope_value(ApiEndpointConfig.model_validate(other)), collection_id=collection_id,
            options={'api': ApiEndpointConfig.model_validate(other).model_dump(mode='json'), 'collection_id': collection_id},
        )
        db.add(legacy)
        db.commit()
        legacy_id = legacy.id
    sent.clear()
    resp = client.post(f'/api/v1/import/syncs/{legacy_id}/run')
    assert resp.status_code == 409 and 'Datensatz-IDs' in resp.json()['detail']
    assert sent == []


# --- latin-1 only for credentials sent verbatim in a header ---------------------------------

_OAUTH_CONFIG = {'oauth2': {'token_url': 'https://login.example.com/oauth/token'}}


@pytest.mark.parametrize('auth_type, username, api_config', [
    ('http_basic', 'jürgen€', {}),
    ('token_login', 'jürgen€', None),
    ('oauth2_client', 'client€', _OAUTH_CONFIG),
    ('api_key', '', {'api_key': {'location': 'query', 'name': 'key'}}),
])
def test_non_latin1_credentials_are_allowed_when_not_sent_as_a_header(auth_type, username, api_config):
    """Regression: every API auth type refused characters above U+00FF,
    though only bearer and a header api_key send the credential verbatim as
    a header value."""
    client = login_as(_user('api-utf8').username)
    source = _api_source(client, tested=False, auth_type=auth_type, credential='pässwört€', auth_username=username, api_config=api_config)
    with _db() as db:
        row = db.get(ImportSource, source['id'])
        assert security.decrypt_import_credential(row.credential_encrypted) == 'pässwört€'
        assert row.auth_username == username
    # Control characters stay refused for every auth type, on update too.
    resp = client.patch(f"/api/v1/import/sources/{source['id']}", json={'credential': 'a\r\nb'})
    assert resp.status_code == 422 and 'control characters' in resp.json()['detail']
    if username:
        resp = client.patch(f"/api/v1/import/sources/{source['id']}", json={'auth_username': 'x\ny'})
        assert resp.status_code == 422
    resp = client.patch(f"/api/v1/import/sources/{source['id']}", json={'credential': 'neu€'})
    assert resp.status_code == 200, resp.text


def test_header_borne_credentials_stay_latin1():
    client = login_as(_user('api-latin1').username)
    resp = client.post('/api/v1/import/sources', json={
        'name': 'x', 'kind': 'api', 'base_url': BASE, 'auth_type': 'bearer', 'credential': 'tök€n', 'api_config': {},
    })
    assert resp.status_code == 422 and 'non-latin-1' in resp.json()['detail'] and 'tök€n' not in resp.text
    basic = _api_source(client, tested=False, auth_type='http_basic', credential='pässwört€', auth_username='alice', api_config={})
    # Switching to a header-borne scheme checks the stored credential ...
    resp = client.patch(f"/api/v1/import/sources/{basic['id']}", json={'auth_type': 'bearer'})
    assert resp.status_code == 422 and 'non-latin-1' in resp.json()['detail']
    resp = client.patch(f"/api/v1/import/sources/{basic['id']}", json={'auth_type': 'bearer', 'credential': 'tök€n'})
    assert resp.status_code == 422
    # ... a latin-1 one passes.
    resp = client.patch(f"/api/v1/import/sources/{basic['id']}", json={'auth_type': 'bearer', 'credential': 'tökén'})
    assert resp.status_code == 200, resp.text
    # A query api key moved into a header is checked too.
    query_key = _api_source(
        client, tested=False, auth_type='api_key', credential='schlüssel€', api_config={'api_key': {'location': 'query', 'name': 'key'}},
    )
    resp = client.patch(f"/api/v1/import/sources/{query_key['id']}", json={'api_config': {'api_key': {'location': 'header', 'name': 'X-Key'}}})
    assert resp.status_code == 422 and 'non-latin-1' in resp.json()['detail']
