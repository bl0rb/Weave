"""app/services/outbound.py against real local HTTP servers: when a connection
to a provider is used again, and when it must not be."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from app.core.config import settings
from app.services import embeddings, outbound
from app.services.embeddings import EmbeddingProviderError, embed_query
from app.services.outbound import post_json_within


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self):
        super().__init__(('127.0.0.1', 0), _Handler)
        self.connections = 0
        self.seen: list[dict] = []
        # Set to 'hang_up' (no answer), 'break' (half an answer) or 'slow'.
        self.next_answer = ''
        self.url = f'http://127.0.0.1:{self.server_address[1]}'
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def get_request(self):
        self.connections += 1
        return super().get_request()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server: _Server

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.seen.append({'path': self.path, 'body': body, **{k.lower(): v for k, v in self.headers.items()}})
        answer, self.server.next_answer = self.server.next_answer, ''
        if answer == 'hang_up':
            self.close_connection = True
            return
        if answer == 'slow':
            time.sleep(0.6)
        content = json.dumps({'echo': body, 'data': [{'embedding': [1.0, 2.0]}]}).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Set-Cookie', 'sticky=abc')
        self.end_headers()
        if answer == 'break':
            self.wfile.write(content[:3])
            self.close_connection = True
            return
        try:
            self.wfile.write(content)
        except OSError:
            pass

    def log_message(self, *args):
        pass


@pytest.fixture
def start_server():
    outbound._client.cache_clear()
    servers = []

    def start() -> _Server:
        servers.append(_Server())
        return servers[-1]

    yield start
    outbound._client().close()
    outbound._client.cache_clear()
    for server in servers:
        server.shutdown()
        server.server_close()


def _post(server: _Server, value: object = 1, *, seconds: float = 5.0, key: str = 'k') -> dict:
    response = post_json_within(
        f'{server.url}/x', headers={'Authorization': f'Bearer {key}'}, json={'value': value},
        deadline=time.monotonic() + seconds,
    )
    assert response.status_code == 200
    return response.json()['echo']


def test_calls_in_a_row_share_a_connection_but_no_cookies(start_server):
    server = start_server()
    assert [_post(server, value) for value in range(5)] == [{'value': value} for value in range(5)]
    assert server.connections == 1
    assert not [request for request in server.seen if 'cookie' in request]


def test_parallel_calls_get_their_own_answers(start_server):
    server = start_server()
    with ThreadPoolExecutor(16) as pool:
        answers = list(pool.map(lambda value: _post(server, value), range(200)))
    assert answers == [{'value': value} for value in range(200)]
    assert server.connections < 200


def test_a_kept_connection_the_provider_closes_is_no_failure(start_server):
    """Closed exactly while the next request is on its way: the one case that
    cannot be noticed before."""
    server = start_server()
    _post(server)
    server.next_answer = 'hang_up'
    assert _post(server, 'again') == {'value': 'again'}
    assert [request['body']['value'] for request in server.seen] == [1, 'again', 'again']


def test_a_connection_closed_while_unused_is_replaced(start_server):
    server = start_server()
    _Handler.timeout = 0.2  # the server ends an idle connection after this
    try:
        _post(server)
        time.sleep(0.5)
        _post(server)
    finally:
        _Handler.timeout = None
    assert server.connections == 2
    assert len(server.seen) == 2


def test_a_provider_that_hangs_up_on_a_new_connection_is_not_asked_twice(start_server):
    server = start_server()
    server.next_answer = 'hang_up'
    with pytest.raises(httpx.RemoteProtocolError):
        _post(server)
    assert len(server.seen) == 1


def test_a_broken_answer_is_a_failure_and_its_connection_is_not_used_again(start_server):
    server = start_server()
    _post(server)
    server.next_answer = 'break'
    with pytest.raises(httpx.RemoteProtocolError):
        _post(server, 2)
    assert _post(server, 3) == {'value': 3}
    assert len(server.seen) == 3
    assert server.connections == 2


def test_the_next_call_never_reads_the_late_answer_of_the_one_before(start_server):
    server = start_server()
    _post(server)
    server.next_answer = 'slow'
    with pytest.raises(httpx.TimeoutException):
        _post(server, 'late', seconds=0.2)
    assert _post(server, 'next') == {'value': 'next'}
    assert len(server.seen) == 3


def test_a_changed_provider_configuration_counts_with_the_next_call(start_server, monkeypatch):
    old, new = start_server(), start_server()
    monkeypatch.setattr(settings, 'embedding_provider', 'openai')
    monkeypatch.setattr(settings, 'embedding_dimension', 2)
    monkeypatch.setattr(settings, 'embedding_query_cache_size', 0)
    monkeypatch.setattr(settings, 'embedding_base_url', old.url)
    monkeypatch.setattr(settings, 'embedding_api_key', 'old-key')
    embed_query('a')
    monkeypatch.setattr(settings, 'embedding_api_key', 'rotated-key')
    embed_query('b')
    monkeypatch.setattr(settings, 'embedding_base_url', new.url)
    monkeypatch.setattr(settings, 'embedding_api_key', 'new-key')
    embed_query('c')
    assert [request['authorization'] for request in old.seen] == ['Bearer old-key', 'Bearer rotated-key']
    assert [request['authorization'] for request in new.seen] == ['Bearer new-key']


def test_a_provider_that_is_gone_is_still_a_failure(start_server, monkeypatch):
    server = start_server()
    monkeypatch.setattr(settings, 'embedding_provider', 'openai')
    monkeypatch.setattr(settings, 'embedding_dimension', 2)
    monkeypatch.setattr(settings, 'embedding_base_url', server.url)
    monkeypatch.setattr(settings, 'embedding_api_key', 'k')
    monkeypatch.setattr(embeddings, '_RETRY_BACKOFF_SECONDS', 0.0)
    embed_query('a')
    server.shutdown()
    server.server_close()
    server.next_answer = 'hang_up'
    with pytest.raises(EmbeddingProviderError):
        embed_query('b')
