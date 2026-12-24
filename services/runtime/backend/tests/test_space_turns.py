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
from app.schemas.chat import ChatRequest, ChatTrace, RetrievalHit, RetrievalSearchTrace, RetrievalTrace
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
        calls=[], searches=[], failing=set(), breaking=set(),
    )
    monkeypatch.setattr(chat_service, 'load_bot', lambda _id: state.bot)
    monkeypatch.setattr(space_turns, 'load_bot', lambda _id: state.bot)
    monkeypatch.setattr(chat_service, 'fetch_glossary', lambda *_: [])
    monkeypatch.setattr(chat_service, 'fetch_chat_provider', lambda *_: ChatProviderSnapshot(
        enabled=True, base_url='https://global.example', model='global-model', api_key='global-key',
    ))
    monkeypatch.setattr(chat_service, 'fetch_space_llm', lambda slugs: (
        None if state.access is None else SpaceLlmAccess(spaces={slug: state.access.get(slug, SpaceLlm(mode='none')) for slug in slugs})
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

    def stream(self, messages, model=None, temperature=None, cancel=None):
        if self._base_url in state.breaking:
            record(self, messages)
            yield f'Angefangen aus {self._default_model} [1]'
            raise llm_service.LLMError('broken', transient=True)
        yield record(self, messages)

    monkeypatch.setattr(llm_service.OpenAICompatibleLLM, 'chat_stream', stream)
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
    assert response.trace.outcome == 'answered'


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
    assert (events[-1].code, events[-1].stage) == ('llm_unavailable', 'generation')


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


# --- what an answer rests on ------------------------------------------------


def _assistant(content: str, *collections: str) -> list[dict]:
    return [{'role': 'user', 'content': 'x'}, {'role': 'assistant', 'content': content, 'collections': list(collections)}]


def test_a_broken_off_section_still_counts_for_the_history_and_the_numbering(world):
    world.breaking = {'https://global.example'}
    events = list(chat_service.handle_chat_stream(_ask()))
    text = ''.join(event.text for event in events if event.type == 'delta')
    assert 'Angefangen aus global-model [1]\n\nFür diesen Bereich' in text
    assert text.endswith('### Tier\n\nAntwort von tier-model [2]')
    trace, sources = events[-3].trace, events[-2].sources
    assert [(source.collection, source.ref) for source in sources] == [('tier', 2)]
    assert set(trace.content_spaces) == {'allgemein', 'tier'}


def test_the_trace_names_every_space_the_llm_had_before_it(world):
    """Descriptions and glossaries count without a source."""
    assert chat_service.handle_chat(_ask('Hallo', collections=['tier'])).trace.content_spaces == ['tier']
    world.access['recht'] = SpaceLlm(mode='global')
    response = chat_service.handle_chat(_ask(collections=['allgemein']))
    assert set(response.trace.content_spaces) == {'allgemein', 'recht'}


def test_history_is_filtered_for_spaces_the_person_can_no_longer_read(world):
    world.readable = ['allgemein']
    chat_service.handle_chat(_ask(history=_assistant('Alt aus Tier', 'tier')))
    assert 'Alt aus Tier' not in _seen(world)['https://global.example']
    world.calls.clear()
    world.readable = []
    chat_service.handle_chat(_ask('Hallo', history=_assistant('Alt aus Tier', 'tier')))
    assert 'Alt aus Tier' not in _seen(world)['https://global.example']


def test_a_bot_without_retrieval_gets_no_answers_from_own_spaces(world):
    world.bot = world.bot.model_copy(update={'retrieval': world.bot.retrieval.model_copy(update={'enabled': False})})
    history = [*_assistant('Alt aus Tier', 'tier'), *_assistant('Alt aus Allgemein', 'allgemein'),
               {'role': 'user', 'content': 'x'}, {'role': 'assistant', 'content': 'Alt unbekannt'}]
    response = chat_service.handle_chat(_ask('Hallo', history=history))
    text = _seen(world)['https://global.example']
    assert 'Alt aus Tier' not in text and 'Alt aus Allgemein' in text and 'Alt unbekannt' in text
    assert response.trace.content_spaces == ['allgemein']


@pytest.fixture
def n8n_world(world, monkeypatch):
    world.bot = BotConfig.model_validate({
        'id': 'b', 'name': 'B', 'system_prompt': 'x', 'model': {'provider': 'n8n', 'model': 'flow'},
        'retrieval': {'enabled': True, 'include_uncollected': False},
        'guard': {'require_sources': True, 'no_context_reply': 'Nichts gefunden.'},
        'n8n': {'webhook_url': 'https://n8n.example/webhook/x'},
    })
    world.flows = []

    def run_flow(_bot, _message, history, _user, scope):
        world.flows.append(SimpleNamespace(history=json.dumps(history), scope=scope))
        return SimpleNamespace(answer='', sources=[])

    monkeypatch.setattr(chat_service, '_run_n8n_flow_blocking', run_flow)
    monkeypatch.setattr('app.services.n8n_client.run_flow', run_flow)
    return world


@pytest.mark.parametrize('streaming', [False, True])
def test_an_n8n_flow_gets_only_approved_spaces_and_their_history(n8n_world, streaming):
    request = _ask(history=[*_assistant('Alt aus Tier', 'tier'), *_assistant('Alt aus Allgemein', 'allgemein')])
    if streaming:
        events = list(chat_service.handle_chat_stream(request))
        answer = ''.join(event.text for event in events if event.type == 'delta')
        trace = [event for event in events if event.type == 'trace'][-1].trace
    else:
        response = chat_service.handle_chat(request)
        answer, trace = response.answer, response.trace
    [flow] = n8n_world.flows
    assert flow.scope == ['allgemein']
    assert 'Alt aus Tier' not in flow.history and 'Alt aus Allgemein' in flow.history
    # The person learns what was not searched.
    assert trace.spaces_without_llm == ['Gesperrt'] and 'Gesperrt' in answer


def test_n8n_small_talk_needs_no_space_list(n8n_world, monkeypatch):
    monkeypatch.setattr(retrieval_client, 'list_collections', Mock(side_effect=AssertionError('asked')))
    chat_service.handle_chat(_ask('Hallo'))
    assert n8n_world.flows == []


def test_the_intake_question_is_recognised_in_a_hidden_answer(world):
    world.bot = BotConfig.model_validate({
        **world.bot.model_dump(), 'intake': {'question': 'Welche Sparte?', 'options': ['Tier', 'Recht']},
    })
    response = chat_service.handle_chat(_ask('Tier', collections=['allgemein'], history=[
        {'role': 'user', 'content': 'Was steht zur Frist im Vertrag?'}, {'role': 'assistant', 'content': 'Welche Sparte?'},
    ]))
    assert response.answer == 'Antwort von global-model [1]'


# --- planning ----------------------------------------------------------------


def _uncollected(world, monkeypatch):
    world.bot = world.bot.model_copy(update={'retrieval': world.bot.retrieval.model_copy(
        update={'include_uncollected': True, 'collections': ['tier']},
    )})
    TEXTS['__none__'] = 'Ohne Bereich.'
    world.hits = ['__none__']
    return world


@pytest.mark.parametrize('mode', ['own', 'none'])
def test_documents_without_a_space_stay_reachable_without_an_approved_space(world, monkeypatch, mode):
    _uncollected(world, monkeypatch)
    if mode == 'none':
        world.access['tier'] = SpaceLlm(mode='none')
    response = chat_service.handle_chat(_ask())
    assert response.answer == 'Antwort von global-model [1]'
    assert world.searches[-1] == ['__none__']


def test_own_spaces_answer_while_the_global_llm_is_unavailable(world, monkeypatch):
    monkeypatch.setattr(chat_service, 'fetch_chat_provider', Mock(side_effect=ChatConfigUnavailable('aus')))
    world.hits = ['tier', 'recht']
    response = chat_service.handle_chat(_ask(collections=['tier', 'recht']))
    assert [section.title for section in response.trace.sections] == ['Tier', 'Recht']
    assert chat_service.handle_chat(_ask('Hallo', collections=['tier', 'recht'])).answer.startswith('Antwort von tier-model')
    world.hits = ['tier', 'allgemein']
    answer = chat_service.handle_chat(_ask()).answer
    events = list(chat_service.handle_chat_stream(_ask()))
    assert events[0].type == 'trace' and events[-1].type == 'done'
    assert answer == ''.join(event.text for event in events if event.type == 'delta') == (
        '### Allgemein\n\nFür diesen Bereich konnte keine Antwort erzeugt werden.\n\n### Tier\n\nAntwort von tier-model [1]'
    )
    world.hits = ['allgemein']
    with pytest.raises(ChatConfigUnavailable):
        chat_service.handle_chat(_ask())


def test_a_question_without_hits_names_every_searched_space(world):
    """Weave-API turns it into a task for the owners of these spaces."""
    world.hits = []
    for collections, searched in ((None, {'allgemein', 'tier', 'recht'}), (['tier', 'recht'], {'tier', 'recht'})):
        trace = chat_service.handle_chat(_ask(collections=collections)).trace
        assert trace.guard.triggered and set(trace.retrieval.collections) == searched


def test_intents_only_an_agent_answers_are_searched_in_own_spaces(world, monkeypatch):
    world.bot = BotConfig.model_validate({
        **world.bot.model_dump(),
        'agent': {'enabled': True, 'subagents': [{'id': 's', 'name': 'S', 'mission': 'm', 'collections': ['allgemein']}]},
    })
    monkeypatch.setattr(chat_service, 'fetch_chat_provider', lambda *_: ChatProviderSnapshot(
        enabled=True, base_url='https://global.example', model='global-model', api_key='global-key', supports_tools=True,
    ))
    for collections in (['tier'], ['tier', 'recht']):
        world.hits = ['tier']
        response = chat_service.handle_chat(_ask('Fasse die Regelung zur Frist zusammen', collections=collections))
        assert response.answer == 'Antwort von tier-model [1]'


@pytest.fixture
def memory_world(world, monkeypatch):
    world.bot = world.bot.model_copy(update={'retrieval': world.bot.retrieval.model_copy(update={'memory': True})})
    world.memory = []

    def memory(_message, *, allowed_collections, **_kwargs):
        world.memory.append(list(allowed_collections))
        return {}

    def sources(_result, *, listing_only=False, offset=0):
        from app.schemas.chat import Source

        slug = world.memory[-1][0]
        return [f'[source {offset + 1}] {slug}'], [
            Source(source=slug, document_id=slug, chunk_id=1, collection=slug, ref=offset + 1),
        ]

    monkeypatch.setattr(retrieval_client, 'memory', memory)
    monkeypatch.setattr(chat_service, '_memory_sources', sources)
    return world


def test_a_question_about_the_documents_of_a_named_own_space_goes_to_its_memory(memory_world):
    memory_world.hits = []
    response = chat_service.handle_chat(_ask('Gibt es Dokumente im Bereich Tier?'))
    assert memory_world.memory == [['tier']] and set(_seen(memory_world)) == {'https://tier.example'}
    assert response.trace.intent == 'overview'


def test_an_overview_of_everything_leaves_no_space_out(memory_world, monkeypatch):
    monkeypatch.setattr(chat_service.settings, 'knowledge_memory_mode', 'extractive')
    for collections, titles in ((['tier', 'recht'], ['Tier', 'Recht']), (None, ['Allgemein', 'Tier', 'Recht'])):
        response = chat_service.handle_chat(_ask('Welche Dokumente gibt es?', collections=collections))
        assert [section.title for section in response.trace.sections] == titles


def test_a_question_about_one_document_asks_only_the_spaces_with_hits(memory_world, monkeypatch):
    monkeypatch.setattr(chat_service.settings, 'knowledge_memory_mode', 'extractive')
    for hits, url in ((['allgemein'], 'https://global.example'), (['recht'], 'https://recht.example')):
        memory_world.hits = hits
        memory_world.calls.clear()
        response = chat_service.handle_chat(_ask('Worum geht es in der Hundesatzung?'))
        assert [call.url for call in memory_world.calls] == [url] and response.trace.sections is None


def test_an_overview_the_llm_router_chose_still_reaches_own_spaces(memory_world, monkeypatch):
    from app.services import router

    monkeypatch.setattr(chat_service.settings, 'knowledge_memory_mode', 'extractive')
    monkeypatch.setattr(router, 'route', lambda *_a, **_k: router.RouterDecision(
        intent='overview', confidence=1.0, needs_retrieval=True, needs_tool=False,
    ))
    memory_world.hits = ['recht']
    response = chat_service.handle_chat(_ask('Was behandelt die Hundesatzung?', collections=['tier', 'recht']))
    assert response.answer == 'Antwort von recht-model [1]'


def test_the_document_list_has_no_section_for_documents_without_a_space(memory_world, monkeypatch):
    monkeypatch.setattr(chat_service.settings, 'knowledge_memory_mode', 'extractive')
    memory_world.bot = memory_world.bot.model_copy(update={
        'retrieval': memory_world.bot.retrieval.model_copy(update={'include_uncollected': True}),
    })
    memory_world.readable = ['tier']
    response = chat_service.handle_chat(_ask('Welche Dokumente gibt es?'))
    assert response.answer == 'Antwort von tier-model [1]'


def test_the_list_of_spaces_names_those_with_their_own_llm(memory_world, monkeypatch):
    monkeypatch.setattr(chat_service.settings, 'knowledge_memory_mode', 'extractive')
    monkeypatch.setattr(chat_service, '_memory_sources', lambda *_a, **_k: ([], []))
    chat_service.handle_chat(_ask('Was weißt du?', collections=['tier', 'recht']))
    [call] = memory_world.calls
    assert call.url == 'https://global.example' and '- Tier\\n- Recht\\n' in call.text
    assert 'Beschreibung' not in call.text.replace('Beschreibung allgemein', '')


def test_the_bot_says_which_spaces_it_may_not_use(world):
    world.access = {slug: SpaceLlm(mode='none') for slug in TEXTS}
    chat_service.handle_chat(_ask('Welches Wissen hast du?'))
    [call] = world.calls
    assert 'no knowledge space available' not in call.text
    assert 'LLM access not approved: Tier, Recht, Allgemein, Gesperrt' in call.text and 'Beschreibung' not in call.text


# --- running -------------------------------------------------------------------


def test_sections_beyond_the_limit_are_named(world):
    slugs = [f's{n}' for n in range(space_turns.MAX_SECTIONS + 1)]
    TEXTS.update({slug: f'Text {slug}' for slug in slugs})
    world.access = {slug: SpaceLlm(mode='own', base_url=f'https://{slug}.example', model=slug) for slug in slugs}
    world.readable = world.hits = slugs
    answer = chat_service.handle_chat(_ask()).answer
    assert answer.endswith('höchstens 5 Abschnitte hat: S5. Frage nach diesen Bereichen einzeln.')
    streamed = ''.join(event.text for event in chat_service.handle_chat_stream(_ask()) if event.type == 'delta')
    assert streamed == answer


def test_only_one_section_asks_for_follow_up_questions(world, monkeypatch):
    asked = []
    monkeypatch.setattr(chat_service, 'suggestions_enabled', lambda _bot: True)
    monkeypatch.setattr(chat_service, '_suggestions', lambda bot, *_args: asked.append(bot.model.model))
    chat_service.handle_chat(_ask())
    assert asked == ['tier-model']


def test_the_stream_stays_alive_while_the_next_section_searches(world, monkeypatch):
    import time

    from app.services.chat_common import Keepalive

    search = retrieval_client.search

    def slow(*, allowed_collections, **kwargs):
        if allowed_collections == ['tier']:
            time.sleep(0.3)
        return search(allowed_collections=allowed_collections, **kwargs)

    monkeypatch.setattr(retrieval_client, 'search', slow)
    monkeypatch.setattr(chat_service.settings, 'stream_keepalive_seconds', 0.05)
    events, at_tier = list(chat_service.handle_chat_stream(_ask())), []
    text = ''
    for event in events:
        if isinstance(event, Keepalive) and 'global-model' in text:
            at_tier.append(event)
        elif getattr(event, 'type', '') == 'delta':
            text += event.text
    assert at_tier and text.endswith('Antwort von tier-model [2]')
    timings = events[-3].trace.timings_ms
    assert timings['total_ms'] >= 300 > timings['ttft_ms'] and timings['total_ms'] >= timings['retrieval_ms']


def test_leaving_while_the_next_section_searches_spares_its_llm(world, monkeypatch):
    import threading

    from app.services.chat_common import Keepalive

    go_on, searched, search = threading.Event(), threading.Event(), retrieval_client.search

    def slow(*, allowed_collections, **kwargs):
        if allowed_collections == ['tier']:
            go_on.wait(5)
            searched.set()
        return search(allowed_collections=allowed_collections, **kwargs)

    monkeypatch.setattr(retrieval_client, 'search', slow)
    monkeypatch.setattr(chat_service.settings, 'stream_keepalive_seconds', 0.02)
    events, text = chat_service.handle_chat_stream(_ask()), ''
    for event in events:
        if isinstance(event, Keepalive) and 'global-model' in text:
            break
        text += getattr(event, 'text', '')
    events.close()
    go_on.set()
    assert searched.wait(5)
    for thread in threading.enumerate():
        if thread.name in ('chat-section-start', 'chat-turn-graph'):
            thread.join(5)
    assert 'https://tier.example' not in _seen(world)


def test_fetch_space_llm_asks_in_parts(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest:8000')
    monkeypatch.setattr(settings, 'chat_config_service_token', 'token')
    sizes = []

    def get(_url, *, params, **_kwargs):
        sizes.append(len(params['collections']))
        response = Mock(status_code=200)
        response.json.return_value = {'items': [{'collection': slug, 'mode': 'global'} for slug in params['collections']]}
        return response

    monkeypatch.setattr('app.services.chat_config_client.httpx.get', get)
    slugs = [f'bereich-{n}' for n in range(450)]
    access = fetch_space_llm(slugs)
    assert sizes == [200, 200, 50] and all(access.mode(slug) == 'global' for slug in slugs)


def test_fetch_glossary_asks_in_parts(monkeypatch):
    from app.core.config import settings
    from app.services.chat_config_client import fetch_glossary

    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest:8000')
    monkeypatch.setattr(settings, 'chat_config_service_token', 'token')

    def get(_url, *, params, **_kwargs):
        assert len(params['collections']) <= 200
        response = Mock(status_code=200)
        response.json.return_value = {'items': [
            {'collection': slug, 'term': 'T', 'meaning': 'M'} for slug in params['collections']
        ]}
        return response

    monkeypatch.setattr('app.services.chat_config_client.httpx.get', get)
    slugs = [f'bereich-{n}' for n in range(450)]
    assert [item['collection'] for item in fetch_glossary(slugs)] == slugs


def test_the_evaluation_judge_sees_only_approved_spaces(world):
    from app.services import answer_eval

    response = chat_service.handle_chat(_ask(collections=['allgemein']))
    assert answer_eval._judge_may_see(response, [_chunk('allgemein')])
    assert not answer_eval._judge_may_see(response, [_chunk('tier')])
    assert not answer_eval._judge_may_see(chat_service.handle_chat(_ask(collections=['tier'])), [])


# --- a technical identity (contracts/technical-identities.md) ------------------------


@pytest.fixture
def technical(world, monkeypatch):
    """`world` as a technical identity sees it: its spaces come from the
    lookup by slug, and the bot would also search documents without one."""
    world.bot = world.bot.model_copy(update={
        'retrieval': world.bot.retrieval.model_copy(update={'include_uncollected': True}),
    })
    world.hits = ['tier', 'recht', 'allgemein', 'gesperrt']
    rows = {space.slug: space for space in retrieval_client.list_collections()}

    def never(*_args, **_kwargs):
        raise AssertionError('a technical identity has no team or person grant to list spaces by')

    monkeypatch.setattr(retrieval_client, 'list_collections', never)
    monkeypatch.setattr(retrieval_client, 'lookup_collections', lambda slugs: [rows[slug] for slug in slugs if slug in rows])

    def ask(*grant: str, stream: bool = False):
        request = _ask(user={'kind': 'technical', 'id': 'ident-1', 'allowed_bots': ['b'], 'allowed_collections': list(grant)})
        if not stream:
            return chat_service.handle_chat(request)
        return list(chat_service.handle_chat_stream(request))

    return SimpleNamespace(world=world, ask=ask)


@pytest.mark.parametrize('stream', [False, True])
def test_sections_of_a_technical_identity_cover_only_its_spaces(technical, stream):
    """The LLM access per space (ADR 0011) applies as for a person, inside
    the grant: 'recht' is not granted, 'gesperrt' has no LLM."""
    technical.ask('tier', 'allgemein', 'gesperrt', stream=stream)
    searched = {slug for scope in technical.world.searches for slug in scope}
    assert searched == {'tier', 'allgemein'}
    seen = _seen(technical.world)
    assert set(seen) == {'https://tier.example', 'https://global.example'}
    for url, own in (('https://tier.example', 'tier'), ('https://global.example', 'allgemein')):
        assert TEXTS[own] in seen[url]
        assert all(text not in seen[url] for slug, text in TEXTS.items() if slug != own)
    assert all('Recht' not in text for text in seen.values())


def test_sections_count_no_documents_without_a_space_for_a_technical_identity(technical):
    """One space with its own LLM is one scope. Were documents without a
    space in scope, the shared LLM would be asked about them as well."""
    [scope] = space_turns.plan(_ask(
        user={'kind': 'technical', 'allowed_bots': ['b'], 'allowed_collections': ['tier']},
    ))
    assert scope.own is not None and [space.slug for space in scope.readable] == ['tier']
    assert technical.world.searches == []
    assert technical.ask('tier').sources[0].collection == 'tier'
    assert technical.world.searches == [['tier']]


def test_a_bot_that_is_not_granted_is_denied_before_anything_is_looked_up(technical):
    request = _ask(user={'kind': 'technical', 'allowed_bots': ['another'], 'allowed_collections': ['tier']})
    with pytest.raises(chat_service.BotPermissionDenied):
        chat_service.handle_chat(request)
    assert technical.world.searches == technical.world.calls == []


def test_every_section_answer_is_answered_and_its_cited_hits_are_marked(world):
    for trace in (chat_service.handle_chat(_ask()).trace, list(chat_service.handle_chat_stream(_ask()))[-3].trace):
        assert trace.outcome == 'answered'
        assert [(hit.collection, hit.cited) for hit in trace.retrieval.hits] == [('allgemein', True), ('tier', True)]


def _section_trace(outcome: str | None) -> ChatTrace:
    return ChatTrace(intent='knowledge', confidence=1.0, needs_retrieval=True, needs_tool=False, router_mode='rules',
                     outcome=outcome)


@pytest.mark.parametrize(('steps', 'outcome'), [
    ([('add', 'answered'), ('guarded', 'no_context')], 'answered'),
    ([('fail', None), ('add', 'answered')], 'answered'),
    ([('guarded', 'no_context'), ('guarded', 'no_context')], 'no_context'),
    ([('guarded', 'refused'), ('guarded', 'refused')], 'refused'),
    ([('add', 'other'), ('add', 'other')], 'other'),
    ([('guarded', 'clarify'), ('guarded', 'no_context')], 'other'),
    ([('fail', None), ('guarded', 'no_context')], 'other'),
])
def test_the_outcome_of_several_sections(steps, outcome):
    result = space_turns._Sections(_ask(), [], 0.0)
    scope = chat_service.TurnScope(title='Teil')
    for step, section_outcome in steps:
        if step == 'add':
            result.add(scope, 'Text', [], _section_trace(section_outcome))
        elif step == 'guarded':
            result.guarded(_section_trace(section_outcome))
        else:
            result.fail(scope)
    assert result.outcome(_section_trace(None)) == outcome


def test_several_sections_report_no_index_version_but_keep_their_cited_hits():
    def trace(version: str) -> ChatTrace:
        return _section_trace('answered').model_copy(update={'retrieval': RetrievalTrace(
            candidates=1, used=1, search=RetrievalSearchTrace(index_version=version),
            hits=[RetrievalHit(rank=1, document_id=version, chunk_id=1, cited=True)],
        )})

    scope = chat_service.TurnScope(title='Teil')
    one = space_turns._Sections(_ask(), [scope], 0.0)
    one.add(scope, 'Text', [], trace('v1'))
    assert one.trace(None).retrieval.search.index_version == 'v1'

    for second in ('add', 'guarded'):
        several = space_turns._Sections(_ask(), [scope, scope], 0.0)
        several.add(scope, 'Text', [], trace('v1'))
        if second == 'add':
            several.add(scope, 'Text', [], trace('v2'))
        else:
            several.guarded(trace('v2'))
        merged = several.trace(None).retrieval
        assert merged.search.index_version is None
        assert [hit.cited for hit in merged.hits] == [True] * len(several.traces)
