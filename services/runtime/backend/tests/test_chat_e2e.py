"""End-to-end tests for the real POST /internal/chat pipeline
(app/services/chat.py) -- full HTTP round trips through the FastAPI app
against the two real bots under bots/ (general-assistant: no retrieval;
legal-support: retrieval enabled, team-restricted, require_sources,
collection-bound to 'vertraege'), with FakeLLM as the (default,
dependency-free) LLM provider and Weave-Retrieval's own HTTP calls mocked at
`httpx.post`/`httpx.get` -- the exact seam app/services/retrieval_client.py
itself talks to, no client/session object in between to substitute instead
(mirrors this module's own unit tests, tests/test_retrieval_client.py's
`_FakeResponse` pattern).

Every legal-support knowledge/complex-fallback turn below now also needs
`httpx.get` mocked for `GET /api/v1/collections`, since
`resolve_collection_scope` (app/services/chat.py) resolves the caller's
readable collections BEFORE ever calling `retrieval_client.search()` --
`_readable_collections_response` provides a 'legal' team readable set that
always includes 'vertraege', legal-support's own configured collection
(bots/legal-support.yaml), so these tests keep exercising the knowledge path
itself rather than the new Collections guard (see test_chat_service.py and
the dedicated 'no_collections' tests below for that guard on its own).

Router mode is the default ('rules', settings.router_mode) throughout --
'llm' mode is router.py's own concern (tests/test_router.py already covers
both modes at the unit level); this file only needs ONE router mode to
exercise the pipeline stages around it.
"""

import pytest

from app.services.chat import NO_COLLECTION_SENTINEL
from tests.conftest import AUTH_HEADERS, client


class _FakeResponse:
    """Just enough of an httpx.Response to exercise retrieval_client's own
    parsing -- mirrors tests/test_retrieval_client.py's identical helper."""

    def __init__(self, status_code: int, json_data=None, text: str = '') -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.text = text

    def json(self):
        if self._json_data is None:
            raise ValueError('no json body on this fake response')
        return self._json_data


def _retrieval_core(retrieval: dict) -> dict:
    """`RetrievalTrace` minus the per-search detail (`top_k`/`final_k`/
    `rerank`/`search`/`hits`), asserted separately where it matters."""
    return {k: v for k, v in retrieval.items() if k not in {'top_k', 'final_k', 'rerank', 'search', 'hits'}}


def _collection(**overrides) -> dict:
    collection = {'slug': 'vertraege', 'name': 'Vertraege', 'description': None, 'public': False}
    collection.update(overrides)
    return collection


def _readable_collections_response(*collections: dict):
    """A `GET /api/v1/collections` 200 response -- defaults to exactly the
    one collection legal-support.yaml itself is bound to, so a test that
    doesn't care about Collections scoping specifically can mock this once
    and still reach the ordinary knowledge/guard/complex-fallback paths."""
    return _FakeResponse(200, list(collections) or [_collection()])


def _chunk(**overrides) -> dict:
    chunk = {
        'chunk_id': 1,
        'document_id': 'doc-1',
        'text': 'Die Kündigungsfrist beträgt drei Monate zum Quartalsende.',
        'heading_path': ['Arbeitsvertrag', 'Kündigung'],
        'page_start': 4,
        'page_end': 4,
        'document_version': 1,
        'source': 'confluence',
        'original_filename': 'arbeitsvertrag.pdf',
        'team': 'PLATZHALTER-team-id-legal',
        'department': 'legal',
        'scores': {'vector': 0.7, 'fulltext': 0.4, 'rrf': 0.6, 'rerank': 0.95},
        'embedding_model': 'fake-embed',
    }
    chunk.update(overrides)
    return chunk


def _search_response(*results: dict) -> dict:
    return {
        'query': 'query text',
        'results': list(results),
        'trace': {'vector_candidates': 0, 'fulltext_candidates': 0, 'fused': 0, 'reranked': 0},
    }


_KNOWLEDGE_QUESTION = 'Welche Kündigungsfrist gilt laut unserem Arbeitsvertrag?'
_LEGAL_BODY = {'bot_id': 'legal-support', 'message': _KNOWLEDGE_QUESTION, 'user': {'id': 'u-1', 'team': 'PLATZHALTER-team-id-legal'}}


# --- conversational flow -----------------------------------------------------


def test_conversational_flow_answers_via_the_llm_with_no_retrieval_and_no_sources(monkeypatch):
    def _unexpected_post(*args, **kwargs):
        raise AssertionError('a conversational turn must never call out to Weave-Retrieval')

    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _unexpected_post)

    resp = client.post(
        '/internal/chat',
        json={'bot_id': 'general-assistant', 'message': 'Hallo!'},
        headers=AUTH_HEADERS,
    )
    assert resp.status_code == 200
    body = resp.json()

    assert body['answer'] == '[fake-llm] Hallo!'
    assert body['sources'] == []
    trace = body['trace']
    assert trace['intent'] == 'conversational'
    assert trace['needs_retrieval'] is False
    assert trace['retrieval'] is None
    assert trace['guard'] is None
    assert trace['outcome'] == 'answered'
    assert trace['model'] == 'fake-chat'
    assert trace['router_mode'] == 'rules'
    assert set(trace['timings_ms']) >= {'prepare_context_ms', 'router_ms', 'llm_ms', 'total_ms'}
    assert 'ttft_ms' not in trace['timings_ms']  # streaming only


def test_available_knowledge_question_is_answered_from_the_overview_without_retrieval(monkeypatch):
    collection_calls = []

    def _fake_get(url, headers=None, params=None, timeout=None):
        collection_calls.append(params)
        return _readable_collections_response(_collection(description='Arbeits- und Lieferverträge'))

    def _unexpected_post(*args, **kwargs):
        raise AssertionError('an available-knowledge question must never search Weave-Retrieval')

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _unexpected_post)
    seen = _spy_fake_llm(monkeypatch)

    body = {**_LEGAL_BODY, 'message': 'Welches Wissen steht mir zur Verfügung?'}
    resp = client.post('/internal/chat', json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert resp.json()['trace']['intent'] == 'conversational'
    assert resp.json()['trace']['guard'] is None
    assert len(collection_calls) == 1
    # The overview rides along in the system prompt, by name and description.
    system_prompt = seen[0][0]['content']
    assert seen[0][0]['role'] == 'system'
    assert 'Knowledge available to this user' in system_prompt
    assert '- Vertraege: Arbeits- und Lieferverträge' in system_prompt


def test_knowledge_turn_fetches_the_readable_collections_only_once(monkeypatch):
    collection_calls = []

    def _fake_get(url, headers=None, params=None, timeout=None):
        collection_calls.append(params)
        return _readable_collections_response()

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr(
        'app.services.retrieval_client.httpx.post',
        lambda url, headers=None, json=None, timeout=None: _FakeResponse(200, _search_response(_chunk())),
    )
    seen = _spy_fake_llm(monkeypatch)

    resp = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert len(collection_calls) == 1
    assert 'Knowledge available to this user' in seen[0][0]['content']


def test_conversational_turn_survives_a_retrieval_outage_without_the_overview(monkeypatch):
    import httpx

    def _down(*args, **kwargs):
        raise httpx.ConnectError('down')

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _down)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _down)
    seen = _spy_fake_llm(monkeypatch)

    resp = client.post('/internal/chat', json={**_LEGAL_BODY, 'message': 'Hallo!'}, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert 'Knowledge available to this user' not in seen[0][0]['content']


# --- knowledge flow with sources ---------------------------------------------


def test_knowledge_flow_passes_context_to_the_llm_and_returns_sources(monkeypatch):
    sent_requests = []
    sent_collection_requests = []

    def _fake_get(url, headers=None, params=None, timeout=None):
        sent_collection_requests.append({'url': url, 'headers': headers, 'params': params, 'timeout': timeout})
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        sent_requests.append({'url': url, 'headers': headers, 'json': json, 'timeout': timeout})
        payload = _search_response(
            _chunk(chunk_id=1, document_id='doc-1', text='erster Auszug'),
            _chunk(chunk_id=2, document_id='doc-2', text='zweiter Auszug', source='sharepoint', scores={
                'vector': 0.5, 'fulltext': 0.3, 'rrf': 0.4, 'rerank': None,
            }),
        )
        return _FakeResponse(200, payload)

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)

    resp = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()

    # FakeLLM's own '[context:N]' marker (app/services/llm.py) only appears
    # when a system-role message actually carried N '[source ...]' lines --
    # this is the proof that retrieval's chunks really reached the LLM call,
    # without needing a real LLM in the loop to inspect the raw messages.
    assert '[context:2]' in body['answer']

    sources = body['sources']
    assert len(sources) == 2
    assert sources[0]['document_id'] == 'doc-1'
    assert sources[0]['chunk_id'] == 1
    assert sources[0]['score'] == 0.95  # rerank present -> preferred over rrf
    assert sources[1]['document_id'] == 'doc-2'
    assert sources[1]['score'] == 0.4  # rerank is None here -> falls back to rrf

    trace = body['trace']
    assert trace['intent'] == 'knowledge'
    assert trace['needs_retrieval'] is True
    # legal-support.yaml leaves `retrieval.include_uncollected` at its
    # default (True), so NO_COLLECTION_SENTINEL ('__none__') is appended
    # alongside the real 'vertraege' slug -- both here (the trace) and in
    # the outgoing `allowed_collections` asserted further down. See
    # test_chat_service.py's own `resolve_collection_scope`/
    # `include_uncollected` tests for that function's logic in isolation.
    assert _retrieval_core(trace['retrieval']) == {
        'candidates': 2, 'used': 2, 'collections': ['vertraege', '__none__'], 'requested_collections': None, 'rewritten_query': None, 'focus_documents': None,
    }
    assert trace['guard'] is None
    assert 'retrieval_ms' in trace['timings_ms']

    # resolve_collection_scope's own GET call: the CALLING USER's team, so
    # Weave-Retrieval can answer "what may 'legal' actually read".
    assert len(sent_collection_requests) == 1
    assert sent_collection_requests[0]['params'] == {'team': 'PLATZHALTER-team-id-legal'}

    # The outgoing Weave-Retrieval search request itself: legal-support's
    # own filters, allowed_teams scoped to the CALLING USER's team (see
    # app/services/chat.py's _allowed_teams docstring for why that's
    # preferred over the bot's own permissions.teams here), and
    # allowed_collections as resolved above -- legal-support.yaml's own
    # 'vertraege' intersected with what 'legal' may read (here: everything
    # _readable_collections_response returns), plus the Altbestand sentinel.
    assert len(sent_requests) == 1
    sent_json = sent_requests[0]['json']
    assert sent_json['query'] == _KNOWLEDGE_QUESTION
    assert sent_json['filters'] == {'department': 'legal'}
    assert sent_json['allowed_teams'] == ['PLATZHALTER-team-id-legal']
    assert sent_json['allowed_collections'] == ['vertraege', '__none__']
    assert sent_json['top_k'] == 20
    assert sent_json['final_k'] == 5


def test_knowledge_flow_traces_search_settings_retrieval_stats_and_hits(monkeypatch):
    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        payload = _search_response(
            _chunk(chunk_id=1, document_id='doc-1', rank=1, chunk_index=3, title='Arbeitsvertrag', language='de',
                   document_type='contract', quality_grade='A', collection='vertraege', page_end=5,
                   source_job_id='job-1', lineage_id='lineage-1', citation_id='job-1:abc', tags=['hr'],
                   classification='confidential'),
            _chunk(chunk_id=2, document_id='doc-2', scores={'vector': 0.5, 'fulltext': None, 'rrf': 0.031, 'rerank': None}),
        )
        payload['trace'] = {
            'vector_candidates': 20, 'fulltext_candidates': 7, 'fused': 24, 'reranked': 20, 'rerank_error': False,
            'timings_ms': {'embed_ms': 3.5, 'total_ms': 41.0}, 'top_k': 20, 'final_k': 5, 'returned': 2,
            'rrf_k': 60, 'semantic_weight': 1.0, 'lexical_weight': 1.0, 'rerank_requested': True,
            'rerank_provider': 'cohere', 'rerank_model': 'rerank-v3.5', 'embedding_model': 'bge-m3',
            'index_version': 'a1b2c3d4e5f60718',
        }
        return _FakeResponse(200, payload)

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)

    body = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()
    retrieval = body['trace']['retrieval']

    assert [(source['lineage_id'], source['citation_id']) for source in body['sources']] == [
        ('lineage-1', 'job-1:abc'), (None, None),
    ]
    assert (retrieval['top_k'], retrieval['final_k'], retrieval['rerank']) == (20, 5, True)
    assert retrieval['search'] == {
        'vector_candidates': 20, 'fulltext_candidates': 7, 'fused': 24, 'reranked': 20, 'returned': 2,
        'rerank_error': False, 'embedding_error': False, 'rerank_provider': 'cohere', 'rerank_model': 'rerank-v3.5',
        'embedding_model': 'bge-m3', 'rrf_k': 60, 'semantic_weight': 1.0, 'lexical_weight': 1.0,
        'timings_ms': {'embed_ms': 3.5, 'total_ms': 41.0}, 'index_version': 'a1b2c3d4e5f60718',
    }
    assert retrieval['hits'] == [
        {
            'rank': 1, 'document_id': 'doc-1', 'chunk_id': 1, 'source_job_id': 'job-1',
            'lineage_id': 'lineage-1', 'citation_id': 'job-1:abc', 'original_filename': 'arbeitsvertrag.pdf',
            'title': 'Arbeitsvertrag', 'collection': 'vertraege', 'heading_path': ['Arbeitsvertrag', 'Kündigung'],
            'page_start': 4, 'page_end': 5, 'document_version': 1, 'chunk_index': 3, 'language': 'de',
            'document_type': 'contract', 'quality_grade': 'A', 'tags': ['hr'], 'classification': 'confidential',
            'scores': {'vector': 0.7, 'fulltext': 0.4, 'rrf': 0.6, 'rerank': 0.95}, 'used': True, 'cited': False,
        },
        {
            # No `rank` from an older Retrieval -> the list position.
            'rank': 2, 'document_id': 'doc-2', 'chunk_id': 2, 'source_job_id': None,
            'lineage_id': None, 'citation_id': None, 'original_filename': 'arbeitsvertrag.pdf',
            'title': None, 'collection': None, 'heading_path': ['Arbeitsvertrag', 'Kündigung'],
            'page_start': 4, 'page_end': 4, 'document_version': 1, 'chunk_index': None, 'language': None,
            'document_type': None, 'quality_grade': None, 'tags': [], 'classification': None,
            'scores': {'vector': 0.5, 'fulltext': None, 'rrf': 0.031, 'rerank': None}, 'used': True, 'cited': False,
        },
    ]
    assert 'text' not in retrieval['hits'][0]  # never the chunk text


def test_knowledge_flow_trace_keeps_embedding_error(monkeypatch):
    """A search that answered from the fulltext leg alone because the query
    embedding failed: Weave-Retrieval's `embedding_error` reaches the turn's
    trace, so a stopped embeddings service shows up in messages.trace."""
    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        payload = _search_response(_chunk())
        payload['trace'] = {
            'vector_candidates': 0, 'fulltext_candidates': 3, 'fused': 3, 'reranked': 3,
            'embedding_error': True, 'vector_backend': None,
        }
        return _FakeResponse(200, payload)

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)

    retrieval = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()['trace']['retrieval']

    assert retrieval['search']['embedding_error'] is True
    assert retrieval['search']['vector_candidates'] == 0


def test_knowledge_flow_sources_carry_source_job_id_heading_path_and_chunk_index(monkeypatch):
    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        return _FakeResponse(200, _search_response(_chunk(source_job_id='job-9', chunk_index=2)))

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)

    body = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()

    source = body['sources'][0]
    assert source['source_job_id'] == 'job-9'
    assert source['heading_path'] == ['Arbeitsvertrag', 'Kündigung']
    assert source['chunk_index'] == 2
    assert body['trace']['retrieval']['hits'][0]['source_job_id'] == 'job-9'


def test_knowledge_flow_search_trace_defaults_when_retrieval_sends_only_the_old_fields(monkeypatch):
    _single_hit(monkeypatch, rerank=0.9)

    retrieval = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()['trace']['retrieval']

    assert retrieval['search']['returned'] == 1  # falls back to the number of hits
    assert retrieval['search']['rerank_provider'] is None
    assert retrieval['search']['embedding_error'] is False
    assert retrieval['search']['timings_ms'] == {}


# --- only the sources the answer cites -----------------------------------------


def _two_chunks_and_reply(monkeypatch, reply: str):
    from app.services.llm import FakeLLM, LLMResult

    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        return _FakeResponse(200, _search_response(
            _chunk(chunk_id=1, document_id='doc-1', text='erster Auszug'),
            _chunk(chunk_id=2, document_id='doc-2', text='zweiter Auszug'),
        ))

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)
    monkeypatch.setattr(FakeLLM, 'chat', lambda self, messages, model=None, temperature=None: LLMResult(
        content=reply, model='fake-chat',
    ))


@pytest.mark.parametrize('stream', [False, True])
def test_knowledge_turn_reports_only_the_cited_sources_with_their_number(monkeypatch, stream):
    import json

    _two_chunks_and_reply(monkeypatch, 'Drei Monate zum Quartalsende [2].')
    if stream:
        resp = client.post('/internal/chat/stream', json=_LEGAL_BODY, headers=AUTH_HEADERS)
        events = [json.loads(line[len('data: '):]) for line in resp.text.split('\n') if line.startswith('data: ')]
        sources = next(event['sources'] for event in events if event['type'] == 'sources')
    else:
        resp = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS)
        sources = resp.json()['sources']

    assert resp.status_code == 200
    assert [(source['document_id'], source['ref']) for source in sources] == [('doc-2', 2)]
    assert sources[0]['uncited'] is False


@pytest.mark.parametrize('stream', [False, True])
def test_benchmark_knowledge_turn_is_answered_like_any_other(monkeypatch, stream):
    import json

    _two_chunks_and_reply(monkeypatch, 'Drei Monate zum Quartalsende [2].')
    body = {**_LEGAL_BODY, 'benchmark': True}
    if stream:
        resp = client.post('/internal/chat/stream', json=body, headers=AUTH_HEADERS)
        events = [json.loads(line[len('data: '):]) for line in resp.text.split('\n') if line.startswith('data: ')]
        assert events[-1]['type'] == 'done'
        sources = next(event['sources'] for event in events if event['type'] == 'sources')
    else:
        resp = client.post('/internal/chat', json=body, headers=AUTH_HEADERS)
        assert resp.json()['trace']['outcome'] == 'answered'
        sources = resp.json()['sources']

    assert resp.status_code == 200
    assert [source['document_id'] for source in sources] == ['doc-2']


def test_knowledge_turn_keeps_every_source_when_the_answer_cites_none(monkeypatch):
    _two_chunks_and_reply(monkeypatch, 'Drei Monate zum Quartalsende.')

    sources = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()['sources']

    assert [(source['document_id'], source['ref']) for source in sources] == [('doc-1', None), ('doc-2', None)]
    # Kept, but not presented as backing the answer.
    assert all(source['uncited'] is True for source in sources)


@pytest.mark.parametrize(('answer', 'expected'), [
    ('A [1] und B [3].', [1, 3]),
    ('Siehe [source 2] sowie [1, 3].', [1, 2, 3]),
    ('Laut [Quelle 2] und [Quelle 1, Quelle 3].', [1, 2, 3]),
    ('Vollbreit【3】.', [3]),
    ('Vollbreite Ziffer【１】.', [None, None, None]),
    ('Nur [9] ausserhalb.', [None, None, None]),
    ('Gar keine Angabe.', [None, None, None]),
])
def test_cited_sources_parses_the_numbered_markers(answer, expected):
    from app.schemas.chat import Source
    from app.services.chat import cited_sources

    sources = [Source(source='', document_id=f'doc-{n}', chunk_id=n) for n in (1, 2, 3)]

    cited = cited_sources(answer, sources)
    assert [source.ref for source in cited] == expected
    assert all(source.uncited is (expected[0] is None) for source in cited)


# --- guard flow: retrieval finds nothing -------------------------------------


def test_guard_flow_returns_no_context_reply_when_retrieval_finds_nothing(monkeypatch):
    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _empty_post(url, headers=None, json=None, timeout=None):
        return _FakeResponse(200, _search_response())

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _empty_post)

    resp = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()

    assert body['answer'] == 'Ich habe dazu keine belegten Informationen in den Rechtsdokumenten gefunden.'
    assert body['sources'] == []

    trace = body['trace']
    assert trace['intent'] == 'knowledge'
    # A collection scope WAS resolved (the search call itself ran, with
    # 'vertraege' plus the Altbestand sentinel as its allowed_collections,
    # since legal-support.yaml leaves include_uncollected at its True
    # default) -- this is the 'no_context' guard (search ran but found
    # nothing), not 'no_collections' (search never ran at all, see the
    # dedicated test for that below).
    assert _retrieval_core(trace['retrieval']) == {
        'candidates': 0, 'used': 0, 'collections': ['vertraege', '__none__'], 'requested_collections': None, 'rewritten_query': None, 'focus_documents': None,
    }
    assert trace['guard'] == {'triggered': True, 'reason': 'no_context', 'topic': None}
    assert trace['outcome'] == 'no_context'
    assert trace['model'] is None  # the guard short-circuits before any LLM call


# --- uncertainty instruction after the context block -------------------------


def _spy_fake_llm(monkeypatch):
    """Records the prompts of the answering calls; the suggestions call
    that follows a sourced answer (`_suggestions`) is left out."""
    from app.services.chat import _SUGGESTIONS_SYSTEM_PROMPT
    from app.services.llm import FakeLLM

    seen: list[list[dict[str, str]]] = []
    original = FakeLLM.chat

    def _chat(self, messages, model=None, temperature=None):
        if messages[0]['content'] != _SUGGESTIONS_SYSTEM_PROMPT:
            seen.append(messages)
        return original(self, messages, model=model, temperature=temperature)

    monkeypatch.setattr(FakeLLM, 'chat', _chat)
    return seen


def _guard_bot(monkeypatch, **guard):
    from app.services import chat as chat_module
    from app.services.botconfig import load_bot

    bot = load_bot('legal-support')
    monkeypatch.setattr(
        chat_module, 'load_bot', lambda bot_id: bot.model_copy(update={'guard': bot.guard.model_copy(update=guard)})
    )


def _single_hit(monkeypatch, rerank):
    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        return _FakeResponse(200, _search_response(
            _chunk(scores={'vector': 0.5, 'fulltext': 0.3, 'rrf': 0.5, 'rerank': rerank}),
        ))

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)


def test_require_sources_bot_gets_the_uncertainty_instruction_after_the_context(monkeypatch):
    from app.services.chat import _UNCERTAINTY_INSTRUCTION, _WEAK_CONTEXT_INSTRUCTION

    seen = _spy_fake_llm(monkeypatch)
    _single_hit(monkeypatch, rerank=0.95)

    body = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()
    assert '[context:1]' in body['answer']  # the source count is unaffected by the extra message

    messages = seen[-1]
    assert [turn['role'] for turn in messages] == ['system', 'system', 'system', 'user']
    assert messages[1]['content'].startswith('Keep relevant image markdown')
    assert messages[2]['content'] == _UNCERTAINTY_INSTRUCTION
    assert _WEAK_CONTEXT_INSTRUCTION not in messages[2]['content']
    assert messages[3] == {'role': 'user', 'content': _KNOWLEDGE_QUESTION}


@pytest.mark.parametrize(('rerank', 'weak_expected'), [(0.3, True), (0.5, False), (None, False)])
def test_weak_context_hint_follows_the_best_rerank_score(monkeypatch, rerank, weak_expected):
    from app.services.chat import _UNCERTAINTY_INSTRUCTION, _WEAK_CONTEXT_INSTRUCTION

    seen = _spy_fake_llm(monkeypatch)
    _guard_bot(monkeypatch, weak_context_below=0.5)
    _single_hit(monkeypatch, rerank=rerank)

    client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS)
    instruction = seen[-1][2]['content']
    assert instruction.startswith(_UNCERTAINTY_INSTRUCTION)
    assert (_WEAK_CONTEXT_INSTRUCTION in instruction) is weak_expected


@pytest.mark.parametrize('guard', [{'uncertainty_hint': False}, {'require_sources': False}])
def test_uncertainty_instruction_is_omitted_when_switched_off(monkeypatch, guard):
    seen = _spy_fake_llm(monkeypatch)
    _guard_bot(monkeypatch, **guard)
    _single_hit(monkeypatch, rerank=0.95)

    client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS)
    assert [turn['role'] for turn in seen[-1]] == ['system', 'system', 'user']


# --- clarify guard: weak hits become a clarifying question -------------------


def _clarify_bot(monkeypatch, **guard):
    from app.services import chat as chat_module
    from app.services.botconfig import load_bot

    bot = load_bot('legal-support')
    patched = bot.model_copy(update={'guard': bot.guard.model_copy(update={'clarify_below': 0.4, **guard})})
    monkeypatch.setattr(chat_module, 'load_bot', lambda bot_id: patched)
    return patched


def test_clarify_guard_asks_instead_of_answering_when_every_hit_is_weak(monkeypatch):
    _clarify_bot(monkeypatch)

    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        return _FakeResponse(200, _search_response(
            _chunk(chunk_id=1, document_id='doc-1', heading_path=['Arbeitsvertrag', 'Kündigung'],
                   scores={'vector': 0.5, 'fulltext': 0.3, 'rrf': 0.5, 'rerank': 0.21}),
            _chunk(chunk_id=2, document_id='doc-2', heading_path=[], original_filename='betriebsvereinbarung.pdf',
                   scores={'vector': 0.5, 'fulltext': 0.3, 'rrf': 0.5, 'rerank': 0.35}),
            _chunk(chunk_id=3, document_id='doc-1', heading_path=['Arbeitsvertrag', 'Probezeit'],
                   scores={'vector': 0.5, 'fulltext': 0.3, 'rrf': 0.5, 'rerank': 0.30}),
        ))

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)

    resp = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()

    assert body['answer'] == 'Ich bin mir nicht sicher, worauf sich deine Frage bezieht. Meinst du eines dieser Dokumente?'
    assert body['sources'] == []
    trace = body['trace']
    assert trace['guard'] == {'triggered': True, 'reason': 'clarify', 'topic': None}
    assert trace['outcome'] == 'clarify'
    assert trace['retrieval']['candidates'] == 3
    assert trace['retrieval']['used'] == 0
    assert [hit['used'] for hit in trace['retrieval']['hits']] == [False, False, False]
    assert [hit['cited'] for hit in trace['retrieval']['hits']] == [False, False, False]
    assert trace['model'] is None
    # Best score first, one entry per document, label from heading / file name.
    assert trace['clarification'] == {
        'question': body['answer'],
        'options': [
            {
                'label': 'betriebsvereinbarung',
                'message': f'{_KNOWLEDGE_QUESTION} (Dokument: betriebsvereinbarung)',
                'document_id': 'doc-2',
                'collection': None,
            },
            {
                'label': 'Arbeitsvertrag',
                'message': f'{_KNOWLEDGE_QUESTION} (Dokument: Arbeitsvertrag)',
                'document_id': 'doc-1',
                'collection': None,
            },
        ],
    }


def test_clarify_guard_stays_silent_when_one_hit_is_strong_enough(monkeypatch):
    _clarify_bot(monkeypatch)

    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        return _FakeResponse(200, _search_response(
            _chunk(chunk_id=1, document_id='doc-1', scores={'vector': 0.5, 'fulltext': 0.3, 'rrf': 0.5, 'rerank': 0.4}),
            _chunk(chunk_id=2, document_id='doc-2', scores={'vector': 0.5, 'fulltext': 0.3, 'rrf': 0.5, 'rerank': 0.1}),
        ))

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)

    body = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()
    assert '[context:2]' in body['answer']
    assert body['trace']['guard'] is None
    assert body['trace']['clarification'] is None


def test_clarify_guard_never_fires_without_rerank_scores_or_hits(monkeypatch):
    _clarify_bot(monkeypatch)

    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    responses = iter([
        _search_response(_chunk(scores={'vector': 0.5, 'fulltext': 0.3, 'rrf': 0.5, 'rerank': None})),
        _search_response(),
    ])
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr(
        'app.services.retrieval_client.httpx.post',
        lambda url, headers=None, json=None, timeout=None: _FakeResponse(200, next(responses)),
    )

    unreranked = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()
    assert '[context:1]' in unreranked['answer']
    assert unreranked['trace']['clarification'] is None

    empty = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()
    assert empty['trace']['guard'] == {'triggered': True, 'reason': 'no_context', 'topic': None}
    assert empty['trace']['outcome'] == 'no_context'
    assert empty['trace']['clarification'] is None


def test_clarify_options_are_capped_and_use_the_document_id_as_last_resort(monkeypatch):
    bot = _clarify_bot(monkeypatch, clarify_max_options=2)
    from app.services.chat import _build_clarification
    from app.services.retrieval_client import RetrievedChunk, RetrievedChunkScores

    def _hit(document_id, rerank):
        return RetrievedChunk(
            chunk_id=1, document_id=document_id, text='t', source='upload', original_filename=None,
            page_start=None, page_end=None, document_version=1, heading_path=[],
            scores=RetrievedChunkScores(rerank=rerank), collection='vertraege',
        )

    clarification = _build_clarification(bot, '  Frage?  ', [_hit('a', 0.1), _hit('b', 0.3), _hit('c', 0.2)])
    assert [option.label for option in clarification.options] == ['b', 'c']
    assert clarification.options[0].message == 'Frage? (Dokument: b)'
    assert clarification.options[0].collection == 'vertraege'


# --- history-aware query rewrite ---------------------------------------------


def test_query_rewrite_searches_the_rewritten_query_and_reports_it(monkeypatch):
    sent_requests = []

    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        sent_requests.append(json)
        return _FakeResponse(200, _search_response(_chunk()))

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)
    monkeypatch.setattr('app.services.chat.settings.retrieval_query_rewrite_default', True)
    seen = {}

    def _fake_rewrite(bot, message, history, llm_provider):
        seen['message'], seen['history'], seen['provider'] = message, history, llm_provider
        return 'Kündigungsfrist bei Teilzeit laut Arbeitsvertrag'

    monkeypatch.setattr('app.services.chat._rewrite_query', _fake_rewrite)

    body = {
        **_LEGAL_BODY,
        'message': 'Und bei Teilzeit?',
        'history': [
            {'role': 'user', 'content': _KNOWLEDGE_QUESTION},
            {'role': 'assistant', 'content': 'Drei Monate zum Quartalsende.'},
        ],
    }
    resp = client.post('/internal/chat', json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    payload = resp.json()

    assert sent_requests[0]['query'] == 'Kündigungsfrist bei Teilzeit laut Arbeitsvertrag'
    assert payload['trace']['retrieval']['rewritten_query'] == 'Kündigungsfrist bei Teilzeit laut Arbeitsvertrag'
    # The answering LLM still sees the ORIGINAL message, not the rewrite.
    assert payload['answer'].startswith('[fake-llm] Und bei Teilzeit?')
    assert seen['message'] == 'Und bei Teilzeit?'
    assert [turn['role'] for turn in seen['history']] == ['user', 'assistant']
    assert seen['provider'] is not None
    # The rewrite's own time, part of retrieval_ms.
    timings = payload['trace']['timings_ms']
    assert 0 <= timings['rewrite_ms'] <= timings['retrieval_ms']

    # Without history no rewrite runs, and no rewrite_ms is reported.
    resp = client.post('/internal/chat', json={**body, 'history': []}, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert 'rewrite_ms' not in resp.json()['trace']['timings_ms']


class _StubProvider:
    def __init__(self, reply: str | Exception) -> None:
        self.reply = reply
        self.calls: list[dict] = []

    def chat(self, messages, model=None, temperature=None):
        from app.services.llm import LLMResult, LLMUsage

        self.calls.append({'messages': messages, 'model': model, 'temperature': temperature})
        if isinstance(self.reply, Exception):
            raise self.reply
        return LLMResult(content=self.reply, model=model or 'stub', usage=LLMUsage(prompt_tokens=1, completion_tokens=1))


def _rewrite_bot(enabled: bool | None):
    from app.services.botconfig import load_bot

    bot = load_bot('legal-support')
    return bot.model_copy(update={'retrieval': bot.retrieval.model_copy(update={'query_rewrite': enabled})})


_HISTORY = [{'role': 'user', 'content': 'Welche Kündigungsfrist gilt?'}, {'role': 'assistant', 'content': 'Drei Monate.'}]


@pytest.mark.parametrize(
    ('reply', 'expected'),
    [
        ('"Kündigungsfrist bei Teilzeit"', 'Kündigungsfrist bei Teilzeit'),  # quotes + whitespace cleaned
        ('Und bei Teilzeit?', None),  # identical to the message -> raw message is searched
        ('   ', None),
        ('x' * 600, None),  # implausibly long
        (RuntimeError('provider down'), None),  # failure never breaks the turn
    ],
)
def test_rewrite_query_cleans_or_rejects_the_llm_reply(reply, expected):
    from app.services.chat import _rewrite_query

    provider = _StubProvider(reply)
    assert _rewrite_query(_rewrite_bot(True), 'Und bei Teilzeit?', _HISTORY, provider) == expected
    assert provider.calls[0]['temperature'] == 0.0
    assert provider.calls[0]['model'] == 'fake-chat'
    prompt = provider.calls[0]['messages'][1]['content']
    assert 'Nutzer: Welche Kündigungsfrist gilt?' in prompt
    assert 'Assistent: Drei Monate.' in prompt
    assert prompt.endswith('Letzte Nutzernachricht:\nUnd bei Teilzeit?')


def test_rewrite_query_uses_a_short_single_attempt_budget():
    from app.services.chat import _rewrite_query

    class _LimitedProvider(_StubProvider):
        def with_limits(self, timeout, max_attempts):
            self.limits = (timeout, max_attempts)
            self.limited = _StubProvider(self.reply)
            return self.limited

    provider = _LimitedProvider('Eigenständige Frage')
    assert _rewrite_query(_rewrite_bot(True), 'Frage?', _HISTORY, provider) == 'Eigenständige Frage'
    assert provider.limits == (5.0, 1)
    # Only the limited copy is asked; the turn's own provider keeps its budget.
    assert provider.calls == []
    assert len(provider.limited.calls) == 1


def test_rewrite_query_gives_up_at_its_wall_clock_deadline(monkeypatch):
    import time as time_module

    from app.services.chat import _rewrite_query

    monkeypatch.setattr('app.services.chat._QUERY_REWRITE_TIMEOUT_SECONDS', 0.1)

    class _SlowProvider(_StubProvider):
        def chat(self, messages, model=None, temperature=None):
            time_module.sleep(0.5)
            return super().chat(messages, model=model, temperature=temperature)

    started = time_module.monotonic()
    assert _rewrite_query(_rewrite_bot(True), 'Frage?', _HISTORY, _SlowProvider('Eigenständige Frage')) is None
    assert time_module.monotonic() - started < 0.4


def test_rewrite_query_is_skipped_without_history_provider_or_opt_in(monkeypatch):
    from app.services.chat import _rewrite_query

    provider = _StubProvider('Eigenständige Frage')
    assert _rewrite_query(_rewrite_bot(True), 'Frage?', [], provider) is None
    assert _rewrite_query(_rewrite_bot(True), 'Frage?', _HISTORY, None) is None
    assert _rewrite_query(_rewrite_bot(False), 'Frage?', _HISTORY, provider) is None
    # None on the bot defers to the runtime default (on unless configured otherwise).
    monkeypatch.setattr('app.services.chat.settings.retrieval_query_rewrite_default', False)
    assert _rewrite_query(_rewrite_bot(None), 'Frage?', _HISTORY, provider) is None
    monkeypatch.setattr('app.services.chat.settings.retrieval_query_rewrite_default', True)
    assert _rewrite_query(_rewrite_bot(None), 'Frage?', _HISTORY, provider) == 'Eigenständige Frage'
    assert len(provider.calls) == 1


def test_rewrite_prompt_only_carries_the_most_recent_turns(monkeypatch):
    from app.services.chat import _query_rewrite_messages

    monkeypatch.setattr('app.services.chat.settings.retrieval_query_rewrite_history_turns', 2)
    history = [{'role': 'user', 'content': f'Frage {index}'} for index in range(5)]
    prompt = _query_rewrite_messages('Nachfrage', history)[1]['content']
    assert 'Frage 3' in prompt and 'Frage 4' in prompt
    assert 'Frage 2' not in prompt


# --- guard flow: min_score drops weak rerank hits ---------------------------


def test_min_score_drops_weak_rerank_hits_but_keeps_unreranked_ones(monkeypatch):
    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        return _FakeResponse(200, _search_response(
            _chunk(chunk_id=1, document_id='doc-1', scores={'vector': 0.7, 'fulltext': 0.4, 'rrf': 0.6, 'rerank': 0.95}),
            _chunk(chunk_id=2, document_id='doc-2', scores={'vector': 0.6, 'fulltext': 0.4, 'rrf': 0.5, 'rerank': 0.12}),
            # No rerank score (reranker off/failed): must pass regardless.
            _chunk(chunk_id=3, document_id='doc-3', scores={'vector': 0.5, 'fulltext': 0.3, 'rrf': 0.4, 'rerank': None}),
        ))

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)
    # legal-support.yaml leaves guard.min_score unset -> runtime default applies.
    monkeypatch.setattr('app.services.chat.settings.guard_default_min_score', 0.5)

    resp = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()

    assert '[context:2]' in body['answer']
    assert [source['document_id'] for source in body['sources']] == ['doc-1', 'doc-3']
    assert body['trace']['retrieval']['candidates'] == 3
    assert body['trace']['retrieval']['used'] == 2
    assert body['trace']['guard'] is None  # guard did not fire
    # Every returned hit is listed; the min_score drop is marked unused.
    hits = body['trace']['retrieval']['hits']
    assert [(hit['rank'], hit['chunk_id'], hit['used']) for hit in hits] == [(1, 1, True), (2, 2, False), (3, 3, True)]


def test_min_score_dropping_every_hit_fires_the_no_context_guard(monkeypatch):
    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        return _FakeResponse(200, _search_response(
            _chunk(chunk_id=1, document_id='doc-1', scores={'vector': 0.7, 'fulltext': 0.4, 'rrf': 0.6, 'rerank': 0.2}),
        ))

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)
    monkeypatch.setattr('app.services.chat.settings.guard_default_min_score', 0.5)

    resp = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()

    assert body['answer'] == 'Ich habe dazu keine belegten Informationen in den Rechtsdokumenten gefunden.'
    assert body['sources'] == []
    assert body['trace']['retrieval']['candidates'] == 1
    assert body['trace']['retrieval']['used'] == 0
    assert body['trace']['guard'] == {'triggered': True, 'reason': 'no_context', 'topic': None}
    assert body['trace']['outcome'] == 'no_context'
    assert [hit['cited'] for hit in body['trace']['retrieval']['hits']] == [False]
    assert body['trace']['model'] is None


# --- guard flow: no readable/allowed collection at all -----------------------


def test_guard_flow_returns_no_collections_reply_when_the_user_cannot_read_the_bots_collection(monkeypatch):
    # legal-support.yaml is bound to 'vertraege' -- a caller whose team may
    # only read a DIFFERENT collection must never reach Weave-Retrieval's
    # own search at all (Collections contract point 5/backend/app/services/
    # chat.py's own docstring, step 5a). This must hold DESPITE
    # `retrieval.include_uncollected` defaulting to True: legal-support.yaml
    # names its own Collections restriction (['vertraege']), so the one
    # include_uncollected exception (a pure Altbestand-only search) never
    # applies here -- an empty REAL intersection for a Collections-bound bot
    # always guards, sentinel notwithstanding (see
    # resolve_collection_scope's own docstring).
    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response(_collection(slug='handbuch', name='Mitarbeiterhandbuch', public=True))

    def _unexpected_post(*args, **kwargs):
        raise AssertionError('resolve_collection_scope found nothing shared -- search() must never be called')

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _unexpected_post)

    resp = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()

    assert body['answer'] == 'Ich habe dazu keine belegten Informationen in den Rechtsdokumenten gefunden.'
    assert body['sources'] == []

    trace = body['trace']
    assert trace['intent'] == 'knowledge'
    assert trace['retrieval'] == {'candidates': 0, 'used': 0, 'collections': [], 'requested_collections': None, 'rewritten_query': None, 'focus_documents': None, 'top_k': None, 'final_k': None, 'rerank': None, 'search': None, 'hits': []}
    assert trace['guard'] == {'triggered': True, 'reason': 'no_collections', 'topic': None}
    assert trace['outcome'] == 'no_context'
    assert trace['model'] is None


# --- per-request Collections filter ("Collection-Filter pro Anfrage") --------
#
# `ChatRequest.collections` -- a caller-supplied filter, applied strictly
# AFTER legal-support's own rights scope (bot.retrieval.collections=
# ['vertraege'] intersected with whatever 'legal' may read, plus the
# Altbestand sentinel per include_uncollected's True default) has already
# been resolved. See test_chat_service.py for that filter's pure-function
# behaviour (`resolve_collection_scope`/`_apply_collections_filter`) in
# isolation; these exercise it through the full HTTP pipeline instead,
# alongside the new `requested_collections` trace field and the dedicated
# `'filter_excluded_all'` guard reason.


def test_collections_filter_restricts_the_effective_search_scope(monkeypatch):
    # Unfiltered, legal-support's own scope would be ['vertraege',
    # '__none__'] (see test_knowledge_flow_... above). Filtering the
    # request down to exactly 'vertraege' drops the Altbestand sentinel
    # too -- the caller asked for this one real Collection, not legacy
    # documents alongside it.
    sent_requests = []

    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        sent_requests.append(json)
        return _FakeResponse(200, _search_response(_chunk(chunk_id=1, document_id='doc-1')))

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)

    body_with_filter = {**_LEGAL_BODY, 'collections': ['vertraege']}
    resp = client.post('/internal/chat', json=body_with_filter, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()

    trace = body['trace']
    assert _retrieval_core(trace['retrieval']) == {
        'candidates': 1, 'used': 1, 'collections': ['vertraege'], 'requested_collections': ['vertraege'], 'rewritten_query': None, 'focus_documents': None,
    }
    assert trace['guard'] is None
    assert sent_requests[0]['allowed_collections'] == ['vertraege']


def test_collections_filter_with_a_foreign_slug_is_dropped_silently_and_the_rest_searches_normally(monkeypatch):
    # 'geheimprojekt' is not a Collection this caller/bot combination was
    # ever entitled to (never on legal-support.yaml's own list, never in
    # what 'legal' may read) -- it must be dropped without a trace, while
    # the rest of the filter (naming a slug that IS already in scope)
    # resolves exactly as if 'geheimprojekt' had never been mentioned.
    sent_requests = []

    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        sent_requests.append(json)
        return _FakeResponse(200, _search_response(_chunk(chunk_id=1, document_id='doc-1')))

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)

    # Naming the sentinel too (alongside 'vertraege') reproduces this
    # scope's own unfiltered result -- proof that 'geheimprojekt' contributed
    # nothing at all, neither adding itself nor disturbing the rest.
    body_with_filter = {**_LEGAL_BODY, 'collections': ['vertraege', NO_COLLECTION_SENTINEL, 'geheimprojekt']}
    resp = client.post('/internal/chat', json=body_with_filter, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()

    trace = body['trace']
    assert trace['retrieval']['collections'] == ['vertraege', '__none__']
    assert trace['retrieval']['requested_collections'] == ['vertraege', '__none__', 'geheimprojekt']
    assert trace['guard'] is None
    assert sent_requests[0]['allowed_collections'] == ['vertraege', '__none__']


def test_collections_filter_naming_only_foreign_slugs_triggers_its_own_guard_reason(monkeypatch):
    # legal-support's own scope IS non-empty here (readable includes
    # 'vertraege', legal-support's own configured collection) -- unlike
    # test_guard_flow_returns_no_collections_reply_..., this caller has
    # real read-authority. It is the caller's OWN filter, naming only a
    # Collection outside that authority, that empties the result -- a
    # DIFFERENT, distinguishable guard reason from 'no_collections'.
    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _unexpected_post(*args, **kwargs):
        raise AssertionError('the filter excluded every collection this scope had -- search() must never be called')

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _unexpected_post)

    body_with_filter = {**_LEGAL_BODY, 'collections': ['geheimprojekt']}
    resp = client.post('/internal/chat', json=body_with_filter, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()

    trace = body['trace']
    assert trace['guard'] == {'triggered': True, 'reason': 'filter_excluded_all', 'topic': None}
    assert trace['outcome'] == 'other'
    assert trace['retrieval'] == {
        'candidates': 0, 'used': 0, 'collections': [], 'requested_collections': ['geheimprojekt'], 'rewritten_query': None, 'focus_documents': None,
        'top_k': None, 'final_k': None, 'rerank': None, 'search': None, 'hits': [],
    }
    assert trace['model'] is None
    assert body['sources'] == []
    # A DIFFERENT fixed reply from the ordinary no_collections/no_context
    # text ("Ich habe dazu keine belegten Informationen ...") -- this
    # caller has read-authority, its OWN filter is what excluded everything,
    # a materially different, caller-fixable condition (see GuardTrace's own
    # docstring, app/schemas/chat.py).
    assert body['answer'] != 'Ich habe dazu keine belegten Informationen in den Rechtsdokumenten gefunden.'
    assert 'Auswahl' in body['answer']


def test_no_collections_filter_is_byte_for_byte_the_pre_filter_behaviour(monkeypatch):
    # Regression test: a request that omits `collections` entirely (the
    # ChatRequest default, `None`) must resolve identically to how this
    # exact body behaved before the filter existed at all -- mirrors
    # test_knowledge_flow_passes_context_to_the_llm_and_returns_sources
    # above, with the new trace field's own value asserted explicitly.
    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        return _FakeResponse(200, _search_response(_chunk(chunk_id=1, document_id='doc-1')))

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)

    resp = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()

    trace = body['trace']
    assert _retrieval_core(trace['retrieval']) == {
        'candidates': 1, 'used': 1, 'collections': ['vertraege', '__none__'], 'requested_collections': None, 'rewritten_query': None, 'focus_documents': None,
    }
    assert trace['guard'] is None


# --- permissions --------------------------------------------------------------


def test_permission_denied_for_a_team_not_on_the_bots_allowlist(monkeypatch):
    def _unexpected_post(*args, **kwargs):
        raise AssertionError('a denied request must never reach Weave-Retrieval')

    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _unexpected_post)

    body = {**_LEGAL_BODY, 'user': {'id': 'u-1', 'team': 'sales'}}
    resp = client.post('/internal/chat', json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 403
    # No team ids or grant counts in the detail Weave-API relays.
    assert resp.json()['detail'] == 'bot not available'


def test_permission_allows_a_team_on_the_bots_allowlist():
    # The management team id is on legal-support's allowlist too, not just
    # the legal one -- combined with the retrieval-flow tests above, this
    # covers both permitted teams, not just one.
    body = {**_LEGAL_BODY, 'message': 'Hallo!', 'user': {'id': 'u-1', 'team': 'PLATZHALTER-team-id-management'}}
    resp = client.post('/internal/chat', json=body, headers=AUTH_HEADERS)
    # 'Hallo!' routes to 'conversational' (matched before the retrieval-only
    # 'knowledge' default), so no retrieval mock is even needed here.
    assert resp.status_code == 200
    assert resp.json()['trace']['intent'] == 'conversational'


# --- document/action: not yet supported in V1 --------------------------------


def test_document_intent_returns_the_polite_v1_placeholder_with_no_llm_call(monkeypatch):
    def _unexpected_post(*args, **kwargs):
        raise AssertionError('a V1-unsupported intent must never call out to Weave-Retrieval')

    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _unexpected_post)

    resp = client.post(
        '/internal/chat',
        json={'bot_id': 'general-assistant', 'message': 'Fass dieses PDF zusammen.'},
        headers=AUTH_HEADERS,
    )
    assert resp.status_code == 200
    body = resp.json()

    assert 'spätere Version' in body['answer']
    assert body['sources'] == []
    trace = body['trace']
    assert trace['intent'] == 'document'
    assert trace['outcome'] == 'other'
    assert trace['retrieval'] is None
    assert trace['model'] is None  # no LLM call was made for this turn
    assert 'llm_ms' not in trace['timings_ms']


def test_action_intent_returns_the_polite_v1_placeholder():
    resp = client.post(
        '/internal/chat',
        json={'bot_id': 'general-assistant', 'message': 'Buche mir einen Flug nach München.'},
        headers=AUTH_HEADERS,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body['trace']['intent'] == 'action'
    assert body['trace']['needs_tool'] is True
    assert body['sources'] == []


# --- RetrievalUnavailable -> 503 ----------------------------------------------


def test_retrieval_unavailable_surfaces_as_503_with_a_clear_detail(monkeypatch):
    import httpx

    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _connection_refused(url, headers=None, json=None, timeout=None):
        raise httpx.ConnectError('connection refused')

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _connection_refused)

    resp = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS)
    assert resp.status_code == 503
    assert resp.json()['detail']  # a non-empty, human-readable detail message


def test_retrieval_unavailable_from_the_collections_call_also_surfaces_as_503(monkeypatch):
    # resolve_collection_scope's own GET call (app/services/chat.py) can
    # fail exactly like search()'s POST -- see this module's own docstring
    # note on why app/api/internal.py maps RetrievalUnavailable from either
    # one to the same 503, and this pipeline's own module docstring.
    import httpx

    def _connection_refused(url, headers=None, params=None, timeout=None):
        raise httpx.ConnectError('connection refused')

    def _unexpected_post(*args, **kwargs):
        raise AssertionError('a failed collections lookup must never reach search()')

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _connection_refused)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _unexpected_post)

    resp = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS)
    assert resp.status_code == 503
    assert resp.json()['detail']


# --- complex intent: best-effort knowledge fallback --------------------------


def test_complex_intent_with_retrieval_enabled_runs_the_knowledge_path(monkeypatch):
    # Regression: 'complex' used to short-circuit into the V1 placeholder
    # even when the router flagged needs_retrieval and the bot has retrieval
    # enabled -- contracts/internal-chat.md promises a best-effort knowledge
    # turn for exactly that case.
    def _fake_get(url, headers=None, params=None, timeout=None):
        return _readable_collections_response()

    def _fake_post(url, headers=None, json=None, timeout=None):
        payload = _search_response(
            _chunk(chunk_id=7, document_id='doc-7', text='Regelung aus Vertrag A'),
        )
        return _FakeResponse(200, payload)

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', _fake_get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)

    body = dict(_LEGAL_BODY, message='Vergleiche die Regelungen aus Vertrag A und Vertrag B.')
    resp = client.post('/internal/chat', json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    data = resp.json()

    assert data['trace']['intent'] == 'complex'
    assert data['trace']['needs_retrieval'] is True
    assert '[context:1]' in data['answer']
    assert len(data['sources']) == 1
    assert data['sources'][0]['document_id'] == 'doc-7'


def test_complex_intent_on_general_assistant_requires_retrieval_service():
    # general-assistant now searches approved knowledge. A missing Retrieval
    # service is therefore surfaced as an unavailable dependency, not hidden
    # behind the old no-retrieval placeholder.
    body = {
        'bot_id': 'general-assistant',
        'message': 'Vergleiche die Regelungen aus Vertrag A und Vertrag B.',
        'user': {'id': 'u-1', 'team': 'PLATZHALTER-team-id-legal'},
    }
    resp = client.post('/internal/chat', json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 503


# --- clarify guard: ambiguous hits (several documents score alike) -----------


def _ambiguous_hit(document_id, rerank, **kw):
    from app.services.retrieval_client import RetrievedChunk, RetrievedChunkScores

    return RetrievedChunk(
        chunk_id=1, document_id=document_id, text='t', source='upload', original_filename=kw.get('filename'),
        page_start=None, page_end=None, document_version=1, heading_path=[], collection=None,
        scores=RetrievedChunkScores(rerank=rerank),
    )


def test_clarify_ambiguous_hits_name_the_close_documents(monkeypatch):
    bot = _clarify_bot(monkeypatch)
    from app.services.chat import _build_clarification

    hits = [
        _ambiguous_hit('a', 0.80, filename='vertrag-a.pdf'),
        _ambiguous_hit('b', 0.77, filename='vertrag-b.pdf'),
        _ambiguous_hit('a', 0.79, filename='vertrag-a.pdf'),
        _ambiguous_hit('c', 0.50, filename='zu-weit.pdf'),
    ]
    clarification = _build_clarification(bot, 'Frage?', hits)
    assert [option.document_id for option in clarification.options] == ['a', 'b']
    assert clarification.question == 'Deine Frage passt zu mehreren Dokumenten: vertrag-a, vertrag-b. Welches meinst du?'


def test_clarify_ambiguous_stays_silent_for_one_document_or_a_clear_winner(monkeypatch):
    bot = _clarify_bot(monkeypatch)
    from app.services.chat import _build_clarification

    same_doc = [_ambiguous_hit('a', 0.80), _ambiguous_hit('a', 0.79)]
    assert _build_clarification(bot, 'Frage?', same_doc) is None
    clear_winner = [_ambiguous_hit('a', 0.80), _ambiguous_hit('b', 0.60)]
    assert _build_clarification(bot, 'Frage?', clear_winner) is None


def test_clarify_ambiguous_can_be_disabled_and_needs_clarify_below(monkeypatch):
    from app.services.chat import _build_clarification

    hits = [_ambiguous_hit('a', 0.80), _ambiguous_hit('b', 0.79)]
    for margin in (None, 0):
        bot = _clarify_bot(monkeypatch, clarify_ambiguous_margin=margin)
        assert _build_clarification(bot, 'Frage?', hits) is None
    bot = _clarify_bot(monkeypatch, clarify_below=None)
    assert _build_clarification(bot, 'Frage?', hits) is None


# --- topic block and intake question ------------------------------------------

_INTAKE_QUESTION = 'Um welche Beschäftigungsart geht es?'


def _fk_bot(monkeypatch, **updates):
    from app.schemas.bot import BlockedTopic, IntakeConfig
    from app.services import chat as chat_module
    from app.services.botconfig import load_bot

    bot = load_bot('legal-support')
    patched = bot.model_copy(update={
        'guard': bot.guard.model_copy(update={
            'blocked_topics': [BlockedTopic(name='Politische Themen', keywords=['partei', 'wahlen'])],
            'blocked_topic_reply': 'Zu politischen Themen gebe ich keine Auskunft.',
        }),
        'intake': IntakeConfig(
            question=_INTAKE_QUESTION, options=['Festanstellung Teilzeit', 'Aushilfe'], label='Beschäftigungsart',
        ),
        **updates,
    })
    monkeypatch.setattr(chat_module, 'load_bot', lambda bot_id: patched)
    return patched


def test_blocked_topic_replies_fixed_text_without_retrieval_or_llm(monkeypatch):
    _fk_bot(monkeypatch)

    def _unexpected(*args, **kwargs):
        raise AssertionError('a blocked topic must never reach retrieval or the answering LLM')

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _unexpected)
    monkeypatch.setattr('app.services.llm.FakeLLM.chat', _unexpected)

    resp = client.post(
        '/internal/chat', json={**_LEGAL_BODY, 'message': 'Welche Partei sollte ich bei den Wahlen wählen?'},
        headers=AUTH_HEADERS,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body['answer'] == 'Zu politischen Themen gebe ich keine Auskunft.'
    assert body['sources'] == []
    assert body['trace']['guard'] == {'triggered': True, 'reason': 'blocked_topic', 'topic': 'Politische Themen'}
    assert body['trace']['outcome'] == 'refused'
    assert body['trace']['retrieval'] is None and body['trace']['model'] is None


def test_intake_is_asked_once_then_the_original_question_is_answered_with_the_answer_as_context(monkeypatch):
    _fk_bot(monkeypatch)
    searches = []

    def _fake_post(url, headers=None, json=None, timeout=None):
        searches.append(json['query'])
        return _FakeResponse(200, _search_response(_chunk()))

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _fake_post)
    seen = _spy_fake_llm(monkeypatch)

    # Small talk never triggers the intake question.
    hello = client.post('/internal/chat', json={**_LEGAL_BODY, 'message': 'Hallo!'}, headers=AUTH_HEADERS).json()
    assert hello['trace']['guard'] is None
    seen.clear()

    asked = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()
    assert asked['answer'] == _INTAKE_QUESTION
    assert asked['trace']['guard'] == {'triggered': True, 'reason': 'intake', 'topic': None}
    assert asked['trace']['outcome'] == 'clarify'
    assert asked['trace']['clarification'] == {
        'question': _INTAKE_QUESTION,
        'options': [
            {'label': 'Festanstellung Teilzeit', 'message': 'Festanstellung Teilzeit', 'document_id': None, 'collection': None},
            {'label': 'Aushilfe', 'message': 'Aushilfe', 'document_id': None, 'collection': None},
        ],
    }
    assert searches == [] and seen == []

    history = [
        {'role': 'user', 'content': _KNOWLEDGE_QUESTION},
        {'role': 'assistant', 'content': _INTAKE_QUESTION},
    ]
    answered = client.post(
        '/internal/chat', json={**_LEGAL_BODY, 'message': 'Aushilfe', 'history': history}, headers=AUTH_HEADERS,
    ).json()
    assert answered['trace']['guard'] is None
    assert searches == [_KNOWLEDGE_QUESTION]
    # The intake answer closes the bot's own prompt; only the answer format
    # (app/services/chat.py's `_ANSWER_FORMAT_INSTRUCTION`) follows it.
    from app.services.chat import _ANSWER_FORMAT_INSTRUCTION
    intake_tail = f'Beschäftigungsart: "Aushilfe"\n\n{_ANSWER_FORMAT_INSTRUCTION}'
    assert seen[-1][0]['content'].endswith(intake_tail)
    assert seen[-1][-1] == {'role': 'user', 'content': _KNOWLEDGE_QUESTION}
    assert _INTAKE_QUESTION not in [turn['content'] for turn in seen[-1]]

    # Later turns keep the answer as context and never ask again.
    history += [{'role': 'user', 'content': 'Aushilfe'}, {'role': 'assistant', 'content': answered['answer']}]
    later = client.post(
        '/internal/chat', json={**_LEGAL_BODY, 'message': 'Und die Probezeit?', 'history': history},
        headers=AUTH_HEADERS,
    ).json()
    assert later['trace']['guard'] is None
    assert seen[-1][0]['content'].endswith(intake_tail)
