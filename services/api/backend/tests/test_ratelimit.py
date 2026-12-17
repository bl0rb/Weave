"""app/core/ratelimit.py:FixedWindowRateLimiter and the enforce_rate_limit
dependency, exercised through GET /v1/bots (any authenticated+rate-limited
route works; bots is the simplest one needing no request body or seeded
conversation of its own) -- with the Weave-Runtime call itself stubbed out
so rate-limiting is the only thing under test.

Every test builds its own `FixedWindowRateLimiter` with an injected
`_FakeClock` and monkeypatches it in as `app.core.ratelimit.rate_limiter`
(reverted automatically by pytest's `monkeypatch` at teardown) -- this
advances "time" deterministically, with no real `time.sleep`.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from app.core import auth, ratelimit
from app.core import db as db_module
from app.core.ratelimit import FixedWindowRateLimiter
from app.main import app
from app.models.models import Session as SessionModel
from app.services.ingest_identity import IngestIdentity
from app.services.technical_identity import TechnicalGrant
from tests.conftest import TEST_DB_URL, auth_headers, client, hash_token, make_user_with_token


class _FakeClock:
    """A monotonic-clock stand-in a test can advance on demand."""

    def __init__(self, start: float = 0.0) -> None:
        self._now = start

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


@pytest.fixture(autouse=True)
def _stub_runtime_bots(monkeypatch):
    # Patched where it's looked up (app.api.bots), not where it's defined
    # (app.services.runtime_client) -- `from ... import list_bots` already
    # bound the name into app.api.bots's own module namespace by the time
    # this fixture runs, so patching the origin module wouldn't be seen.
    monkeypatch.setattr('app.api.bots.list_bots', lambda *args: [])


def test_requests_within_limit_all_succeed(db_session, monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(ratelimit, 'rate_limiter', FixedWindowRateLimiter(limit=3, clock=clock))

    _, raw_token = make_user_with_token(db_session, username='bob-limit-ok')
    headers = auth_headers(raw_token)

    for _ in range(3):
        assert client.get('/v1/bots', headers=headers).status_code == 200


def test_exceeding_the_window_returns_429_with_retry_after(db_session, monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(ratelimit, 'rate_limiter', FixedWindowRateLimiter(limit=2, clock=clock))

    _, raw_token = make_user_with_token(db_session, username='bob-limit-exceed')
    headers = auth_headers(raw_token)

    assert client.get('/v1/bots', headers=headers).status_code == 200
    assert client.get('/v1/bots', headers=headers).status_code == 200

    response = client.get('/v1/bots', headers=headers)
    assert response.status_code == 429
    assert 'Retry-After' in response.headers
    assert int(response.headers['Retry-After']) > 0


def test_new_window_resets_the_budget(db_session, monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(ratelimit, 'rate_limiter', FixedWindowRateLimiter(limit=1, clock=clock, window_seconds=60))

    _, raw_token = make_user_with_token(db_session, username='bob-limit-window')
    headers = auth_headers(raw_token)

    assert client.get('/v1/bots', headers=headers).status_code == 200
    assert client.get('/v1/bots', headers=headers).status_code == 429

    clock.advance(61)  # past the 60s window
    assert client.get('/v1/bots', headers=headers).status_code == 200


def test_budget_is_tracked_per_user_not_globally(db_session, monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(ratelimit, 'rate_limiter', FixedWindowRateLimiter(limit=1, clock=clock))

    _, token_a = make_user_with_token(db_session, username='carol')
    _, token_b = make_user_with_token(db_session, username='dave')

    assert client.get('/v1/bots', headers=auth_headers(token_a)).status_code == 200
    # carol's own budget is now exhausted for this window...
    assert client.get('/v1/bots', headers=auth_headers(token_a)).status_code == 429
    # ...but dave has his own, untouched budget.
    assert client.get('/v1/bots', headers=auth_headers(token_b)).status_code == 200


def test_database_limiter_shares_one_budget_across_replicas(db_session, monkeypatch):
    """Two limiter instances stand in for two Weave-API replicas: the
    budget lives in the database, so together they still allow only
    `limit` calls per window."""
    from fastapi import HTTPException

    from app.core.ratelimit import DatabaseRateLimiter

    clock = lambda: 1_000_040.0  # noqa: E731 - 20 s into the window starting at 1_000_020
    replica_a = DatabaseRateLimiter(limit=3, clock=clock)
    replica_b = DatabaseRateLimiter(limit=3, clock=clock)
    replica_a.reset()

    left = [replica.check('user-1') for replica in (replica_a, replica_b, replica_a)]
    assert [(state.limit, state.remaining, state.reset) for state in left] == [(3, 2, 41), (3, 1, 41), (3, 0, 41)]
    with pytest.raises(HTTPException) as exc_info:
        replica_b.check('user-1')
    assert exc_info.value.status_code == 429
    assert exc_info.value.headers == {
        'Retry-After': '41', 'X-RateLimit-Limit': '3', 'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': '41',
    }
    # Another user has their own budget.
    replica_b.check('user-2')


@pytest.mark.parametrize('limiter', [ratelimit.DatabaseRateLimiter, FixedWindowRateLimiter])
def test_a_limit_given_per_call_replaces_the_general_one(limiter):
    from fastapi import HTTPException

    limiter = limiter(limit=1, clock=lambda: 0.0)
    limiter.reset()
    assert [limiter.check('bot', 3).remaining for _ in range(3)] == [2, 1, 0]
    with pytest.raises(HTTPException) as exc_info:
        limiter.check('bot', 3)
    assert exc_info.value.headers['X-RateLimit-Limit'] == '3'
    # Everybody else keeps the general limit.
    assert (limiter.check('person').limit, limiter.check('other').remaining) == (1, 0)
    with pytest.raises(HTTPException):
        limiter.check('person')


# --- X-RateLimit headers ------------------------------------------------------


def _budget(response) -> tuple[str | None, ...]:
    return tuple(response.headers.get(f'X-RateLimit-{name}') for name in ('Limit', 'Remaining', 'Reset'))


def test_every_charged_answer_says_what_is_left(db_session, monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(ratelimit, 'rate_limiter', FixedWindowRateLimiter(limit=5, clock=clock))
    _, raw_token = make_user_with_token(db_session, username='bob-headers')
    headers = auth_headers(raw_token)

    response = client.get('/v1/bots', headers=headers)
    assert (response.status_code, _budget(response)) == (200, ('5', '4', '61'))
    clock.advance(20)
    response = client.get('/v1/conversations/unknown', headers=headers)
    assert (response.status_code, _budget(response)) == (404, ('5', '3', '41'))
    response = client.post('/v1/search', json={}, headers=headers)
    assert (response.status_code, _budget(response)) == (422, ('5', '2', '41'))

    monkeypatch.setattr('app.core.auth.has_explicit_collection_access', lambda **_: False)
    response = client.get('/v1/bots', headers=headers)
    assert (response.status_code, _budget(response)) == (403, ('5', '1', '41'))

    monkeypatch.setattr('app.core.auth.has_explicit_collection_access', lambda **_: 1 / 0)
    response = TestClient(app, raise_server_exceptions=False).get('/v1/bots', headers=headers)
    assert (response.status_code, response.text, _budget(response)) == (500, 'Internal Server Error', ('5', '0', '41'))
    assert 'X-Request-Id' in response.headers

    response = client.get('/v1/bots', headers=headers)
    assert (response.status_code, _budget(response)) == (429, ('5', '0', '41'))
    assert response.headers['Retry-After'] == '41'


def test_stream_says_what_is_left(db_session, monkeypatch):
    monkeypatch.setattr(ratelimit, 'rate_limiter', FixedWindowRateLimiter(limit=5, clock=_FakeClock()))
    monkeypatch.setattr('app.services.runtime_client.chat_stream', lambda **_: iter([{'type': 'done'}]))
    monkeypatch.setattr('app.services.runtime_client.conversation_title', lambda **_: 'Titel')
    _, raw_token = make_user_with_token(db_session, username='bob-stream')
    response = client.post('/v1/chat/stream', json={'bot_id': 'b', 'message': 'Hi'}, headers=auth_headers(raw_token))
    assert response.headers['content-type'].startswith('text/event-stream')
    assert _budget(response) == ('5', '4', '61')


def test_answers_without_a_budget_have_no_rate_limit_headers():
    for response in (client.get('/health'), client.get('/v1/bots')):
        assert _budget(response) == (None, None, None)


# --- database connection ------------------------------------------------------


@pytest.fixture
def pool(monkeypatch):
    """The whole app on a pool of ONE connection: whoever needs a second one,
    or keeps the first during a call to another service, fails."""
    engine = create_engine(TEST_DB_URL, poolclass=QueuePool, pool_size=1, max_overflow=0, pool_timeout=0.1)
    monkeypatch.setattr(
        db_module, 'SessionLocal', sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    )
    monkeypatch.setattr(ratelimit, 'rate_limiter', ratelimit.DatabaseRateLimiter(limit=100))
    yield engine.pool
    engine.dispose()


@pytest.mark.parametrize('changed', [False, True])
def test_no_connection_is_held_by_the_limiter_or_during_outbound_calls(db_session, pool, monkeypatch, changed):
    held: dict[str, int] = {}

    def outbound(name, answer):
        def call(*_args, **_kwargs):
            held[name] = pool.checkedout()
            return answer

        return call

    identity = IngestIdentity(subject='p1', username='x', email='', team='HR' if changed else None, is_admin=False)
    monkeypatch.setattr('app.core.auth.fetch_identity', outbound('identity', identity))
    monkeypatch.setattr('app.core.auth.has_explicit_collection_access', outbound('access', True))
    monkeypatch.setattr('app.api.search.list_collections', outbound('collections', [{'slug': 'hr'}]))
    monkeypatch.setattr('app.api.search.search_query', outbound('rewrite', None))
    monkeypatch.setattr('app.api.search.search', outbound('search', {'results': []}))
    _, raw_token = make_user_with_token(db_session, username='bob-pool', oidc_subject='weave-ingest:p1')

    response = client.post('/v1/search', json={'query': 'x', 'query_rewrite': True}, headers=auth_headers(raw_token))
    assert response.status_code == 200
    assert held == {'identity': 0, 'access': 0, 'collections': 0, 'rewrite': 0, 'search': 0}


@pytest.mark.parametrize('credential', ['technical', 'token', 'session'])
def test_no_connection_is_held_between_authentication_and_the_next_dependency(
    db_session, pool, monkeypatch, credential
):
    """FastAPI runs the next one as its own job: with many parallel requests,
    this one waits for a worker thread first."""
    user, raw_token = make_user_with_token(db_session, username=f'bob-{credential}')
    headers, authorization = {}, f'Bearer {raw_token}'
    if credential == 'technical':
        grant = TechnicalGrant(str(uuid.uuid4()), 'bot', ('search',), ('hr',), ())
        monkeypatch.setattr(auth, 'resolve_technical_identity', lambda *_: grant)
        authorization = 'Bearer wti_' + 'a' * 43
    elif credential == 'session':
        now = datetime.now(timezone.utc)
        db_session.add(SessionModel(user_id=user.id, token_hash=hash_token('s'), expires_at=now + timedelta(hours=1)))
        db_session.commit()
        headers, authorization = {'cookie': f'{auth.session_cookie_name()}=s'}, None
    request = Request({
        'type': 'http', 'method': 'POST', 'path': '/v1/search',
        'headers': [(name.encode(), value.encode()) for name, value in headers.items()],
    })
    for _ in range(2):  # the first call may also write (and commit) something
        with db_module.SessionLocal() as db:
            authenticated = auth.get_credential_user(request, authorization, db)
            assert authenticated.username  # still usable, without a connection
            assert pool.checkedout() == 0


def test_no_connection_is_held_while_a_token_is_introspected(db_session, pool, monkeypatch):
    held: list[int] = []
    monkeypatch.setattr('app.core.config.settings.introspection_service_token', 'tools-token')
    monkeypatch.setattr(
        'app.core.auth.has_explicit_collection_access', lambda **_: held.append(pool.checkedout()) or True
    )
    _, raw_token = make_user_with_token(db_session, username='bob-introspect')
    for _ in range(2):  # the first call also writes last_used_at
        response = client.post(
            '/internal/tokens/introspect', json={'token': raw_token}, headers=auth_headers('tools-token')
        )
        assert response.json()['active'] is True
    assert held == [0, 0]
