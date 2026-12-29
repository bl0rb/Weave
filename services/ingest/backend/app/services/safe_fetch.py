"""SSRF-safe HTTP(S) fetcher.

Used anywhere the backend fetches a URL supplied (directly or indirectly) by
an admin/user rather than hardcoded in config: OIDC discovery + the
`POST /auth/admin/providers/{id}/test` probe today, the Confluence importer
(Phase C) later.

Threat model: an attacker-controlled or attacker-influenced URL/hostname
must not be able to make the backend issue requests to internal
infrastructure (other pods/services, the cloud metadata endpoint, redis,
postgres, etc). Two things are required to actually close that off, not
just one:

1. Reject hostnames that resolve to a private/loopback/link-local/reserved
   address -- checked here.
2. Connect to the exact IP that was validated, not re-resolve the hostname
   when opening the socket. Otherwise a DNS-rebinding attacker returns a
   public IP to the validation check and a private one moments later to the
   actual connection (TOCTOU). Every request in this module is pinned to
   the validated IP via a custom http.client connection whose `connect()`
   is overridden; the original hostname is still sent as the `Host` header
   and TLS SNI/verification target so vhost routing and certificate checks
   still work normally.

Redirects are followed manually (stdlib http.client does not follow them)
so each hop gets the same scheme + DNS + IP validation as the original
request -- a 302 to a private address is exactly as dangerous as the
original URL pointing there.

Private targets can be selectively permitted via `allowed_private_hosts`
(admin-managed, e.g. an internal Confluence for the importer). Every grant
is a `host:port` entry, evaluated for EVERY redirect hop against that hop's
hostname and effective port -- an allowlisted host that redirects to a
non-allowlisted private address (or another port of itself) is rejected at
that hop. Cloud-metadata addresses are blocked unconditionally; no allowlist
entry can override that.

Error messages name the host the caller supplied, never the resolved IP or
the socket error: they reach users through test/probe endpoints, and those
details would turn them into an internal network scanner. The details go to
the log instead.
"""

from __future__ import annotations

import http.client
import ipaddress
import logging
import socket
import ssl
import string
import time
from dataclasses import dataclass
from urllib.parse import quote, urljoin, urlsplit

logger = logging.getLogger(__name__)

_ALLOWED_SCHEMES = {'http', 'https'}
_DEFAULT_PORTS = {'http': 80, 'https': 443}

# Caller-supplied credential headers that must never travel to a different
# origin than the one the caller addressed (see _strips_credentials).
_SENSITIVE_HEADERS = frozenset({'authorization', 'proxy-authorization', 'cookie'})

# Cloud-metadata endpoints (AWS/GCP/Azure link-local, AWS IPv6, Alibaba).
# Blocked unconditionally -- the private-host allowlist never applies here,
# even if one of these literals is added to it as an entry.
_METADATA_NETWORKS = (
    ipaddress.ip_network('169.254.169.254/32'),
    ipaddress.ip_network('fd00:ec2::254/128'),
    ipaddress.ip_network('100.100.100.200/32'),
)


# Total wall-clock budget of one safe_fetch call: connect, TLS handshake,
# request, response headers and body, across every redirect hop. `timeout`
# alone only bounds each socket operation, so a server trickling one byte
# just inside it could hold the call -- and the worker or request thread
# running it -- open indefinitely. 300 s fits the largest
# legitimate transfers (20 MiB import attachments, LLM/VL completions whose
# per-operation timeouts are capped at 300 s); interactive callers pass a
# smaller `total_timeout`.
DEFAULT_TOTAL_TIMEOUT_SECONDS = 300.0
DEFAULT_MAX_REDIRECTS = 5


class SafeFetchError(Exception):
    """Raised for anything that makes a URL unsafe or unfetchable: bad
    scheme, DNS resolution failure, a blocked/private target address, too
    many redirects, a response over the size cap, or a network error.
    `transient` marks the failures a later retry may well succeed at (DNS
    lookup or socket-level errors), as opposed to policy rejections.
    `blocked_target` marks the policy rejection of a non-public (private,
    loopback, link-local, ULA or cloud-metadata) target address, so callers
    can map it to a stable error code instead of matching message text.
    `timed_out` marks a transient failure that was a timeout (per operation
    or the total deadline): the server may have done -- and billed -- the
    work, so callers retry it more sparingly."""

    def __init__(
        self, message: str, *, transient: bool = False, blocked_target: bool = False, timed_out: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.transient = transient
        self.blocked_target = blocked_target
        self.timed_out = timed_out
        self.headers = headers or {}


@dataclass
class SafeFetchResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes
    final_url: str


def _canonical_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    # IPv4-mapped IPv6 (::ffff:10.0.0.1) must be evaluated against the
    # embedded IPv4 address, not as an opaque IPv6 address.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_metadata_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True if `ip` is a cloud-metadata address. Checked before (and
    independently of) the private-host allowlist -- there is no override."""
    ip = _canonical_ip(ip)
    # ip_network.__contains__ returns False on version mismatch, so mixing
    # the IPv4 and IPv6 networks in one loop is safe.
    return any(ip in network for network in _METADATA_NETWORKS)


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True if `ip` is anything other than an ordinary public unicast
    address: every address Python does not consider globally routable
    (loopback, link-local, private-use, unique-local, shared/CGNAT
    100.64/10, unspecified, ...), plus multicast, reserved and the
    deprecated IPv6 site-local fec0::/10, which `is_global` does not cover.
    Metadata addresses are handled separately by `_is_metadata_ip`, which
    runs first and is never allowlist-exempted.
    """
    ip = _canonical_ip(ip)
    return (
        not ip.is_global
        or ip.is_multicast
        or ip.is_reserved
        or (isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local)
    )


def parse_allowlist_entry(entry: str) -> tuple[str, int] | None:
    """Parse an allowlist entry into (hostname, port). Only `host:port`
    and `[ipv6]:port` are accepted: a grant always names one port, because
    a bare host would open every service on it. Returns None for anything
    else -- a bad entry must never widen the allowlist (configuration
    loading rejects such entries up front, app/core/config.py)."""
    entry = entry.strip().lower()
    if any(c.isspace() or c in '/?#@*\\' for c in entry):
        return None
    try:
        parts = urlsplit(f'//{entry}')
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host or not port:
        return None
    authority = f'[{host}]' if ':' in host else host
    if entry.rpartition(':')[0] != authority:
        return None
    return host, port


def _url_port(parts, scheme: str) -> int | None:
    """Effective port of a split URL; SafeFetchError (not ValueError ->
    HTTP 500) for a non-numeric or out-of-range port."""
    try:
        port = parts.port
    except ValueError as exc:
        raise SafeFetchError('URL has an invalid port') from exc
    if port == 0 or parts.netloc.endswith(':'):
        raise SafeFetchError('URL has an invalid port')
    return port if port is not None else _DEFAULT_PORTS.get(scheme)


def _credential_origin(url: str) -> tuple[str, str, int | None]:
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise SafeFetchError('invalid URL') from exc
    scheme = parts.scheme.lower()
    return scheme, (parts.hostname or '').lower(), _url_port(parts, scheme)


def _strips_credentials(
    origin: tuple[str, str, int | None], next_origin: tuple[str, str, int | None]
) -> bool:
    """True when a redirect hop to `next_origin` must not carry the caller's
    credential headers: any host change, any https->http downgrade, any port
    change. The single exception (mirroring requests/httpx semantics) is a
    clean same-host http->https upgrade on the default ports."""
    scheme, host, port = origin
    next_scheme, next_host, next_port = next_origin
    if host != next_host:
        return True
    if scheme == next_scheme and port == next_port:
        return False
    if scheme == 'http' and next_scheme == 'https' and port == 80 and next_port == 443:
        return False
    return True


def _matches_private_host_allowlist(
    hostname: str,
    port: int | None,
    allowed_private_hosts: frozenset[str],
) -> bool:
    """True if `hostname` and the effective `port` match a `host:port`
    allowlist entry. Exact case-insensitive hostname comparison only -- no
    wildcards, no suffix matching."""
    return (hostname.lower(), port) in {
        parsed for parsed in map(parse_allowlist_entry, allowed_private_hosts) if parsed is not None
    }


def resolve_and_pin(
    hostname: str,
    *,
    port: int | None = None,
    allowed_private_hosts: frozenset[str] | None = None,
) -> str:
    """Resolve `hostname` via DNS and return a single validated IP to
    connect to.

    Rejects the hostname outright if ANY resolved address is blocked, not
    just the first -- a host with mixed public/private A/AAAA records could
    otherwise pass validation on one lookup and connect via another.

    `allowed_private_hosts` (`host:port` entries, matched against
    `hostname` and the effective `port`) exempts this host from the
    private/loopback/link-local/ULA block. Cloud-metadata addresses are
    rejected before the allowlist is consulted and cannot be exempted.
    """
    try:
        addr_infos = socket.getaddrinfo(hostname, None)
    except (socket.gaierror, UnicodeError, ValueError) as exc:
        logger.info('safe_fetch: DNS resolution failed for %r: %s', hostname, exc)
        raise SafeFetchError(
            f'DNS resolution failed for {hostname!r}', transient=isinstance(exc, socket.gaierror),
        ) from exc

    resolved_ips: list[str] = []
    seen: set[str] = set()
    for _family, _type, _proto, _canonname, sockaddr in addr_infos:
        ip_str = sockaddr[0].split('%', 1)[0]  # strip IPv6 zone id, if any
        if ip_str in seen:
            continue
        seen.add(ip_str)
        resolved_ips.append(ip_str)

    if not resolved_ips:
        raise SafeFetchError(f'DNS resolution for {hostname!r} returned no addresses')

    allowlisted = _matches_private_host_allowlist(hostname, port, allowed_private_hosts or frozenset())

    for ip_str in resolved_ips:
        ip = ipaddress.ip_address(ip_str)
        if _is_metadata_ip(ip) or (_is_blocked_ip(ip) and not allowlisted):
            logger.info('safe_fetch: %r:%s resolves to blocked address %s', hostname, port, ip_str)
            raise SafeFetchError(
                f'{hostname!r} is not an allowed target: non-public addresses are rejected by '
                'default. To allow this specific host and port, add `host:port` to the '
                'integration\'s *_PRIVATE_HOST_ALLOWLIST setting (or Helm value) and restart '
                'the backend and worker.',
                # Cloud-metadata addresses stay blocked unconditionally: no
                # release or allowlist can lift that, so they are not
                # reported as a releasable internal target.
                blocked_target=not _is_metadata_ip(ip),
            )

    return resolved_ips[0]


def _op_timeout(timeout: float, deadline: float | None) -> float:
    """Timeout for the next socket operation: the per-operation `timeout`,
    cut down to what is left until `deadline` (time.monotonic()).
    TimeoutError (an OSError, reported like any network failure) once the
    deadline has passed."""
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('safe_fetch total deadline exceeded')
    return min(timeout, remaining)


class _DeadlineSocketMixin:
    """Re-arms the socket timeout before every send/receive to
    `_op_timeout(...)`, so the call's total deadline holds even against a
    peer that keeps each single read just inside the per-operation timeout.
    http.client reads status line, headers and body through recv_into (via
    makefile) and writes through sendall (SSLSocket.sendall loops send)."""

    _per_op_timeout: float = 0.0
    _deadline: float | None = None

    def _arm(self) -> None:
        if self._deadline is not None:
            self.settimeout(_op_timeout(self._per_op_timeout, self._deadline))

    def recv(self, *args, **kwargs):
        self._arm()
        return super().recv(*args, **kwargs)

    def recv_into(self, *args, **kwargs):
        self._arm()
        return super().recv_into(*args, **kwargs)

    def send(self, *args, **kwargs):
        self._arm()
        return super().send(*args, **kwargs)

    def sendall(self, *args, **kwargs):
        self._arm()
        return super().sendall(*args, **kwargs)


class _DeadlineSocket(_DeadlineSocketMixin, socket.socket):
    pass


class _DeadlineSSLSocket(_DeadlineSocketMixin, ssl.SSLSocket):
    pass


def _pinned_socket(pinned_ip: str, port: int, timeout: float, deadline: float | None) -> socket.socket:
    """TCP connection to the validated IP, bounded by the deadline, returned
    as a _DeadlineSocket (so every later operation is bounded too)."""
    raw = socket.create_connection((pinned_ip, port), timeout=_op_timeout(timeout, deadline))
    sock = _DeadlineSocket(fileno=raw.detach())
    sock._per_op_timeout = timeout
    sock._deadline = deadline
    # Also bounds the TLS handshake, which CPython runs against one overall
    # socket-timeout deadline.
    sock.settimeout(_op_timeout(timeout, deadline))
    return sock


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that connects to a pre-validated IP while keeping the
    original hostname for the Host header (set by the caller)."""

    def __init__(
        self, hostname: str, pinned_ip: str, port: int, timeout: float, deadline: float | None = None
    ) -> None:
        super().__init__(hostname, port, timeout=timeout)
        self._pinned_ip = pinned_ip
        self._deadline = deadline

    def connect(self) -> None:
        self.sock = _pinned_socket(self._pinned_ip, self.port, self.timeout, self._deadline)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """As above, but wraps the pinned-IP socket in TLS with SNI/certificate
    verification against the original hostname, so a validated-but-spoofed
    IP still can't complete a handshake for someone else's certificate."""

    def __init__(
        self,
        hostname: str,
        pinned_ip: str,
        port: int,
        timeout: float,
        context: ssl.SSLContext,
        deadline: float | None = None,
    ) -> None:
        super().__init__(hostname, port, timeout=timeout, context=context)
        self._pinned_ip = pinned_ip
        self._deadline = deadline

    def connect(self) -> None:
        raw_sock = _pinned_socket(self._pinned_ip, self.port, self.timeout, self._deadline)
        self._context.sslsocket_class = _DeadlineSSLSocket
        sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        sock._per_op_timeout = self.timeout
        sock._deadline = self._deadline
        self.sock = sock


def _display_url(url: str) -> str:
    """`scheme://host[:port]/path` of `url` for error messages: never the
    query string or fragment (an API key, a signed download token or a
    session id may travel there), never embedded user info."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        port = parts.port
    except ValueError:
        return '(invalid URL)'
    if ':' in host:
        host = f'[{host}]'
    netloc = f'{host}:{port}' if port else host
    return f'{parts.scheme}://{netloc}{parts.path}'


def _single_request(
    url: str,
    *,
    method: str,
    headers: dict[str, str],
    timeout: float,
    max_bytes: int,
    body: bytes | None = None,
    allowed_private_hosts: frozenset[str] = frozenset(),
    deadline: float | None = None,
) -> tuple[int, dict[str, str], bytes, str | None]:
    if deadline is not None and time.monotonic() >= deadline:
        raise SafeFetchError(f'request to {_display_url(url)!r} timed out', transient=True, timed_out=True)
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise SafeFetchError(f'unsupported URL scheme {parts.scheme!r} (only http/https allowed)')
    if not parts.hostname:
        raise SafeFetchError(f'URL has no hostname: {_display_url(url)!r}')

    hostname = parts.hostname
    port = _url_port(parts, scheme)
    # Allowlist evaluated here, per hop, against THIS hop's hostname:port --
    # a redirect off an allowlisted host gets no inherited exemption.
    pinned_ip = resolve_and_pin(hostname, port=port, allowed_private_hosts=allowed_private_hosts)

    path = parts.path or '/'
    if parts.query:
        path = f'{path}?{parts.query}'

    request_headers = dict(headers)
    host = f'[{hostname}]' if ':' in hostname else hostname
    if not host.isascii():
        host = host.encode('idna').decode('ascii')
    request_headers.setdefault('Host', host if port == _DEFAULT_PORTS[scheme] else f'{host}:{port}')
    request_headers.setdefault('Accept-Encoding', 'identity')
    request_headers.setdefault('Connection', 'close')

    conn: http.client.HTTPConnection
    if scheme == 'https':
        context = ssl.create_default_context()
        conn = _PinnedHTTPSConnection(hostname, pinned_ip, port, timeout, context, deadline=deadline)
    else:
        conn = _PinnedHTTPConnection(hostname, pinned_ip, port, timeout, deadline=deadline)

    try:
        conn.request(method, quote(path, safe=string.punctuation), body=body, headers=request_headers)
        response = conn.getresponse()
        status_code = response.status
        response_headers = {k: v for k, v in response.getheaders()}
        response_body = response.read(max_bytes + 1)
        if len(response_body) > max_bytes:
            raise SafeFetchError(f'response body exceeds {max_bytes} byte cap', headers=response_headers)
        if response.length:
            raise http.client.IncompleteRead(response_body, response.length)
        location = response_headers.get('Location') or response_headers.get('location')
    except (UnicodeError, http.client.InvalidURL) as exc:
        logger.info('safe_fetch: request to %r is not valid HTTP: %s', _display_url(url), exc)
        raise SafeFetchError(f'request to {_display_url(url)!r} failed') from exc
    except (OSError, http.client.HTTPException) as exc:
        logger.info('safe_fetch: request to %r failed: %s', _display_url(url), exc)
        raise SafeFetchError(
            f'request to {_display_url(url)!r} failed', transient=True, timed_out=isinstance(exc, TimeoutError),
        ) from exc
    finally:
        conn.close()

    return status_code, response_headers, response_body, location


def safe_fetch(
    url: str,
    *,
    method: str = 'GET',
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 5.0,
    total_timeout: float = DEFAULT_TOTAL_TIMEOUT_SECONDS,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    max_bytes: int = 2 * 1024 * 1024,
    allowed_private_hosts: frozenset[str] | None = None,
    extra_sensitive_headers: frozenset[str] = frozenset(),
    refuse_cross_origin_body: bool = False,
) -> SafeFetchResponse:
    """Fetch `url`, following redirects manually (each hop re-validated),
    with total size and per-request timeout caps.

    `timeout` bounds each socket operation; `total_timeout` bounds the whole
    call (connect, headers and body of every redirect hop) -- past it the
    fetch fails with a transient SafeFetchError like any network error.

    `body` (e.g. a form-encoded OAuth token exchange payload) is resent
    unchanged on 307/308 redirects and dropped when a 303 downgrades the
    request to GET, per RFC 7231 redirect semantics. With
    `refuse_cross_origin_body=True` a redirect that would replay the body
    to ANOTHER origin is refused instead (SafeFetchError): for callers whose
    body may carry a password, client secret or other credential.

    `extra_sensitive_headers` (case-insensitive names) are stripped on a
    cross-origin hop exactly like Authorization/Cookie -- for credentials
    sent in a custom header (e.g. an API key header).

    `allowed_private_hosts` (`host:port` entries) exempts matching
    hosts from the private-address block, re-evaluated for every redirect
    hop; cloud-metadata addresses stay blocked regardless. Default
    None/empty keeps today's public-internet-only behavior.

    Raises SafeFetchError for anything unsafe or over-cap; never silently
    truncates or downgrades a rejection into a partial success.
    """
    current_url = url
    request_headers = dict(headers or {})
    request_body = body
    private_hosts = allowed_private_hosts or frozenset()
    # Credential containment across redirects: caller-supplied Authorization/
    # Cookie headers are only valid for the origin the caller addressed. Any
    # hop off that origin (other host, other port, https->http downgrade)
    # drops them permanently for the rest of the chain -- otherwise a hostile
    # or compromised server could bounce the credential to a third party (or
    # onto cleartext http) via a 3xx Location.
    origin = _credential_origin(url)
    sensitive_headers = _SENSITIVE_HEADERS | frozenset(name.lower() for name in extra_sensitive_headers)

    deadline = time.monotonic() + total_timeout

    for _hop in range(max_redirects + 1):
        status_code, response_headers, response_body, location = _single_request(
            current_url,
            method=method,
            headers=request_headers,
            timeout=timeout,
            max_bytes=max_bytes,
            body=request_body,
            allowed_private_hosts=private_hosts,
            deadline=deadline,
        )

        if status_code in (301, 302, 303, 307, 308) and location:
            try:
                current_url = urljoin(current_url, quote(location, safe=string.punctuation, encoding='latin-1'))
            except ValueError as exc:
                raise SafeFetchError('invalid redirect URL') from exc
            if status_code == 303:
                method = 'GET'
                request_body = None
            if _strips_credentials(origin, _credential_origin(current_url)):
                if refuse_cross_origin_body and request_body is not None:
                    raise SafeFetchError(
                        f'cross-origin redirect with request body refused (to {_display_url(current_url)!r})'
                    )
                request_headers = {
                    key: value
                    for key, value in request_headers.items()
                    if key.lower() not in sensitive_headers
                }
            continue

        return SafeFetchResponse(
            status_code=status_code,
            headers=response_headers,
            body=response_body,
            final_url=current_url,
        )

    raise SafeFetchError(f'exceeded max_redirects={max_redirects} fetching {_display_url(url)!r}')
