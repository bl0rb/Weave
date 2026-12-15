"""app/core/public_transport.py: owner-entered LLM addresses stay outside the cluster."""

import httpx
import pytest

from app.core import public_transport
from app.core.public_transport import AddressNotAllowed, PublicOnlyTransport


def _resolve(monkeypatch, *addresses):
    monkeypatch.setattr(
        public_transport.socket, 'getaddrinfo',
        lambda host, port, **_: [(2, 1, 6, '', (address, port)) for address in addresses],
    )


def _client(seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    return httpx.Client(transport=PublicOnlyTransport(httpx.MockTransport(handler)))


def test_connects_to_the_checked_address_under_the_original_name(monkeypatch):
    _resolve(monkeypatch, '93.184.216.34')
    seen: list[httpx.Request] = []
    assert _client(seen).post('https://llm.example.com/v1/chat/completions', json={}).status_code == 200
    assert seen[0].url.host == '93.184.216.34'
    assert seen[0].headers['host'] == 'llm.example.com'
    assert seen[0].extensions['sni_hostname'] == 'llm.example.com'


@pytest.mark.parametrize('addresses', [
    ('10.0.0.5',), ('127.0.0.1',), ('169.254.169.254',), ('::1',), ('::ffff:10.0.0.5',), ('93.184.216.34', '10.0.0.5'), (),
])
def test_refuses_non_public_addresses(monkeypatch, addresses):
    _resolve(monkeypatch, *addresses)
    seen: list[httpx.Request] = []
    with pytest.raises(AddressNotAllowed):
        _client(seen).post('https://llm.example.com/v1/chat/completions', json={})
    assert seen == []


def test_refuses_plain_http(monkeypatch):
    _resolve(monkeypatch, '93.184.216.34')
    with pytest.raises(AddressNotAllowed):
        _client([]).get('http://llm.example.com/')
