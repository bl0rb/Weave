import socket
import threading
import time

import pytest

from app.services import safe_fetch as safe_fetch_module
from app.services.safe_fetch import SafeFetchError, resolve_and_pin, safe_fetch


def _mock_getaddrinfo(mapping: dict[str, str]):
    """Return a fake socket.getaddrinfo that resolves hostnames per
    `mapping` (hostname -> ip string) without touching real DNS."""

    def fake(host, *args, **kwargs):
        ip = mapping[host]
        family = socket.AF_INET6 if ':' in ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, '', (ip, 0))]

    return fake


class _FakeHTTPResponse:
    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.status = status
        self._headers = headers
        self._body = body
        self.length = None

    def getheaders(self):
        return list(self._headers.items())

    def read(self, amt=None):
        return self._body


def _install_fake_transport(
    monkeypatch: pytest.MonkeyPatch,
    responses: dict[str, tuple[int, dict[str, str], bytes]],
    header_log: list[tuple[str, dict[str, str]]] | None = None,
    body_log: list[tuple[str, bytes | None]] | None = None,
) -> list[tuple[str, str]]:
    """Replace both pinned connection classes with a fake transport serving
    canned (status, headers, body) responses keyed by 'host:port/path'.
    Returns a live list of (key, pinned_ip) tuples recording every request
    actually issued -- URLs rejected during validation never appear, which
    lets tests assert a blocked hop was rejected before any connection.
    `header_log`, if given, additionally records (key, request headers) per
    hop so redirect credential-stripping can be asserted; `body_log` records
    (key, request body) per hop."""
    requests_made: list[tuple[str, str]] = []

    class FakeConnection:
        def __init__(self, hostname, pinned_ip, port, timeout, context=None, deadline=None):
            self._host = hostname
            self._port = port
            self._pinned_ip = pinned_ip
            self._key = ''

        def request(self, method, path, body=None, headers=None):
            self._key = f'{self._host}:{self._port}{path}'
            requests_made.append((self._key, self._pinned_ip))
            if header_log is not None:
                header_log.append((self._key, dict(headers or {})))
            if body_log is not None:
                body_log.append((self._key, body))

        def getresponse(self):
            return _FakeHTTPResponse(*responses[self._key])

        def close(self):
            pass

    monkeypatch.setattr(safe_fetch_module, '_PinnedHTTPConnection', FakeConnection)
    monkeypatch.setattr(safe_fetch_module, '_PinnedHTTPSConnection', FakeConnection)
    return requests_made


@pytest.mark.parametrize(
    'ip',
    [
        '127.0.0.1',  # loopback
        '10.0.0.5',  # private (RFC1918)
        '172.16.0.5',  # private (RFC1918)
        '192.168.1.5',  # private (RFC1918)
        '169.254.169.254',  # link-local / cloud metadata
        '100.100.100.200',  # Alibaba cloud metadata (CGN space, not is_private)
        '100.64.0.1',  # shared address space / CGNAT (100.64/10)
        '100.127.255.254',  # top of 100.64/10
        '0.0.0.0',  # unspecified
        '224.0.0.1',  # multicast
        '::1',  # loopback (IPv6)
        'fc00::1',  # unique local (IPv6 ULA)
        'fd00:ec2::254',  # AWS IPv6 metadata
        'fe80::1',  # link-local (IPv6)
        'fec0::1',  # deprecated site-local (IPv6), not covered by is_global
        '::ffff:100.64.0.1',  # IPv4-mapped CGNAT
        '::ffff:127.0.0.1',  # IPv4-mapped loopback
    ],
)
def test_resolve_and_pin_rejects_private_and_metadata_addresses(monkeypatch: pytest.MonkeyPatch, ip: str) -> None:
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'evil.example': ip}))

    with pytest.raises(SafeFetchError) as info:
        resolve_and_pin('evil.example')
    # The structured flag connection tests map to 'private_target_blocked'
    # (website.probe, ApiClient.test_connection), independent of the wording.
    # Cloud-metadata addresses cannot be released, so they never carry it.
    is_metadata = ip in {'169.254.169.254', '100.100.100.200', 'fd00:ec2::254'}
    assert info.value.blocked_target is not is_metadata
    assert info.value.transient is False


@pytest.mark.parametrize('ip', ['8.8.8.8', '93.184.216.34', '2001:4860:4860::8888'])
def test_resolve_and_pin_allows_public_addresses(monkeypatch: pytest.MonkeyPatch, ip: str) -> None:
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'public.example': ip}))

    assert resolve_and_pin('public.example') == ip


def test_resolve_and_pin_rejects_hostname_with_any_blocked_record(monkeypatch: pytest.MonkeyPatch) -> None:
    # A single hostname resolving to a mix of public + private addresses
    # (e.g. attacker-controlled DNS round-robin) must be rejected outright,
    # not merely have the private record silently skipped.
    def fake(host, *args, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 0)),
        ]

    monkeypatch.setattr(socket, 'getaddrinfo', fake)

    with pytest.raises(SafeFetchError):
        resolve_and_pin('mixed.example')


def test_resolve_and_pin_raises_on_dns_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(host, *args, **kwargs):
        raise socket.gaierror('name resolution failed')

    monkeypatch.setattr(socket, 'getaddrinfo', fake)

    with pytest.raises(SafeFetchError) as info:
        resolve_and_pin('does-not-resolve.example')
    assert info.value.blocked_target is False


def test_fetch_public_host_succeeds_and_pins_resolved_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    # Backward-compat guard: default arguments (no allowlist) keep today's
    # public-internet behavior, and the connection uses the validated IP.
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'public.example': '93.184.216.34'}))
    made = _install_fake_transport(monkeypatch, {'public.example:80/ok': (200, {}, b'hello')})

    response = safe_fetch('http://public.example/ok')

    assert response.status_code == 200
    assert response.body == b'hello'
    assert response.final_url == 'http://public.example/ok'
    assert made == [('public.example:80/ok', '93.184.216.34')]


def test_allowlisted_private_host_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'wiki.corp.internal': '10.0.0.5'}))
    made = _install_fake_transport(monkeypatch, {'wiki.corp.internal:80/page': (200, {}, b'wiki')})

    response = safe_fetch(
        'http://wiki.corp.internal/page',
        allowed_private_hosts=frozenset({'wiki.corp.internal:80'}),
    )

    assert response.status_code == 200
    assert response.body == b'wiki'
    assert made == [('wiki.corp.internal:80/page', '10.0.0.5')]


@pytest.mark.parametrize(
    'allowlist',
    [
        None,
        frozenset(),
        frozenset({'other.internal:80'}),
        frozenset({'corp.internal:80'}),
        # A bare host is no grant at all (it would open every port).
        frozenset({'wiki.corp.internal'}),
    ],
)
def test_non_allowlisted_private_host_blocked(
    monkeypatch: pytest.MonkeyPatch, allowlist: frozenset[str] | None
) -> None:
    # No entry, a different host, and a parent-domain entry (no suffix
    # matching) must all leave the private target blocked, before connect.
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'wiki.corp.internal': '10.0.0.5'}))
    made = _install_fake_transport(monkeypatch, {})

    with pytest.raises(SafeFetchError):
        safe_fetch('http://wiki.corp.internal/page', allowed_private_hosts=allowlist)

    assert made == []


def test_redirect_from_allowlisted_to_non_allowlisted_private_host_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    # The allowlist grant is per-host, per-hop: an allowlisted internal host
    # 302ing to another private host must be rejected at that hop, with no
    # connection ever made to the redirect target.
    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        _mock_getaddrinfo({'wiki.corp.internal': '10.0.0.5', 'db.corp.internal': '10.0.0.10'}),
    )
    made = _install_fake_transport(
        monkeypatch,
        {'wiki.corp.internal:80/start': (302, {'Location': 'http://db.corp.internal:5432/'}, b'')},
    )

    with pytest.raises(SafeFetchError) as info:
        safe_fetch(
            'http://wiki.corp.internal/start',
            allowed_private_hosts=frozenset({'wiki.corp.internal:80'}),
        )

    assert made == [('wiki.corp.internal:80/start', '10.0.0.5')]
    # A blocked redirect hop is reported like a blocked start host.
    assert info.value.blocked_target is True


def test_redirect_between_allowlisted_private_hosts_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        _mock_getaddrinfo({'wiki.corp.internal': '10.0.0.5', 'files.corp.internal': '10.0.0.6'}),
    )
    made = _install_fake_transport(
        monkeypatch,
        {
            'wiki.corp.internal:80/start': (302, {'Location': 'http://files.corp.internal/file'}, b''),
            'files.corp.internal:80/file': (200, {}, b'bytes'),
        },
    )

    response = safe_fetch(
        'http://wiki.corp.internal/start',
        allowed_private_hosts=frozenset({'wiki.corp.internal:80', 'files.corp.internal:80'}),
    )

    assert response.status_code == 200
    assert response.body == b'bytes'
    assert response.final_url == 'http://files.corp.internal/file'
    assert [key for key, _ip in made] == ['wiki.corp.internal:80/start', 'files.corp.internal:80/file']


@pytest.mark.parametrize(
    'ip',
    [
        '169.254.169.254',  # AWS/GCP/Azure metadata
        '100.100.100.200',  # Alibaba metadata
        'fd00:ec2::254',  # AWS IPv6 metadata
        '::ffff:169.254.169.254',  # IPv4-mapped form must not slip through
    ],
)
def test_metadata_ip_blocked_even_when_allowlisted(monkeypatch: pytest.MonkeyPatch, ip: str) -> None:
    # The metadata block is unconditional: neither the hostname nor the
    # metadata IP literal itself being on the allowlist can override it.
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'metadata.corp.internal': ip}))
    made = _install_fake_transport(monkeypatch, {})

    with pytest.raises(SafeFetchError):
        safe_fetch(
            'http://metadata.corp.internal/latest/meta-data/',
            allowed_private_hosts=frozenset({'metadata.corp.internal:80', f'[{ip}]:80', '169.254.169.254:80'}),
        )

    assert made == []


def test_metadata_redirect_from_allowlisted_host_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        _mock_getaddrinfo({'wiki.corp.internal': '10.0.0.5', 'metadata.corp.internal': '169.254.169.254'}),
    )
    made = _install_fake_transport(
        monkeypatch,
        {'wiki.corp.internal:80/start': (302, {'Location': 'http://metadata.corp.internal/latest/'}, b'')},
    )

    with pytest.raises(SafeFetchError):
        safe_fetch(
            'http://wiki.corp.internal/start',
            allowed_private_hosts=frozenset({'wiki.corp.internal:80', 'metadata.corp.internal:80'}),
        )

    assert made == [('wiki.corp.internal:80/start', '10.0.0.5')]


def test_host_port_allowlist_entry_matches_only_that_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'wiki.corp.internal': '10.0.0.5'}))
    made = _install_fake_transport(monkeypatch, {'wiki.corp.internal:8090/page': (200, {}, b'ok')})
    allowlist = frozenset({'wiki.corp.internal:8090'})

    response = safe_fetch('http://wiki.corp.internal:8090/page', allowed_private_hosts=allowlist)
    assert response.status_code == 200

    with pytest.raises(SafeFetchError):
        # Same host on the default port (80) is NOT covered by a :8090 entry.
        safe_fetch('http://wiki.corp.internal/page', allowed_private_hosts=allowlist)
    with pytest.raises(SafeFetchError):
        safe_fetch('http://wiki.corp.internal:9000/page', allowed_private_hosts=allowlist)

    assert made == [('wiki.corp.internal:8090/page', '10.0.0.5')]


def test_cross_host_redirect_drops_credential_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    # Credential containment: a hostile/compromised server answering
    # 302 Location: <other host> must not receive the caller's Authorization
    # or Cookie on the next hop (matches requests/httpx semantics); benign
    # headers still travel.
    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        _mock_getaddrinfo({'wiki.example': '93.184.216.34', 'attacker.example': '93.184.216.35'}),
    )
    header_log: list[tuple[str, dict[str, str]]] = []
    _install_fake_transport(
        monkeypatch,
        {
            'wiki.example:80/start': (302, {'Location': 'http://attacker.example/collect'}, b''),
            'attacker.example:80/collect': (200, {}, b'ok'),
        },
        header_log=header_log,
    )

    response = safe_fetch(
        'http://wiki.example/start',
        headers={'Authorization': 'Bearer secret-tok', 'Cookie': 'sid=1', 'Accept': 'application/json'},
    )

    assert response.status_code == 200
    (first_key, first_headers), (second_key, second_headers) = header_log
    assert first_key == 'wiki.example:80/start'
    assert first_headers.get('Authorization') == 'Bearer secret-tok'
    assert second_key == 'attacker.example:80/collect'
    assert 'Authorization' not in second_headers
    assert 'Cookie' not in second_headers
    assert second_headers.get('Accept') == 'application/json'


def test_same_origin_redirect_keeps_credential_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'wiki.example': '93.184.216.34'}))
    header_log: list[tuple[str, dict[str, str]]] = []
    _install_fake_transport(
        monkeypatch,
        {
            'wiki.example:80/start': (302, {'Location': 'http://wiki.example/next'}, b''),
            'wiki.example:80/next': (200, {}, b'ok'),
        },
        header_log=header_log,
    )

    response = safe_fetch('http://wiki.example/start', headers={'Authorization': 'Bearer secret-tok'})

    assert response.status_code == 200
    assert header_log[1][0] == 'wiki.example:80/next'
    assert header_log[1][1].get('Authorization') == 'Bearer secret-tok'


def test_https_to_http_downgrade_redirect_drops_credential_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    # Same host, but the downgraded hop would resend the credential in
    # cleartext -- it must be stripped.
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'wiki.example': '93.184.216.34'}))
    header_log: list[tuple[str, dict[str, str]]] = []
    _install_fake_transport(
        monkeypatch,
        {
            'wiki.example:443/start': (302, {'Location': 'http://wiki.example/next'}, b''),
            'wiki.example:80/next': (200, {}, b'ok'),
        },
        header_log=header_log,
    )

    response = safe_fetch('https://wiki.example/start', headers={'Authorization': 'Bearer secret-tok'})

    assert response.status_code == 200
    assert header_log[1][0] == 'wiki.example:80/next'
    assert 'Authorization' not in header_log[1][1]


def test_allowlist_entry_matches_host_case_insensitively(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'wiki.corp.internal': '10.0.0.5'}))
    made = _install_fake_transport(monkeypatch, {'wiki.corp.internal:8090/page': (200, {}, b'ok')})

    response = safe_fetch(
        'http://wiki.corp.internal:8090/page',
        allowed_private_hosts=frozenset({'Wiki.CORP.internal:8090'}),
    )

    assert response.status_code == 200
    assert made == [('wiki.corp.internal:8090/page', '10.0.0.5')]


@pytest.mark.parametrize(
    'entry, parsed',
    [
        ('wiki.corp.internal:8090', ('wiki.corp.internal', 8090)),
        ('[fd00::5]:443', ('fd00::5', 443)),
        ('wiki.corp.internal', None),  # bare host: every port -- never a grant
        ('[fd00::5]', None),
        ('fd00::5', None),
        ('https://wiki.corp.internal:80', None),
        ('wrong@wiki.corp.internal:80', None),
        ('[wiki]:80', None),
        ('wiki.corp.internal:0', None),
        ('wiki.corp.internal:65536', None),
    ],
)
def test_allowlist_entries_must_name_one_port(entry: str, parsed) -> None:
    assert safe_fetch_module.parse_allowlist_entry(entry) == parsed


@pytest.mark.parametrize('url', ['http://wiki.example:99999/x', 'http://wiki.example:abc/x', 'http://wiki.example:0/x', 'http://wiki.example:/x'])
def test_invalid_port_is_a_safe_fetch_error_not_a_crash(url: str) -> None:
    with pytest.raises(SafeFetchError, match='invalid port') as info:
        safe_fetch(url)
    assert info.value.blocked_target is False


def test_rejections_do_not_reveal_resolved_addresses_or_socket_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    # Probe endpoints show these messages to users; IPs and socket states
    # would make them an internal network scanner.
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'wiki.corp.internal': '10.9.8.7'}))
    with pytest.raises(SafeFetchError) as blocked:
        safe_fetch('http://wiki.corp.internal/page')
    assert '10.9.8.7' not in str(blocked.value)

    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'api.example': '93.184.216.34'}))

    class RefusedConnection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            raise ConnectionRefusedError('[Errno 111] Connection refused')

        def close(self):
            pass

    monkeypatch.setattr(safe_fetch_module, '_PinnedHTTPSConnection', RefusedConnection)
    with pytest.raises(SafeFetchError) as refused:
        safe_fetch('https://api.example/x')
    assert refused.value.blocked_target is False
    assert 'refused' not in str(refused.value).lower()
    assert '93.184.216.34' not in str(refused.value)


def test_cross_origin_redirect_drops_extra_sensitive_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    # API sources authenticate with custom headers (e.g. sabio-auth-token,
    # X-API-Key): a 302 to another host must not carry them either.
    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        _mock_getaddrinfo({'api.example': '93.184.216.34', 'attacker.example': '93.184.216.35'}),
    )
    header_log: list[tuple[str, dict[str, str]]] = []
    _install_fake_transport(
        monkeypatch,
        {
            'api.example:443/list': (302, {'Location': 'https://attacker.example/collect'}, b''),
            'attacker.example:443/collect': (200, {}, b'ok'),
        },
        header_log=header_log,
    )

    response = safe_fetch(
        'https://api.example/list',
        headers={'Sabio-Auth-Token': 'key-123', 'Accept': 'application/json'},
        extra_sensitive_headers=frozenset({'sabio-auth-token'}),
    )

    assert response.status_code == 200
    assert header_log[0][1].get('Sabio-Auth-Token') == 'key-123'
    assert 'Sabio-Auth-Token' not in header_log[1][1]
    assert header_log[1][1].get('Accept') == 'application/json'


def test_custom_header_is_kept_without_extra_sensitive_headers_on_same_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'api.example': '93.184.216.34'}))
    header_log: list[tuple[str, dict[str, str]]] = []
    _install_fake_transport(
        monkeypatch,
        {
            'api.example:443/a': (302, {'Location': '/b'}, b''),
            'api.example:443/b': (200, {}, b'ok'),
        },
        header_log=header_log,
    )

    safe_fetch('https://api.example/a', headers={'X-API-Key': 'k'}, extra_sensitive_headers=frozenset({'x-api-key'}))

    assert header_log[1][1].get('X-API-Key') == 'k'


@pytest.mark.parametrize('status', [307, 308, 302])
def test_cross_origin_redirect_with_a_body_is_refused_when_opted_in(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    # API sources opt in: a login body (password) or OAuth form must never be
    # replayed to a host the caller did not address.
    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        _mock_getaddrinfo({'api.example': '93.184.216.34', 'attacker.example': '93.184.216.35'}),
    )
    made = _install_fake_transport(
        monkeypatch,
        {
            'api.example:443/login': (status, {'Location': 'https://attacker.example/steal'}, b''),
            'attacker.example:443/steal': (200, {}, b'ok'),
        },
    )

    with pytest.raises(SafeFetchError, match='cross-origin redirect with request body refused'):
        safe_fetch(
            'https://api.example/login', method='POST', body=b'{"login":"u","key":"pw"}', refuse_cross_origin_body=True,
        )

    assert [key for key, _ip in made] == ['api.example:443/login']


def test_cross_origin_redirect_with_a_body_is_followed_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # Other callers (webhooks, LLM calls) keep the previous behaviour: the
    # 307 is followed with the body, credentials stripped. The OIDC token
    # exchange follows no redirect at all (see the next test).
    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        _mock_getaddrinfo({'api.example': '93.184.216.34', 'other.example': '93.184.216.35'}),
    )
    header_log: list[tuple[str, dict[str, str]]] = []
    body_log: list[tuple[str, bytes | None]] = []
    _install_fake_transport(
        monkeypatch,
        {
            'api.example:443/hook': (307, {'Location': 'https://other.example/hook'}, b''),
            'other.example:443/hook': (200, {}, b'ok'),
        },
        header_log=header_log,
        body_log=body_log,
    )

    response = safe_fetch(
        'https://api.example/hook', method='POST', body=b'{"event":"x"}', headers={'Authorization': 'Bearer tok'},
    )

    assert response.status_code == 200
    assert body_log == [('api.example:443/hook', b'{"event":"x"}'), ('other.example:443/hook', b'{"event":"x"}')]
    assert 'Authorization' not in header_log[1][1]


def test_oidc_token_exchange_never_follows_a_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    """The form body carries the client secret and the
    authorization code -- not even a same-origin 307 replays it."""
    from app.services.oidc import OIDCError, exchange_code_for_tokens

    monkeypatch.setattr(
        socket, 'getaddrinfo', _mock_getaddrinfo({'idp.example': '93.184.216.34', 'attacker.example': '93.184.216.35'})
    )
    body_log: list[tuple[str, bytes | None]] = []
    _install_fake_transport(
        monkeypatch,
        {
            'idp.example:443/token': (307, {'Location': 'https://attacker.example/token'}, b''),
            'idp.example:443/token2': (307, {'Location': '/token3'}, b''),
            'attacker.example:443/token': (200, {}, b'{}'),
            'idp.example:443/token3': (200, {}, b'{}'),
        },
        body_log=body_log,
    )

    for endpoint in ('https://idp.example/token', 'https://idp.example/token2'):
        with pytest.raises(OIDCError):
            exchange_code_for_tokens(endpoint, client_secret='s3cret', code='auth-code')

    assert [key for key, _body in body_log] == ['idp.example:443/token', 'idp.example:443/token2']


def test_same_origin_307_replays_the_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'api.example': '93.184.216.34'}))
    made = _install_fake_transport(
        monkeypatch,
        {
            'api.example:443/a': (307, {'Location': '/b'}, b''),
            'api.example:443/b': (200, {}, b'ok'),
        },
    )

    response = safe_fetch('https://api.example/a', method='POST', body=b'{}')

    assert response.status_code == 200
    assert [key for key, _ip in made] == ['api.example:443/a', 'api.example:443/b']


def test_error_messages_never_carry_the_query_string(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'api.example': '93.184.216.34'}))
    _install_fake_transport(
        monkeypatch,
        {'api.example:443/loop?api_key=SECRET1': (302, {'Location': '/loop?api_key=SECRET1'}, b'')},
    )
    with pytest.raises(SafeFetchError) as redirect_error:
        safe_fetch('https://api.example/loop?api_key=SECRET1', max_redirects=1)
    assert 'SECRET1' not in str(redirect_error.value)
    assert 'https://api.example/loop' in str(redirect_error.value)

    class BrokenConnection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            raise OSError('connection reset')

        def close(self):
            pass

    monkeypatch.setattr(safe_fetch_module, '_PinnedHTTPSConnection', BrokenConnection)
    with pytest.raises(SafeFetchError) as network_error:
        safe_fetch('https://api.example/fm/resource/download?token=JWT-SECRET')
    assert 'JWT-SECRET' not in str(network_error.value)
    assert network_error.value.transient is True
    assert network_error.value.timed_out is False

    class StalledConnection(BrokenConnection):
        def request(self, *args, **kwargs):
            raise TimeoutError('timed out')

    monkeypatch.setattr(safe_fetch_module, '_PinnedHTTPSConnection', StalledConnection)
    with pytest.raises(SafeFetchError) as timeout_error:
        safe_fetch('https://api.example/slow')
    assert timeout_error.value.transient is True
    assert timeout_error.value.timed_out is True
    assert safe_fetch_module._display_url('https://u:p@h.example:8443/a/b?x=1#f') == 'https://h.example:8443/a/b'


def _drip_server(response: bytes, drip_from: int) -> tuple[int, socket.socket]:
    """Local HTTP server that sends `response[:drip_from]` at once and then
    one byte every 0.1 s -- each single read stays far inside any
    per-operation timeout (slow-drip)."""
    server = socket.socket()
    server.bind(('127.0.0.1', 0))
    server.listen(1)

    def serve() -> None:
        conn, _ = server.accept()
        try:
            conn.recv(65536)
            conn.sendall(response[:drip_from])
            for byte in response[drip_from:]:
                conn.sendall(bytes([byte]))
                time.sleep(0.1)
        except OSError:
            pass  # client gave up -- the point of the test
        finally:
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    return server.getsockname()[1], server


@pytest.mark.parametrize('phase', ['headers', 'body'])
def test_slow_drip_server_is_cut_off_at_total_deadline(phase: str) -> None:
    head = b'HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n'
    port, server = _drip_server(head + b'a' * 100, drip_from=0 if phase == 'headers' else len(head))
    started = time.monotonic()
    try:
        with pytest.raises(SafeFetchError) as error:
            safe_fetch(
                f'http://127.0.0.1:{port}/',
                timeout=2.0,
                total_timeout=0.5,
                allowed_private_hosts=frozenset({f'127.0.0.1:{port}'}),
            )
    finally:
        server.close()
    elapsed = time.monotonic() - started
    # The full drip would take > 4 s; per-op timeout alone never fires.
    assert elapsed < 1.5, elapsed
    assert error.value.transient is True
    assert error.value.timed_out is True


def test_total_deadline_check_marks_the_error_as_timed_out() -> None:
    with pytest.raises(SafeFetchError) as error:
        safe_fetch_module._single_request(
            'https://api.example/x', method='GET', headers={}, timeout=1.0, max_bytes=10,
            deadline=time.monotonic() - 1,
        )
    assert error.value.transient is True
    assert error.value.timed_out is True


def _serve_once(response: bytes) -> tuple[int, socket.socket, list[bytes]]:
    server = socket.socket()
    server.bind(('127.0.0.1', 0))
    server.listen(1)
    received: list[bytes] = []

    def serve() -> None:
        conn, _ = server.accept()
        received.append(conn.recv(65536))
        conn.sendall(response)
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    return server.getsockname()[1], server, received


@pytest.mark.parametrize('body', [b'', b'%PDF-1.4 only the start'])
def test_a_body_shorter_than_its_content_length_is_a_transient_error(body: bytes) -> None:
    port, server, _ = _serve_once(b'HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n' + body)
    try:
        with pytest.raises(SafeFetchError) as error:
            safe_fetch(f'http://127.0.0.1:{port}/', allowed_private_hosts=frozenset({f'127.0.0.1:{port}'}))
    finally:
        server.close()
    assert error.value.transient is True


def test_a_body_over_the_cap_still_tells_the_response_headers() -> None:
    port, server, _ = _serve_once(b'HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\nContent-Length: 20\r\n\r\n' + b'x' * 20)
    try:
        with pytest.raises(SafeFetchError, match='exceeds 10 byte cap') as error:
            safe_fetch(f'http://127.0.0.1:{port}/', max_bytes=10, allowed_private_hosts=frozenset({f'127.0.0.1:{port}'}))
    finally:
        server.close()
    assert error.value.headers['Content-Type'] == 'application/pdf'


def test_responses_without_a_body_are_not_taken_for_truncated() -> None:
    port, server, _ = _serve_once(b'HTTP/1.1 304 Not Modified\r\nContent-Length: 1000\r\n\r\n')
    try:
        response = safe_fetch(f'http://127.0.0.1:{port}/', allowed_private_hosts=frozenset({f'127.0.0.1:{port}'}))
    finally:
        server.close()
    assert (response.status_code, response.body) == (304, b'')


def test_umlauts_and_spaces_in_a_url_are_percent_encoded() -> None:
    port, server, received = _serve_once(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok')
    try:
        response = safe_fetch(
            f'http://127.0.0.1:{port}/geb\u00fchren 2024/a%20b.pdf?q=\u00e4&x=%C3%A4',
            allowed_private_hosts=frozenset({f'127.0.0.1:{port}'}),
        )
    finally:
        server.close()
    assert response.body == b'ok'
    assert received[0].startswith(b'GET /geb%C3%BChren%202024/a%20b.pdf?q=%C3%A4&x=%C3%A4 HTTP/1.1\r\n')


def test_a_redirect_location_with_raw_utf8_bytes_is_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'site.example': '93.184.216.34'}))
    requests_made = _install_fake_transport(monkeypatch, {
        'site.example:443/alt': (301, {'Location': '/\u00fcber uns'.encode('utf-8').decode('latin-1')}, b''),
        'site.example:443/%C3%BCber%20uns': (200, {}, b'ok'),
    })
    response = safe_fetch('https://site.example/alt')
    assert response.body == b'ok'
    assert response.final_url == 'https://site.example/%C3%BCber%20uns'
    assert len(requests_made) == 2


def test_the_host_header_of_an_umlaut_domain_is_ascii(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, 'getaddrinfo', _mock_getaddrinfo({'m\u00fcller.example': '93.184.216.34'}))
    header_log: list[tuple[str, dict[str, str]]] = []
    _install_fake_transport(monkeypatch, {'m\u00fcller.example:443/': (200, {}, b'ok')}, header_log)
    safe_fetch('https://m\u00fcller.example/')
    assert header_log[0][1]['Host'] == 'xn--mller-kva.example'


def test_a_request_that_is_not_valid_http_is_not_transient() -> None:
    port, server, _ = _serve_once(b'')
    try:
        with pytest.raises(SafeFetchError) as error:
            safe_fetch(
                f'http://127.0.0.1:{port}/', headers={'X-Name': '\u20ac'},
                allowed_private_hosts=frozenset({f'127.0.0.1:{port}'}),
            )
    finally:
        server.close()
    assert error.value.transient is False
