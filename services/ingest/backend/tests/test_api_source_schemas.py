"""Schema rules of API sources (app/schemas/import_.py) that need no client."""

import pytest

from app.schemas.import_ import ApiConnectionConfig, ApiEndpointConfig, body_key_names
from app.services import api_presets


def _endpoint() -> dict:
    return api_presets.get_preset('serviceware_knowledge')['endpoint']


def test_every_shipped_preset_validates():
    for preset in api_presets.list_presets():
        ApiEndpointConfig.model_validate(preset['endpoint'])
        ApiConnectionConfig.model_validate(preset['connection'])


def test_body_key_names_walks_nested_objects_and_arrays():
    body = {'query': '*', 'sort': [{'property': 'id'}], 'outer': {'inner': [[{'deep': 1}]]}}
    assert sorted(body_key_names(body)) == ['deep', 'inner', 'outer', 'property', 'query', 'sort']
    assert body_key_names(None) == []
    assert body_key_names(['a', 1, None]) == []


@pytest.mark.parametrize('label, place', [
    ('list', lambda e: e['list']['request']),
    ('detail', lambda e: e['detail']['request']),
    ('attachments.lookup', lambda e: e['attachments']['lookup']['request']),
    ('attachments.metadata', lambda e: e['attachments']['metadata']),
    ('attachments.download', lambda e: e['attachments']['download']),
])
@pytest.mark.parametrize('body', [
    {'apiKey': 'x'},
    {'query': '*', 'auth': {'user': 'u', 'password': 'p'}},
    {'filters': [{'field': 'id'}, {'access_token': 'x'}]},
    [{'client_secret': 'x'}],
])
def test_secret_like_body_keys_are_refused(label, place, body):
    """Regression: credentials in a request body of options.api were stored
    and shown to space members (only headers and query were checked)."""
    endpoint = _endpoint()
    request = place(endpoint)
    request['method'] = 'POST'
    request['body'] = body
    with pytest.raises(ValueError, match=rf'{label}: .* looks like a secret'):
        ApiEndpointConfig.model_validate(endpoint)


@pytest.mark.parametrize('key', ['keywords', 'searchKey', 'sortKey', 'sort', 'author', 'useDictionary', 'fields', 'start'])
def test_harmless_body_keys_are_allowed(key):
    endpoint = _endpoint()
    endpoint['list']['request']['body'] = {**endpoint['list']['request']['body'], 'nested': [{key: 'x'}]}
    ApiEndpointConfig.model_validate(endpoint)


def test_secret_like_body_values_are_not_checked():
    endpoint = _endpoint()
    endpoint['list']['request']['body'] = {'query': 'password', 'fields': ['token']}
    ApiEndpointConfig.model_validate(endpoint)


def test_token_login_body_with_credential_placeholders_stays_allowed():
    """The login request is connection config (never shown to members); its
    '{username}' / '{password}' placeholders are filled from the credential."""
    connection = ApiConnectionConfig.model_validate({
        'token_login': {
            'request': {'method': 'POST', 'path': '/login', 'body': {'username': '{username}', 'password': '{password}'}},
            'token_path': 'token',
        },
    })
    assert connection.token_login.request.body == {'username': '{username}', 'password': '{password}'}
