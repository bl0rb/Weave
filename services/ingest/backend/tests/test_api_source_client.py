"""Universal API importer (app/services/api_source.py) over a fake
safe_fetch: auth types (incl. a token login that re-authenticates once),
api keys in a header or the query (never leaked into messages or stored
URLs), OAuth client credentials as HTTP Basic, every pagination type with
its stop rules, safe id substitution, credential-free cross-origin
downloads, and the Serviceware Knowledge preset end to end."""

from __future__ import annotations

import base64
import copy
import json
import socket
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from app.models.models import ImportAuthType
from app.schemas.import_ import RESERVED_FRONTMATTER_KEYS, ApiConnectionConfig, ApiEndpointConfig
from app.services import api_presets, api_source, website
from app.services.api_source import (
    ApiAuthError,
    ApiSkipped,
    AttachmentListingIncomplete,
    convert_api_record,
    resolve_artifact_refs,
)
from app.services.confluence import ConfluenceError
from app.services.safe_fetch import SafeFetchError, SafeFetchResponse

BASE = 'https://kb.example.com/sabio-web/services'
PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 32
PDF = b'%PDF-1.4 test'


def json_response(payload, status=200, headers=None) -> SafeFetchResponse:
    return SafeFetchResponse(
        status_code=status, headers={'Content-Type': 'application/json', **(headers or {})},
        body=json.dumps(payload).encode('utf-8'), final_url='',
    )


def raw_response(body: bytes, status=200, content_type='application/octet-stream') -> SafeFetchResponse:
    return SafeFetchResponse(status_code=status, headers={'Content-Type': content_type}, body=body, final_url='')


class FakeFetch:
    """Stands in for safe_fetch. Routes are keyed by (method, url without the
    query string unless the key contains '?'); a value is a response, a
    callable(call) -> response, a list of those (consumed in order), or an
    exception to raise."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls: list[dict] = []

    def __call__(self, url, *, method='GET', headers=None, body=None, timeout=0, total_timeout=0, max_redirects=5, max_bytes=0,
                 allowed_private_hosts=None, extra_sensitive_headers=frozenset(), refuse_cross_origin_body=False):
        call = {
            'url': url, 'method': method, 'headers': dict(headers or {}), 'body': body, 'max_redirects': max_redirects,
            'max_bytes': max_bytes, 'allowed_private_hosts': frozenset(allowed_private_hosts or ()),
            'extra_sensitive_headers': frozenset(extra_sensitive_headers),
            'refuse_cross_origin_body': refuse_cross_origin_body,
        }
        self.calls.append(call)
        handler = self.routes.get((method, url))
        if handler is None:
            handler = self.routes.get((method, url.split('?', 1)[0]))
        if isinstance(handler, list):
            handler = handler.pop(0) if handler else None
        if handler is None:
            return json_response({'success': False}, status=404)
        if isinstance(handler, Exception):
            raise handler
        response = handler(call) if callable(handler) else handler
        response.final_url = url
        return response

    def urls(self, method=None):
        return [call['url'] for call in self.calls if method is None or call['method'] == method]


@pytest.fixture()
def fetch(monkeypatch):
    fake = FakeFetch()
    monkeypatch.setattr(api_source, 'safe_fetch', fake)
    return fake


def _endpoint(**overrides) -> dict:
    endpoint = {
        'list': {'request': {'method': 'GET', 'path': '/items'}, 'items_path': 'items', 'id_path': 'id', 'title_path': 'title'},
        'detail': {'request': {'method': 'GET', 'path': '/items/{id}'}},
        'record_path': '$',
        'title_path': 'title',
        'content_paths': ['body'],
        'content_format': 'html',
    }
    endpoint.update(overrides)
    return endpoint


def _client(**overrides) -> api_source.ApiClient:
    params = dict(base_url=BASE, endpoint=_endpoint(), connection={}, auth_type=ImportAuthType.NONE, connection_name='KB')
    params.update(overrides)
    return api_source.create_api_client(**params)


def _items(*ids):
    return json_response({'items': [{'id': item_id, 'title': f'T{item_id}'} for item_id in ids]})


# --- auth ---------------------------------------------------------------------------------

def test_no_auth_sends_no_credential(fetch):
    fetch.routes[('GET', f'{BASE}/items')] = _items(1)
    refs = list(_client().enumerate(100))
    assert [ref.id for ref in refs] == ['1']
    assert 'Authorization' not in fetch.calls[0]['headers']


def test_basic_and_bearer_headers(fetch):
    fetch.routes[('GET', f'{BASE}/items')] = lambda call: _items(1)
    list(_client(auth_type=ImportAuthType.HTTP_BASIC, auth_username='bob', credential='pw').enumerate(10))
    assert fetch.calls[-1]['headers']['Authorization'] == 'Basic ' + base64.b64encode(b'bob:pw').decode()
    list(_client(auth_type=ImportAuthType.BEARER, credential='tok').enumerate(10))
    assert fetch.calls[-1]['headers']['Authorization'] == 'Bearer tok'


def test_api_key_header_is_sent_and_marked_sensitive(fetch):
    fetch.routes[('GET', f'{BASE}/items')] = _items(1)
    client = _client(
        auth_type=ImportAuthType.API_KEY, credential='key-123',
        connection={'api_key': {'location': 'header', 'name': 'sabio-auth-token'}},
    )
    list(client.enumerate(10))
    call = fetch.calls[0]
    assert call['headers']['sabio-auth-token'] == 'key-123'
    # stripped by safe_fetch on any cross-origin redirect
    assert call['extra_sensitive_headers'] == frozenset({'sabio-auth-token'})
    # a request body (login, OAuth form, POST list) never follows a
    # cross-origin redirect
    assert call['refuse_cross_origin_body'] is True


def test_api_key_in_query_is_added_at_request_time_and_never_leaks(fetch):
    connection = {'api_key': {'location': 'query', 'name': 'api_key', 'prefix': ''}}
    fetch.routes[('GET', f'{BASE}/items')] = json_response({'items': [{'id': 1}], 'next': '/sabio-web/services/items?page=2&api_key=SECRETKEY'})
    fetch.routes[('GET', f'{BASE}/items/1')] = SafeFetchError(f"request to '{BASE}/items/1?api_key=SECRETKEY' failed: boom", transient=True)
    client = _client(
        auth_type=ImportAuthType.API_KEY, credential='SECRETKEY', connection=connection,
        endpoint=_endpoint(
            list={'request': {'path': '/items'}, 'items_path': 'items', 'pagination': {'type': 'next_url', 'next_url_path': 'next'}},
            link_template='{base_url}/view/{id}',
            attachments={'enabled': True, 'items_path': 'files[*]', 'url_path': 'url'},
        ),
    )
    refs, state = client.list_page(api_source.initial_enum_state(), set(), 100)
    assert parse_qs(urlsplit(fetch.calls[0]['url']).query)['api_key'] == ['SECRETKEY']
    # The persisted next-page URL never keeps the key, even when the server echoes it.
    assert 'SECRETKEY' not in json.dumps(state)
    with pytest.raises(ConfluenceError) as error:
        client.fetch_page('1')
    assert 'SECRETKEY' not in str(error.value)
    assert error.value.transient is True
    assert error.value.__cause__ is None and error.value.__suppress_context__


def test_header_value_errors_never_echo_the_value(fetch, monkeypatch):
    def broken(*args, **kwargs):
        raise ValueError("Invalid header value b'key\\n'")

    monkeypatch.setattr(api_source, 'safe_fetch', broken)
    client = _client(auth_type=ImportAuthType.BEARER, credential='abc\n')
    with pytest.raises(ConfluenceError) as error:
        list(client.enumerate(10))
    assert str(error.value) == 'Ungültiger Header-Wert – Zugangsdaten prüfen'
    assert 'abc' not in str(error.value)


def test_invalid_credential_header_is_refused_before_the_request(fetch):
    # Not latin-1 encodable: http.client could not send it.
    client = _client(auth_type=ImportAuthType.BEARER, credential='tok€n')
    with pytest.raises(ConfluenceError) as error:
        list(client.enumerate(10))
    assert str(error.value) == 'Ungültiger Header-Wert – Zugangsdaten prüfen'
    assert error.value.transient is False
    assert fetch.calls == []


def test_invalid_config_header_names_the_header_not_the_credentials(fetch):
    client = _client(endpoint=_endpoint(list={
        'request': {'path': '/items', 'headers': {'X-Tenant': 'Bür€'}}, 'items_path': 'items', 'id_path': 'id',
    }))
    with pytest.raises(ConfluenceError) as error:
        list(client.enumerate(10))
    assert 'Zugangsdaten' not in str(error.value)
    assert "'X-Tenant'" in str(error.value) and 'Bür' not in str(error.value)
    assert fetch.calls == []


@pytest.mark.parametrize('exc', [
    ValueError("Port could not be cast to integer value as 'x'"),
    UnicodeError('encoding with \'idna\' codec failed (UnicodeError: label empty or too long)'),
    ValueError("Invalid header value b'Bearer SECRETTOK\\n'"),
])
def test_other_value_errors_are_a_generic_request_error(fetch, exc):
    # e.g. a redirect Location with an invalid port, an IDNA error in DNS:
    # not a credential problem.
    fetch.routes[('GET', f'{BASE}/items')] = exc
    client = _client(auth_type=ImportAuthType.BEARER, credential='SECRETTOK')
    with pytest.raises(ConfluenceError) as error:
        list(client.enumerate(10))
    message = str(error.value)
    assert 'Zugangsdaten' not in message
    assert 'ungültige Anfrage oder Weiterleitung' in message
    assert 'SECRETTOK' not in message and str(exc) not in message
    assert error.value.transient is False


def _login_connection():
    return {
        'token_login': {
            'request': {'method': 'POST', 'path': '/authentication/credentials', 'body': {'login': '{username}', 'key': '{password}'}},
            'token_path': 'data.key',
            'header_name': 'sabio-auth-token',
        },
    }


def test_token_login_substitutes_credentials_and_reauthenticates_once_per_token(fetch):
    tokens = iter(['tok-1', 'tok-2', 'tok-3', 'tok-4'])
    fetch.routes[('POST', f'{BASE}/authentication/credentials')] = lambda call: json_response({'data': {'key': next(tokens)}})
    seen_tokens = []
    expired = {'tok-1'}

    def items(call):
        seen_tokens.append(call['headers'].get('sabio-auth-token'))
        return json_response({}, status=401) if call['headers'].get('sabio-auth-token') in expired else _items(1)

    def logins():
        return [call for call in fetch.calls if call['url'].endswith('/authentication/credentials')]

    fetch.routes[('GET', f'{BASE}/items')] = items
    client = _client(
        auth_type=ImportAuthType.TOKEN_LOGIN, auth_username='alice', credential='s3cret', connection=_login_connection(),
    )
    assert [ref.id for ref in client.enumerate(10)] == ['1']
    assert len(logins()) == 2
    assert json.loads(logins()[0]['body']) == {'login': 'alice', 'key': 's3cret'}
    # The login never carries a credential header and never follows redirects.
    assert all(call['max_redirects'] == 0 and 'sabio-auth-token' not in call['headers'] for call in logins())
    assert seen_tokens == ['tok-1', 'tok-2']

    # Regression: a second session expiry in the same client (one chunk)
    # logs in again -- the re-login budget is per token, not per client.
    expired.add('tok-2')
    assert [ref.id for ref in client.enumerate(10)] == ['1']
    assert len(logins()) == 3
    assert seen_tokens[-2:] == ['tok-2', 'tok-3']

    # A fresh token that is rejected too fails for good, and no later call
    # logs in again (no login per record).
    fetch.routes[('GET', f'{BASE}/items')] = json_response({}, status=401)
    with pytest.raises(ApiAuthError, match='Anmeldung abgelehnt'):
        list(client.enumerate(10))
    assert len(logins()) == 4
    with pytest.raises(ApiAuthError, match='Anmeldung abgelehnt'):
        list(client.enumerate(10))
    assert len(logins()) == 4


def test_token_login_still_401_after_relogin_is_fatal(fetch):
    fetch.routes[('POST', f'{BASE}/authentication/credentials')] = lambda call: json_response({'data': {'key': 'tok'}})
    fetch.routes[('GET', f'{BASE}/items/7')] = json_response({}, status=401)
    client = _client(auth_type=ImportAuthType.TOKEN_LOGIN, auth_username='a', credential='pw', connection=_login_connection())
    with pytest.raises(ApiAuthError) as error:
        client.fetch_page('7')
    assert error.value.fatal is True and error.value.transient is False


def test_token_login_redirect_and_bad_token_are_refused(fetch):
    fetch.routes[('POST', f'{BASE}/authentication/credentials')] = SafeFetchError('exceeded max_redirects=0 fetching x')
    client = _client(auth_type=ImportAuthType.TOKEN_LOGIN, auth_username='a', credential='pw', connection=_login_connection())
    with pytest.raises(ApiAuthError, match='Weiterleitung'):
        list(client.enumerate(10))
    fetch.routes[('POST', f'{BASE}/authentication/credentials')] = json_response({'data': {'key': 'bad\ntoken'}})
    client = _client(auth_type=ImportAuthType.TOKEN_LOGIN, auth_username='a', credential='pw', connection=_login_connection())
    with pytest.raises(ApiAuthError, match='kein gültiges Token'):
        list(client.enumerate(10))
    fetch.routes[('POST', f'{BASE}/authentication/credentials')] = json_response({}, status=403)
    client = _client(auth_type=ImportAuthType.TOKEN_LOGIN, auth_username='a', credential='pw', connection=_login_connection())
    with pytest.raises(ApiAuthError, match='HTTP 403'):
        list(client.enumerate(10))


def test_oauth2_client_credentials_use_http_basic(fetch):
    token_url = 'https://sso.example.com/realms/x/protocol/openid-connect/token'
    fetch.routes[('POST', token_url)] = json_response({'access_token': 'at-1', 'expires_in': 300})
    fetch.routes[('GET', f'{BASE}/items')] = _items(1)
    client = _client(
        auth_type=ImportAuthType.OAUTH2_CLIENT, auth_username='weave', credential='client-secret',
        connection={'oauth2': {'token_url': token_url, 'scope': 'read'}},
        token_private_hosts=frozenset({'sso.example.com:443'}),
    )
    list(client.enumerate(10))
    token_call, list_call = fetch.calls
    assert token_call['headers']['Authorization'] == 'Basic ' + base64.b64encode(b'weave:client-secret').decode()
    assert parse_qs(token_call['body'].decode()) == {'grant_type': ['client_credentials'], 'scope': ['read']}
    assert b'client-secret' not in token_call['body']
    assert token_call['max_redirects'] == 0
    assert token_call['allowed_private_hosts'] == frozenset({'sso.example.com:443'})
    assert list_call['headers']['Authorization'] == 'Bearer at-1'


@pytest.mark.parametrize(('expires_in', 'reused_for'), [(1, 1), (20, 10), (30, 15), (60, 30), (300, 270)])
def test_oauth2_short_lived_token_is_reused(fetch, monkeypatch, expires_in, reused_for):
    # Regression: expires_in <= 30 used to mean "already expired", so a new
    # token was fetched before every call (doubling requests).
    now = {'t': 1000.0}
    monkeypatch.setattr(api_source.time, 'monotonic', lambda: now['t'])
    token_url = 'https://sso.example.com/token'
    tokens = iter(['at-1', 'at-2'])
    fetch.routes[('POST', token_url)] = lambda call: json_response({'access_token': next(tokens), 'expires_in': expires_in})
    fetch.routes[('GET', f'{BASE}/items')] = lambda call: _items(1)
    client = _client(
        auth_type=ImportAuthType.OAUTH2_CLIENT, auth_username='weave', credential='client-secret',
        connection={'oauth2': {'token_url': token_url}},
    )
    list(client.enumerate(10))
    now['t'] += reused_for - 0.5
    list(client.enumerate(10))
    assert fetch.urls('POST') == [token_url]
    assert [call['headers']['Authorization'] for call in fetch.calls if call['method'] == 'GET'] == ['Bearer at-1'] * 2
    now['t'] += 1
    list(client.enumerate(10))
    assert fetch.urls('POST') == [token_url, token_url]
    assert fetch.calls[-1]['headers']['Authorization'] == 'Bearer at-2'


def test_missing_auth_sub_config_is_an_error():
    with pytest.raises(ConfluenceError, match='api_key'):
        _client(auth_type=ImportAuthType.API_KEY, credential='k', connection={})


def test_endpoint_may_not_set_the_connection_credential_name():
    with pytest.raises(ConfluenceError, match='Anmeldenamen'):
        _client(
            auth_type=ImportAuthType.API_KEY, credential='k',
            connection={'api_key': {'location': 'header', 'name': 'X-Tenant'}},
            endpoint=_endpoint(list={'request': {'path': '/items', 'headers': {'X-Tenant': 'a'}}, 'items_path': 'items'}),
        )


# --- pagination ---------------------------------------------------------------------------

def test_offset_pagination_in_the_body_advances_by_items_received(fetch):
    # The server clamps the page size to 2 although 5 were requested: no
    # short-page stop, the offset advances by what arrived, total ends it.
    pages = {0: [1, 2], 2: [3, 4], 4: [5]}

    def search(call):
        body = json.loads(call['body'])
        assert body['query'] == '*' and body['paging']['limit'] == 5
        start = body['paging']['start']
        return json_response({'data': {'total': 5, 'result': [{'id': i} for i in pages[start]]}})

    fetch.routes[('POST', f'{BASE}/search')] = search
    client = _client(endpoint=_endpoint(list={
        'request': {'method': 'POST', 'path': '/search', 'body': {'query': '*'}},
        'pagination': {'type': 'offset', 'location': 'body', 'offset_param': 'paging.start', 'size_param': 'paging.limit', 'page_size': 5, 'total_path': 'data.total'},
        'items_path': 'data.result',
    }))
    assert [ref.id for ref in client.enumerate(100)] == ['1', '2', '3', '4', '5']
    assert len(fetch.calls) == 3 and client.truncated is False and client.total == 5


def test_offset_without_total_stops_on_an_empty_page_or_no_new_ids(fetch):
    def items(call):
        offset = int(parse_qs(urlsplit(call['url']).query)['offset'][0])
        return json_response({'items': [{'id': i} for i in range(offset, min(offset + 2, 3))]})

    fetch.routes[('GET', f'{BASE}/items')] = items
    client = _client(endpoint=_endpoint(list={'request': {'path': '/items'}, 'items_path': 'items', 'pagination': {'type': 'offset', 'page_size': 2}}))
    assert [ref.id for ref in client.enumerate(100)] == ['0', '1', '2']
    assert len(fetch.calls) == 3  # the empty page ends it

    # A server that ignores the offset: the second page brings no new id.
    fetch.calls.clear()
    fetch.routes[('GET', f'{BASE}/items')] = lambda call: _items(1, 2)
    assert [ref.id for ref in client.enumerate(100)] == ['1', '2']
    assert len(fetch.calls) == 2


def test_page_pagination(fetch):
    def items(call):
        page = int(parse_qs(urlsplit(call['url']).query)['p'][0])
        return json_response({'items': [{'id': f'{page}-{i}'} for i in range(2)] if page < 2 else []})

    fetch.routes[('GET', f'{BASE}/items')] = items
    client = _client(endpoint=_endpoint(list={'request': {'path': '/items'}, 'items_path': 'items', 'pagination': {'type': 'page', 'page_param': 'p', 'first_page': 0, 'size_param': None}}))
    assert [ref.id for ref in client.enumerate(100)] == ['0-0', '0-1', '1-0', '1-1']
    assert 'limit' not in fetch.calls[0]['url']


def test_cursor_pagination_stops_on_a_repeated_cursor(fetch):
    responses = [
        json_response({'items': [{'id': 1}], 'next': 'c1'}),
        json_response({'items': [{'id': 2}], 'next': 'c2'}),
        json_response({'items': [{'id': 3}], 'next': 'c2'}),
    ]
    fetch.routes[('GET', f'{BASE}/items')] = responses
    client = _client(endpoint=_endpoint(list={'request': {'path': '/items'}, 'items_path': 'items', 'pagination': {'type': 'cursor', 'cursor_path': 'next'}}))
    assert [ref.id for ref in client.enumerate(100)] == ['1', '2', '3']
    assert 'cursor' not in fetch.calls[0]['url']
    assert 'cursor=c1' in fetch.calls[1]['url'] and 'cursor=c2' in fetch.calls[2]['url']


def test_next_url_relative_is_joined_against_the_request_and_must_stay_on_origin(fetch):
    fetch.routes[('GET', f'{BASE}/items')] = json_response({'items': [{'id': 1}], 'next': '/sabio-web/services/items?page=2'})
    fetch.routes[('GET', f'{BASE}/items?page=2')] = json_response({'items': [{'id': 2}], 'next': 'https://evil.example.com/items?page=3'})
    client = _client(endpoint=_endpoint(list={'request': {'path': '/items'}, 'items_path': 'items', 'pagination': {'type': 'next_url', 'next_url_path': 'next'}}))
    state = api_source.initial_enum_state()
    refs, state = client.list_page(state, set(), 100)
    assert state['cursor']['url'] == f'{BASE}/items?page=2'
    with pytest.raises(ConfluenceError, match='anderen Host'):
        client.list_page(state, {'1'}, 100)


def test_next_url_from_the_link_header(fetch):
    fetch.routes[('GET', f'{BASE}/items')] = json_response(
        [{'id': 1}], headers={'Link': '<https://kb.example.com/sabio-web/services/items?page=2>; rel="next", <x>; rel="last"'},
    )
    fetch.routes[('GET', f'{BASE}/items?page=2')] = json_response([{'id': 2}])
    client = _client(endpoint=_endpoint(list={'request': {'path': '/items'}, 'items_path': '$', 'pagination': {'type': 'next_url', 'next_url_source': 'link_header'}}))
    assert [ref.id for ref in client.enumerate(100)] == ['1', '2']


def test_item_cap_and_a_changing_total_truncate(fetch):
    fetch.routes[('GET', f'{BASE}/items')] = _items(1, 2, 3)
    client = _client()
    assert [ref.id for ref in client.enumerate(2)] == ['1', '2']
    assert client.truncated is True

    responses = [
        json_response({'total': 4, 'items': [{'id': 1}, {'id': 2}]}),
        json_response({'total': 3, 'items': [{'id': 3}]}),
    ]
    fetch.routes[('GET', f'{BASE}/items')] = responses
    client = _client(endpoint=_endpoint(list={'request': {'path': '/items'}, 'items_path': 'items', 'pagination': {'type': 'offset', 'page_size': 2, 'total_path': 'total'}}))
    assert [ref.id for ref in client.enumerate(100)] == ['1', '2', '3']
    assert client.truncated is True


def test_list_page_is_resumable_and_never_mutates_its_input(fetch):
    def items(call):
        offset = int(parse_qs(urlsplit(call['url']).query).get('offset', ['0'])[0])
        return json_response({'items': [{'id': i, 'v': f'v{i}'} for i in range(offset, min(offset + 2, 5))]})

    fetch.routes[('GET', f'{BASE}/items')] = items
    endpoint = _endpoint(list={'request': {'path': '/items'}, 'items_path': 'items', 'version_path': 'v', 'pagination': {'type': 'offset', 'page_size': 2}})
    state = api_source.initial_enum_state()
    snapshot = json.loads(json.dumps(state))
    refs, next_state = _client(endpoint=endpoint).list_page(state, set(), 100)
    assert state == snapshot
    assert next_state['cursor'] == {'offset': 2} and next_state['requests'] == 1
    # List versions are salted with the mapping key (see ApiClient._version).
    assert refs[0].version == _client(endpoint=endpoint)._version('v0') != api_source.version_hash('v0')
    seen = {ref.id for ref in refs}
    # A new client (next chunk) continues from the persisted position.
    while not next_state['done']:
        more, next_state = _client(endpoint=endpoint).list_page(json.loads(json.dumps(next_state)), seen, 100)
        seen.update(ref.id for ref in more)
    assert seen == {'0', '1', '2', '3', '4'}


def test_unsafe_ids_are_skipped_with_a_note_and_others_are_quoted(fetch):
    fetch.routes[('GET', f'{BASE}/items')] = json_response({'items': [{'id': '..'}, {'id': '../x'}, {'id': '.'}, {'id': ''}, {'id': 'a\nb'}, {'id': 'x' * 513}]})
    client = _client()
    assert [ref.id for ref in client.enumerate(100)] == ['../x']
    assert len(client.notes) == 5  # every refused id leaves a note
    fetch.routes[('GET', f'{BASE}/items/..%2Fx')] = json_response({'title': 'X', 'body': '<p>x</p>'})
    page = client.fetch_page('../x')
    assert page.title == 'X'
    assert fetch.calls[-1]['url'] == f'{BASE}/items/..%2Fx'
    with pytest.raises(ConfluenceError):
        client.fetch_page('..')


def test_id_in_query_and_body_is_substituted(fetch):
    fetch.routes[('POST', f'{BASE}/get')] = lambda call: json_response({'r': {'title': 'T', 'body': 'b'}})
    client = _client(endpoint=_endpoint(
        detail={'request': {'method': 'POST', 'path': '/get', 'query': {'q': 'id:{id}'}, 'body': {'ids': ['{id}'], 'keep': 'x{id}'}}},
        record_path='r',
    ))
    client.fetch_page('a&b')
    call = fetch.calls[-1]
    assert parse_qs(urlsplit(call['url']).query) == {'q': ['id:a&b']}
    assert json.loads(call['body']) == {'ids': ['a&b'], 'keep': 'x{id}'}


# --- records ------------------------------------------------------------------------------

def test_detail_errors_skip_statuses_success_path_and_non_json(fetch):
    client = _client(endpoint=_endpoint(success_path='ok', detail={'request': {'path': '/items/{id}'}, 'skip_statuses': [403, 404]}))
    fetch.routes[('GET', f'{BASE}/items/1')] = json_response({}, status=403)
    with pytest.raises(ApiSkipped) as skipped:
        client.fetch_page('1')
    assert skipped.value.status_code == 403
    fetch.routes[('GET', f'{BASE}/items/2')] = json_response({'ok': False, 'title': 'x', 'body': 'y'})
    with pytest.raises(ConfluenceError, match='success = false'):
        client.fetch_page('2')
    fetch.routes[('GET', f'{BASE}/items/3')] = raw_response(b'<html>login</html>', content_type='text/html')
    with pytest.raises(ConfluenceError, match='kein JSON'):
        client.fetch_page('3')
    fetch.routes[('GET', f'{BASE}/items/4')] = json_response({}, status=503)
    with pytest.raises(ConfluenceError) as transient:
        client.fetch_page('4')
    assert transient.value.transient is True


def test_deeply_nested_json_is_reported_as_not_json(fetch):
    # json.loads raises RecursionError (not JSONDecodeError) on
    # [[[[...]]]]; it must surface as the readable "kein JSON" error that
    # /test and /api-preview report, never an unhandled exception.
    fetch.routes[('GET', f'{BASE}/items/1')] = raw_response(b'[' * 200_000 + b']' * 200_000, content_type='application/json')
    with pytest.raises(ConfluenceError, match='kein JSON'):
        _client().fetch_page('1')


def test_record_mapping_versions_and_conversion(fetch):
    fetch.routes[('GET', f'{BASE}/items/9')] = json_response({
        'title': 'Hello <World>', 'body': '<h1>Head</h1><p>Text &amp; more</p>', 'updated': '2026-01-02',
        'tags': ['a', 'b', 'a', ''], 'meta': {'lang': 'de', 'views': [{'t': 'V1'}, {'t': 'V2'}], 'obj': {'x': 1}},
    })
    client = _client(endpoint=_endpoint(
        updated_path='updated', tags_path='tags', link_template='https://ui.example.com/a/{id}',
        metadata=[{'key': 'language', 'path': 'meta.lang'}, {'key': 'views', 'path': 'meta.views[*].t'}, {'key': 'raw', 'path': 'meta.obj'}],
    ))
    page = client.fetch_page('9')
    record = client.record('9')
    assert page.version == client._version('2026-01-02')
    assert page.url == 'https://ui.example.com/a/9'
    assert record.tags == ['a', 'b']
    assert record.metadata == {'language': 'de', 'views': ['V1', 'V2'], 'raw': '{"x": 1}'}
    conversion, provenance = convert_api_record(page, record, import_run_id='run-1')
    end = conversion.markdown.find('\n---\n', 4)
    meta = yaml.safe_load(conversion.markdown[4:end + 1])
    assert meta['title'] == 'Hello <World>'
    assert meta['source'] == 'https://ui.example.com/a/9'
    assert meta['api_source'] == 'KB' and meta['external_id'] == '9' and meta['external_version'] == '2026-01-02'
    assert meta['fetched_at'].endswith('Z') and meta['import_run'] == 'run-1'
    assert meta['content_hash'] == record.content_hash and meta['language'] == 'de'
    assert '# Head' in conversion.markdown and 'Text & more' in conversion.markdown
    assert provenance['source_kind'] == 'api' and provenance['source_url'] == 'https://ui.example.com/a/9'
    assert provenance['external_id'] == '9'

    # Without a list version or updated value: a hash over content, title,
    # tags and mapped metadata.
    fetch.routes[('GET', f'{BASE}/items/10')] = json_response({'title': 'T', 'body': '<p>x</p>'})
    client = _client()
    assert client.fetch_page('10').version == client._version({'content': '<p>x</p>', 'title': 'T', 'tags': [], 'metadata': {}})
    # With a list version: the primed list hash wins over updated.
    client = _client(endpoint=_endpoint(updated_path='updated', list={'request': {'path': '/items'}, 'items_path': 'items', 'version_path': 'v'}))
    fetch.routes[('GET', f'{BASE}/items/9')] = json_response({'title': 'x', 'body': 'y', 'updated': 'u'})
    client.prime('9', 'List title', api_source.version_hash('L1'))
    assert client.fetch_page('9').version == api_source.version_hash('L1')


def test_markdown_and_text_formats_and_empty_bodies(fetch):
    fetch.routes[('GET', f'{BASE}/items/1')] = json_response({'title': 'T', 'body': '# Already *markdown*'})
    client = _client(endpoint=_endpoint(content_format='markdown'))
    conversion, _ = convert_api_record(client.fetch_page('1'), client.record('1'), import_run_id='r')
    assert conversion.markdown.endswith('# Already *markdown*\n')

    fetch.routes[('GET', f'{BASE}/items/2')] = json_response({'title': 'T', 'body': '# not a heading\nline *two*\n\nsecond'})
    client = _client(endpoint=_endpoint(content_format='text'))
    conversion, _ = convert_api_record(client.fetch_page('2'), client.record('2'), import_run_id='r')
    assert '\\# not a heading  \nline \\*two\\*\n\nsecond' in conversion.markdown

    fetch.routes[('GET', f'{BASE}/items/3')] = json_response({'title': 'T', 'body': '   '})
    client = _client()
    with pytest.raises(ConfluenceError, match='keinen Inhalt'):
        convert_api_record(client.fetch_page('3'), client.record('3'), import_run_id='r')


# --- attachments ----------------------------------------------------------------------------

def test_cross_origin_download_goes_without_credentials_and_private_hosts(fetch):
    fetch.routes[('GET', f'{BASE}/items/1')] = json_response({
        'title': 'T', 'body': '<p>x</p>',
        'files': [{'id': 'f1', 'name': 'report.pdf', 'url': 'https://storage.example.net/b/report.pdf?X-Sig=abc'},
                  {'id': 'f2', 'name': 'logo', 'mime': 'image/png', 'url': '/files/f2'}],
    })
    fetch.routes[('GET', 'https://storage.example.net/b/report.pdf?X-Sig=abc')] = raw_response(PDF)
    fetch.routes[('GET', f'{BASE}/files/f2')] = raw_response(PNG)
    client = _client(
        auth_type=ImportAuthType.BEARER, credential='tok', allowed_private_hosts=frozenset({'kb.example.com:443'}),
        endpoint=_endpoint(attachments={'enabled': True, 'items_path': 'files[*]', 'filename_path': 'name', 'media_type_path': 'mime', 'url_path': 'url'}),
    )
    client.fetch_page('1')
    first, second = list(client.iter_attachments('1'))
    # Stable, credential-free identifiers -- never the signed URL.
    assert first.download_url == f'{BASE}#attachment-f1'
    assert second.filename == 'logo.png'  # extension from the media type
    assert first.fetch_bytes() == PDF
    storage_call = fetch.calls[-1]
    assert 'Authorization' not in storage_call['headers']
    assert storage_call['allowed_private_hosts'] == frozenset()
    assert second.fetch_bytes() == PNG
    assert fetch.calls[-1]['headers']['Authorization'] == 'Bearer tok'
    assert fetch.calls[-1]['allowed_private_hosts'] == frozenset({'kb.example.com:443'})


# --- Serviceware Knowledge preset, end to end -------------------------------------------------

SABIO_TEXT = {
    'success': True,
    'data': {'result': {
        'id': 'T1',
        'title': 'Passwort zurücksetzen',
        'treePath': 'IT > Konten',
        'lastModified': '2026-03-01T10:00:00Z',
        'created': '2025-01-01T00:00:00Z',
        'validFrom': None,
        'lastModifiedBy': {'login': 'jdoe'},
        'branches': [{'title': 'Intern', 'language': 'de'}],
        'fragments': [
            {
                'id': 'FR1',
                'tags': ['Konto', 'Passwort'],
                'content': (
                    '<p>So geht es:</p>'
                    '<p><img data-sabio-file-id="F-IMG" src="sabio://placeholder" alt="Screenshot"></p>'
                    '<p><a data-sabio-file-id="F-DOC" href="#">Anleitung</a></p>'
                    '<object data-sabio-file-id="F-VID"></object>'
                    '<p><a href="https://weave-artifact.invalid/F-SECRET">sneaky</a></p>'
                ),
            },
            {'id': 'FR2', 'tags': ['Passwort'], 'content': '<p>Fertig.</p>'},
        ],
    }},
}


def _sabio_routes(fetch, *, step_two=None):
    fetch.routes.update({
        ('POST', f'{BASE}/text/search'): lambda call: json_response({
            'success': True,
            'data': {'total': 1, 'start': json.loads(call['body'])['start'], 'result': [{'id': 'T1', 'title': 'Passwort zurücksetzen', 'lastModified': 'x'}] if json.loads(call['body'])['start'] == 0 else []},
        }),
        ('GET', f'{BASE}/text/T1'): json_response(SABIO_TEXT),
        ('GET', f'{BASE}/relation/textelement/FR1'): json_response({'success': True, 'data': {'result': [
            {'id': 'F-ATT', 'entityType': 'file', 'relationType': 'attached', 'entityDetails': {'id': 'F-ATT', 'mimeType': 'application/pdf', 'size': 13}},
            {'id': 'TE-9', 'entityType': 'textelement', 'relationType': 'linked', 'entityDetails': {'id': 'TE-9'}},
            {'id': 'F-IMG', 'entityType': 'file', 'relationType': 'embedded', 'entityDetails': {'id': 'F-IMG'}},
        ]}}),
        ('GET', f'{BASE}/relation/textelement/FR2'): json_response({'success': True, 'data': {'result': []}}),
        ('GET', f'{BASE}/fm/F-IMG'): json_response({'success': True, 'data': {'result': {'filename': 'screen shot', 'mimeType': 'image/png', 'size': 40}}}),
        ('GET', f'{BASE}/fm/F-DOC'): json_response({'success': True, 'data': {'result': {'filename': 'anleitung.pdf', 'mimeType': 'application/pdf'}}}),
        ('GET', f'{BASE}/fm/F-VID'): json_response({'success': False}, status=403),
        ('GET', f'{BASE}/fm/F-ATT'): json_response({'success': True, 'data': {'result': {'filename': 'richtlinie.pdf'}}}),
    })
    counter = {'n': 0}

    def token(call):
        counter['n'] += 1
        file_id = call['url'].split('/fm/resource/', 1)[1].split('?', 1)[0]
        return json_response({'success': True, 'data': {'result': {'jwt': 'x', 'relativeUrl': f'/fm/resource/JWT-{file_id}-{counter["n"]}'}}})

    fetch.routes[('POST', f'{BASE}/fm/resource/F-IMG')] = token
    fetch.routes[('POST', f'{BASE}/fm/resource/F-DOC')] = token
    fetch.routes[('POST', f'{BASE}/fm/resource/F-ATT')] = token
    fetch.routes[('GET', f'{BASE}/fm/resource/JWT-F-IMG-1')] = raw_response(PNG, content_type='image/png')
    fetch.routes[('GET', f'{BASE}/fm/resource/JWT-F-DOC-2')] = step_two or raw_response(PDF)
    fetch.routes[('GET', f'{BASE}/fm/resource/JWT-F-DOC-3')] = raw_response(PDF)
    return counter


def _sabio_client():
    preset = api_presets.get_preset('serviceware_knowledge')
    return _client(
        endpoint=preset['endpoint'], connection=preset['connection'], auth_type=ImportAuthType.API_KEY, credential='KEY-1',
        connection_name='Serviceware Knowledge',
    )


def test_sabio_preset_end_to_end(fetch):
    _sabio_routes(fetch)
    client = _sabio_client()
    refs = list(client.enumerate(5000))
    assert [ref.id for ref in refs] == ['T1']
    search_body = json.loads(fetch.calls[0]['body'])
    assert search_body['start'] == 0 and search_body['limit'] == 100 and search_body['query'] == '*'
    assert fetch.calls[0]['headers']['sabio-auth-token'] == 'KEY-1'
    assert len(fetch.urls('POST')) == 1  # offset 1 >= total 1: no second request

    page = client.fetch_page('T1')
    assert fetch.calls[-1]['url'] == f'{BASE}/text/T1?mode=view'
    record = client.record('T1')
    assert page.title == 'Passwort zurücksetzen'
    # E3: no list version, no updated_path -> hash over content, title, tags
    # and mapped metadata (title/tag/tree changes need not move the content)
    assert page.version == client._version(
        {'content': record.content, 'title': record.title, 'tags': record.tags, 'metadata': record.metadata},
    )
    assert record.tags == ['Konto', 'Passwort']
    assert record.metadata['content_views'] == ['Intern'] and record.metadata['language'] == ['de']
    assert record.metadata['tree_path'] == 'IT > Konten' and record.metadata['author'] == 'jdoe'
    assert 'valid_from' not in record.metadata

    conversion, provenance = convert_api_record(page, record, import_run_id='run-9')
    assert 'source_url' not in provenance and provenance['source_kind'] == 'api'
    assert 'sabio://placeholder' not in conversion.markdown
    assert 'F-SECRET' not in conversion.markdown  # author-supplied placeholder neutralised

    attachments = list(client.iter_attachments('T1'))
    # html references first, then the relation lookup (filtered, deduped)
    assert [item.id for item in attachments] == ['F-IMG', 'F-DOC', 'F-VID', 'F-ATT']
    by_id = {item.id: item for item in attachments}
    assert by_id['F-IMG'].filename == 'screen shot.png'
    assert by_id['F-ATT'].filename == 'richtlinie.pdf' and by_id['F-ATT'].size_bytes == 13
    assert by_id['F-DOC'].download_url == f'{BASE}/fm/resource/F-DOC'
    assert all('JWT' not in item.download_url and '?' not in item.download_url for item in attachments)
    # cached: a second listing makes no calls
    calls_before = len(fetch.calls)
    assert [item.id for item in client.iter_attachments('T1')] == ['F-IMG', 'F-DOC', 'F-VID', 'F-ATT']
    assert len(fetch.calls) == calls_before

    assert by_id['F-IMG'].fetch_bytes() == PNG
    token_call = fetch.calls[-2]
    assert token_call['method'] == 'POST' and parse_qs(urlsplit(token_call['url']).query) == {'download': ['true'], 'preview': ['false']}
    assert fetch.calls[-1]['url'] == f'{BASE}/fm/resource/JWT-F-IMG-1'
    # The failed metadata call skips that one attachment with an error.
    with pytest.raises(ConfluenceError, match='HTTP 403'):
        by_id['F-VID'].fetch_bytes()

    # The worker resolves the placeholders with what it stored.
    stored = {'F-IMG': 'screen_shot.png', 'F-DOC': 'anleitung.pdf'}
    markdown = resolve_artifact_refs(conversion.markdown, stored)
    assert '![Screenshot](artifacts/screen_shot.png)' in markdown
    assert '[Anleitung](artifacts/anleitung.pdf)' in markdown
    assert 'Anhang' in markdown  # the object reference was not stored: plain label
    assert 'weave-artifact' not in markdown
    # Not stored at all (include_attachments off): only the labels remain.
    plain = resolve_artifact_refs(conversion.markdown, {})
    assert 'artifacts/' not in plain and 'Anleitung' in plain and 'weave-artifact' not in plain


def test_sabio_version_moves_with_title_tags_and_metadata_only_changes(fetch):
    _sabio_routes(fetch)
    client = _sabio_client()
    version = client.fetch_page('T1').version
    assert client.fetch_page('T1').version == version  # unchanged: same version
    changed = copy.deepcopy(SABIO_TEXT)
    changed['data']['result']['title'] = 'Passwort neu setzen'
    fetch.routes[('GET', f'{BASE}/text/T1')] = json_response(changed)
    assert client.fetch_page('T1').version != version
    changed = copy.deepcopy(SABIO_TEXT)
    changed['data']['result']['fragments'][1]['tags'] = ['Passwort', 'Urlaub']
    fetch.routes[('GET', f'{BASE}/text/T1')] = json_response(changed)
    assert client.fetch_page('T1').version != version


def test_sabio_failed_relation_lookup_keeps_the_other_attachments(fetch):
    _sabio_routes(fetch)
    fetch.routes[('GET', f'{BASE}/relation/textelement/FR1')] = json_response({'success': False}, status=500)
    client = _sabio_client()
    client.fetch_page('T1')
    # The listing is reported incomplete (so a refresh never treats the
    # shorter list as a change); the html references survive in `partial`.
    with pytest.raises(AttachmentListingIncomplete) as incomplete:
        client.iter_attachments('T1')
    assert [item.id for item in incomplete.value.partial] == ['F-IMG', 'F-DOC', 'F-VID']
    assert 'Anhangsliste FR1' in str(incomplete.value) and 'HTTP 500' in str(incomplete.value)
    assert incomplete.value.transient is True
    # Not cached: the next call retries the lookup and may complete.
    fetch.routes.pop(('GET', f'{BASE}/relation/textelement/FR1'))
    _sabio_routes(fetch)
    assert len(list(client.iter_attachments('T1'))) > 3

    # Rejected credentials still abort the listing.
    fetch.routes[('GET', f'{BASE}/relation/textelement/FR1')] = json_response({'success': False}, status=401)
    client = _sabio_client()
    client.fetch_page('T1')
    with pytest.raises(ApiAuthError):
        list(client.iter_attachments('T1'))


def test_sabio_download_step_two_restarts_once_with_a_fresh_token(fetch):
    _sabio_routes(fetch, step_two=json_response({}, status=410))
    client = _sabio_client()
    client.fetch_page('T1')
    by_id = {item.id: item for item in client.iter_attachments('T1')}
    by_id['F-IMG'].fetch_bytes()  # token 1
    assert by_id['F-DOC'].fetch_bytes() == PDF  # token 2 fails, token 3 works
    token_urls = [url for url in fetch.urls('GET') if '/fm/resource/JWT' in url]
    assert token_urls == [f'{BASE}/fm/resource/JWT-F-IMG-1', f'{BASE}/fm/resource/JWT-F-DOC-2', f'{BASE}/fm/resource/JWT-F-DOC-3']


def test_sabio_download_errors_never_show_the_token_url(fetch):
    counter = _sabio_routes(fetch)
    fetch.routes[('GET', f'{BASE}/fm/resource/JWT-F-DOC-2')] = SafeFetchError(f"request to '{BASE}/fm/resource/JWT-F-DOC-2' failed: reset", transient=True)
    fetch.routes[('GET', f'{BASE}/fm/resource/JWT-F-DOC-3')] = SafeFetchError(f"request to '{BASE}/fm/resource/JWT-F-DOC-3' failed: reset", transient=True)
    client = _sabio_client()
    client.fetch_page('T1')
    by_id = {item.id: item for item in client.iter_attachments('T1')}
    by_id['F-IMG'].fetch_bytes()
    with pytest.raises(ConfluenceError) as error:
        by_id['F-DOC'].fetch_bytes()
    assert 'JWT' not in str(error.value)
    assert '/fm/resource/F-DOC' in str(error.value)
    assert counter['n'] == 3  # at most one restart from step 1


def test_preview_lists_attachments_without_any_attachment_call(fetch):
    _sabio_routes(fetch)
    preset = api_presets.get_preset('serviceware_knowledge')
    client = _client(
        endpoint=preset['endpoint'], connection=preset['connection'], auth_type=ImportAuthType.API_KEY, credential='KEY-1',
        request_budget=6, deadline=None, list_page_size_cap=10,
    )
    result = api_source.run_preview(client, max_records=3)
    assert result['ok'] is True and result['total'] == 1 and result['items_on_first_page'] == 1
    assert json.loads(fetch.calls[0]['body'])['limit'] == 10
    sample = result['samples'][0]
    assert sample['title'] == 'Passwort zurücksetzen' and sample['error'] is None
    assert [item['id'] for item in sample['attachments']] == ['F-IMG', 'F-DOC', 'F-VID']
    assert 'weave-artifact' not in sample['markdown'] and sample['markdown'].startswith('---\n')
    assert sample['tags'] == ['Konto', 'Passwort']
    assert all('/fm/' not in url and '/relation/' not in url for url in fetch.urls())
    assert 'KEY-1' not in json.dumps(result)


def test_preview_budget_returns_partial_samples(fetch):
    fetch.routes[('GET', f'{BASE}/items')] = _items(1, 2, 3)
    for item_id in (1, 2, 3):
        fetch.routes[('GET', f'{BASE}/items/{item_id}')] = json_response({'title': f'T{item_id}', 'body': 'b'})
    result = api_source.run_preview(_client(request_budget=2), max_records=3)
    assert result['ok'] is False and 'Anfragelimit' in result['detail']
    assert [sample['id'] for sample in result['samples']] == ['1']


# --- helpers ------------------------------------------------------------------------------

def test_reserved_frontmatter_keys_cover_the_contract_schema():
    for candidate in Path(__file__).resolve().parents:
        schema_path = candidate / 'contracts' / 'frontmatter.schema.json'
        if schema_path.exists():
            break
    else:
        pytest.skip('contracts/ not shipped')
    properties = set(json.loads(schema_path.read_text())['properties'])
    assert properties <= RESERVED_FRONTMATTER_KEYS
    assert {'api_source', 'external_id', 'external_version', 'fetched_at', 'content_hash', 'collection', 'tags'} <= RESERVED_FRONTMATTER_KEYS


def test_presets_validate_against_the_schemas():
    for preset in api_presets.list_presets():
        ApiEndpointConfig.model_validate(preset['endpoint'])
        ApiConnectionConfig.model_validate(preset['connection'])
        assert preset['default_auth_type'] in preset['auth_types']


def test_private_host_entries_for_api_connections():
    assert website.private_hosts_for(kind='api', base_url='https://kb.corp', allow_private_target=True, global_allowlist=[]) == frozenset({'kb.corp:443'})
    assert website.private_hosts_for(kind='api', base_url='http://kb.corp:8080/x', allow_private_target=True, global_allowlist=['a:1']) == frozenset({'a:1', 'kb.corp:8080'})
    assert website.private_hosts_for(kind='api', base_url='https://kb.corp', allow_private_target=False, global_allowlist=[]) == frozenset()
    # A website release is bound to the effective port too.
    assert website.private_hosts_for(kind='website', base_url='https://kb.corp', allow_private_target=True, global_allowlist=[]) == frozenset({'kb.corp:443'})
    assert api_source.oauth_private_hosts(token_url='https://kb.corp/token', base_url='https://kb.corp', allow_private_target=True, global_allowlist=[]) == frozenset({'kb.corp:443'})
    assert api_source.oauth_private_hosts(token_url='https://sso.corp/token', base_url='https://kb.corp', allow_private_target=True, global_allowlist=[]) == frozenset()
    assert api_source.oauth_private_hosts(token_url='https://sso.corp/token', base_url='https://kb.corp', allow_private_target=False, global_allowlist=['sso.corp:443']) == frozenset({'sso.corp:443'})


def test_connection_test_reports_private_target_blocked_from_real_safe_fetch(monkeypatch):
    # The real safe_fetch (only DNS faked): a non-public target yields the
    # structured code, whatever safe_fetch's message wording is (902d6f7f).
    monkeypatch.setattr(
        socket, 'getaddrinfo', lambda host, *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.5', 0))],
    )
    ok, detail, code = _client().test_connection()
    assert not ok and code == 'private_target_blocked'
    assert '10.0.0.5' not in detail


def test_connection_test_other_failures_carry_no_code(fetch):
    fetch.routes[('GET', f'{BASE}/')] = SafeFetchError('request timed out', transient=True)
    ok, detail, code = _client().test_connection()
    assert not ok and code is None and 'timed out' in detail
    fetch.routes[('GET', f'{BASE}/')] = json_response({}, status=503)
    ok, detail, code = _client().test_connection()
    assert not ok and code is None and 'HTTP 503' in detail


def test_fetch_context_and_unsupported_methods():
    client = _client()
    context = client.fetch_context('1')
    assert context.space_key is None and context.ancestor_titles == []
    assert list(client.iter_children('1')) == []
    with pytest.raises(ConfluenceError):
        client.resolve_space_root('x')


# --- review regressions ---------------------------------------------------------------------

def _offset_items(count):
    def items(call):
        offset = int(parse_qs(urlsplit(call['url']).query).get('offset', ['0'])[0])
        return json_response({'items': [{'id': i} for i in range(offset, min(offset + 2, count))]})
    return items


def _offset_client():
    return _client(endpoint=_endpoint(list={'request': {'path': '/items'}, 'items_path': 'items', 'pagination': {'type': 'offset', 'page_size': 2}}))


def test_a_list_of_exactly_max_items_is_not_truncated(fetch):
    fetch.routes[('GET', f'{BASE}/items')] = _offset_items(4)
    client = _offset_client()
    assert [ref.id for ref in client.enumerate(4)] == ['0', '1', '2', '3']
    assert client.truncated is False
    client = _offset_client()
    assert [ref.id for ref in client.enumerate(3)] == ['0', '1', '2']
    assert client.truncated is True


def test_a_re_read_page_of_known_ids_does_not_end_the_enumeration(fetch):
    # A resumed chunk re-reads the page whose ids are already in the frontier.
    fetch.routes[('GET', f'{BASE}/items')] = _offset_items(5)
    client = _offset_client()
    state = {**api_source.initial_enum_state(), 'cursor': {'offset': 2}, 'requests': 1}
    refs, state = client.list_page(state, {'0', '1', '2', '3'}, 100)
    assert refs == [] and state['done'] is False and state['cursor'] == {'offset': 4}
    refs, state = client.list_page(state, {'0', '1', '2', '3'}, 100)
    assert [ref.id for ref in refs] == ['4']


def test_an_api_ignoring_the_paging_parameters_stops_on_a_repeated_page(fetch):
    fetch.routes[('GET', f'{BASE}/items')] = _items(1, 2)
    client = _offset_client()
    assert [ref.id for ref in client.enumerate(100)] == ['1', '2']
    # Stopped after the repeat, but never a complete view (missing-record
    # detection stays off): the API may hold more than one page.
    assert len(fetch.calls) == 2 and client.truncated is True


def test_a_cycling_api_stops_as_truncated_instead_of_running_to_the_request_cap(fetch):
    # Cursors alternating c1, c2, c1, ... (and pages alternating
    # their content) never repeat the PREVIOUS page, so only the set of
    # pages seen in this enumeration ends the loop -- after the first
    # repeat, not after MAX_LIST_REQUESTS.
    def cycling_cursor(call):
        cursor = parse_qs(urlsplit(call['url']).query).get('cursor', [''])[0]
        return json_response({'items': [{'id': 'b' if cursor == 'c1' else 'a'}], 'next': 'c2' if cursor == 'c1' else 'c1'})

    fetch.routes[('GET', f'{BASE}/items')] = cycling_cursor
    client = _client(endpoint=_endpoint(list={'request': {'path': '/items'}, 'items_path': 'items', 'pagination': {'type': 'cursor', 'cursor_path': 'next'}}))
    assert [ref.id for ref in client.enumerate(100)] == ['a', 'b']
    assert len(fetch.calls) == 3 and client.truncated is True

    fetch.calls.clear()
    fetch.routes[('GET', f'{BASE}/items')] = lambda call: _items(int(parse_qs(urlsplit(call['url']).query)['p'][0]) % 2)
    client = _client(endpoint=_endpoint(list={'request': {'path': '/items'}, 'items_path': 'items', 'pagination': {'type': 'page', 'page_param': 'p', 'first_page': 0, 'size_param': None}}))
    assert [ref.id for ref in client.enumerate(100)] == ['0', '1']
    assert len(fetch.calls) == 3 and client.truncated is True


def test_the_cycle_memory_survives_a_chunk_boundary_and_is_dropped_when_done(fetch):
    def cycling_cursor(call):
        cursor = parse_qs(urlsplit(call['url']).query).get('cursor', [''])[0]
        return json_response({'items': [{'id': 'b' if cursor == 'c1' else 'a'}], 'next': 'c2' if cursor == 'c1' else 'c1'})

    fetch.routes[('GET', f'{BASE}/items')] = cycling_cursor
    endpoint = _endpoint(list={'request': {'path': '/items'}, 'items_path': 'items', 'pagination': {'type': 'cursor', 'cursor_path': 'next'}})
    state, seen = api_source.initial_enum_state(), set()
    while not state['done']:
        # Every page in a new chunk: state goes through the JSON column.
        refs, state = _client(endpoint=endpoint).list_page(json.loads(json.dumps(state)), seen, 100)
        seen.update(ref.id for ref in refs)
    assert seen == {'a', 'b'} and state['truncated'] is True and state['requests'] == 3
    assert 'seen_pages' not in state


def test_fewer_ids_than_the_reported_total_or_a_missing_list_is_incomplete(fetch):
    endpoint = _endpoint(list={'request': {'path': '/items'}, 'items_path': 'items', 'pagination': {'type': 'offset', 'page_size': 2, 'total_path': 'total'}})
    # A repeated page while the total promises more.
    fetch.routes[('GET', f'{BASE}/items')] = json_response({'total': 5, 'items': [{'id': 1}, {'id': 2}]})
    client = _client(endpoint=endpoint)
    assert [ref.id for ref in client.enumerate(100)] == ['1', '2'] and client.truncated is True
    # A later page without the list.
    fetch.routes[('GET', f'{BASE}/items')] = [
        json_response({'total': 5, 'items': [{'id': 1}, {'id': 2}]}), json_response({'total': 5, 'results': []}),
    ]
    client = _client(endpoint=endpoint)
    assert [ref.id for ref in client.enumerate(100)] == ['1', '2'] and client.truncated is True
    assert any('ohne Liste' in note for note in client.notes)
    # The first page without the list is a configuration error.
    fetch.routes[('GET', f'{BASE}/items')] = json_response({'total': 5, 'results': []})
    with pytest.raises(ConfluenceError, match="keine Liste unter 'items'"):
        list(_client(endpoint=endpoint).enumerate(100))
    # An empty list is a complete, empty listing.
    fetch.routes[('GET', f'{BASE}/items')] = json_response({'total': 0, 'items': []})
    client = _client(endpoint=endpoint)
    assert list(client.enumerate(100)) == [] and client.truncated is False


def test_download_url_resolution(fetch):
    attachments = {'enabled': True, 'items_path': 'files[*]', 'url_path': 'url'}
    client = _client(endpoint=_endpoint(attachments=attachments))
    # Default 'base_url': Serviceware Knowledge's relativeUrl is appended to the base URL.
    assert client._resolve_download_url('/fm/resource/JWT', 'D') == f'{BASE}/fm/resource/JWT'
    assert client._resolve_download_url('files/a.pdf', 'D') == f'{BASE}/files/a.pdf'
    assert client._resolve_download_url('https://cdn.example.net/a.pdf', 'D') == 'https://cdn.example.net/a.pdf'
    origin = _client(endpoint=_endpoint(attachments={**attachments, 'download_url_base': 'origin'}))
    assert origin._resolve_download_url('/download/a.pdf', 'D') == 'https://kb.example.com/download/a.pdf'
    assert origin._resolve_download_url('files/a.pdf', 'D') == f'{BASE}/files/a.pdf'
    for bad in ('//evil.example.com/a', 'ftp://x/a', 'https://u:p@x/a', '?x=1', 'a b'):
        with pytest.raises(ConfluenceError, match='ungültige Download-Adresse'):
            client._resolve_download_url(bad, 'D')


def test_an_invalid_port_is_not_reported_as_a_credential_problem(fetch):
    client = _client(base_url='https://kb.example.com:99999/api')
    with pytest.raises(ConfluenceError) as error:
        list(client.enumerate(10))
    assert 'ungültige Adresse' in str(error.value) and 'Zugangsdaten' not in str(error.value)
    assert fetch.calls == []


def test_the_mapping_key_covers_every_mapping_field():
    base = _endpoint(list={'request': {'path': '/items'}, 'items_path': 'items', 'title_path': 'title'})
    key = _client(endpoint=base)._version('v')
    for change in (
        {'list': {**base['list'], 'title_path': 'name'}}, {'title_path': 'name'}, {'content_paths': ['text']},
        {'content_format': 'text'}, {'tags_path': 'tags[*]'}, {'metadata': [{'key': 'lang', 'path': 'lang'}]},
        {'link_template': 'https://ui.example.com/{id}'}, {'record_path': 'data'}, {'updated_path': 'modified'},
    ):
        assert _client(endpoint={**base, **change})._version('v') != key, change
    # Request-only changes are not mapping changes.
    assert _client(endpoint={**base, 'detail': {'request': {'path': '/items/{id}', 'query': {'mode': 'view'}}}})._version('v') == key
