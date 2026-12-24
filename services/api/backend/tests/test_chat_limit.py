import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import anyio.to_thread
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.main import app
from app.services import runtime_client
from tests.conftest import auth_headers, make_user_with_token

LIMIT = 2
CHAT = {'bot_id': 'hr-bot', 'message': 'Frage'}
OPENAI = {'model': 'hr-bot', 'messages': [{'role': 'user', 'content': 'Frage'}]}


class _Runtime:
    def __init__(self) -> None:
        self.running = threading.Semaphore(0)
        self.release = threading.Event()

    def chat(self, **_kwargs) -> dict:
        self.running.release()
        assert self.release.wait(20)
        return {'answer': 'Antwort', 'sources': [], 'trace': {}}

    def chat_stream(self, **_kwargs):
        yield {'type': 'delta', 'text': 'Ant'}
        self.running.release()
        assert self.release.wait(20)
        yield {'type': 'done'}


@pytest.fixture
def runtime(monkeypatch):
    fake = _Runtime()
    monkeypatch.setattr(settings, 'chat_max_concurrent', LIMIT)
    monkeypatch.setattr(runtime_client, 'conversation_title', lambda **kwargs: 'Titel')
    monkeypatch.setattr(runtime_client, 'chat', fake.chat)
    monkeypatch.setattr(runtime_client, 'chat_stream', fake.chat_stream)
    yield fake
    fake.release.set()


@pytest.fixture
def gateway(db_session, runtime):
    _, token = make_user_with_token(db_session, username='chat-limit-user')
    with TestClient(app, headers=auth_headers(token)) as gateway:
        yield gateway


@pytest.mark.parametrize(
    ('path', 'body'),
    [
        ('/v1/chat', CHAT),
        ('/v1/chat/stream', CHAT),
        ('/v1/chat/completions', OPENAI),
        ('/v1/chat/completions', {**OPENAI, 'stream': True}),
    ],
)
def test_running_chats_leave_health_alone_and_further_chats_get_503(gateway, runtime, path, body):
    async def only_threads_for_the_chats() -> None:
        anyio.to_thread.current_default_thread_limiter().total_tokens = LIMIT

    gateway.portal.call(only_threads_for_the_chats)
    with ThreadPoolExecutor(LIMIT + 1) as pool:
        try:
            running = [pool.submit(gateway.post, path, json=body) for _ in range(LIMIT)]
            for _ in running:
                assert runtime.running.acquire(timeout=10)

            started = time.monotonic()
            assert pool.submit(gateway.get, '/health').result(timeout=5).status_code == 200
            assert time.monotonic() - started < 1

            refused = [gateway.post(path, json=body) for path in ('/v1/chat', '/v1/chat/stream')]
            refused_openai = gateway.post('/v1/chat/completions', json=OPENAI)
        finally:
            runtime.release.set()
        assert [response.result().status_code for response in running] == [200] * LIMIT

    for response in (*refused, refused_openai):
        assert response.status_code == 503
        assert int(response.headers['Retry-After']) > 0
        assert response.headers['X-Request-Id']
    assert all(set(response.json()) == {'detail'} for response in refused)
    assert set(refused_openai.json()) == {'error'}
    assert set(refused_openai.json()['error']) == {'message', 'type', 'param', 'code'}
    assert gateway.post(path, json=body).status_code == 200


def test_an_unfinished_request_body_takes_no_place(gateway, runtime, monkeypatch):
    monkeypatch.setattr(settings, 'chat_max_concurrent', 1)
    runtime.release.set()

    async def run() -> int:
        waiting, never = asyncio.Event(), asyncio.Event()

        async def receive() -> dict:
            if not waiting.is_set():
                waiting.set()
                return {'type': 'http.request', 'body': b'{', 'more_body': True}
            await never.wait()
            return {'type': 'http.disconnect'}

        async def send(_message: dict) -> None:
            pass

        scope = {
            'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'}, 'http_version': '1.1', 'method': 'POST',
            'scheme': 'http', 'path': '/v1/chat', 'raw_path': b'/v1/chat', 'query_string': b'', 'root_path': '',
            'headers': [(b'host', b'testserver'), (b'content-type', b'application/json')],
            'client': ('127.0.0.1', 50000), 'server': ('testserver', 80),
        }
        unfinished = asyncio.create_task(app(scope, receive, send))
        await waiting.wait()
        response = await asyncio.to_thread(gateway.post, '/v1/chat', json=CHAT)
        never.set()
        await unfinished
        return response.status_code

    assert asyncio.run(run()) == 200


def test_other_routes_keep_their_threads(gateway):
    async def threads() -> float:
        return anyio.to_thread.current_default_thread_limiter().total_tokens

    assert gateway.portal.call(threads) == LIMIT + 40


def test_the_limit_is_configurable_and_at_least_one(monkeypatch):
    monkeypatch.delenv('CHAT_MAX_CONCURRENT', raising=False)
    assert Settings(_env_file=None).chat_max_concurrent == 64
    monkeypatch.setenv('CHAT_MAX_CONCURRENT', '3')
    assert Settings(_env_file=None).chat_max_concurrent == 3
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chat_max_concurrent=0)
