"""One LLM per knowledge space (ADR 0011): app/services/space_turns.py.

Three spaces: 'tier' and 'recht' have their own LLM, 'allgemein' is approved
for the global one, 'gesperrt' has no access. Every LLM call is recorded with
its endpoint, so each test can say which LLM saw which content.
"""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.schemas.bot import BotConfig
from app.schemas.chat import ChatRequest
from app.services import chat as chat_service
from app.services import llm as llm_service
from app.services import retrieval_client, space_turns
from app.services.chat_config_client import (
    ChatConfigUnavailable, ChatProviderSnapshot, SpaceLlm, SpaceLlmAccess, fetch_space_llm,
)
from app.services.retrieval_client import Collection, RetrievedChunk, RetrievedChunkScores

TEXTS = {
    'tier': 'Geheimnis Tier: 80 Prozent.', 'recht': 'Geheimnis Recht: drei Monate.',
    'allgemein': 'Geheimnis Allgemein: Montag.', 'gesperrt': 'Geheimnis Gesperrt.',
}
ACCESS = {
    'tier': SpaceLlm(mode='own', base_url='https://tier.example', model='tier-model', api_key='tier-key'),
    'recht': SpaceLlm(mode='own', base_url='https://recht.example', model='recht-model', api_key='recht-key'),
    'allgemein': SpaceLlm(mode='global'),
    'gesperrt': SpaceLlm(mode='none'),
}


def _chunk(slug: str) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=1, document_id=f'doc-{slug}', text=TEXTS[slug], heading_path=[], page_start=None, page_end=None,
        document_version=1, source=f'{slug}.pdf', original_filename=f'{slug}.pdf', collection=slug,
        scores=RetrievedChunkScores(rerank=0.9),
    )


@pytest.fixture
def world(monkeypatch):
    bot = BotConfig.model_validate({
        'id': 'b', 'name': 'B', 'system_prompt': 'Du bist ein Bot.', 'model': {'provider': 'fake', 'model': 'yaml'},
        'retrieval': {'enabled': True, 'include_uncollected': False, 'query_rewrite': False, 'memory': False},
        'guard': {'require_sources': True, 'no_context_reply': 'Nichts gefunden.'},
    })
    state = SimpleNamespace(
        bot=bot, readable=['tier', 'recht', 'allgemein', 'gesperrt'], hits=['tier', 'allgemein'], access=dict(ACCESS),
        calls=[], searches=[], failing=set(),
    )
    monkeypatch.setattr(chat_service, 'load_bot', lambda _id: state.bot)
    monkeypatch.setattr(space_turns, 'load_bot', lambda _id: state.bot)
    monkeypatch.setattr(chat_service, 'fetch_glossary', lambda *_: [])
    monkeypatch.setattr(chat_service, 'fetch_chat_provider', lambda *_: ChatProviderSnapshot(
        enabled=True, base_url='https://global.example', model='global-model', api_key='global-key',
    ))
    monkeypatch.setattr(chat_service, 'fetch_space_llm', lambda slugs: (
        None if state.access is None else SpaceLlmAccess(spaces={slug: state.access[slug] for slug in slugs})
    ))
    monkeypatch.setattr(retrieval_client, 'list_collections', lambda *_a, **_k: [
        Collection(slug=slug, name=slug.capitalize(), description=f'Beschreibung {slug}', public=False)
        for slug in state.readable
    ])

    def search(*, allowed_collections, **_kwargs):
        state.searches.append(list(allowed_collections))
        return [_chunk(slug) for slug in state.hits if slug in allowed_collections]

    monkeypatch.setattr(retrieval_client, 'search', search)
    monkeypatch.setattr(chat_service, 'suggestions_enabled', lambda _bot: False)

    def record(self, messages):
        state.calls.append(SimpleNamespace(
            url=self._base_url, key=self._api_key, public_only=self._public_only, text=json.dumps(messages, ensure_ascii=False),
        ))
        if self._base_url in state.failing:
            raise llm_service.LLMError('down', transient=True)
        numbers = [line.split(']')[0].split()[-1] for m in messages for line in m['content'].splitlines() if line.startswith('[source ')]
        return f'Antwort von {self._default_model} ' + ''.join(f'[{number}]' for number in numbers)

    monkeypatch.setattr(
        llm_service.OpenAICompatibleLLM, 'chat',
        lambda self, messages, model=None, temperature=None: llm_service.LLMResult(content=record(self, messages), model=model),
    )
    monkeypatch.setattr(
        llm_service.OpenAICompatibleLLM, 'chat_stream',
        lambda self, messages, model=None, temperature=None, cancel=None: iter([record(self, messages)]),
    )
    return state


def _ask(message='Was steht zur Frist im Vertrag?', **fields) -> ChatRequest:
    return ChatRequest(bot_id='b', message=message, **fields)


def _seen(world) -> dict[str, str]:
    return {call.url: call.text for call in world.calls}


def test_each_llm_sees_only_its_own_spaces(world):
    response = chat_service.handle_chat(_ask())
    seen = _seen(world)
    assert set(seen) == {'https://global.example', 'https://tier.example'}
    assert TEXTS['allgemein'] in seen['https://global.example'] and TEXTS['tier'] not in seen['https://global.example']
    assert TEXTS['tier'] in seen['https://tier.example'] and TEXTS['allgemein'] not in seen['https://tier.example']
    # Not even the other space's description, which its owner wrote.
    assert 'Beschreibung tier' not in seen['https://global.example']
    assert 'Allgemein' not in seen['https://tier.example']
    assert response.answer == (
        '### Allgemein\n\nAntwort von global-model [1]\n\n### Tier\n\nAntwort von tier-model [2]'
    )
    assert [(source.collection, source.ref) for source in response.sources] == [('allgemein', 1), ('tier', 2)]
    assert [(s.title, s.collections, s.model) for s in response.trace.sections] == [
        ('Allgemein', ['allgemein'], 'global-model'), ('Tier', ['tier'], 'tier-model'),
    ]
    assert response.trace.spaces_without_llm == ['Gesperrt']


def test_a_blocked_space_is_never_searched(world):
    world.hits = ['gesperrt', 'allgemein']
    response = chat_service.handle_chat(_ask())
    assert all('gesperrt' not in search for search in world.searches)
    assert all(TEXTS['gesperrt'] not in call.text for call in world.calls)
    assert response.trace.sections is None and response.answer == 'Antwort von global-model [1]'


def test_the_person_is_told_when_only_blocked_spaces_are_in_scope(world):
    response = chat_service.handle_chat(_ask(collections=['gesperrt']))
    assert world.calls == [] and world.searches == []
    assert response.answer.startswith('Nicht durchsucht, weil kein LLM-Zugang freigegeben ist: Gesperrt.')


def test_nothing_found_names_the_spaces_left_out(world):
    world.hits = []
    response = chat_service.handle_chat(_ask())
    assert response.answer.startswith('Nichts gefunden. Nicht durchsucht, weil kein LLM-Zugang freigegeben ist: Gesperrt.')
    assert world.calls == []


def test_a_single_own_space_answers_without_headings_and_without_the_global_llm(world, monkeypatch):
    monkeypatch.setattr(chat_service, 'fetch_chat_provider', Mock(side_effect=AssertionError('global LLM asked')))
    response = chat_service.handle_chat(_ask(collections=['tier']))
    assert response.answer == 'Antwort von tier-model [1]'
    [call] = world.calls
    assert (call.url, call.key, call.public_only) == ('https://tier.example', 'tier-key', True)


def test_only_spaces_with_hits_are_asked(world):
    world.hits = ['recht']
    response = chat_service.handle_chat(_ask())
    assert set(_seen(world)) == {'https://recht.example'}
    assert response.answer == 'Antwort von recht-model [1]'


def test_history_never_carries_an_answer_to_an_llm_that_may_not_see_it(world):
    history = [
        {'role': 'user', 'content': 'Frage eins'},
        {'role': 'assistant', 'content': 'Alt aus Tier', 'collections': ['tier']},
        {'role': 'user', 'content': 'Frage zwei'},
        {'role': 'assistant', 'content': 'Alt aus Allgemein', 'collections': ['allgemein']},
        {'role': 'user', 'content': 'Frage drei'},
        {'role': 'assistant', 'content': 'Alt unbekannt'},
    ]
    chat_service.handle_chat(_ask(history=history))
    seen = _seen(world)
    assert 'Alt aus Allgemein' in seen['https://global.example'] and 'Alt aus Tier' not in seen['https://global.example']
    assert 'Alt aus Tier' in seen['https://tier.example'] and 'Alt aus Allgemein' not in seen['https://tier.example']
    assert all('Alt unbekannt' not in text and 'Frage eins' in text for text in seen.values())


def test_small_talk_goes_to_the_global_llm_without_foreign_answers(world):
    chat_service.handle_chat(_ask('Hallo', history=[
        {'role': 'user', 'content': 'x'}, {'role': 'assistant', 'content': 'Alt aus Tier', 'collections': ['tier']},
    ]))
    [call] = world.calls
    assert call.url == 'https://global.example' and 'Alt aus Tier' not in call.text
    assert world.searches == []


def test_everything_approved_changes_nothing(world):
    world.access = {slug: SpaceLlm(mode='global') for slug in TEXTS}
    response = chat_service.handle_chat(_ask(history=[
        {'role': 'user', 'content': 'x'}, {'role': 'assistant', 'content': 'Alt unbekannt'},
    ]))
    [call] = world.calls
    assert 'Alt unbekannt' in call.text and response.trace.sections is None
    assert len(world.searches) == 1


def test_standalone_without_control_plane_is_unrestricted(world):
    world.access = None
    chat_service.handle_chat(_ask())
    assert TEXTS['tier'] in _seen(world)['https://global.example']


def test_unknown_access_is_an_outage_never_the_global_llm(world, monkeypatch):
    monkeypatch.setattr(chat_service, 'fetch_space_llm', Mock(side_effect=ChatConfigUnavailable('weg')))
    with pytest.raises(ChatConfigUnavailable):
        chat_service.handle_chat(_ask())
    assert world.calls == []


def test_without_a_space_list_only_approved_spaces_remain(world, monkeypatch):
    """The list failed for the plan and works again for the knowledge node."""
    listing = retrieval_client.list_collections
    answers = iter([retrieval_client.RetrievalUnavailable('weg')])

    def flaky(*args, **kwargs):
        for failure in answers:
            raise failure
        return listing(*args, **kwargs)

    monkeypatch.setattr(retrieval_client, 'list_collections', flaky)
    chat_service.handle_chat(_ask())
    assert world.searches == [['allgemein']]


def test_a_failing_section_leaves_the_others(world):
    world.failing = {'https://tier.example'}
    response = chat_service.handle_chat(_ask())
    assert 'Antwort von global-model [1]' in response.answer
    assert '### Tier\n\nFür diesen Bereich konnte keine Antwort erzeugt werden.' in response.answer
    assert [section.failed for section in response.trace.sections] == [False, True]


def test_streaming_writes_the_same_answer_with_one_trace_pair(world):
    events = list(chat_service.handle_chat_stream(_ask()))
    kinds = [event.type for event in events]
    assert kinds[0] == 'trace' and kinds[-3:] == ['trace', 'sources', 'done'] and kinds.count('trace') == 2
    text = ''.join(event.text for event in events if event.type == 'delta')
    assert text == '### Allgemein\n\nAntwort von global-model [1]\n\n### Tier\n\nAntwort von tier-model [2]'
    assert [source.ref for source in events[-2].sources] == [1, 2]
    assert [section.title for section in events[-3].trace.sections] == ['Allgemein', 'Tier']


def test_streaming_when_every_section_fails_ends_in_an_error(world):
    world.failing = {'https://tier.example', 'https://global.example'}
    events = list(chat_service.handle_chat_stream(_ask()))
    assert events[-1].type == 'error' and 'done' not in [event.type for event in events]


def test_closing_the_stream_early_stops_before_the_next_llm(world):
    events = chat_service.handle_chat_stream(_ask())
    for event in events:
        if event.type == 'delta':
            break
    events.close()
    assert 'https://tier.example' not in _seen(world)


def test_sections_are_capped(world):
    slugs = [f's{n}' for n in range(8)]
    TEXTS.update({slug: f'Text {slug}' for slug in slugs})
    world.access = {slug: SpaceLlm(mode='own', base_url=f'https://{slug}.example', model=slug) for slug in slugs}
    world.readable = world.hits = slugs
    response = chat_service.handle_chat(_ask())
    assert len(response.trace.sections) == space_turns.MAX_SECTIONS == len(world.calls)


def test_an_agent_bot_keeps_own_spaces_out_of_its_agents(world, monkeypatch):
    world.bot = world.bot.model_copy(update={'agent': SimpleNamespace(enabled=True, subagents=[1])})
    own = chat_service._bot_for_own_llm(world.bot, ACCESS['tier'])
    assert own.agent is None and own.model.model == 'tier-model' and own.retrieval.include_uncollected is False


def test_fetch_space_llm_fails_closed(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, 'chat_config_base_url', '')
    monkeypatch.setattr(settings, 'chat_config_service_token', '')
    assert fetch_space_llm(['a']) is None
    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest:8000')
    monkeypatch.setattr(settings, 'chat_config_service_token', 'token')
    good = {'items': [
        {'collection': 'a', 'mode': 'own', 'base_url': 'https://a', 'model': 'm', 'api_key': 'k', 'timeout_seconds': 30},
        {'collection': 'b', 'mode': 'none'},
    ], 'knowledge_memory_mode': 'llm'}
    response = Mock(status_code=200)
    response.json.return_value = good
    monkeypatch.setattr('app.services.chat_config_client.httpx.get', lambda *_a, **_k: response)
    access = fetch_space_llm(['a', 'b', 'c'])
    assert [access.mode(slug) for slug in ('a', 'b', 'c')] == ['own', 'none', 'none']
    assert access.spaces['a'].allow_private is False and access.knowledge_memory_mode == 'llm'
    for status_code, body in ((404, good), (200, {}), (200, {'items': [{'collection': 'a', 'mode': 'own', 'base_url': '', 'model': ''}]})):
        response.status_code, response.json.return_value = status_code, body
        with pytest.raises(ChatConfigUnavailable):
            fetch_space_llm(['a'])
