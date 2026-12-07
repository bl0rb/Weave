"""HTTP-level tests for /internal/bots and /internal/chat (see
app/api/internal.py). Auth gating itself lives in test_auth.py; the chat
pipeline's own behaviour (routing, retrieval, the response guard, error
mapping) is covered end-to-end in tests/test_chat_e2e.py -- this file only
covers GET /internal/bots plus POST /internal/chat's HTTP-contract edges
(request validation, response shape) against the real 'general-assistant'
bot with the 'fake' LLM provider, the same as every other route this stage
of the suite exercises."""

from tests.conftest import AUTH_HEADERS, INGEST_HEADERS, client


def test_bulk_bot_configs_use_one_snapshot_and_mask_credentials(monkeypatch):
    from app.schemas.bot import BotConfig

    bots = [BotConfig.model_validate({
        'id': f'bot-{index}', 'name': f'Bot {index}',
        'model': {'provider': 'n8n', 'model': 'agent'},
        'system_prompt': 'Assist.',
        'n8n': {'webhook_url': 'https://example.test/webhook/agent', 'auth_token': 'private-token'},
    }) for index in range(8)]
    calls = []
    def snapshot():
        calls.append(True)
        return bots
    monkeypatch.setattr('app.api.internal.list_bots', snapshot)
    assert client.get('/internal/bot-configs').status_code == 401
    response = client.get('/internal/bot-configs', headers=INGEST_HEADERS)
    assert response.status_code == 200, response.text
    assert len(response.json()) == 8
    assert len(calls) == 1
    assert 'private-token' not in response.text
    assert response.json()[0]['n8n']['auth_token'] == '**********'

def test_bot_configs_omit_empty_hit_counts_for_older_ingest(monkeypatch):
    """An Ingest from before optional hit counts reads
    `retrieval.get('top_k', 20)`; null would break its `int` field, an
    absent key falls back to its default."""
    from app.schemas.bot import BotConfig

    bots = [BotConfig.model_validate({
        'id': 'central', 'name': 'Central', 'model': {'provider': 'fake', 'model': 'x'},
        'system_prompt': 'Assist.', 'retrieval': {'enabled': True},
    }), BotConfig.model_validate({
        'id': 'own', 'name': 'Own', 'model': {'provider': 'fake', 'model': 'x'},
        'system_prompt': 'Assist.', 'retrieval': {'enabled': True, 'top_k': 30, 'final_k': 7},
    })]
    monkeypatch.setattr('app.api.internal.list_bots', lambda: bots)
    response = client.get('/internal/bot-configs', headers=INGEST_HEADERS)
    assert response.status_code == 200, response.text
    central, own = (item['retrieval'] for item in response.json())
    assert 'top_k' not in central and 'final_k' not in central
    assert (own['top_k'], own['final_k']) == (30, 7)


# --- GET /internal/bots -------------------------------------------------------


def test_list_bots_returns_both_example_bots_with_expected_shape():
    resp = client.get('/internal/bots', headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()

    by_id = {bot['id']: bot for bot in body}
    assert set(by_id) == {'general-assistant', 'legal-support'}

    general = by_id['general-assistant']
    assert general['name'] == 'Allgemeiner Assistent'
    assert general['description']
    assert general['retrieval'] == {'enabled': True}
    assert general['kind'] == 'llm'
    assert general['teams'] == []
    assert general['collections'] == []

    legal = by_id['legal-support']
    assert legal['retrieval'] == {'enabled': True}
    assert legal['kind'] == 'llm'
    assert legal['teams'] == ['PLATZHALTER-team-id-legal', 'PLATZHALTER-team-id-management']
    assert legal['collections'] == ['vertraege']


def test_list_bots_response_does_not_leak_system_prompt():
    # BotSummary is a deliberately trimmed shape (see app/schemas/bot.py) --
    # system_prompt/model/permissions/guard are implementation detail, not
    # part of the roster-listing contract.
    resp = client.get('/internal/bots', headers=AUTH_HEADERS)
    body = resp.json()
    for bot in body:
        assert set(bot) == {
            'id', 'name', 'description', 'retrieval', 'kind', 'teams', 'public', 'collections', 'llm_endpoints',
            'show_sources', 'disclaimer',
        }


# --- POST /internal/chat --------------------------------------------------

_VALID_CHAT_BODY = {'bot_id': 'general-assistant', 'message': 'Hallo!'}


def test_chat_with_valid_body_returns_200_with_the_full_response_shape():
    resp = client.post('/internal/chat', json=_VALID_CHAT_BODY, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {'answer', 'sources', 'trace'}
    assert body['answer']
    assert body['sources'] == []
    assert body['trace']['intent'] == 'conversational'
    assert body['trace']['router_mode'] == 'rules'


def test_chat_still_validates_the_request_body():
    resp = client.post('/internal/chat', json={'bot_id': 'general-assistant'}, headers=AUTH_HEADERS)
    assert resp.status_code == 422


def test_chat_rejects_empty_message():
    resp = client.post(
        '/internal/chat', json={'bot_id': 'general-assistant', 'message': ''}, headers=AUTH_HEADERS
    )
    assert resp.status_code == 422


def test_chat_rejects_oversized_message_and_history():
    # One turn's text is bounded before routing ever runs.
    from app.schemas.chat import MAX_HISTORY_MESSAGES, MAX_MESSAGE_CHARS

    turn = {'role': 'user', 'content': 'x'}
    for body in (
        {**_VALID_CHAT_BODY, 'message': 'x' * (MAX_MESSAGE_CHARS + 1)},
        {**_VALID_CHAT_BODY, 'history': [{**turn, 'content': 'x' * (MAX_MESSAGE_CHARS + 1)}]},
        {**_VALID_CHAT_BODY, 'history': [turn] * (MAX_HISTORY_MESSAGES + 1)},
        {**_VALID_CHAT_BODY, 'bot_id': 'x' * 256},
    ):
        assert client.post('/internal/chat', json=body, headers=AUTH_HEADERS).status_code == 422
        assert client.post('/internal/chat/stream', json=body, headers=AUTH_HEADERS).status_code == 422
    at_limit = {
        **_VALID_CHAT_BODY, 'message': 'Hallo ' + 'x' * (MAX_MESSAGE_CHARS - 6),
        'history': [turn] * MAX_HISTORY_MESSAGES,
    }
    assert client.post('/internal/chat', json=at_limit, headers=AUTH_HEADERS).status_code == 200


def test_chat_accepts_history_and_user():
    body = {
        **_VALID_CHAT_BODY,
        'history': [{'role': 'user', 'content': 'Hi'}, {'role': 'assistant', 'content': 'Hallo!'}],
        'user': {'id': 'u-1', 'team': 'PLATZHALTER-team-id-legal'},
    }
    resp = client.post('/internal/chat', json=body, headers=AUTH_HEADERS)
    # general-assistant has no team restriction (permissions.teams == []) --
    # this only proves the richer body shape is itself accepted end-to-end,
    # not rejected as 422/403.
    assert resp.status_code == 200


def test_chat_unknown_bot_id_returns_404():
    resp = client.post(
        '/internal/chat', json={'bot_id': 'no-such-bot', 'message': 'Hallo!'}, headers=AUTH_HEADERS
    )
    assert resp.status_code == 404


def test_chat_denies_a_team_not_permitted_on_the_bot():
    body = {'bot_id': 'legal-support', 'message': 'Hallo!', 'user': {'team': 'sales'}}
    resp = client.post('/internal/chat', json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 403


def test_visible_bots_apply_the_chat_permission_check(monkeypatch):
    from app.api import internal
    from app.schemas.bot import BotConfig

    def bot(bot_id: str, permissions: dict) -> BotConfig:
        return BotConfig.model_validate({
            'id': bot_id, 'name': bot_id, 'model': {'model': 'fake-chat'}, 'system_prompt': 'x', 'permissions': permissions,
        })

    monkeypatch.setattr(internal, 'list_bots', lambda: [
        bot('open', {}),
        bot('legal', {'teams': ['legal']}),
        bot('personal', {'users': ['ingest-1'], 'public': False}),
        bot('closed', {'public': False}),
    ])
    def visible(user: dict) -> list[str]:
        response = client.post('/internal/bots/visible', json=user, headers=AUTH_HEADERS)
        assert response.status_code == 200, response.text
        return [item['id'] for item in response.json()]

    assert visible({'team': 'sales', 'teams': ['sales']}) == ['open']
    assert visible({'teams': ['legal'], 'subject': 'ingest-1'}) == ['open', 'legal', 'personal']
    assert visible({'teams': [], 'is_admin': True}) == ['open', 'legal', 'personal', 'closed']


# --- POST /internal/conversation-title ---------------------------------------


def test_clean_title_strips_markdown_prefix_quotes_and_whitespace():
    from app.api.internal import _clean_title

    assert _clean_title('**Claude: Keine Daten in Quellen gefunden**') == 'Keine Daten in Quellen gefunden'
    assert _clean_title('Titel: "Urlaubsantrag stellen"') == 'Urlaubsantrag stellen'
    assert _clean_title('## `VPN`  einrichten\n\nDas Thema ist ...') == 'VPN einrichten'
    assert _clean_title('Title:\n„Remote Work Policy“') == 'Remote Work Policy'
    assert _clean_title('_Reisekosten_ abrechnen') == 'Reisekosten abrechnen'
    assert _clean_title('Bedeutung von "Onboarding"') == 'Bedeutung von "Onboarding"'
    assert _clean_title('snake_case Namen') == 'snake_case Namen'
    assert _clean_title('C# und F# lernen') == 'C# und F# lernen'
    assert _clean_title('Kostenstelle #4711 buchen') == 'Kostenstelle #4711 buchen'
    assert _clean_title('Python: Listen sortieren') == 'Python: Listen sortieren'
    assert _clean_title('x' * 200) == 'x' * 80
    assert _clean_title('**  "" ##') == ''


def test_title_messages_ask_for_the_question_topic_and_truncate_the_answer():
    from app.api.internal import _title_messages

    system, user = _title_messages('Wie beantrage ich Urlaub?', 'a' * 1000)
    assert system['role'] == 'system' and 'THEMA der Nutzerfrage' in system['content']
    assert 'sechs Wörter' in system['content'] and 'Markdown' in system['content']
    assert user['content'] == 'Frage: Wie beantrage ich Urlaub?\nAntwort (nur Kontext): ' + 'a' * 300


def test_conversation_title_endpoint_sanitizes_the_model_output(monkeypatch):
    from app.api import internal
    from app.services.chat_config_client import ChatProviderSnapshot
    from app.services.llm import LLMResult

    seen = {}

    class FakeTitleLLM:
        def __init__(self, **kwargs):
            pass

        def chat(self, messages, **kwargs):
            seen['messages'] = messages
            return LLMResult(content='**Claude: Keine Daten in Quellen gefunden**', model='m')

    monkeypatch.setattr(internal, 'fetch_chat_provider', lambda *_: ChatProviderSnapshot(enabled=True, base_url='http://llm', model='m'))
    monkeypatch.setattr(internal, 'OpenAICompatibleLLM', FakeTitleLLM)
    resp = client.post('/internal/conversation-title', json={'question': 'Wie lange dauert die Probezeit?', 'answer': 'z' * 900}, headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {'title': 'Keine Daten in Quellen gefunden'}
    assert seen['messages'][1]['content'].startswith('Frage: Wie lange dauert die Probezeit?')
    assert len(seen['messages'][1]['content']) < 400


def test_conversation_title_is_503_when_nothing_usable_is_left(monkeypatch):
    from app.api import internal
    from app.services.chat_config_client import ChatProviderSnapshot
    from app.services.llm import LLMResult

    class EmptyTitleLLM:
        def __init__(self, **kwargs):
            pass

        def chat(self, messages, **kwargs):
            return LLMResult(content='**""**', model='m')

    monkeypatch.setattr(internal, 'fetch_chat_provider', lambda *_: ChatProviderSnapshot(enabled=True, base_url='http://llm', model='m'))
    monkeypatch.setattr(internal, 'OpenAICompatibleLLM', EmptyTitleLLM)
    resp = client.post('/internal/conversation-title', json={'question': 'Hallo', 'answer': 'Hi'}, headers=AUTH_HEADERS)
    assert resp.status_code == 503
