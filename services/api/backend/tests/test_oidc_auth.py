"""GET /v1/auth/oidc/login, GET /v1/auth/oidc/callback, POST /v1/auth/logout
(app/api/auth.py) against a MOCKED OIDC provider -- no real network access
anywhere in this file. Mocked at the same level tests/test_streaming_api.py
mocks Weave-Runtime at: the `httpx.Client` CLASS app/services/oidc.py's own
`_client()` constructs, via `httpx.MockTransport` (see the `provider`
fixture below) -- so these tests exercise the REAL discovery/token-exchange/
JWKS-fetch code, not a stubbed-out version of it.

ID tokens are signed for real, with a freshly generated RSA keypair per
test (`joserfc.jwk.RSAKey`) -- `validate_id_token` (app/services/oidc.py)
runs its real signature/claims/nonce verification against whatever public
JWKS the mocked `/jwks` endpoint serves, so a wrong-signature or
wrong-nonce test genuinely exercises that verification failing, not just a
mocked-away rejection.

The bottom section ("cross-origin post-login handoff") additionally covers
`return_to`/POST /v1/auth/session/exchange -- the `OIDC_POST_LOGIN_ALLOWED_
URLS` allowlist check, the one-time exchange code's single-use/expiry
enforcement, and that it never appears in a log record.
"""

import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from joserfc import jwt as joserfc_jwt
from joserfc.jwk import RSAKey

from app.api import auth as auth_api
from app.core.auth import session_cookie_name
from app.core.config import settings
from app.core.security import hash_exchange_code, hash_session_token
from app.models.models import Session as SessionModel
from app.models.models import SessionExchangeCode, User
from app.services import oidc as oidc_service
from tests.conftest import client

ISSUER = 'https://issuer.example.test'
CLIENT_ID = 'weave-api-test-client'
CLIENT_SECRET = 'test-client-secret'
REDIRECT_URL = 'http://testserver/v1/auth/oidc/callback'


@pytest.fixture(autouse=True)
def _oidc_test_isolation():
    """Every test in this file gets: (1) a clean TestClient cookie jar --
    the OIDC state cookie and/or session cookie set by one test must never
    leak into the next (in THIS file or, since `client` is the one shared
    instance every test module in this suite imports, any other), and (2) a
    cleared discovery-document cache (app/services/oidc.py's
    `_discovery_cache` is a module-level, process-wide dict keyed by issuer
    URL -- every test in this file reuses the same `ISSUER` string, so a
    stale cached document from an earlier test would otherwise leak into a
    later one instead of that test's own mocked discovery response ever
    being fetched)."""
    client.cookies.clear()
    oidc_service._discovery_cache.clear()
    yield
    client.cookies.clear()
    oidc_service._discovery_cache.clear()


@pytest.fixture
def oidc_settings(monkeypatch):
    """Enables OIDC (both oidc_issuer and oidc_client_id set --
    app/api/auth.py's `oidc_enabled()`) with fixed test values. Tests that
    want OIDC left disabled simply don't request this fixture -- the
    Settings defaults (empty strings) already mean "not configured".
    """
    monkeypatch.setattr(settings, 'oidc_issuer', ISSUER)
    monkeypatch.setattr(settings, 'oidc_client_id', CLIENT_ID)
    monkeypatch.setattr(settings, 'oidc_client_secret', CLIENT_SECRET)
    monkeypatch.setattr(settings, 'oidc_redirect_url', REDIRECT_URL)
    monkeypatch.setattr(settings, 'oidc_scopes', 'openid email profile')


@pytest.fixture
def provider(monkeypatch):
    """Installs a MockTransport-backed httpx.Client for every client
    app/services/oidc.py's `_client()` builds during this test -- mirrors
    tests/test_streaming_api.py's own `runtime` fixture, just pointed at
    `app.services.oidc.httpx.Client` instead of
    `app.services.runtime_client.httpx.Client`."""

    class _Provider:
        def __init__(self) -> None:
            self.requests: list[httpx.Request] = []

        def handle(self, handler) -> None:
            def _recording_handler(request: httpx.Request) -> httpx.Response:
                self.requests.append(request)
                return handler(request)

            transport = httpx.MockTransport(_recording_handler)
            real_client_cls = httpx.Client

            def _patched_client_cls(*args, **kwargs):
                kwargs.setdefault('transport', transport)
                return real_client_cls(*args, **kwargs)

            monkeypatch.setattr(oidc_service.httpx, 'Client', _patched_client_cls)

    return _Provider()


def _discovery_document() -> dict:
    return {
        'issuer': ISSUER,
        'authorization_endpoint': f'{ISSUER}/authorize',
        'token_endpoint': f'{ISSUER}/token',
        'jwks_uri': f'{ISSUER}/jwks',
    }


def _sign_id_token(
    signing_key: RSAKey,
    *,
    kid: str,
    issuer: str = ISSUER,
    audience: str = CLIENT_ID,
    subject: str = 'sub-1',
    nonce: str | None,
    exp: int | None = None,
    extra_claims: dict | None = None,
) -> str:
    claims = {
        'iss': issuer,
        'aud': audience,
        'sub': subject,
        'exp': exp if exp is not None else int(time.time()) + 300,
        'nonce': nonce,
    }
    if extra_claims:
        claims.update(extra_claims)
    header = {'alg': 'RS256', 'kid': kid}
    return joserfc_jwt.encode(header, claims, signing_key)


def _make_handler(
    *,
    publish_key: RSAKey,
    id_token_factory,
    token_status: int = 200,
    jwks_status: int = 200,
):
    """Builds a MockTransport handler routing by path -- discovery, JWKS
    (serving `publish_key`'s PUBLIC half only), and the token endpoint
    (returning whatever `id_token_factory()` produces, called fresh on
    every POST so it can embed the nonce this specific test's callback
    request actually carries)."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == '/.well-known/openid-configuration':
            return httpx.Response(200, json=_discovery_document())
        if path == '/jwks':
            return httpx.Response(jwks_status, json={'keys': [publish_key.as_dict(private=False)]})
        if path == '/token':
            return httpx.Response(token_status, json={'id_token': id_token_factory(), 'access_token': 'fake-at'})
        return httpx.Response(404)

    return handler


def _login_and_extract_state_and_nonce() -> tuple[str, str]:
    response = client.get('/v1/auth/oidc/login', follow_redirects=False)
    assert response.status_code == 302
    query = parse_qs(urlsplit(response.headers['location']).query)
    return query['state'][0], query['nonce'][0]


def _callback(*, code: str = 'test-code', state: str) -> httpx.Response:
    return client.get('/v1/auth/oidc/callback', params={'code': code, 'state': state}, follow_redirects=False)


# --- OIDC disabled -------------------------------------------------------------


def test_oidc_endpoints_404_when_not_configured():
    """No oidc_settings fixture here -- settings.oidc_issuer/client_id are
    both empty (the Settings default), so every endpoint this router adds
    must behave as if it were never registered at all."""
    assert client.get('/v1/auth/oidc/login', follow_redirects=False).status_code == 404
    assert client.get('/v1/auth/oidc/callback', params={'code': 'x', 'state': 'y'}).status_code == 404
    assert client.post('/v1/auth/logout').status_code == 404
    assert client.post('/v1/auth/session/exchange', json={'code': 'irrelevant'}).status_code == 404


def test_oidc_endpoints_404_when_ingest_handoff_is_configured(oidc_settings, monkeypatch):
    # ADR 0006: one or the other. IdP group names must not stand in for
    # Weave-Ingest teams (and their space grants) next to the handoff.
    monkeypatch.setattr(settings, 'ingest_login_url', 'http://ingest.test/login')
    monkeypatch.setattr(settings, 'ingest_api_url', 'http://ingest.internal')
    assert client.get('/v1/auth/oidc/login', follow_redirects=False).status_code == 404
    assert client.get('/v1/auth/oidc/callback', params={'code': 'x', 'state': 'y'}).status_code == 404


# --- happy path ------------------------------------------------------------


def test_oidc_login_provisions_a_new_user_and_creates_a_session(db_session, provider, oidc_settings):
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    nonce_holder: dict[str, str] = {}
    provider.handle(
        _make_handler(
            publish_key=key,
            id_token_factory=lambda: _sign_id_token(
                key,
                kid='key-1',
                subject='sub-alice',
                nonce=nonce_holder.get('nonce'),
                extra_claims={'preferred_username': 'alice.oidc'},
            ),
        )
    )

    state, nonce = _login_and_extract_state_and_nonce()
    nonce_holder['nonce'] = nonce

    response = _callback(state=state)
    assert response.status_code == 302
    assert response.headers['location'] == '/'
    assert session_cookie_name() in response.cookies

    user = db_session.query(User).filter(User.oidc_subject == 'sub-alice').one()
    assert user.username == 'alice.oidc'
    assert user.disabled is False

    session_row = db_session.query(SessionModel).filter(SessionModel.user_id == user.id).one()
    assert session_row.token_hash  # only the hash is ever stored, never the raw cookie value

    # The state cookie is cleared -- proving state/nonce are single-use
    # (see module docstring): replaying the exact same callback request
    # again now finds no state cookie at all.
    replay = _callback(state=state)
    assert replay.status_code == 400


def test_oidc_login_never_derives_a_team_from_idp_group_names(db_session, provider, oidc_settings):
    """IdP group names are not Weave team grants -- a direct
    OIDC login grants no team, and clears one a former login had stored."""
    db_session.add(User(username='bob.oidc', oidc_subject='sub-bob', team='Legal', teams=['Legal']))
    db_session.commit()
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    nonce_holder: dict[str, str] = {}
    provider.handle(
        _make_handler(
            publish_key=key,
            id_token_factory=lambda: _sign_id_token(
                key,
                kid='key-1',
                subject='sub-bob',
                nonce=nonce_holder.get('nonce'),
                extra_claims={'preferred_username': 'bob.oidc', 'groups': ['Legal', 'Support']},
            ),
        )
    )

    state, nonce = _login_and_extract_state_and_nonce()
    nonce_holder['nonce'] = nonce
    response = _callback(state=state)
    assert response.status_code == 302

    db_session.expire_all()
    user = db_session.query(User).filter(User.oidc_subject == 'sub-bob').one()
    assert user.team is None
    assert not user.teams
    assert user.oidc_validated_at is not None


def test_session_cookie_authenticates_ordinary_endpoints(db_session, provider, oidc_settings):
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    nonce_holder: dict[str, str] = {}
    provider.handle(
        _make_handler(
            publish_key=key,
            id_token_factory=lambda: _sign_id_token(
                key, kid='key-1', subject='sub-carol', nonce=nonce_holder.get('nonce')
            ),
        )
    )
    state, nonce = _login_and_extract_state_and_nonce()
    nonce_holder['nonce'] = nonce
    assert _callback(state=state).status_code == 302

    # The session cookie set by the callback above is now in the shared
    # TestClient's cookie jar -- a plain GET with no Authorization header at
    # all must authenticate via it. 404 (not 401!) proves auth succeeded --
    # same discipline as tests/test_auth.py's own bearer-token version of
    # this assertion.
    response = client.get(f'/v1/conversations/{uuid.uuid4()}')
    assert response.status_code == 404


def test_logout_deletes_the_session_and_clears_the_cookie(db_session, provider, oidc_settings):
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    nonce_holder: dict[str, str] = {}
    provider.handle(
        _make_handler(
            publish_key=key,
            id_token_factory=lambda: _sign_id_token(
                key, kid='key-1', subject='sub-dave', nonce=nonce_holder.get('nonce')
            ),
        )
    )
    state, nonce = _login_and_extract_state_and_nonce()
    nonce_holder['nonce'] = nonce
    assert _callback(state=state).status_code == 302

    user = db_session.query(User).filter(User.oidc_subject == 'sub-dave').one()
    assert db_session.query(SessionModel).filter(SessionModel.user_id == user.id).count() == 1

    logout_response = client.post('/v1/auth/logout')
    assert logout_response.status_code == 200
    assert db_session.query(SessionModel).filter(SessionModel.user_id == user.id).count() == 0

    # The cookie itself is now worthless: the next request looks
    # unauthenticated, exactly like it never had one.
    response = client.get(f'/v1/conversations/{uuid.uuid4()}')
    assert response.status_code == 401


# --- rejections --------------------------------------------------------------


def test_callback_rejects_a_wrong_state(provider, oidc_settings):
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    provider.handle(
        _make_handler(publish_key=key, id_token_factory=lambda: _sign_id_token(key, kid='key-1', nonce='irrelevant'))
    )
    _login_and_extract_state_and_nonce()  # sets the real state cookie, discarded below

    response = _callback(state='not-the-real-state')
    assert response.status_code == 400


def test_login_hides_discovery_error_detail(provider, oidc_settings, caplog):
    """An unreachable provider is a generic 502 for this unauthenticated
    endpoint -- httpx's own text (internal address, errno) only goes to
    the log."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('[Errno 111] Connection refused', request=request)

    provider.handle(handler)
    with caplog.at_level('WARNING', logger='app.api.auth'):
        response = client.get('/v1/auth/oidc/login', follow_redirects=False)
    assert response.status_code == 502
    assert response.json()['detail'] == 'OIDC provider unreachable'
    assert 'Connection refused' in caplog.text


def test_callback_rejects_a_wrong_nonce(provider, oidc_settings, caplog):
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    provider.handle(
        _make_handler(
            publish_key=key,
            # Always signs a fixed, wrong nonce -- never the one the login
            # step actually generated -- so validate_id_token's nonce check
            # is exactly what fails here.
            id_token_factory=lambda: _sign_id_token(key, kid='key-1', subject='sub-eve', nonce='not-the-real-nonce'),
        )
    )
    state, _real_nonce = _login_and_extract_state_and_nonce()

    with caplog.at_level('WARNING', logger='app.api.auth'):
        response = _callback(state=state)
    assert response.status_code == 502
    # The reason is logged; the response stays generic.
    assert response.json()['detail'] == 'OIDC login failed'
    assert 'nonce' in caplog.text.lower()


def test_callback_rejects_an_expired_id_token(provider, oidc_settings):
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    nonce_holder: dict[str, str] = {}
    provider.handle(
        _make_handler(
            publish_key=key,
            id_token_factory=lambda: _sign_id_token(
                key,
                kid='key-1',
                subject='sub-frank',
                nonce=nonce_holder.get('nonce'),
                exp=int(time.time()) - 100,
            ),
        )
    )
    state, nonce = _login_and_extract_state_and_nonce()
    nonce_holder['nonce'] = nonce

    response = _callback(state=state)
    assert response.status_code == 502


def test_callback_rejects_a_wrongly_signed_id_token(provider, oidc_settings):
    """The published JWKS carries one key; the ID token is signed with a
    DIFFERENT one -- signature verification must fail regardless of every
    other claim being otherwise perfectly valid."""
    published_key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    forged_key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    nonce_holder: dict[str, str] = {}
    provider.handle(
        _make_handler(
            publish_key=published_key,
            id_token_factory=lambda: _sign_id_token(
                forged_key, kid='key-1', subject='sub-mallory', nonce=nonce_holder.get('nonce')
            ),
        )
    )
    state, nonce = _login_and_extract_state_and_nonce()
    nonce_holder['nonce'] = nonce

    response = _callback(state=state)
    assert response.status_code == 502


def test_callback_rejects_a_discovery_document_naming_another_issuer(db_session, provider, oidc_settings):
    """The configured OIDC_ISSUER is the trust anchor -- a
    discovery document naming another issuer is refused even when the ID
    token's `iss` matches that document."""
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    nonce_holder: dict[str, str] = {}
    inner = _make_handler(
        publish_key=key,
        id_token_factory=lambda: _sign_id_token(
            key, kid='key-1', issuer='https://evil.example.test', subject='sub-issuer', nonce=nonce_holder.get('nonce')
        ),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/.well-known/openid-configuration':
            return httpx.Response(200, json={**_discovery_document(), 'issuer': 'https://evil.example.test'})
        return inner(request)

    provider.handle(handler)
    state, nonce = _login_and_extract_state_and_nonce()
    nonce_holder['nonce'] = nonce

    assert _callback(state=state).status_code == 502
    assert db_session.query(User).filter(User.oidc_subject == 'sub-issuer').count() == 0


def test_callback_rejects_an_id_token_issued_to_another_client(db_session, provider, oidc_settings):
    """`azp` naming another client (or several audiences without
    `azp`) is refused."""
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    nonce_holder: dict[str, str] = {}
    provider.handle(
        _make_handler(
            publish_key=key,
            id_token_factory=lambda: _sign_id_token(
                key,
                kid='key-1',
                subject='sub-azp',
                nonce=nonce_holder.get('nonce'),
                extra_claims={'azp': 'some-other-client'},
            ),
        )
    )
    state, nonce = _login_and_extract_state_and_nonce()
    nonce_holder['nonce'] = nonce

    assert _callback(state=state).status_code == 502
    assert db_session.query(User).filter(User.oidc_subject == 'sub-azp').count() == 0


def test_a_session_ends_twelve_hours_after_login(db_session, provider, oidc_settings):
    """A fixed session lifetime of 12 hours, also for a session
    row whose `expires_at` still lies in the future."""
    from datetime import datetime, timedelta, timezone

    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    nonce_holder: dict[str, str] = {}
    provider.handle(
        _make_handler(
            publish_key=key,
            id_token_factory=lambda: _sign_id_token(key, kid='key-1', subject='sub-old', nonce=nonce_holder.get('nonce')),
        )
    )
    state, nonce = _login_and_extract_state_and_nonce()
    nonce_holder['nonce'] = nonce
    assert _callback(state=state).status_code == 302
    assert client.get(f'/v1/conversations/{uuid.uuid4()}').status_code == 404

    user = db_session.query(User).filter(User.oidc_subject == 'sub-old').one()
    session_row = db_session.query(SessionModel).filter(SessionModel.user_id == user.id).one()
    now = datetime.now(timezone.utc)
    assert session_row.expires_at.replace(tzinfo=timezone.utc) <= now + timedelta(hours=12, minutes=1)
    session_row.created_at = now - timedelta(hours=12, minutes=1)
    session_row.expires_at = now + timedelta(days=6)
    db_session.commit()

    assert client.get(f'/v1/conversations/{uuid.uuid4()}').status_code == 401
    assert db_session.query(SessionModel).filter(SessionModel.user_id == user.id).count() == 0


def test_a_direct_oidc_token_lapses_without_a_recent_idp_login(db_session):
    """A direct-OIDC account's API token counts only within 12 hours
    of its last login at the provider -- a person removed there loses access
    by then, token or not."""
    from datetime import datetime, timedelta, timezone

    from tests.conftest import auth_headers, make_user_with_token

    user, token = make_user_with_token(db_session, username='direct-oidc', oidc_subject='sub-direct')
    user.oidc_validated_at = datetime.now(timezone.utc) - timedelta(hours=1)
    db_session.commit()
    assert client.get('/v1/conversations', headers=auth_headers(token)).status_code == 200

    user.oidc_validated_at = datetime.now(timezone.utc) - timedelta(hours=12, minutes=1)
    db_session.commit()
    assert client.get('/v1/conversations', headers=auth_headers(token)).status_code == 401

    user.oidc_validated_at = None
    db_session.commit()
    assert client.get('/v1/conversations', headers=auth_headers(token)).status_code == 401


def test_callback_rejects_login_for_a_disabled_user(db_session, provider, oidc_settings):
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    existing = User(username='gina.disabled', oidc_subject='sub-gina', disabled=True)
    db_session.add(existing)
    db_session.commit()

    nonce_holder: dict[str, str] = {}
    provider.handle(
        _make_handler(
            publish_key=key,
            id_token_factory=lambda: _sign_id_token(
                key, kid='key-1', subject='sub-gina', nonce=nonce_holder.get('nonce')
            ),
        )
    )
    state, nonce = _login_and_extract_state_and_nonce()
    nonce_holder['nonce'] = nonce

    response = _callback(state=state)
    assert response.status_code == 401
    assert db_session.query(SessionModel).filter(SessionModel.user_id == existing.id).count() == 0


def test_callback_rejects_a_sub_in_the_weave_ingest_namespace(db_session, provider, oidc_settings):
    # Such a sub would resolve to (or provision) an Ingest-backed account and
    # inherit that person's identity, teams and person grants.
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    victim = User(username='ingest.victim', oidc_subject='weave-ingest:42', disabled=False)
    db_session.add(victim)
    db_session.commit()

    nonce_holder: dict[str, str] = {}
    provider.handle(
        _make_handler(
            publish_key=key,
            id_token_factory=lambda: _sign_id_token(
                key, kid='key-1', subject='weave-ingest:42', nonce=nonce_holder.get('nonce')
            ),
        )
    )
    state, nonce = _login_and_extract_state_and_nonce()
    nonce_holder['nonce'] = nonce

    response = _callback(state=state)
    assert response.status_code == 502
    assert session_cookie_name() not in response.cookies
    assert db_session.query(SessionModel).filter(SessionModel.user_id == victim.id).count() == 0


# --- FIX 2: the signed state cookie is cleared on EVERY exit from the
# callback, not just the success path -----------------------------------------
#
# This module's own docstring promises the cookie is deleted "on every path
# out of the callback that got far enough to read it, success or failure".
# Each test below replays the exact same request a second time after the
# first one fails, and requires the SPECIFIC "no state cookie at all" 400
# (`_MISSING_STATE_COOKIE_DETAIL`) -- not just any 400 -- since that's the
# one response shape that's only reachable when the cookie is truly gone: if
# the failing branch had left it behind, the replay would instead re-read
# the very same cookie and fail some other way (a second "state mismatch",
# say), proving the leak.

_MISSING_STATE_COOKIE_DETAIL = 'Missing OIDC state (IdP-initiated login is not supported)'


def test_callback_clears_the_state_cookie_after_a_state_mismatch(provider, oidc_settings):
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    provider.handle(
        _make_handler(publish_key=key, id_token_factory=lambda: _sign_id_token(key, kid='key-1', nonce='irrelevant'))
    )
    _login_and_extract_state_and_nonce()  # sets the real state cookie, discarded below

    first = _callback(state='not-the-real-state')
    assert first.status_code == 400
    assert first.json()['detail'] == 'OIDC state mismatch'

    replay = _callback(state='not-the-real-state')
    assert replay.status_code == 400
    assert replay.json()['detail'] == _MISSING_STATE_COOKIE_DETAIL


def test_callback_clears_the_state_cookie_after_a_provider_error(provider, oidc_settings):
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    provider.handle(
        _make_handler(publish_key=key, id_token_factory=lambda: _sign_id_token(key, kid='key-1', nonce='irrelevant'))
    )
    state, _nonce = _login_and_extract_state_and_nonce()

    first = client.get(
        '/v1/auth/oidc/callback', params={'state': state, 'error': 'access_denied'}, follow_redirects=False
    )
    assert first.status_code == 400
    assert 'access_denied' in first.json()['detail']

    replay = client.get(
        '/v1/auth/oidc/callback', params={'state': state, 'error': 'access_denied'}, follow_redirects=False
    )
    assert replay.status_code == 400
    assert replay.json()['detail'] == _MISSING_STATE_COOKIE_DETAIL


def test_callback_clears_the_state_cookie_after_a_missing_code(provider, oidc_settings):
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    provider.handle(
        _make_handler(publish_key=key, id_token_factory=lambda: _sign_id_token(key, kid='key-1', nonce='irrelevant'))
    )
    state, _nonce = _login_and_extract_state_and_nonce()

    first = client.get('/v1/auth/oidc/callback', params={'state': state}, follow_redirects=False)
    assert first.status_code == 400
    assert first.json()['detail'] == 'Missing authorization code'

    replay = client.get('/v1/auth/oidc/callback', params={'state': state}, follow_redirects=False)
    assert replay.status_code == 400
    assert replay.json()['detail'] == _MISSING_STATE_COOKIE_DETAIL


def test_callback_clears_the_state_cookie_after_an_invalid_id_token(provider, oidc_settings):
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    provider.handle(
        _make_handler(
            # Always signs a fixed, wrong nonce, so validate_id_token's
            # nonce check is exactly what fails -- same shape as
            # test_callback_rejects_a_wrong_nonce above, just also proving
            # the cookie doesn't survive that failure.
            publish_key=key,
            id_token_factory=lambda: _sign_id_token(
                key, kid='key-1', subject='sub-eve-fix2', nonce='not-the-real-nonce'
            ),
        )
    )
    state, _real_nonce = _login_and_extract_state_and_nonce()

    first = _callback(state=state)
    assert first.status_code == 502

    replay = _callback(state=state)
    assert replay.status_code == 400
    assert replay.json()['detail'] == _MISSING_STATE_COOKIE_DETAIL


def test_callback_clears_the_state_cookie_after_login_for_a_disabled_user(db_session, provider, oidc_settings):
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    existing = User(username='gina-fix2-disabled', oidc_subject='sub-gina-fix2', disabled=True)
    db_session.add(existing)
    db_session.commit()

    nonce_holder: dict[str, str] = {}
    provider.handle(
        _make_handler(
            publish_key=key,
            id_token_factory=lambda: _sign_id_token(
                key, kid='key-1', subject='sub-gina-fix2', nonce=nonce_holder.get('nonce')
            ),
        )
    )
    state, nonce = _login_and_extract_state_and_nonce()
    nonce_holder['nonce'] = nonce

    first = _callback(state=state)
    assert first.status_code == 401

    replay = _callback(state=state)
    assert replay.status_code == 400
    assert replay.json()['detail'] == _MISSING_STATE_COOKIE_DETAIL


def test_expired_session_cookie_returns_401(db_session, expired_timestamp):
    user = User(username='henry-expired-session')
    db_session.add(user)
    db_session.flush()
    session_row = SessionModel(
        user_id=user.id,
        token_hash=hash_session_token('a-raw-session-token'),
        expires_at=expired_timestamp,
    )
    db_session.add(session_row)
    db_session.commit()

    response = client.get(
        f'/v1/conversations/{uuid.uuid4()}', headers={'Cookie': f'{session_cookie_name()}=a-raw-session-token'}
    )
    assert response.status_code == 401
    assert db_session.query(SessionModel).filter(SessionModel.user_id == user.id).count() == 0


def test_redirect_target_cannot_be_pointed_at_a_foreign_domain(provider, oidc_settings):
    """No `next`/redirect-target parameter this router reads exists at all
    (see app/api/auth.py's `_POST_LOGIN_REDIRECT` docstring) -- even an
    attempt to smuggle one in via the authorize redirect's own query string
    changes nothing about where the callback sends the browser afterwards."""
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    nonce_holder: dict[str, str] = {}
    provider.handle(
        _make_handler(
            publish_key=key,
            id_token_factory=lambda: _sign_id_token(
                key, kid='key-1', subject='sub-ivan', nonce=nonce_holder.get('nonce')
            ),
        )
    )

    response = client.get(
        '/v1/auth/oidc/login', params={'next': 'https://evil.example.com/steal'}, follow_redirects=False
    )
    query = parse_qs(urlsplit(response.headers['location']).query)
    state, nonce = query['state'][0], query['nonce'][0]
    nonce_holder['nonce'] = nonce

    callback_response = client.get(
        '/v1/auth/oidc/callback',
        params={'code': 'test-code', 'state': state, 'next': 'https://evil.example.com/steal'},
        follow_redirects=False,
    )
    assert callback_response.status_code == 302
    assert callback_response.headers['location'] == '/'


# --- cross-origin post-login handoff (return_to / session exchange) ----------
#
# GET /v1/auth/oidc/login?return_to=..., GET /v1/auth/oidc/callback's
# handling of it, and POST /v1/auth/session/exchange -- the mechanism a
# chat UI on a DIFFERENT origin than this gateway uses to get its own
# session token (app/api/auth.py's module docstring, "Cross-origin
# post-login handoff" section).

_ALLOWED_UI_ORIGIN = 'https://ui.example.test'


def _run_login_and_callback(provider, *, return_to: str | None, subject: str) -> httpx.Response:
    """A full, real login+callback (real RSA-signed ID token, mocked
    discovery/token/JWKS -- same discipline as every other test above) with
    the given `return_to`, returning the callback's own (redirect-not-
    followed) response."""
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    nonce_holder: dict[str, str] = {}
    provider.handle(
        _make_handler(
            publish_key=key,
            id_token_factory=lambda: _sign_id_token(key, kid='key-1', subject=subject, nonce=nonce_holder.get('nonce')),
        )
    )
    params = {'return_to': return_to} if return_to is not None else {}
    login_response = client.get('/v1/auth/oidc/login', params=params, follow_redirects=False)
    assert login_response.status_code == 302
    query = parse_qs(urlsplit(login_response.headers['location']).query)
    state, nonce = query['state'][0], query['nonce'][0]
    nonce_holder['nonce'] = nonce
    return _callback(state=state)


def test_allowlisted_return_to_redirects_with_a_code_and_sets_no_session_cookie(
    db_session, provider, oidc_settings, monkeypatch
):
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [_ALLOWED_UI_ORIGIN])

    response = _run_login_and_callback(
        provider, return_to=f'{_ALLOWED_UI_ORIGIN}/after-login', subject='sub-handoff-happy'
    )
    assert response.status_code == 302
    # The exchange code is the handoff's only credential: a gateway cookie
    # here would be unreadable for the UI and outlive the UI's logout (see
    # app/api/auth.py's "Cross-origin post-login handoff" docstring).
    assert session_cookie_name() not in response.cookies

    location = response.headers['location']
    assert location.startswith(f'{_ALLOWED_UI_ORIGIN}/after-login?code=')
    code = parse_qs(urlsplit(location).query)['code'][0]

    user = db_session.query(User).filter(User.oidc_subject == 'sub-handoff-happy').one()
    row = db_session.query(SessionExchangeCode).filter(SessionExchangeCode.user_id == user.id).one()
    assert row.code_hash == hash_exchange_code(code)  # the raw code itself is never persisted
    assert row.used_at is None

    exchange_response = client.post('/v1/auth/session/exchange', json={'code': code})
    assert exchange_response.status_code == 200
    body = exchange_response.json()
    assert isinstance(body['session_token'], str) and body['session_token']
    assert body['expires_at']

    # The EXCHANGED token must itself authenticate a real endpoint: 404
    # (not 401) proves it worked, same discipline as every other
    # cookie-auth test in this file.
    auth_check = client.get(
        f'/v1/conversations/{uuid.uuid4()}', headers={'Cookie': f'{session_cookie_name()}={body["session_token"]}'}
    )
    assert auth_check.status_code == 404


def test_exchange_code_can_be_redeemed_exactly_once(provider, oidc_settings, monkeypatch):
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [_ALLOWED_UI_ORIGIN])
    response = _run_login_and_callback(provider, return_to=_ALLOWED_UI_ORIGIN, subject='sub-handoff-once')
    code = parse_qs(urlsplit(response.headers['location']).query)['code'][0]

    first = client.post('/v1/auth/session/exchange', json={'code': code})
    assert first.status_code == 200

    second = client.post('/v1/auth/session/exchange', json={'code': code})
    assert second.status_code == 400


def test_expired_exchange_code_is_rejected(db_session, expired_timestamp, oidc_settings):
    user = User(username='handoff-expired')
    db_session.add(user)
    db_session.flush()
    raw_code = 'an-expired-raw-exchange-code'
    db_session.add(
        SessionExchangeCode(user_id=user.id, code_hash=hash_exchange_code(raw_code), expires_at=expired_timestamp)
    )
    db_session.commit()

    response = client.post('/v1/auth/session/exchange', json={'code': raw_code})
    assert response.status_code == 400


def _seed_stale_and_live_auth_rows(db_session, expired_timestamp, username: str) -> User:
    """One expired and one live row each of `Session` and `SessionExchangeCode`."""
    user = User(username=username)
    db_session.add(user)
    db_session.flush()
    live_until = datetime.now(timezone.utc) + timedelta(hours=1)
    db_session.add_all([
        SessionModel(user_id=user.id, token_hash=hash_session_token(f'{username}-stale'), expires_at=expired_timestamp),
        SessionModel(user_id=user.id, token_hash=hash_session_token(f'{username}-live'), expires_at=live_until),
        SessionExchangeCode(
            user_id=user.id, code_hash=hash_exchange_code(f'{username}-stale'), expires_at=expired_timestamp,
            used_at=expired_timestamp,
        ),
        SessionExchangeCode(user_id=user.id, code_hash=hash_exchange_code(f'{username}-live'), expires_at=live_until),
    ])
    db_session.commit()
    return user


def _remaining_auth_hashes(db_session, user: User) -> tuple[set[str], set[str]]:
    db_session.expire_all()
    sessions = {row.token_hash for row in db_session.query(SessionModel).filter(SessionModel.user_id == user.id)}
    codes = {row.code_hash for row in db_session.query(SessionExchangeCode).filter(SessionExchangeCode.user_id == user.id)}
    return sessions, codes


def test_session_exchange_prunes_expired_sessions_and_exchange_codes(
    db_session, expired_timestamp, oidc_settings, monkeypatch
):
    """Probabilistic pruning (app/api/auth.py's `_maybe_prune_expired_auth_rows`),
    forced to always run: expired rows go, live ones -- including the code
    this very exchange just claimed -- stay."""
    monkeypatch.setattr(auth_api, '_AUTH_PRUNE_PROBABILITY', 1.0)
    user = _seed_stale_and_live_auth_rows(db_session, expired_timestamp, 'prune-exchange')
    redeemed = 'prune-exchange-redeemed'
    db_session.add(SessionExchangeCode(
        user_id=user.id, code_hash=hash_exchange_code(redeemed), expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
    ))
    db_session.commit()

    response = client.post('/v1/auth/session/exchange', json={'code': redeemed})
    assert response.status_code == 200

    sessions, codes = _remaining_auth_hashes(db_session, user)
    assert hash_session_token('prune-exchange-stale') not in sessions
    assert hash_session_token('prune-exchange-live') in sessions
    assert hash_session_token(response.json()['session_token']) in sessions
    assert codes == {hash_exchange_code('prune-exchange-live'), hash_exchange_code(redeemed)}


def test_session_exchange_skips_pruning_when_the_draw_misses(
    db_session, expired_timestamp, oidc_settings, monkeypatch
):
    monkeypatch.setattr(auth_api, '_AUTH_PRUNE_PROBABILITY', 0.0)
    user = _seed_stale_and_live_auth_rows(db_session, expired_timestamp, 'prune-skip')

    response = client.post('/v1/auth/session/exchange', json={'code': 'prune-skip-live'})
    assert response.status_code == 200

    sessions, codes = _remaining_auth_hashes(db_session, user)
    assert hash_session_token('prune-skip-stale') in sessions
    assert hash_exchange_code('prune-skip-stale') in codes


def test_oidc_login_prunes_expired_sessions_and_exchange_codes(
    db_session, expired_timestamp, provider, oidc_settings, monkeypatch
):
    monkeypatch.setattr(auth_api, '_AUTH_PRUNE_PROBABILITY', 1.0)
    user = _seed_stale_and_live_auth_rows(db_session, expired_timestamp, 'prune-login')

    response = _run_login_and_callback(provider, return_to=None, subject='sub-prune-login')
    assert response.status_code == 302

    sessions, codes = _remaining_auth_hashes(db_session, user)
    assert sessions == {hash_session_token('prune-login-live')}
    assert codes == {hash_exchange_code('prune-login-live')}


def test_unknown_exchange_code_gives_the_identical_generic_response_as_an_expired_one(
    db_session, expired_timestamp, oidc_settings
):
    """A caller must never be able to tell "no such code" apart from "that
    code already expired" -- both collapse into the exact same status and
    body (app/api/auth.py's `exchange_session_code`)."""
    user = User(username='handoff-unknown-vs-expired')
    db_session.add(user)
    db_session.flush()
    raw_expired_code = 'a-different-expired-raw-code'
    db_session.add(
        SessionExchangeCode(
            user_id=user.id, code_hash=hash_exchange_code(raw_expired_code), expires_at=expired_timestamp
        )
    )
    db_session.commit()

    expired_response = client.post('/v1/auth/session/exchange', json={'code': raw_expired_code})
    unknown_response = client.post('/v1/auth/session/exchange', json={'code': 'this-code-was-never-issued'})

    assert expired_response.status_code == unknown_response.status_code == 400
    assert expired_response.json() == unknown_response.json()


def test_return_to_outside_the_allowlist_is_ignored_not_errored(db_session, provider, oidc_settings, monkeypatch):
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [_ALLOWED_UI_ORIGIN])

    response = _run_login_and_callback(
        provider, return_to='https://evil.example.com/steal', subject='sub-handoff-disallowed'
    )
    assert response.status_code == 302
    # Silently fell back to the fixed target -- never an error, and never a
    # redirect anywhere near the disallowed origin.
    assert response.headers['location'] == '/'
    assert db_session.query(SessionExchangeCode).count() == 0


def test_return_to_with_no_allowlist_configured_is_ignored(db_session, provider, oidc_settings):
    """The default (`OIDC_POST_LOGIN_ALLOWED_URLS` unset, i.e. `[]`) means
    the handoff is opt-in per deployment -- a `return_to` is ignored even
    when it would otherwise look plausible, exactly like every deployment
    before this setting existed."""
    response = _run_login_and_callback(
        provider, return_to=f'{_ALLOWED_UI_ORIGIN}/after-login', subject='sub-handoff-no-allowlist'
    )
    assert response.status_code == 302
    assert response.headers['location'] == '/'
    assert db_session.query(SessionExchangeCode).count() == 0


def test_return_to_bypass_appended_domain_suffix_is_ignored(db_session, provider, oidc_settings, monkeypatch):
    # 'ui.example.test' is a STRING prefix of 'ui.example.test.evil.com',
    # but a completely different, attacker-controlled host.
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [_ALLOWED_UI_ORIGIN])
    response = _run_login_and_callback(
        provider, return_to='https://ui.example.test.evil.example/steal', subject='sub-bypass-domain'
    )
    assert response.headers['location'] == '/'
    assert db_session.query(SessionExchangeCode).count() == 0


def test_return_to_bypass_different_port_is_ignored(db_session, provider, oidc_settings, monkeypatch):
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [_ALLOWED_UI_ORIGIN])
    response = _run_login_and_callback(
        provider, return_to='https://ui.example.test:9999/steal', subject='sub-bypass-port'
    )
    assert response.headers['location'] == '/'
    assert db_session.query(SessionExchangeCode).count() == 0


def test_return_to_bypass_userinfo_smuggling_a_different_host_is_ignored(
    db_session, provider, oidc_settings, monkeypatch
):
    # 'https://ui.example.test@evil.example/...' textually STARTS WITH the
    # allowed origin, but per RFC 3986 userinfo syntax its actual host is
    # 'evil.example' -- urlsplit(...).hostname already strips the userinfo
    # prefix, which is exactly what makes this rejection work.
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [_ALLOWED_UI_ORIGIN])
    response = _run_login_and_callback(
        provider, return_to='https://ui.example.test@evil.example/steal', subject='sub-bypass-userinfo'
    )
    assert response.headers['location'] == '/'
    assert db_session.query(SessionExchangeCode).count() == 0


def test_return_to_case_variation_in_an_allowed_host_still_matches(db_session, provider, oidc_settings, monkeypatch):
    """Not an attack -- a regression guard proving the FIX 1 pre-check
    below doesn't accidentally start rejecting a legitimately-cased
    version of an ALLOWED host: scheme/host are already compared via
    urlsplit's own lowercased `.hostname`, so case alone must keep
    matching exactly as it did before."""
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [_ALLOWED_UI_ORIGIN])
    response = _run_login_and_callback(
        provider, return_to='HTTPS://UI.EXAMPLE.TEST/after-login', subject='sub-case-variant-allowed'
    )
    assert response.status_code == 302
    # `_append_code_param` round-trips the candidate through urlsplit/
    # urlunsplit, which normalises the scheme (its own `.scheme` is always
    # lowercase) but leaves the netloc's original casing alone -- either
    # way, this is still the ALLOWED host, just proving the match itself
    # wasn't defeated by the caller's casing.
    assert response.headers['location'].startswith('https://UI.EXAMPLE.TEST/after-login?code=')
    assert db_session.query(SessionExchangeCode).count() == 1


# --- return_to bypass: parser differential (backslash / control characters,
# FIX 1) --------------------------------------------------------------------
#
# Python's urlsplit() follows RFC 3986; a real browser follows the WHATWG URL
# spec. For http/https, WHATWG treats a backslash '\' exactly like '/' --
# an authority/path separator -- while urlsplit treats it as an ordinary
# character with no structural meaning. That gap is a genuine open redirect:
# the server-side allowlist check (this file's other return_to tests) can
# say "yes, this matches", while the browser that actually navigates the
# 302 goes to a completely different, attacker-controlled host -- and takes
# the one-time cross-origin handoff `code` (or, for a same-origin deployment
# with no handoff at all, simply the user) there with it. Every case below
# must be ignored exactly like a plain non-allowlisted URL: no exception, no
# distinguishing error, no SessionExchangeCode minted, and the browser ends
# up at the fixed `_POST_LOGIN_REDIRECT`, never near the attacker's host.


def test_return_to_bypass_backslash_before_at_sign_is_ignored(db_session, provider, oidc_settings, monkeypatch):
    """The exact case from the security review: urlsplit reads the WHOLE
    'evil.example\\@ui.example.test' span as one netloc (no delimiter
    before the '@'), returning hostname 'ui.example.test' -- an allowlist
    MATCH -- while a real browser treats '\\' as '/', terminates the
    authority there, and navigates to 'evil.example' instead, carrying the
    one-time exchange code straight to the attacker."""
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [_ALLOWED_UI_ORIGIN])
    response = _run_login_and_callback(
        provider, return_to='https://evil.example\\@ui.example.test/steal', subject='sub-bypass-backslash-at'
    )
    assert response.headers['location'] == '/'
    assert db_session.query(SessionExchangeCode).count() == 0


def test_return_to_bypass_multiple_backslashes_is_ignored(db_session, provider, oidc_settings, monkeypatch):
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [_ALLOWED_UI_ORIGIN])
    response = _run_login_and_callback(
        provider,
        return_to='https://evil.example\\\\@ui.example.test\\\\/steal',
        subject='sub-bypass-multi-backslash',
    )
    assert response.headers['location'] == '/'
    assert db_session.query(SessionExchangeCode).count() == 0


def test_return_to_bypass_mixed_slash_and_backslash_is_ignored(db_session, provider, oidc_settings, monkeypatch):
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [_ALLOWED_UI_ORIGIN])
    response = _run_login_and_callback(
        provider,
        return_to='https:/\\evil.example\\@ui.example.test/steal',
        subject='sub-bypass-mixed-slashes',
    )
    assert response.headers['location'] == '/'
    assert db_session.query(SessionExchangeCode).count() == 0


@pytest.mark.parametrize(
    'control_char',
    [
        pytest.param('\t', id='tab'),
        pytest.param('\n', id='newline'),
        pytest.param('\r', id='carriage-return'),
    ],
)
def test_return_to_bypass_control_characters_is_ignored(
    db_session, provider, oidc_settings, monkeypatch, control_char
):
    """An otherwise-legitimate-looking, allowlisted-path candidate with a
    stray tab/newline/carriage-return spliced into it must still be
    ignored outright -- the pre-check has to hold on its own rather than
    depend on whatever a given urllib version happens to strip
    internally (see `_has_unambiguous_url_syntax`'s docstring)."""
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [_ALLOWED_UI_ORIGIN])
    response = _run_login_and_callback(
        provider,
        return_to=f'{_ALLOWED_UI_ORIGIN}/after{control_char}login',
        subject=f'sub-bypass-control-char-{hash(control_char)}',
    )
    assert response.headers['location'] == '/'
    assert db_session.query(SessionExchangeCode).count() == 0


@pytest.mark.parametrize(
    'dotted_path',
    [
        pytest.param('/app/../../admin', id='parent-segments'),
        pytest.param('/app/./../admin', id='current-then-parent-segment'),
    ],
)
def test_return_to_bypass_dot_segments_is_ignored(db_session, provider, oidc_settings, monkeypatch, dotted_path):
    # httpx/browsers normalise dot-segments before actually requesting the
    # URL, so a path-scoped allowlist entry would otherwise be satisfiable
    # by a return_to that ends up somewhere else entirely once normalised.
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [f'{_ALLOWED_UI_ORIGIN}/app'])
    response = _run_login_and_callback(
        provider, return_to=f'{_ALLOWED_UI_ORIGIN}{dotted_path}', subject=f'sub-bypass-dots-{hash(dotted_path)}'
    )
    assert response.headers['location'] == '/'
    assert db_session.query(SessionExchangeCode).count() == 0


def test_exchange_code_never_appears_in_any_log_record(provider, oidc_settings, monkeypatch, caplog):
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [_ALLOWED_UI_ORIGIN])

    with caplog.at_level('DEBUG'):
        response = _run_login_and_callback(provider, return_to=_ALLOWED_UI_ORIGIN, subject='sub-handoff-no-logs')
        code = parse_qs(urlsplit(response.headers['location']).query)['code'][0]
        client.post('/v1/auth/session/exchange', json={'code': code})

    for record in caplog.records:
        assert code not in record.getMessage()
        assert all(code != str(arg) for arg in (record.args or ()))


@pytest.mark.parametrize('candidate_path', [
    '/ui/%2e%2e/evil',
    '/ui/%2E%2E/evil',
    '/ui/%2e./evil',
    '/ui/.%2e/evil',
])
def test_return_to_rejects_percent_encoded_dot_segments(candidate_path):
    # A browser normalises these down to '/evil' before navigating, outside
    # the allowlisted '/ui' prefix -- the raw-path check used to wave them
    # through and hand the one-time exchange code to an unintended path.
    from app.api.auth import _return_to_matches_base

    assert _return_to_matches_base(
        'https://ui.example.com' + candidate_path, 'https://ui.example.com/ui'
    ) is False


def test_return_to_still_allows_ordinary_encoded_paths():
    # Percent-encoding itself must stay legal -- only dot-segments are the problem.
    from app.api.auth import _return_to_matches_base

    assert _return_to_matches_base(
        'https://ui.example.com/ui/a%20b/callback', 'https://ui.example.com/ui'
    ) is True


# --- native-app login (NATIVE_LOGIN_ENABLED, RFC 8252 loopback + PKCE) -------

_NATIVE_VERIFIER = 'v' * 43 + 'native-desktop-verifier'
_NATIVE_CHALLENGE = create_s256_code_challenge(_NATIVE_VERIFIER)
_NATIVE_RETURN_TO = 'http://127.0.0.1:53917/callback'


def _run_native_login(provider, *, subject: str, return_to: str = _NATIVE_RETURN_TO, challenge: str | None = _NATIVE_CHALLENGE):
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    nonce_holder: dict[str, str] = {}
    provider.handle(
        _make_handler(
            publish_key=key,
            id_token_factory=lambda: _sign_id_token(key, kid='key-1', subject=subject, nonce=nonce_holder.get('nonce')),
        )
    )
    params = {'return_to': return_to}
    if challenge is not None:
        params['code_challenge'] = challenge
    login_response = client.get('/v1/auth/oidc/login', params=params, follow_redirects=False)
    query = parse_qs(urlsplit(login_response.headers['location']).query)
    nonce_holder['nonce'] = query['nonce'][0]
    return _callback(state=query['state'][0])


def test_native_login_redirects_to_loopback_and_requires_the_verifier(provider, oidc_settings, monkeypatch):
    monkeypatch.setattr(settings, 'native_login_enabled', True)
    response = _run_native_login(provider, subject='sub-native-happy')

    location = response.headers['location']
    assert location.startswith(f'{_NATIVE_RETURN_TO}?code=')
    code = parse_qs(urlsplit(location).query)['code'][0]

    assert client.post('/v1/auth/session/exchange', json={'code': code}).status_code == 400
    wrong = client.post('/v1/auth/session/exchange', json={'code': code, 'code_verifier': 'w' * 43})
    assert wrong.status_code == 400
    ok = client.post('/v1/auth/session/exchange', json={'code': code, 'code_verifier': _NATIVE_VERIFIER})
    assert ok.status_code == 200
    assert ok.json()['session_token']


def test_native_login_accepts_ipv6_loopback(provider, oidc_settings, monkeypatch):
    monkeypatch.setattr(settings, 'native_login_enabled', True)
    response = _run_native_login(provider, subject='sub-native-v6', return_to='http://[::1]:61000/callback')
    assert response.headers['location'].startswith('http://[::1]:61000/callback?code=')


def test_native_login_is_ignored_when_disabled(provider, oidc_settings):
    response = _run_native_login(provider, subject='sub-native-off')
    assert response.headers['location'] == '/'


def test_native_login_without_challenge_is_ignored(provider, oidc_settings, monkeypatch):
    monkeypatch.setattr(settings, 'native_login_enabled', True)
    response = _run_native_login(provider, subject='sub-native-nochallenge', challenge=None)
    assert response.headers['location'] == '/'


@pytest.mark.parametrize(
    'candidate',
    [
        'http://localhost:53917/callback',
        'https://127.0.0.1:53917/callback',
        'http://127.0.0.1/callback',
        'http://127.0.0.1:53917/other',
        'http://127.0.0.1:53917/callback?x=1',
        'http://127.0.0.1:53917/callback#f',
        'http://evil.example@127.0.0.1:53917/callback',
        'http://127.0.0.1:53917\\@evil.example/callback',
        'http://127.0.0.2:53917/callback',
    ],
)
def test_native_login_rejects_non_loopback_shapes(provider, oidc_settings, monkeypatch, candidate):
    monkeypatch.setattr(settings, 'native_login_enabled', True)
    response = _run_native_login(provider, subject=f'sub-native-bad-{abs(hash(candidate))}', return_to=candidate)
    assert response.headers['location'] == '/'


def test_native_login_rejects_a_malformed_challenge(provider, oidc_settings, monkeypatch):
    monkeypatch.setattr(settings, 'native_login_enabled', True)
    response = _run_native_login(provider, subject='sub-native-badchallenge', challenge='too-short')
    assert response.headers['location'] == '/'


def test_allowlisted_return_to_with_challenge_binds_the_code(provider, oidc_settings, monkeypatch):
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [_ALLOWED_UI_ORIGIN])
    response = _run_native_login(provider, subject='sub-allowlisted-pkce', return_to=_ALLOWED_UI_ORIGIN)
    code = parse_qs(urlsplit(response.headers['location']).query)['code'][0]
    assert client.post('/v1/auth/session/exchange', json={'code': code}).status_code == 400
    ok = client.post('/v1/auth/session/exchange', json={'code': code, 'code_verifier': _NATIVE_VERIFIER})
    assert ok.status_code == 200


def test_unbound_code_does_not_redeem_with_a_verifier(provider, oidc_settings, monkeypatch):
    # Login-CSRF against the chat's PKCE-bound SSO handoff: an attacker logs
    # in themselves with an allowlisted return_to and NO challenge, then lands
    # the victim on the chat callback with that code. The callback forwards the
    # victim's own verifier cookie -- that must not redeem an unbound code.
    monkeypatch.setattr(settings, 'oidc_post_login_allowed_urls', [_ALLOWED_UI_ORIGIN])
    response = _run_native_login(provider, subject='sub-attacker', return_to=_ALLOWED_UI_ORIGIN, challenge=None)
    code = parse_qs(urlsplit(response.headers['location']).query)['code'][0]
    bad = client.post('/v1/auth/session/exchange', json={'code': code, 'code_verifier': 'x' * 43})
    assert bad.status_code == 400
    # A plain code-only redeem of an unbound code keeps working.
    ok = client.post('/v1/auth/session/exchange', json={'code': code})
    assert ok.status_code == 200


@pytest.mark.parametrize('verifier', ['é' * 43, 'a' * 42 + ' ', 'a' * 42 + '/', 'a' * 129])
def test_exchange_rejects_a_verifier_outside_rfc7636_charset(oidc_settings, verifier):
    # Non-ASCII used to reach the ASCII-only S256 hash and 500; every
    # malformed verifier is a plain 422 before any lookup now.
    response = client.post('/v1/auth/session/exchange', json={'code': 'any-code', 'code_verifier': verifier})
    assert response.status_code == 422


def test_oidc_entrypoints_share_the_browser_budget(oidc_settings, monkeypatch):
    from app.core import ratelimit

    monkeypatch.setattr(ratelimit, 'rate_limiter', ratelimit.DatabaseRateLimiter(limit=1))
    assert client.get('/v1/auth/oidc/callback', follow_redirects=False).status_code == 400
    for route in ('/v1/auth/oidc/login', '/v1/auth/oidc/callback'):
        assert client.get(route, follow_redirects=False).status_code == 429


@pytest.mark.parametrize(
    ('base_url', 'state_cookie'),
    [('https://gateway.test', '__Secure-weave_api_oidc_state'), ('http://gateway.test', 'weave_api_oidc_state')],
)
def test_oidc_state_cookie_name_follows_the_public_base_url(provider, oidc_settings, monkeypatch, base_url, state_cookie):
    # The name is decided by configuration alone; the reader and
    # the deleter (state mismatch below) use the same one.
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setattr(settings, 'weave_api_public_base_url', base_url)
    key = RSAKey.generate_key(2048, parameters={'kid': 'key-1'}, private=True)
    provider.handle(
        _make_handler(publish_key=key, id_token_factory=lambda: _sign_id_token(key, kid='key-1', nonce='irrelevant'))
    )
    browser = TestClient(app, base_url='https://testserver')

    login = browser.get('/v1/auth/oidc/login', follow_redirects=False)
    [set_cookie] = login.headers.get_list('set-cookie')
    assert set_cookie.startswith(f'{state_cookie}=')
    assert 'path=/v1/auth/oidc' in set_cookie.lower() and '; secure' in set_cookie.lower()

    mismatch = browser.get('/v1/auth/oidc/callback', params={'code': 'x', 'state': 'wrong'}, follow_redirects=False)
    assert mismatch.json()['detail'] == 'OIDC state mismatch'  # the cookie was found under that name
    [cleared] = mismatch.headers.get_list('set-cookie')
    assert cleared.startswith(f'{state_cookie}=') and '; secure' in cleared.lower()
