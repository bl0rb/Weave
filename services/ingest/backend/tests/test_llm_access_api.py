"""LLM access per knowledge space (ADR 0011): app/api/llm_access.py and app/services/llm_access.py."""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.core.config import settings
from app.main import app
from app.models.models import (
    ChatProviderConfig, Collection, CollectionGrant, CollectionLlmAccess, CollectionRole, UserRole,
)
from app.services import chat_provider as chat_provider_service
from app.services import llm_access, security
from app.services import safe_fetch as safe_fetch_module
from conftest import TestingSessionLocal, create_test_user, login_as

ADMIN_URL = '/api/v1/auth/admin/llm-access'
OWN = {'base_url': 'https://llm.example.com/v1/', 'model': 'space-model', 'api_key': 'sk-space'}


@pytest.fixture(autouse=True)
def _reset():
    security.rate_limiter.reset()
    yield
    # Own endpoints switch features on for the whole installation.
    with TestingSessionLocal() as db:
        db.execute(delete(CollectionLlmAccess))
        db.commit()


def _user(prefix='llm', role=UserRole.USER):
    name = f'{prefix}-{uuid.uuid4().hex[:8]}'
    return create_test_user(username=name, email=f'{name}@example.com', role=role)


def _space(owner, *members) -> tuple[str, str]:
    slug = f'llm-{uuid.uuid4().hex[:8]}'
    with TestingSessionLocal() as db:
        space = Collection(slug=slug, name=slug.upper(), description='Zweck')
        db.add(space)
        db.flush()
        db.add(CollectionGrant(collection_id=space.id, user_id=owner.id, role=CollectionRole.OWNER))
        for member in members:
            db.add(CollectionGrant(collection_id=space.id, user_id=member.id, role=CollectionRole.MEMBER))
        db.commit()
        return space.id, slug


def _url(space_id: str) -> str:
    return f'/api/v1/collections/{space_id}/llm-access'


def _internal(monkeypatch, *slugs) -> list[dict]:
    monkeypatch.setattr(settings, 'chat_config_service_token', 'runtime-token')
    response = TestClient(app).get(
        '/api/v1/internal/llm-access', params={'collections': list(slugs)}, headers={'Authorization': 'Bearer runtime-token'},
    )
    assert response.status_code == 200, response.text
    assert response.headers['cache-control'] == 'no-store'
    return response.json()['items']


def test_a_space_has_no_access_until_approved_and_loses_it_again(monkeypatch):
    owner, admin = _user('owner'), _user('admin', UserRole.ADMIN)
    space_id, slug = _space(owner)
    as_owner, as_admin = login_as(owner.username), login_as(admin.username)

    assert as_owner.get(_url(space_id)).json()['effective'] == 'none'
    assert _internal(monkeypatch, slug)[0]['mode'] == 'none'

    asked = as_owner.post(f'{_url(space_id)}/global-request', json={'note': ' Für den Support '}).json()
    assert (asked['global_status'], asked['requested_by'], asked['request_note']) == ('requested', owner.username, 'Für den Support')
    assert asked['effective'] == 'none'

    listed = {item['slug']: item for item in as_admin.get(ADMIN_URL).json()['items']}
    assert listed[slug]['global_status'] == 'requested'

    decided = as_admin.post(f'{ADMIN_URL}/decision', json={'collection_ids': [space_id], 'approved': True}).json()['items'][0]
    assert (decided['global_status'], decided['effective'], decided['decided_by']) == ('approved', 'global', admin.username)
    assert _internal(monkeypatch, slug)[0]['mode'] == 'global'
    assert as_owner.post(f'{_url(space_id)}/global-request', json={}).status_code == 409

    revoked = as_admin.post(
        f'{ADMIN_URL}/decision', json={'collection_ids': [space_id], 'approved': False, 'note': 'Vertraulich'},
    ).json()['items'][0]
    assert (revoked['global_status'], revoked['effective'], revoked['decision_note']) == ('revoked', 'none', 'Vertraulich')
    assert _internal(monkeypatch, slug)[0]['mode'] == 'none'


def test_denying_and_withdrawing_a_request():
    owner, admin = _user('owner'), _user('admin', UserRole.ADMIN)
    space_id, _ = _space(owner)
    as_owner = login_as(owner.username)
    as_owner.post(f'{_url(space_id)}/global-request', json={})
    assert as_owner.delete(f'{_url(space_id)}/global-request').json()['global_status'] == 'none'
    as_owner.post(f'{_url(space_id)}/global-request', json={})
    denied = login_as(admin.username).post(
        f'{ADMIN_URL}/decision', json={'collection_ids': [space_id], 'approved': False},
    ).json()['items'][0]
    assert denied['global_status'] == 'denied'


def test_several_spaces_are_approved_at_once_and_an_unknown_one_changes_nothing():
    owner, admin = _user('owner'), _user('admin', UserRole.ADMIN)
    first, second = _space(owner)[0], _space(owner)[0]
    as_admin = login_as(admin.username)
    missing = as_admin.post(f'{ADMIN_URL}/decision', json={'collection_ids': [first, 'nope'], 'approved': True})
    assert missing.status_code == 404
    with TestingSessionLocal() as db:
        assert db.get(CollectionLlmAccess, first) is None
    items = as_admin.post(f'{ADMIN_URL}/decision', json={'collection_ids': [first, second], 'approved': True}).json()['items']
    assert {item['effective'] for item in items} == {'global'} and len(items) == 2


def test_own_access_wins_and_its_key_is_only_shown_to_services(monkeypatch):
    owner = _user('owner')
    space_id, slug = _space(owner)
    client = login_as(owner.username)
    saved = client.put(_url(space_id), json=OWN)
    assert saved.status_code == 200, saved.text
    assert saved.json()['effective'] == 'own'
    assert saved.json()['own'] == {
        'configured': True, 'enabled': True, 'base_url': 'https://llm.example.com/v1', 'model': 'space-model',
        'has_api_key': True, 'timeout_seconds': 60.0, 'temperature': None,
    }
    assert 'sk-space' not in saved.text
    with TestingSessionLocal() as db:
        assert 'sk-space' not in db.get(CollectionLlmAccess, space_id).api_key_encrypted
        db.get(CollectionLlmAccess, space_id).global_status = 'approved'
        db.commit()
    item = _internal(monkeypatch, slug)[0]
    assert (item['mode'], item['model'], item['api_key'], item['allow_private']) == ('own', 'space-model', 'sk-space', False)

    # Switched off: the approval counts. Removed: address and key are gone.
    assert client.put(_url(space_id), json={**OWN, 'api_key': None, 'enabled': False}).json()['effective'] == 'global'
    removed = client.delete(_url(space_id)).json()
    assert removed['own']['configured'] is False and removed['own']['has_api_key'] is False


def test_the_key_stays_with_its_address():
    owner = _user('owner')
    space_id, _ = _space(owner)
    client = login_as(owner.username)
    client.put(_url(space_id), json=OWN)
    kept = client.put(_url(space_id), json={**OWN, 'api_key': '', 'model': 'other'}).json()
    assert kept['own']['has_api_key'] is True
    moved = client.put(_url(space_id), json={**OWN, 'api_key': None, 'base_url': 'https://elsewhere.example.com'}).json()
    assert moved['own']['has_api_key'] is False


def test_an_unreadable_key_never_falls_back_to_the_global_llm(monkeypatch):
    owner = _user('owner')
    space_id, slug = _space(owner)
    login_as(owner.username).put(_url(space_id), json=OWN)
    with TestingSessionLocal() as db:
        row = db.get(CollectionLlmAccess, space_id)
        row.api_key_encrypted, row.global_status = 'broken', 'approved'
        db.commit()
        assert llm_access.target_for(db, space_id) is None
    assert _internal(monkeypatch, slug)[0]['mode'] == 'none'


def test_own_addresses_need_https_unless_allowlisted(monkeypatch):
    owner = _user('owner')
    space_id, slug = _space(owner)
    client = login_as(owner.username)
    internal = {**OWN, 'base_url': 'http://ollama.internal:11434'}
    assert client.put(_url(space_id), json=internal).status_code == 422
    monkeypatch.setattr(settings, 'chat_llm_private_host_allowlist', ['ollama.internal:11434'])
    assert client.put(_url(space_id), json=internal).status_code == 200
    assert _internal(monkeypatch, slug)[0]['allow_private'] is True


def test_only_owners_and_admins_manage_the_access_and_only_admins_decide():
    owner, member, stranger = _user('owner'), _user('member'), _user('stranger')
    space_id, _ = _space(owner, member)
    assert login_as(member.username).get(_url(space_id)).status_code == 403
    assert login_as(member.username).put(_url(space_id), json=OWN).status_code == 403
    assert login_as(stranger.username).get(_url(space_id)).status_code == 404
    as_owner = login_as(owner.username)
    assert as_owner.get(ADMIN_URL).status_code == 403
    assert as_owner.post(f'{ADMIN_URL}/decision', json={'collection_ids': [space_id], 'approved': True}).status_code == 403
    assert login_as(_user('admin', UserRole.ADMIN).username).get(_url(space_id)).status_code == 200


def test_the_internal_route_needs_a_service_token_and_answers_unknown_spaces_with_none(monkeypatch):
    client = login_as(_user('admin', UserRole.ADMIN).username)
    assert client.get('/api/v1/internal/llm-access').status_code in (401, 503)
    assert _internal(monkeypatch, 'gibt-es-nicht') == [{
        'collection': 'gibt-es-nicht', 'mode': 'none', 'base_url': '', 'model': '', 'api_key': '',
        'timeout_seconds': 60.0, 'temperature': None, 'allow_private': False,
    }]


def test_the_connection_test_uses_the_space_endpoint(monkeypatch):
    owner = _user('owner')
    space_id, _ = _space(owner)
    client = login_as(owner.username)
    assert client.post(f'{_url(space_id)}/test').json()['ok'] is False
    client.put(_url(space_id), json=OWN)
    calls = []

    def fake(url, **kwargs):
        calls.append((url, kwargs['headers']['Authorization']))
        return safe_fetch_module.SafeFetchResponse(
            status_code=200, headers={}, body=b'{"choices":[{"message":{"content":"OK"}}]}', final_url=url,
        )

    monkeypatch.setattr(chat_provider_service.safe_fetch_module, 'safe_fetch', fake)
    assert client.post(f'{_url(space_id)}/test').json()['ok'] is True
    assert calls == [('https://llm.example.com/v1/chat/completions', 'Bearer sk-space')]


def test_target_for_follows_the_space():
    owner = _user('owner')
    space_id, _ = _space(owner)
    with TestingSessionLocal() as db:
        db.merge(ChatProviderConfig(id='default', name='Zentral', enabled=True, base_url='https://global.example', model='g'))
        db.commit()
        try:
            assert llm_access.target_for(db, space_id) is None
            assert llm_access.target_for(db, None).model == 'g'
            db.add(CollectionLlmAccess(collection_id=space_id, global_status='approved'))
            db.commit()
            assert llm_access.target_for(db, space_id).model == 'g'
            row = db.get(CollectionLlmAccess, space_id)
            row.enabled, row.base_url, row.model = True, 'https://own.example', 'o'
            db.commit()
            assert llm_access.target_for(db, space_id).model == 'o'
        finally:
            db.delete(db.get(ChatProviderConfig, 'default'))
            db.commit()
