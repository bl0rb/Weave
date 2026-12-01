""""Nur im Chat" spaces belong to the browser chat session only: the same
person reaches them through POST /v1/chat and the chat's space list,
passages and images when signed in with the session cookie, but never with
a personal API token -- an API token is an integration, possibly an
external service provider, even when it calls the chat route itself."""

from datetime import datetime, timedelta, timezone

import pytest

from app.core.auth import SESSION_COOKIE_NAME
from app.core.security import hash_session_token
from app.models.models import Session as SessionModel
from app.models.models import User
from tests.conftest import auth_headers, client, make_user_with_token


class _FakeResponse:
    def __init__(self, payload) -> None:
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload


class _FakeRetrieval:
    """Weave-Retrieval honouring `include_chat_only` like the real
    GET /api/v1/collections: 'handbuch' always, 'intern' only on request."""

    def __init__(self) -> None:
        self.collection_params: list[dict] = []
        self.passage_bodies: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info) -> bool:
        return False

    def get(self, path, params=None):
        self.collection_params.append(dict(params or {}))
        rows = [{'slug': 'handbuch', 'name': 'Handbuch', 'description': None, 'public': False, 'chat_only': False}]
        if (params or {}).get('include_chat_only') == 'true':
            rows.append({'slug': 'intern', 'name': 'Intern', 'description': None, 'public': False, 'chat_only': True})
        return _FakeResponse(rows)

    def post(self, path, json=None):
        self.passage_bodies.append(json)
        return _FakeResponse(None)


class _RecordingChat:
    def __init__(self) -> None:
        self.users: list[dict] = []

    def __call__(self, *, user: dict, **_kwargs) -> dict:
        self.users.append(user)
        return {'answer': 'ok', 'sources': None, 'trace': None}


@pytest.fixture
def retrieval(monkeypatch):
    fake = _FakeRetrieval()
    monkeypatch.setattr('app.services.retrieval_client._client', lambda: fake)
    return fake


def _session_headers(db_session, username: str) -> dict[str, str]:
    user = User(username=username, team='Support')
    db_session.add(user)
    db_session.flush()
    raw = f'session-{username}'
    db_session.add(SessionModel(
        user_id=user.id, token_hash=hash_session_token(raw), expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    ))
    db_session.commit()
    return {'Cookie': f'{SESSION_COOKIE_NAME}={raw}'}


def _token_headers(db_session, username: str) -> dict[str, str]:
    _, raw_token = make_user_with_token(db_session, username=username, team='Support')
    db_session.commit()
    return auth_headers(raw_token)


def test_chat_reads_chat_only_spaces_only_in_the_browser_session(db_session, monkeypatch):
    recorder = _RecordingChat()
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    session = _session_headers(db_session, 'chat-only-session')
    assert client.post('/v1/chat', json={'bot_id': 'faq-bot', 'message': 'Hallo'}, headers=session).status_code == 200
    token = _token_headers(db_session, 'chat-only-token')
    assert client.post('/v1/chat', json={'bot_id': 'faq-bot', 'message': 'Hallo'}, headers=token).status_code == 200

    assert recorder.users[0]['chat_channel'] is True
    # The API token never asks Weave-Runtime for chat-only spaces.
    assert 'chat_channel' not in recorder.users[1]


def test_chat_stream_sends_chat_channel_only_for_the_browser_session(db_session, monkeypatch):
    users: list[dict] = []

    def _stream(*, user: dict, **_kwargs):
        users.append(user)
        return iter([{'type': 'done', 'answer': 'ok', 'sources': None, 'trace': None}])

    monkeypatch.setattr('app.services.runtime_client.chat_stream', _stream)

    for headers in (_session_headers(db_session, 'stream-session'), _token_headers(db_session, 'stream-token')):
        with client.stream('POST', '/v1/chat/stream', json={'bot_id': 'faq-bot', 'message': 'Hallo'}, headers=headers) as resp:
            assert resp.status_code == 200
            resp.read()

    assert users[0].get('chat_channel') is True
    assert 'chat_channel' not in users[1]


def test_space_list_and_passages_leave_chat_only_out_for_an_api_token(db_session, retrieval):
    session = _session_headers(db_session, 'list-session')
    token = _token_headers(db_session, 'list-token')

    assert {c['slug'] for c in client.get('/v1/collections', headers=session).json()} == {'handbuch', 'intern'}
    assert {c['slug'] for c in client.get('/v1/collections', headers=token).json()} == {'handbuch'}

    params = {'document_id': '00000000-0000-0000-0000-000000000001', 'chunk_id': '1'}
    client.get('/v1/sources/passage', params=params, headers=session)
    client.get('/v1/sources/passage', params=params, headers=token)
    assert [body['allowed_collections'] for body in retrieval.passage_bodies] == [
        ['handbuch', 'intern', '__none__'],
        ['handbuch', '__none__'],
    ]
