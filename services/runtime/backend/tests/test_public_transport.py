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
    ('64:ff9b::a00:1',), ('64:ff9b::a9fe:a9fe',), ('fec0::1',), ('::10.0.0.1',), ('240.0.0.1',), ('ff0e::1',),
])
def test_refuses_non_public_addresses(monkeypatch, addresses):
    _resolve(monkeypatch, *addresses)
    seen: list[httpx.Request] = []
    with pytest.raises(AddressNotAllowed):
        _client(seen).post('https://llm.example.com/v1/chat/completions', json={})
    assert seen == []


@pytest.mark.parametrize('address', ['2606:2800:220:1::1', '64:ff9b::808:808', '::ffff:8.8.8.8'])
def test_reaches_public_addresses_over_ipv6_and_nat64(monkeypatch, address):
    _resolve(monkeypatch, address)
    seen: list[httpx.Request] = []
    assert _client(seen).get('https://llm.example.com/').status_code == 200
    assert len(seen) == 1


def test_refuses_plain_http(monkeypatch):
    _resolve(monkeypatch, '93.184.216.34')
    with pytest.raises(AddressNotAllowed):
        _client([]).get('http://llm.example.com/')


@pytest.mark.parametrize(('chunks', 'headers'), [
    ([b'x' * 600] * 3, {}),  # too large
    ([b'{', b'}'], {'content-encoding': 'gzip'}),
    ('trickle', {}),
])
def test_an_owners_endpoint_cannot_hold_or_flood_a_turn(monkeypatch, chunks, headers):
    import asyncio
    import time

    from app.services import llm

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for chunk in chunks if chunks != 'trickle' else [b' '] * 100:
                await asyncio.sleep(0.02 if chunks == 'trickle' else 0)
                yield chunk

    seen = []

    async def handle(_self, request):
        seen.append(request.headers['accept-encoding'])
        return httpx.Response(200, headers=headers, stream=Body())

    _resolve(monkeypatch, '93.184.216.34')
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)
    monkeypatch.setattr(llm, '_OWNER_MAX_BYTES', 1000)
    monkeypatch.setattr(llm, '_OWNER_STREAM_MAX_BYTES', 1000)
    monkeypatch.setattr(llm, '_OWNER_STREAM_SECONDS', 0.1)
    provider = llm.OpenAICompatibleLLM(
        base_url='https://llm.example.com', model='m', api_key='k', timeout=0.1, public_only=True,
    )
    started = time.monotonic()
    with pytest.raises(llm.LLMError):
        provider.chat([{'role': 'user', 'content': 'x'}])
    with pytest.raises(llm.LLMError):
        list(provider.chat_stream([{'role': 'user', 'content': 'x'}]))
    assert time.monotonic() - started < 1.5 and seen == ['identity', 'identity']
