"""Technical identities (`wti_...` tokens) at the gateway: authentication by
introspection, the route/scope table, and every route they may call. Only the
HTTP edges are faked (Weave-Ingest's introspection, Weave-Retrieval,
Weave-Runtime), so caching, the users row and the audit line are the real
ones.
"""

import json
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi.routing import iter_route_contexts
from sqlalchemy import func, select
from sqlalchemy.orm import Session as OrmSession

from app import cli
from app.core import auth, ratelimit
from app.core.config import settings
from app.core.db import SessionLocal
from app.core.ratelimit import FixedWindowRateLimiter
from app.core.security import generate_session_token, hash_exchange_code, hash_session_token
from app.main import app
from app.models.models import ApiToken, Conversation, Message, SessionExchangeCode, User
from app.models.models import Session as SessionModel
from app.services import retrieval_client, runtime_client, technical_identity
from tests.conftest import auth_headers, client, hash_token, make_user_with_token

ALL_SCOPES = ['search', 'chat', 'documents:read', 'documents:write']
TOKEN = 'wti_' + 'a' * 43
OTHER_TOKEN = 'wti_' + 'b' * 43


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Ingest:
    """Weave-Ingest's introspection endpoint: `identities` maps a token to its
    answer, `override` replaces whatever would come back."""

    def __init__(self) -> None:
        self.identities: dict[str, dict] = {}
        self.calls: list[str] = []
        self.requests: list[httpx.Request] = []
        self.override = None

    def grant(self, token: str = TOKEN, *, identity_id: str | None = None, name: str = 'cognigy', **fields) -> str:
        identity_id = identity_id or str(uuid.uuid4())
        self.identities[token] = {
            'active': True, 'identity_id': identity_id, 'name': name, 'expires_at': None, 'auth_mode': 'bearer',
            'scopes': ALL_SCOPES, 'allowed_collections': ['handbuch', 'faq'], 'allowed_bots': ['bot-a'], **fields,
        }
        return identity_id

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        token = json.loads(request.content)['token']
        self.calls.append(token)
        if self.override is not None:
            return self.override(request)
        return httpx.Response(200, json=self.identities.get(token, {'active': False, 'identity_id': None}))


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(technical_identity, 'time', SimpleNamespace(monotonic=clock))
    return clock


@pytest.fixture(autouse=True)
def ingest(monkeypatch, clock):
    fake = _Ingest()
    monkeypatch.setattr(settings, 'ingest_api_url', 'http://ingest.test')
    monkeypatch.setattr(settings, 'ingest_service_token', 'api-ingest-token')
    real_client = technical_identity._client

    def client_with_fake_transport():
        real = real_client()
        return httpx.Client(
            base_url=real.base_url, headers=real.headers, transport=httpx.MockTransport(fake.handle)
        )

    monkeypatch.setattr(technical_identity, '_client', client_with_fake_transport)
    technical_identity.clear_caches()
    yield fake
    technical_identity.clear_caches()


@pytest.fixture
def runtime(monkeypatch):
    """Weave-Runtime: records the bodies it gets and answers every bot."""
    calls: list[tuple[str, dict]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((request.url.path, body))
        if request.url.path == '/internal/bots/visible':
            # An over-generous answer: the gateway must still cut it down.
            return httpx.Response(200, json=[{'id': 'bot-a', 'name': 'A', 'teams': ['team-1'], 'collections': ['handbuch', 'geheim']}, {'id': 'public-bot', 'name': 'P'}])
        if request.url.path == '/internal/conversation-title':
            return httpx.Response(200, json={'title': 'Titel'})
        if request.url.path == '/internal/chat/stream':
            events = [{'type': 'delta', 'text': 'Hallo'}, {'type': 'sources', 'sources': []}, {'type': 'done'}]
            return httpx.Response(200, text=''.join(f'data: {json.dumps(event)}\n\n' for event in events))
        return httpx.Response(200, json={'answer': 'Hallo', 'sources': [], 'trace': {}})

    monkeypatch.setattr(
        runtime_client, '_client',
        lambda **_: httpx.Client(base_url='http://runtime.test', transport=httpx.MockTransport(handle)),
    )
    return calls


@pytest.fixture
def retrieval(monkeypatch):
    """Weave-Retrieval: records (method, path, body), knows three spaces."""
    calls: list[tuple[str, str, dict | None]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.url.path == '/api/v1/search':
            return httpx.Response(
                200, json={'results': [{'text': 't', 'document_id': 'd', 'chunk_id': 1, 'collection': 'handbuch'}]}
            )
        spaces = ['handbuch', 'faq', 'geheim']
        return httpx.Response(
            200, json=[{'slug': s, 'name': s.title(), 'description': None, 'public': False} for s in spaces]
        )

    monkeypatch.setattr(
        retrieval_client, '_client',
        lambda: httpx.Client(base_url='http://retrieval.test', transport=httpx.MockTransport(handle)),
    )
    return calls


def _audit_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == 'app.core.technical_audit']


# --- authentication -----------------------------------------------------------


def test_introspection_request_uses_the_service_token_and_the_contract_path(ingest):
    ingest.grant()
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200
    (request,) = ingest.requests
    assert str(request.url) == 'http://ingest.test/api/v1/internal/technical-identities/introspect'
    assert request.headers['authorization'] == 'Bearer api-ingest-token'
    assert json.loads(request.content) == {'token': TOKEN}


def test_me_tells_a_technical_identity_its_rights(ingest):
    ingest.grant(scopes=['search', 'chat'])
    response = client.get('/v1/me', headers=auth_headers(TOKEN))
    assert response.json() == {
        'username': 'cognigy', 'name': 'cognigy', 'kind': 'technical', 'scopes': ['search', 'chat'],
        'allowed_collections': ['handbuch', 'faq'], 'allowed_bots': ['bot-a'],
    }


def test_me_of_a_person_is_byte_identical_to_before(db_session):
    _, token = make_user_with_token(db_session)
    response = client.get('/v1/me', headers=auth_headers(token))
    assert response.content == b'{"username":"alice","locale":null,"chat_url":null,"api_tokens_enabled":false}'


def test_the_users_row_is_created_once_without_any_human_attribute(ingest, db_session):
    identity_id = ingest.grant()
    for _ in range(2):
        assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200
    user = db_session.scalars(select(User)).one()
    assert (str(user.id), user.kind, user.username) == (identity_id, 'technical', f'technical:{identity_id}')
    assert (user.is_admin, user.team, user.teams, user.oidc_subject, user.disabled) == (False, None, None, None, False)
    # The grant belongs to the request it authenticated, never to the row.
    assert user.technical is None


@pytest.mark.parametrize(
    'token', ['wti_', 'wti_short', 'wti_' + 'a' * 300, 'wti_' + 'a' * 40 + '.b.c', 'wti_' + 'a' * 43 + ' ']
)
def test_malformed_token_is_refused_without_asking_ingest(ingest, token):
    assert client.get('/v1/me', headers=auth_headers(token)).status_code == 401
    assert ingest.calls == []


def test_unknown_token_is_401_and_remembered_for_30_seconds(ingest, clock):
    for _ in range(3):
        response = client.get('/v1/me', headers=auth_headers(TOKEN))
        assert (response.status_code, response.json()) == (401, {'detail': 'Not authenticated'})
    assert len(ingest.calls) == 1
    ingest.grant()
    clock.now += 31
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200


def test_an_invalid_technical_token_never_falls_back_to_the_session_cookie(db_session):
    user, _ = make_user_with_token(db_session)
    cookie = _session_for(db_session, user)
    response = client.get('/v1/me', headers={**auth_headers(TOKEN), 'Cookie': f'weave_api_session={cookie}'})
    assert response.status_code == 401


def test_revocation_acts_after_the_cache_ttl_on_every_listed_route(ingest, clock, runtime, retrieval):
    ingest.grant()
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200
    ingest.identities.clear()
    clock.now += settings.technical_identity_cache_seconds - 1
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200
    assert len(ingest.calls) == 1
    clock.now += 2
    for method, path in auth.TECHNICAL_ROUTE_SCOPES:
        assert client.request(method, _fill(path), headers=auth_headers(TOKEN)).status_code == 401, (method, path)


def test_cache_ttl_counts_from_the_question_not_from_a_slow_answer(ingest, clock):
    ingest.grant()
    answer = ingest.identities[TOKEN]

    def slow(_request):
        clock.now += 40
        return httpx.Response(200, json=answer)

    ingest.override = slow
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200
    ingest.override = None
    ingest.identities.clear()
    clock.now += 6
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 401


def test_cache_seconds_zero_asks_every_time(ingest, monkeypatch):
    monkeypatch.setattr(settings, 'technical_identity_cache_seconds', 0)
    ingest.grant()
    for _ in range(2):
        assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200
    assert len(ingest.calls) == 2


def _raise_connect_error(_request):
    raise httpx.ConnectError('ingest.internal:8000 refused')


@pytest.mark.parametrize(
    'override',
    [
        _raise_connect_error,
        lambda _r: httpx.Response(503),
        lambda _r: httpx.Response(401, json={'detail': 'invalid service token'}),
        lambda _r: httpx.Response(200, text='<html>'),
        lambda _r: httpx.Response(200, json=[]),
        lambda _r: httpx.Response(200, json={'identity_id': 'x'}),
    ],
)
def test_ingest_unavailable_is_503_and_never_cached(ingest, override):
    ingest.grant()
    ingest.override = override
    response = client.get('/v1/me', headers=auth_headers(TOKEN))
    assert (response.status_code, response.json()) == (503, {'detail': 'Identity authority unavailable'})
    ingest.override = None
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200


@pytest.mark.parametrize('setting', ['ingest_api_url', 'ingest_service_token'])
def test_unconfigured_introspection_is_503(ingest, monkeypatch, setting):
    ingest.grant()
    monkeypatch.setattr(settings, setting, '')
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 503
    assert ingest.calls == []


def test_no_free_introspection_slot_is_503(ingest, monkeypatch):
    ingest.grant()
    monkeypatch.setattr(technical_identity, '_INTROSPECTION_SLOT_WAIT_SECONDS', 0.01)
    monkeypatch.setattr(technical_identity, '_introspection_slots', threading.BoundedSemaphore(1))
    technical_identity._introspection_slots.acquire()
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 503
    assert ingest.calls == []
    technical_identity._introspection_slots.release()
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200


def test_made_up_tokens_are_limited_per_client_before_ingest_is_asked(ingest, clock, monkeypatch):
    ingest.grant()
    monkeypatch.setattr(ratelimit, 'rate_limiter', FixedWindowRateLimiter(limit=3, clock=clock))
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200  # 1st unknown token
    made_up = [f'wti_{index:043d}' for index in range(6)]
    statuses = [client.get('/v1/me', headers=auth_headers(token)).status_code for token in made_up]
    assert statuses == [401, 401, 429, 429, 429, 429]
    assert len(ingest.calls) == 3
    # The running integration still gets through once its cached grant expired.
    clock.now += settings.technical_identity_cache_seconds + 0.1
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200
    assert ingest.calls[-1] == TOKEN and len(ingest.calls) == 4


@pytest.mark.parametrize('mode', ['mtls', 'bearer_mtls', 'something-new'])
def test_identity_that_needs_a_client_certificate_is_401(ingest, mode, db_session):
    ingest.grant(auth_mode=mode)
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 401
    assert db_session.scalar(select(func.count()).select_from(User)) == 0


@pytest.mark.parametrize(
    'fields',
    [
        {'scopes': 'search'}, {'scopes': None}, {'scopes': [1]}, {'allowed_bots': 'bot-a'}, {'allowed_bots': None},
        {'allowed_collections': None}, {'allowed_collections': [None]}, {'name': 7}, {'identity_id': 'not-a-uuid'},
        {'identity_id': 5},
    ],
)
def test_malformed_grant_is_401(ingest, fields):
    ingest.grant()
    ingest.identities[TOKEN].update(fields)
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 401


def test_answer_of_an_older_ingest_means_search_only(ingest):
    ingest.grant()
    for field in ('scopes', 'allowed_bots', 'auth_mode'):
        del ingest.identities[TOKEN][field]
    body = client.get('/v1/me', headers=auth_headers(TOKEN)).json()
    assert (body['scopes'], body['allowed_bots']) == (['search'], [])
    response = client.get('/v1/bots', headers=auth_headers(TOKEN))
    assert (response.status_code, response.json()) == (403, {'detail': 'scope not granted'})


def test_the_sentinel_for_documents_without_a_space_is_never_part_of_a_grant(ingest):
    ingest.grant(allowed_collections=['__none__', 'faq', 'faq'])
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).json()['allowed_collections'] == ['faq']


def test_caches_are_bounded_and_kept_apart(ingest, monkeypatch):
    monkeypatch.setattr(technical_identity, '_CACHE_MAX_ENTRIES', 3)
    ingest.grant()
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200
    for index in range(6):
        client.get('/v1/me', headers=auth_headers(f'wti_{index:043d}'))
    assert len(technical_identity._rejected_cache) == 3
    calls = len(ingest.calls)
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200
    assert len(ingest.calls) == calls
    # Only hashes are kept, never a usable token.
    assert all('wti_' not in key for key in [*technical_identity._grant_cache, *technical_identity._rejected_cache])


# --- the users row ------------------------------------------------------------


def test_id_of_a_person_is_never_taken_over(ingest, db_session):
    person, _ = make_user_with_token(db_session)
    ingest.grant(identity_id=str(person.id))
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 401


def test_username_taken_by_another_account_fails_closed(ingest, db_session):
    identity_id = ingest.grant()
    db_session.add(User(username=f'technical:{identity_id}'))
    db_session.commit()
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 401


def test_disabled_row_is_this_gateways_own_kill_switch(ingest):
    identity_id = ingest.grant()
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200
    assert cli.run_disable_user(username=f'technical:{identity_id}') == 0
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 401


def test_lost_race_for_the_first_request_uses_the_other_row_and_a_working_session(
    ingest, runtime, db_session, monkeypatch
):
    """The row appears between this request's lookup and its INSERT: the
    unique violation must leave a session the rest of the turn can write
    with."""
    identity_id = ingest.grant()
    real_get = OrmSession.get
    raced = []

    def racing_get(self, entity, ident, **kwargs):
        found = real_get(self, entity, ident, **kwargs)
        if entity is User and found is None and not raced:
            raced.append(ident)
            with SessionLocal() as other:
                other.add(User(id=ident, username=f'technical:{ident}', kind='technical'))
                other.commit()
        return found

    monkeypatch.setattr(OrmSession, 'get', racing_get)
    response = client.post('/v1/chat', json={'bot_id': 'bot-a', 'message': 'Hi'}, headers=auth_headers(TOKEN))
    assert raced and response.status_code == 200, response.text
    assert str(db_session.scalars(select(User)).one().id) == identity_id
    assert str(db_session.scalars(select(Conversation)).one().user_id) == identity_id
    assert db_session.scalar(select(func.count()).select_from(Message)) == 2


def test_parallel_first_requests_all_succeed(ingest, db_session):
    ingest.grant()
    barrier = threading.Barrier(6)
    results = []

    def call():
        barrier.wait()
        results.append(client.get('/v1/me', headers=auth_headers(TOKEN)).status_code)

    threads = [threading.Thread(target=call) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [200] * 6
    assert db_session.scalar(select(func.count()).select_from(User)) == 1


def test_two_tokens_of_one_identity_never_share_a_grant(ingest, runtime):
    """Same users row, different rights (as around a rotation): each request
    sees exactly what its own token was introspected to."""
    identity_id = ingest.grant(TOKEN, scopes=['chat'])
    ingest.grant(OTHER_TOKEN, identity_id=identity_id, scopes=['search'], allowed_bots=[])
    for _ in range(3):
        assert client.get('/v1/bots', headers=auth_headers(TOKEN)).status_code == 200
        assert client.get('/v1/bots', headers=auth_headers(OTHER_TOKEN)).status_code == 403
        assert client.get('/v1/me', headers=auth_headers(OTHER_TOKEN)).json()['scopes'] == ['search']


# --- no other credential for a technical principal ----------------------------


def _technical_row(db_session) -> User:
    user = User(id=uuid.uuid4(), username=f'technical:{uuid.uuid4()}', kind='technical')
    db_session.add(user)
    db_session.commit()
    return user


def _session_for(db_session, user: User) -> str:
    raw = generate_session_token()
    now = datetime.now(timezone.utc)
    db_session.add(
        SessionModel(user_id=user.id, token_hash=hash_session_token(raw), created_at=now, expires_at=now + timedelta(hours=1))
    )
    db_session.commit()
    return raw


def test_personal_token_row_of_a_technical_principal_is_worthless(db_session, monkeypatch):
    user = _technical_row(db_session)
    db_session.add(ApiToken(user_id=user.id, token_sha256=hash_token('x' * 43), label='planted'))
    db_session.commit()
    assert client.get('/v1/me', headers=auth_headers('x' * 43)).status_code == 401
    monkeypatch.setattr(settings, 'introspection_service_token', 'svc')
    response = client.post('/internal/tokens/introspect', json={'token': 'x' * 43}, headers=auth_headers('svc'))
    assert response.json() == {'active': False}


def test_session_of_a_technical_principal_is_refused(db_session):
    cookie = _session_for(db_session, _technical_row(db_session))
    assert client.get('/v1/me', headers={'Cookie': f'weave_api_session={cookie}'}).status_code == 401


def test_exchange_code_of_a_technical_principal_is_refused(db_session, monkeypatch):
    monkeypatch.setattr(settings, 'ingest_login_url', 'http://ingest.test/login')
    person, _ = make_user_with_token(db_session)
    now = datetime.now(timezone.utc)
    for user, expected in ((person, 200), (_technical_row(db_session), 400)):
        code = uuid.uuid4().hex
        db_session.add(
            SessionExchangeCode(
                user_id=user.id, code_hash=hash_exchange_code(code), created_at=now, expires_at=now + timedelta(minutes=1)
            )
        )
        db_session.commit()
        assert client.post('/v1/auth/session/exchange', json={'code': code}).status_code == expected
    assert db_session.scalars(select(SessionModel)).one().user_id == person.id


def test_cli_issues_no_token_for_a_technical_principal(db_session, capsys):
    user = _technical_row(db_session)
    assert cli.run_create_token(username=user.username, expires_days=None) == 1
    assert cli.run_create_user(username='technical:whatever', team=None) == 1
    assert db_session.scalar(select(func.count()).select_from(ApiToken)) == 0
    assert 'technical' in capsys.readouterr().err


def test_technical_row_without_a_grant_is_denied_by_every_second_half(db_session):
    user = _technical_row(db_session)
    request = SimpleNamespace(method='GET', scope={'route': SimpleNamespace(path='/v1/me')})
    for check in (
        lambda: auth.authorize_technical_route(request, user),
        lambda: auth.refresh_credential_user(db_session, user),
        lambda: auth.get_current_user(request, user, db_session),
    ):
        with pytest.raises(auth.HTTPException) as caught:
            check()
        assert caught.value.status_code == 401


def test_get_current_user_applies_the_route_table_too(db_session):
    user = _technical_row(db_session)
    user.technical = technical_identity.TechnicalGrant(str(user.id), 'x', ('search',), (), ())
    for path, detail in [
        ('/v1/me/tokens', 'not available for technical identities'), ('/v1/bots', 'scope not granted'), (None, None)
    ]:
        scope = {'route': SimpleNamespace(path=path)} if path else {}
        with pytest.raises(auth.HTTPException) as caught:
            auth.get_current_user(SimpleNamespace(method='GET', scope=scope), user, db_session)
        assert caught.value.status_code == 403
        assert detail is None or caught.value.detail == detail
    request = SimpleNamespace(method='GET', scope={'route': SimpleNamespace(path='/v1/collections')})
    assert auth.get_current_user(request, user, db_session) is user


# --- the route table ----------------------------------------------------------

_AUTH_DEPENDENCIES = {auth.get_credential_user, auth.get_current_user, ratelimit.enforce_rate_limit}
# Everything under /v1 that works without any credential: the login itself
# and the branding of the login page.
_PUBLIC_V1_PREFIXES = ('/v1/auth/', '/v1/branding')


def _all_routes() -> list[tuple[str, str, bool]]:
    """(method, full template, authenticated) of every route.
    `iter_route_contexts` and not `app.routes` itself: this FastAPI keeps an
    included router as one lazy entry there, so a plain loop would see
    /health and nothing else -- and prove nothing."""

    def uses_auth(dependant) -> bool:
        return dependant.call in _AUTH_DEPENDENCIES or any(uses_auth(child) for child in dependant.dependencies)

    return [
        (method, context.path, uses_auth(context.original_route.dependant))
        for context in iter_route_contexts(app.routes)
        if hasattr(context.original_route, 'dependant')
        for method in sorted(context.methods or ())
    ]


def _fill(path: str) -> str:
    return (
        path.replace('{message_id}', '1').replace('{filename}', 'a.png').replace('{bot_id}', 'bot-a')
        .replace('{conversation_id}', str(uuid.uuid4())).replace('{token_id}', str(uuid.uuid4()))
        .replace('{release_id}', str(uuid.uuid4()))
    )


def test_the_route_listing_behind_these_tests_is_complete():
    routes = _all_routes()
    authenticated = {(method, path) for method, path, with_auth in routes if with_auth}
    assert set(auth.TECHNICAL_ROUTE_SCOPES) < authenticated
    assert {
        ('PUT', '/v1/me/locale'), ('GET', '/v1/me/tokens'), ('POST', '/v1/me/tokens'),
        ('DELETE', '/v1/me/tokens/{token_id}'), ('GET', '/v1/sources/passage'),
        ('GET', '/v1/portal/releases/{release_id}/artifacts/{filename}'),
    } == authenticated - set(auth.TECHNICAL_ROUTE_SCOPES)
    public = [path for _, path, with_auth in routes if not with_auth and path.startswith('/v1')]
    assert public and all(path.startswith(_PUBLIC_V1_PREFIXES) for path in public), public
    assert all(scope is None or scope in ALL_SCOPES for scope in auth.TECHNICAL_ROUTE_SCOPES.values())


@pytest.mark.parametrize('self_service_tokens', [False, True])
def test_every_unlisted_route_is_403_even_with_all_scopes(ingest, monkeypatch, caplog, self_service_tokens):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(settings, 'self_service_api_tokens_enabled', self_service_tokens)
    ingest.grant()
    unlisted = [(m, p) for m, p, with_auth in _all_routes() if with_auth and (m, p) not in auth.TECHNICAL_ROUTE_SCOPES]
    for method, path in unlisted:
        response = client.request(method, _fill(path), headers=auth_headers(TOKEN))
        assert (response.status_code, response.json()) == (
            403, {'detail': 'not available for technical identities'}
        ), (method, path)
    # Each refusal is audited under the full template.
    assert [line.split('route=')[1].split(' bot=')[0] for line in _audit_lines(caplog)] == [f'{m} {p}' for m, p in unlisted]


def test_every_listed_route_needs_exactly_its_scope(ingest, monkeypatch, runtime, retrieval):
    """Really through HTTP, so the template FastAPI puts into
    `request.scope['route'].path` is what the table is compared with."""
    monkeypatch.setattr(ratelimit, 'rate_limiter', FixedWindowRateLimiter(limit=1000))
    for (method, path), required in auth.TECHNICAL_ROUTE_SCOPES.items():
        without = [scope for scope in ALL_SCOPES if scope != required]
        for scopes, refused in (([required] if required else [], False), (without, required is not None)):
            technical_identity.clear_caches()
            ingest.grant(scopes=scopes)
            response = client.request(method, _fill(path), headers=auth_headers(TOKEN))
            assert ((response.status_code, response.text) == (403, '{"detail":"scope not granted"}')) is refused, (
                method, path, scopes, response.text
            )
            assert response.status_code != 401


def test_people_are_not_subject_to_the_table(db_session):
    _, token = make_user_with_token(db_session)
    assert client.put('/v1/me/locale', json={'locale': 'de'}, headers=auth_headers(token)).status_code == 200
    response = client.get('/v1/me/tokens', headers=auth_headers(token))
    assert response.json() == {'detail': 'Self-service API tokens are disabled'}


def test_token_routes_authenticate_a_technical_token_first(ingest):
    assert client.get('/v1/me/tokens', headers=auth_headers(TOKEN)).status_code == 401


# --- rate limit ---------------------------------------------------------------


def test_order_is_authentication_then_rate_limit_then_scope(ingest, monkeypatch):
    monkeypatch.setattr(ratelimit, 'rate_limiter', FixedWindowRateLimiter(limit=2))
    ingest.grant(scopes=[])
    codes = [client.get('/v1/bots', headers=auth_headers(TOKEN)).status_code for _ in range(3)]
    # Refused calls are charged; the third never reaches the scope check.
    assert codes == [403, 403, 429]
    # An unknown token is refused before there is anybody to charge.
    assert client.get('/v1/bots', headers=auth_headers(OTHER_TOKEN)).status_code == 401


def test_router_and_route_level_dependency_charge_once_by_identity_id(ingest, runtime, monkeypatch):
    charged = []
    monkeypatch.setattr(ratelimit, 'rate_limiter', SimpleNamespace(check=charged.append, reset=lambda: None))
    identity_id = ingest.grant()
    # The first call also pays for checking a token nobody knew yet.
    assert client.get('/v1/me', headers=auth_headers(TOKEN)).status_code == 200
    assert charged == ['technical:testclient', identity_id]
    charged.clear()
    # app/api/bots.py declares enforce_rate_limit on the router AND the route.
    assert client.get('/v1/bots', headers=auth_headers(TOKEN)).status_code == 200
    assert charged == [identity_id]


# --- search and collections ---------------------------------------------------


def test_collections_are_looked_up_by_grant(ingest, retrieval):
    ingest.grant(allowed_collections=['handbuch', 'weg'])
    response = client.get('/v1/collections', headers=auth_headers(TOKEN))
    assert retrieval == [('POST', '/api/v1/collections/lookup', {'slugs': ['handbuch', 'weg']})]
    # The fake answers with more than it was asked for.
    assert [entry['slug'] for entry in response.json()] == ['handbuch']


def test_collections_without_a_grant_is_empty_without_a_call(ingest, retrieval):
    ingest.grant(allowed_collections=[])
    response = client.get('/v1/collections', headers=auth_headers(TOKEN))
    assert (response.status_code, response.json(), retrieval) == (200, [], [])


@pytest.mark.parametrize('answer', [httpx.Response(503), httpx.Response(200, json={}), httpx.Response(200, text='x')])
def test_collections_is_502_when_retrieval_fails(ingest, monkeypatch, answer):
    ingest.grant()
    monkeypatch.setattr(
        retrieval_client, '_client',
        lambda: httpx.Client(base_url='http://r.test', transport=httpx.MockTransport(lambda _r: answer)),
    )
    assert client.get('/v1/collections', headers=auth_headers(TOKEN)).status_code == 502


@pytest.mark.parametrize(
    ('extra', 'searched'), [({}, ['handbuch', 'faq']), ({'collection': 'faq'}, ['faq'])]
)
def test_search_uses_the_grant_without_teams_or_listing(ingest, retrieval, extra, searched):
    ingest.grant()
    response = client.post('/v1/search', json={'query': 'Urlaub', **extra}, headers=auth_headers(TOKEN))
    assert (response.status_code, len(response.json()['results'])) == (200, 1)
    assert retrieval == [
        ('POST', '/api/v1/search', {'query': 'Urlaub', 'allowed_collections': searched, 'allowed_teams': None})
    ]


@pytest.mark.parametrize(
    ('granted', 'collection'), [(['handbuch'], 'geheim'), (['handbuch'], '__none__'), (['handbuch'], ''), ([], None)]
)
def test_search_outside_the_grant_is_empty_without_a_call(ingest, retrieval, granted, collection):
    ingest.grant(allowed_collections=granted)
    response = client.post('/v1/search', json={'query': 'q', 'collection': collection}, headers=auth_headers(TOKEN))
    assert (response.status_code, response.json()['results'], retrieval) == (200, [], [])


# --- bots and chat ------------------------------------------------------------


def _runtime_user(identity_id: str) -> dict:
    return {
        'id': identity_id, 'kind': 'technical', 'username': 'cognigy', 'team': None, 'teams': [], 'is_admin': False,
        'allowed_collections': ['handbuch', 'faq'], 'allowed_bots': ['bot-a'],
    }


def test_bot_listings_are_cut_down_to_the_grant(ingest, runtime):
    identity_id = ingest.grant(allowed_bots=['bot-a', 'deleted-bot'])
    headers = auth_headers(TOKEN)
    # Neither the teams that use the bot nor a space outside the grant.
    shown = {'id': 'bot-a', 'name': 'A', 'teams': [], 'collections': ['handbuch']}
    assert client.get('/v1/bots', headers=headers).json() == [shown]
    assert [model['id'] for model in client.get('/v1/models', headers=headers).json()['data']] == ['bot-a']
    assert client.get('/v1/bots/bot-a', headers=headers).json() == shown
    assert client.get('/v1/bots/public-bot', headers=headers).status_code == 404
    expected = {**_runtime_user(identity_id), 'allowed_bots': ['bot-a', 'deleted-bot']}
    assert all(call == ('/internal/bots/visible', expected) for call in runtime)


def test_chat_sends_the_grant_to_runtime_and_stores_the_turn(ingest, runtime, db_session):
    identity_id = ingest.grant()
    response = client.post(
        '/v1/chat', json={'bot_id': 'bot-a', 'message': 'Hi', 'collections': ['faq', 'geheim']}, headers=auth_headers(TOKEN)
    )
    assert (response.status_code, response.json()['answer']) == (200, 'Hallo')
    path, body = runtime[0]
    assert (path, body['user'], body['collections']) == ('/internal/chat', _runtime_user(identity_id), ['faq', 'geheim'])
    conversation = db_session.scalars(select(Conversation)).one()
    assert (str(conversation.user_id), conversation.chat_channel) == (identity_id, False)


def test_streamed_chat_and_completions_send_the_same_user(ingest, runtime):
    identity_id = ingest.grant()
    headers = auth_headers(TOKEN)
    streamed = client.post('/v1/chat/stream', json={'bot_id': 'bot-a', 'message': 'Hi'}, headers=headers)
    assert '"type": "done"' in streamed.text
    for stream in (False, True):
        body = {'model': 'bot-a', 'messages': [{'role': 'user', 'content': 'Hi'}], 'stream': stream}
        assert 'Hallo' in client.post('/v1/chat/completions', json=body, headers=headers).text
    turns = [body['user'] for path, body in runtime if path.startswith('/internal/chat')]
    assert turns == [_runtime_user(identity_id)] * 3


@pytest.mark.parametrize('path', ['/v1/chat', '/v1/chat/stream', '/v1/chat/completions'])
@pytest.mark.parametrize('bot', ['public-bot', 'unknown', 'BOT-A'])
def test_chat_with_a_foreign_bot_is_403_before_anything_is_stored(ingest, runtime, db_session, path, bot):
    ingest.grant()
    body = {'bot_id': bot, 'message': 'Hi', 'model': bot, 'messages': [{'role': 'user', 'content': 'Hi'}]}
    response = client.post(path, json=body, headers=auth_headers(TOKEN))
    assert (response.status_code, response.json()) == (403, {'detail': 'bot not available'})
    assert runtime == []
    assert db_session.scalar(select(func.count()).select_from(Conversation)) == 0
    assert db_session.scalar(select(func.count()).select_from(Message)) == 0


def test_conversation_of_a_withdrawn_bot_is_readable_but_not_continuable(ingest, runtime, clock, db_session):
    identity_id = ingest.grant()
    headers = auth_headers(TOKEN)
    conversation_id = client.post('/v1/chat', json={'bot_id': 'bot-a', 'message': 'Hi'}, headers=headers).json()[
        'conversation_id'
    ]
    ingest.grant(identity_id=identity_id, allowed_bots=['bot-b'])
    clock.now += 60
    body = {'bot_id': 'bot-a', 'message': 'Weiter', 'conversation_id': conversation_id}
    for path in ('/v1/chat', '/v1/chat/stream'):
        assert client.post(path, json=body, headers=headers).status_code == 403
    assert db_session.scalar(select(func.count()).select_from(Message)) == 2
    # Nor can another granted bot take the history over.
    assert client.post('/v1/chat', json={**body, 'bot_id': 'bot-b'}, headers=headers).status_code == 409
    assert len(client.get(f'/v1/conversations/{conversation_id}', headers=headers).json()['messages']) == 2
    assert client.delete(f'/v1/conversations/{conversation_id}', headers=headers).status_code == 204
    assert client.get('/v1/conversations', headers=headers).json() == {'items': []}


def test_conversations_and_feedback_are_isolated_between_identities_and_people(ingest, runtime, db_session, monkeypatch):
    monkeypatch.setattr('app.services.quality_signals.flush_outbox_in_background', lambda: None)
    ingest.grant(TOKEN)
    ingest.grant(OTHER_TOKEN)
    _, person = make_user_with_token(db_session)
    callers = [TOKEN, OTHER_TOKEN, person]
    turns = {
        token: client.post('/v1/chat', json={'bot_id': 'bot-a', 'message': 'Hi'}, headers=auth_headers(token)).json()
        for token in callers
    }
    for token in callers:
        headers = auth_headers(token)
        listed = [item['id'] for item in client.get('/v1/conversations', headers=headers).json()['items']]
        assert listed == [turns[token]['conversation_id']]
        for owner in callers:
            expected = 200 if owner == token else 404
            turn = turns[owner]
            assert client.get(f'/v1/conversations/{turn["conversation_id"]}', headers=headers).status_code == expected
            feedback = f'/v1/messages/{turn["message_id"]}/feedback'
            assert client.put(feedback, json={'rating': 'helpful'}, headers=headers).status_code == expected
            if owner != token:
                body = {'bot_id': 'bot-a', 'message': 'x', 'conversation_id': turn['conversation_id']}
                assert client.post('/v1/chat', json=body, headers=headers).status_code == 404
                assert client.delete(feedback, headers=headers).status_code == 404
                assert client.delete(f'/v1/conversations/{turn["conversation_id"]}', headers=headers).status_code == 404
    # "Delete all" of one caller leaves the others alone.
    assert client.delete('/v1/conversations', headers=auth_headers(TOKEN)).status_code == 204
    assert db_session.scalar(select(func.count()).select_from(Conversation)) == 2


def test_runtime_payload_of_a_person_is_unchanged(db_session):
    user, _ = make_user_with_token(db_session, team='t1', oidc_subject='weave-ingest:u1')
    payload = runtime_client.runtime_user(user, chat_channel=True)
    assert json.dumps(payload) == json.dumps(
        {'id': str(user.id), 'team': 't1', 'teams': ['t1'], 'is_admin': False, 'chat_channel': True, 'subject': 'u1'}
    )


def test_runtime_payload_of_a_technical_identity_ignores_the_chat_channel(db_session):
    user = _technical_row(db_session)
    user.technical = technical_identity.TechnicalGrant(str(user.id), 'cognigy', ('chat',), ('handbuch', 'faq'), ('bot-a',))
    assert runtime_client.runtime_user(user, chat_channel=True) == _runtime_user(str(user.id))


# --- audit --------------------------------------------------------------------


def test_audit_line_per_request_with_bot_and_effective_collections(ingest, runtime, retrieval, caplog):
    caplog.set_level(logging.INFO)
    identity_id = ingest.grant()
    headers = auth_headers(TOKEN)
    client.get('/v1/me', headers=headers)
    client.post('/v1/search', json={'query': 'q', 'collection': 'faq'}, headers=headers)
    client.post('/v1/search', json={'query': 'q', 'collection': 'geheim'}, headers=headers)
    client.post('/v1/chat', json={'bot_id': 'bot-a', 'message': 'Hi', 'collections': ['faq', 'geheim']}, headers=headers)
    client.post('/v1/chat', json={'bot_id': 'x', 'message': 'Hi'}, headers=headers)
    client.get('/v1/conversations', headers=headers)
    client.get('/v1/conversations/nope', headers=headers)
    prefix = f'gateway call: kind=technical caller={identity_id} route='
    assert _audit_lines(caplog) == [
        f"{prefix}GET /v1/me bot=None collections=['handbuch', 'faq'] status=200",
        f"{prefix}POST /v1/search bot=None collections=['faq'] status=200",
        f'{prefix}POST /v1/search bot=None collections=[] status=200',
        f"{prefix}POST /v1/chat bot='bot-a' collections=['faq'] status=200",
        f"{prefix}POST /v1/chat bot='x' collections=['handbuch', 'faq'] status=403",
        f'{prefix}GET /v1/conversations bot=None collections=None status=200',
        f'{prefix}GET /v1/conversations/{{conversation_id}} bot=None collections=None status=404',
    ]
    assert TOKEN not in caplog.text


def test_audit_covers_429_upstream_failures_and_crashes(ingest, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    ingest.grant()
    headers = auth_headers(TOKEN)
    monkeypatch.setattr('app.api.bots.list_bots', lambda *_: (_ for _ in ()).throw(runtime_client.RuntimeUnavailable('x')))
    assert client.get('/v1/bots', headers=headers).status_code == 502
    monkeypatch.setattr('app.api.bots.list_bots', lambda *_: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        client.get('/v1/bots', headers=headers)
    monkeypatch.setattr(ratelimit, 'rate_limiter', FixedWindowRateLimiter(limit=1))
    client.get('/v1/me', headers=headers)
    assert client.get('/v1/me', headers=headers).status_code == 429
    assert [line.rsplit('status=')[1] for line in _audit_lines(caplog)] == ['502', '500', '200', '429']


def test_audit_line_cannot_be_forged_or_flooded(ingest, runtime, caplog):
    caplog.set_level(logging.INFO)
    ingest.grant()
    model = 'x\ngateway call: kind=technical caller=someone-else' + 'y' * 5000
    body = {'model': model, 'messages': [{'role': 'user', 'content': 'Hi'}]}
    assert client.post('/v1/chat/completions', json=body, headers=auth_headers(TOKEN)).status_code == 403
    (line,) = _audit_lines(caplog)
    assert '\n' not in line and len(line) < 600


def test_audit_line_of_a_stream_is_written_after_its_last_byte(ingest, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    ingest.grant()
    lines_during_stream = []

    def events():
        yield {'type': 'delta', 'text': 'Hallo'}
        lines_during_stream.append(len(_audit_lines(caplog)))
        raise runtime_client.RuntimeUnavailable('aborted')

    monkeypatch.setattr(runtime_client, 'chat_stream', lambda **_: events())
    response = client.post('/v1/chat/stream', json={'bot_id': 'bot-a', 'message': 'Hi'}, headers=auth_headers(TOKEN))
    assert '"type": "error"' in response.text
    assert lines_during_stream == [0]
    (line,) = _audit_lines(caplog)
    assert line.endswith("route=POST /v1/chat/stream bot='bot-a' collections=['handbuch', 'faq'] status=200")


def test_people_and_unauthenticated_calls_get_no_technical_audit_line(db_session, caplog):
    caplog.set_level(logging.INFO)
    _, token = make_user_with_token(db_session)
    client.get('/v1/me', headers=auth_headers(token))
    client.get('/v1/me', headers=auth_headers(TOKEN))
    client.get('/health')
    assert _audit_lines(caplog) == []
