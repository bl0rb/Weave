"""app/services/http_client.py against a real local HTTP server, and who uses it."""

import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from app.api import portal_artifacts
from app.core.config import settings
from app.services import ingest_identity, retrieval_client, technical_identity
from app.services.http_client import _build, shared_client


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self):
        super().__init__(('127.0.0.1', 0), _Handler)
        self.connections = 0
        self.seen: list[dict[str, str]] = []
        self.break_next = False
        self.url = f'http://127.0.0.1:{self.server_address[1]}'
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def get_request(self):
        self.connections += 1
        return super().get_request()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server: _Server

    def do_GET(self):
        self.server.seen.append({name.lower(): value for name, value in self.headers.items()})
        content = self.path.encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Set-Cookie', 'weave_session=someone')
        self.end_headers()
        if self.server.break_next:
            self.server.break_next = False
            self.wfile.write(content[:1])
            self.close_connection = True
            return
        self.wfile.write(content)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    running = _Server()
    yield running
    running.shutdown()
    running.server_close()


def _get(server: _Server, path: str = '/x', token: str | None = 'a') -> str:
    with shared_client(server.url, token) as client:
        return client.get(path).text


def test_calls_in_a_row_share_a_connection_but_never_a_cookie(server):
    for number in range(5):
        assert _get(server, f'/{number}') == f'/{number}'
    assert server.connections == 1
    assert not [request for request in server.seen if 'cookie' in request]


def test_parallel_calls_get_their_own_answers(server):
    with ThreadPoolExecutor(16) as pool:
        answers = list(pool.map(lambda number: _get(server, f'/{number}'), range(200)))
    assert answers == [f'/{number}' for number in range(200)]


def test_a_broken_answer_does_not_spoil_the_next_call(server):
    _get(server)
    server.break_next = True
    with pytest.raises(httpx.RemoteProtocolError):
        _get(server, '/broken')
    assert _get(server, '/next') == '/next'


def test_a_changed_token_counts_with_the_next_call(server):
    for token in ('a', 'b', None):
        _get(server, token=token)
    assert [request.get('authorization') for request in server.seen] == ['Bearer a', 'Bearer b', None]


@pytest.mark.parametrize('module', [ingest_identity, technical_identity, portal_artifacts, retrieval_client])
def test_the_calls_of_a_search_and_of_its_images_use_shared_clients(monkeypatch, module):
    monkeypatch.setattr(settings, 'ingest_api_url', 'http://ingest.test')
    with module._client() as first, module._client() as second:
        assert first is second
    assert not first.is_closed
    monkeypatch.setattr(settings, 'ingest_service_token', 'changed')
    monkeypatch.setattr(settings, 'retrieval_api_token', 'changed')
    with module._client() as third:
        # Weave-Ingest's handoff routes get their secret with each call.
        assert (third is first) == (module is ingest_identity)
    assert _build.cache_info().currsize <= 2


def test_a_slow_weave_ingest_is_not_waited_for_long(monkeypatch):
    monkeypatch.setattr(settings, 'ingest_api_url', 'http://ingest.test')
    for configured, effective in ((10.0, 2.0), (1.0, 1.0)):
        monkeypatch.setattr(settings, 'http_read_timeout_seconds', configured)
        with technical_identity._client() as ingest_client:
            assert ingest_client.timeout.read == effective
