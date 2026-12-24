"""A knowledge space's own LLM endpoint never holds a turn's thread longer than the limit."""

import json
import socket
import threading
import time

import httpx
import pytest

from app.core import public_transport
from app.services import llm
from app.services.llm import LLMError, OpenAICompatibleLLM

MESSAGES = [{'role': 'user', 'content': 'x'}]
_DELTA = b'data: {"choices":[{"delta":{"content":"Hallo"}}]}\n\n'
_STREAM_HEAD = b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n%s\r\n' % (len(_DELTA), _DELTA)


class _Endpoint:
    """A local server that sends `first` and then `again` every 20 ms, or nothing more without `again`."""

    def __init__(self, first: bytes, again: bytes = b'', *, close: bool = False) -> None:
        self._first, self._again, self._close = first, again, close
        self._server = socket.create_server(('127.0.0.1', 0))
        self.port = self._server.getsockname()[1]
        self.requests: list[bytes] = []
        self.released = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._answer, args=(connection,), daemon=True).start()

    def _answer(self, connection: socket.socket) -> None:
        with connection:
            try:
                self.requests.append(connection.recv(65536))
                connection.sendall(self._first)
                if self._close:
                    return
                connection.settimeout(0.02)
                while True:
                    try:
                        if not connection.recv(65536):
                            break
                    except TimeoutError:
                        connection.sendall(self._again)
            except OSError:
                pass
            self.released.set()

    def close(self) -> None:
        self._server.close()


@pytest.fixture
def endpoint(monkeypatch):
    started: list[_Endpoint] = []

    def start(first: bytes, again: bytes = b'', *, scheme: str = 'http', close: bool = False) -> _Endpoint:
        server = _Endpoint(first, again, close=close)
        started.append(server)

        def pin(request: httpx.Request) -> None:
            request.url = request.url.copy_with(scheme=scheme, host='127.0.0.1', port=server.port)

        monkeypatch.setattr(llm, 'pin_public_address', pin)
        return server

    yield start
    for server in started:
        server.close()


@pytest.fixture
def stuck_dns(monkeypatch):
    release = threading.Event()

    def getaddrinfo(*args, **kwargs):
        release.wait(20)
        raise socket.gaierror('no answer')

    monkeypatch.setattr(public_transport.socket, 'getaddrinfo', getaddrinfo)
    yield
    release.set()


def _provider(timeout: float) -> OpenAICompatibleLLM:
    return OpenAICompatibleLLM(
        base_url='https://llm.example.com', model='m', api_key='k', timeout=timeout, public_only=True,
    )


_CALLS = {
    'chat': lambda provider: provider.chat(MESSAGES),
    'chat_with_tools': lambda provider: provider.chat_with_tools(MESSAGES, []),
    'chat_stream': lambda provider: list(provider.chat_stream(MESSAGES)),
}


def _run(call) -> tuple[threading.Thread, list]:
    outcome: list = []

    def run() -> None:
        try:
            outcome.append(call())
        except Exception as exc:  # noqa: BLE001 -- checked by the test
            outcome.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def _assert_ends_at_the_limit(call: str) -> LLMError:
    started = time.monotonic()
    thread, outcome = _run(lambda: _CALLS[call](_provider(0.4)))
    thread.join(3)
    assert not thread.is_alive()
    assert time.monotonic() - started < 2
    assert isinstance(outcome[0], LLMError)
    return outcome[0]


@pytest.mark.parametrize('call', _CALLS)
@pytest.mark.parametrize(('first', 'again', 'scheme'), [
    (b'HTTP/1.1 200 OK\r\n', b'X-Wait: 1\r\n', 'http'),
    (b'', b'HTTP/1.1 102 Processing\r\n\r\n', 'http'),
    (b'', b'', 'http'),
    (b'', b'', 'https'),
])
def test_the_limit_covers_everything_before_the_body(endpoint, call, first, again, scheme):
    server = endpoint(first, again, scheme=scheme)
    assert _assert_ends_at_the_limit(call).transient is True
    assert server.released.wait(2)
    assert len(server.requests) == 1


@pytest.mark.parametrize('call', _CALLS)
def test_the_limit_covers_the_name_lookup(stuck_dns, call):
    assert _assert_ends_at_the_limit(call).transient is True


@pytest.mark.parametrize('call', _CALLS)
@pytest.mark.parametrize(('first', 'again'), [
    (b'HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n', b' '),
    (b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n', b'0'),
])
def test_the_limit_covers_a_body_that_never_ends(endpoint, monkeypatch, call, first, again):
    monkeypatch.setattr(llm, '_OWNER_STREAM_SECONDS', 0.4)
    server = endpoint(first, again)
    _assert_ends_at_the_limit(call)
    assert server.released.wait(2)


@pytest.mark.parametrize(('first', 'again'), [
    (b'', b''),
    (b'HTTP/1.1 200 OK\r\n', b'X-Wait: 1\r\n'),
    (_STREAM_HEAD, b''),
])
def test_a_cancelled_stream_releases_its_thread(endpoint, first, again):
    server = endpoint(first, again)
    cancel = threading.Event()
    thread, outcome = _run(lambda: list(_provider(30).chat_stream(MESSAGES, cancel=cancel)))
    thread.join(0.4)
    assert thread.is_alive() and server.requests
    cancel.set()
    thread.join(2)
    assert not thread.is_alive()
    assert outcome == [['Hallo'] if first == _STREAM_HEAD else []]
    assert server.released.wait(2)


def test_a_cancelled_stream_does_not_wait_for_the_name_lookup(stuck_dns):
    cancel = threading.Event()
    thread, outcome = _run(lambda: list(_provider(30).chat_stream(MESSAGES, cancel=cancel)))
    thread.join(0.3)
    cancel.set()
    thread.join(2)
    assert not thread.is_alive()
    assert outcome == [[]]


def test_an_answer_within_the_limit_arrives_complete(endpoint):
    body = json.dumps({'choices': [{'message': {'content': 'Hallo'}}], 'model': 'm'}).encode()
    server = endpoint(b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s' % (len(body), body))
    assert _provider(5).chat(MESSAGES).content == 'Hallo'
    assert b'Host: llm.example.com' in server.requests[0]
    assert server.released.wait(2)
    endpoint(_STREAM_HEAD + b'e\r\ndata: [DONE]\n\n\r\n0\r\n\r\n')
    assert list(_provider(5).chat_stream(MESSAGES)) == ['Hallo']


def test_a_dropped_connection_is_still_retried(endpoint, monkeypatch):
    monkeypatch.setattr(llm, '_RETRY_BACKOFF_SECONDS', (0.0,))
    server = endpoint(b'', close=True)
    with pytest.raises(LLMError) as raised:
        _provider(5).chat(MESSAGES)
    assert raised.value.transient is True
    assert len(server.requests) == 3
