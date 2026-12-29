import threading
import time
from concurrent.futures import ThreadPoolExecutor

import anyio.to_thread
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.main import app
from app.schemas.chat import ChatStreamDeltaEvent, ChatStreamDoneEvent
from app.services import chat as chat_service
from tests.conftest import AUTH_HEADERS

LIMIT = 2
CHAT = {'bot_id': 'general-assistant', 'message': 'Hallo!'}


class _Turns:
    def __init__(self) -> None:
        self.running = threading.Semaphore(0)
        self.release = threading.Event()

    def chat(self, _request):
        self.running.release()
        assert self.release.wait(20)
        return self.answer

    def chat_stream(self, _request):
        def events():
            yield ChatStreamDeltaEvent(text='Ant')
            self.running.release()
            assert self.release.wait(20)
            yield ChatStreamDoneEvent()

        return events()


@pytest.fixture
def turns(monkeypatch):
    fake = _Turns()
    with TestClient(app, headers=AUTH_HEADERS) as warm:
        fake.answer = warm.post('/internal/chat', json=CHAT).json()
    monkeypatch.setattr(settings, 'runtime_chat_max_concurrent', LIMIT)
    monkeypatch.setattr(chat_service, 'handle_chat', fake.chat)
    monkeypatch.setattr(chat_service, 'handle_chat_stream', fake.chat_stream)
    yield fake
    fake.release.set()


@pytest.fixture
def runtime(turns):
    with TestClient(app, headers=AUTH_HEADERS) as runtime:
        yield runtime


@pytest.mark.parametrize('path', ['/internal/chat', '/internal/chat/stream'])
def test_running_chats_leave_health_alone_and_further_chats_get_503(runtime, turns, path):
    async def only_threads_for_the_chats() -> None:
        anyio.to_thread.current_default_thread_limiter().total_tokens = LIMIT

    runtime.portal.call(only_threads_for_the_chats)
    with ThreadPoolExecutor(LIMIT + 1) as pool:
        try:
            running = [pool.submit(runtime.post, path, json=CHAT) for _ in range(LIMIT)]
            for _ in running:
                assert turns.running.acquire(timeout=10)

            started = time.monotonic()
            assert pool.submit(runtime.get, '/health').result(timeout=5).status_code == 200
            assert time.monotonic() - started < 1

            refused = [runtime.post(path, json=CHAT) for path in ('/internal/chat', '/internal/chat/stream')]
        finally:
            turns.release.set()
        assert [response.result().status_code for response in running] == [200] * LIMIT

    for response in refused:
        assert response.status_code == 503
        assert int(response.headers['Retry-After']) > 0
        assert set(response.json()) == {'detail'}
    assert runtime.post(path, json=CHAT).status_code == 200


def test_other_routes_keep_their_threads(runtime):
    async def threads() -> float:
        return anyio.to_thread.current_default_thread_limiter().total_tokens

    assert runtime.portal.call(threads) == LIMIT + 40


def test_the_limit_is_configurable_and_at_least_one(monkeypatch):
    monkeypatch.delenv('RUNTIME_CHAT_MAX_CONCURRENT', raising=False)
    assert Settings(_env_file=None).runtime_chat_max_concurrent == 256
    monkeypatch.setenv('RUNTIME_CHAT_MAX_CONCURRENT', '3')
    assert Settings(_env_file=None).runtime_chat_max_concurrent == 3
    with pytest.raises(ValidationError):
        Settings(_env_file=None, runtime_chat_max_concurrent=0)
