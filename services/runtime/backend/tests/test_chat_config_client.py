from unittest.mock import Mock, patch

import httpx
import pytest

from app.core.config import settings
from app.services.chat_config_client import ChatConfigUnavailable, fetch_chat_provider, fetch_managed_bots
from app.services.chat_config_client import ChatProviderSnapshot
from tests.conftest import AUTH_HEADERS, client


def test_unconfigured_client_preserves_standalone_runtime_behavior(monkeypatch):
    monkeypatch.setattr(settings, 'chat_config_base_url', '')
    monkeypatch.setattr(settings, 'chat_config_service_token', '')
    assert fetch_chat_provider() is None
    assert fetch_managed_bots() is None


def test_fetches_enabled_managed_bots_with_service_auth(monkeypatch):
    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest:8000')
    monkeypatch.setattr(settings, 'chat_config_service_token', 'shared-token')
    response = Mock(status_code=200)
    response.json.return_value = {'items': [{
        'id': 'service-agent',
        'name': 'Service Agent',
        'webhook_url': 'https://n8n.example.test/webhook/service',
        'auth_token': 'n8n-token',
        'streaming': False,
        'timeout_seconds': 60,
        'teams': ['service'],
        'collections': ['handbuch'],
        'require_sources': True,
        'no_context_reply': 'Keine Belege.',
    }]}
    with patch('app.services.chat_config_client.httpx.get', return_value=response) as get:
        bots = fetch_managed_bots()
    assert bots and bots[0]['id'] == 'service-agent'
    assert bots[0]['auth_token'] == 'n8n-token'
    assert get.call_args.args[0] == 'http://ingest:8000/api/v1/internal/bots'
    assert get.call_args.kwargs['headers'] == {'Authorization': 'Bearer shared-token'}


@pytest.mark.parametrize('body', [{}, {'items': {}}, {'items': ['not-an-object']}, {'items': [], 'disabled_ids': 'sample'}, {'items': [], 'disabled_ids': [None]}])
def test_managed_bot_snapshot_rejects_invalid_shapes(monkeypatch, body):
    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest:8000')
    monkeypatch.setattr(settings, 'chat_config_service_token', 'shared-token')
    response = Mock(status_code=200)
    response.json.return_value = body
    with patch('app.services.chat_config_client.httpx.get', return_value=response):
        with pytest.raises(ChatConfigUnavailable):
            fetch_managed_bots()


def test_bot_snapshot_carries_durable_sample_suppression(monkeypatch):
    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest:8000')
    monkeypatch.setattr(settings, 'chat_config_service_token', 'shared-token')
    response = Mock(status_code=200)
    response.json.return_value = {'items': [], 'disabled_ids': ['general-assistant']}
    with patch('app.services.chat_config_client.httpx.get', return_value=response):
        assert fetch_managed_bots() == [{'id': 'general-assistant', 'enabled': False}]


def test_fetches_a_fresh_authenticated_snapshot(monkeypatch):
    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest:8000')
    monkeypatch.setattr(settings, 'chat_config_service_token', 'shared-token')
    response = Mock(status_code=200)
    response.json.return_value = {
        'configured': True, 'enabled': True, 'base_url': 'https://llm.example/v1',
        'model': 'enterprise-chat', 'api_key': 'provider-key', 'timeout_seconds': 42,
        'temperature': 0.2,
    }
    with patch('app.services.chat_config_client.httpx.get', return_value=response) as get:
        snapshot = fetch_chat_provider()
    assert snapshot and snapshot.model == 'enterprise-chat'
    assert snapshot.api_key == 'provider-key'
    assert get.call_args.kwargs['headers'] == {'Authorization': 'Bearer shared-token'}


@pytest.mark.parametrize('failure', ['partial', 'network', 'status', 'shape'])
def test_central_config_fails_closed(monkeypatch, failure):
    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest:8000')
    monkeypatch.setattr(settings, 'chat_config_service_token', '' if failure == 'partial' else 'token')
    if failure == 'network':
        mocked = patch('app.services.chat_config_client.httpx.get', side_effect=httpx.ConnectError('down'))
    else:
        response = Mock(status_code=503 if failure == 'status' else 200)
        response.json.return_value = {} if failure == 'shape' else {'enabled': False}
        mocked = patch('app.services.chat_config_client.httpx.get', return_value=response)
    with mocked:
        with pytest.raises(ChatConfigUnavailable):
            fetch_chat_provider()


def test_direct_chat_turn_uses_central_model_and_endpoint(monkeypatch):
    monkeypatch.setattr(
        'app.services.chat.fetch_chat_provider',
        lambda *_: ChatProviderSnapshot(
            enabled=True,
            base_url='https://central.example/v1',
            model='central-model',
            api_key='central-key',
            timeout_seconds=33,
            temperature=0.1,
        ),
    )
    response = Mock(status_code=200, text='')
    response.json.return_value = {
        'choices': [{'message': {'content': 'Zentrale Antwort'}}],
        'model': 'central-model',
    }
    with patch('app.services.llm.httpx.post', return_value=response) as post:
        result = client.post(
            '/internal/chat',
            headers=AUTH_HEADERS,
            json={'bot_id': 'general-assistant', 'message': 'Hallo'},
        )
    assert result.status_code == 200, result.text
    assert result.json()['answer'] == 'Zentrale Antwort'
    assert result.json()['trace']['model'] == 'central-model'
    assert post.call_args.args[0] == 'https://central.example/v1/chat/completions'
    assert post.call_args.kwargs['headers']['Authorization'] == 'Bearer central-key'
    assert post.call_args.kwargs['json']['temperature'] == 0.1


def test_named_endpoint_is_requested_by_id_and_fails_closed_when_disabled(monkeypatch):
    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest:8000')
    monkeypatch.setattr(settings, 'chat_config_service_token', 'shared-token')
    response = Mock(status_code=200)
    response.json.return_value = {'configured': True, 'enabled': True, 'base_url': 'https://t.example', 'model': 'tool-chat'}
    with patch('app.services.chat_config_client.httpx.get', return_value=response) as get:
        assert fetch_chat_provider('tools-llm').model == 'tool-chat'
        assert get.call_args.kwargs['params'] == {'endpoint': 'tools-llm'}
        fetch_chat_provider()
        assert 'params' not in get.call_args.kwargs
    response.json.return_value = {'configured': False, 'enabled': False}
    with patch('app.services.chat_config_client.httpx.get', return_value=response):
        assert fetch_chat_provider().enabled is False
        with pytest.raises(ChatConfigUnavailable):
            fetch_chat_provider('tools-llm')


def test_user_endpoint_choice_is_limited_to_the_bots_offer(monkeypatch):
    requested = []

    def fake_fetch(endpoint='default'):
        requested.append(endpoint)
        return ChatProviderSnapshot(enabled=True, base_url='https://central.example/v1', model=f'{endpoint}-model')

    monkeypatch.setattr('app.services.chat.fetch_chat_provider', fake_fetch)
    response = Mock(status_code=200, text='')
    response.json.return_value = {'choices': [{'message': {'content': 'ok'}}], 'model': 'tools-llm-model'}
    with patch('app.services.llm.httpx.post', return_value=response) as post:
        # general-assistant offers every endpoint ('*').
        chosen = client.post('/internal/chat', headers=AUTH_HEADERS, json={
            'bot_id': 'general-assistant', 'message': 'Hallo', 'llm_endpoint': 'tools-llm',
        })
        assert chosen.status_code == 200, chosen.text
        assert post.call_args.kwargs['json']['model'] == 'tools-llm-model'
        # legal-support offers no choice beyond its own endpoint.
        refused = client.post('/internal/chat', headers=AUTH_HEADERS, json={
            'bot_id': 'legal-support', 'message': 'Hallo', 'llm_endpoint': 'tools-llm', 'user': {'team': 'PLATZHALTER-team-id-legal'},
        })
    assert refused.status_code == 403
    assert 'LLM-Endpunkt' in refused.json()['detail']
    assert requested == ['tools-llm']


def test_bot_roster_lists_selectable_endpoints_own_first(monkeypatch):
    from app.api import internal

    monkeypatch.setattr(internal, 'fetch_chat_endpoints', lambda: [
        {'id': 'default', 'name': 'Zentral', 'model': 'central'},
        {'id': 'tools-llm', 'name': 'Tools', 'model': 'tool-chat', 'supports_tools': True},
    ])
    bots = {bot['id']: bot for bot in client.get('/internal/bots', headers=AUTH_HEADERS).json()}
    assert [item['id'] for item in bots['general-assistant']['llm_endpoints']] == ['default', 'tools-llm']
    assert bots['legal-support']['llm_endpoints'] == []


def test_glossary_is_none_standalone_and_skips_the_request_without_spaces(monkeypatch):
    from app.services.chat_config_client import fetch_glossary

    monkeypatch.setattr(settings, 'chat_config_base_url', '')
    monkeypatch.setattr(settings, 'chat_config_service_token', '')
    assert fetch_glossary(['vertrieb']) is None
    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest:8000')
    with pytest.raises(ChatConfigUnavailable):
        fetch_glossary(['vertrieb'])
    monkeypatch.setattr(settings, 'chat_config_service_token', 'shared-token')
    with patch('app.services.chat_config_client.httpx.get') as get:
        assert fetch_glossary([]) == []
    get.assert_not_called()


def test_glossary_sends_the_spaces_with_service_auth(monkeypatch):
    from app.services.chat_config_client import fetch_glossary

    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest:8000/')
    monkeypatch.setattr(settings, 'chat_config_service_token', 'shared-token')
    response = Mock(status_code=200)
    items = [{'collection': 'vertrieb', 'collection_name': 'Vertrieb', 'term': 'KV', 'meaning': 'Kostenvoranschlag', 'overridden': False}]
    response.json.return_value = {'items': items}
    with patch('app.services.chat_config_client.httpx.get', return_value=response) as get:
        assert fetch_glossary(['vertrieb', 'personal']) == items
    assert get.call_args.args[0] == 'http://ingest:8000/api/v1/internal/glossary'
    assert get.call_args.kwargs['headers'] == {'Authorization': 'Bearer shared-token'}
    assert get.call_args.kwargs['params'] == {'collections': ['vertrieb', 'personal']}
    assert get.call_args.kwargs['timeout'] == settings.chat_config_timeout_seconds


@pytest.mark.parametrize('body', [{}, {'items': {}}, {'items': ['x']}, {'items': [{'collection': 'a', 'term': 'KV'}]}, {'items': [{'collection': 'a', 'term': '', 'meaning': 'm'}]}])
def test_glossary_rejects_invalid_shapes(monkeypatch, body):
    from app.services.chat_config_client import fetch_glossary

    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest:8000')
    monkeypatch.setattr(settings, 'chat_config_service_token', 'shared-token')
    response = Mock(status_code=200)
    response.json.return_value = body
    with patch('app.services.chat_config_client.httpx.get', return_value=response):
        with pytest.raises(ChatConfigUnavailable):
            fetch_glossary(['a'])


def test_glossary_transport_and_status_errors_are_unavailable(monkeypatch):
    from app.services.chat_config_client import fetch_glossary

    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest:8000')
    monkeypatch.setattr(settings, 'chat_config_service_token', 'shared-token')
    with patch('app.services.chat_config_client.httpx.get', side_effect=httpx.ConnectError('down')):
        with pytest.raises(ChatConfigUnavailable):
            fetch_glossary(['a'])
    with patch('app.services.chat_config_client.httpx.get', return_value=Mock(status_code=500)):
        with pytest.raises(ChatConfigUnavailable):
            fetch_glossary(['a'])
