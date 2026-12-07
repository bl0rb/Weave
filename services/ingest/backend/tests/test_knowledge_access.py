"""The portal access gate (deps.require_knowledge_access): a browser session of
a non-admin without any explicit knowledge-space grant gets 403 on the portal
routers, /auth/me still answers (with `knowledge_access: false`) so the portal
can say why. Personal API tokens (pd_...) pass the same gate (no
bearer exception) and cannot be minted without access, so creating a space
of one's own can never stand in for a grant.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.api.deps import NO_KNOWLEDGE_ACCESS_DETAIL
from app.main import app
from app.models.models import Collection, CollectionGrant, CollectionRole, CollectionVisibility, Team, User, UserRole
from app.services.security import rate_limiter
from conftest import BROWSER_HEADERS, TestingSessionLocal, create_test_user, login_as


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    rate_limiter.reset()
    yield


def _user(role: UserRole = UserRole.USER, team_id: str | None = None):
    name = f'ka-{uuid.uuid4().hex[:10]}'
    create_test_user(username=name, email=f'{name}@example.com', role=role, team_id=team_id, knowledge_access=False)
    return name


def _collection(*, visibility=CollectionVisibility.RESTRICTED, grants=()) -> None:
    with TestingSessionLocal() as db:
        collection = Collection(slug=f'ka-{uuid.uuid4().hex[:10]}', name='Knowledge', visibility=visibility)
        collection.grants.extend(grants)
        db.add(collection)
        db.commit()


def test_user_without_grant_is_turned_away_but_can_see_why():
    # A public space alone does not count as access.
    _collection(visibility=CollectionVisibility.PUBLIC)
    client = login_as(_user())

    jobs = client.get('/api/v1/jobs')
    assert jobs.status_code == 403
    assert jobs.json() == {'detail': NO_KNOWLEDGE_ACCESS_DETAIL}

    me = client.get('/api/v1/auth/me')
    assert me.status_code == 200
    assert me.json()['knowledge_access'] is False


def test_user_with_person_grant_passes():
    name = _user()
    with TestingSessionLocal() as db:
        user_id = db.query(User).filter(User.username == name).one().id
    _collection(grants=[CollectionGrant(user_id=user_id, role=CollectionRole.READER)])
    client = login_as(name)

    assert client.get('/api/v1/jobs').status_code == 200
    assert client.get('/api/v1/auth/me').json()['knowledge_access'] is True


def test_user_with_team_grant_passes():
    with TestingSessionLocal() as db:
        team = Team(name=f'ka-team-{uuid.uuid4().hex[:8]}')
        db.add(team)
        db.commit()
        team_id = team.id
    _collection(grants=[CollectionGrant(team_id=team_id, role=CollectionRole.READER)])
    client = login_as(_user(team_id=team_id))

    assert client.get('/api/v1/jobs').status_code == 200


def test_admin_passes_without_grant():
    client = login_as(_user(role=UserRole.ADMIN))

    assert client.get('/api/v1/jobs').status_code == 200
    assert client.get('/api/v1/auth/me').json()['knowledge_access'] is True


def test_user_without_grant_cannot_create_a_space_of_their_own():
    """Creating a space would make the user its owner -- an
    implicit self-grant that would open the gate."""
    client = login_as(_user())

    response = client.post('/api/v1/collections', json={'name': 'Eigener Bereich', 'description': 'Zweck'})

    assert response.status_code == 403
    with TestingSessionLocal() as db:
        assert db.query(Collection).filter(Collection.name == 'Eigener Bereich').count() == 0


def test_user_without_grant_cannot_mint_an_api_token():
    client = login_as(_user())

    assert client.post('/api/v1/auth/tokens', json={'name': 'script'}).status_code == 403


def test_personal_api_token_is_gated_like_the_session():
    """No bearer exception -- a token minted while a grant existed
    stops working on the portal routers once the last grant is gone, and
    cannot create a space to regain access."""
    name = _user()
    with TestingSessionLocal() as db:
        user_id = db.query(User).filter(User.username == name).one().id
    _collection(grants=[CollectionGrant(user_id=user_id, role=CollectionRole.READER)])
    client = login_as(name)
    token = client.post('/api/v1/auth/tokens', json={'name': 'script'}).json()['token']
    bare = TestClient(app, headers=BROWSER_HEADERS)
    bearer = {'Authorization': f'Bearer {token}'}
    assert bare.get('/api/v1/jobs', headers=bearer).status_code == 200

    with TestingSessionLocal() as db:
        db.query(CollectionGrant).filter(CollectionGrant.user_id == user_id).delete()
        db.commit()

    jobs = bare.get('/api/v1/jobs', headers=bearer)
    assert jobs.status_code == 403
    assert jobs.json() == {'detail': NO_KNOWLEDGE_ACCESS_DETAIL}
    created = bare.post('/api/v1/collections', json={'name': 'Hintertuer', 'description': 'Zweck'}, headers=bearer)
    assert created.status_code == 403
