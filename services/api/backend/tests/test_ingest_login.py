"""GET /v1/auth/ingest/login + /v1/auth/ingest/callback (app/api/auth.py):
the federated login that borrows Weave-Ingest's identities instead of
configuring an identity provider here a second time.

Weave-Ingest is mocked at the same level tests/test_oidc_auth.py mocks the
OIDC provider: the `httpx.Client` that app/services/ingest_identity.py's
own `_client()` constructs, via `httpx.MockTransport` -- so the real
request-building, status handling and response parsing run, only the
network is replaced.
"""

import ipaddress
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core import ratelimit
from app.core.auth import session_cookie_name
from app.core.config import settings
from app.core.security import hash_exchange_code
from app.main import app
from app.models.models import Session as SessionModel
from app.models.models import SessionExchangeCode, User
from app.services import ingest_identity
from tests.conftest import auth_headers, client, make_user_with_token

INGEST_LOGIN_URL = 'http://ingest.test/login'
INGEST_API_URL = 'http://ingest-backend.test'
HANDOFF_SECRET = 'shared-handoff-secret'
CHAT_RETURN_TO = 'http://chat.test/api/auth/sso/callback'

IDENTITY = {
    'subject': 'ingest-user-id-1',
    'username': 'matze',
    'email': 'matze@example.test',
    'team': 'rechtsabteilung',
    'is_admin': True,
}


@pytest.fixture(autouse=True)
def _cookie_isolation():
    client.cookies.clear()
    yield
    client.cookies.clear()


@pytest.fixture()
def configured(monkeypatch):
    monkeypatch.setattr(settings, 'ingest_login_url', INGEST_LOGIN_URL)
    monkeypatch.setattr(settings, 'ingest_api_url', INGEST_API_URL)
    monkeypatch.setattr(settings, 'ingest_handoff_secret', HANDOFF_SECRET)
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [CHAT_RETURN_TO])
    return None


def _mock_ingest(monkeypatch, *, identity=None, status_code=200, capture=None):
    """Replace the httpx client ingest_identity._client() builds."""

    def handler(request: httpx.Request) -> httpx.Response:
        if capture is not None:
            capture['url'] = str(request.url)
            capture['secret'] = request.headers.get('X-Weave-Handoff-Secret')
            capture['body'] = json.loads(request.content.decode('utf-8'))
        if status_code != 200:
            return httpx.Response(status_code, json={'detail': 'nope'})
        return httpx.Response(200, json=identity if identity is not None else IDENTITY)

    monkeypatch.setattr(
        ingest_identity, '_client', lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )


def _start_login(return_to: str | None = CHAT_RETURN_TO):
    params = {} if return_to is None else {'return_to': return_to}
    return client.get('/v1/auth/ingest/login', params=params, follow_redirects=False)


def _state_from(response) -> str:
    return parse_qs(urlsplit(response.headers['location']).query)['handoff_state'][0]


def _callback(code: str, state: str):
    return client.get(
        '/v1/auth/ingest/callback', params={'code': code, 'state': state}, follow_redirects=False
    )


def _db():
    from app.core.db import SessionLocal

    return SessionLocal()


# --- disabled by default ------------------------------------------------------

def test_both_routes_are_404_while_unconfigured() -> None:
    assert client.get('/v1/auth/ingest/login', follow_redirects=False).status_code == 404
    assert client.get('/v1/auth/ingest/callback', follow_redirects=False).status_code == 404


# --- step 1 -------------------------------------------------------------------

def test_login_redirects_to_ingest_asking_for_a_handoff(configured) -> None:
    resp = _start_login()

    assert resp.status_code == 302
    location = urlsplit(resp.headers['location'])
    assert f'{location.scheme}://{location.netloc}{location.path}' == INGEST_LOGIN_URL
    query = parse_qs(location.query)
    assert query['handoff'] == ['1']
    assert query['handoff_state'][0]
    # The state lives in a signed, path-scoped cookie, not in the URL alone.
    assert 'weave_api_ingest_state' in resp.cookies


def test_login_preserves_a_query_string_the_login_url_already_has(configured, monkeypatch) -> None:
    monkeypatch.setattr(settings, 'ingest_login_url', 'http://ingest.test/login?tenant=acme')

    query = parse_qs(urlsplit(_start_login().headers['location']).query)

    assert query['tenant'] == ['acme']
    assert query['handoff'] == ['1']


# --- step 2: the happy path ---------------------------------------------------

def test_round_trip_provisions_the_user_and_hands_a_code_to_the_chat(configured, monkeypatch) -> None:
    capture: dict = {}
    _mock_ingest(monkeypatch, capture=capture)
    start = _start_login()
    state = _state_from(start)

    resp = _callback('handoff-code-1', state)

    assert resp.status_code == 302
    # The redemption went out server-to-server, with the shared secret and
    # the login state Weave-Ingest bound the code to (ADR 0006).
    assert capture['url'] == f'{INGEST_API_URL}/api/v1/auth/handoff/exchange'
    assert capture['secret'] == HANDOFF_SECRET
    assert capture['body'] == {'code': 'handoff-code-1', 'state': state}

    # ...and the browser goes back to the chat with a one-time code for it.
    location = urlsplit(resp.headers['location'])
    assert f'{location.scheme}://{location.netloc}{location.path}' == CHAT_RETURN_TO
    chat_code = parse_qs(location.query)['code'][0]

    db = _db()
    try:
        user = db.query(User).one()
        # Keyed on Weave-Ingest's user id, namespaced so it can never
        # collide with a directly-configured OIDC provider's subject.
        assert user.oidc_subject == 'weave-ingest:ingest-user-id-1'
        assert user.username == 'matze'
        assert user.team == 'rechtsabteilung'
        assert user.is_admin is True
        assert db.query(SessionExchangeCode).filter_by(code_hash=hash_exchange_code(chat_code)).count() == 1
    finally:
        db.close()


def test_the_handed_over_code_works_at_the_existing_exchange_endpoint(configured, monkeypatch) -> None:
    _mock_ingest(monkeypatch)
    start = _start_login()
    resp = _callback('handoff-code-2', _state_from(start))
    chat_code = parse_qs(urlsplit(resp.headers['location']).query)['code'][0]

    exchanged = client.post('/v1/auth/session/exchange', json={'code': chat_code})

    assert exchanged.status_code == 200
    assert exchanged.json()['session_token']


def test_a_second_login_resyncs_team_and_admin_but_keeps_one_account(configured, monkeypatch) -> None:
    _mock_ingest(monkeypatch)
    start = _start_login()
    _callback('code-a', _state_from(start))

    # The admin moved them to another team and revoked admin over in Ingest.
    demoted = {**IDENTITY, 'team': 'buchhaltung', 'is_admin': False, 'username': 'renamed-there'}
    _mock_ingest(monkeypatch, identity=demoted)
    start = _start_login()
    _callback('code-b', _state_from(start))

    db = _db()
    try:
        user = db.query(User).one()
        assert user.team == 'buchhaltung'
        assert user.is_admin is False
        # The display name here does NOT follow a rename: it is unique in
        # this database and may have been suffixed on creation.
        assert user.username == 'matze'
    finally:
        db.close()


def test_identity_refresh_syncs_locale(configured, monkeypatch) -> None:
    _mock_ingest(monkeypatch, identity={**IDENTITY, 'locale': 'de'})
    # Same-origin login: only that one leaves a gateway session cookie for
    # the protected request below to ride on.
    start = _start_login(return_to=None)
    _callback('locale-code-a', _state_from(start))

    with _db() as db:
        assert db.query(User).one().locale == 'de'

    # The user changed their preference over in Ingest; the next identity
    # refresh (any authenticated request, not just another login) syncs it.
    _mock_ingest(monkeypatch, identity={**IDENTITY, 'locale': 'en'})
    protected_url = '/v1/conversations/00000000-0000-0000-0000-000000000001'
    assert client.get(protected_url).status_code == 404

    with _db() as db:
        assert db.query(User).one().locale == 'en'


def test_existing_session_refreshes_memberships_and_fails_closed(configured, monkeypatch):
    _mock_ingest(monkeypatch, identity={**IDENTITY, 'teams': ['rechtsabteilung', 'buchhaltung']})
    start = _start_login(return_to=None)
    assert _callback('live-identity-code', _state_from(start)).status_code == 302
    _mock_ingest(monkeypatch, identity={**IDENTITY, 'teams': [], 'team': None, 'is_admin': False})
    protected_url = '/v1/conversations/00000000-0000-0000-0000-000000000001'
    assert client.get(protected_url).status_code == 404
    with _db() as db:
        user = db.query(User).one()
        assert user.effective_teams == []
        assert user.is_admin is False
    _mock_ingest(monkeypatch, status_code=503)
    assert client.get(protected_url).status_code == 503
    _mock_ingest(monkeypatch, status_code=404)
    assert client.get(protected_url).status_code == 401


def test_a_direct_oidc_account_is_inactive_next_to_the_ingest_handoff(configured) -> None:
    """ADR 0006: one login mode or the other. An account a previous direct-
    OIDC setup provisioned keeps IdP team names that are never refreshed and
    would match Ingest team grants by name -- its token must stop working."""
    with _db() as db:
        _idp_user, idp_token = make_user_with_token(
            db, username='idp-user', team='rechtsabteilung', oidc_subject='idp-sub-1'
        )
        _cli_user, cli_token = make_user_with_token(db, username='cli-user', team='rechtsabteilung')

    assert client.get('/v1/me', headers=auth_headers(idp_token)).status_code == 401
    assert client.get('/v1/me', headers=auth_headers(cli_token)).status_code == 200


# --- step 2: everything that must not work ------------------------------------

def test_callback_without_the_state_cookie_is_rejected(configured, monkeypatch) -> None:
    _mock_ingest(monkeypatch)

    resp = _callback('some-code', 'some-state')

    assert resp.status_code == 400
    assert _db().query(SessionModel).count() == 0


def test_callback_with_a_foreign_state_is_rejected(configured, monkeypatch) -> None:
    # Login CSRF: without this check, anyone able to make a victim's browser
    # fetch this callback with a code of their own would sign that browser
    # into THEIR account, and everything typed into the chat afterwards
    # would land in the attacker's history.
    _mock_ingest(monkeypatch)
    _start_login()

    resp = _callback('some-code', 'not-the-state-we-issued')

    assert resp.status_code == 400
    db = _db()
    try:
        assert db.query(User).count() == 0
        assert db.query(SessionModel).count() == 0
    finally:
        db.close()


def test_a_code_ingest_rejects_produces_a_generic_401(configured, monkeypatch) -> None:
    _mock_ingest(monkeypatch, status_code=401)
    start = _start_login()

    resp = _callback('stale-code', _state_from(start))

    assert resp.status_code == 401
    assert resp.json()['detail'] == 'Login failed'
    db = _db()
    try:
        assert db.query(User).count() == 0
        assert db.query(SessionModel).count() == 0
    finally:
        db.close()


def test_an_unreachable_ingest_produces_the_same_401(configured, monkeypatch) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('connection refused', request=request)

    monkeypatch.setattr(
        ingest_identity, '_client', lambda: httpx.Client(transport=httpx.MockTransport(refuse))
    )
    start = _start_login()

    assert _callback('any-code', _state_from(start)).status_code == 401


def test_callback_fails_closed_without_a_shared_secret(configured, monkeypatch) -> None:
    _mock_ingest(monkeypatch)
    start = _start_login()
    monkeypatch.setattr(settings, 'ingest_handoff_secret', '')

    resp = _callback('a-code', _state_from(start))

    assert resp.status_code == 503


def test_a_return_to_outside_the_allowlist_falls_back_instead_of_leaking_a_code(
    configured, monkeypatch
) -> None:
    _mock_ingest(monkeypatch)
    start = _start_login(return_to='http://evil.test/steal')

    resp = _callback('a-code', _state_from(start))

    assert resp.status_code == 302
    assert resp.headers['location'] == '/'
    # The login itself succeeded (a session cookie for this gateway), but no
    # one-time code was ever minted for anybody to carry away.
    assert session_cookie_name() in resp.cookies
    assert _db().query(SessionExchangeCode).count() == 0


def test_a_disabled_local_account_cannot_sign_in(configured, monkeypatch) -> None:
    _mock_ingest(monkeypatch)
    start = _start_login()
    _callback('code-1', _state_from(start))
    db = _db()
    try:
        db.query(User).update({'disabled': True})
        db.commit()
    finally:
        db.close()

    start = _start_login()
    resp = _callback('code-2', _state_from(start))

    assert resp.status_code == 401


def test_the_state_cookie_is_cleared_on_every_exit(configured, monkeypatch) -> None:
    _mock_ingest(monkeypatch, status_code=401)
    start = _start_login()

    resp = _callback('stale', _state_from(start))

    # A stale state cookie would make the NEXT attempt fail on a mismatch
    # that has nothing to do with that attempt.
    assert 'weave_api_ingest_state' in resp.headers.get('set-cookie', '')
    assert 'Max-Age=0' in resp.headers['set-cookie'] or 'expires=' in resp.headers['set-cookie'].lower()


def test_native_app_login_via_ingest_binds_the_code_to_pkce(configured, monkeypatch) -> None:
    from authlib.oauth2.rfc7636 import create_s256_code_challenge

    monkeypatch.setattr(settings, 'native_login_enabled', True)
    _mock_ingest(monkeypatch)
    verifier = 'd' * 64
    start = client.get(
        '/v1/auth/ingest/login',
        params={'return_to': 'http://127.0.0.1:49152/callback', 'code_challenge': create_s256_code_challenge(verifier)},
        follow_redirects=False,
    )

    resp = _callback('a-code', _state_from(start))

    location = resp.headers['location']
    assert location.startswith('http://127.0.0.1:49152/callback?code=')
    code = parse_qs(urlsplit(location).query)['code'][0]
    assert client.post('/v1/auth/session/exchange', json={'code': code}).status_code == 400
    ok = client.post('/v1/auth/session/exchange', json={'code': code, 'code_verifier': verifier})
    assert ok.status_code == 200


def test_browser_login_budget_is_per_trusted_client(configured, monkeypatch):
    monkeypatch.setattr(settings, 'trusted_proxy_ips', [ipaddress.ip_interface('10.2.0.0/24')])
    monkeypatch.setattr(settings, 'trusted_proxy_hops', 2)
    monkeypatch.setattr(ratelimit, 'rate_limiter', ratelimit.DatabaseRateLimiter(limit=2, clock=lambda: 120))
    browser = TestClient(app, client=('10.2.0.4', 1234), base_url='https://gateway.test')
    headers = {'x-forwarded-for': '192.0.2.1, 10.2.0.3'}
    start = browser.get('/v1/auth/ingest/login', headers=headers, follow_redirects=False)
    assert start.status_code == 302
    assert 'Secure' in start.headers['set-cookie']
    assert browser.get('/v1/auth/ingest/callback', headers=headers).status_code == 400
    throttled = browser.get('/v1/auth/ingest/callback', headers=headers,
                            params={'code': 'test', 'state': _state_from(start)})
    assert throttled.status_code == 429 and 'retry-after' in throttled.headers
    headers['x-forwarded-for'] = '192.0.2.2, 10.2.0.3'
    _mock_ingest(monkeypatch)
    start = browser.get('/v1/auth/ingest/login', headers=headers, follow_redirects=False)
    assert start.status_code == 302
    assert browser.get('/v1/auth/ingest/callback', headers=headers, follow_redirects=False,
                       params={'code': 'test', 'state': _state_from(start)}).status_code == 302


def test_direct_client_cannot_select_a_new_login_bucket(configured, monkeypatch):
    monkeypatch.setattr(ratelimit, 'rate_limiter', ratelimit.DatabaseRateLimiter(limit=1))
    browser = TestClient(app, client=('192.0.2.1', 1234))
    first = browser.get('/v1/auth/ingest/login', headers={'x-forwarded-proto': 'https'}, follow_redirects=False)
    assert first.status_code == 302 and 'Secure' not in first.headers['set-cookie']
    assert browser.get('/v1/auth/ingest/login', headers={'x-forwarded-for': '192.0.2.2'}).status_code == 429


def test_valid_session_exchange_survives_spent_relay_budget(configured, monkeypatch):
    monkeypatch.setattr(ratelimit, 'rate_limiter', ratelimit.DatabaseRateLimiter(limit=2))
    _mock_ingest(monkeypatch)
    callback = _callback('test', _state_from(_start_login()))
    code = parse_qs(urlsplit(callback.headers['location']).query)['code'][0]
    exchange = '/v1/auth/session/exchange'
    assert [client.post(exchange, json={'code': 'unused'}).status_code for _ in range(3)] == [400, 400, 429]
    assert client.post(exchange, json={'code': code}).status_code == 200
    assert client.post(exchange, json={'code': code}).status_code == 429


def test_non_ascii_login_state_is_a_client_error(configured):
    _start_login()
    assert _callback('unused', 'ä').status_code == 400


@pytest.mark.parametrize('tls_source', ['proxy', 'public_url'])
def test_gateway_sets_secure_cookies_behind_tls(configured, monkeypatch, tls_source):
    browser = TestClient(app, client=('192.0.2.3', 1234))
    headers = {}
    if tls_source == 'proxy':
        monkeypatch.setattr(settings, 'trusted_proxy_ips', [ipaddress.ip_interface('192.0.2.3')])
        headers['x-forwarded-proto'] = 'https'
    else:
        monkeypatch.setattr(settings, 'weave_api_public_base_url', 'https://gateway.test')
    response = browser.get('/v1/auth/ingest/login', headers=headers, follow_redirects=False)
    assert response.status_code == 302 and 'Secure' in response.headers['set-cookie']


def _set_cookies(response, name: str) -> list[str]:
    return [c for c in response.headers.get_list('set-cookie') if c.startswith(f'{name}=')]


def test_https_public_base_url_prefixes_every_cookie(configured, monkeypatch):
    # Behind an https public base URL the browser itself refuses
    # these cookies unless they are Secure (and, for `__Host-`, Path=/ and
    # host-only) -- so a sibling subdomain cannot plant or shadow them.
    monkeypatch.setattr(settings, 'weave_api_public_base_url', 'https://gateway.test')
    _mock_ingest(monkeypatch)
    browser = TestClient(app, base_url='https://testserver')

    start = browser.get('/v1/auth/ingest/login', follow_redirects=False)
    [state_cookie] = _set_cookies(start, '__Secure-weave_api_ingest_state')
    assert '; secure' in state_cookie.lower() and 'path=/v1/auth/ingest' in state_cookie.lower()
    assert not _set_cookies(start, 'weave_api_ingest_state')

    resp = browser.get(
        '/v1/auth/ingest/callback', params={'code': 'c', 'state': _state_from(start)}, follow_redirects=False
    )
    assert resp.status_code == 302
    [cleared] = _set_cookies(resp, '__Secure-weave_api_ingest_state')
    assert '; secure' in cleared.lower()
    assert session_cookie_name() == '__Host-weave_api_session'
    [session_cookie] = _set_cookies(resp, '__Host-weave_api_session')
    lowered = session_cookie.lower()
    assert '; secure' in lowered and '; path=/;' in f'{lowered};' and 'domain=' not in lowered
    assert not _set_cookies(resp, 'weave_api_session')

    # The reader uses the same name: the prefixed cookie authenticates.
    assert browser.get('/v1/me').status_code == 200
    # Weave Desktop cannot know which name applies and sends both; the
    # unprefixed one alone is not a session here.
    token = resp.cookies['__Host-weave_api_session']
    native = TestClient(app, base_url='https://testserver')
    both = f'__Host-weave_api_session={token}; weave_api_session={token}'
    assert native.get('/v1/me', headers={'Cookie': both}).status_code == 200
    assert native.get('/v1/me', headers={'Cookie': f'weave_api_session={token}'}).status_code == 401
    logout = browser.post('/v1/auth/logout')
    [deleted] = _set_cookies(logout, '__Host-weave_api_session')
    assert '; secure' in deleted.lower() and '; path=/' in deleted.lower()


def test_plain_http_public_base_url_keeps_unprefixed_cookie_names(configured, monkeypatch):
    monkeypatch.setattr(settings, 'weave_api_public_base_url', 'http://gateway.test')
    _mock_ingest(monkeypatch)

    start = _start_login(return_to=None)
    assert _set_cookies(start, 'weave_api_ingest_state')
    resp = _callback('c', _state_from(start))

    assert session_cookie_name() == 'weave_api_session'
    assert _set_cookies(resp, 'weave_api_session')
    assert not any(c.startswith('__') for c in resp.headers.get_list('set-cookie'))
    assert client.get('/v1/me').status_code == 200
