"""Tests for the Step 2 auth API: setup, local login/logout, /me, the
/auth/admin/* management surface, origin_guard (CSRF), and the OIDC
authorize/callback dance.

Uses the same TestClient/DB wiring as test_api.py (see conftest.py), but
constructs its own fresh `TestClient(app)` per test (see `client` fixture
below) rather than the shared module-level client, so each test gets an
isolated cookie jar -- session/OIDC-state cookies from one test must never
leak into another.
"""

import base64
import hashlib
import hmac
import json
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient
from joserfc import jwt as joserfc_jwt
from joserfc.jwk import KeySet, RSAKey
from sqlalchemy import func, select

import app.api.auth as auth_module
from app.core.config import settings
from app.main import app
from app.models.models import (
    AuthProvider,
    BotGrant,
    BotRole,
    Collection,
    CollectionGrant,
    CollectionRole,
    Job,
    JobStatus,
    LoginHandoffCode,
    ManagedBot,
    Session as SessionModel,
    Team,
    User,
    UserRole,
    WorkerLogEntry,
    user_teams,
)
from app.services.collection_access import registry_acl
from app.services.security import encrypt_client_secret, hash_password, rate_limiter
from conftest import BROWSER_HEADERS, TestingSessionLocal, grant_knowledge_access


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    # /setup, /login, and the OIDC endpoints all call enforce_rate_limit,
    # which is backed by a single shared Redis counter keyed by client host
    # (TestClient always presents as "testclient"). Reset it before every
    # test in this module so test order/volume here can never trip a false
    # 429 for a later test, and so it doesn't inherit noise from test_api.py
    # if these modules run in the same process.
    rate_limiter.reset()
    yield


@pytest.fixture
def client() -> TestClient:
    """A fresh cookie jar per test. `app.dependency_overrides[get_db]` is
    already wired up once, process-wide, in conftest.py."""
    return TestClient(app, headers=BROWSER_HEADERS)


def _db():
    return TestingSessionLocal()


def test_user_response_preserves_legacy_primary_team_and_explicit_reader(client):
    _wipe_users_and_sessions()
    user = _create_user(username='legacy-member', email='legacy-member@example.com')
    with _db() as db:
        team = Team(name='legacy-response-team')
        db.add(team)
        db.flush()
        member = db.get(User, user.id)
        member.team_id = team.id
        db.flush()
        response = auth_module._user_response(member, db)
        assert response.team_ids == [team.id]
        assert response.team_roles == {team.id: 'member'}
        db.execute(user_teams.insert().values(user_id=member.id, team_id=team.id, role='reader'))
        response = auth_module._user_response(member, db)
        assert response.team_ids == [team.id]
        assert response.team_roles == {team.id: 'reader'}
        db.commit()
        team_id = team.id
    signed_in = _login(client, user.username, 'CorrectHorse1')
    assert signed_in.status_code == 200, signed_in.text
    assert signed_in.json()['team_roles'] == {team_id: 'reader'}
    current_user = client.get('/api/v1/auth/me')
    assert current_user.status_code == 200
    assert current_user.json()['team_roles'] == {team_id: 'reader'}


def test_handoff_identity_requires_service_secret_and_returns_current_memberships(client, monkeypatch):
    _wipe_users_and_sessions()
    monkeypatch.setattr(settings, 'handoff_secret', 'identity-service-secret')
    user = _create_user(username='identity-reader', email='identity@example.com')
    with _db() as db:
        member = db.get(User, user.id)
        teams = [Team(name='identity-a'), Team(name='identity-b')]
        db.add_all(teams)
        db.flush()
        member.team_id = teams[0].id
        member.memberships = teams
        db.commit()
        team_ids = {team.id for team in teams}
    url = f'/api/v1/auth/handoff/identity/{user.id}'
    assert client.get(url).status_code == 401
    assert client.get(url, headers={'X-Weave-Handoff-Secret': 'wrong'}).status_code == 401
    headers = {'X-Weave-Handoff-Secret': 'identity-service-secret'}
    response = client.get(url, headers=headers)
    assert response.status_code == 200
    # Team ids, never names.
    assert set(response.json()['teams']) == team_ids
    with _db() as db:
        db.get(User, user.id).is_active = False
        db.commit()
    assert client.get(url, headers=headers).status_code == 404
    monkeypatch.setattr(settings, 'handoff_secret', '')
    assert client.get(url, headers=headers).status_code == 503


def test_deployment_admin_bootstrap_is_idempotent(monkeypatch, client):
    _wipe_users_and_sessions()
    monkeypatch.setattr(settings, 'bootstrap_admin_username', 'deployment-admin')
    monkeypatch.setattr(settings, 'bootstrap_admin_email', 'deployment@example.com')
    monkeypatch.setattr(settings, 'bootstrap_admin_password', 'DeploymentPassw0rd')
    with _db() as db:
        auth_module.bootstrap_admin(db)
        admin = db.scalar(select(User).where(User.username == 'deployment-admin'))
        assert admin.role == UserRole.ADMIN
        initial_hash = admin.password_hash
        monkeypatch.setattr(settings, 'bootstrap_admin_password', 'ChangedPassw0rd')
        auth_module.bootstrap_admin(db)
        db.refresh(admin)
        assert admin.password_hash == initial_hash
        assert len(db.scalars(select(User)).all()) == 1
    login = _login(client, 'deployment-admin', 'DeploymentPassw0rd')
    assert login.status_code == 200 and login.json()['role'] == 'admin'
    _wipe_users_and_sessions()


def test_deployment_admin_bootstrap_rejects_partial_configuration(monkeypatch):
    monkeypatch.setattr(settings, 'bootstrap_admin_username', 'deployment-admin')
    monkeypatch.setattr(settings, 'bootstrap_admin_email', '')
    monkeypatch.setattr(settings, 'bootstrap_admin_password', '')
    with _db() as db, pytest.raises(RuntimeError, match='configured together'):
        auth_module.bootstrap_admin(db)


def _wipe_users_and_sessions() -> None:
    db = _db()
    try:
        db.query(SessionModel).delete()
        db.query(User).delete()
        db.commit()
    finally:
        db.close()


def _wipe_worker_logs() -> None:
    # Local/OIDC logins now write worker_log_entries rows (see
    # _log_auth_event in app/api/auth.py); tests that assert exact counts
    # against this table need a clean slate, since it isn't reset between
    # tests the way users/sessions are above.
    db = _db()
    try:
        db.query(WorkerLogEntry).delete()
        db.commit()
    finally:
        db.close()


def _create_user(
    *,
    username: str,
    email: str,
    password: str | None = 'CorrectHorse1',
    role: UserRole = UserRole.USER,
    is_active: bool = True,
    oidc_provider_id: str | None = None,
    oidc_subject: str | None = None,
) -> User:
    db = _db()
    try:
        user = User(
            username=username,
            email=email,
            password_hash=hash_password(password) if password else None,
            role=role,
            is_active=is_active,
            oidc_provider_id=oidc_provider_id,
            oidc_subject=oidc_subject,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        db.expunge(user)
        return user
    finally:
        db.close()


def _login(client: TestClient, identifier: str, password: str):
    return client.post('/api/v1/auth/login', json={'identifier': identifier, 'password': password})


# --- setup --------------------------------------------------------------------

def test_there_is_no_anonymous_setup_route(client: TestClient) -> None:
    # While no user existed, anyone reaching the API first became
    # admin. The first admin now comes only from BOOTSTRAP_ADMIN_*.
    _wipe_users_and_sessions()

    assert client.get('/api/v1/auth/setup-status').status_code == 404
    resp = client.post(
        '/api/v1/auth/setup',
        json={'username': 'RootAdmin', 'email': 'root@example.com', 'password': 'SetupPassw0rd'},
    )
    assert resp.status_code in (404, 405)
    db = _db()
    try:
        assert db.scalar(select(func.count()).select_from(User)) == 0
    finally:
        db.close()


# --- local login ----------------------------------------------------------------

def test_login_success_sets_session_and_me_works(client: TestClient) -> None:
    _create_user(username='loginuser', email='loginuser@example.com', password='CorrectHorse1')

    resp = _login(client, 'loginuser', 'CorrectHorse1')
    assert resp.status_code == 200
    assert resp.json()['username'] == 'loginuser'
    assert 'weave_ingest_session' in client.cookies

    me_resp = client.get('/api/v1/auth/me')
    assert me_resp.status_code == 200
    assert me_resp.json()['email'] == 'loginuser@example.com'


def test_session_cookie_is_secure_when_the_public_url_is_https(client: TestClient, monkeypatch) -> None:
    # Behind a TLS proxy that is not in TRUSTED_PROXY_IPS the
    # request looks like plain http; an https deployment still gets Secure.
    _create_user(username='httpscookieuser', email='httpscookie@example.com', password='CorrectHorse1')
    monkeypatch.setattr(settings, 'public_api_url', 'https://ingest.example.com')

    resp = _login(client, 'httpscookieuser', 'CorrectHorse1')

    assert resp.status_code == 200
    # The `__Host-` prefix pins it to Secure, Path=/, no Domain.
    set_cookie = resp.headers['set-cookie']
    assert set_cookie.startswith('__Host-weave_ingest_session=')
    assert 'secure' in set_cookie.lower()
    assert 'path=/;' in set_cookie.lower()
    assert 'domain=' not in set_cookie.lower()

    token = resp.cookies['__Host-weave_ingest_session']
    logout = client.post('/api/v1/auth/logout', headers={'Cookie': f'__Host-weave_ingest_session={token}'})
    assert logout.status_code == 200
    cleared = logout.headers['set-cookie']
    assert cleared.startswith('__Host-weave_ingest_session=')
    assert 'secure' in cleared.lower()


def test_session_cookie_is_not_secure_on_a_plain_http_deployment(client: TestClient, monkeypatch) -> None:
    _create_user(username='plainhttpcookie', email='plainhttpcookie@example.com', password='CorrectHorse1')
    monkeypatch.setattr(settings, 'public_api_url', 'http://localhost:8000')

    resp = _login(client, 'plainhttpcookie', 'CorrectHorse1')

    assert resp.status_code == 200
    assert resp.headers['set-cookie'].startswith('weave_ingest_session=')
    assert 'secure' not in resp.headers['set-cookie'].lower()


def test_session_cookie_name_is_not_chosen_by_the_request(client: TestClient, monkeypatch) -> None:
    # Only PUBLIC_API_URL decides; a request that merely looks
    # like https (here: forwarded by a trusted proxy) keeps the plain name.
    _create_user(username='forwardedcookie', email='forwardedcookie@example.com', password='CorrectHorse1')
    monkeypatch.setattr(settings, 'public_api_url', 'http://localhost:8000')
    monkeypatch.setattr(auth_module, 'is_trusted_proxy_peer', lambda peer_ip: True)

    resp = client.post(
        '/api/v1/auth/login',
        json={'identifier': 'forwardedcookie', 'password': 'CorrectHorse1'},
        headers={'X-Forwarded-Proto': 'https'},
    )

    assert resp.status_code == 200
    assert resp.headers['set-cookie'].startswith('weave_ingest_session=')
    assert 'secure' in resp.headers['set-cookie'].lower()


def test_https_deployment_reads_only_the_prefixed_session_cookie(client: TestClient, monkeypatch) -> None:
    _create_user(username='prefixedreader', email='prefixedreader@example.com', password='CorrectHorse1')
    token = _login(client, 'prefixedreader', 'CorrectHorse1').cookies['weave_ingest_session']
    monkeypatch.setattr(settings, 'public_api_url', 'https://ingest.example.com')
    client.cookies.clear()

    assert client.get('/api/v1/auth/me', headers={'Cookie': f'weave_ingest_session={token}'}).status_code == 401
    assert client.get('/api/v1/auth/me', headers={'Cookie': f'__Host-weave_ingest_session={token}'}).status_code == 200


def test_oidc_state_cookie_is_secure_prefixed_on_an_https_deployment(client: TestClient, monkeypatch) -> None:
    _make_oidc_provider('test-oidc-state-prefix')
    monkeypatch.setattr(settings, 'public_api_url', 'https://ingest.example.com')
    monkeypatch.setattr(auth_module, 'get_discovery_document', lambda issuer_url: _DISCOVERY_DOCUMENT)

    resp = client.get('/api/v1/auth/oidc/test-oidc-state-prefix/authorize', follow_redirects=False)

    assert resp.status_code == 302
    set_cookie = resp.headers['set-cookie']
    assert set_cookie.startswith('__Secure-weave_ingest_oidc_state=')
    assert 'secure' in set_cookie.lower()
    assert 'path=/api/v1/auth/oidc' in set_cookie.lower()

    monkeypatch.setattr(settings, 'public_api_url', 'http://localhost:8000')
    plain = client.get('/api/v1/auth/oidc/test-oidc-state-prefix/authorize', follow_redirects=False)
    assert plain.headers['set-cookie'].startswith('weave_ingest_oidc_state=')


def test_login_by_email_case_insensitive(client: TestClient) -> None:
    _create_user(username='mixedcaseuser', email='MixedCase@Example.com', password='CorrectHorse1')

    resp = _login(client, 'MIXEDCASE@EXAMPLE.COM', 'CorrectHorse1')
    assert resp.status_code == 200


def test_login_wrong_password_is_generic_401(client: TestClient) -> None:
    _create_user(username='wrongpassuser', email='wrongpass@example.com', password='CorrectHorse1')

    resp = _login(client, 'wrongpassuser', 'not-the-password')
    assert resp.status_code == 401
    assert 'weave_ingest_session' not in client.cookies


def test_login_unknown_identifier_is_generic_401(client: TestClient) -> None:
    resp = _login(client, 'nobody-with-this-username', 'whatever12')
    assert resp.status_code == 401


def test_login_inactive_user_rejected(client: TestClient) -> None:
    _create_user(username='inactiveuser', email='inactive@example.com', password='CorrectHorse1', is_active=False)

    resp = _login(client, 'inactiveuser', 'CorrectHorse1')
    assert resp.status_code == 401


def test_login_oidc_only_account_rejected(client: TestClient) -> None:
    # password=None => OIDC-only account, no local password login possible.
    _create_user(username='oidconlyuser', email='oidconly@example.com', password=None)

    resp = _login(client, 'oidconlyuser', 'anything12')
    assert resp.status_code == 401


def test_login_failure_writes_worker_log_entry(client: TestClient) -> None:
    _wipe_worker_logs()
    _create_user(username='logfailuser', email='logfail@example.com', password='CorrectHorse1')

    resp = _login(client, 'logfailuser', 'wrong-password')
    assert resp.status_code == 401

    db = _db()
    try:
        rows = db.scalars(select(WorkerLogEntry).where(WorkerLogEntry.logger_name == 'app.auth')).all()
        assert len(rows) == 1
        assert rows[0].level == 'WARNING'
        assert rows[0].message == 'failed sign-in for identifier logfailuser'
    finally:
        db.close()


# --- logout / me ------------------------------------------------------------------

def test_logout_revokes_session(client: TestClient) -> None:
    _create_user(username='logoutuser', email='logoutuser@example.com', password='CorrectHorse1')
    _login(client, 'logoutuser', 'CorrectHorse1')
    assert client.get('/api/v1/auth/me').status_code == 200

    logout_resp = client.post('/api/v1/auth/logout')
    assert logout_resp.status_code == 200

    # The cookie the client still has on file is now invalid server-side --
    # the session row backing it was deleted, not merely expired locally.
    me_resp = client.get('/api/v1/auth/me')
    assert me_resp.status_code == 401


def test_me_requires_authentication(client: TestClient) -> None:
    resp = client.get('/api/v1/auth/me')
    assert resp.status_code == 401


def test_protected_business_route_requires_authentication(client: TestClient) -> None:
    # The global secure-by-default gate applies to the pre-existing
    # job/folder router too, not just /auth/*.
    resp = client.get('/api/v1/jobs')
    assert resp.status_code == 401


# --- admin CRUD authz -------------------------------------------------------------

def test_admin_users_endpoint_requires_admin_role(client: TestClient) -> None:
    _create_user(username='plainuser', email='plainuser@example.com', password='CorrectHorse1', role=UserRole.USER)
    _login(client, 'plainuser', 'CorrectHorse1')

    resp = client.get('/api/v1/auth/admin/users')
    assert resp.status_code == 403


def test_admin_users_endpoint_works_for_admin(client: TestClient) -> None:
    _create_user(username='workingadmin', email='workingadmin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    _login(client, 'workingadmin', 'CorrectHorse1')

    resp = client.get('/api/v1/auth/admin/users')
    assert resp.status_code == 200
    usernames = [item['username'] for item in resp.json()['items']]
    assert 'workingadmin' in usernames


def test_admin_can_create_team_and_assign_user(client: TestClient) -> None:
    _create_user(username='teamadmin', email='teamadmin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    target = _create_user(username='teammember', email='teammember@example.com', password='CorrectHorse1')
    _login(client, 'teamadmin', 'CorrectHorse1')

    team_resp = client.post('/api/v1/auth/admin/teams', json={'name': 'Finance Team'})
    assert team_resp.status_code == 201
    team_id = team_resp.json()['id']

    update_resp = client.patch(f'/api/v1/auth/admin/users/{target.id}', json={'team_id': team_id})
    assert update_resp.status_code == 200
    assert update_resp.json()['team_id'] == team_id


def _session_and_token_counts(user_id: str) -> tuple[int, int]:
    with _db() as db:
        sessions = db.scalar(select(func.count()).select_from(SessionModel).where(SessionModel.user_id == user_id))
        tokens = db.scalar(
            select(func.count()).select_from(auth_module.ApiToken).where(auth_module.ApiToken.user_id == user_id)
        )
    return sessions, tokens


def test_admin_password_change_revokes_target_sessions_and_api_tokens(client: TestClient) -> None:
    suffix = uuid.uuid4().hex[:6]
    _create_user(username=f'pwadmin-{suffix}', email=f'pwadmin-{suffix}@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    target = _create_user(username=f'pwtarget-{suffix}', email=f'pwtarget-{suffix}@example.com', password='CorrectHorse1')
    grant_knowledge_access(target.id, slug=f'access-pwtarget-{suffix}')
    target_client = TestClient(app, headers=BROWSER_HEADERS)
    assert _login(target_client, target.username, 'CorrectHorse1').status_code == 200
    assert target_client.post('/api/v1/auth/tokens', json={'name': 'script'}).status_code == 201
    _login(client, f'pwadmin-{suffix}', 'CorrectHorse1')

    # A PATCH without a password leaves sessions and tokens alone.
    assert client.patch(f'/api/v1/auth/admin/users/{target.id}', json={'role': 'user'}).status_code == 200
    assert _session_and_token_counts(target.id) == (1, 1)
    assert target_client.get('/api/v1/auth/me').status_code == 200

    resp = client.patch(f'/api/v1/auth/admin/users/{target.id}', json={'password': 'BrandNewHorse2'})
    assert resp.status_code == 200, resp.text
    assert _session_and_token_counts(target.id) == (0, 0)
    assert target_client.get('/api/v1/auth/me').status_code == 401
    # The acting admin is unaffected.
    assert client.get('/api/v1/auth/me').status_code == 200


def test_admin_own_password_change_keeps_current_session_only(client: TestClient) -> None:
    suffix = uuid.uuid4().hex[:6]
    admin = _create_user(username=f'pwself-{suffix}', email=f'pwself-{suffix}@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    other_device = TestClient(app, headers=BROWSER_HEADERS)
    assert _login(other_device, admin.username, 'CorrectHorse1').status_code == 200
    _login(client, admin.username, 'CorrectHorse1')
    assert client.post('/api/v1/auth/tokens', json={'name': 'script'}).status_code == 201
    assert _session_and_token_counts(admin.id) == (2, 1)

    resp = client.patch(f'/api/v1/auth/admin/users/{admin.id}', json={'password': 'BrandNewHorse2'})
    assert resp.status_code == 200, resp.text
    assert _session_and_token_counts(admin.id) == (1, 0)
    assert client.get('/api/v1/auth/me').status_code == 200
    assert other_device.get('/api/v1/auth/me').status_code == 401


def test_renaming_team_keeps_collection_and_bot_permissions(client: TestClient, monkeypatch) -> None:
    _create_user(username='renameadmin', email='renameadmin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    with _db() as db:
        team = Team(name='Old Team')
        db.add(team)
        db.flush()
        collection = Collection(slug='rename-team-collection', name='Knowledge')
        collection.grants.append(CollectionGrant(team_id=team.id, role=CollectionRole.READER))
        bot = ManagedBot(id='rename-team-bot', name='Bot')
        bot.grants.append(BotGrant(team_id=team.id, role=BotRole.USER))
        db.add_all([collection, bot])
        db.commit()
        team_id = team.id
    _login(client, 'renameadmin', 'CorrectHorse1')
    notified: list[str] = []
    monkeypatch.setattr(auth_module.publication_tasks, 'publication_configured', lambda: True)
    monkeypatch.setattr(auth_module.publication_tasks.notify_collection_registry_changed, 'delay', notified.append)

    response = client.patch(f'/api/v1/auth/admin/teams/{team_id}', json={'name': 'New Team'})

    assert response.status_code == 200
    with _db() as db:
        # Other services know the team by its id, so a rename
        # changes nothing they see and needs no registry re-pull.
        assert registry_acl(db.get(Collection, collection.id))[0] == [team_id]
        assert [grant.team_id for grant in db.get(ManagedBot, bot.id).grants] == [team_id]
    assert notified == []


def test_deleting_team_removes_its_collection_grants(client: TestClient, monkeypatch) -> None:
    _create_user(username='deleteteamadmin', email='deleteteamadmin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    with _db() as db:
        team = Team(name='Doomed Team')
        other = Team(name='Other Team')
        db.add_all([team, other])
        db.flush()
        collection = Collection(slug='delete-team-collection', name='Knowledge')
        collection.grants.append(CollectionGrant(team_id=team.id, role=CollectionRole.READER))
        collection.grants.append(CollectionGrant(team_id=other.id, role=CollectionRole.MEMBER))
        db.add(collection)
        db.commit()
        team_id = team.id
        other_id = other.id
    _login(client, 'deleteteamadmin', 'CorrectHorse1')
    notified: list[str] = []
    monkeypatch.setattr(auth_module.publication_tasks, 'publication_configured', lambda: True)
    monkeypatch.setattr(auth_module.publication_tasks.notify_collection_registry_changed, 'delay', notified.append)

    response = client.delete(f'/api/v1/auth/admin/teams/{team_id}')

    assert response.status_code == 200
    with _db() as db:
        assert registry_acl(db.get(Collection, collection.id))[0] == [other_id]
    assert notified == ['delete-team-collection']

    # A new team under the deleted one's name is a different team: it does
    # not inherit the old grant.
    created = client.post('/api/v1/auth/admin/teams', json={'name': 'Doomed Team'})
    assert created.status_code in (200, 201), created.text
    assert created.json()['id'] != team_id
    with _db() as db:
        assert registry_acl(db.get(Collection, collection.id))[0] == [other_id]


def test_admin_cannot_demote_or_delete_last_active_admin(client: TestClient) -> None:
    _wipe_users_and_sessions()
    sole_admin = _create_user(username='soleadmin', email='soleadmin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    _login(client, 'soleadmin', 'CorrectHorse1')

    demote_resp = client.patch(f'/api/v1/auth/admin/users/{sole_admin.id}', json={'role': 'user'})
    assert demote_resp.status_code == 409

    deactivate_resp = client.patch(f'/api/v1/auth/admin/users/{sole_admin.id}', json={'is_active': False})
    assert deactivate_resp.status_code == 409

    delete_resp = client.delete(f'/api/v1/auth/admin/users/{sole_admin.id}')
    assert delete_resp.status_code == 409

    # A second active admin makes the demotion/deletion legal again.
    _create_user(username='secondadmin', email='secondadmin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    demote_resp_ok = client.patch(f'/api/v1/auth/admin/users/{sole_admin.id}', json={'role': 'user'})
    assert demote_resp_ok.status_code == 200


def test_admin_providers_list_never_exposes_secret(client: TestClient) -> None:
    admin = _create_user(username='provideradmin', email='provideradmin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    db = _db()
    try:
        provider = AuthProvider(
            slug='keycloak-secret-test',
            display_name='Keycloak',
            issuer_url='https://idp.example.com',
            client_id='client123',
            client_secret_encrypted=encrypt_client_secret('super-secret-value'),
            enabled=True,
        )
        db.add(provider)
        db.commit()
    finally:
        db.close()
    _login(client, 'provideradmin', 'CorrectHorse1')

    resp = client.get('/api/v1/auth/admin/providers')
    assert resp.status_code == 200
    raw_body = resp.text
    assert 'super-secret-value' not in raw_body
    matching = [item for item in resp.json()['items'] if item['slug'] == 'keycloak-secret-test']
    assert matching and matching[0]['client_secret_set'] is True
    assert 'client_secret' not in matching[0]
    assert 'client_secret_encrypted' not in matching[0]
    del admin  # only needed to create the session above


def test_public_providers_endpoint_hides_disabled_and_secrets(client: TestClient) -> None:
    db = _db()
    try:
        db.add(
            AuthProvider(
                slug='public-enabled-provider',
                display_name='Enabled IdP',
                issuer_url='https://idp.example.com',
                client_id='cid',
                client_secret_encrypted=encrypt_client_secret('shh'),
                enabled=True,
            )
        )
        db.add(
            AuthProvider(
                slug='public-disabled-provider',
                display_name='Disabled IdP',
                issuer_url='https://idp2.example.com',
                client_id='cid2',
                client_secret_encrypted=encrypt_client_secret('shh2'),
                enabled=False,
            )
        )
        db.commit()
    finally:
        db.close()

    resp = client.get('/api/v1/auth/providers')
    assert resp.status_code == 200
    slugs = {item['slug'] for item in resp.json()['items']}
    assert 'public-enabled-provider' in slugs
    assert 'public-disabled-provider' not in slugs
    assert 'shh' not in resp.text


def test_admin_claim_ownerless_jobs(client: TestClient) -> None:
    admin = _create_user(username='claimadmin', email='claimadmin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    db = _db()
    try:
        db.add(
            Job(
                id='ownerless-job-1',
                original_filename='legacy.pdf',
                upload_path='/tmp/legacy.pdf',
                status=JobStatus.FINISHED,
                owner_id=None,
            )
        )
        db.commit()
    finally:
        db.close()
    _login(client, 'claimadmin', 'CorrectHorse1')

    resp = client.post('/api/v1/auth/admin/jobs/claim-ownerless', json={'owner_id': admin.id})
    assert resp.status_code == 200
    assert resp.json()['claimed'] >= 1

    db = _db()
    try:
        job = db.get(Job, 'ownerless-job-1')
        assert job.owner_id == admin.id
    finally:
        db.close()


# --- origin_guard (CSRF) -----------------------------------------------------------

def test_origin_guard_rejects_foreign_origin_on_public_login(client: TestClient) -> None:
    resp = client.post(
        '/api/v1/auth/login',
        json={'identifier': 'whoever', 'password': 'whatever12'},
        headers={'Origin': 'https://evil.example'},
    )
    assert resp.status_code == 403


def test_origin_guard_allows_configured_origin(client: TestClient) -> None:
    # Passes origin_guard and reaches the real handler -- proven by getting
    # a 401 (bad credentials) rather than a 403 (blocked origin).
    resp = client.post(
        '/api/v1/auth/login',
        json={'identifier': 'whoever', 'password': 'whatever12'},
        headers={'Origin': 'http://localhost:3000'},
    )
    assert resp.status_code == 401


def test_origin_guard_ignores_get_requests(client: TestClient) -> None:
    resp = client.get('/api/v1/auth/providers', headers={'Origin': 'https://evil.example'})
    assert resp.status_code == 200


# --- OIDC ---------------------------------------------------------------------------

def _rsa_keypair_and_jwks():
    key = RSAKey.generate_key(2048, parameters={'kid': 'test-kid'})
    jwks = {'keys': [key.as_dict(private=False)]}
    return key, KeySet.import_key_set(jwks)


_OMIT = object()  # a claim override that drops the claim from the token


def _segment(data: dict | bytes) -> str:
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def _sign_id_token(key: RSAKey, *, header: dict | None = None, **claim_overrides) -> str:
    """An RS256 ID token, or with `header` another algorithm: `HS256` is
    signed with the RSA PUBLIC key as HMAC secret (algorithm confusion),
    `none` stays unsigned. A claim set to `_OMIT` is left out."""
    now = int(time.time())
    claims = {
        'iss': 'https://idp.example.com',
        'aud': 'test-client-id',
        'sub': 'idp-subject-1',
        'exp': now + 300,
        'iat': now,
        'email': 'newoidcuser@example.com',
        'preferred_username': 'newoidcuser',
    }
    claims.update(claim_overrides)
    claims = {name: value for name, value in claims.items() if value is not _OMIT}
    header = header or {'alg': 'RS256', 'kid': 'test-kid'}
    if header['alg'] == 'RS256':
        return joserfc_jwt.encode(header, claims, key)
    signing_input = f'{_segment(header)}.{_segment(claims)}'
    signature = b''
    if header['alg'] == 'HS256':
        signature = hmac.new(key.as_pem(private=False), signing_input.encode(), hashlib.sha256).digest()
    return f'{signing_input}.{_segment(signature) if signature else ""}'


def _make_oidc_provider(slug: str = 'test-oidc', *, use_email_as_username: bool = False) -> AuthProvider:
    db = _db()
    try:
        provider = AuthProvider(
            slug=slug,
            display_name='Test OIDC',
            issuer_url='https://idp.example.com',
            client_id='test-client-id',
            client_secret_encrypted=encrypt_client_secret('idp-client-secret'),
            enabled=True,
            use_email_as_username=use_email_as_username,
        )
        db.add(provider)
        db.commit()
        db.refresh(provider)
        db.expunge(provider)
        return provider
    finally:
        db.close()


def _oidc_login(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    slug: str,
    *,
    discovery_extra: dict | None = None,
    userinfo_response: dict | None = None,
    userinfo_raises: bool = False,
    authorize_query: str = '',
    id_token_key: RSAKey | None = None,
    id_token_header: dict | None = None,
    **claim_overrides,
):
    """Drives the full authorize -> callback dance for `slug` and returns the
    callback response. `claim_overrides` go straight into the signed ID
    token (see `_sign_id_token`) -- e.g. sub=..., email=..., preferred_username=...

    `discovery_extra` merges into `_DISCOVERY_DOCUMENT` (e.g. to add a
    `userinfo_endpoint`). `userinfo_response`/`userinfo_raises` stub out
    `fetch_userinfo` for the userinfo-fallback tests; by default neither is
    set, so a callback that doesn't need userinfo never calls it.

    `id_token_key`/`id_token_header` sign the ID token with another key or
    header than the provider's published JWKS (see `_sign_id_token`).
    """
    signing_key, key_set = _rsa_keypair_and_jwks()
    monkeypatch.setattr(auth_module, 'generate_token', lambda length=30: 'fixed-oidc-test-token')
    discovery = {**_DISCOVERY_DOCUMENT, **(discovery_extra or {})}
    monkeypatch.setattr(auth_module, 'get_discovery_document', lambda issuer_url: discovery)

    if userinfo_response is not None:
        monkeypatch.setattr(auth_module, 'fetch_userinfo', lambda endpoint, access_token: userinfo_response)
    elif userinfo_raises:
        def _raise_userinfo_error(endpoint, access_token):
            raise auth_module.OIDCError('userinfo endpoint unreachable')

        monkeypatch.setattr(auth_module, 'fetch_userinfo', _raise_userinfo_error)

    authorize_url = f'/api/v1/auth/oidc/{slug}/authorize' + (f'?{authorize_query}' if authorize_query else '')
    authorize_resp = client.get(authorize_url, follow_redirects=False)
    assert authorize_resp.status_code == 302

    id_token = _sign_id_token(
        id_token_key or signing_key, header=id_token_header, **{'nonce': 'fixed-oidc-test-token', **claim_overrides}
    )
    monkeypatch.setattr(
        auth_module, 'exchange_code_for_tokens', lambda token_endpoint, **kw: {'id_token': id_token, 'access_token': 'at'}
    )
    monkeypatch.setattr(auth_module, 'fetch_jwks', lambda jwks_uri, **_: key_set)

    return client.get(
        f'/api/v1/auth/oidc/{slug}/callback',
        params={'code': 'auth-code-123', 'state': 'fixed-oidc-test-token'},
        follow_redirects=False,
    )


_DISCOVERY_DOCUMENT = {
    'issuer': 'https://idp.example.com',
    'authorization_endpoint': 'https://idp.example.com/auth',
    'token_endpoint': 'https://idp.example.com/token',
    'jwks_uri': 'https://idp.example.com/jwks',
}


@pytest.mark.parametrize('verified_oid', [None, '067f9b13-fef6-49dd-88a1-4dd040af6196'])
def test_oidc_callback_stores_object_identity_only_from_signed_id_token(client, monkeypatch, verified_oid):
    suffix = 'signed' if verified_oid else 'userinfo'
    slug = f'mcp-object-{suffix}'
    _make_oidc_provider(slug)
    response = _oidc_login(
        client, monkeypatch, slug,
        sub=f'mcp-object-sub-{suffix}', email=None, preferred_username=None, oid=verified_oid,
        discovery_extra={'userinfo_endpoint': 'https://idp.example.com/userinfo'},
        userinfo_response={'email': f'mcp-object-{suffix}@example.com', 'oid': 'b7ace33b-02f0-4eb8-9a11-b8a61222a043'},
    )
    assert response.status_code == 302
    with _db() as db:
        user = db.scalar(select(User).where(User.oidc_subject == f'mcp-object-sub-{suffix}'))
        assert user.oidc_object_id == verified_oid


def test_oidc_callback_happy_path_creates_user_and_logs_in(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_oidc_provider('test-oidc-happy-path')
    signing_key, key_set = _rsa_keypair_and_jwks()

    # Fixed state/nonce/code_verifier so the test can pre-compute a signed
    # ID token whose `nonce` claim will match what /authorize embeds in the
    # signed state cookie.
    monkeypatch.setattr(auth_module, 'generate_token', lambda length=30: 'fixed-oidc-test-token')
    monkeypatch.setattr(auth_module, 'get_discovery_document', lambda issuer_url: _DISCOVERY_DOCUMENT)

    authorize_resp = client.get('/api/v1/auth/oidc/test-oidc-happy-path/authorize', follow_redirects=False)
    assert authorize_resp.status_code == 302
    location = authorize_resp.headers['location']
    assert location.startswith('https://idp.example.com/auth?')
    assert 'weave_ingest_oidc_state' in client.cookies

    id_token = _sign_id_token(signing_key, nonce='fixed-oidc-test-token')
    monkeypatch.setattr(
        auth_module, 'exchange_code_for_tokens', lambda token_endpoint, **kw: {'id_token': id_token, 'access_token': 'at'}
    )
    monkeypatch.setattr(auth_module, 'fetch_jwks', lambda jwks_uri, **_: key_set)

    callback_resp = client.get(
        '/api/v1/auth/oidc/test-oidc-happy-path/callback',
        params={'code': 'auth-code-123', 'state': 'fixed-oidc-test-token'},
        follow_redirects=False,
    )
    assert callback_resp.status_code == 302
    assert 'weave_ingest_session' in client.cookies

    me_resp = client.get('/api/v1/auth/me')
    assert me_resp.status_code == 200
    me_body = me_resp.json()
    assert me_body['email'] == 'newoidcuser@example.com'
    assert me_body['username'] == 'newoidcuser'

    db = _db()
    try:
        created = db.scalar(select(User).where(User.oidc_subject == 'idp-subject-1'))
        assert created is not None
        assert created.password_hash is None
        assert created.role == UserRole.USER
    finally:
        db.close()


def test_oidc_callback_rejects_idp_initiated_login(client: TestClient) -> None:
    _make_oidc_provider()
    # No prior call to /authorize -- no OIDC state cookie is present, which
    # is exactly the IdP-initiated pattern this must fail closed on.
    resp = client.get(
        '/api/v1/auth/oidc/test-oidc/callback',
        params={'code': 'whatever', 'state': 'whatever'},
        follow_redirects=False,
    )
    assert resp.status_code == 400


def test_oidc_authorize_unknown_provider_404(client: TestClient) -> None:
    resp = client.get('/api/v1/auth/oidc/does-not-exist/authorize', follow_redirects=False)
    assert resp.status_code == 404


# --- OIDC: use_email_as_username -----------------------------------------------------

def test_oidc_callback_use_email_as_username_provisions_with_email(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switch on + a real email claim: the new user's username is the full
    email address, not the (UPN-shaped) preferred_username."""
    _make_oidc_provider('test-oidc-email-username', use_email_as_username=True)
    resp = _oidc_login(
        client,
        monkeypatch,
        'test-oidc-email-username',
        sub='idp-subject-email-username',
        email='entrauser@example.com',
        preferred_username='entrauser-upn-garbage',
    )
    assert resp.status_code == 302

    db = _db()
    try:
        created = db.scalar(select(User).where(User.oidc_subject == 'idp-subject-email-username'))
        assert created is not None
        assert created.email == 'entrauser@example.com'
        assert created.username == 'entrauser@example.com'
    finally:
        db.close()


def test_oidc_callback_use_email_as_username_off_keeps_preferred_username(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression guard: switch off (the default) keeps the pre-existing
    preferred_username-based derivation untouched."""
    _make_oidc_provider('test-oidc-username-off', use_email_as_username=False)
    resp = _oidc_login(
        client,
        monkeypatch,
        'test-oidc-username-off',
        sub='idp-subject-username-off',
        email='someone@example.com',
        preferred_username='someoneupn',
    )
    assert resp.status_code == 302

    db = _db()
    try:
        created = db.scalar(select(User).where(User.oidc_subject == 'idp-subject-username-off'))
        assert created is not None
        assert created.username == 'someoneupn'
    finally:
        db.close()


def test_oidc_callback_use_email_as_username_renames_existing_user_on_login(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switch on: an existing user's username is nudged to their current
    email claim on login, not just at first provisioning."""
    provider = _make_oidc_provider('test-oidc-rename', use_email_as_username=True)
    _create_user(
        username='old-upn-username',
        email='renameuser@example.com',
        password=None,
        oidc_provider_id=provider.id,
        oidc_subject='idp-subject-rename',
    )
    resp = _oidc_login(
        client,
        monkeypatch,
        'test-oidc-rename',
        sub='idp-subject-rename',
        email='renameuser@example.com',
        preferred_username='old-upn-username',
    )
    assert resp.status_code == 302

    db = _db()
    try:
        user = db.scalar(select(User).where(User.oidc_subject == 'idp-subject-rename'))
        assert user is not None
        assert user.username == 'renameuser@example.com'
    finally:
        db.close()


def test_oidc_callback_use_email_as_username_skips_rename_on_collision(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A different, unrelated user already owns the email-shaped username:
    the rename must be skipped silently and login must still succeed."""
    provider = _make_oidc_provider('test-oidc-collision', use_email_as_username=True)
    other_user = _create_user(username='collideuser@example.com', email='someoneelse@example.com', password=None)
    renaming_user = _create_user(
        username='old-username',
        email='collideuser@example.com',
        password=None,
        oidc_provider_id=provider.id,
        oidc_subject='idp-subject-collision',
    )
    resp = _oidc_login(
        client,
        monkeypatch,
        'test-oidc-collision',
        sub='idp-subject-collision',
        email='collideuser@example.com',
        preferred_username='old-username',
    )
    assert resp.status_code == 302
    assert 'weave_ingest_session' in client.cookies

    db = _db()
    try:
        renamed = db.get(User, renaming_user.id)
        assert renamed is not None
        assert renamed.username == 'old-username'
        unaffected = db.get(User, other_user.id)
        assert unaffected is not None
        assert unaffected.username == 'collideuser@example.com'
    finally:
        db.close()


def test_oidc_callback_use_email_as_username_ignores_synthetic_fallback_email_on_provisioning(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No `email` claim at all: provisioning still synthesizes
    `sub@slug.oidc.invalid` as the user's *email* (existing behavior), but
    must never use that synthetic address as the username -- even with the
    switch on it falls back to preferred_username, same as the switch-off
    case."""
    _make_oidc_provider('test-oidc-synthetic-email', use_email_as_username=True)
    resp = _oidc_login(
        client,
        monkeypatch,
        'test-oidc-synthetic-email',
        sub='idp-subject-synthetic-email',
        email=None,
        preferred_username='realupnuser',
    )
    assert resp.status_code == 302

    db = _db()
    try:
        created = db.scalar(select(User).where(User.oidc_subject == 'idp-subject-synthetic-email'))
        assert created is not None
        assert created.email == 'idp-subject-synthetic-email@test-oidc-synthetic-email.oidc.invalid'
        assert created.username == 'realupnuser'
    finally:
        db.close()


def test_oidc_callback_use_email_as_username_no_email_claim_skips_rename_on_login(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Existing user, switch on, but this login's ID token carries no email
    claim: must not rename onto a synthesized address, must not rename at
    all."""
    provider = _make_oidc_provider('test-oidc-no-email-claim', use_email_as_username=True)
    _create_user(
        username='kept-username',
        email='keptuser@example.com',
        password=None,
        oidc_provider_id=provider.id,
        oidc_subject='idp-subject-no-email-claim',
    )
    resp = _oidc_login(
        client,
        monkeypatch,
        'test-oidc-no-email-claim',
        sub='idp-subject-no-email-claim',
        email=None,
        preferred_username='old-username',
    )
    assert resp.status_code == 302

    db = _db()
    try:
        user = db.scalar(select(User).where(User.oidc_subject == 'idp-subject-no-email-claim'))
        assert user is not None
        assert user.username == 'kept-username'
    finally:
        db.close()


# --- OIDC: claim resolution (upn/unique_name/userinfo fallback) ----------------------

def test_oidc_callback_upn_only_token_resolves_email_from_upn(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Token carries neither `email` nor `preferred_username` (the observed
    Entra v1.0 shape) but does carry `upn`: the real email must come from
    `upn`, never the synthetic sub@...oidc.invalid fallback."""
    _make_oidc_provider('test-oidc-upn-only')
    resp = _oidc_login(
        client,
        monkeypatch,
        'test-oidc-upn-only',
        sub='idp-subject-upn-only',
        email=None,
        preferred_username=None,
        upn='realupn@example.com',
    )
    assert resp.status_code == 302

    db = _db()
    try:
        created = db.scalar(select(User).where(User.oidc_subject == 'idp-subject-upn-only'))
        assert created is not None
        assert created.email == 'realupn@example.com'
        assert not created.email.endswith('.oidc.invalid')
    finally:
        db.close()


def test_oidc_callback_userinfo_fallback_supplies_email(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Token has no usable email/preferred_username/upn/unique_name at all,
    but the discovery document has a userinfo_endpoint and the token
    response an access_token: userinfo's email is used."""
    _make_oidc_provider('test-oidc-userinfo-email')
    resp = _oidc_login(
        client,
        monkeypatch,
        'test-oidc-userinfo-email',
        sub='idp-subject-userinfo-email',
        email=None,
        preferred_username=None,
        discovery_extra={'userinfo_endpoint': 'https://idp.example.com/userinfo'},
        userinfo_response={'sub': 'idp-subject-userinfo-email', 'email': 'fromuserinfo@example.com'},
    )
    assert resp.status_code == 302

    db = _db()
    try:
        created = db.scalar(select(User).where(User.oidc_subject == 'idp-subject-userinfo-email'))
        assert created is not None
        assert created.email == 'fromuserinfo@example.com'
    finally:
        db.close()


@pytest.mark.parametrize('userinfo_sub', [None, 'someone-else'])
def test_oidc_callback_discards_userinfo_of_another_subject(client, monkeypatch, userinfo_sub) -> None:
    """UserInfo without the ID token's own
    `sub` is never merged -- not its email, not its groups."""
    slug = f'test-oidc-userinfo-sub-{userinfo_sub or "none"}'
    _make_oidc_provider(slug)
    userinfo = {'email': 'victim@example.com'}
    if userinfo_sub is not None:
        userinfo['sub'] = userinfo_sub
    resp = _oidc_login(
        client, monkeypatch, slug,
        sub=f'idp-subject-{slug}', email=None, preferred_username=None,
        discovery_extra={'userinfo_endpoint': 'https://idp.example.com/userinfo'},
        userinfo_response=userinfo,
    )
    assert resp.status_code == 302
    with _db() as db:
        created = db.scalar(select(User).where(User.oidc_subject == f'idp-subject-{slug}'))
        assert created.email == f'idp-subject-{slug}@{slug}.oidc.invalid'


def test_oidc_callback_rejects_a_discovery_document_naming_another_issuer(client, monkeypatch) -> None:
    """The provider's configured issuer is the trust anchor."""
    _make_oidc_provider('test-oidc-issuer-mismatch')
    resp = _oidc_login(
        client, monkeypatch, 'test-oidc-issuer-mismatch',
        sub='idp-subject-issuer-mismatch', iss='https://evil.example.com',
        discovery_extra={'issuer': 'https://evil.example.com'},
    )
    assert resp.status_code == 502
    with _db() as db:
        assert db.scalar(select(User).where(User.oidc_subject == 'idp-subject-issuer-mismatch')) is None


def test_oidc_callback_rejects_an_id_token_issued_to_another_client(client, monkeypatch) -> None:
    _make_oidc_provider('test-oidc-azp')
    resp = _oidc_login(client, monkeypatch, 'test-oidc-azp', sub='idp-subject-azp', azp='another-client')
    assert resp.status_code == 502
    with _db() as db:
        assert db.scalar(select(User).where(User.oidc_subject == 'idp-subject-azp')) is None


@pytest.mark.parametrize(
    'case, token_options',
    [
        ('wrong-iss', {'iss': 'https://evil.example.com'}),
        ('wrong-aud', {'aud': 'another-client'}),
        ('list-aud-without-azp', {'aud': ['test-client-id', 'another-client']}),
        ('expired', {'exp': int(time.time()) - 600, 'iat': int(time.time()) - 900}),
        ('missing-exp', {'exp': _OMIT}),
        ('wrong-nonce', {'nonce': 'another-nonce'}),
        ('missing-nonce', {'nonce': _OMIT}),
        ('foreign-key', {'id_token_key': 'foreign'}),
        ('hs256', {'id_token_header': {'alg': 'HS256', 'kid': 'test-kid'}}),
        ('alg-none', {'id_token_header': {'alg': 'none'}}),
        ('missing-sub', {'sub': _OMIT}),
    ],
)
def test_oidc_callback_rejects_an_invalid_id_token(client, monkeypatch, case, token_options) -> None:
    """Every ID token check fails closed -- no account, no session."""
    slug = f'test-oidc-invalid-{case}'
    subject = f'idp-subject-invalid-{case}'
    _make_oidc_provider(slug)
    options = {'sub': subject, **token_options}
    if options.get('id_token_key') == 'foreign':
        options['id_token_key'] = RSAKey.generate_key(2048, parameters={'kid': 'test-kid'})
    with _db() as db:
        users_before = db.scalar(select(func.count()).select_from(User))

    resp = _oidc_login(client, monkeypatch, slug, **options)

    assert resp.status_code == 502
    assert 'weave_ingest_session' not in resp.headers.get('set-cookie', '')
    assert 'weave_ingest_session' not in client.cookies
    with _db() as db:
        assert db.scalar(select(func.count()).select_from(User)) == users_before


def test_oidc_callback_does_not_leak_token_endpoint_errors_or_the_idp_error(client, monkeypatch) -> None:
    """Upstream detail goes to the auth log, not to the
    browser; the IdP's `error` query parameter is never echoed."""
    _make_oidc_provider('test-oidc-leak')
    monkeypatch.setattr(auth_module, 'generate_token', lambda length=30: 'fixed-oidc-test-token')
    monkeypatch.setattr(auth_module, 'get_discovery_document', lambda issuer_url: _DISCOVERY_DOCUMENT)
    assert client.get('/api/v1/auth/oidc/test-oidc-leak/authorize', follow_redirects=False).status_code == 302

    def _failing_exchange(token_endpoint, **kw):
        raise auth_module.OIDCError("token endpoint returned HTTP 400: b'secret-upstream-body'")

    monkeypatch.setattr(auth_module, 'exchange_code_for_tokens', _failing_exchange)
    callback_url = '/api/v1/auth/oidc/test-oidc-leak/callback'
    resp = client.get(callback_url, params={'code': 'c', 'state': 'fixed-oidc-test-token'}, follow_redirects=False)
    assert resp.status_code == 502
    assert resp.json() == {'detail': 'OIDC login failed'}
    with _db() as db:
        assert db.scalar(
            select(WorkerLogEntry.id).where(WorkerLogEntry.message.contains('secret-upstream-body'))
        ) is not None

    resp = client.get(
        callback_url, params={'state': 'fixed-oidc-test-token', 'error': '<script>injected</script>'}, follow_redirects=False
    )
    assert resp.status_code == 400
    assert 'injected' not in resp.text


def test_oidc_authorize_does_not_leak_discovery_errors(client, monkeypatch) -> None:
    _make_oidc_provider('test-oidc-discovery-leak')

    def _failing_discovery(issuer_url):
        raise auth_module.OIDCError(f'OIDC discovery failed for {issuer_url!r}: connection refused')

    monkeypatch.setattr(auth_module, 'get_discovery_document', _failing_discovery)
    resp = client.get('/api/v1/auth/oidc/test-oidc-discovery-leak/authorize', follow_redirects=False)
    assert resp.status_code == 502
    assert resp.json() == {'detail': 'OIDC login failed'}


def test_oidc_callback_userinfo_failure_does_not_block_login(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Userinfo is best-effort: if it raises, login still succeeds, falling
    back to the synthetic sub@slug.oidc.invalid address like before."""
    _make_oidc_provider('test-oidc-userinfo-error')
    resp = _oidc_login(
        client,
        monkeypatch,
        'test-oidc-userinfo-error',
        sub='idp-subject-userinfo-error',
        email=None,
        preferred_username=None,
        discovery_extra={'userinfo_endpoint': 'https://idp.example.com/userinfo'},
        userinfo_raises=True,
    )
    assert resp.status_code == 302
    assert 'weave_ingest_session' in client.cookies

    db = _db()
    try:
        created = db.scalar(select(User).where(User.oidc_subject == 'idp-subject-userinfo-error'))
        assert created is not None
        assert created.email == 'idp-subject-userinfo-error@test-oidc-userinfo-error.oidc.invalid'
    finally:
        db.close()


def test_oidc_callback_self_heals_synthetic_email_on_existing_user(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproduces the production incident: an account previously
    provisioned with the sub@slug.oidc.invalid fallback (because the ID
    token had no usable claim at the time) now resolves a real email on
    login -- the stored email must be healed in place, still matched
    purely by (provider, sub)."""
    provider = _make_oidc_provider('test-oidc-selfheal')
    garbage_user = _create_user(
        username='eauonfycuondabsxiu4prgku5vgz2rcllhsqecxi5wk',
        email='idp-subject-selfheal@test-oidc-selfheal.oidc.invalid',
        password=None,
        oidc_provider_id=provider.id,
        oidc_subject='idp-subject-selfheal',
    )
    resp = _oidc_login(
        client,
        monkeypatch,
        'test-oidc-selfheal',
        sub='idp-subject-selfheal',
        email='realuser@example.com',
        preferred_username='realuser',
    )
    assert resp.status_code == 302

    db = _db()
    try:
        healed = db.get(User, garbage_user.id)
        assert healed is not None
        assert healed.email == 'realuser@example.com'
        assert healed.oidc_provider_id == provider.id
        assert healed.oidc_subject == 'idp-subject-selfheal'
    finally:
        db.close()


def test_oidc_callback_self_heal_skips_on_email_collision(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The resolved email is already owned by a different user: the
    self-heal must be skipped (no email update), and login must still
    succeed rather than fail over a cosmetic data-refresh conflict."""
    provider = _make_oidc_provider('test-oidc-selfheal-collision')
    _create_user(username='otherowner', email='taken@example.com', password='CorrectHorse1')
    garbage_user = _create_user(
        username='sub-derived-garbage-name',
        email='idp-subject-selfheal-collision@test-oidc-selfheal-collision.oidc.invalid',
        password=None,
        oidc_provider_id=provider.id,
        oidc_subject='idp-subject-selfheal-collision',
    )
    resp = _oidc_login(
        client,
        monkeypatch,
        'test-oidc-selfheal-collision',
        sub='idp-subject-selfheal-collision',
        email='taken@example.com',
        preferred_username='someupn',
    )
    assert resp.status_code == 302
    assert 'weave_ingest_session' in client.cookies

    db = _db()
    try:
        unchanged = db.get(User, garbage_user.id)
        assert unchanged is not None
        assert unchanged.email == 'idp-subject-selfheal-collision@test-oidc-selfheal-collision.oidc.invalid'
    finally:
        db.close()


def test_oidc_callback_logs_claim_diagnostic_on_success(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful OIDC login writes a worker_log_entries row (logger_name
    'app.auth') carrying the provider, the user, and which claims the ID
    token actually had -- the diagnostic that would have immediately
    explained the sub-as-username production incident."""
    _wipe_worker_logs()
    _make_oidc_provider('test-oidc-diagnostic-log')
    resp = _oidc_login(
        client,
        monkeypatch,
        'test-oidc-diagnostic-log',
        sub='idp-subject-diagnostic-log',
        email='diagnostic@example.com',
        preferred_username='diagnosticuser',
    )
    assert resp.status_code == 302

    db = _db()
    try:
        rows = db.scalars(
            select(WorkerLogEntry).where(WorkerLogEntry.logger_name == 'app.auth').order_by(WorkerLogEntry.created_at)
        ).all()
        success_rows = [r for r in rows if 'oidc login succeeded' in r.message]
        assert len(success_rows) == 1
        message = success_rows[0].message
        assert success_rows[0].level == 'INFO'
        assert 'provider=test-oidc-diagnostic-log' in message
        assert 'user=diagnosticuser' in message
        assert 'id_token_claims=' in message
        assert 'email' in message and 'preferred_username' in message
        assert 'userinfo_fetched=False' in message

        provisioning_rows = [r for r in rows if r.message.startswith('created user')]
        assert len(provisioning_rows) == 1
        assert 'created user diagnosticuser (provider test-oidc-diagnostic-log)' == provisioning_rows[0].message
    finally:
        db.close()


# --- admin: worker logs -------------------------------------------------------

def test_admin_worker_logs_endpoint_requires_admin_role(client: TestClient) -> None:
    _create_user(username='plainuser2', email='plainuser2@example.com', password='CorrectHorse1', role=UserRole.USER)
    _login(client, 'plainuser2', 'CorrectHorse1')

    resp = client.get('/api/v1/auth/admin/worker-logs')
    assert resp.status_code == 403


def test_admin_worker_logs_filters_by_level_floor_and_worker(client: TestClient) -> None:
    _create_user(username='logsadmin', email='logsadmin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    _login(client, 'logsadmin', 'CorrectHorse1')
    # The login above itself writes an app.auth row (see _log_auth_event) --
    # wipe it and start from a clean slate so the counts below are exact.
    _wipe_worker_logs()
    db = _db()
    try:
        db.add_all([
            WorkerLogEntry(
                level='INFO', logger_name='app.workers.tasks', worker_name='worker-a',
                message='Task process_job[1] succeeded',
            ),
            WorkerLogEntry(
                level='WARNING', logger_name='app.workers.tasks', worker_name='worker-a',
                message='Stopping redelivered job',
            ),
            WorkerLogEntry(
                level='ERROR', logger_name='billiard.pool', worker_name='worker-b',
                message="Process 'ForkPoolWorker-1' pid:47 exited with 'signal 9 (SIGKILL)'",
            ),
        ])
        db.commit()
    finally:
        db.close()

    resp = client.get('/api/v1/auth/admin/worker-logs')
    assert resp.status_code == 200
    body = resp.json()
    assert body['total'] == 3
    assert len(body['items']) == 3
    # newest first
    assert body['items'][0]['message'].startswith("Process 'ForkPoolWorker-1'")

    resp = client.get('/api/v1/auth/admin/worker-logs', params={'level': 'WARNING'})
    assert resp.status_code == 200
    body = resp.json()
    assert body['total'] == 2
    assert {item['level'] for item in body['items']} == {'WARNING', 'ERROR'}

    resp = client.get('/api/v1/auth/admin/worker-logs', params={'worker': 'worker-b'})
    assert resp.status_code == 200
    body = resp.json()
    assert body['total'] == 1
    assert body['items'][0]['worker_name'] == 'worker-b'

    resp = client.get('/api/v1/auth/admin/worker-logs', params={'q': 'SIGKILL'})
    assert resp.status_code == 200
    assert resp.json()['total'] == 1


def test_admin_worker_logs_filters_by_job_id(client: TestClient) -> None:
    # One job's lines from both pods it ran on (a reclaim after a lost
    # worker), plus another job's and a line outside any job.
    _create_user(username='joblogsadmin', email='joblogsadmin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    _login(client, 'joblogsadmin', 'CorrectHorse1')
    _wipe_worker_logs()
    db = _db()
    try:
        db.add_all([
            WorkerLogEntry(level='INFO', logger_name='app.workers.tasks', worker_name='pod-a',
                           message='converting on a', job_id='job-1', task_name='process_job'),
            WorkerLogEntry(level='INFO', logger_name='app.workers.tasks', worker_name='pod-b',
                           message='converting on b', job_id='job-1', task_name='process_job'),
            WorkerLogEntry(level='INFO', logger_name='app.workers.tasks', worker_name='pod-a',
                           message='other job', job_id='job-2'),
            WorkerLogEntry(level='INFO', logger_name='celery.worker', worker_name='pod-a', message='no job'),
        ])
        db.commit()
    finally:
        db.close()

    body = client.get('/api/v1/auth/admin/worker-logs', params={'job_id': 'job-1'}).json()
    assert body['total'] == 2
    assert {item['worker_name'] for item in body['items']} == {'pod-a', 'pod-b'}
    assert {item['job_id'] for item in body['items']} == {'job-1'}

    everything = client.get('/api/v1/auth/admin/worker-logs').json()
    assert everything['total'] == 4
    assert {item['message']: item['job_id'] for item in everything['items']}['no job'] is None


# --- cross-service login handoff ----------------------------------------------
#
# The chain the chat UI logs in through: a session HERE (however it was
# obtained) becomes a one-time code, and Weave-API redeems that code for the
# identity behind it. See app/api/auth.py's own section comment.

HANDOFF_CALLBACK = 'http://weave-api.test/v1/auth/ingest/callback'
HANDOFF_SECRET = 'shared-handoff-secret'
HANDOFF_STATE = 'state-from-the-callers-signed-cookie'


@pytest.fixture()
def handoff_enabled(monkeypatch):
    monkeypatch.setattr(settings, 'handoff_callback_url', HANDOFF_CALLBACK)
    monkeypatch.setattr(settings, 'handoff_secret', HANDOFF_SECRET)
    return None


def _code_from_redirect(response) -> str:
    assert response.status_code == 302, response.text
    location = response.headers['location']
    assert location.startswith(HANDOFF_CALLBACK)
    return parse_qs(urlsplit(location).query)['code'][0]


def _start_handoff(client: TestClient) -> str:
    return _code_from_redirect(
        client.get('/api/v1/auth/handoff/start', params={'state': HANDOFF_STATE}, follow_redirects=False)
    )


def _exchange(client: TestClient, code: str, *, secret: str | None = HANDOFF_SECRET, state: str = HANDOFF_STATE):
    headers = {} if secret is None else {'X-Weave-Handoff-Secret': secret}
    return client.post('/api/v1/auth/handoff/exchange', json={'code': code, 'state': state}, headers=headers)


def test_handoff_start_is_404_while_unconfigured(client: TestClient) -> None:
    _create_user(username='handoffoff', email='handoffoff@example.com', password='CorrectHorse1')
    _login(client, 'handoffoff', 'CorrectHorse1')

    resp = client.get('/api/v1/auth/handoff/start', follow_redirects=False)

    assert resp.status_code == 404


def test_handoff_start_requires_a_session(client: TestClient, handoff_enabled) -> None:
    client.cookies.clear()

    resp = client.get('/api/v1/auth/handoff/start', follow_redirects=False)

    assert resp.status_code == 401


def test_handoff_start_refuses_a_personal_api_token(client: TestClient, handoff_enabled) -> None:
    user = _create_user(username='handoffbearer', email='handoffbearer@example.com', password='CorrectHorse1')
    grant_knowledge_access(user.id, slug='handoff-bearer')
    _login(client, 'handoffbearer', 'CorrectHorse1')
    token = client.post('/api/v1/auth/tokens', json={'name': 'script'}).json()['token']
    client.cookies.clear()

    resp = client.get(
        '/api/v1/auth/handoff/start', params={'state': HANDOFF_STATE},
        headers={'Authorization': f'Bearer {token}'}, follow_redirects=False,
    )
    assert resp.status_code == 403
    assert 'location' not in resp.headers


def test_handoff_round_trip_carries_username_email_team_and_admin_bit(
    client: TestClient, handoff_enabled
) -> None:
    db = _db()
    try:
        team = Team(name='rechtsabteilung')
        db.add(team)
        db.commit()
        team_id = team.id
    finally:
        db.close()
    user = _create_user(
        username='handoffuser', email='handoff@example.com', password='CorrectHorse1', role=UserRole.ADMIN
    )
    db = _db()
    try:
        db.query(User).filter(User.id == user.id).update({'team_id': team_id})
        db.commit()
    finally:
        db.close()
    _login(client, 'handoffuser', 'CorrectHorse1')

    resp = _exchange(client, _start_handoff(client))

    assert resp.status_code == 200
    body = resp.json()
    # `subject` is this service's user id -- the one identifier an admin
    # cannot change out from under the consuming service.
    assert body['subject'] == user.id
    assert body['username'] == 'handoffuser'
    assert body['email'] == 'handoff@example.com'
    # the team ID, the same value a collection's read_teams carries
    assert body['team'] == team_id
    assert body['teams'] == [team_id]
    assert body['is_admin'] is True


def test_handoff_reports_no_team_for_a_user_without_one(client: TestClient, handoff_enabled) -> None:
    _create_user(username='teamless', email='teamless@example.com', password='CorrectHorse1')
    _login(client, 'teamless', 'CorrectHorse1')

    body = _exchange(client, _start_handoff(client)).json()

    assert body['team'] is None
    assert body['is_admin'] is False


def test_handoff_code_cannot_be_redeemed_twice(client: TestClient, handoff_enabled) -> None:
    _create_user(username='replayuser', email='replay@example.com', password='CorrectHorse1')
    _login(client, 'replayuser', 'CorrectHorse1')
    code = _start_handoff(client)

    assert _exchange(client, code).status_code == 200
    # The code travels in a URL and will sit in access logs; a second
    # redemption must be worthless.
    assert _exchange(client, code).status_code == 401


def test_handoff_code_expires(client: TestClient, handoff_enabled, monkeypatch) -> None:
    monkeypatch.setattr(settings, 'handoff_code_ttl_seconds', 0)
    _create_user(username='expireduser', email='expired@example.com', password='CorrectHorse1')
    _login(client, 'expireduser', 'CorrectHorse1')

    assert _exchange(client, _start_handoff(client)).status_code == 401


def test_handoff_exchange_rejects_a_wrong_or_missing_secret(client: TestClient, handoff_enabled) -> None:
    _create_user(username='secretuser', email='secret@example.com', password='CorrectHorse1')
    _login(client, 'secretuser', 'CorrectHorse1')
    code = _start_handoff(client)

    assert _exchange(client, code, secret=None).status_code == 401
    assert _exchange(client, code, secret='not-the-secret').status_code == 401
    # ...and the code survived both attempts, so a wrong guess cannot be
    # used to burn somebody else's login.
    assert _exchange(client, code).status_code == 200


def test_handoff_exchange_fails_closed_without_a_configured_secret(
    client: TestClient, handoff_enabled, monkeypatch
) -> None:
    _create_user(username='nosecret', email='nosecret@example.com', password='CorrectHorse1')
    _login(client, 'nosecret', 'CorrectHorse1')
    code = _start_handoff(client)
    monkeypatch.setattr(settings, 'handoff_secret', '')

    # An empty secret would compare equal to every caller's empty header and
    # turn this endpoint into an open identity oracle -- 503, never 200.
    resp = _exchange(client, code, secret=None)

    assert resp.status_code == 503


def test_handoff_exchange_rejects_a_deactivated_user(client: TestClient, handoff_enabled) -> None:
    user = _create_user(username='goneuser', email='gone@example.com', password='CorrectHorse1')
    _login(client, 'goneuser', 'CorrectHorse1')
    code = _start_handoff(client)

    db = _db()
    try:
        db.query(User).filter(User.id == user.id).update({'is_active': False})
        db.commit()
    finally:
        db.close()

    assert _exchange(client, code).status_code == 401


def test_handoff_start_writes_a_worker_log_entry(client: TestClient, handoff_enabled) -> None:
    _wipe_worker_logs()
    _create_user(username='loggeduser', email='logged@example.com', password='CorrectHorse1')
    _login(client, 'loggeduser', 'CorrectHorse1')
    _exchange(client, _start_handoff(client))

    db = _db()
    try:
        messages = [
            row.message
            for row in db.scalars(select(WorkerLogEntry).where(WorkerLogEntry.logger_name == 'app.auth')).all()
        ]
    finally:
        db.close()
    assert 'login handoff started for user loggeduser' in messages
    assert 'login handoff redeemed for user loggeduser' in messages


def test_handoff_echoes_the_callers_state_untouched(client: TestClient, handoff_enabled) -> None:
    # The caller compares this against its own signed cookie; without it a
    # forged callback URL could sign a victim's browser into somebody
    # else's account.
    _create_user(username='stateuser', email='state@example.com', password='CorrectHorse1')
    _login(client, 'stateuser', 'CorrectHorse1')

    resp = client.get(
        '/api/v1/auth/handoff/start', params={'state': 'opaque-state-123'}, follow_redirects=False
    )

    assert resp.status_code == 302
    assert parse_qs(urlsplit(resp.headers['location']).query)['state'] == ['opaque-state-123']


def test_handoff_stores_only_the_hash_of_the_code(client: TestClient, handoff_enabled) -> None:
    _create_user(username='hashuser', email='hash@example.com', password='CorrectHorse1')
    _login(client, 'hashuser', 'CorrectHorse1')
    code = _start_handoff(client)

    db = _db()
    try:
        rows = db.scalars(select(LoginHandoffCode)).all()
        stored = {row.code_hash for row in rows}
    finally:
        db.close()
    assert code not in stored


def test_handoff_code_is_bound_to_the_login_state(client: TestClient, handoff_enabled) -> None:
    # A code redeemed with any other state than the one its login
    # started with is worthless -- and the failed try does not burn it.
    _create_user(username='bounduser', email='bound@example.com', password='CorrectHorse1')
    _login(client, 'bounduser', 'CorrectHorse1')
    code = _start_handoff(client)

    assert _exchange(client, code, state='some-other-login').status_code == 401
    assert _exchange(client, code).status_code == 200


def test_handoff_start_without_state_is_refused(client: TestClient, handoff_enabled) -> None:
    _create_user(username='statelessuser', email='stateless@example.com', password='CorrectHorse1')
    _login(client, 'statelessuser', 'CorrectHorse1')

    resp = client.get('/api/v1/auth/handoff/start', follow_redirects=False)

    assert resp.status_code == 400
    assert resp.json()['detail'] == 'Missing handoff state'


def test_junk_exchanges_with_the_secret_do_not_exhaust_the_shared_rate_limit(
    client: TestClient, handoff_enabled, monkeypatch
) -> None:
    # Weave-API relays every anonymous callback from one peer
    # address. Junk codes it forwards must not use up that address's budget
    # and block the next real login.
    monkeypatch.setattr(settings, 'rate_limit_per_minute', 3)
    rate_limiter.reset()
    _create_user(username='floodvictim', email='flood@example.com', password='CorrectHorse1')
    _login(client, 'floodvictim', 'CorrectHorse1')
    rate_limiter.reset()
    for _ in range(10):
        assert _exchange(client, 'junk-code').status_code == 401
    code = _start_handoff(client)
    assert _exchange(client, code).status_code == 200


def test_wrong_secret_is_still_rate_limited(client: TestClient, handoff_enabled, monkeypatch) -> None:
    monkeypatch.setattr(settings, 'rate_limit_per_minute', 3)
    rate_limiter.reset()
    statuses = [_exchange(client, 'junk-code', secret='wrong').status_code for _ in range(5)]
    rate_limiter.reset()
    assert 429 in statuses


# --- per-user locale preference ------------------------------------------------

def test_get_me_returns_locale(client: TestClient) -> None:
    _create_user(username='localereader', email='localereader@example.com')
    _login(client, 'localereader', 'CorrectHorse1')

    resp = client.get('/api/v1/auth/me')

    assert resp.status_code == 200
    assert resp.json()['locale'] is None


def test_patch_me_sets_and_clears_locale(client: TestClient) -> None:
    _create_user(username='localesetter', email='localesetter@example.com')
    _login(client, 'localesetter', 'CorrectHorse1')

    resp = client.patch('/api/v1/auth/me', json={'locale': 'de'})
    assert resp.status_code == 200
    assert resp.json()['locale'] == 'de'
    assert client.get('/api/v1/auth/me').json()['locale'] == 'de'

    resp = client.patch('/api/v1/auth/me', json={'locale': None})
    assert resp.status_code == 200
    assert resp.json()['locale'] is None


def test_patch_me_rejects_an_invalid_locale(client: TestClient) -> None:
    _create_user(username='localeinvalid', email='localeinvalid@example.com')
    _login(client, 'localeinvalid', 'CorrectHorse1')

    resp = client.patch('/api/v1/auth/me', json={'locale': 'fr'})

    assert resp.status_code == 422


def test_patch_me_requires_authentication(client: TestClient) -> None:
    resp = client.patch('/api/v1/auth/me', json={'locale': 'de'})

    assert resp.status_code == 401


# --- per-user "Enable Advanced Options" preference -------------------------------

def test_get_me_returns_advanced_options_disabled_by_default(client: TestClient) -> None:
    _create_user(username='advdefault', email='advdefault@example.com')
    _login(client, 'advdefault', 'CorrectHorse1')

    resp = client.get('/api/v1/auth/me')

    assert resp.status_code == 200
    assert resp.json()['advanced_options_enabled'] is False


def test_patch_me_toggles_advanced_options(client: TestClient) -> None:
    user = _create_user(username='advtoggle', email='advtoggle@example.com')
    _login(client, 'advtoggle', 'CorrectHorse1')

    resp = client.patch('/api/v1/auth/me', json={'advanced_options_enabled': True})
    assert resp.status_code == 200
    assert resp.json()['advanced_options_enabled'] is True
    # Persisted on the account, so it survives into every later session.
    client.cookies.clear()
    _login(client, 'advtoggle', 'CorrectHorse1')
    assert client.get('/api/v1/auth/me').json()['advanced_options_enabled'] is True
    with _db() as db:
        assert db.get(User, user.id).advanced_options_enabled is True

    resp = client.patch('/api/v1/auth/me', json={'advanced_options_enabled': False})
    assert resp.status_code == 200
    assert resp.json()['advanced_options_enabled'] is False
    assert client.get('/api/v1/auth/me').json()['advanced_options_enabled'] is False


def test_patch_me_partial_update_keeps_the_other_field(client: TestClient) -> None:
    _create_user(username='advpartial', email='advpartial@example.com')
    _login(client, 'advpartial', 'CorrectHorse1')
    assert client.patch('/api/v1/auth/me', json={'locale': 'de'}).status_code == 200

    resp = client.patch('/api/v1/auth/me', json={'advanced_options_enabled': True})
    assert resp.status_code == 200
    assert resp.json()['locale'] == 'de'

    resp = client.patch('/api/v1/auth/me', json={'locale': None})
    assert resp.status_code == 200
    assert resp.json()['locale'] is None
    assert resp.json()['advanced_options_enabled'] is True


def test_patch_me_rejects_null_advanced_options(client: TestClient) -> None:
    _create_user(username='advnull', email='advnull@example.com')
    _login(client, 'advnull', 'CorrectHorse1')

    resp = client.patch('/api/v1/auth/me', json={'advanced_options_enabled': None})

    assert resp.status_code == 422


def test_patch_me_rejects_an_empty_body(client: TestClient) -> None:
    _create_user(username='advempty', email='advempty@example.com')
    _login(client, 'advempty', 'CorrectHorse1')

    resp = client.patch('/api/v1/auth/me', json={})

    assert resp.status_code == 422


def test_patch_me_advanced_options_needs_a_browser_session(client: TestClient) -> None:
    user = _create_user(username='advtoken', email='advtoken@example.com')
    _login(client, 'advtoken', 'CorrectHorse1')
    grant_knowledge_access(user.id, slug='access-advtoken')
    raw_token = client.post('/api/v1/auth/tokens', json={'name': 'script'}).json()['token']
    bare = TestClient(app, headers={**BROWSER_HEADERS, 'Authorization': f'Bearer {raw_token}'})

    resp = bare.patch('/api/v1/auth/me', json={'advanced_options_enabled': True})

    assert resp.status_code == 403
    with _db() as db:
        assert db.get(User, user.id).advanced_options_enabled is False
    # The locale preference stays reachable with a token, as before.
    assert bare.patch('/api/v1/auth/me', json={'locale': 'en'}).status_code == 200


def test_handoff_locale_put_ignores_advanced_options(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(settings, 'handoff_secret', 'identity-service-secret')
    user = _create_user(username='advhandoff', email='advhandoff@example.com')

    resp = client.put(
        f'/api/v1/auth/handoff/identity/{user.id}/locale',
        json={'locale': 'de', 'advanced_options_enabled': True},
        headers={'X-Weave-Handoff-Secret': 'identity-service-secret'},
    )

    assert resp.status_code == 204
    with _db() as db:
        refreshed = db.get(User, user.id)
        assert refreshed.locale == 'de'
        assert refreshed.advanced_options_enabled is False


def test_handoff_identity_includes_locale(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(settings, 'handoff_secret', 'identity-service-secret')
    user = _create_user(username='localehandoff', email='localehandoff@example.com')
    with _db() as db:
        db.query(User).filter(User.id == user.id).update({'locale': 'en'})
        db.commit()

    resp = client.get(
        f'/api/v1/auth/handoff/identity/{user.id}',
        headers={'X-Weave-Handoff-Secret': 'identity-service-secret'},
    )

    assert resp.status_code == 200
    assert resp.json()['locale'] == 'en'


def test_handoff_locale_put_updates_only_locale(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(settings, 'handoff_secret', 'identity-service-secret')
    user = _create_user(username='localeputuser', email='localeputuser@example.com')
    headers = {'X-Weave-Handoff-Secret': 'identity-service-secret'}

    resp = client.put(f'/api/v1/auth/handoff/identity/{user.id}/locale', json={'locale': 'de'}, headers=headers)

    assert resp.status_code == 204
    with _db() as db:
        refreshed = db.get(User, user.id)
        assert refreshed.locale == 'de'
        # Nothing else about the row moved -- the handoff secret authorizes
        # only this one write.
        assert refreshed.username == 'localeputuser'
        assert refreshed.email == 'localeputuser@example.com'
        assert refreshed.role == UserRole.USER
        assert refreshed.is_active is True


def test_handoff_locale_put_rejects_a_wrong_secret(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(settings, 'handoff_secret', 'identity-service-secret')
    user = _create_user(username='localewrongsecret', email='localewrongsecret@example.com')

    resp = client.put(
        f'/api/v1/auth/handoff/identity/{user.id}/locale',
        json={'locale': 'de'},
        headers={'X-Weave-Handoff-Secret': 'wrong'},
    )

    assert resp.status_code == 401


def test_handoff_locale_put_is_404_for_an_unknown_user(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(settings, 'handoff_secret', 'identity-service-secret')

    resp = client.put(
        '/api/v1/auth/handoff/identity/does-not-exist/locale',
        json={'locale': 'de'},
        headers={'X-Weave-Handoff-Secret': 'identity-service-secret'},
    )

    assert resp.status_code == 404


def test_handoff_locale_put_is_503_when_unconfigured(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(settings, 'handoff_secret', '')
    user = _create_user(username='localeunconfigured', email='localeunconfigured@example.com')

    resp = client.put(
        f'/api/v1/auth/handoff/identity/{user.id}/locale',
        json={'locale': 'de'},
        headers={'X-Weave-Handoff-Secret': ''},
    )

    assert resp.status_code == 503


def _sync_provider(slug: str) -> AuthProvider:
    provider = _make_oidc_provider(slug)
    with _db() as db:
        row = db.get(AuthProvider, provider.id)
        row.sync_groups = True
        db.commit()
    return provider


def _team_names(db, user_id: str) -> dict[str, str | None]:
    rows = db.execute(
        select(Team.name, user_teams.c.oidc_provider_id)
        .join(user_teams, user_teams.c.team_id == Team.id)
        .where(user_teams.c.user_id == user_id)
    ).all()
    return dict(rows)


def test_oidc_group_sync_creates_teams_and_maintains_only_synced_memberships(client, monkeypatch) -> None:
    provider = _sync_provider('group-sync')
    suffix = uuid.uuid4().hex[:6]
    sales, legal, manual = f'Sales-{suffix}', f'Legal-{suffix}', f'Manual-{suffix}'
    with _db() as db:
        existing_legal = Team(name=legal)
        db.add(existing_legal)
        db.add(Team(name=manual))
        db.commit()
        existing_legal_id = existing_legal.id
    synced_legal = f'{legal} (group-sync)'

    sub = f'group-sync-{suffix}'
    response = _oidc_login(client, monkeypatch, 'group-sync', sub=sub, email=f'{sub}@example.com', groups=[f'/{sales}', legal])
    assert response.status_code == 302
    with _db() as db:
        user = db.scalar(select(User).where(User.oidc_subject == sub))
        # An existing team of the same name is never adopted --
        # the group gets a team of its own, the old one stays unlinked.
        assert _team_names(db, user.id) == {sales: provider.id, synced_legal: provider.id}
        existing = db.get(Team, existing_legal_id)
        assert (existing.oidc_provider_id, existing.oidc_group) == (None, None)
        linked = db.scalar(select(Team).where(Team.name == synced_legal))
        assert (linked.oidc_provider_id, linked.oidc_group) == (provider.id, legal)
        manual_id = db.scalar(select(Team.id).where(Team.name == manual))
        db.execute(user_teams.insert().values(user_id=user.id, team_id=manual_id, role='reader'))
        db.commit()
        user_id = user.id

    # Dropped from a group: the synced membership goes, the manual one stays.
    _oidc_login(client, monkeypatch, 'group-sync', sub=sub, email=f'{sub}@example.com', groups=[legal])
    with _db() as db:
        assert _team_names(db, user_id) == {synced_legal: provider.id, manual: None}

    # Groups left out of the token for their number (Entra groups overage) change nothing.
    _oidc_login(
        client, monkeypatch, 'group-sync', sub=sub, email=f'{sub}@example.com', _claim_names={'groups': 'src1'},
    )
    with _db() as db:
        assert _team_names(db, user_id) == {synced_legal: provider.id, manual: None}

    _oidc_login(client, monkeypatch, 'group-sync', sub=sub, email=f'{sub}@example.com')
    with _db() as db:
        assert _team_names(db, user_id) == {manual: None}


def test_oidc_group_sync_off_ignores_groups_claim(client, monkeypatch) -> None:
    _make_oidc_provider('group-sync-off')
    group = f'Ignored-{uuid.uuid4().hex[:6]}'
    _oidc_login(client, monkeypatch, 'group-sync-off', sub=f'no-sync-{group}', email=f'{group}@example.com', groups=[group])
    with _db() as db:
        assert db.scalar(select(Team.id).where(Team.name == group)) is None


def test_admin_can_assign_bot_admin_role(client: TestClient) -> None:
    _create_user(username='roleadmin', email='roleadmin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    _login(client, 'roleadmin', 'CorrectHorse1')
    created = client.post('/api/v1/auth/admin/users', json={
        'username': f'botadmin-{uuid.uuid4().hex[:6]}', 'email': f'ba-{uuid.uuid4().hex[:6]}@example.com',
        'role': 'bot_admin',
    })
    assert created.status_code == 201, created.text
    assert created.json()['role'] == 'bot_admin'


def _role_provider(slug: str) -> AuthProvider:
    provider = _make_oidc_provider(slug)
    with _db() as db:
        row = db.get(AuthProvider, provider.id)
        row.admin_group = 'weave-admins'
        row.bot_admin_group = 'weave-bot-admins'
        db.commit()
    return provider


def _role_of(sub: str) -> tuple[UserRole, bool]:
    with _db() as db:
        user = db.scalar(select(User).where(User.oidc_subject == sub))
        return user.role, user.role_from_oidc


def test_oidc_role_follows_groups_and_a_missing_claim_means_none(client, monkeypatch) -> None:
    _role_provider('role-sync')
    # Another active admin, so demoting the synced one is allowed.
    _create_user(username='role-sync-keeper', email='role-sync-keeper@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    sub = f'role-sync-{uuid.uuid4().hex[:6]}'

    def login(**claims):
        response = _oidc_login(client, monkeypatch, 'role-sync', sub=sub, email=f'{sub}@example.com', **claims)
        assert response.status_code == 302

    login(groups=['weave-admins', 'other'])
    assert _role_of(sub) == (UserRole.ADMIN, True)
    login(groups=['weave-bot-admins'])
    assert _role_of(sub) == (UserRole.BOT_ADMIN, True)
    login()
    assert _role_of(sub) == (UserRole.USER, False)
    login(groups=['weave-admins'])
    login(groups=None)
    assert _role_of(sub) == (UserRole.USER, False)


_USERINFO = {'userinfo_endpoint': 'https://idp.example.com/userinfo'}


@pytest.mark.parametrize('login_options', [
    {'_claim_names': {'groups': 'src1'}},
    {'hasgroups': True},
    {'discovery_extra': _USERINFO, 'userinfo_raises': True},
    {'discovery_extra': _USERINFO, 'userinfo_response': {'sub': 'someone-else'}},
], ids=['overage', 'overage-implicit', 'userinfo-failed', 'userinfo-discarded'])
def test_oidc_role_is_kept_while_the_groups_are_unknown(client, monkeypatch, login_options) -> None:
    slug = f'role-unknown-{uuid.uuid4().hex[:6]}'
    _role_provider(slug)
    sub = f'{slug}-sub'
    _oidc_login(client, monkeypatch, slug, sub=sub, email=f'{sub}@example.com', groups=['weave-bot-admins'])
    _oidc_login(client, monkeypatch, slug, sub=sub, email=f'{sub}@example.com', **login_options)
    assert _role_of(sub) == (UserRole.BOT_ADMIN, True)


def test_oidc_role_is_withdrawn_when_userinfo_has_no_groups_either(client, monkeypatch) -> None:
    _role_provider('role-userinfo')
    sub = f'role-userinfo-{uuid.uuid4().hex[:6]}'
    _oidc_login(client, monkeypatch, 'role-userinfo', sub=sub, email=f'{sub}@example.com', groups=['weave-bot-admins'])
    _oidc_login(
        client, monkeypatch, 'role-userinfo', sub=sub, email=f'{sub}@example.com',
        discovery_extra=_USERINFO, userinfo_response={'sub': sub},
    )
    assert _role_of(sub) == (UserRole.USER, False)


def test_oidc_role_never_lowers_a_role_set_by_hand(client, monkeypatch) -> None:
    _role_provider('role-manual')
    sub = f'role-manual-{uuid.uuid4().hex[:6]}'
    _oidc_login(client, monkeypatch, 'role-manual', sub=sub, email=f'{sub}@example.com', groups=[])
    with _db() as db:
        user = db.scalar(select(User).where(User.oidc_subject == sub))
        user.role = UserRole.ADMIN
        db.commit()
    _oidc_login(client, monkeypatch, 'role-manual', sub=sub, email=f'{sub}@example.com', groups=['weave-bot-admins'])
    assert _role_of(sub) == (UserRole.ADMIN, False)


def test_oidc_role_sync_keeps_the_last_active_admin(client, monkeypatch) -> None:
    _role_provider('role-last')
    sub = f'role-last-{uuid.uuid4().hex[:6]}'
    _oidc_login(client, monkeypatch, 'role-last', sub=sub, email=f'{sub}@example.com', groups=['weave-admins'])
    with _db() as db:
        me = db.scalar(select(User.id).where(User.oidc_subject == sub))
        others = db.scalars(select(User).where(User.role == UserRole.ADMIN, User.id != me, User.is_active.is_(True))).all()
        for other in others:
            other.is_active = False
        db.commit()
        other_ids = [other.id for other in others]
    try:
        _oidc_login(client, monkeypatch, 'role-last', sub=sub, email=f'{sub}@example.com', groups=[])
        assert _role_of(sub) == (UserRole.ADMIN, True)
    finally:
        with _db() as db:
            for other in db.scalars(select(User).where(User.id.in_(other_ids))).all():
                other.is_active = True
            db.commit()


def _access_provider(slug: str) -> AuthProvider:
    provider = _make_oidc_provider(slug)
    with _db() as db:
        row = db.get(AuthProvider, provider.id)
        row.access_group = 'weave-users'
        row.admin_group = 'weave-admins'
        db.commit()
    return provider


def _user_exists(sub: str) -> bool:
    with _db() as db:
        return db.scalar(select(User).where(User.oidc_subject == sub)) is not None


def test_oidc_access_group_admits_members(client, monkeypatch) -> None:
    _access_provider('access-member')
    sub = f'access-member-{uuid.uuid4().hex[:6]}'
    response = _oidc_login(client, monkeypatch, 'access-member', sub=sub, email=f'{sub}@example.com', groups=['weave-users', 'other'])
    assert response.status_code == 302
    assert _role_of(sub) == (UserRole.USER, False)


def test_oidc_access_group_admits_admin_group_members_as_admin(client, monkeypatch) -> None:
    _access_provider('access-admin')
    sub = f'access-admin-{uuid.uuid4().hex[:6]}'
    response = _oidc_login(client, monkeypatch, 'access-admin', sub=sub, email=f'{sub}@example.com', groups=['weave-admins'])
    assert response.status_code == 302
    assert _role_of(sub) == (UserRole.ADMIN, True)


@pytest.mark.parametrize('claims', [{'groups': ['other']}, {}], ids=['non-member', 'claim-missing'])
def test_oidc_access_group_denies_outsiders_without_creating_a_user(client, monkeypatch, claims) -> None:
    slug = f'access-deny-{uuid.uuid4().hex[:6]}'
    _access_provider(slug)
    sub = f'{slug}-sub'
    response = _oidc_login(client, monkeypatch, slug, sub=sub, email=f'{sub}@example.com', **claims)
    # A friendly landing, not a bare 403: the login page shows the
    # provider's own access_denied_message for `?denied=<slug>`.
    assert response.status_code == 302
    assert response.headers['location'].endswith(f'/login?denied={slug}')
    assert auth_module.session_cookie_name() not in response.cookies
    assert not _user_exists(sub)


def test_oidc_access_denial_keeps_the_handoff_context_for_a_retry(client, monkeypatch) -> None:
    slug = f'access-handoff-{uuid.uuid4().hex[:6]}'
    _access_provider(slug)
    monkeypatch.setattr(auth_module.settings, 'handoff_callback_url', 'https://chat.example.com/api/auth/sso/callback')
    monkeypatch.setattr(auth_module.settings, 'handoff_secret', 'x' * 32)
    response = _oidc_login(
        client, monkeypatch, slug, sub=f'{slug}-sub', email=f'{slug}@example.com', groups=['other'],
        authorize_query='handoff=1&handoff_state=abc',
    )
    assert response.status_code == 302
    location = response.headers['location']
    assert f'denied={slug}' in location and 'handoff=1' in location and 'handoff_state=abc' in location


def test_oidc_return_to_lands_on_the_deep_link(client, monkeypatch) -> None:
    slug = f'return-to-{uuid.uuid4().hex[:6]}'
    _make_oidc_provider(slug)
    target = '/jobs/abc?tab=raw#line-3'
    response = _oidc_login(
        client, monkeypatch, slug, sub=f'{slug}-sub', email=f'{slug}@example.com',
        authorize_query=urlencode({'return_to': target}),
    )
    assert response.status_code == 302
    assert response.headers['location'] == f'{settings.cors_origins[0].rstrip("/")}{target}'


@pytest.mark.parametrize(
    'return_to',
    ['//evil.com', '/\\evil.com', '/\t/evil.com', 'https://evil.com', '////evil.com', '/' + 'a' * 2048],
    ids=['protocol-relative', 'backslash', 'control-char', 'absolute', 'slash-run', 'too-long'],
)
def test_oidc_return_to_ignores_foreign_targets(client, monkeypatch, return_to) -> None:
    slug = f'return-bad-{uuid.uuid4().hex[:6]}'
    _make_oidc_provider(slug)
    response = _oidc_login(
        client, monkeypatch, slug, sub=f'{slug}-sub', email=f'{slug}@example.com',
        authorize_query=urlencode({'return_to': return_to}),
    )
    assert response.status_code == 302
    assert response.headers['location'] == settings.cors_origins[0]


def test_oidc_return_to_does_not_change_a_handoff_login(client, monkeypatch) -> None:
    slug = f'return-handoff-{uuid.uuid4().hex[:6]}'
    _make_oidc_provider(slug)
    monkeypatch.setattr(settings, 'handoff_callback_url', HANDOFF_CALLBACK)
    monkeypatch.setattr(settings, 'handoff_secret', HANDOFF_SECRET)
    response = _oidc_login(
        client, monkeypatch, slug, sub=f'{slug}-sub', email=f'{slug}@example.com',
        authorize_query=urlencode({'handoff': '1', 'handoff_state': 'abc', 'return_to': '/jobs/abc'}),
    )
    assert response.status_code == 302
    location = response.headers['location']
    assert location.startswith(HANDOFF_CALLBACK)
    assert parse_qs(urlsplit(location).query)['state'] == ['abc']


def test_oidc_access_denial_ends_the_chat_identity(client, monkeypatch) -> None:
    monkeypatch.setattr(settings, 'handoff_secret', HANDOFF_SECRET)
    slug = f'access-chat-{uuid.uuid4().hex[:6]}'
    _access_provider(slug)
    sub = f'{slug}-sub'

    def chat_identity_status(*groups: str) -> int:
        _oidc_login(client, monkeypatch, slug, sub=sub, email=f'{sub}@example.com', groups=list(groups))
        with _db() as db:
            user_id = db.scalar(select(User.id).where(User.oidc_subject == sub))
        return client.get(
            f'/api/v1/auth/handoff/identity/{user_id}', headers={'X-Weave-Handoff-Secret': HANDOFF_SECRET}
        ).status_code

    assert chat_identity_status('weave-users') == 200
    assert chat_identity_status('other') == 404
    assert chat_identity_status('weave-users') == 200


def test_oidc_access_group_keeps_an_existing_user_out_without_touching_the_account(client, monkeypatch) -> None:
    _access_provider('access-left')
    sub = f'access-left-{uuid.uuid4().hex[:6]}'
    assert _oidc_login(client, monkeypatch, 'access-left', sub=sub, email=f'{sub}@example.com', groups=['weave-users']).status_code == 302
    with _db() as db:
        grant_knowledge_access(db.scalar(select(User.id).where(User.oidc_subject == sub)), slug=f'access-{sub}')
    # A personal token minted while still a member ...
    created = client.post('/api/v1/auth/tokens', json={'name': 'script'})
    assert created.status_code == 201, created.text
    raw_token = created.json()['token']
    assert client.get('/api/v1/auth/me', headers={'Authorization': f'Bearer {raw_token}'}).status_code == 200
    with _db() as db:
        user = db.scalar(select(User).where(User.oidc_subject == sub))
        assert db.scalar(select(func.count()).select_from(auth_module.SessionModel).where(auth_module.SessionModel.user_id == user.id)) == 1
    client.cookies.clear()
    denied = _oidc_login(client, monkeypatch, 'access-left', sub=sub, email=f'{sub}@example.com', groups=[])
    assert denied.status_code == 302 and 'denied=access-left' in denied.headers['location']
    # ... stops working the moment the group turns the person away, as does
    # every session; the account itself stays as it was.
    assert client.get('/api/v1/auth/me', headers={'Authorization': f'Bearer {raw_token}'}).status_code == 401
    with _db() as db:
        user = db.scalar(select(User).where(User.oidc_subject == sub))
        assert user is not None and user.is_active
        assert db.scalar(select(func.count()).select_from(auth_module.SessionModel).where(auth_module.SessionModel.user_id == user.id)) == 0
        assert db.scalar(select(func.count()).select_from(auth_module.ApiToken).where(auth_module.ApiToken.user_id == user.id)) == 0


def test_oidc_access_group_never_shuts_out_the_last_active_admin(client, monkeypatch) -> None:
    _access_provider('access-last')
    sub = f'access-last-{uuid.uuid4().hex[:6]}'
    _oidc_login(client, monkeypatch, 'access-last', sub=sub, email=f'{sub}@example.com', groups=['weave-admins'])
    with _db() as db:
        me = db.scalar(select(User.id).where(User.oidc_subject == sub))
        others = db.scalars(select(User).where(User.role == UserRole.ADMIN, User.id != me, User.is_active.is_(True))).all()
        for other in others:
            other.is_active = False
        db.commit()
        other_ids = [other.id for other in others]
    client.cookies.clear()
    try:
        # In no group at all (a mistyped IdP group, say): still signed in, so the
        # provider settings stay reachable; the role sync keeps the admin too.
        response = _oidc_login(client, monkeypatch, 'access-last', sub=sub, email=f'{sub}@example.com', groups=[])
        assert response.status_code == 302
        assert 'denied=' not in response.headers['location']
        assert auth_module.session_cookie_name() in response.cookies
        assert _role_of(sub) == (UserRole.ADMIN, True)
    finally:
        with _db() as db:
            for other in db.scalars(select(User).where(User.id.in_(other_ids))).all():
                other.is_active = True
            db.commit()


def test_admin_provider_access_group_round_trips_and_empty_string_clears(client: TestClient) -> None:
    _create_user(username='accessgroupadmin', email='accessgroupadmin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    _login(client, 'accessgroupadmin', 'CorrectHorse1')
    created = client.post('/api/v1/auth/admin/providers', json={
        'slug': 'access-round-trip', 'display_name': 'Access', 'issuer_url': 'https://idp.example.com',
        'client_id': 'client123', 'client_secret': 'secret', 'access_group': ' weave-users ', 'enabled': True,
        'access_denied_message': ' Bitte bei it@example.com beantragen. ',
    })
    assert created.status_code == 201, created.text
    assert created.json()['access_group'] == 'weave-users'
    assert created.json()['access_denied_message'] == 'Bitte bei it@example.com beantragen.'
    # The login page reads it from the public listing.
    public = client.get('/api/v1/auth/providers').json()['items']
    assert next(p for p in public if p['slug'] == 'access-round-trip')['access_denied_message'] == 'Bitte bei it@example.com beantragen.'
    provider_id = created.json()['id']
    untouched = client.patch(f'/api/v1/auth/admin/providers/{provider_id}', json={'display_name': 'Still access'})
    assert untouched.status_code == 200, untouched.text
    assert untouched.json()['access_group'] == 'weave-users'
    cleared = client.patch(f'/api/v1/auth/admin/providers/{provider_id}', json={'access_group': ''})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()['access_group'] is None


@pytest.mark.parametrize('slug', ['a/b', 'a?b', 'a#b', 'a b', 'a_b', '..', 'ä'])
def test_admin_provider_create_rejects_slugs_that_break_the_login_url(slug: str) -> None:
    """The slug is a path segment of /auth/oidc/<slug>/authorize.
    Only creation enforces the pattern (ProviderUpdateRequest has no slug),
    so existing providers keep theirs."""
    from pydantic import ValidationError

    from app.schemas.auth import ProviderCreateRequest

    base = {'display_name': 'Slug', 'issuer_url': 'https://idp.example.com', 'client_id': 'c', 'client_secret': 's'}
    with pytest.raises(ValidationError):
        ProviderCreateRequest(**base, slug=slug)
    # Still normalized as create_provider did before (strip + lowercase).
    assert ProviderCreateRequest(**base, slug=' Corp-IdP2 ').slug == 'corp-idp2'


# --- identity lifecycle ----------------------------


def _set_session_created_at(user_id: str, created_at) -> None:
    with _db() as db:
        for session in db.scalars(select(auth_module.SessionModel).where(auth_module.SessionModel.user_id == user_id)):
            session.created_at = created_at
        db.commit()


def test_a_session_ends_twelve_hours_after_login(client: TestClient) -> None:
    """Fixed lifetime, no sliding extension: a session older than 12 hours
    is rejected and deleted even though it was in use the whole time."""
    from datetime import datetime, timedelta, timezone

    suffix = uuid.uuid4().hex[:6]
    user = _create_user(username=f'lifetime-{suffix}', email=f'lifetime-{suffix}@example.com')
    assert _login(client, user.username, 'CorrectHorse1').status_code == 200
    assert client.get('/api/v1/auth/me').status_code == 200

    _set_session_created_at(user.id, datetime.now(timezone.utc) - timedelta(hours=11, minutes=59))
    assert client.get('/api/v1/auth/me').status_code == 200
    _set_session_created_at(user.id, datetime.now(timezone.utc) - timedelta(hours=12, minutes=1))
    assert client.get('/api/v1/auth/me').status_code == 401
    with _db() as db:
        assert db.scalar(
            select(func.count()).select_from(auth_module.SessionModel).where(auth_module.SessionModel.user_id == user.id)
        ) == 0


def test_an_oidc_account_lapses_without_a_recent_idp_login(client, monkeypatch) -> None:
    """A person removed at the IdP keeps nothing beyond the
    revalidation window -- not the session, not a personal token, not the
    chat's handoff identity. The next successful IdP login restores it."""
    from datetime import datetime, timedelta, timezone

    _make_oidc_provider('lapse')
    monkeypatch.setattr(settings, 'handoff_secret', 'identity-service-secret')
    sub = f'lapse-{uuid.uuid4().hex[:6]}'
    assert _oidc_login(client, monkeypatch, 'lapse', sub=sub, email=f'{sub}@example.com').status_code == 302
    with _db() as db:
        user_id = db.scalar(select(User.id).where(User.oidc_subject == sub))
        assert db.get(User, user_id).oidc_validated_at is not None
    grant_knowledge_access(user_id, slug=f'access-{sub}')
    raw_token = client.post('/api/v1/auth/tokens', json={'name': 'script'}).json()['token']
    bearer = {'Authorization': f'Bearer {raw_token}'}
    identity_url = f'/api/v1/auth/handoff/identity/{user_id}'
    secret = {'X-Weave-Handoff-Secret': 'identity-service-secret'}
    bare = TestClient(app, headers=BROWSER_HEADERS)
    assert bare.get('/api/v1/auth/me', headers=bearer).status_code == 200
    assert bare.get(identity_url, headers=secret).status_code == 200

    with _db() as db:
        db.get(User, user_id).oidc_validated_at = datetime.now(timezone.utc) - timedelta(hours=12, minutes=1)
        db.commit()

    assert client.get('/api/v1/auth/me').status_code == 401
    assert bare.get('/api/v1/auth/me', headers=bearer).status_code == 401
    assert bare.get(identity_url, headers=secret).status_code == 404

    client.cookies.clear()
    assert _oidc_login(client, monkeypatch, 'lapse', sub=sub, email=f'{sub}@example.com').status_code == 302
    assert bare.get('/api/v1/auth/me', headers=bearer).status_code == 200


def test_an_admin_api_token_cannot_administer_identities(client: TestClient) -> None:
    """A token may not mint tokens, so it may not reach them
    indirectly either -- no user creation, password reset or technical
    identity through Bearer, even for an admin."""
    suffix = uuid.uuid4().hex[:6]
    admin = _create_user(username=f'patadmin-{suffix}', email=f'patadmin-{suffix}@example.com', role=UserRole.ADMIN)
    target = _create_user(username=f'pattarget-{suffix}', email=f'pattarget-{suffix}@example.com')
    assert _login(client, admin.username, 'CorrectHorse1').status_code == 200
    raw_token = client.post('/api/v1/auth/tokens', json={'name': 'admin-script'}).json()['token']
    bare = TestClient(app, headers=BROWSER_HEADERS)
    bearer = {'Authorization': f'Bearer {raw_token}'}

    created = bare.post('/api/v1/auth/admin/users', json={
        'username': f'patnew-{suffix}', 'email': f'patnew-{suffix}@example.com', 'role': 'admin',
    }, headers=bearer)
    assert created.status_code == 403
    reset = bare.patch(f'/api/v1/auth/admin/users/{target.id}', json={'password': 'Hijacked-Passw0rd'}, headers=bearer)
    assert reset.status_code == 403
    identity = bare.post('/api/v1/auth/admin/technical-identities', json={'name': f'pat-{suffix}'}, headers=bearer)
    assert identity.status_code == 403
    with _db() as db:
        assert db.scalar(select(User).where(User.username == f'patnew-{suffix}')) is None

    # The same admin in a browser session still can.
    assert client.patch(f'/api/v1/auth/admin/users/{target.id}', json={'password': 'BrandNewHorse2'}).status_code == 200


# --- OIDC re-authentication before backup export/import ------------

_REAUTH_EXPORT = {'passphrase': 'a-decent-passphrase-1234'}


@pytest.fixture
def _backup_env(monkeypatch, tmp_path):
    import app.api.backup as backup_api

    monkeypatch.setattr(backup_api, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(settings, 'backup_dir', tmp_path / 'backups')


def _oidc_admin(client: TestClient, monkeypatch: pytest.MonkeyPatch, slug: str, sub: str) -> str:
    """An OIDC-only admin signed in through `slug` (ordinary login, no
    re-authentication yet); returns the user id."""
    _make_oidc_provider(slug)
    assert _oidc_login(client, monkeypatch, slug, sub=sub, email=f'{sub}@example.com', preferred_username=sub).status_code == 302
    with _db() as db:
        user = db.scalar(select(User).where(User.oidc_subject == sub))
        user.role = UserRole.ADMIN
        db.commit()
        return user.id


def _reauth(client: TestClient, monkeypatch: pytest.MonkeyPatch, *, before_callback=None, **claim_overrides):
    """Drives GET /oidc/reauth -> IdP -> callback; returns (authorize, callback)."""
    authorize = client.get('/api/v1/auth/oidc/reauth', params={'return_to': '/admin?tab=backup'}, follow_redirects=False)
    if authorize.status_code != 302:
        return authorize, None
    signing_key, key_set = _rsa_keypair_and_jwks()
    claims = {'nonce': 'fixed-oidc-test-token', 'auth_time': int(time.time()), **claim_overrides}
    id_token = _sign_id_token(signing_key, **claims)
    monkeypatch.setattr(
        auth_module, 'exchange_code_for_tokens', lambda token_endpoint, **kw: {'id_token': id_token, 'access_token': 'at'}
    )
    monkeypatch.setattr(auth_module, 'fetch_jwks', lambda jwks_uri, **_: key_set)
    if before_callback is not None:
        before_callback()
    slug = parse_qs(urlsplit(authorize.headers['location']).query)['redirect_uri'][0].split('/oidc/')[1].split('/')[0]
    callback = client.get(
        f'/api/v1/auth/oidc/{slug}/callback',
        params={'code': 'auth-code-reauth', 'state': 'fixed-oidc-test-token'},
        follow_redirects=False,
    )
    return authorize, callback


def _markers(user_id: str) -> list:
    with _db() as db:
        return [s.reauthenticated_at for s in db.scalars(select(SessionModel).where(SessionModel.user_id == user_id))]


def test_oidc_reauth_marks_the_session_and_unlocks_backup(client, monkeypatch, _backup_env):
    user_id = _oidc_admin(client, monkeypatch, 'reauth-ok', 'reauth-ok-sub')
    session_cookie = client.cookies.get('weave_ingest_session')
    # An ordinary OIDC login -- however recent -- is not the step-up.
    assert client.post('/api/v1/admin/backup/exports', json=_REAUTH_EXPORT).status_code == 403

    authorize, callback = _reauth(client, monkeypatch, sub='reauth-ok-sub')
    query = parse_qs(urlsplit(authorize.headers['location']).query)
    assert query['prompt'] == ['login'] and query['max_age'] == ['0']
    assert callback.status_code == 302, callback.text
    assert callback.headers['location'].endswith('/admin?tab=backup')
    # No new session: the existing one carries the proof.
    assert client.cookies.get('weave_ingest_session') == session_cookie
    markers = _markers(user_id)
    assert len(markers) == 1 and markers[0] is not None

    resp = client.post('/api/v1/admin/backup/exports', json=_REAUTH_EXPORT)
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize(
    'claims',
    [
        pytest.param({'auth_time': _OMIT}, id='auth_time-missing'),
        pytest.param({'auth_time': 'now'}, id='auth_time-not-a-number'),
        pytest.param({'auth_time': True}, id='auth_time-bool'),
        # The IdP ignored prompt=login/max_age=0 and reused its SSO session.
        pytest.param({'auth_time': int(time.time()) - 600}, id='auth_time-before-the-flow'),
        pytest.param({'auth_time': int(time.time()) + 3600}, id='auth_time-in-the-future'),
        # Another account at the same IdP.
        pytest.param({'sub': 'someone-else'}, id='other-subject'),
    ],
)
def test_oidc_reauth_refuses_without_valid_proof(client, monkeypatch, _backup_env, claims):
    unique = uuid.uuid4().hex[:8]
    user_id = _oidc_admin(client, monkeypatch, f'reauth-bad-{unique}', f'reauth-bad-sub-{unique}')
    _, callback = _reauth(client, monkeypatch, **{'sub': f'reauth-bad-sub-{unique}', **claims})
    assert callback.status_code == 403
    assert callback.json()['detail'] == 'OIDC re-authentication failed'
    assert _markers(user_id) == [None]
    assert client.post('/api/v1/admin/backup/exports', json=_REAUTH_EXPORT).status_code == 403


def test_oidc_reauth_is_bound_to_the_session_that_started_it(client, monkeypatch, _backup_env):
    """The callback must arrive with the very session the flow started from:
    a session ended in between (logout, expiry) is refused, and the proof
    lands nowhere."""
    user_id = _oidc_admin(client, monkeypatch, 'reauth-bound', 'reauth-bound-sub')

    def end_session():
        with _db() as db:
            db.query(SessionModel).filter(SessionModel.user_id == user_id).delete()
            db.commit()

    _, callback = _reauth(client, monkeypatch, sub='reauth-bound-sub', before_callback=end_session)
    assert callback.status_code == 403
    assert _markers(user_id) == []


def test_oidc_reauth_state_of_one_session_does_not_mark_another(client, monkeypatch, _backup_env):
    """The state cookie names the session it was issued for: carried into
    another session's browser (here: the same user signed in a second time),
    the callback is refused for both."""
    user_id = _oidc_admin(client, monkeypatch, 'reauth-swap', 'reauth-swap-sub')
    second = TestClient(app, headers=BROWSER_HEADERS)
    assert _oidc_login(second, monkeypatch, 'reauth-swap', sub='reauth-swap-sub').status_code == 302

    def swap_session_cookie():
        client.cookies.set('weave_ingest_session', second.cookies.get('weave_ingest_session'))

    _, callback = _reauth(client, monkeypatch, sub='reauth-swap-sub', before_callback=swap_session_cookie)
    assert callback.status_code == 403
    assert _markers(user_id) == [None, None]


def test_oidc_reauth_start_needs_an_oidc_admin_browser_session(client, monkeypatch):
    # No session at all.
    assert client.get('/api/v1/auth/oidc/reauth', follow_redirects=False).status_code == 401
    # An API token of a re-authenticating admin cannot start it either.
    _oidc_admin(client, monkeypatch, 'reauth-start', 'reauth-start-sub')
    raw_token = client.post('/api/v1/auth/tokens', json={'name': 'reauth-script'}).json()['token']
    bare = TestClient(app, headers={**BROWSER_HEADERS, 'Authorization': f'Bearer {raw_token}'})
    assert bare.get('/api/v1/auth/oidc/reauth', follow_redirects=False).status_code == 403
    # A local account has no identity provider to re-authenticate with.
    local = TestClient(app, headers=BROWSER_HEADERS)
    with _db() as db:
        db.add(User(username='reauth-local', email='reauth-local@example.com', password_hash=hash_password('pw-reauth-local-1'),
                    role=UserRole.ADMIN, is_active=True))
        db.commit()
    assert local.post('/api/v1/auth/login', json={'identifier': 'reauth-local', 'password': 'pw-reauth-local-1'}).status_code == 200
    assert local.get('/api/v1/auth/oidc/reauth', follow_redirects=False).status_code == 403


def test_api_token_of_a_reauthenticated_admin_cannot_start_a_backup(client, monkeypatch, _backup_env):
    _oidc_admin(client, monkeypatch, 'reauth-pat', 'reauth-pat-sub')
    raw_token = client.post('/api/v1/auth/tokens', json={'name': 'backup-script'}).json()['token']
    _, callback = _reauth(client, monkeypatch, sub='reauth-pat-sub')
    assert callback.status_code == 302
    bare = TestClient(app, headers={**BROWSER_HEADERS, 'Authorization': f'Bearer {raw_token}'})
    assert bare.post('/api/v1/admin/backup/exports', json=_REAUTH_EXPORT).status_code == 403


def _account_without_provider(client, monkeypatch, slug: str) -> tuple[str, str]:
    provider = _make_oidc_provider(slug)
    sub = f'{slug}-sub'
    _oidc_login(client, monkeypatch, slug, sub=sub, email=f'{sub}@example.com')
    client.cookies.clear()
    _create_user(username=f'{slug}-admin', email=f'{slug}-admin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    _login(client, f'{slug}-admin', 'CorrectHorse1')
    assert client.delete(f'/api/v1/auth/admin/providers/{provider.id}').status_code == 200
    with _db() as db:
        user = db.scalar(select(User).where(User.oidc_subject == sub))
        user.oidc_validated_at = datetime.now(timezone.utc) - timedelta(hours=13)
        db.commit()
        return user.id, sub


def test_password_reset_turns_an_account_without_provider_into_a_local_one(client, monkeypatch) -> None:
    slug = f'gone-local-{uuid.uuid4().hex[:6]}'
    user_id, sub = _account_without_provider(client, monkeypatch, slug)
    listed = client.get('/api/v1/auth/admin/users').json()['items']
    assert next(item for item in listed if item['id'] == user_id)['oidc_provider_missing'] is True

    reset = client.patch(f'/api/v1/auth/admin/users/{user_id}', json={'password': 'NewPassword1'})
    assert reset.status_code == 200, reset.text
    assert reset.json()['oidc_provider_missing'] is False

    client.cookies.clear()
    assert _login(client, f'{sub}@example.com', 'NewPassword1').status_code == 200
    assert client.get('/api/v1/auth/me').json()['id'] == user_id


def test_account_without_provider_can_be_assigned_to_the_recreated_one(client, monkeypatch) -> None:
    slug = f'gone-again-{uuid.uuid4().hex[:6]}'
    user_id, sub = _account_without_provider(client, monkeypatch, slug)
    recreated = _make_oidc_provider(f'{slug}-new')

    assigned = client.patch(f'/api/v1/auth/admin/users/{user_id}', json={'oidc_provider_id': recreated.id})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()['oidc_provider_id'] == recreated.id
    assert assigned.json()['oidc_assignment_pending'] is True

    client.cookies.clear()
    assert _oidc_login(client, monkeypatch, recreated.slug, sub=sub, email=f'{sub}@example.com').status_code == 302
    me = client.get('/api/v1/auth/me').json()
    assert (me['id'], me['oidc_assignment_pending']) == (user_id, False)

    client.cookies.clear()
    _login(client, f'{slug}-admin', 'CorrectHorse1')
    again = client.patch(f'/api/v1/auth/admin/users/{user_id}', json={'oidc_provider_id': recreated.id})
    assert again.status_code == 409


def test_a_wrong_provider_assignment_can_be_corrected_until_the_first_sign_in(client, monkeypatch) -> None:
    slug = f'gone-wrong-{uuid.uuid4().hex[:6]}'
    user_id, sub = _account_without_provider(client, monkeypatch, slug)
    wrong, right = _make_oidc_provider(f'{slug}-wrong'), _make_oidc_provider(f'{slug}-right')
    path = f'/api/v1/auth/admin/users/{user_id}'
    for provider in (wrong, wrong, right):
        assigned = client.patch(path, json={'oidc_provider_id': provider.id})
        assert assigned.status_code == 200, assigned.text
        assert assigned.json()['oidc_provider_id'] == provider.id

    client.cookies.clear()
    assert _oidc_login(client, monkeypatch, right.slug, sub=sub, email=f'{sub}@example.com').status_code == 302
    assert client.get('/api/v1/auth/me').json()['id'] == user_id


def test_password_reset_undoes_an_unconfirmed_provider_assignment(client, monkeypatch) -> None:
    slug = f'gone-undo-{uuid.uuid4().hex[:6]}'
    user_id, sub = _account_without_provider(client, monkeypatch, slug)
    wrong = _make_oidc_provider(f'{slug}-wrong')
    path = f'/api/v1/auth/admin/users/{user_id}'
    assert client.patch(path, json={'oidc_provider_id': wrong.id}).status_code == 200

    reset = client.patch(path, json={'password': 'NewPassword1'}).json()
    assert (reset['oidc_provider_id'], reset['oidc_assignment_pending'], reset['oidc_provider_missing']) == (None, False, False)
    client.cookies.clear()
    assert _login(client, f'{sub}@example.com', 'NewPassword1').status_code == 200


def test_password_reset_keeps_the_link_after_an_access_denial(client, monkeypatch) -> None:
    slug = f'denied-link-{uuid.uuid4().hex[:6]}'
    provider = _access_provider(slug)
    sub = f'{slug}-sub'
    for group in ('weave-users', 'other'):
        _oidc_login(client, monkeypatch, slug, sub=sub, email=f'{sub}@example.com', groups=[group])
    client.cookies.clear()
    _create_user(username=f'{slug}-admin', email=f'{slug}-admin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    _login(client, f'{slug}-admin', 'CorrectHorse1')
    with _db() as db:
        user_id = db.scalar(select(User.id).where(User.oidc_subject == sub))
    reset = client.patch(f'/api/v1/auth/admin/users/{user_id}', json={'password': 'NewPassword1'})
    assert reset.json()['oidc_provider_id'] == provider.id


def test_assigning_a_provider_refuses_an_identity_that_is_taken(client, monkeypatch) -> None:
    slug = f'gone-taken-{uuid.uuid4().hex[:6]}'
    user_id, sub = _account_without_provider(client, monkeypatch, slug)
    other = _make_oidc_provider(f'{slug}-new')
    path = f'/api/v1/auth/admin/users/{user_id}'
    assert client.patch(path, json={'oidc_provider_id': 'unknown'}).status_code == 404
    with _db() as db:
        db.add(User(username=f'{slug}-twin', email=f'{slug}-twin@example.com', role=UserRole.USER, oidc_provider_id=other.id, oidc_subject=sub))
        db.commit()
    assert client.patch(path, json={'oidc_provider_id': other.id}).status_code == 409


def test_local_login_is_refused_while_the_provider_confirmation_is_stale(client, monkeypatch) -> None:
    user = _create_user(username='stalesso', email='stalesso@example.com', password='CorrectHorse1')
    with _db() as db:
        db.get(User, user.id).oidc_subject = 'stale-sso-sub'
        db.commit()
    resp = _login(client, 'stalesso', 'CorrectHorse1')
    assert resp.status_code == 401
    assert auth_module.session_cookie_name() not in resp.cookies


@contextmanager
def _no_other_admins():
    with _db() as db:
        others = db.scalars(select(User).where(User.role == UserRole.ADMIN, User.is_active.is_(True))).all()
        for other in others:
            other.is_active = False
        db.commit()
        other_ids = [other.id for other in others]
    try:
        yield
    finally:
        with _db() as db:
            for other in db.scalars(select(User).where(User.id.in_(other_ids))).all():
                other.is_active = True
            db.commit()


def test_deleting_or_disabling_the_provider_of_all_admins_is_refused(client, monkeypatch) -> None:
    slug = f'only-admins-{uuid.uuid4().hex[:6]}'
    provider = _role_provider(slug)
    path = f'/api/v1/auth/admin/providers/{provider.id}'
    with _no_other_admins():
        _oidc_login(client, monkeypatch, slug, sub=f'{slug}-sub', email=f'{slug}@example.com', groups=['weave-admins'])
        assert client.delete(path).status_code == 409
        assert client.patch(path, json={'enabled': False}).status_code == 409
        assert client.patch(path, json={'enabled': True, 'display_name': 'Login'}).json()['enabled'] is True
        _create_user(username=f'{slug}-local', email=f'{slug}-local@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
        assert client.patch(path, json={'enabled': False}).json()['enabled'] is False
        assert client.delete(path).status_code == 200


def _stranded_admin(state: str) -> None:
    slug = f'stranded-{uuid.uuid4().hex[:6]}'
    provider = _make_oidc_provider(slug)
    with _db() as db:
        db.get(AuthProvider, provider.id).enabled = state != 'disabled'
        db.add(User(
            username=slug, email=f'{slug}@example.com', role=UserRole.ADMIN, oidc_subject=slug,
            oidc_provider_id=None if state == 'deleted' else provider.id,
            oidc_validated_at=None if state == 'unconfirmed' else datetime.now(timezone.utc),
        ))
        db.commit()


@pytest.mark.parametrize('state', ['deleted', 'disabled', 'unconfirmed'])
def test_an_admin_who_cannot_sign_in_does_not_count_as_the_remaining_one(client, monkeypatch, state) -> None:
    slug = f'last-usable-{uuid.uuid4().hex[:6]}'
    with _no_other_admins():
        _stranded_admin(state)
        admin = _create_user(username=slug, email=f'{slug}@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
        _login(client, slug, 'CorrectHorse1')
        path = f'/api/v1/auth/admin/users/{admin.id}'
        assert client.patch(path, json={'role': 'user'}).status_code == 409
        assert client.patch(path, json={'is_active': False}).status_code == 409
        assert client.delete(path).status_code == 409


def test_oidc_role_of_the_last_admin_who_can_sign_in_is_kept(client, monkeypatch) -> None:
    slug = f'last-synced-{uuid.uuid4().hex[:6]}'
    _role_provider(slug)
    with _no_other_admins():
        _stranded_admin('deleted')
        for claims in ({'groups': ['weave-admins']}, {}):
            _oidc_login(client, monkeypatch, slug, sub=f'{slug}-sub', email=f'{slug}@example.com', **claims)
            assert _role_of(f'{slug}-sub') == (UserRole.ADMIN, True)


def test_a_new_issuer_requires_the_client_secret(client: TestClient) -> None:
    provider = _make_oidc_provider(f'issuer-{uuid.uuid4().hex[:6]}')
    _create_user(username='issueradmin', email='issueradmin@example.com', password='CorrectHorse1', role=UserRole.ADMIN)
    _login(client, 'issueradmin', 'CorrectHorse1')
    path = f'/api/v1/auth/admin/providers/{provider.id}'

    assert client.patch(path, json={'issuer_url': 'https://idp.example.com/', 'display_name': 'Gleich'}).status_code == 200
    refused = client.patch(path, json={'issuer_url': 'https://other.example.com'})
    assert refused.status_code == 422
    with _db() as db:
        assert db.get(AuthProvider, provider.id).issuer_url == 'https://idp.example.com/'
    changed = client.patch(path, json={'issuer_url': 'https://other.example.com', 'client_secret': 'other-secret'})
    assert changed.status_code == 200, changed.text
