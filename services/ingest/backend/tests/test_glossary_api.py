"""Customer glossary in the source catalog (app/api/glossary.py): proposals
by portal users, review by admins, a space's selection with its own
meaning, and the runtime-only effective glossary per space."""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import settings
from app.main import app
from app.models.models import CollectionGlossarySelection, CollectionGrant, CollectionRole, GlossaryEntry, UserRole
from app.services.security import rate_limiter
from tests.conftest import BROWSER_HEADERS, TestingSessionLocal, add_legacy_collection, create_test_user, login_as

RUNTIME = {'Authorization': 'Bearer runtime-glossary-token'}


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    rate_limiter.reset()
    yield


def _user(prefix: str, **kwargs):
    suffix = uuid.uuid4().hex[:8]
    return create_test_user(username=f'{prefix}-{suffix}', email=f'{prefix}-{suffix}@example.com', **kwargs)


def _term() -> str:
    # Unique per test: the suite shares one database.
    return f'KV{uuid.uuid4().hex[:6].upper()}'


def _space(owner_id: str, *, readers=(), members=()) -> tuple[str, str]:
    slug = f'glossar-{uuid.uuid4().hex[:8]}'
    with TestingSessionLocal() as db:
        collection = add_legacy_collection(db, owner_id=owner_id, read_users=list(readers), slug=slug, name=f'Bereich {slug}')
        for user_id in members:
            db.add(CollectionGrant(collection_id=collection.id, user_id=user_id, role=CollectionRole.MEMBER))
        db.commit()
        return collection.id, slug


def _approved(admin_client, term: str, meaning: str) -> str:
    resp = admin_client.post('/api/v1/glossary', json={'term': term, 'meaning': meaning, 'approve': True})
    assert resp.status_code == 201, resp.text
    assert resp.json()['status'] == 'approved'
    return resp.json()['id']


def _items(client, **params) -> dict[str, dict]:
    resp = client.get('/api/v1/glossary', params=params)
    assert resp.status_code == 200, resp.text
    return {item['id']: item for item in resp.json()['items']}


def test_user_proposes_admin_reviews_and_approved_entries_are_searchable():
    proposer = _user('gl-proposer')
    other = _user('gl-other')
    admin = _user('gl-admin', role=UserRole.ADMIN)
    proposer_client, other_client, admin_client = login_as(proposer.username), login_as(other.username), login_as(admin.username)
    term = _term()

    resp = proposer_client.post('/api/v1/glossary', json={'term': f'  {term} ', 'meaning': ' Kostenvoranschlag ', 'note': 'Vertrieb'})
    assert resp.status_code == 201, resp.text
    proposal = resp.json()
    assert (proposal['term'], proposal['meaning'], proposal['status'], proposal['own']) == (term, 'Kostenvoranschlag', 'proposed', True)

    # Visible to its author and the reviewers, not to other users yet.
    assert proposal['id'] in _items(proposer_client)
    assert proposal['id'] not in _items(other_client)
    queue = _items(admin_client, status='proposed')
    assert queue[proposal['id']]['proposed_by_name'] == proposer.username
    assert admin_client.get('/api/v1/glossary').json()['can_review'] is True
    assert proposer_client.get('/api/v1/glossary').json()['can_review'] is False

    # Same term and meaning again (case-insensitive term): duplicate.
    assert other_client.post('/api/v1/glossary', json={'term': term.lower(), 'meaning': 'kostenvoranschlag'}).status_code == 409
    # Same term, another meaning: allowed.
    second = other_client.post('/api/v1/glossary', json={'term': term, 'meaning': 'Krankenversicherung'})
    assert second.status_code == 201

    # Review is admin-only.
    for path in (f"/api/v1/glossary/{proposal['id']}/approve", f"/api/v1/glossary/{proposal['id']}/reject"):
        assert proposer_client.post(path).status_code == 403
    assert proposer_client.patch(f"/api/v1/glossary/{proposal['id']}", json={'meaning': 'x'}).status_code == 403
    assert proposer_client.delete(f"/api/v1/glossary/{proposal['id']}").status_code == 403
    assert proposer_client.post('/api/v1/glossary', json={'term': _term(), 'meaning': 'x', 'approve': True}).status_code == 403

    approved = admin_client.post(f"/api/v1/glossary/{proposal['id']}/approve")
    assert approved.status_code == 200 and approved.json()['status'] == 'approved'
    assert approved.json()['reviewed_at'] is not None
    with TestingSessionLocal() as db:
        assert db.get(GlossaryEntry, proposal['id']).reviewed_by_id == admin.id

    # Approved: searchable by everyone with catalog access.
    found = _items(other_client, q=term.lower())
    assert proposal['id'] in found and found[proposal['id']]['own'] is False
    assert found[proposal['id']]['proposed_by_name'] == ''
    assert proposal['id'] in _items(other_client, q='kostenvor')
    assert proposal['id'] not in _items(other_client, q='zzz-nomatch')

    rejected = admin_client.post(f"/api/v1/glossary/{second.json()['id']}/reject")
    assert rejected.status_code == 200 and rejected.json()['status'] == 'rejected'
    # The author still sees the outcome, others do not.
    assert _items(other_client)[second.json()['id']]['status'] == 'rejected'
    assert second.json()['id'] not in _items(proposer_client)

    edited = admin_client.patch(f"/api/v1/glossary/{proposal['id']}", json={'meaning': 'Kostenvoranschlag (Angebot)'})
    assert edited.status_code == 200 and edited.json()['meaning'] == 'Kostenvoranschlag (Angebot)'
    assert admin_client.patch(f"/api/v1/glossary/{proposal['id']}", json={'term': '   '}).status_code == 422
    assert admin_client.patch(f"/api/v1/glossary/{proposal['id']}", json={'meaning': None}).status_code == 422


def test_glossary_requires_portal_access_and_a_browser_session_to_propose():
    outsider = _user('gl-outsider', knowledge_access=False)
    outsider_client = login_as(outsider.username)
    assert outsider_client.get('/api/v1/glossary').status_code == 403
    assert outsider_client.post('/api/v1/glossary', json={'term': 'X', 'meaning': 'y'}).status_code == 403

    user = _user('gl-token')
    token = login_as(user.username).post('/api/v1/auth/tokens', json={'name': 'script'}).json()['token']
    bearer = TestClient(app, headers={**BROWSER_HEADERS, 'Authorization': f'Bearer {token}'})
    # Lookup works with a token; proposing is for people only.
    assert bearer.get('/api/v1/glossary').status_code == 200
    resp = bearer.post('/api/v1/glossary', json={'term': _term(), 'meaning': 'Kostenvoranschlag'})
    assert resp.status_code == 403


def test_space_selection_is_owner_only_and_accepts_approved_entries_only():
    owner = _user('gl-owner')
    member = _user('gl-member')
    reader = _user('gl-reader')
    stranger = _user('gl-stranger')
    admin = _user('gl-sel-admin', role=UserRole.ADMIN)
    admin_client = login_as(admin.username)
    space_id, _slug = _space(owner.id, readers=[reader.id], members=[member.id])
    approved_id = _approved(admin_client, _term(), 'Kostenvoranschlag')
    proposed_id = login_as(member.username).post('/api/v1/glossary', json={'term': _term(), 'meaning': 'Entwurf'}).json()['id']
    url = f'/api/v1/collections/{space_id}/glossary'

    owner_client = login_as(owner.username)
    assert owner_client.get(url).json() == {'items': [], 'can_edit': True}
    assert owner_client.put(url, json={'items': [{'entry_id': proposed_id}]}).status_code == 422
    assert owner_client.put(url, json={'items': [{'entry_id': 'missing'}]}).status_code == 422
    assert owner_client.put(url, json={'items': [{'entry_id': approved_id}, {'entry_id': approved_id}]}).status_code == 422

    resp = owner_client.put(url, json={'items': [{'entry_id': approved_id, 'override_meaning': '   '}]})
    assert resp.status_code == 200, resp.text
    item = resp.json()['items'][0]
    assert item['override_meaning'] is None and item['effective_meaning'] == 'Kostenvoranschlag'

    for client in (login_as(member.username), login_as(reader.username)):
        assert client.put(url, json={'items': []}).status_code == 403
        body = client.get(url).json()
        assert body['can_edit'] is False and [i['entry_id'] for i in body['items']] == [approved_id]
    assert login_as(stranger.username).get(url).status_code == 404
    assert login_as(stranger.username).put(url, json={'items': []}).status_code == 404

    # Replacing with an override, then with nothing.
    resp = owner_client.put(url, json={'items': [{'entry_id': approved_id, 'override_meaning': ' Krankenversicherung '}]})
    assert resp.json()['items'][0]['effective_meaning'] == 'Krankenversicherung'
    assert owner_client.put(url, json={'items': []}).json()['items'] == []
    with TestingSessionLocal() as db:
        assert db.scalars(select(CollectionGlossarySelection).where(CollectionGlossarySelection.collection_id == space_id)).all() == []


def test_rejecting_or_deleting_an_entry_removes_it_from_every_space():
    owner = _user('gl-cascade')
    admin = _user('gl-cascade-admin', role=UserRole.ADMIN)
    admin_client = login_as(admin.username)
    owner_client = login_as(owner.username)
    first, _ = _space(owner.id)
    second, _ = _space(owner.id)
    to_reject = _approved(admin_client, _term(), 'A')
    to_delete = _approved(admin_client, _term(), 'B')
    for space_id in (first, second):
        resp = owner_client.put(f'/api/v1/collections/{space_id}/glossary', json={'items': [{'entry_id': to_reject}, {'entry_id': to_delete}]})
        assert resp.status_code == 200

    assert admin_client.post(f'/api/v1/glossary/{to_reject}/reject').status_code == 200
    assert admin_client.delete(f'/api/v1/glossary/{to_delete}').status_code == 200
    assert admin_client.delete(f'/api/v1/glossary/{to_delete}').status_code == 404
    for space_id in (first, second):
        assert owner_client.get(f'/api/v1/collections/{space_id}/glossary').json()['items'] == []
    # Re-approving does not bring the rejected entry back into the spaces.
    assert admin_client.post(f'/api/v1/glossary/{to_reject}/approve').status_code == 200
    assert owner_client.get(f'/api/v1/collections/{first}/glossary').json()['items'] == []


def test_two_spaces_same_term_customer_meaning_and_space_override(monkeypatch):
    """Acceptance: two spaces select the same term; one keeps the customer
    meaning, the other sets its own. Runtime gets the right meaning per space."""
    monkeypatch.setattr(settings, 'chat_config_service_token', 'runtime-glossary-token')
    owner = _user('gl-accept')
    admin = _user('gl-accept-admin', role=UserRole.ADMIN)
    admin_client = login_as(admin.username)
    owner_client = login_as(owner.username)
    term = _term()
    entry_id = _approved(admin_client, term, 'Kostenvoranschlag')
    proposal_id = owner_client.post('/api/v1/glossary', json={'term': term, 'meaning': 'Nur vorgeschlagen'}).json()['id']
    sales_id, sales = _space(owner.id)
    hr_id, hr = _space(owner.id)
    assert owner_client.put(f'/api/v1/collections/{sales_id}/glossary', json={'items': [{'entry_id': entry_id}]}).status_code == 200
    assert owner_client.put(
        f'/api/v1/collections/{hr_id}/glossary', json={'items': [{'entry_id': entry_id, 'override_meaning': 'Krankenversicherung'}]}
    ).status_code == 200
    # Even a selection that bypassed the API never surfaces an unapproved entry.
    with TestingSessionLocal() as db:
        db.add(CollectionGlossarySelection(collection_id=sales_id, entry_id=proposal_id))
        db.commit()

    bare = TestClient(app)
    resp = bare.get('/api/v1/internal/glossary', params={'collections': [sales, hr, 'unknown-space']}, headers=RUNTIME)
    assert resp.status_code == 200, resp.text
    assert resp.headers['cache-control'] == 'no-store'
    by_space = {item['collection']: item for item in resp.json()['items']}
    assert set(by_space) == {sales, hr}
    assert (by_space[sales]['term'], by_space[sales]['meaning'], by_space[sales]['overridden']) == (term, 'Kostenvoranschlag', False)
    assert (by_space[hr]['term'], by_space[hr]['meaning'], by_space[hr]['overridden']) == (term, 'Krankenversicherung', True)
    assert by_space[hr]['collection_name'] == f'Bereich {hr}'

    only_sales = bare.get('/api/v1/internal/glossary', params={'collections': [sales]}, headers=RUNTIME).json()['items']
    assert [item['meaning'] for item in only_sales] == ['Kostenvoranschlag']
    assert bare.get('/api/v1/internal/glossary', headers=RUNTIME).json() == {'items': []}


def test_internal_glossary_is_runtime_only(monkeypatch):
    owner = _user('gl-internal')
    owner_client = login_as(owner.username)
    monkeypatch.setattr(settings, 'chat_config_service_token', '')
    assert TestClient(app).get('/api/v1/internal/glossary', headers=RUNTIME).status_code == 503
    monkeypatch.setattr(settings, 'chat_config_service_token', 'runtime-glossary-token')
    monkeypatch.setattr(settings, 'knowledge_ingest_api_token', 'knowledge-token')
    assert TestClient(app).get('/api/v1/internal/glossary', headers={'Authorization': 'Bearer knowledge-token'}).status_code == 401
    assert owner_client.get('/api/v1/internal/glossary').status_code == 401
    token = owner_client.post('/api/v1/auth/tokens', json={'name': 'script'}).json()['token']
    assert TestClient(app).get('/api/v1/internal/glossary', headers={'Authorization': f'Bearer {token}'}).status_code == 401
