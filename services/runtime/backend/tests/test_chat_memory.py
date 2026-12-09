"""Knowledge memory in Runtime (ADR-0009): the 'overview' intent, the
overview turn against Weave-Retrieval's POST /api/v1/memory, its sources,
and every fallback to the regular knowledge turn. Weave-Retrieval is mocked
at the httpx seam, like tests/test_chat_e2e.py."""

import pytest

from app.core.config import settings
from app.services import router as router_service
from app.services.botconfig import load_bot as real_load_bot
from tests.conftest import AUTH_HEADERS, client
from tests.test_chat_e2e import _FakeResponse, _chunk, _readable_collections_response, _search_response

OVERVIEW_QUESTION = 'Was ist im Wissensbereich Vertraege?'
BODY = {'bot_id': 'legal-support', 'message': OVERVIEW_QUESTION, 'user': {'id': 'u-1', 'team': 'PLATZHALTER-team-id-legal'}}
# The same kind of question without naming a space: with the memory off it
# still takes the knowledge turn (a named space gets its document list).
UNNAMED_BODY = {**BODY, 'message': 'Was ist im Wissensbereich?'}

MEMORY = {
    'collections': [{
        'collection': 'vertraege', 'name': 'Vertraege', 'description': 'Arbeitsverträge',
        'summary': 'Muster und Regeln für Arbeitsverträge.', 'topics': ['Kündigung'], 'stale': False,
        'document_count': 1, 'documents': [{'document_id': 'doc-1', 'title': 'Arbeitsvertrag', 'document_type': 'Vertrag'}],
    }],
    'documents': [{
        'document_id': 'doc-1', 'collection': 'vertraege', 'title': 'Arbeitsvertrag', 'document_type': 'Vertrag',
        'summary': 'Regelt Probezeit und Kündigung.', 'key_points': ['Kündigungsfrist drei Monate'],
        'original_filename': 'arbeitsvertrag.pdf', 'document_version': 2, 'source': 'arbeitsvertrag.pdf',
        'source_kind': 'upload',
    }],
}


def _bot_without_filters(bot_id):
    bot = real_load_bot(bot_id)
    return bot.model_copy(update={'retrieval': bot.retrieval.model_copy(update={'filters': type(bot.retrieval.filters)()})})


@pytest.fixture
def memory_on(monkeypatch):
    monkeypatch.setattr(settings, 'knowledge_memory_mode', 'llm')
    monkeypatch.setattr('app.services.chat.load_bot', _bot_without_filters)
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())


def _retrieval(monkeypatch, memory_response):
    calls = []

    def _post(url, headers=None, json=None, timeout=None):
        calls.append((url.rsplit('/', 1)[-1], json))
        if url.endswith('/memory'):
            return memory_response
        return _FakeResponse(200, _search_response(_chunk()))

    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _post)
    return calls


def _memory_with_search(search: dict, focus_documents=None, cards=None, memory=MEMORY) -> dict:
    """A Weave-Retrieval that runs the chunk search in the memory call
    (`include_chunks`) and returns it embedded."""
    return {**memory, 'search': search, 'focus_documents': focus_documents, 'cards': cards or []}


# --- router -------------------------------------------------------------------


@pytest.mark.parametrize('message', [
    'Was weißt du?',
    'Was ist im Wissensbereich Personal?',
    'Welche Dokumente gibt es zum Thema Urlaub?',
    'Worum geht es in der Reisekostenrichtlinie?',
    'Which documents do you have about travel?',
    # A greeting no longer hides the question behind it.
    'Hallo, was weißt du?',
])
def test_overview_questions_route_to_overview_only_with_memory(message):
    bot = real_load_bot('legal-support')
    assert router_service.route(message, bot, memory=True).intent == 'overview'
    assert router_service.route(message, bot).intent in ('conversational', 'knowledge')


@pytest.mark.parametrize('message', [
    'Wie lang ist die Kündigungsfrist im Arbeitsvertrag?',
    # Detail questions a summary cannot answer: they keep the chunk search and its guard.
    'Welche Dokumente sind für den Visumsantrag nötig?',
    'Was steht im Dokument zur Kündigungsfrist?',
    'Worum geht es im Abschnitt 3 des Arbeitsvertrags?',
    'Which documents do I need to submit for reimbursement?',
    'What files are allowed for upload?',
])
def test_other_questions_keep_their_intent_with_memory(message):
    bot = real_load_bot('legal-support')
    assert router_service.route(message, bot, memory=True) == router_service.route(message, bot)


def test_llm_router_knows_overview_only_with_memory():
    bot = real_load_bot('legal-support')

    def answer(messages, model):
        return '{"intent": "overview", "confidence": 0.8}'

    decision = router_service.route('x', bot, 'llm', answer, memory=True)
    assert (decision.intent, decision.needs_retrieval, decision.router_fallback) == ('overview', True, False)
    assert router_service.route('x', bot, 'llm', answer).router_fallback is True
    assert 'overview:' in router_service._LLM_MEMORY_SYSTEM_PROMPT and 'six intents' in router_service._LLM_MEMORY_SYSTEM_PROMPT


# --- overview turn ------------------------------------------------------------


def test_overview_turn_answers_from_memory_with_sources(memory_on, monkeypatch):
    calls = _retrieval(monkeypatch, _FakeResponse(200, MEMORY))
    resp = client.post('/internal/chat', json=BODY, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()

    assert [name for name, _ in calls] == ['memory']  # no chunk search needed
    payload = calls[0][1]
    assert payload['allowed_collections'] == ['vertraege', '__none__']  # the same scope a knowledge turn gets
    assert payload['query'] == OVERVIEW_QUESTION
    # The overview call asks for no chunks/cards: the default body is unchanged.
    assert set(payload) == {'query', 'allowed_collections', 'allowed_teams', 'collection', 'limit'}

    assert '[context:2]' in body['answer']
    overview, document = body['sources']
    assert overview['memory_kind'] == 'collection' and overview['document_id'] == 'collection:vertraege'
    assert overview['original_filename'] == 'Übersicht: Vertraege' and overview['chunk_id'] == 0
    assert document['memory_kind'] == 'document' and document['document_id'] == 'doc-1'
    assert document['source_kind'] == 'upload' and document['document_version'] == 2
    trace = body['trace']
    assert trace['intent'] == 'overview' and trace['guard'] is None
    assert trace['retrieval']['collections'] == ['vertraege', '__none__']
    assert 'memory_ms' in trace['timings_ms']


@pytest.mark.parametrize('memory_response', [
    _FakeResponse(200, {'collections': [], 'documents': []}),  # nothing built yet
    _FakeResponse(404, {'detail': 'Not Found'}),  # an older Weave-Retrieval
    _FakeResponse(503, {'detail': 'down'}),
])
def test_overview_turn_falls_back_to_the_chunk_search(memory_on, monkeypatch, memory_response):
    calls = _retrieval(monkeypatch, memory_response)
    body = client.post('/internal/chat', json=BODY, headers=AUTH_HEADERS).json()
    assert [name for name, _ in calls] == ['memory', 'search']
    assert body['trace']['intent'] == 'overview'
    assert body['sources'][0]['memory_kind'] is None and body['sources'][0]['chunk_id'] == 1


def test_empty_memory_still_answers_what_do_you_know_from_the_bot_overview(memory_on, monkeypatch):
    """ADR-0009 §7: with nothing built, 'Was weißt du?' gets the same answer
    as without the memory (the overview block), never the guard reply."""
    calls = []

    def _post(url, headers=None, json=None, timeout=None):
        calls.append(url.rsplit('/', 1)[-1])
        return _FakeResponse(200, {'collections': [], 'documents': []} if url.endswith('/memory') else _search_response())

    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _post)
    body = client.post('/internal/chat', json={**BODY, 'message': 'Was weißt du?'}, headers=AUTH_HEADERS).json()
    assert calls == ['memory']
    assert body['trace']['intent'] == 'conversational' and body['trace']['guard'] is None
    assert body['answer'] != real_load_bot('legal-support').guard.no_context_reply


@pytest.mark.parametrize('mode', ['Off', 'disabled', ''])
def test_an_unknown_mode_keeps_the_memory_off(monkeypatch, mode):
    monkeypatch.setattr(settings, 'knowledge_memory_mode', mode)
    monkeypatch.setattr('app.services.chat.load_bot', _bot_without_filters)
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    calls = _retrieval(monkeypatch, _FakeResponse(200, MEMORY))
    assert client.post('/internal/chat', json=UNNAMED_BODY, headers=AUTH_HEADERS).json()['trace']['intent'] == 'knowledge'
    assert [name for name, _ in calls] == ['search']


def test_bot_filters_the_memory_cannot_apply_skip_it(monkeypatch):
    monkeypatch.setattr(settings, 'knowledge_memory_mode', 'llm')
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    calls = _retrieval(monkeypatch, _FakeResponse(200, MEMORY))
    client.post('/internal/chat', json=BODY, headers=AUTH_HEADERS)  # legal-support filters department: legal
    assert [name for name, _ in calls] == ['search']


def test_memory_off_leaves_routing_and_retrieval_unchanged(monkeypatch):
    monkeypatch.setattr('app.services.chat.load_bot', _bot_without_filters)
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    calls = _retrieval(monkeypatch, _FakeResponse(200, MEMORY))
    body = client.post('/internal/chat', json=UNNAMED_BODY, headers=AUTH_HEADERS).json()
    assert [name for name, _ in calls] == ['search']
    assert body['trace']['intent'] == 'knowledge'


SPACE_LIST = {
    'collections': [{
        'collection': 'vertraege', 'name': 'Vertraege', 'description': 'Arbeitsverträge', 'summary': None,
        'topics': [], 'stale': False, 'document_count': 1,
        'documents': [{'document_id': 'doc-1', 'title': 'arbeitsvertrag.docx', 'document_type': None}],
    }],
    'documents': [],
}


@pytest.mark.parametrize('message', [
    'Was ist im Wissensbereich Vertraege?',
    'Gibt es spezifische Dokumente zu Vertraege, auf die du zugreifen kannst?',
])
def test_memory_off_still_lists_the_documents_of_a_named_space(monkeypatch, message):
    """A chunk search cannot tell which documents a space holds and ended in
    the guard ("Keine passende Quelle"); the named space's document list
    (no summaries needed) answers it instead."""
    monkeypatch.setattr('app.services.chat.load_bot', _bot_without_filters)
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    calls = _retrieval(monkeypatch, _FakeResponse(200, SPACE_LIST))
    body = client.post('/internal/chat', json={**BODY, 'message': message}, headers=AUTH_HEADERS).json()
    assert body['trace']['intent'] == 'overview'
    assert [name for name, _ in calls] == ['memory']
    assert 'include_chunks' not in calls[0][1] or calls[0][1]['include_chunks'] is False
    assert [source['original_filename'] for source in body['sources']] == ['Übersicht: Vertraege']
    assert not (body['trace'].get('guard') or {}).get('triggered')
    assert 'Keine' not in body['answer']


def test_memory_off_named_space_with_nothing_listed_falls_back_to_the_knowledge_turn(monkeypatch):
    monkeypatch.setattr('app.services.chat.load_bot', _bot_without_filters)
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    calls = _retrieval(monkeypatch, _FakeResponse(200, {'collections': [], 'documents': []}))
    client.post('/internal/chat', json=BODY, headers=AUTH_HEADERS)
    assert [name for name, _ in calls] == ['memory', 'search']


def test_a_bot_without_the_memory_never_gets_the_space_list(monkeypatch):
    def _bot_without_memory(bot_id):
        bot = _bot_without_filters(bot_id)
        return bot.model_copy(update={'retrieval': bot.retrieval.model_copy(update={'memory': False})})

    monkeypatch.setattr('app.services.chat.load_bot', _bot_without_memory)
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    calls = _retrieval(monkeypatch, _FakeResponse(200, SPACE_LIST))
    assert client.post('/internal/chat', json=BODY, headers=AUTH_HEADERS).json()['trace']['intent'] == 'knowledge'
    assert [name for name, _ in calls] == ['search']


# --- knowledge turn: orientation before the chunk search (ADR-0009 §10a) ----

KNOWLEDGE_QUESTION = 'Wie lang ist die Kündigungsfrist im Arbeitsvertrag?'
KNOWLEDGE_BODY = {**BODY, 'message': KNOWLEDGE_QUESTION}


def test_knowledge_turn_focuses_the_chunk_search_on_the_memory_documents(memory_on, monkeypatch):
    search = {**_search_response(_chunk()), 'trace': {'vector_candidates': 3, 'returned': 1}}
    calls = _retrieval(monkeypatch, _FakeResponse(200, _memory_with_search(search, ['doc-1'])))
    body = client.post('/internal/chat', json=KNOWLEDGE_BODY, headers=AUTH_HEADERS).json()

    # One call: the memory runs the (focused) chunk search itself.
    assert [name for name, _ in calls] == ['memory']
    memory_payload = calls[0][1]
    bot = _bot_without_filters('legal-support')
    assert memory_payload['query'] == KNOWLEDGE_QUESTION
    assert memory_payload['allowed_collections'] == ['vertraege', '__none__']
    assert memory_payload['limit'] == 5
    assert memory_payload['include_chunks'] is True and memory_payload['include_cards'] is True
    assert memory_payload['card_limit'] == 5
    assert (memory_payload['top_k'], memory_payload['final_k']) == (bot.retrieval.top_k, bot.retrieval.final_k)
    assert 'rerank' not in memory_payload  # only sent when off, like search()

    trace = body['trace']
    assert trace['intent'] == 'knowledge' and trace['guard'] is None
    assert trace['retrieval']['focus_documents'] == ['doc-1']
    assert 'memory_ms' in trace['timings_ms'] and 'retrieval_ms' in trace['timings_ms']
    # Sources are the chunks only, never the summaries.
    assert [source['memory_kind'] for source in body['sources']] == [None]
    assert body['sources'][0]['chunk_id'] == 1
    assert '[context:1]' in body['answer']


def test_memory_answering_with_the_unfocused_search_needs_no_second_call(memory_on, monkeypatch):
    search = {**_search_response(_chunk(document_id='doc-9')), 'trace': {'vector_candidates': 9, 'returned': 1}}
    calls = _retrieval(monkeypatch, _FakeResponse(200, _memory_with_search(search, None)))
    body = client.post('/internal/chat', json=KNOWLEDGE_BODY, headers=AUTH_HEADERS).json()
    assert [name for name, _ in calls] == ['memory']
    assert body['trace']['retrieval']['focus_documents'] is None
    assert body['sources'][0]['document_id'] == 'doc-9' and body['trace']['guard'] is None
    # The trace describes the search the memory actually used.
    assert [hit['document_id'] for hit in body['trace']['retrieval']['hits']] == ['doc-9']
    assert body['trace']['retrieval']['search']['vector_candidates'] == 9
    assert 'memory_ms' in body['trace']['timings_ms']


def test_focused_search_without_hits_retries_unfocused(memory_on, monkeypatch):
    """An older Weave-Retrieval ignores `include_chunks` (no `search` key):
    the runtime searches itself, focused first, then unfocused."""
    calls = []

    def _post(url, headers=None, json=None, timeout=None):
        calls.append((url.rsplit('/', 1)[-1], json))
        if url.endswith('/memory'):
            return _FakeResponse(200, MEMORY)
        if json['filters']:
            return _FakeResponse(200, {**_search_response(), 'trace': {'vector_candidates': 1, 'returned': 0}})
        return _FakeResponse(200, {**_search_response(_chunk(document_id='doc-9')), 'trace': {'vector_candidates': 9}})

    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _post)
    body = client.post('/internal/chat', json=KNOWLEDGE_BODY, headers=AUTH_HEADERS).json()
    assert [name for name, _ in calls] == ['memory', 'search', 'search']
    assert calls[1][1]['filters'] == {'document_ids': ['doc-1']} and calls[2][1]['filters'] is None
    assert body['trace']['retrieval']['focus_documents'] is None
    assert body['sources'][0]['document_id'] == 'doc-9' and body['trace']['guard'] is None
    # The trace describes the unfocused retry -- the search actually used.
    assert [hit['document_id'] for hit in body['trace']['retrieval']['hits']] == ['doc-9']
    assert body['trace']['retrieval']['search']['vector_candidates'] == 9
    assert body['trace']['retrieval']['search']['returned'] == 1


@pytest.mark.parametrize('memory_response', [
    _FakeResponse(200, {'collections': [], 'documents': []}),
    _FakeResponse(404, {'detail': 'Not Found'}),
    _FakeResponse(503, {'detail': 'down'}),
    # A malformed embedded search is treated like an outage.
    _FakeResponse(200, {'collections': [], 'documents': [], 'search': {'results': 'bad'}, 'focus_documents': None}),
])
def test_empty_or_unavailable_memory_searches_exactly_as_before(memory_on, monkeypatch, memory_response):
    calls = _retrieval(monkeypatch, memory_response)
    body = client.post('/internal/chat', json=KNOWLEDGE_BODY, headers=AUTH_HEADERS).json()
    assert [name for name, _ in calls] == ['memory', 'search']
    assert calls[1][1]['filters'] is None
    assert body['trace']['retrieval']['focus_documents'] is None and body['trace']['guard'] is None


def test_guard_stays_when_the_memory_search_finds_nothing(memory_on, monkeypatch):
    calls = _retrieval(monkeypatch, _FakeResponse(200, _memory_with_search(_search_response(), None)))
    body = client.post('/internal/chat', json=KNOWLEDGE_BODY, headers=AUTH_HEADERS).json()
    assert [name for name, _ in calls] == ['memory']
    assert body['trace']['guard'] == {'triggered': True, 'reason': 'no_context', 'topic': None}
    assert body['sources'] == []


def test_knowledge_cards_are_shown_in_the_orientation_block(monkeypatch):
    from app.services import chat as chat_service

    cards = [{
        'card_id': 1, 'collection': 'vertraege', 'question': 'Wie lang ist die Kündigungsfrist?',
        'answer': 'Drei Monate zum Quartalsende.', 'keywords': [], 'document_id': 'doc-1',
        'source_document_ids': ['doc-1'], 'score': 0.8,
    }]
    _retrieval(monkeypatch, _FakeResponse(200, _memory_with_search(_search_response(_chunk()), ['doc-1'], cards)))
    bot = _bot_without_filters('legal-support')
    user = chat_service.ChatUser(id='u-1', team='PLATZHALTER-team-id-legal')
    focus, orientation, hits = chat_service._memory_focus(bot, user, 'q', ['vertraege'], chunks={'top_k': None})
    assert focus == ['doc-1'] and [hit.document_id for hit in hits] == ['doc-1']
    assert '- Q: Wie lang ist die Kündigungsfrist? A: Drei Monate zum Quartalsende.' in orientation
    assert 'not citable' in orientation.split('Knowledge cards')[1]

    # Cards alone (no document summaries) still make an orientation block.
    _retrieval(monkeypatch, _FakeResponse(200, _memory_with_search(
        _search_response(_chunk()), ['doc-1'], cards, memory={'collections': [], 'documents': []},
    )))
    focus, orientation, _ = chat_service._memory_focus(bot, user, 'q', ['vertraege'], chunks={'top_k': None})
    assert focus == ['doc-1'] and 'Q: Wie lang ist die Kündigungsfrist?' in orientation


def test_guard_stays_when_the_focused_and_unfocused_search_find_nothing(memory_on, monkeypatch):
    calls = []

    def _post(url, headers=None, json=None, timeout=None):
        calls.append(url.rsplit('/', 1)[-1])
        return _FakeResponse(200, MEMORY if url.endswith('/memory') else _search_response())

    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _post)
    body = client.post('/internal/chat', json=KNOWLEDGE_BODY, headers=AUTH_HEADERS).json()
    assert calls == ['memory', 'search', 'search']
    assert body['trace']['guard'] == {'triggered': True, 'reason': 'no_context', 'topic': None}
    assert body['answer'] == real_load_bot('legal-support').guard.no_context_reply and body['sources'] == []


def test_knowledge_turn_without_a_scope_never_reads_the_memory(memory_on, monkeypatch):
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response(
        {'slug': 'other', 'name': 'Other', 'description': None, 'public': True},
    ))
    calls = _retrieval(monkeypatch, _FakeResponse(200, MEMORY))
    body = client.post('/internal/chat', json=KNOWLEDGE_BODY, headers=AUTH_HEADERS).json()
    assert calls == []
    assert body['trace']['guard'] == {'triggered': True, 'reason': 'no_collections', 'topic': None}


def test_knowledge_turn_with_memory_off_or_bot_filters_is_unchanged(monkeypatch):
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    monkeypatch.setattr('app.services.chat.load_bot', _bot_without_filters)
    calls = _retrieval(monkeypatch, _FakeResponse(200, MEMORY))
    body = client.post('/internal/chat', json=KNOWLEDGE_BODY, headers=AUTH_HEADERS).json()  # mode off
    assert [name for name, _ in calls] == ['search'] and calls[0][1]['filters'] is None
    assert body['trace']['retrieval']['focus_documents'] is None and 'memory_ms' not in body['trace']['timings_ms']

    monkeypatch.setattr(settings, 'knowledge_memory_mode', 'llm')
    monkeypatch.setattr('app.services.chat.load_bot', real_load_bot)  # legal-support filters department: legal
    calls.clear()
    client.post('/internal/chat', json=KNOWLEDGE_BODY, headers=AUTH_HEADERS)
    assert [name for name, _ in calls] == ['search'] and calls[0][1]['filters'] == {'department': 'legal'}


def test_mode_saved_in_ingest_wins_over_the_environment(monkeypatch):
    from app.services.chat_config_client import ChatProviderSnapshot

    monkeypatch.setattr('app.services.chat.load_bot', _bot_without_filters)
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    calls = _retrieval(monkeypatch, _FakeResponse(200, MEMORY))
    monkeypatch.setattr(
        'app.services.chat.fetch_chat_provider',
        lambda endpoint: ChatProviderSnapshot(enabled=False, knowledge_memory_mode='extractive'),
    )
    assert client.post('/internal/chat', json=BODY, headers=AUTH_HEADERS).json()['trace']['intent'] == 'overview'
    assert [name for name, _ in calls] == ['memory']

    monkeypatch.setattr(settings, 'knowledge_memory_mode', 'llm')
    monkeypatch.setattr(
        'app.services.chat.fetch_chat_provider',
        lambda endpoint: ChatProviderSnapshot(enabled=False, knowledge_memory_mode='off'),
    )
    assert client.post('/internal/chat', json=UNNAMED_BODY, headers=AUTH_HEADERS).json()['trace']['intent'] == 'knowledge'


# --- per-bot switches ---------------------------------------------------------


def test_a_bot_can_switch_the_memory_off_for_itself(memory_on, monkeypatch):
    def _bot_without_memory(bot_id):
        bot = _bot_without_filters(bot_id)
        return bot.model_copy(update={'retrieval': bot.retrieval.model_copy(update={'memory': False})})

    monkeypatch.setattr('app.services.chat.load_bot', _bot_without_memory)
    calls = _retrieval(monkeypatch, _FakeResponse(200, MEMORY))
    body = client.post('/internal/chat', json=BODY, headers=AUTH_HEADERS).json()
    assert 'memory' not in [name for name, _ in calls]
    assert body['trace']['intent'] != 'overview'


def test_a_bot_without_rerank_asks_retrieval_to_skip_it(memory_on, monkeypatch):
    def _bot_without_rerank(bot_id):
        bot = _bot_without_filters(bot_id)
        return bot.model_copy(update={'retrieval': bot.retrieval.model_copy(update={'rerank': False, 'memory': False})})

    monkeypatch.setattr('app.services.chat.load_bot', _bot_without_rerank)
    calls = _retrieval(monkeypatch, _FakeResponse(200, MEMORY))
    client.post('/internal/chat', json={**BODY, 'message': 'Wie lang ist die Kündigungsfrist?'}, headers=AUTH_HEADERS)
    searches = [payload for name, payload in calls if name == 'search']
    assert searches and all(payload['rerank'] is False for payload in searches)


def test_a_bot_without_rerank_passes_it_to_the_memory_search(memory_on, monkeypatch):
    def _bot_without_rerank(bot_id):
        bot = _bot_without_filters(bot_id)
        return bot.model_copy(update={'retrieval': bot.retrieval.model_copy(update={'rerank': False})})

    monkeypatch.setattr('app.services.chat.load_bot', _bot_without_rerank)
    calls = _retrieval(monkeypatch, _FakeResponse(200, _memory_with_search(_search_response(_chunk()), ['doc-1'])))
    client.post('/internal/chat', json=KNOWLEDGE_BODY, headers=AUTH_HEADERS)
    assert [name for name, _ in calls] == ['memory'] and calls[0][1]['rerank'] is False


def test_a_bot_router_mode_overrides_the_runtime_wide_one(memory_on, monkeypatch):
    def _bot_with_llm_router(bot_id):
        return _bot_without_filters(bot_id).model_copy(update={'router_mode': 'llm'})

    monkeypatch.setattr('app.services.chat.load_bot', _bot_with_llm_router)
    monkeypatch.setattr(settings, 'router_mode', 'rules')
    _retrieval(monkeypatch, _FakeResponse(200, MEMORY))
    body = client.post('/internal/chat', json=BODY, headers=AUTH_HEADERS).json()
    assert body['trace']['router_mode'] == 'llm'


def _capture_prompts(monkeypatch):
    from app.services.llm import FakeLLM

    prompts: list[str] = []
    original = FakeLLM.chat

    def _chat(self, messages, model=None, temperature=None):
        prompts.append('\n'.join(message['content'] for message in messages))
        return original(self, messages, model=model, temperature=temperature)

    monkeypatch.setattr(FakeLLM, 'chat', _chat)
    return prompts


def test_memory_off_space_list_never_serves_leftover_summaries(monkeypatch):
    """Switched off, the memory's old rows stay in the database: the space
    question gets the document list only, never a summary built before."""
    monkeypatch.setattr('app.services.chat.load_bot', _bot_without_filters)
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    calls = _retrieval(monkeypatch, _FakeResponse(200, MEMORY))
    prompts = _capture_prompts(monkeypatch)
    body = client.post('/internal/chat', json={**BODY, 'message': 'Gibt es Dokumente zu Vertraege?'},
                       headers=AUTH_HEADERS).json()
    assert [name for name, _ in calls] == ['memory'] and body['trace']['intent'] == 'overview'
    assert 'Arbeitsvertrag' in prompts[0]
    assert 'Summary:' not in prompts[0] and 'Main topics:' not in prompts[0]
    assert all(source.get('memory_kind') != 'document' for source in body['sources'])


def test_memory_on_space_question_gets_the_memory_overview(memory_on, monkeypatch):
    calls = _retrieval(monkeypatch, _FakeResponse(200, MEMORY))
    prompts = _capture_prompts(monkeypatch)
    body = client.post('/internal/chat', json={**BODY, 'message': 'Gibt es Dokumente zu Vertraege?'},
                       headers=AUTH_HEADERS).json()
    assert body['trace']['intent'] == 'overview' and [name for name, _ in calls] == ['memory']
    assert 'Summary: Muster und Regeln für Arbeitsverträge.' in prompts[0]


def test_a_space_question_the_llm_router_calls_conversational_still_gets_the_list(monkeypatch):
    from app.services import router as router_service

    monkeypatch.setattr('app.services.chat.load_bot', _bot_without_filters)
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    monkeypatch.setattr('app.services.bot_graph.router_service.route', lambda message, bot, *a, **k: router_service.RouterDecision(
        intent='conversational', confidence=0.9, needs_retrieval=False, needs_tool=False,
    ))
    calls = _retrieval(monkeypatch, _FakeResponse(200, SPACE_LIST))
    body = client.post('/internal/chat', json={**BODY, 'message': 'Gibt es Dokumente zu Vertraege?'},
                       headers=AUTH_HEADERS).json()
    assert body['trace']['intent'] == 'overview' and [name for name, _ in calls] == ['memory']


def test_a_space_name_inside_another_word_is_not_a_space_question(monkeypatch):
    monkeypatch.setattr('app.services.chat.load_bot', _bot_without_filters)
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    calls = _retrieval(monkeypatch, _FakeResponse(200, SPACE_LIST))
    client.post('/internal/chat', json={**BODY, 'message': 'Gibt es Dokumente zu Arbeitsvertraegen?'},
                headers=AUTH_HEADERS)
    assert [name for name, _ in calls] == ['search']
