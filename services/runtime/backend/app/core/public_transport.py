"""HTTP transport that only reaches public addresses (ADR 0011 §6).

The LLM address of a knowledge space is entered by its owner, not by an
admin. It must not turn this service into a way into the cluster network:
every connection resolves the host here, refuses any non-public address and
connects to exactly the checked one (no second lookup a rebinding DNS server
could answer differently). Host header and TLS verification keep the original
name; httpx follows no redirects by default. Same copy in Weave-Knowledge.
"""

import ipaddress
import socket

import httpx


class AddressNotAllowed(httpx.ConnectError):
    """A connection error for callers: the host is unusable, nothing was sent."""


# NAT64: the gateway connects to the IPv4 address in the last 32 bits.
_NAT64 = ipaddress.ip_network('64:ff9b::/96')


def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        elif address in _NAT64:
            address = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    # is_global alone lets reserved ranges (IPv4-compatible ::a.b.c.d) and
    # the old site-local fec0::/10 pass.
    return address.is_global and not (
        address.is_multicast or address.is_reserved or getattr(address, 'is_site_local', False)
    )


def _public_address(host: str, port: int) -> str:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise AddressNotAllowed('host could not be resolved') from exc
    addresses = [ipaddress.ip_address(info[4][0].split('%')[0]) for info in infos]
    for address in addresses:
        # One non-public answer is enough to refuse: a mixed answer is how a
        # host would smuggle an internal address past a "pick the first" check.
        if not _is_public(address):
            raise AddressNotAllowed('host is not a public address')
    if not addresses:
        raise AddressNotAllowed('host could not be resolved')
    return str(addresses[0])


def pin_public_address(request: httpx.Request) -> None:
    """Point `request` at the checked address of its host, or raise."""
    if request.url.scheme != 'https':
        raise AddressNotAllowed('only https is allowed')
    host = request.url.host
    address = _public_address(host, request.url.port or 443)
    # The Host header was set from the original URL when the request was built.
    request.url = request.url.copy_with(host=address)
    request.extensions = {**request.extensions, 'sni_hostname': host}


class PublicOnlyTransport(httpx.BaseTransport):
    def __init__(self, inner: httpx.BaseTransport | None = None) -> None:
        self._inner = inner or httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        pin_public_address(request)
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()
