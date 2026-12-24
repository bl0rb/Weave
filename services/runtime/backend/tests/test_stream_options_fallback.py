import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import httpx
import pytest

from app.core.config import settings
from app.services import llm as llm_service
from app.services.llm import (
    LLMError,
    LLMStreamResult,
    LLMUsage,
    OpenAICompatibleLLM,
    counting_turn_usage,
    iter_chat_stream,
)
from tests.test_llm import _FakeStreamCtx, _FakeStreamResponse, _provider

_MESSAGES = [{'role': 'user', 'content': 'hi'}]
_USAGE = {'prompt_tokens': 12, 'completion_tokens': 4}

Answer = Callable[[dict], object]


@pytest.fixture(autouse=True)
def _fresh_process_state(monkeypatch):
    monkeypatch.setattr(llm_service, '_streams_without_options', set())
    monkeypatch.setattr('app.services.llm.time.sleep', lambda seconds: None)


def _ok(payload: dict) -> _FakeStreamResponse:
    lines = [
        f'data: {json.dumps({"model": "served", "choices": [{"delta": {"content": "Hal"}}]})}',
        f'data: {json.dumps({"model": "served", "choices": [{"delta": {"content": "lo"}}]})}',
    ]
    if 'stream_options' in payload:
        lines.append(f'data: {json.dumps({"model": "served", "choices": [], "usage": _USAGE})}')
    return _FakeStreamResponse(200, [*lines, 'data: [DONE]'])


class _Server:
    def __init__(self, answer: Answer) -> None:
        self.answer = answer
        self.requests: list[tuple[str, dict]] = []

    def __call__(self, method: str, url: str, *, json: dict, **_kwargs) -> _FakeStreamCtx:
        self.requests.append((url, dict(json)))
        answer = self.answer(json)
        if isinstance(answer, Exception):
            raise answer
        return _FakeStreamCtx(answer)

    @property
    def asked_for_usage(self) -> list[bool]:
        return ['stream_options' in payload for _url, payload in self.requests]


def _strict(status_code: int = 422) -> Answer:
    def answer(payload: dict) -> _FakeStreamResponse:
        if 'stream_options' in payload:
            return _FakeStreamResponse(status_code, text='extra fields not permitted: stream_options')
        return _ok(payload)

    return answer


def _in_order(*answers: object) -> Answer:
    remaining = iter(answers)

    def answer(payload: dict) -> object:
        current = next(remaining)
        return _ok(payload) if current == 'ok' else current

    return answer


def _turn(server: _Server, **provider_overrides) -> tuple[str, LLMStreamResult, LLMUsage | None]:
    result = LLMStreamResult()
    with patch('app.services.llm.httpx.stream', side_effect=server), counting_turn_usage() as usage:
        text = ''.join(iter_chat_stream(_provider(**provider_overrides), _MESSAGES, result=result))
    return text, result, usage.totals()


@pytest.mark.parametrize('status_code', [400, 422])
def test_a_server_that_rejects_stream_options_still_streams_without_usage(status_code):
    server = _Server(_strict(status_code))
    text, result, totals = _turn(server, max_attempts=1)
    assert text == 'Hallo'
    assert server.asked_for_usage == [True, False]
    assert server.requests[1][1] == {
        key: value for key, value in server.requests[0][1].items() if key != 'stream_options'
    }
    assert result.usage is None
    assert result.model == 'served'
    assert totals is None


def test_the_next_turn_skips_stream_options_for_the_same_endpoint_and_model():
    server = _Server(_strict())
    assert [_turn(server)[0] for _turn_number in range(2)] == ['Hallo', 'Hallo']
    assert server.asked_for_usage == [True, False, False]


@pytest.mark.parametrize('other', [{'base_url': 'https://other.example.com'}, {'model': 'other-model'}])
def test_other_endpoints_and_models_keep_reporting_usage(other):
    _turn(_Server(_strict()))
    server = _Server(_ok)
    text, result, totals = _turn(server, **other)
    assert text == 'Hallo'
    assert server.asked_for_usage == [True]
    assert result.usage == totals == LLMUsage(prompt_tokens=12, completion_tokens=4)


@pytest.mark.parametrize('status_code', [400, 422])
def test_a_rejection_with_another_cause_is_repeated_once_and_not_remembered(status_code):
    rejecting = _Server(lambda payload: _FakeStreamResponse(status_code, text='context too long'))
    with pytest.raises(LLMError, match=f'returned HTTP {status_code}$') as raised:
        _turn(rejecting, max_attempts=3)
    assert raised.value.status_code == status_code
    assert raised.value.transient is False
    assert rejecting.asked_for_usage == [True, False]

    healthy = _Server(_ok)
    _text, result, _totals = _turn(healthy)
    assert healthy.asked_for_usage == [True]
    assert result.usage == LLMUsage(prompt_tokens=12, completion_tokens=4)


@pytest.mark.parametrize('status_code', [401, 403, 404, 413])
def test_other_client_errors_are_not_repeated(status_code):
    server = _Server(lambda payload: _FakeStreamResponse(status_code, text='no'))
    with pytest.raises(LLMError):
        _turn(server, max_attempts=3)
    assert server.asked_for_usage == [True]


@pytest.mark.parametrize('failure', [_FakeStreamResponse(503, text='busy'), httpx.ConnectError('refused')])
def test_the_repeat_uses_up_no_retry_attempt(failure):
    server = _Server(_in_order(_FakeStreamResponse(422, text='no'), failure, 'ok'))
    assert _turn(server, max_attempts=2)[0] == 'Hallo'
    assert server.asked_for_usage == [True, False, False]


def test_a_repeat_that_never_succeeds_is_not_remembered():
    failing = _Server(_in_order(_FakeStreamResponse(422, text='no'), _FakeStreamResponse(503, text='busy')))
    with pytest.raises(LLMError) as raised:
        _turn(failing, max_attempts=1)
    assert raised.value.transient is True
    server = _Server(_ok)
    _turn(server)
    assert server.asked_for_usage == [True]


def test_a_rejection_without_stream_options_is_not_repeated(monkeypatch):
    monkeypatch.setattr(settings, 'llm_stream_include_usage', False)
    server = _Server(lambda payload: _FakeStreamResponse(422, text='no'))
    with pytest.raises(LLMError):
        _turn(server, max_attempts=3)
    assert server.asked_for_usage == [False]


def test_a_cancelled_turn_sends_no_repeat():
    cancel = threading.Event()

    def reject_and_cancel(payload: dict) -> _FakeStreamResponse:
        cancel.set()
        return _FakeStreamResponse(422, text='no')

    server = _Server(reject_and_cancel)
    with patch('app.services.llm.httpx.stream', side_effect=server):
        assert list(iter_chat_stream(_provider(), _MESSAGES, cancel=cancel)) == []
    assert server.asked_for_usage == [True]


def test_streaming_works_over_http_against_a_server_that_validates_strictly():
    received: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            received.append(payload)
            rejected = 'stream_options' in payload
            body = b'{"detail":"extra_forbidden"}' if rejected else '\n\n'.join(_ok(payload).iter_lines()).encode()
            self.send_response(422 if rejected else 200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        provider = OpenAICompatibleLLM(
            base_url=f'http://127.0.0.1:{server.server_port}', api_key='test', model='m', max_attempts=1,
        )
        assert ''.join(iter_chat_stream(provider, _MESSAGES)) == 'Hallo'
        assert ''.join(iter_chat_stream(provider, _MESSAGES)) == 'Hallo'
    finally:
        server.shutdown()
        server.server_close()
    assert ['stream_options' in payload for payload in received] == [True, False, False]
