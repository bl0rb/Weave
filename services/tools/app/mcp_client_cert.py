"""Client certificate forwarded by a trusted edge proxy (mTLS on /mcp).

TLS never ends in this process (uvicorn does not expose the peer
certificate to the app). An edge proxy -- ingress-nginx, Traefik, Caddy or
the operator's own nginx -- requests the client certificate during the TLS
handshake, which proves that the client holds the private key, and
forwards the certificate in `settings.mcp_client_cert_header`.

This middleware trusts that header ONLY when the immediate TCP peer is one
of `settings.mcp_client_cert_trusted_proxies` and, if configured, the
request carries the shared `X-Weave-Proxy-Secret`. In every other case the
header is dropped. The proxy must therefore ALWAYS overwrite the header,
even with an empty value when the client sent no certificate; see
docs/betrieb.md. The certificate's SHA-256 fingerprint is computed here
(stdlib only) and stored in scope['state']['weave_client_cert_fingerprint'];
Weave-Ingest matches it against the certificate selected for the
connection. A fingerprint the caller sends itself is never used.

Run the MCP uvicorn with --no-proxy-headers: otherwise FORWARDED_ALLOW_IPS
would let X-Forwarded-For rewrite scope['client'], the peer this check
relies on.
"""

from __future__ import annotations

import base64
import binascii
import functools
import hashlib
import hmac
import ipaddress
import logging
import re
from urllib.parse import unquote

from app.core.config import settings

logger = logging.getLogger(__name__)

STATE_KEY = 'weave_client_cert_fingerprint'
PROXY_SECRET_HEADER = b'x-weave-proxy-secret'

# A forwarded certificate is a few KiB; anything far larger is not one.
_MAX_HEADER_BYTES = 16 * 1024
_PEM_RE = re.compile(r'-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----', re.DOTALL)


@functools.lru_cache(maxsize=8)
def _networks(entries: tuple[str, ...]) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    return tuple(ipaddress.ip_network(entry, strict=False) for entry in entries)


def _is_trusted_peer(client: tuple[str, int] | list | None) -> bool:
    if not client or not settings.mcp_client_cert_trusted_proxies:
        return False
    try:
        address = ipaddress.ip_address(client[0])
    except (ValueError, TypeError):
        return False
    return any(address in network for network in _networks(tuple(settings.mcp_client_cert_trusted_proxies)))


def _der_length_matches(der: bytes) -> bool:
    """The outer DER SEQUENCE header must describe exactly `der` -- a cheap
    plausibility check (this service parses no X.509; Ingest compares the
    fingerprint against a certificate it did parse)."""
    if len(der) < 2 or der[0] != 0x30:
        return False
    first = der[1]
    if first < 0x80:
        return 2 + first == len(der)
    count = first & 0x7F
    if count == 0 or count > 4 or len(der) < 2 + count:
        return False
    return 2 + count + int.from_bytes(der[2:2 + count], 'big') == len(der)


def certificate_der(value: str) -> bytes | None:
    """DER bytes of the forwarded leaf certificate, or None.

    Accepts the common proxy encodings: URL-escaped PEM (nginx
    $ssl_client_escaped_cert), plain PEM, PEM body without the BEGIN/END
    lines (Traefik pem=true) and base64 DER (Caddy, Traefik). A
    comma-separated chain uses its first element, the leaf.
    """
    text = unquote(value.strip())
    if not text:
        return None
    match = _PEM_RE.search(text)
    body = match.group(1) if match else text.split(',', 1)[0]
    try:
        der = base64.b64decode(''.join(body.split()), validate=True)
    except (binascii.Error, ValueError):
        return None
    return der if _der_length_matches(der) else None


def certificate_fingerprint(value: str) -> str | None:
    der = certificate_der(value)
    return hashlib.sha256(der).hexdigest() if der is not None else None


class MCPClientCertMiddleware:
    """Pure ASGI: resolves the forwarded certificate before any auth runs
    (it is added last in app/mcp_server.py, so it is the outermost layer)
    and strips both proxy headers so nothing further down can read them."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        cert_header = settings.mcp_client_cert_header.encode('latin-1')
        cert_values: list[bytes] = []
        proxy_secrets: list[bytes] = []
        kept: list[tuple[bytes, bytes]] = []
        for name, value in scope.get('headers', []):
            lowered = name.lower()
            if lowered == cert_header:
                cert_values.append(value)
            elif lowered == PROXY_SECRET_HEADER:
                proxy_secrets.append(value)
            else:
                kept.append((name, value))

        fingerprint = None
        if cert_values and self._from_trusted_proxy(scope, proxy_secrets):
            fingerprint = self._fingerprint(cert_values)

        scope = dict(scope)
        scope['headers'] = kept
        state = dict(scope.get('state') or {})
        state[STATE_KEY] = fingerprint
        scope['state'] = state
        await self.app(scope, receive, send)

    @staticmethod
    def _from_trusted_proxy(scope, proxy_secrets: list[bytes]) -> bool:
        if not _is_trusted_peer(scope.get('client')):
            return False
        expected = settings.mcp_client_cert_proxy_secret
        if not expected:
            return True
        return len(proxy_secrets) == 1 and hmac.compare_digest(proxy_secrets[0], expected.encode())

    @staticmethod
    def _fingerprint(values: list[bytes]) -> str | None:
        # A duplicated header is never a proxy that overwrote it.
        if len(values) != 1 or len(values[0]) > _MAX_HEADER_BYTES:
            logger.warning('forwarded client certificate header rejected (duplicate or oversized)')
            return None
        raw = values[0].decode('latin-1').strip()
        if not raw:
            return None  # the proxy saw no client certificate
        fingerprint = certificate_fingerprint(raw)
        if fingerprint is None:
            logger.warning('forwarded client certificate could not be parsed; ignoring it')
        return fingerprint
