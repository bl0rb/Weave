"""mTLS on the MCP surface: the forwarded client certificate
(app/mcp_client_cert.py) is honoured only from a trusted proxy, its
fingerprint is computed here, and scope resolution sends it to Ingest's
technical-identity introspection (app/services/scope.py)."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from urllib.parse import quote

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from httpx2 import ASGITransport, AsyncClient
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.mcp_auth import MCPOAuthMiddleware, mcp_transport_security
from app.mcp_client_cert import MCPClientCertMiddleware, certificate_fingerprint
from app.mcp_server import list_collections, mcp_app, search
from tests.conftest import TOOLS_API_TOKEN, client as rest_client, fake_response

PROXY = ('10.0.0.5', 40000)
OUTSIDER = ('192.0.2.7', 40000)
SECRET = 'p' * 40


def _certificate() -> tuple[str, bytes, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'mcp-agent')])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    return (
        cert.public_bytes(serialization.Encoding.PEM).decode(),
        cert.public_bytes(serialization.Encoding.DER),
        cert.fingerprint(hashes.SHA256()).hex(),
    )


PEM, DER, FINGERPRINT = _certificate()
COLLECTIONS = [{'slug': 'handbuch', 'name': 'Handbuch', 'description': None, 'public': True}]
MTLS_ACTIVE = {
    'active': True, 'identity_id': 'ti-1', 'name': 'agent', 'allowed_collections': ['handbuch'], 'auth_mode': 'mtls',
}


@pytest.fixture(autouse=True)
def _trusted_proxy(monkeypatch):
    monkeypatch.setattr(settings, 'mcp_client_cert_trusted_proxies', ['10.0.0.0/24'])
    monkeypatch.setattr(settings, 'mcp_client_cert_header', 'ssl-client-cert')
    monkeypatch.setattr(settings, 'mcp_client_cert_proxy_secret', '')


# --- certificate parsing ----------------------------------------------------

@pytest.mark.parametrize('encoding', ['escaped_pem', 'plain_pem', 'pem_body', 'base64_der', 'chain'])
def test_fingerprint_from_every_common_proxy_encoding(encoding):
    body = ''.join(PEM.splitlines()[1:-1])
    value = {
        'escaped_pem': quote(PEM, safe=''),
        'plain_pem': PEM.replace('\n', ' '),
        'pem_body': quote(body, safe=''),
        'base64_der': base64.b64encode(DER).decode(),
        'chain': base64.b64encode(DER).decode() + ',' + base64.b64encode(b'0\x03\x02\x01\x00').decode(),
    }[encoding]
    assert certificate_fingerprint(value) == FINGERPRINT


@pytest.mark.parametrize('value', ['', 'garbage', 'Zm9v', base64.b64encode(DER[:-5]).decode(), quote('-----BEGIN CERTIFICATE-----\n!!\n-----END CERTIFICATE-----')])
def test_unparseable_certificate_has_no_fingerprint(value):
    assert certificate_fingerprint(value) is None


# --- middleware: who may forward a certificate ------------------------------

async def _echo(scope, receive, send):
    body = json.dumps({
        'fingerprint': scope['state'].get('weave_client_cert_fingerprint'),
        'headers': sorted(name.decode() for name, _ in scope['headers']),
    }).encode()
    await send({'type': 'http.response.start', 'status': 200, 'headers': [(b'content-type', b'application/json')]})
    await send({'type': 'http.response.body', 'body': body})


def _through_middleware(headers: dict, peer=PROXY) -> dict:
    async def run():
        transport = ASGITransport(app=MCPClientCertMiddleware(_echo), client=peer)
        async with AsyncClient(transport=transport, base_url='http://weave-tools-mcp:8000') as http:
            return (await http.get('/mcp', headers=headers)).json()
    return asyncio.run(run())


def test_trusted_proxy_header_yields_fingerprint_and_is_stripped():
    result = _through_middleware({'ssl-client-cert': quote(PEM, safe=''), 'x-weave-proxy-secret': 'x'})
    assert result['fingerprint'] == FINGERPRINT
    assert 'ssl-client-cert' not in result['headers']
    assert 'x-weave-proxy-secret' not in result['headers']


def test_untrusted_peer_header_is_dropped():
    result = _through_middleware({'ssl-client-cert': quote(PEM, safe='')}, peer=OUTSIDER)
    assert result['fingerprint'] is None
    assert 'ssl-client-cert' not in result['headers']


def test_empty_trusted_list_never_honours_the_header(monkeypatch):
    monkeypatch.setattr(settings, 'mcp_client_cert_trusted_proxies', [])
    assert _through_middleware({'ssl-client-cert': quote(PEM, safe='')})['fingerprint'] is None


@pytest.mark.parametrize(('sent', 'expected'), [(None, None), ('wrong-secret', None), (SECRET, FINGERPRINT)])
def test_proxy_secret_must_match_when_configured(monkeypatch, sent, expected):
    monkeypatch.setattr(settings, 'mcp_client_cert_proxy_secret', SECRET)
    headers = {'ssl-client-cert': quote(PEM, safe='')}
    if sent is not None:
        headers['x-weave-proxy-secret'] = sent
    assert _through_middleware(headers)['fingerprint'] == expected


def test_configured_header_name_and_unparseable_or_empty_values(monkeypatch):
    monkeypatch.setattr(settings, 'mcp_client_cert_header', 'x-forwarded-tls-client-cert')
    assert _through_middleware({'ssl-client-cert': quote(PEM, safe='')})['fingerprint'] is None
    assert _through_middleware({'x-forwarded-tls-client-cert': base64.b64encode(DER).decode()})['fingerprint'] == FINGERPRINT
    assert _through_middleware({'x-forwarded-tls-client-cert': 'garbage'})['fingerprint'] is None
    assert _through_middleware({'x-forwarded-tls-client-cert': ''})['fingerprint'] is None


def test_caller_cannot_supply_a_fingerprint_itself():
    result = _through_middleware({'x-weave-client-cert-fingerprint': FINGERPRINT, 'ssl-client-cert-fingerprint': FINGERPRINT})
    assert result['fingerprint'] is None


# --- MCP surface end to end -------------------------------------------------

def _mcp_app():
    """A fresh app wired like app.mcp_server.mcp_app (a session manager's
    lifespan runs only once per instance, and test_mcp_server.py drives the
    module-level one)."""
    server = MCPServer(name='Weave mTLS test')
    server.add_tool(list_collections)
    server.add_tool(search)
    app = server.streamable_http_app(
        stateless_http=True, json_response=True, transport_security=mcp_transport_security(),
    )
    for middleware in mcp_app.user_middleware[::-1]:
        app.add_middleware(middleware.cls)
    return app


def test_client_cert_middleware_is_the_outermost_layer():
    assert [middleware.cls for middleware in mcp_app.user_middleware] == [MCPClientCertMiddleware, MCPOAuthMiddleware]


def _call_list_collections(app, headers: dict, peer=PROXY):
    async def run():
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app, client=peer)
            http = AsyncClient(transport=transport, base_url='http://localhost:8000', headers=headers)
            async with streamable_http_client('http://localhost:8000/mcp', http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await session.call_tool('list_collections', {})
    return asyncio.run(run())


def _upstreams(identity: dict):
    """Ingest's introspection answering `identity`, and Retrieval's lookup of
    its spaces. Returns the patch and the introspection calls alone."""
    introspect = Mock(return_value=fake_response(200, identity))

    def post(url, **kwargs):
        if url.endswith('/api/v1/collections/lookup'):
            return fake_response(200, COLLECTIONS)
        return introspect(url, **kwargs)

    return patch('httpx.post', side_effect=post), introspect


def test_mtls_only_connection_works_over_mcp_without_a_token():
    upstreams, introspect = _upstreams(MTLS_ACTIVE)
    with upstreams:
        result = _call_list_collections(_mcp_app(), {'ssl-client-cert': quote(PEM, safe='')})
    assert result.is_error is False
    assert result.structured_content == {'result': [{'slug': 'handbuch', 'name': 'Handbuch', 'description': None}]}
    assert introspect.call_args.kwargs['json'] == {'client_cert_fingerprint': FINGERPRINT}


def test_certificate_from_an_untrusted_peer_never_reaches_ingest():
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, MTLS_ACTIVE)) as introspect:
        result = _call_list_collections(_mcp_app(), {'ssl-client-cert': quote(PEM, safe='')}, peer=OUTSIDER)
    assert result.is_error is True
    introspect.assert_not_called()


def test_bearer_mtls_sends_token_and_fingerprint_together():
    token = 'wti_' + 'a' * 43
    active = {**MTLS_ACTIVE, 'auth_mode': 'bearer_mtls'}
    upstreams, introspect = _upstreams(active)
    with upstreams:
        result = _call_list_collections(
            _mcp_app(), {'ssl-client-cert': quote(PEM, safe=''), 'authorization': f'Bearer {token}'},
        )
    assert result.is_error is False
    assert introspect.call_args.kwargs['json'] == {'token': token, 'client_cert_fingerprint': FINGERPRINT}


def test_certificate_only_call_passes_the_oauth_challenge(monkeypatch):
    monkeypatch.setattr(settings, 'mcp_oauth_issuer', 'https://idp.example.com/realms/weave')
    monkeypatch.setattr(settings, 'mcp_oauth_resource_url', 'https://weave.example.com/mcp')
    app = _mcp_app()
    upstreams, introspect = _upstreams(MTLS_ACTIVE)
    with upstreams:
        result = _call_list_collections(app, {'ssl-client-cert': quote(PEM, safe='')})
    assert result.is_error is False
    assert introspect.call_args.kwargs['json'] == {'client_cert_fingerprint': FINGERPRINT}


def test_rest_mirror_stays_bearer_only():
    """The REST mirror has no edge proxy and never reads a client
    certificate: a bearer_mtls token arrives at Ingest without a
    fingerprint, which Ingest denies."""
    token = 'wti_' + 'b' * 43
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, {'active': False})) as introspect:
        response = rest_client.get(
            '/api/v1/tools/collections',
            headers={
                'X-Tools-Service-Token': TOOLS_API_TOKEN, 'Authorization': f'Bearer {token}',
                'ssl-client-cert': quote(PEM, safe=''),
            },
        )
    assert response.status_code == 401
    assert introspect.call_args.kwargs['json'] == {'token': token}


# --- configuration ----------------------------------------------------------

@pytest.mark.parametrize(('field', 'value'), [
    ('mcp_client_cert_trusted_proxies', ['not-an-ip']),
    ('mcp_client_cert_trusted_proxies', ['10.0.0.0/33']),
    ('mcp_client_cert_proxy_secret', 'too-short'),
    ('mcp_client_cert_header', 'bad header'),
    ('mcp_client_cert_header', 'Authorization'),
])
def test_invalid_client_cert_config_is_rejected(field, value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{field: value})


def test_valid_client_cert_config_is_accepted():
    configured = Settings(
        _env_file=None, mcp_client_cert_trusted_proxies=['10.0.0.0/8', '::1'],
        mcp_client_cert_proxy_secret=SECRET, mcp_client_cert_header='X-Forwarded-Tls-Client-Cert',
    )
    assert configured.mcp_client_cert_header == 'x-forwarded-tls-client-cert'
