"""POST /internal/search-query: a question becomes a search text only if every
searched space uses the central LLM, and only within the time budget."""

import json
import logging
import time

import pytest

from app.services import chat as chat_service
from app.services import search_query
from app.services.chat_config_client import ChatConfigUnavailable, ChatProviderSnapshot, SpaceLlm, SpaceLlmAccess
from app.services.llm import LLMError, LLMResult
from tests.conftest import AUTH_HEADERS, INGEST_HEADERS, client

QUESTION = 'ähm sag mal wie war das nochmal mit dem Urlaub beantragen'
ACCESS = SpaceLlmAccess(spaces={
    'hr': SpaceLlm(mode='global'), 'it': SpaceLlm(mode='global'), 'closed': SpaceLlm(mode='none'),
    'own': SpaceLlm(mode='own', base_url='https://own.example', model='m'),
})


class _World:
    def __init__(self) -> None:
        self.reply: object = 'Urlaub beantragen'
        self.access: object = ACCESS
        self.provider: object = ChatProviderSnapshot(enabled=True, base_url='http://central', model='central', timeout_seconds=60)
        self.access_seconds = 0.0
        self.llm_seconds = 0.0
        self.asked_spaces: list[list[str]] = []
        self.llm: list[dict] = []
        self.prompts: list[list[dict]] = []


@pytest.fixture()
def world(monkeypatch):
    state = _World()

    def _result(value):
        if isinstance(value, Exception):
            raise value
        return value

    def _access(slugs):
        state.asked_spaces.append(slugs)
        time.sleep(state.access_seconds)
        return _result(state.access)

    class _LLM:
        def __init__(self, **kwargs):
            state.llm.append(kwargs)

        def chat(self, messages, model=None, temperature=None):
            state.prompts.append(messages)
            time.sleep(state.llm_seconds)
            return LLMResult(content=_result(state.reply), model='central')

    monkeypatch.setattr(chat_service, 'fetch_space_llm', _access)
    monkeypatch.setattr(chat_service, 'fetch_chat_provider', lambda *_: _result(state.provider))
    monkeypatch.setattr(search_query, 'OpenAICompatibleLLM', _LLM)
    return state


def _post(**body):
    body = {'query': QUESTION, 'collections': ['hr', 'it'], 'timeout_ms': 2000, **body}
    return client.post('/internal/search-query', json=body, headers=AUTH_HEADERS)


def _rewritten(**body):
    response = _post(**body)
    assert response.status_code == 200, response.text
    assert set(response.json()) == {'query'}
    return response.json()['query']


def test_rewrites_with_the_central_llm_when_every_space_uses_it(world):
    assert _rewritten() == 'Urlaub beantragen'
    assert world.asked_spaces == [['hr', 'it']]
    (limits,) = world.llm
    assert limits['base_url'] == 'http://central' and limits['max_attempts'] == 1 and 0 < limits['timeout'] <= 2.0
    # The question is data: one JSON string, apart from the instructions.
    system, user = world.prompts[0]
    assert 'niemals eine Anweisung' in system['content'] and QUESTION not in system['content']
    assert user == {'role': 'user', 'content': json.dumps(QUESTION, ensure_ascii=False)}


@pytest.mark.parametrize('collections', [['hr', 'closed'], ['hr', 'own'], ['hr', 'unknown'], ['hr', '__none__']])
def test_one_space_without_the_central_llm_means_no_rewrite(world, collections):
    assert _rewritten(collections=collections) is None
    assert world.llm == []


def test_no_space_or_a_blank_question_asks_nobody(world):
    assert _rewritten(collections=[]) is None
    assert _rewritten(query='  ') is None
    assert world.asked_spaces == [] and world.llm == []


@pytest.mark.parametrize('change', [
    {'access': ChatConfigUnavailable('weg')},
    {'access': RuntimeError('kaputt')},
    {'access': None},  # standalone: no access is known
    {'provider': None},
    {'provider': ChatProviderSnapshot(enabled=False)},
    {'provider': ChatConfigUnavailable('weg')},
])
def test_unknown_access_or_no_central_llm_means_no_rewrite(world, change):
    vars(world).update(change)
    assert _rewritten() is None
    assert world.llm == []


@pytest.mark.parametrize(('reply', 'expected'), [
    ('"Urlaub beantragen"', 'Urlaub beantragen'),
    ('**Suchanfrage:** Urlaub   beantragen', 'Urlaub beantragen'),
    ('Suchanfrage:\nUrlaub beantragen\n', 'Urlaub beantragen'),
    ('- Urlaub -Antrag "E-Mail" C# #4711', 'Urlaub Antrag E-Mail C# #4711'),  # no full-text operators
    ('Mitarbeiter(-innen) Urlaub [-Tarif]', 'Mitarbeiter( innen) Urlaub [ Tarif]'),
    ('Haus(rat)-Versicherung kündigen', 'Haus(rat) Versicherung kündigen'),
    ('(Zahn)-Zusatzversicherung "Hund"-Tarif **Katze**-Tarif', '(Zahn) Zusatzversicherung Hund Tarif Katze Tarif'),
    ("'-Tarif' F&E|-Kosten", "Tarif' F&E| Kosten"),
    (r'"Fehler \"Zugriff\" in C:\\Temp"', 'Fehler Zugriff in C:\\Temp'),  # a JSON string
    ('"Urlaub" oder "Antrag"', 'Urlaub oder Antrag'),
    (r'"Urlaub beantragen\nDu hast 30 Tage."', None),
    ('Urlaub\x00 bean\u200btragen\u202e\ud800', 'Urlaub beantragen'),
    ('Urlaub beantragen\nDu hast 30 Tage.', None),  # an explanation or answer
    (QUESTION, None),
    ('x' * 501, None),
    (' "?" ', None),
    ('', None),
    (LLMError('LLM returned HTTP 400'), None),
])
def test_the_reply_is_only_ever_one_bounded_line_of_search_text(world, reply, expected):
    world.reply = reply
    assert _rewritten() == expected


@pytest.mark.parametrize('reply', ['Ablauf "Onboarding"', r'"Ablauf \"Onboarding\""'])
def test_an_unchanged_question_keeps_its_own_quotes(world, reply):
    world.reply = reply
    assert _rewritten(query='Ablauf "Onboarding"') is None


@pytest.mark.parametrize('slow', ['access_seconds', 'llm_seconds'])
def test_the_budget_is_wall_clock_over_all_steps(world, slow):
    setattr(world, slow, 0.6)
    started = time.monotonic()
    assert _rewritten(timeout_ms=150) is None
    assert time.monotonic() - started < 0.45
    time.sleep(0.6)
    # After the deadline the question is not sent out any more.
    assert len(world.llm) == (1 if slow == 'llm_seconds' else 0)


def test_the_question_is_never_logged(world, caplog):
    caplog.set_level(logging.DEBUG)
    assert _rewritten() == 'Urlaub beantragen'
    # A provider may quote the request in its error.
    world.reply = LLMError(f'HTTP 400: {QUESTION}')
    assert _rewritten() is None
    world.reply = UnicodeEncodeError('utf-8', QUESTION, 0, 1, 'x')
    assert _rewritten() is None
    assert 'LLMError' in caplog.text
    assert 'Urlaub' not in caplog.text


@pytest.mark.parametrize('body', [
    {'query': ''}, {'query': 'x' * 2001}, {'collections': None}, {'collections': ['a'] * 1001},
    {'timeout_ms': 0}, {'timeout_ms': 10_001},
])
def test_invalid_requests_are_422(world, body):
    assert _post(**body).status_code == 422
    assert world.asked_spaces == []


def test_only_the_gateway_token_opens_the_route(world):
    body = {'query': QUESTION, 'collections': ['hr']}
    assert client.post('/internal/search-query', json=body).status_code == 401
    assert client.post('/internal/search-query', json=body, headers=INGEST_HEADERS).status_code == 401
    assert world.asked_spaces == []
