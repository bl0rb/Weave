"""Technical identities: admin CRUD (create/update/rotate/
revoke), the raw-token-shown-once discipline, and the internal introspection
endpoint Weave-Tools calls (active/inactive semantics, service-token gate,
last_used_at touch, denied-attempt auditing).
"""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete

import pytest
from fastapi.testclient import TestClient

from app.api import technical_identities as technical_identities_api
from app.core.config import settings
from app.main import app
from app.models.models import BotTombstone, Collection, ManagedBot, TechnicalIdentity, TechnicalIdentityAudit, UserRole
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
        # Contract version 3, likewise.
        'search_defaults': {},
        'rate_limit_per_minute': None,
        'log_search_questions': False,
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
        'search_defaults': None, 'rate_limit_per_minute': None, 'log_search_questions': None,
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


def test_repeated_denials_are_counted_per_reason_and_hour(monkeypatch):
    clock = {'now': datetime(2026, 12, 22, 10, 5, tzinfo=timezone.utc)}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock['now']

    monkeypatch.setattr(technical_identities_api, 'datetime', Clock)
    client = admin_client('denial-count')
    created = client.post(IDENTITIES_URL, json={'name': 'denied'}).json()
    url = f"{IDENTITIES_URL}/{created['id']}"
    client.put(url, json={'enabled': False})

    for minute in range(5, 55):
        clock['now'] = clock['now'].replace(minute=minute)
        assert introspect(client, created['token'])['active'] is False
    client.post(f'{url}/revoke')
    introspect(client, created['token'])
    clock['now'] = clock['now'].replace(hour=11, minute=0)
    introspect(client, created['token'])

    denied = client.get(f'{url}/audit', params={'events': 'denied'}).json()['items']
    assert [(row['details']['revoked'], row['details']['count'], row['details']['last_seen_at']) for row in denied] == [
        (True, 1, '2026-12-22T11:00:00+00:00'),
        (True, 1, '2026-12-22T10:54:00+00:00'),
        (False, 50, '2026-12-22T10:54:00+00:00'),
    ]
    assert denied[2]['created_at'].startswith('2026-12-22T10:05:00')


def test_audit_list_is_bounded_and_keeps_administration_reachable():
    client = admin_client('audit-limit')
    created = client.post(IDENTITIES_URL, json={'name': 'busy'}).json()
    url = f"{IDENTITIES_URL}/{created['id']}/audit"
    start = datetime.now(timezone.utc) + timedelta(hours=1)
    with TestingSessionLocal() as db:
        db.add_all([
            TechnicalIdentityAudit(
                identity_id=created['id'], event='introspected_denied', details={'number': number},
                created_at=start + timedelta(hours=number),
            )
            for number in range(210)
        ])
        db.commit()

    items = client.get(url).json()['items']
    assert [row['details']['number'] for row in items] == list(range(209, 9, -1))
    assert len(client.get(url, params={'limit': 3}).json()['items']) == 3
    assert [row['event'] for row in client.get(url, params={'events': 'administration'}).json()['items']] == ['created']
    for params in ({'limit': 0}, {'limit': 501}, {'events': 'other'}):
        assert client.get(url, params=params).status_code == 422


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



def test_benchmark_scope_round_trips_to_introspection_and_audit():
    client = admin_client('scope-benchmark')
    created = client.post(IDENTITIES_URL, json={'name': 'eval', 'scopes': ['search', 'benchmark']})
    assert created.status_code == 201, created.text
    created = created.json()
    assert created['scopes'] == ['search', 'benchmark']
    assert introspect(client, created['token'])['scopes'] == ['search', 'benchmark']

    url = f"{IDENTITIES_URL}/{created['id']}"
    updated = client.put(url, json={'scopes': ['benchmark']}).json()
    assert updated['scopes'] == ['benchmark']
    assert introspect(client, created['token'])['scopes'] == ['benchmark']
    assert {'scopes': ['benchmark']} in _audit_details(client, created['id'], 'updated')
    listed = next(i for i in client.get(IDENTITIES_URL).json()['items'] if i['id'] == created['id'])
    assert listed['scopes'] == ['benchmark']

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


# --- search settings (Weave-API only) ------------------------------------------

ALL_SEARCH_DEFAULTS = {
    'top_k': 30, 'final_k': 5, 'rerank': True, 'min_score': 0.35, 'mode': 'hybrid', 'semantic_weight': 0.7,
    'dedupe': 'document', 'max_chars_per_hit': 600, 'snippet': True, 'timeout_ms': 800,
    'filters': {
        'tags': ['Außendienst', 'a, b'], 'document_type': 'vorlage', 'language': 'de', 'source': 'handbuch.pdf',
        'max_classification': 'public',
    },
}


def test_search_settings_round_trip_to_introspection_and_audit():
    client = admin_client('search-settings')
    plain = client.post(IDENTITIES_URL, json={'name': 'plain'}).json()
    assert (plain['search_defaults'], plain['rate_limit_per_minute'], plain['log_search_questions']) == ({}, None, False)

    settings_ = {'search_defaults': ALL_SEARCH_DEFAULTS, 'rate_limit_per_minute': 600, 'log_search_questions': True}
    created = client.post(IDENTITIES_URL, json={'name': 'voicebot', **settings_})
    assert created.status_code == 201, created.text
    created = created.json()
    listed = next(i for i in client.get(IDENTITIES_URL).json()['items'] if i['id'] == created['id'])
    answer = introspect(client, created['token'])
    for seen in (created, listed, answer, _audit_details(client, created['id'], 'created')[0]):
        assert {key: seen[key] for key in settings_} == settings_

    # Fields left out stay unchanged, and a no-op is not audited.
    url = f"{IDENTITIES_URL}/{created['id']}"
    renamed = client.put(url, json={'name': 'renamed'}).json()
    assert {key: renamed[key] for key in settings_} == settings_
    assert client.put(url, json=settings_).status_code == 200
    assert client.put(url, json={'log_search_questions': None}).json()['log_search_questions'] is True
    assert _audit_details(client, created['id'], 'updated') == [{'name': 'renamed'}]


def test_search_settings_are_replaced_and_cleared():
    client = admin_client('search-settings-clear')
    created = client.post(IDENTITIES_URL, json={
        'name': 'voicebot', 'search_defaults': ALL_SEARCH_DEFAULTS, 'rate_limit_per_minute': 6000,
        'log_search_questions': True,
    }).json()
    url = f"{IDENTITIES_URL}/{created['id']}"

    # The object is replaced as a whole; null and an empty filter are not set.
    replaced = client.put(url, json={'search_defaults': {'rerank': False, 'top_k': None, 'filters': {}}}).json()
    assert replaced['search_defaults'] == {'rerank': False}
    assert replaced['rate_limit_per_minute'] == 6000
    for filters, stored in (
        ({'tags': [], 'document_type': '', 'language': None, 'source': 'a'}, {'filters': {'source': 'a'}}),
        ({'tags': [], 'document_type': ''}, {}),
    ):
        assert client.put(url, json={'search_defaults': {'filters': filters}}).json()['search_defaults'] == stored

    for cleared in ({}, None):
        client.put(url, json={'search_defaults': {'mode': 'lexical'}})
        assert client.put(url, json={'search_defaults': cleared}).json()['search_defaults'] == {}
    cleared = client.put(url, json={'rate_limit_per_minute': None, 'log_search_questions': False}).json()
    assert (cleared['rate_limit_per_minute'], cleared['log_search_questions']) == (None, False)

    answer = introspect(client, created['token'])
    assert (answer['search_defaults'], answer['rate_limit_per_minute'], answer['log_search_questions']) == ({}, None, False)
    updates = _audit_details(client, created['id'], 'updated')
    assert {'rate_limit_per_minute': None, 'log_search_questions': False} in updates
    assert {'search_defaults': {'rerank': False}} in updates
    assert {'search_defaults': {}} in updates


@pytest.mark.parametrize('rejected', [
    {'search_defaults': {'top_k': 0}},
    {'search_defaults': {'top_k': 51}},
    {'search_defaults': {'final_k': 51}},
    {'search_defaults': {'top_k': 5, 'final_k': 6}},
    {'search_defaults': {'min_score': 1.1}},
    {'search_defaults': {'min_score': 0.3, 'rerank': False}},
    {'search_defaults': {'mode': 'fuzzy'}},
    {'search_defaults': {'mode': 'lexical', 'semantic_weight': 0.5}},
    {'search_defaults': {'semantic_weight': -0.1}},
    {'search_defaults': {'dedupe': 'chunk'}},
    {'search_defaults': {'max_chars_per_hit': 49}},
    {'search_defaults': {'max_chars_per_hit': 10_001}},
    {'search_defaults': {'timeout_ms': 99}},
    {'search_defaults': {'timeout_ms': 10_001}},
    {'search_defaults': {'filters': {'max_classification': 'secret'}}},
    {'search_defaults': {'filters': {'tags': ['a'] * 101}}},
    {'search_defaults': {'filters': {'tags': 'a'}}},
    {'search_defaults': {'filters': {'document_type': 'a' * 256}}},
    {'search_defaults': {'filters': {'language': 'a' * 256}}},
    {'search_defaults': {'filters': {'source': 'a' * 2001}}},
    # Nothing is saved that would have no effect.
    {'search_defaults': {'query': 'x'}},
    {'search_defaults': {'score_basis': 'rrf'}},
    {'search_defaults': {'max_classification': 'public'}},
    {'search_defaults': {'tags': ['a']}},
    {'search_defaults': {'filters': {'document_ids': ['a']}}},
    {'search_defaults': {'filters': {'valid_at': '2026-12-16'}}},
    {'rate_limit_per_minute': 0},
    {'rate_limit_per_minute': 6001},
])
def test_invalid_search_settings_are_rejected(rejected):
    client = admin_client(f'search-settings-bad-{uuid.uuid4().hex[:8]}')
    assert client.post(IDENTITIES_URL, json={'name': 'bad', **rejected}).status_code == 422
    created = client.post(IDENTITIES_URL, json={'name': 'good', 'search_defaults': {'top_k': 9}}).json()
    assert client.put(f"{IDENTITIES_URL}/{created['id']}", json=rejected).status_code == 422
    listed = next(i for i in client.get(IDENTITIES_URL).json()['items'] if i['id'] == created['id'])
    assert (listed['search_defaults'], listed['rate_limit_per_minute']) == ({'top_k': 9}, None)


@pytest.mark.parametrize('number', ['NaN', 'Infinity', '-Infinity'])
def test_a_number_json_does_not_know_is_a_422_that_names_the_field(number):
    client = admin_client(f'search-settings-nan-{uuid.uuid4().hex[:8]}')
    created = client.post(IDENTITIES_URL, json={'name': 'good'}).json()
    for field in ('min_score', 'semantic_weight'):
        # Raw: Python reads these literals, but no client can send them with json=.
        body = '{"name": "bad", "search_defaults": {"%s": %s}}' % (field, number)
        for answer in (
            client.post(IDENTITIES_URL, content=body, headers={'Content-Type': 'application/json'}),
            client.put(f"{IDENTITIES_URL}/{created['id']}", content=body, headers={'Content-Type': 'application/json'}),
        ):
            assert answer.status_code == 422, answer.text
            error, = answer.json()['detail']
            assert error['loc'] == ['body', 'search_defaults', field] and error['msg']
    assert [(i['name'], i['search_defaults']) for i in client.get(IDENTITIES_URL).json()['items']
            if i['created_by'] == created['created_by']] == [('good', {})]


@pytest.mark.parametrize('character', ['\\udfff', '\\u0000'])
def test_a_filter_text_that_cannot_be_sent_is_not_saved(character):
    """Saved, it made every later answer with this identity a 500: the list of
    all identities and the introspection of its token."""
    client = admin_client(f'search-settings-text-{uuid.uuid4().hex[:8]}')
    created = client.post(IDENTITIES_URL, json={'name': 'good'}).json()
    for field, value in (
        ('tags', f'["{character}"]'), ('document_type', f'"{character}"'), ('language', f'"{character}"'),
        ('source', f'"{character}"'),
    ):
        body = '{"search_defaults": {"filters": {"%s": %s}}}' % (field, value)
        answer = client.put(
            f"{IDENTITIES_URL}/{created['id']}", content=body, headers={'Content-Type': 'application/json'},
        )
        assert answer.status_code == 422, answer.text
    assert introspect(client, created['token'])['search_defaults'] == {}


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
