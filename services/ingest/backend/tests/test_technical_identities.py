"""Technical identities: admin CRUD (create/update/rotate/
revoke), the raw-token-shown-once discipline, and the internal introspection
endpoint Weave-Tools calls (active/inactive semantics, service-token gate,
last_used_at touch, denied-attempt auditing).
"""

import uuid

from sqlalchemy import delete

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.models.models import BotTombstone, Collection, ManagedBot, TechnicalIdentity, UserRole
from app.services.security import rate_limiter
from conftest import TestingSessionLocal, create_test_user, login_as

INTROSPECT_URL = '/api/v1/internal/technical-identities/introspect'
TOOLS_INTROSPECTION_TOKEN = 'test-tools-introspection-token'

# `allowed_collections` is now validated against real Collection rows (same
# known-slug check as managed_bots.py) -- these are the two slugs the tests
# below grant to technical identities.
_KNOWN_COLLECTION_SLUGS = ('handbuch', 'faq')


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    rate_limiter.reset()
    yield


@pytest.fixture(autouse=True)
def _configured_introspection_token(monkeypatch):
    monkeypatch.setattr(settings, 'tools_introspection_token', TOOLS_INTROSPECTION_TOKEN)


@pytest.fixture(autouse=True)
def _known_collections():
    with TestingSessionLocal() as db:
        for slug in _KNOWN_COLLECTION_SLUGS:
            if db.query(Collection).filter_by(slug=slug).first() is None:
                db.add(Collection(slug=slug, name=slug))
        db.commit()
    yield
    with TestingSessionLocal() as db:
        db.execute(delete(Collection).where(Collection.slug.in_(_KNOWN_COLLECTION_SLUGS)))
        db.commit()


def admin_client(suffix: str) -> TestClient:
    create_test_user(username=f'ti-admin-{suffix}', email=f'ti-admin-{suffix}@example.com', role=UserRole.ADMIN)
    return login_as(f'ti-admin-{suffix}')


def introspect(client: TestClient, token: str) -> dict:
    resp = client.post(INTROSPECT_URL, json={'token': token}, headers={'Authorization': f'Bearer {TOOLS_INTROSPECTION_TOKEN}'})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_create_returns_token_once_list_does_not():
    client = admin_client('crud')
    resp = client.post('/api/v1/auth/admin/technical-identities', json={
        'name': 'n8n-integration', 'allowed_collections': ['handbuch'],
    })
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert created['token'].startswith('wti_')
    assert created['token_prefix'] == created['token'][:9]
    assert created['allowed_collections'] == ['handbuch']
    assert created['enabled'] is True
    assert created['revoked_at'] is None

    listed = client.get('/api/v1/auth/admin/technical-identities').json()['items']
    assert len(listed) == 1
    assert 'token' not in listed[0]
    assert listed[0]['token_prefix'] == created['token_prefix']


def test_new_identity_has_no_collections_by_default():
    client = admin_client('nogrant')
    created = client.post('/api/v1/auth/admin/technical-identities', json={'name': 'bare'}).json()
    assert created['allowed_collections'] == []


def test_introspect_active_identity_returns_grants():
    client = admin_client('introspect-active')
    created = client.post('/api/v1/auth/admin/technical-identities', json={
        'name': 'mcp-agent', 'allowed_collections': ['handbuch', 'faq'],
    }).json()

    result = introspect(client, created['token'])
    assert result == {
        'active': True,
        'identity_id': created['id'],
        'name': 'mcp-agent',
        'allowed_collections': ['handbuch', 'faq'],
        # Contract version 2; the defaults of an identity created without them.
        'allowed_bots': [],
        'scopes': ['search'],
        'expires_at': None,
        'auth_mode': 'bearer',
    }


def test_introspect_never_returns_chat_only_spaces():
    """"Nur im Chat": a technical identity is always an external MCP/REST
    caller, so a chat-only space drops out of its scope at introspection --
    also when the space is flagged after it was assigned."""
    client = admin_client('introspect-chat-only')
    created = client.post('/api/v1/auth/admin/technical-identities', json={
        'name': 'dienstleister', 'allowed_collections': ['handbuch', 'faq'],
    }).json()
    with TestingSessionLocal() as db:
        db.query(Collection).filter_by(slug='handbuch').one().chat_only = True
        db.commit()
    try:
        assert introspect(client, created['token'])['allowed_collections'] == ['faq']
    finally:
        with TestingSessionLocal() as db:
            db.query(Collection).filter_by(slug='handbuch').one().chat_only = False
            db.commit()
    assert introspect(client, created['token'])['allowed_collections'] == ['handbuch', 'faq']


def test_introspect_unknown_token_is_inactive_not_an_error():
    client = admin_client('introspect-unknown')
    assert introspect(client, 'wti_this-was-never-issued') == {
        'active': False, 'identity_id': None, 'name': None, 'allowed_collections': None, 'expires_at': None,
        'auth_mode': None, 'allowed_bots': None, 'scopes': None,
    }


def test_introspect_revoked_identity_is_inactive():
    client = admin_client('introspect-revoked')
    created = client.post('/api/v1/auth/admin/technical-identities', json={'name': 'to-revoke'}).json()
    revoke_resp = client.post(f"/api/v1/auth/admin/technical-identities/{created['id']}/revoke")
    assert revoke_resp.status_code == 204

    assert introspect(client, created['token'])['active'] is False
    # idempotent second revoke
    assert client.post(f"/api/v1/auth/admin/technical-identities/{created['id']}/revoke").status_code == 204


def test_introspect_disabled_identity_is_inactive():
    client = admin_client('introspect-disabled')
    created = client.post('/api/v1/auth/admin/technical-identities', json={'name': 'to-disable'}).json()
    update_resp = client.put(f"/api/v1/auth/admin/technical-identities/{created['id']}", json={'enabled': False})
    assert update_resp.status_code == 200
    assert update_resp.json()['enabled'] is False

    assert introspect(client, created['token'])['active'] is False


def test_introspect_expired_identity_is_inactive():
    client = admin_client('introspect-expired')
    created = client.post('/api/v1/auth/admin/technical-identities', json={
        'name': 'to-expire', 'expires_in_days': 1,
    }).json()

    db = TestingSessionLocal()
    try:
        row = db.get(TechnicalIdentity, created['id'])
        from datetime import datetime, timedelta, timezone
        row.expires_at = datetime.now(timezone.utc) - timedelta(days=1)
        db.commit()
    finally:
        db.close()

    assert introspect(client, created['token'])['active'] is False


def test_rotate_issues_new_token_old_one_stops_working():
    client = admin_client('rotate')
    created = client.post('/api/v1/auth/admin/technical-identities', json={'name': 'to-rotate'}).json()
    old_token = created['token']

    rotate_resp = client.post(f"/api/v1/auth/admin/technical-identities/{created['id']}/rotate")
    assert rotate_resp.status_code == 200
    rotated = rotate_resp.json()
    assert rotated['id'] == created['id']
    assert rotated['token'] != old_token
    assert rotated['token'].startswith('wti_')

    assert introspect(client, old_token)['active'] is False
    assert introspect(client, rotated['token'])['active'] is True


def test_create_rejects_unknown_collection_slug():
    client = admin_client('unknown-create')
    resp = client.post('/api/v1/auth/admin/technical-identities', json={
        'name': 'bad-grant', 'allowed_collections': ['handbuch', 'does-not-exist'],
    })
    assert resp.status_code == 422
    assert 'does-not-exist' in resp.text


def test_update_rejects_unknown_collection_slug():
    client = admin_client('unknown-update')
    created = client.post('/api/v1/auth/admin/technical-identities', json={
        'name': 'to-update-bad', 'allowed_collections': ['handbuch'],
    }).json()
    resp = client.put(f"/api/v1/auth/admin/technical-identities/{created['id']}", json={
        'allowed_collections': ['does-not-exist'],
    })
    assert resp.status_code == 422
    assert 'does-not-exist' in resp.text


def test_update_narrows_and_widens_collections():
    client = admin_client('update-collections')
    created = client.post('/api/v1/auth/admin/technical-identities', json={
        'name': 'to-update', 'allowed_collections': ['handbuch'],
    }).json()

    resp = client.put(f"/api/v1/auth/admin/technical-identities/{created['id']}", json={
        'allowed_collections': ['handbuch', 'faq'],
    })
    assert resp.status_code == 200
    assert sorted(resp.json()['allowed_collections']) == ['faq', 'handbuch']


def test_introspection_requires_service_token():
    client = admin_client('service-gate')
    created = client.post('/api/v1/auth/admin/technical-identities', json={'name': 'gated'}).json()

    no_auth = client.post(INTROSPECT_URL, json={'token': created['token']})
    assert no_auth.status_code == 401

    wrong_token = client.post(INTROSPECT_URL, json={'token': created['token']}, headers={'Authorization': 'Bearer wrong'})
    assert wrong_token.status_code == 401


@pytest.mark.parametrize('token', ['geheim-ä'.encode('utf-8'), b'\xff\xfe', 'säcret'.encode('latin-1')])
def test_non_ascii_introspection_bearer_is_a_401_not_a_500(token: bytes):
    """compare_digest on two str raises TypeError for a
    non-ASCII header value, which surfaced as a 500."""
    client = admin_client(f'non-ascii-{token.hex()}')
    resp = client.post(INTROSPECT_URL, json={'token': 'wti_whatever'}, headers={'Authorization': b'Bearer ' + token})
    assert resp.status_code == 401
    assert resp.json()['detail'] == 'invalid service token'


def test_introspection_fails_closed_when_unconfigured(monkeypatch):
    monkeypatch.setattr(settings, 'tools_introspection_token', '')
    client = admin_client('unconfigured')
    resp = client.post(INTROSPECT_URL, json={'token': 'wti_whatever'}, headers={'Authorization': 'Bearer anything'})
    assert resp.status_code == 503


def test_non_admin_cannot_manage_technical_identities():
    create_test_user(username='ti-plain-user', email='ti-plain-user@example.com', role=UserRole.USER)
    client = login_as('ti-plain-user')
    resp = client.post('/api/v1/auth/admin/technical-identities', json={'name': 'nope'})
    assert resp.status_code == 403


def test_audit_rows_recorded_for_create_rotate_revoke():
    client = admin_client('audit')
    created = client.post('/api/v1/auth/admin/technical-identities', json={'name': 'audited'}).json()
    client.post(f"/api/v1/auth/admin/technical-identities/{created['id']}/rotate")
    client.post(f"/api/v1/auth/admin/technical-identities/{created['id']}/revoke")

    audit = client.get(f"/api/v1/auth/admin/technical-identities/{created['id']}/audit").json()['items']
    events = {row['event'] for row in audit}
    assert events == {'created', 'rotated', 'revoked'}
    for row in audit:
        assert 'token' not in str(row['details']).lower() or 'wti_' not in str(row['details'])


# --- scopes and allowed bots ---------------------------------------------------

IDENTITIES_URL = '/api/v1/auth/admin/technical-identities'
ROSTER_UNAVAILABLE = (
    'Die Bot-Liste von Weave-Runtime ist nicht erreichbar; neue Bots können gerade nicht zugewiesen werden.'
)


def _audit_details(client: TestClient, identity_id: str, event: str) -> list[dict]:
    items = client.get(f'{IDENTITIES_URL}/{identity_id}/audit').json()['items']
    return [item['details'] for item in items if item['event'] == event]


@pytest.fixture
def bots(monkeypatch):
    """One managed bot, one of Runtime's YAML bots, and one deleted YAML bot
    the roster may still list."""
    suffix = uuid.uuid4().hex[:8]
    ids = {'managed': f'ti-managed-{suffix}', 'yaml': f'ti-yaml-{suffix}', 'deleted': f'ti-deleted-{suffix}'}
    with TestingSessionLocal() as db:
        db.add(ManagedBot(id=ids['managed'], name='Managed'))
        db.add(BotTombstone(id=ids['deleted']))
        db.commit()
    roster = [{'id': ids['yaml'], 'name': 'YAML'}, {'id': ids['deleted'], 'name': 'Gone'}]
    monkeypatch.setattr('app.api.technical_identities._runtime_configs', lambda: roster)
    yield ids
    with TestingSessionLocal() as db:
        db.execute(delete(TechnicalIdentity))
        db.execute(delete(ManagedBot).where(ManagedBot.id == ids['managed']))
        db.execute(delete(BotTombstone).where(BotTombstone.id.in_(ids.values())))
        db.commit()


def test_scopes_and_bots_default_round_trip_and_are_audited(bots):
    client = admin_client('scopes')
    default = client.post(IDENTITIES_URL, json={'name': 'default'}).json()
    assert (default['scopes'], default['allowed_bots']) == (['search'], [])
    assert _audit_details(client, default['id'], 'created')[0]['scopes'] == ['search']

    created = client.post(IDENTITIES_URL, json={
        'name': 'chatbot', 'scopes': ['chat', 'search', 'chat'],
        'allowed_bots': [bots['yaml'], bots['managed'], bots['yaml']],
    })
    assert created.status_code == 201, created.text
    created = created.json()
    assert created['scopes'] == ['chat', 'search']
    assert created['allowed_bots'] == [bots['yaml'], bots['managed']]
    listed = next(i for i in client.get(IDENTITIES_URL).json()['items'] if i['id'] == created['id'])
    assert (listed['scopes'], listed['allowed_bots']) == (created['scopes'], created['allowed_bots'])
    answer = introspect(client, created['token'])
    assert (answer['scopes'], answer['allowed_bots']) == (created['scopes'], created['allowed_bots'])

    url = f"{IDENTITIES_URL}/{created['id']}"
    # Fields left out stay unchanged, and nothing is audited for a no-op.
    renamed = client.put(url, json={'name': 'renamed'}).json()
    assert (renamed['scopes'], renamed['allowed_bots']) == (created['scopes'], created['allowed_bots'])
    assert client.put(url, json={'scopes': ['chat', 'search']}).status_code == 200
    updated = client.put(url, json={'scopes': [], 'allowed_bots': [bots['managed']]}).json()
    assert (updated['scopes'], updated['allowed_bots']) == ([], [bots['managed']])
    assert introspect(client, created['token'])['scopes'] == []
    details = _audit_details(client, created['id'], 'updated')
    assert len(details) == 2
    assert {'name': 'renamed'} in details
    assert {'scopes': [], 'allowed_bots': [bots['managed']]} in details


def test_unknown_scope_is_rejected():
    client = admin_client('scope-422')
    assert client.post(IDENTITIES_URL, json={'name': 'x', 'scopes': ['admin']}).status_code == 422
    created = client.post(IDENTITIES_URL, json={'name': 'x'}).json()
    assert client.put(f"{IDENTITIES_URL}/{created['id']}", json={'scopes': ['documents']}).status_code == 422


def test_unknown_and_deleted_bots_are_rejected(bots):
    client = admin_client('bots-422')
    response = client.post(IDENTITIES_URL, json={
        'name': 'x', 'allowed_bots': ['zz-unknown', bots['deleted'], bots['managed'], 'aa-unknown'],
    })
    assert response.status_code == 422
    assert response.json()['detail'] == f"Unbekannte Bots: aa-unknown, {bots['deleted']}, zz-unknown"


def test_bots_are_never_accepted_unchecked_while_the_roster_is_unavailable(bots, monkeypatch):
    client = admin_client('bots-503')
    created = client.post(IDENTITIES_URL, json={'name': 'x', 'allowed_bots': [bots['yaml']]}).json()
    monkeypatch.setattr('app.api.technical_identities._runtime_configs', lambda: None)
    url = f"{IDENTITIES_URL}/{created['id']}"

    refused = client.put(url, json={'allowed_bots': [bots['yaml'], 'other-yaml-bot']})
    assert refused.status_code == 503
    assert refused.json()['detail'] == ROSTER_UNAVAILABLE
    assert client.post(IDENTITIES_URL, json={'name': 'y', 'allowed_bots': [bots['yaml']]}).status_code == 503
    # Known without Runtime: a bot granted before, a managed and a deleted one.
    kept = client.put(url, json={'allowed_bots': [bots['yaml'], bots['managed']]})
    assert kept.status_code == 200, kept.text
    assert client.put(url, json={'allowed_bots': [bots['deleted']]}).status_code == 422


@pytest.mark.parametrize('kind', ['managed', 'yaml'])
def test_a_bot_of_an_active_identity_cannot_be_deleted(bots, monkeypatch, kind):
    from types import SimpleNamespace

    monkeypatch.setattr('app.api.managed_bots._runtime_bots', lambda *args: [SimpleNamespace(id=bots['yaml'])])
    client = admin_client(f'bot-delete-{kind}')
    created = client.post(IDENTITIES_URL, json={'name': 'x', 'allowed_bots': [bots[kind]]}).json()
    url = f'/api/v1/auth/admin/bots/{bots[kind]}'

    # A merely disabled identity can be switched on again.
    client.put(f"{IDENTITIES_URL}/{created['id']}", json={'enabled': False})
    refused = client.delete(url)
    assert refused.status_code == 409
    assert refused.json()['detail'] == (
        'Der Bot ist noch einer technischen Identität zugeordnet. Bitte entferne zuerst diese Zuordnung.'
    )
    with TestingSessionLocal() as db:
        assert db.get(BotTombstone, bots[kind]) is None
        assert (db.get(ManagedBot, bots['managed'])) is not None

    client.post(f"{IDENTITIES_URL}/{created['id']}/revoke")
    assert client.delete(url).status_code == 200


def test_weave_api_may_introspect_but_not_resolve_mcp_oauth_tokens(monkeypatch):
    monkeypatch.setattr(settings, 'api_ingest_token', 'test-api-ingest-token')
    client = admin_client('api-caller')
    created = client.post(IDENTITIES_URL, json={'name': 'gateway'}).json()
    api = {'Authorization': 'Bearer test-api-ingest-token'}

    answer = client.post(INTROSPECT_URL, json={'token': created['token']}, headers=api)
    assert answer.status_code == 200 and answer.json()['active'] is True
    oauth = client.post('/api/v1/internal/mcp-oauth/introspect', json={'token': 'x', 'issuer': 'y'}, headers=api)
    assert oauth.status_code == 401

    # Either caller works alone; a missing token never matches an empty one.
    monkeypatch.setattr(settings, 'tools_introspection_token', '')
    assert client.post(INTROSPECT_URL, json={'token': created['token']}, headers=api).status_code == 200
    assert client.post(INTROSPECT_URL, json={'token': 'x'}, headers={'Authorization': 'Bearer '}).status_code == 401
    assert client.post(INTROSPECT_URL, json={'token': 'x'}, headers={'Authorization': 'Bearer other'}).status_code == 401
    # The other services' tokens do not open it.
    monkeypatch.setattr(settings, 'knowledge_ingest_api_token', 'test-knowledge-token')
    knowledge = client.post(INTROSPECT_URL, json={'token': 'x'}, headers={'Authorization': 'Bearer test-knowledge-token'})
    assert knowledge.status_code == 401
