"""Invitation links to knowledge spaces (app/api/collection_invites.py,
migration 0076): owners create and revoke links; using one -- registering
or joining signed in -- only records a pending request; access exists
only after an owner approves; a link never hands out `owner`; members and
readers cannot create links at all.
"""

import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError

from app.api.collection_invites import INVALID_INVITE_DETAIL
from app.api.deps import NO_KNOWLEDGE_ACCESS_DETAIL
from app.core.config import settings
from app.main import app
from app.models.models import (
    Collection,
    CollectionGrant,
    CollectionInvite,
    CollectionJoinRequest,
    CollectionRole,
    JoinRequestStatus,
    UserRole,
)
from app.services.security import rate_limiter
from conftest import BROWSER_HEADERS, TestingSessionLocal, create_test_user, login_as


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    rate_limiter.reset()
    yield


def _user(prefix: str, **kwargs):
    suffix = uuid.uuid4().hex[:8]
    return create_test_user(username=f'{prefix}-{suffix}', email=f'{prefix}-{suffix}@example.com', **kwargs)


def _space(owner_client: TestClient, name: str | None = None) -> dict:
    resp = owner_client.post(
        '/api/v1/collections', json={'name': name or f'Invite {uuid.uuid4().hex[:8]}', 'description': 'Purpose'}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _grant(collection_id: str, user_id: str, role: CollectionRole) -> None:
    with TestingSessionLocal() as db:
        db.add(CollectionGrant(collection_id=collection_id, user_id=user_id, role=role))
        db.commit()


def _create_invite(owner_client: TestClient, collection_id: str, role: str = 'reader', **extra):
    return owner_client.post(f'/api/v1/collections/{collection_id}/invites', json={'role': role, **extra})


def _anonymous() -> TestClient:
    return TestClient(app, headers=BROWSER_HEADERS)


def _register(token: str, prefix: str = 'inv-new'):
    suffix = uuid.uuid4().hex[:8]
    client = _anonymous()
    resp = client.post('/api/v1/auth/invites/register', json={
        'token': token, 'username': f'{prefix}-{suffix}', 'password': 'Sup3rSecret!',
    })
    return client, resp


def _user_grant(collection_id: str, user_id: str) -> CollectionRole | None:
    with TestingSessionLocal() as db:
        return db.scalar(select(CollectionGrant.role).where(
            CollectionGrant.collection_id == collection_id, CollectionGrant.user_id == user_id
        ))


# --- create, list, revoke ----------------------------------------------------

def test_owner_creates_lists_and_revokes_a_link_and_a_revoked_link_stops_working():
    owner_client = login_as(_user('inv-owner').username)
    space = _space(owner_client)

    created = _create_invite(owner_client, space['collection_id'], 'member', expires_in_days=7)
    assert created.status_code == 201, created.text
    body = created.json()
    token = body['token']
    assert token.startswith('wsi_') and len(token) > 40
    assert body['invite']['role'] == 'member'
    assert body['invite']['expires_at'] is not None

    # Stored only as its sha256: no column holds the raw token.
    with TestingSessionLocal() as db:
        row = db.get(CollectionInvite, body['invite']['id'])
        assert row.token_hash == hashlib.sha256(token.encode()).hexdigest()
        assert token not in {str(value) for value in vars(row).values()}

    listed = owner_client.get(f"/api/v1/collections/{space['collection_id']}/invites")
    assert listed.status_code == 200
    assert [item['id'] for item in listed.json()['items']] == [body['invite']['id']]
    assert 'token' not in listed.json()['items'][0]

    preview = _anonymous().post('/api/v1/auth/invites/inspect', json={'token': token})
    assert preview.status_code == 200, preview.text
    assert preview.json()['collection_name'] == space['name']
    assert preview.json()['role'] == 'member'

    deleted = owner_client.delete(f"/api/v1/collections/{space['collection_id']}/invites/{body['invite']['id']}")
    assert deleted.status_code == 204
    assert owner_client.get(f"/api/v1/collections/{space['collection_id']}/invites").json()['items'] == []

    # Revoked: inspecting, registering and joining all fail the same way.
    assert _anonymous().post('/api/v1/auth/invites/inspect', json={'token': token}).json()['detail'] == INVALID_INVITE_DETAIL
    _, registered = _register(token)
    assert registered.status_code == 404
    joiner = login_as(_user('inv-revoked-joiner').username)
    assert joiner.post('/api/v1/auth/invites/join', json={'token': token}).status_code == 404


def test_expired_and_unknown_links_are_rejected_alike():
    owner_client = login_as(_user('inv-exp-owner').username)
    space = _space(owner_client)
    token = _create_invite(owner_client, space['collection_id'], expires_in_days=1).json()['token']
    with TestingSessionLocal() as db:
        invite = db.scalar(select(CollectionInvite).where(CollectionInvite.collection_id == space['collection_id']))
        invite.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
    for candidate in (token, 'wsi_unknown', 'not-a-token'):
        resp = _anonymous().post('/api/v1/auth/invites/inspect', json={'token': candidate})
        assert resp.status_code == 404
        assert resp.json()['detail'] == INVALID_INVITE_DETAIL
    _, registered = _register(token)
    assert registered.status_code == 404
    listed = owner_client.get(f"/api/v1/collections/{space['collection_id']}/invites").json()['items']
    assert listed[0]['expired'] is True


def test_link_lifetime_is_bounded():
    owner_client = login_as(_user('inv-life-owner').username)
    space = _space(owner_client)
    assert _create_invite(owner_client, space['collection_id'], expires_in_days=0).status_code == 422
    assert _create_invite(owner_client, space['collection_id'], expires_in_days=366).status_code == 422
    assert _create_invite(owner_client, space['collection_id']).json()['invite']['expires_at'] is None


# --- who may create links: owners only, never the owner role -------------------

def test_no_link_ever_grants_the_owner_role():
    owner_client = login_as(_user('inv-noowner').username)
    space = _space(owner_client)
    resp = _create_invite(owner_client, space['collection_id'], 'owner')
    assert resp.status_code == 422
    assert owner_client.get(f"/api/v1/collections/{space['collection_id']}/invites").json()['items'] == []

    # The database refuses it too, for links and for requests.
    with TestingSessionLocal() as db:
        db.add(CollectionInvite(collection_id=space['collection_id'], token_hash='x' * 64, role=CollectionRole.OWNER))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        person = _user('inv-noowner-req')
        db.add(CollectionJoinRequest(collection_id=space['collection_id'], user_id=person.id, role=CollectionRole.OWNER))
        with pytest.raises(IntegrityError):
            db.commit()


@pytest.mark.parametrize('role', [CollectionRole.MEMBER, CollectionRole.READER])
def test_members_and_readers_cannot_create_or_manage_links_or_requests(role):
    owner_client = login_as(_user('inv-mgr-owner').username)
    space = _space(owner_client)
    other = _user(f'inv-mgr-{role.value}')
    _grant(space['collection_id'], other.id, role)
    other_client = login_as(other.username)
    base = f"/api/v1/collections/{space['collection_id']}"

    for invite_role in ('reader', 'member'):
        assert _create_invite(other_client, space['collection_id'], invite_role).status_code == 403
    assert other_client.get(f'{base}/invites').status_code == 403
    assert other_client.get(f'{base}/join-requests').status_code == 403

    token = _create_invite(owner_client, space['collection_id']).json()['token']
    invite_id = owner_client.get(f'{base}/invites').json()['items'][0]['id']
    assert other_client.delete(f'{base}/invites/{invite_id}').status_code == 403
    _, registered = _register(token)
    request_id = registered.json()['request']['id']
    assert other_client.post(f'{base}/join-requests/{request_id}/approve', json={'role': 'reader'}).status_code == 403
    assert other_client.post(f'{base}/join-requests/{request_id}/reject').status_code == 403
    assert other_client.get('/api/v1/join-requests').json()['items'] == []


def test_a_stranger_does_not_even_learn_the_space_exists():
    owner_client = login_as(_user('inv-stranger-owner').username)
    space = _space(owner_client)
    stranger = login_as(_user('inv-stranger').username)
    assert _create_invite(stranger, space['collection_id']).status_code == 404
    assert stranger.get(f"/api/v1/collections/{space['collection_id']}/invites").status_code == 404


def test_an_api_token_cannot_create_links():
    owner = _user('inv-token-owner')
    owner_client = login_as(owner.username)
    space = _space(owner_client)
    token = owner_client.post('/api/v1/auth/tokens', json={'name': 'script'}).json()['token']
    bearer = TestClient(app, headers={**BROWSER_HEADERS, 'Authorization': f'Bearer {token}'})
    resp = _create_invite(bearer, space['collection_id'])
    assert resp.status_code == 403
    assert 'browser session' in resp.json()['detail']


def test_admins_manage_links_of_every_space():
    owner_client = login_as(_user('inv-admin-space').username)
    space = _space(owner_client)
    admin_client = login_as(_user('inv-admin', role=UserRole.ADMIN).username)
    assert _create_invite(admin_client, space['collection_id'], 'member').status_code == 201


# --- using a link creates a pending request; access only after approval --------

def test_registration_creates_a_pending_request_without_any_access():
    owner = _user('inv-reg-owner')
    owner_client = login_as(owner.username)
    space = _space(owner_client)
    token = _create_invite(owner_client, space['collection_id'], 'reader').json()['token']

    client, resp = _register(token)
    assert resp.status_code == 201, resp.text
    assert resp.json()['status'] == 'pending'
    assert resp.json()['request']['status'] == 'pending'
    assert resp.json()['request']['collection_name'] == space['name']

    # Signed in, but no grant: the portal turns the account away.
    me = client.get('/api/v1/auth/me')
    assert me.status_code == 200
    assert me.json()['knowledge_access'] is False
    new_user_id = me.json()['id']
    blocked = client.get(f"/api/v1/collections/{space['collection_id']}")
    assert blocked.status_code == 403
    assert blocked.json()['detail'] == NO_KNOWLEDGE_ACCESS_DETAIL
    assert _user_grant(space['collection_id'], new_user_id) is None
    own = client.get('/api/v1/auth/join-requests').json()['items']
    assert [(item['collection_name'], item['status'], item['role']) for item in own] == [(space['name'], 'pending', 'reader')]

    # The owners' overview lists it -- without personal fields like the email.
    overview = owner_client.get('/api/v1/join-requests').json()['items']
    entry = next(item for item in overview if item['user_id'] == new_user_id)
    assert entry['registered_via_invite'] is True
    assert entry['account_type'] == 'local'
    assert 'email' not in entry
    space_list = owner_client.get(f"/api/v1/collections/{space['collection_id']}/join-requests").json()['items']
    assert [item['id'] for item in space_list] == [entry['id']]
    assert owner_client.get(f"/api/v1/collections/{space['collection_id']}/invites").json()['items'][0]['pending_count'] == 1


def test_registration_refuses_taken_usernames_and_takes_no_email():
    owner_client = login_as(_user('inv-dup-owner').username)
    space = _space(owner_client)
    token = _create_invite(owner_client, space['collection_id']).json()['token']
    existing = _user('inv-dup-existing')
    taken = _anonymous().post('/api/v1/auth/invites/register', json={
        'token': token, 'username': existing.username.upper(), 'password': 'Sup3rSecret!',
    })
    assert taken.status_code == 409
    bad = _anonymous().post('/api/v1/auth/invites/register', json={
        'token': token, 'username': 'a@b', 'password': 'Sup3rSecret!',
    })
    assert bad.status_code == 422


def test_registration_never_claims_a_real_email_address():
    """An unverified address would let a link holder take a colleague's
    email and block that colleague's first SSO sign-in (unique users.email)."""
    owner_client = login_as(_user('inv-mail-owner').username)
    space = _space(owner_client)
    token = _create_invite(owner_client, space['collection_id']).json()['token']
    client = _anonymous()
    resp = client.post('/api/v1/auth/invites/register', json={
        'token': token, 'username': 'Mail.Squatter', 'password': 'Sup3rSecret!', 'email': 'ceo@corp.example',
    })
    assert resp.status_code == 201, resp.text
    me = client.get('/api/v1/auth/me').json()
    assert me['username'] == 'mail.squatter'
    assert me['email'] == 'mail.squatter@invite.invalid'


def test_approval_grants_exactly_the_link_role_and_only_then_access():
    owner = _user('inv-appr-owner')
    owner_client = login_as(owner.username)
    space = _space(owner_client)
    token = _create_invite(owner_client, space['collection_id'], 'member').json()['token']
    client, resp = _register(token)
    request_id = resp.json()['request']['id']
    user_id = client.get('/api/v1/auth/me').json()['id']

    approved = owner_client.post(
        f"/api/v1/collections/{space['collection_id']}/join-requests/{request_id}/approve", json={'role': 'member'}
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()['status'] == 'approved'
    assert approved.json()['decided_by'] == owner.username
    assert _user_grant(space['collection_id'], user_id) == CollectionRole.MEMBER

    assert client.get('/api/v1/auth/me').json()['knowledge_access'] is True
    detail = client.get(f"/api/v1/collections/{space['collection_id']}")
    assert detail.status_code == 200
    assert detail.json()['role'] == 'member'
    assert detail.json()['can_manage'] is False
    assert client.get('/api/v1/auth/join-requests').json()['items'][0]['status'] == 'approved'

    # The registry the chat and retrieval read now names the person.
    admin_client = login_as(_user('inv-appr-admin', role=UserRole.ADMIN).username)
    registry = admin_client.get('/api/v1/collections/registry').json()['items']
    assert user_id in next(item for item in registry if item['slug'] == space['slug'])['read_users']

    # Decided once, for good.
    again = owner_client.post(f"/api/v1/collections/{space['collection_id']}/join-requests/{request_id}/reject")
    assert again.status_code == 409
    assert owner_client.get('/api/v1/join-requests').json()['items'] == []


def test_rejection_grants_nothing():
    owner_client = login_as(_user('inv-rej-owner').username)
    space = _space(owner_client)
    token = _create_invite(owner_client, space['collection_id'], 'member').json()['token']
    client, resp = _register(token)
    request_id = resp.json()['request']['id']
    user_id = client.get('/api/v1/auth/me').json()['id']

    rejected = owner_client.post(f"/api/v1/collections/{space['collection_id']}/join-requests/{request_id}/reject")
    assert rejected.status_code == 200
    assert rejected.json()['status'] == 'rejected'
    assert _user_grant(space['collection_id'], user_id) is None
    assert client.get('/api/v1/auth/me').json()['knowledge_access'] is False
    assert client.get(f"/api/v1/collections/{space['collection_id']}").status_code == 403
    assert owner_client.post(
        f"/api/v1/collections/{space['collection_id']}/join-requests/{request_id}/approve",
        json={'role': 'member'},
    ).status_code == 409
    assert _user_grant(space['collection_id'], user_id) is None


def test_signed_in_users_join_through_a_pending_request_too():
    owner_client = login_as(_user('inv-join-owner').username)
    space = _space(owner_client)
    token = _create_invite(owner_client, space['collection_id'], 'reader').json()['token']
    # An existing account with access to another space only.
    joiner = _user('inv-join-existing')
    joiner_client = login_as(joiner.username)

    resp = joiner_client.post('/api/v1/auth/invites/join', json={'token': token})
    assert resp.status_code == 200, resp.text
    assert resp.json()['status'] == 'pending'
    assert joiner_client.get(f"/api/v1/collections/{space['collection_id']}").status_code == 404
    assert _user_grant(space['collection_id'], joiner.id) is None
    entry = next(item for item in owner_client.get('/api/v1/join-requests').json()['items'] if item['user_id'] == joiner.id)
    assert entry['registered_via_invite'] is False

    assert owner_client.post(
        f"/api/v1/collections/{space['collection_id']}/join-requests/{entry['id']}/approve",
        json={'role': 'reader'},
    ).status_code == 200
    assert joiner_client.get(f"/api/v1/collections/{space['collection_id']}").json()['role'] == 'reader'


def test_joining_never_lowers_and_approval_never_lowers_an_existing_grant():
    owner = _user('inv-keep-owner')
    owner_client = login_as(owner.username)
    space = _space(owner_client)
    reader_token = _create_invite(owner_client, space['collection_id'], 'reader').json()['token']
    member_token = _create_invite(owner_client, space['collection_id'], 'member').json()['token']

    # The owner using a reader link: already holds more, nothing changes.
    assert owner_client.post('/api/v1/auth/invites/join', json={'token': reader_token}).json() == {
        'status': 'active', 'request': None,
    }
    assert _user_grant(space['collection_id'], owner.id) == CollectionRole.OWNER

    # A reader using a member link: pending, and raised to member on approval.
    reader = _user('inv-keep-reader')
    _grant(space['collection_id'], reader.id, CollectionRole.READER)
    reader_client = login_as(reader.username)
    resp = reader_client.post('/api/v1/auth/invites/join', json={'token': member_token})
    assert resp.json()['status'] == 'pending'
    assert _user_grant(space['collection_id'], reader.id) == CollectionRole.READER
    owner_client.post(
        f"/api/v1/collections/{space['collection_id']}/join-requests/{resp.json()['request']['id']}/approve",
        json={'role': 'member'},
    )
    assert _user_grant(space['collection_id'], reader.id) == CollectionRole.MEMBER


def test_a_rejected_person_can_ask_again_through_a_valid_link():
    owner_client = login_as(_user('inv-again-owner').username)
    space = _space(owner_client)
    token = _create_invite(owner_client, space['collection_id']).json()['token']
    client, resp = _register(token)
    request_id = resp.json()['request']['id']
    owner_client.post(f"/api/v1/collections/{space['collection_id']}/join-requests/{request_id}/reject")

    again = client.post('/api/v1/auth/invites/join', json={'token': token})
    assert again.json()['status'] == 'pending'
    assert again.json()['request']['id'] == request_id
    with TestingSessionLocal() as db:
        row = db.get(CollectionJoinRequest, request_id)
        assert row.status == JoinRequestStatus.PENDING
        assert row.decided_at is None


def test_revoking_a_link_keeps_its_requests_for_the_owner_to_decide():
    owner_client = login_as(_user('inv-keep-req-owner').username)
    space = _space(owner_client)
    created = _create_invite(owner_client, space['collection_id']).json()
    _, resp = _register(created['token'])
    owner_client.delete(f"/api/v1/collections/{space['collection_id']}/invites/{created['invite']['id']}")
    pending = owner_client.get(f"/api/v1/collections/{space['collection_id']}/join-requests").json()['items']
    assert [item['id'] for item in pending] == [resp.json()['request']['id']]


def test_deactivated_accounts_cannot_be_approved():
    owner_client = login_as(_user('inv-inactive-owner').username)
    space = _space(owner_client)
    token = _create_invite(owner_client, space['collection_id']).json()['token']
    client, resp = _register(token)
    user_id = client.get('/api/v1/auth/me').json()['id']
    with TestingSessionLocal() as db:
        from app.models.models import User
        db.get(User, user_id).is_active = False
        db.commit()
    approved = owner_client.post(
        f"/api/v1/collections/{space['collection_id']}/join-requests/{resp.json()['request']['id']}/approve",
        json={'role': 'reader'},
    )
    assert approved.status_code == 409
    assert _user_grant(space['collection_id'], user_id) is None


def test_deleting_the_space_removes_its_links_and_requests():
    owner_client = login_as(_user('inv-del-owner').username)
    space = _space(owner_client)
    token = _create_invite(owner_client, space['collection_id']).json()['token']
    _register(token)
    assert owner_client.delete(f"/api/v1/collections/{space['collection_id']}").status_code == 200
    with TestingSessionLocal() as db:
        assert db.get(Collection, space['collection_id']) is None
        assert db.scalar(select(CollectionInvite).where(CollectionInvite.collection_id == space['collection_id'])) is None
        assert db.scalar(
            select(CollectionJoinRequest).where(CollectionJoinRequest.collection_id == space['collection_id'])
        ) is None
    assert _anonymous().post('/api/v1/auth/invites/inspect', json={'token': token}).status_code == 404


def test_approval_refuses_a_request_whose_role_changed_after_the_owner_saw_it():
    owner_client = login_as(_user('inv-stale-owner').username)
    space = _space(owner_client)
    reader_token = _create_invite(owner_client, space['collection_id'], 'reader').json()['token']
    member_token = _create_invite(owner_client, space['collection_id'], 'member').json()['token']
    client, resp = _register(reader_token)
    request_id = resp.json()['request']['id']
    user_id = client.get('/api/v1/auth/me').json()['id']
    # The owner looks at a reader request; meanwhile the person switches links.
    assert client.post('/api/v1/auth/invites/join', json={'token': member_token}).json()['status'] == 'pending'

    base = f"/api/v1/collections/{space['collection_id']}/join-requests/{request_id}"
    stale = owner_client.post(f'{base}/approve', json={'role': 'reader'})
    assert stale.status_code == 409
    assert _user_grant(space['collection_id'], user_id) is None
    assert owner_client.post(f'{base}/approve', json={'role': 'owner'}).status_code == 422
    assert owner_client.post(f'{base}/approve').status_code == 422
    assert owner_client.post(f'{base}/approve', json={'role': 'member'}).status_code == 200
    assert _user_grant(space['collection_id'], user_id) == CollectionRole.MEMBER


def test_an_account_registered_through_a_link_stays_marked_in_other_spaces():
    owner_client = login_as(_user('inv-mark-owner').username)
    first = _space(owner_client)
    second = _space(owner_client)
    client, _ = _register(_create_invite(owner_client, first['collection_id']).json()['token'])
    token = _create_invite(owner_client, second['collection_id']).json()['token']
    assert client.post('/api/v1/auth/invites/join', json={'token': token}).json()['status'] == 'pending'
    entry = owner_client.get(f"/api/v1/collections/{second['collection_id']}/join-requests").json()['items'][0]
    assert entry['registered_via_invite'] is True


# --- migration ----------------------------------------------------------------

def test_0076_round_trip(tmp_path, monkeypatch):
    from test_migrations import _alembic_config, _build_legacy_metadata

    db_url = f'sqlite:///{tmp_path / "invites.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, 'head')
    tables = set(inspect(engine).get_table_names())
    assert {'collection_invites', 'collection_join_requests'} <= tables
    command.downgrade(cfg, '0075_mcp_client_certificates')
    tables = set(inspect(engine).get_table_names())
    assert 'collection_invites' not in tables and 'collection_join_requests' not in tables
    command.upgrade(cfg, 'head')
    assert 'collection_invites' in inspect(engine).get_table_names()
    engine.dispose()
