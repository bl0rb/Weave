"""POST /v1/search (app/api/search.py) against a mocked Weave-Retrieval,
same `_client` seam as tests/test_collections_api.py."""

import contextlib
import json
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from app.core.config import settings
from app.main import app
from app.services import retrieval_client
from tests.conftest import auth_headers, client, make_user_with_token


class _FakeResponse:
    def __init__(self, status_code: int, payload=None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _FakeRetrieval:
    def __init__(self, collections, results, trace=None) -> None:
        self._collections = collections
        self._results = results
        self._trace = trace
        self.posts: list[dict] = []
        # httpx timeouts of the calls that were given one.
        self.timeouts: list = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info) -> bool:
        return False

    @contextlib.contextmanager
    def stream(self, method, path, *, timeout, **options):
        self.timeouts.append(timeout)
        response = getattr(self, method.lower())(path, **options)
        yield httpx.Response(
            response.status_code, stream=httpx.ByteStream(json.dumps(response.json()).encode()),
            request=httpx.Request(method, 'http://retrieval.test'),
        )

    def get(self, path, params=None):
        return _FakeResponse(200, self._collections)

    def post(self, path, json=None):
        assert path == '/api/v1/search'
        self.posts.append(json)
        body = {'results': self._results}
        if self._trace is not None:
            body['trace'] = self._trace
        return _FakeResponse(200, body)


_HIT = {
    'chunk_id': 7,
    'document_id': 'doc-1',
    'text': 'Urlaubsantrag bis zum 15.',
    'page_start': 2,
    'page_end': 3,
    'original_filename': 'HR-Handbuch.pdf',
    'collection': 'hr',
    'source_url': 'https://wiki.example/hr',
}


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


@pytest.fixture
def retrieval(monkeypatch):
    def _install(collections, results=(), trace=None):
        fake = _FakeRetrieval(collections, list(results), trace)
        monkeypatch.setattr('app.services.retrieval_client._client', lambda: fake)
        return fake

    return _install


@pytest.fixture
def caller(db_session):
    _, raw_token = make_user_with_token(db_session, username='search-caller', team='HR')
    return auth_headers(raw_token)


def test_search_is_scoped_to_the_callers_readable_collections(retrieval, caller):
    fake = retrieval([{'slug': 'hr'}, {'slug': 'it'}], [_HIT])

    response = client.post('/v1/search', json={'query': 'Urlaub', 'top_k': 5}, headers=caller)

    assert response.status_code == 200
    assert fake.posts == [{
        'query': 'Urlaub', 'allowed_collections': ['hr', 'it'], 'allowed_teams': ['HR'], 'cache': True, 'top_k': 5,
        'filters': {'valid_at': _today()},
    }]
    assert response.json() == {
        'api_version': 2,
        'query': 'Urlaub',
        'results': [
            {
                'rank': 1,
                'text': 'Urlaubsantrag bis zum 15.',
                'text_truncated': False,
                'scores': {'vector': None, 'fulltext': None, 'rrf': None, 'rerank': None},
                'source': {
                    'document': 'HR-Handbuch.pdf',
                    'document_id': 'doc-1',
                    'chunk_id': 7,
                    'citation_id': None,
                    'lineage_id': None,
                    'page': '2-3',
                    'collection': 'hr',
                    'source_url': 'https://wiki.example/hr',
                    'section_url': None,
                    'heading_path': [],
                    'document_version': None,
                    'page_start': 2,
                    'page_end': 3,
                    'chunk_index': None,
                    'title': None,
                    'language': None,
                    'document_type': None,
                    'tags': [],
                    'source_kind': None,
                    'uploaded_at': None,
                    'fetched_at': None,
                    'legal_status': None,
                    'quality_grade': None,
                    'space': None,
                    'confluence_path': [],
                    'classification': 'internal',
                    'review_state': None,
                    'last_reviewed_at': None,
                    'review_due_at': None,
                    'valid_from': None,
                    'valid_until': None,
                    'document_status': None,
                    'answer_hint': None,
                },
            }
        ],
        'trace': None,
    }


def test_search_narrows_to_one_readable_collection(retrieval, caller):
    fake = retrieval([{'slug': 'hr'}, {'slug': 'it'}])
    client.post('/v1/search', json={'query': 'x', 'collection': 'it'}, headers=caller)
    assert fake.posts[0]['allowed_collections'] == ['it']


def test_search_in_an_unreadable_collection_is_empty_and_never_reaches_retrieval(retrieval, caller):
    fake = retrieval([{'slug': 'hr'}])
    response = client.post('/v1/search', json={'query': 'x', 'collection': 'secret'}, headers=caller)
    assert response.status_code == 200
    body = response.json()
    assert (body['api_version'], body['query'], body['results']) == (2, 'x', [])
    trace = body['trace']
    assert trace['request_id'] == response.headers['X-Request-Id']
    assert (trace['degraded'], trace['query_rewritten'], trace['returned']) == (None, None, 0)
    assert set(trace['timings_ms']) == {'total'} and trace['timings_ms']['total'] > 0
    assert fake.posts == []

    rewriting = client.post('/v1/search', json={'query': 'x', 'collections': [], 'query_rewrite': True}, headers=caller)
    assert rewriting.json()['trace']['query_rewritten'] is False


@pytest.mark.parametrize('extra', [{'max_classification': 'public'}, {'valid_at': None}, {'max_classification': None}])
def test_a_limit_next_to_the_filters_is_refused_instead_of_ignored(retrieval, caller, extra):
    fake = retrieval([{'slug': 'hr'}], [_HIT])
    response = client.post('/v1/search', json={'query': 'x', **extra}, headers=caller)
    assert response.status_code == 422
    assert f'{next(iter(extra))} belongs in filters' in response.text
    assert fake.posts == []
    # Any other unknown field is ignored, as it always was.
    assert client.post('/v1/search', json={'query': 'x', 'tags': ['a']}, headers=caller).status_code == 200


@pytest.mark.parametrize('text', ['\\u0000', '\\ud83d', 'a\\udc00b'])
@pytest.mark.parametrize('body', [
    '{"query": "x%s"}', '{"query": "x", "filters": {"tags": ["a", "%s"]}}', '{"query": "x", "filters": {"document_ids": ["%s"]}}',
    '{"query": "x", "filters": {"document_type": "%s"}}', '{"query": "x", "filters": {"language": "%s"}}',
    '{"query": "x", "filters": {"source": "%s"}}',
])
def test_text_nobody_can_pass_on_is_422(retrieval, caller, body, text):
    fake = retrieval([{'slug': 'hr'}])
    response = client.post(
        '/v1/search', content=body % text, headers={**caller, 'Content-Type': 'application/json'}
    )
    assert response.status_code == 422, response.text
    assert fake.posts == []
    # A whole pair is one character.
    emoji = client.post('/v1/search', content=body % '\\ud83d\\ude00', headers={**caller, 'Content-Type': 'application/json'})
    assert emoji.status_code == 200


def test_search_with_no_readable_collections_is_empty(retrieval, caller):
    fake = retrieval([])
    response = client.post('/v1/search', json={'query': 'x'}, headers=caller)
    assert response.json()['results'] == []
    assert fake.posts == []


def test_search_requires_authentication(retrieval):
    retrieval([{'slug': 'hr'}])
    assert client.post('/v1/search', json={'query': 'x'}).status_code == 401


def test_search_final_k_above_top_k_is_422_and_never_reaches_retrieval(retrieval, caller):
    fake = retrieval([{'slug': 'hr'}])
    response = client.post('/v1/search', json={'query': 'x', 'top_k': 3, 'final_k': 5}, headers=caller)
    assert response.status_code == 422
    assert fake.posts == []


def test_search_forwards_final_k_and_maps_scores_metadata_and_trace(retrieval, caller):
    hit = {
        **_HIT,
        'rank': 1,
        'heading_path': ['HR', 'Urlaub'],
        'document_version': 4,
        'chunk_index': 12,
        'title': 'HR-Handbuch',
        'language': 'de',
        'document_type': 'policy',
        'tags': ['hr'],
        'source_kind': 'confluence',
        'fetched_at': '2026-01-01T00:00:00Z',
        'legal_status': 'approved',
        'quality_grade': 'B',
        'space': 'HR',
        'confluence_path': ['Start', 'Urlaub'],
        'uploaded_by': 'not-copied',
        'scores': {'vector': 0.71, 'fulltext': 0.12, 'rrf': 0.031, 'rerank': 0.92},
    }
    trace = {
        'top_k': 20,
        'final_k': 5,
        'vector_candidates': 20,
        'fulltext_candidates': 8,
        'fused': 24,
        'reranked': 24,
        'returned': 1,
        'rerank_error': False,
        'embedding_error': False,
        'timings_ms': {'embed': 12.5},
        'embedding_model': 'not-copied',
    }
    fake = retrieval([{'slug': 'hr'}], [hit], trace)

    response = client.post('/v1/search', json={'query': 'Urlaub', 'top_k': 20, 'final_k': 5}, headers=caller)

    assert response.status_code == 200
    assert fake.posts[0]['final_k'] == 5
    result = response.json()['results'][0]
    assert result['rank'] == 1
    assert result['scores'] == {'vector': 0.71, 'fulltext': 0.12, 'rrf': 0.031, 'rerank': 0.92}
    source = result['source']
    assert source['heading_path'] == ['HR', 'Urlaub']
    assert (source['document_version'], source['chunk_index']) == (4, 12)
    assert (source['title'], source['language'], source['document_type']) == ('HR-Handbuch', 'de', 'policy')
    assert source['tags'] == ['hr']
    assert (source['source_kind'], source['legal_status']) == ('confluence', 'approved')
    assert (source['quality_grade'], source['space']) == ('B', 'HR')
    assert source['confluence_path'] == ['Start', 'Urlaub']
    assert 'uploaded_by' not in source
    answered = response.json()['trace']
    assert answered['timings_ms'].pop('total') > 0
    assert answered == {
        **{key: value for key, value in trace.items() if key != 'embedding_model'},
        'request_id': response.headers['X-Request-Id'], 'degraded': None, 'filtered_below_min_score': None,
        'deduplicated': None, 'indexed_at': None, 'index_version': None, 'query_rewritten': None,
        'cached': False,
    }


def test_search_trace_passes_embedding_error(retrieval, caller):
    # The query embedding failed, so Weave-Retrieval answered from the
    # fulltext leg alone; a caller can tell that apart from "no vector hits".
    retrieval([{'slug': 'hr'}], [_HIT], {'vector_candidates': 0, 'fulltext_candidates': 3, 'embedding_error': True})
    response = client.post('/v1/search', json={'query': 'x'}, headers=caller)
    assert response.status_code == 200
    assert response.json()['trace']['embedding_error'] is True


def test_search_trace_without_embedding_error_defaults_to_false(retrieval, caller):
    # An older Weave-Retrieval sends no such field.
    retrieval([{'slug': 'hr'}], [_HIT], {'vector_candidates': 2})
    response = client.post('/v1/search', json={'query': 'x'}, headers=caller)
    assert response.json()['trace']['embedding_error'] is False


def test_search_tolerates_malformed_trace(retrieval, caller):
    retrieval([{'slug': 'hr'}], [_HIT], 'bogus')
    response = client.post('/v1/search', json={'query': 'x'}, headers=caller)
    assert response.status_code == 200
    assert response.json()['trace'] is None


def test_search_final_k_rejected_by_retrieval_is_422_not_502(retrieval, caller, monkeypatch):
    # Only final_k sent, larger than Weave-Retrieval's own default top_k:
    # its 400 is the caller's error, not a gateway failure.
    fake = retrieval([{'slug': 'hr'}])
    monkeypatch.setattr(
        fake, 'post', lambda path, json=None: _FakeResponse(400, {'detail': 'final_k (30) must not exceed top_k (20)'})
    )
    response = client.post('/v1/search', json={'query': 'x', 'final_k': 30}, headers=caller)
    assert response.status_code == 422
    assert response.json()['detail'] == 'final_k (30) must not exceed top_k (20)'


def test_search_never_reaches_chat_only_spaces(monkeypatch, caller):
    """"Nur im Chat": POST /v1/search never asks Weave-Retrieval for chat-only
    spaces, so their content cannot reach the search API even for a caller
    whose grants include such a space."""
    gets: list[dict] = []

    class _Retrieval(_FakeRetrieval):
        def get(self, path, params=None):
            gets.append(dict(params or {}))
            rows = [{'slug': 'hr', 'chat_only': False}]
            if (params or {}).get('include_chat_only') == 'true':
                rows.append({'slug': 'intern', 'chat_only': True})
            return _FakeResponse(200, rows)

    fake = _Retrieval(None, [_HIT])
    monkeypatch.setattr('app.services.retrieval_client._client', lambda: fake)

    response = client.post('/v1/search', json={'query': 'Urlaub'}, headers=caller)
    assert response.status_code == 200
    assert 'include_chat_only' not in gets[0]
    assert fake.posts[0]['allowed_collections'] == ['hr']

    # Naming the chat-only space explicitly does not widen the scope either.
    response = client.post('/v1/search', json={'query': 'Urlaub', 'collection': 'intern'}, headers=caller)
    assert response.status_code == 200
    assert response.json()['results'] == []
    assert len(fake.posts) == 1


def test_search_forwards_rerank_min_score_and_filters(retrieval, caller):
    fake = retrieval([{'slug': 'hr'}], [_HIT], {'filtered_below_min_score': 4})
    filters = {
        'tags': ['vpn'], 'document_type': 'faq', 'language': 'de', 'source': 'a.pdf', 'document_ids': ['d'],
        'max_classification': 'internal', 'valid_at': '2027-01-31',
    }

    response = client.post(
        '/v1/search', headers=caller,
        json={'query': 'x', 'rerank': False, 'min_score': 0.02, 'score_basis': 'rrf', 'filters': filters},
    )

    assert response.status_code == 200
    assert fake.posts == [{
        'query': 'x', 'allowed_collections': ['hr'], 'allowed_teams': ['HR'], 'cache': True,
        'rerank': False, 'min_score': 0.02, 'score_basis': 'rrf', 'filters': filters,
    }]
    assert response.json()['trace']['filtered_below_min_score'] == 4


def test_search_forwards_mode_dedupe_and_text_length_and_maps_the_answer(retrieval, caller):
    hit = {
        **_HIT, 'text_truncated': True, 'citation_id': 'job-1:0123456789abcdef', 'lineage_id': 'lineage-1',
        'section_url': 'https://wiki.example/hr#:~:text=Urlaubsantrag',
    }
    fake = retrieval([{'slug': 'hr'}], [hit, {**_HIT, 'section_url': 'javascript:alert(1)'}], {'deduplicated': 2})
    scope = {
        'query': 'x', 'allowed_collections': ['hr'], 'allowed_teams': ['HR'], 'cache': True,
        'filters': {'valid_at': _today()},
    }
    options = {'semantic_weight': 0, 'dedupe': 'document', 'max_chars_per_hit': 200, 'snippet': True}

    response = client.post('/v1/search', json={'query': 'x', 'mode': 'hybrid', **options}, headers=caller)
    assert response.status_code == 200
    assert fake.posts == [{**scope, **options}]
    body = response.json()
    assert body['trace']['deduplicated'] == 2
    first, second = body['results']
    assert first['text_truncated'] is True
    assert first['source']['citation_id'] == 'job-1:0123456789abcdef'
    assert first['source']['lineage_id'] == 'lineage-1'
    assert second['source']['lineage_id'] is None
    assert first['source']['section_url'] == 'https://wiki.example/hr#:~:text=Urlaubsantrag'
    assert first['source']['source_url'] == 'https://wiki.example/hr'
    assert second['source']['section_url'] is None

    client.post('/v1/search', json={'query': 'x', 'mode': 'lexical'}, headers=caller)
    # The defaults, spelled out: nothing a Weave-Retrieval has to know about.
    client.post('/v1/search', json={'query': 'x', 'dedupe': 'none', 'snippet': False}, headers=caller)
    assert fake.posts[1:] == [{**scope, 'mode': 'lexical'}, scope]


def test_search_says_why_semantic_weight_was_refused(retrieval, caller):
    fake = retrieval([{'slug': 'hr'}])
    response = client.post(
        '/v1/search', json={'query': 'x', 'mode': 'semantic', 'semantic_weight': 0.5}, headers=caller
    )
    assert response.status_code == 422
    assert "semantic_weight needs mode 'hybrid'" in response.text
    assert fake.posts == []


def test_search_min_score_is_about_the_rerank_score_by_default(retrieval, caller):
    fake = retrieval([{'slug': 'hr'}])
    client.post('/v1/search', json={'query': 'x', 'min_score': 0}, headers=caller)
    assert (fake.posts[0]['min_score'], fake.posts[0]['score_basis']) == (0, 'rerank')


@pytest.mark.parametrize(
    ('collections', 'searched'), [(['it', 'secret'], ['it']), (['it', 'hr'], ['hr', 'it']), (['secret'], None), ([], None)]
)
def test_search_collections_only_narrow(retrieval, caller, collections, searched):
    fake = retrieval([{'slug': 'hr'}, {'slug': 'it'}], [_HIT])
    response = client.post('/v1/search', json={'query': 'x', 'collections': collections}, headers=caller)
    assert response.status_code == 200
    assert [post['allowed_collections'] for post in fake.posts] == ([searched] if searched else [])


@pytest.mark.parametrize(
    'extra',
    [
        {'min_score': 1.1},
        {'min_score': -0.1},
        {'min_score': 0.3, 'rerank': False},
        {'score_basis': 'vector'},
        {'collection': 'hr', 'collections': ['hr']},
        {'mode': 'vector'},
        {'mode': 'lexical', 'semantic_weight': 0.5},
        {'semantic_weight': 1.1},
        {'dedupe': 'space'},
        {'max_chars_per_hit': 49},
        {'max_chars_per_hit': 10001},
        {'language': 'fr'},
        {'language': 'german'},
        {'timeout_ms': 99},
        {'timeout_ms': 10001},
        # A filter this API does not have must not be dropped silently.
        {'filters': {'team': 'IT'}},
        {'filters': {'tag': ['x']}},
        {'filters': {'tags': ['x'] * 101}},
        {'filters': {'max_classification': 'secret'}},
        {'filters': {'valid_at': 'heute'}},
        {'filters': {'valid_at': '2026-12-16T10:00:00Z'}},
    ],
)
def test_search_rejects_what_it_cannot_honour(retrieval, caller, extra):
    fake = retrieval([{'slug': 'hr'}])
    assert client.post('/v1/search', json={'query': 'x', **extra}, headers=caller).status_code == 422
    assert fake.posts == []


# --- classification, review and validity --------------------------------------------


@pytest.mark.parametrize(
    ('body', 'sent'),
    [
        ({}, {'valid_at': 'today'}),
        ({'filters': None}, {'valid_at': 'today'}),
        ({'filters': {'tags': ['x']}}, {'tags': ['x'], 'valid_at': 'today'}),
        ({'filters': {'valid_at': '2027-01-31'}}, {'valid_at': '2027-01-31'}),
        # An explicit null switches the check off.
        ({'filters': {'valid_at': None}}, None),
    ],
)
def test_search_asks_for_documents_valid_today_unless_told_otherwise(retrieval, caller, body, sent):
    fake = retrieval([{'slug': 'hr'}])
    assert client.post('/v1/search', json={'query': 'x', **body}, headers=caller).status_code == 200
    expected = sent and {**sent, 'valid_at': sent['valid_at'].replace('today', _today())}
    assert fake.posts[0].get('filters') == expected


def test_search_passes_on_how_a_hit_may_be_used(retrieval, caller):
    meta = {
        'classification': 'public', 'review_state': 'review_due', 'last_reviewed_at': '2025-12-01T08:00:00Z',
        'review_due_at': '2026-12-01T00:00:00Z', 'valid_from': '2026-01-01T00:00:00Z',
        'valid_until': '2026-12-31T23:59:59.999999Z', 'document_status': 'In Bearbeitung',
        'answer_hint': 'Die Wartezeit beträgt 30 Tage.',
    }
    index = {'indexed_at': '2026-12-16T09:00:00Z', 'index_version': '0123456789abcdef'}
    retrieval([{'slug': 'hr'}], [{**_HIT, **meta}], index)
    body = client.post('/v1/search', json={'query': 'x'}, headers=caller).json()
    assert {key: body['results'][0]['source'][key] for key in meta} == meta
    assert {key: body['trace'][key] for key in index} == index


@pytest.mark.parametrize(
    ('highest', 'left'),
    [('public', ['public']), ('internal', ['public', 'internal', 'internal', 'internal']), (None, None)],
)
def test_search_never_hands_out_more_than_max_classification(retrieval, caller, caplog, highest, left):
    # A Weave-Retrieval that does not know the filter answers with everything; a
    # missing or unknown value counts as 'internal', also in the answer.
    found = ['public', 'internal', 'confidential', None, 'geheim']
    retrieval(
        [{'slug': 'hr'}], [{**_HIT, 'classification': value} for value in found],
        {'returned': 5, 'filtered_below_min_score': None},
    )
    filters = {'filters': {'max_classification': highest}} if highest else {}
    with caplog.at_level('WARNING', logger='app.api.search'):
        response = client.post('/v1/search', json={'query': 'x', **filters}, headers=caller)
    assert response.status_code == 200
    body = response.json()
    left = left or ['public', 'internal', 'confidential', 'internal', 'internal']
    assert [hit['source']['classification'] for hit in body['results']] == left
    assert (body['trace']['returned'], body['trace']['filtered_below_min_score']) == (len(left), None)
    assert ('above max_classification' in caplog.text) == (len(left) < len(found))


@pytest.mark.parametrize(('highest', 'left'), [('public', 0), ('internal', 0), ('confidential', 1), (None, 1)])
def test_a_hit_without_a_classification_may_be_confidential(retrieval, caller, highest, left):
    # A Weave-Retrieval that does not know the filter does not send the field either.
    assert 'classification' not in _HIT
    retrieval([{'slug': 'hr'}], [_HIT])
    filters = {'filters': {'max_classification': highest}} if highest else {}
    response = client.post('/v1/search', json={'query': 'x', **filters}, headers=caller)
    assert (response.status_code, len(response.json()['results'])) == (200, left)


@pytest.mark.parametrize('body', [
    '{"query": "x", "min_score": NaN}', '{"query": "x", "semantic_weight": Infinity}', '{"query": "x", "top_k": NaN}',
])
def test_search_rejects_numbers_that_json_does_not_have(retrieval, caller, body):
    fake = retrieval([{'slug': 'hr'}])
    response = client.post('/v1/search', content=body, headers={**caller, 'Content-Type': 'application/json'})
    assert response.status_code == 422
    (error,) = response.json()['detail']
    assert set(error) == {'type', 'loc', 'msg'} and error['loc'][0] == 'body'
    assert fake.posts == []


@pytest.mark.parametrize(
    ('trace', 'extra', 'degraded'),
    [
        ({'embedding_error': True, 'rerank_error': True}, {}, 'embedding_error'),
        # The vector index failed and nothing stood in for it.
        ({'vector_backend': 's3vectors-error', 'rerank_error': True}, {'mode': 'semantic'}, 'fulltext_only'),
        ({'vector_backend': 'pgvector-fallback'}, {}, None),
        ({'rerank_error': True, 'reranked': 3, 'rerank_provider': 'api'}, {'min_score': 0.3}, 'rerank_error'),
        ({'reranked': 3, 'rerank_provider': None}, {'min_score': 0.3}, 'rerank_unavailable'),
        ({'reranked': 3, 'rerank_provider': None}, {}, None),
        ({'reranked': 3, 'rerank_provider': None}, {'min_score': 0.01, 'score_basis': 'rrf'}, None),
        ({'reranked': 0, 'rerank_provider': None}, {'min_score': 0.3}, None),
        ({'reranked': 3, 'rerank_provider': 'api'}, {'min_score': 0.3}, None),
        # `timed_out`: what Weave-Retrieval left out because of timeout_ms.
        ({'timed_out': []}, {}, None),
        ({'timed_out': ['embedding', 'fulltext']}, {}, 'timeout'),
        ({'timed_out': ['vector', 'fulltext']}, {'mode': 'semantic'}, 'timeout'),
        ({'timed_out': ['fulltext']}, {'mode': 'lexical'}, 'timeout'),
        # One leg failed, the other one was late: there is no hit either.
        ({'timed_out': ['fulltext'], 'embedding_error': True}, {}, 'timeout'),
        ({'timed_out': ['fulltext'], 'vector_backend': 's3vectors-error'}, {}, 'timeout'),
        ({'timed_out': ['embedding', 'rerank']}, {}, 'fulltext_only'),
        ({'timed_out': ['vector']}, {}, 'fulltext_only'),
        ({'timed_out': ['fulltext', 'rerank']}, {}, 'semantic_only'),
        ({'timed_out': ['rerank'], 'reranked': 3, 'rerank_provider': 'api'}, {'min_score': 0.3},
         'rerank_skipped_timeout'),
        ({'metadata_unavailable': True}, {}, 'metadata_unavailable'),
        ({'metadata_unavailable': False}, {}, None),
        # The last one: whatever cost hits or their order comes first.
        ({'metadata_unavailable': True, 'timed_out': ['rerank']}, {}, 'rerank_skipped_timeout'),
        ({'metadata_unavailable': True, 'reranked': 3, 'rerank_provider': None}, {'min_score': 0.3},
         'rerank_unavailable'),
    ],
)
def test_search_trace_names_what_was_missing(retrieval, caller, trace, extra, degraded):
    retrieval([{'slug': 'hr'}], [], trace)
    response = client.post('/v1/search', json={'query': 'x', **extra}, headers=caller)
    assert response.json()['trace']['degraded'] == degraded


# --- language and query_rewrite ---------------------------------------------------


def test_search_passes_on_the_language_of_the_question(retrieval, caller):
    fake = retrieval([{'slug': 'hr'}], [_HIT])
    body = {'query': 'x', 'language': 'en', 'filters': {'language': 'de', 'valid_at': None}}
    assert client.post('/v1/search', json=body, headers=caller).status_code == 200
    assert (fake.posts[0]['language'], fake.posts[0]['filters']) == ('en', {'language': 'de'})


@pytest.fixture
def runtime(monkeypatch):
    """Weave-Runtime: records the bodies it gets for a search text."""
    def _install(answer):
        asked: list[dict] = []

        def handle(request: httpx.Request) -> httpx.Response:
            assert (request.method, request.url.path) == ('POST', '/internal/search-query')
            asked.append(json.loads(request.content))
            if isinstance(answer, Exception):
                raise answer
            status, content = answer if isinstance(answer, tuple) else (200, json.dumps(answer).encode())
            return httpx.Response(status, stream=httpx.ByteStream(content))

        monkeypatch.setattr(
            'app.services.runtime_client._client',
            lambda **_: httpx.Client(base_url='http://runtime.test', transport=httpx.MockTransport(handle)),
        )
        return asked

    return _install


def test_query_rewrite_searches_the_rewritten_text_and_answers_with_the_question(retrieval, runtime, caller, caplog):
    caplog.set_level('INFO')
    fake = retrieval([{'slug': 'hr'}, {'slug': 'it'}, {'slug': 'recht'}], [_HIT], {'timings_ms': {'embed': 1.0}})
    asked = runtime({'query': 'Urlaub beantragen'})
    body = {'query': 'ähm das mit dem Urlaub', 'query_rewrite': True, 'collections': ['it', 'hr', 'geheim']}

    response = client.post('/v1/search', json=body, headers=caller)

    assert response.status_code == 200
    # The spaces that are searched, not the ones that were asked for.
    assert asked == [{'query': 'ähm das mit dem Urlaub', 'collections': ['hr', 'it'], 'timeout_ms': 4950}]
    assert fake.posts == [{
        'query': 'Urlaub beantragen', 'allowed_collections': ['hr', 'it'], 'allowed_teams': ['HR'], 'cache': True,
        'filters': {'valid_at': _today()},
    }]
    answer = response.json()
    assert answer['query'] == 'ähm das mit dem Urlaub'
    assert answer['trace']['query_rewritten'] is True
    assert set(answer['trace']['timings_ms']) == {'embed', 'rewrite', 'total'}
    assert 0 < answer['trace']['timings_ms']['rewrite'] <= answer['trace']['timings_ms']['total']
    assert 'Urlaub beantragen' not in response.text
    assert 'dem Urlaub' not in caplog.text and 'Urlaub beantragen' not in caplog.text


def test_an_answer_from_the_cache_is_a_search_of_its_own(retrieval, caller, caplog):
    caplog.set_level('INFO')
    retrieval([{'slug': 'hr'}], [_HIT], {'cached': True, 'timings_ms': {'embed': 0.0}})
    ids = set()
    for _ in range(2):
        response = client.post('/v1/search', json={'query': 'x'}, headers=caller)
        trace = response.json()['trace']
        assert trace['cached'] is True
        assert trace['timings_ms']['embed'] == 0 < trace['timings_ms']['total']
        assert f'request_id={trace["request_id"]}' in caplog.text
        ids.add(trace['request_id'])
    assert len(ids) == 2


def test_the_question_goes_to_the_llm_only_on_request(retrieval, runtime, caller):
    fake = retrieval([{'slug': 'hr'}], [_HIT], {})
    asked = runtime({'query': 'anders'})
    for body in ({'query': 'x'}, {'query': 'x', 'query_rewrite': False}):
        trace = client.post('/v1/search', json=body, headers=caller).json()['trace']
        assert trace['query_rewritten'] is None and 'rewrite' not in trace['timings_ms']
    # Nor for a search that finds nothing anyway.
    client.post('/v1/search', json={'query': 'x', 'query_rewrite': True, 'collection': 'geheim'}, headers=caller)
    assert asked == []
    assert [post['query'] for post in fake.posts] == ['x', 'x']


@pytest.mark.parametrize(
    'answer',
    [
        {'query': None}, {'query': ' '}, {'query': 5}, {'query': 'Kundennummer 4711'}, {}, [], None,
        (200, b'<html>'), (401, b'{}'), (404, b'{"detail": "Not Found"}'), (503, b'{}'),
        # Weave-Runtime's 422 repeats the question.
        (422, b'{"detail": [{"input": "Kundennummer 4711"}]}'), (422, b'{"detail": "Kundennummer 4711"}'),
        httpx.ConnectError('refused'), httpx.ReadTimeout('late'),
    ],
)
@pytest.mark.parametrize('timeout_ms', [None, 5000])
def test_without_a_rewritten_text_the_question_is_searched(retrieval, runtime, caller, caplog, answer, timeout_ms):
    caplog.set_level('INFO')
    fake = retrieval([{'slug': 'hr'}], [_HIT], {})
    asked = runtime(answer)
    body = {'query': 'Kundennummer 4711', 'query_rewrite': True, 'timeout_ms': timeout_ms}
    response = client.post('/v1/search', json=body, headers=caller)
    assert (response.status_code, len(response.json()['results']), len(asked)) == (200, 1, 1)
    assert fake.posts[0]['query'] == 'Kundennummer 4711'
    trace = response.json()['trace']
    assert (trace['query_rewritten'], trace['degraded']) == (False, None)
    assert trace['timings_ms']['rewrite'] > 0
    assert '4711' not in caplog.text.replace(trace['request_id'], '')


@pytest.mark.parametrize(
    ('left_ms', 'for_rewrite', 'for_search'),
    [
        (10_000, 4950, 9980), (2000, 950, 1980), (1000, 350, 980), (900, 250, 880),
        # Too little for both: the search gets it all.
        (890, None, 870), (100, None, 80),
    ],
)
def test_query_rewrite_leaves_time_for_the_search(
    retrieval, runtime, caller, monkeypatch, left_ms, for_rewrite, for_search
):
    fake = retrieval([{'slug': 'hr'}], [_HIT], {})
    asked = runtime({'query': 'Suchtext'})
    monkeypatch.setattr('app.api.search.elapsed_ms', lambda request: 0.0)
    body = {'query': 'x', 'query_rewrite': True, 'timeout_ms': left_ms}
    trace = client.post('/v1/search', json=body, headers=caller).json()['trace']
    assert [entry['timeout_ms'] for entry in asked] == ([for_rewrite] if for_rewrite else [])
    assert (trace['query_rewritten'], 'rewrite' in trace['timings_ms']) == (for_rewrite is not None, True)
    assert fake.posts[0]['timeout_ms'] == for_search


# --- timeout_ms ----------------------------------------------------------------


def test_search_gives_retrieval_the_time_that_is_left(retrieval, caller):
    fake = retrieval([{'slug': 'hr'}], [_HIT], {'returned': 1})
    response = client.post('/v1/search', json={'query': 'x', 'timeout_ms': 5000}, headers=caller)
    assert len(response.json()['results']) == 1
    # Less than was asked for: authentication and the way there take some of it.
    given = fake.posts[0]['timeout_ms']
    assert 1000 < given <= 4980
    for_spaces, for_search = fake.timeouts
    assert for_spaces.read <= 5 and for_spaces.connect <= 5
    # Waits a little longer than Weave-Retrieval was given.
    assert given / 1000 < for_search.read <= 5.05


def test_search_without_timeout_ms_keeps_the_usual_timeouts(retrieval, caller):
    fake = retrieval([{'slug': 'hr'}], [_HIT])
    client.post('/v1/search', json={'query': 'x'}, headers=caller)
    assert 'timeout_ms' not in fake.posts[0]
    assert fake.timeouts == []


def test_search_is_not_started_when_the_time_is_already_over(retrieval, caller, monkeypatch):
    fake = retrieval([{'slug': 'hr'}], [_HIT])
    monkeypatch.setattr('app.api.search.elapsed_ms', lambda request: 250.0)  # e.g. a slow authentication
    response = client.post('/v1/search', json={'query': 'x', 'timeout_ms': 200}, headers=caller)
    assert (response.status_code, response.json()['results']) == (200, [])
    assert response.json()['trace']['degraded'] == 'timeout'
    assert fake.posts == [] and fake.timeouts == []


@pytest.fixture
def slow_retrieval(monkeypatch):
    """A real server that answers the paths in `slow` only after two seconds
    ('stall'), or at once one byte every 0.1 seconds ('drip')."""
    slow: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            self.rfile.read(int(self.headers.get('Content-Length') or 0))
            path = self.path.partition('?')[0]
            if slow.get(path) == 'stall':
                released.wait(timeout=2)
            body = {
                '/api/v1/collections': b'[{"slug": "hr"}]', '/internal/search-query': b'{"query": "Suchtext"}',
            }.get(path, b'{"results": [], "trace": {}}')
            try:
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                if slow.get(path) == 'drip':
                    for i in range(len(body)):
                        self.wfile.write(body[i:i + 1])
                        released.wait(timeout=0.1)
                else:
                    self.wfile.write(body)
            except OSError:
                pass  # the gateway gave up

        do_GET = do_POST = _answer

        def log_message(self, *args):
            pass

    released = threading.Event()
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()
    monkeypatch.setattr(settings, 'retrieval_base_url', f'http://127.0.0.1:{server.server_address[1]}')
    monkeypatch.setattr(settings, 'retrieval_api_token', 'test-token')
    # It stands in for Weave-Runtime, too.
    monkeypatch.setattr(settings, 'runtime_base_url', settings.retrieval_base_url)
    monkeypatch.setattr(settings, 'runtime_api_token', 'test-token')
    yield slow
    released.set()
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize('kind', ['stall', 'drip'])
@pytest.mark.parametrize('path', ['/api/v1/collections', '/api/v1/search'])
def test_search_answers_in_time_even_when_retrieval_does_not(slow_retrieval, caller, caplog, path, kind):
    caplog.set_level('INFO')
    slow_retrieval[path] = kind
    started = time.monotonic()
    response = client.post('/v1/search', json={'query': 'Kundennummer', 'timeout_ms': 300}, headers=caller)
    elapsed = time.monotonic() - started

    assert 0.2 < elapsed < 0.5
    assert response.status_code == 200
    body = response.json()
    assert (body['api_version'], body['results']) == (2, [])
    assert body['trace']['degraded'] == 'timeout'
    assert body['trace']['request_id'] == response.headers['X-Request-Id']
    assert body['trace']['timings_ms']['total'] > 200
    (line,) = [r.getMessage() for r in caplog.records if r.name == 'app.api.search']
    assert 'results=0 degraded=timeout' in line and 'Kundennummer' not in line


@pytest.mark.parametrize('kind', ['stall', 'drip'])
def test_a_slow_query_rewrite_costs_only_its_share_of_the_time(slow_retrieval, caller, kind):
    slow_retrieval['/internal/search-query'] = kind
    started = time.monotonic()
    response = client.post('/v1/search', json={'query': 'x', 'query_rewrite': True, 'timeout_ms': 1000}, headers=caller)
    assert time.monotonic() - started < 0.8
    trace = response.json()['trace']
    assert (trace['query_rewritten'], trace['degraded']) == (False, None)
    assert 200 < trace['timings_ms']['rewrite'] < 600


def test_a_search_that_is_late_still_says_that_the_question_was_rewritten(slow_retrieval, caller):
    slow_retrieval['/api/v1/search'] = 'stall'
    started = time.monotonic()
    response = client.post('/v1/search', json={'query': 'x', 'query_rewrite': True, 'timeout_ms': 1000}, headers=caller)
    assert time.monotonic() - started < 1.2
    trace = response.json()['trace']
    assert (trace['query_rewritten'], trace['degraded']) == (True, 'timeout')
    assert set(trace['timings_ms']) == {'rewrite', 'total'}


def test_calls_to_retrieval_share_one_connection(monkeypatch):
    """Also after an error status, and the client survives its `with` block."""
    from app.services import retrieval_client

    connections: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def setup(self):
            super().setup()
            connections.append(self.client_address)

        def do_GET(self):  # noqa: N802
            status, body = (404, b'{}') if 'releases' in self.path else (200, b'[{"slug": "hr"}]')
            assert self.headers['Authorization'] == 'Bearer test-token'
            self.send_response(status)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()
    monkeypatch.setattr(settings, 'retrieval_base_url', f'http://127.0.0.1:{server.server_address[1]}')
    monkeypatch.setattr(settings, 'retrieval_api_token', 'test-token')
    try:
        assert retrieval_client.list_collections(team='HR') == [{'slug': 'hr'}]
        assert retrieval_client.release_collection('r') is None
        assert retrieval_client.list_collections(team='HR', timeout_seconds=5) == [{'slug': 'hr'}]
    finally:
        server.shutdown()
        server.server_close()
    assert len(connections) == 1


def test_search_with_timeout_ms_still_reports_an_unreachable_retrieval(caller, monkeypatch):
    monkeypatch.setattr(settings, 'retrieval_base_url', 'http://127.0.0.1:1')
    monkeypatch.setattr(settings, 'retrieval_api_token', 'test-token')
    response = client.post('/v1/search', json={'query': 'x', 'timeout_ms': 1000}, headers=caller)
    assert response.status_code == 502


def test_request_id_is_our_own_and_joins_response_and_log_without_the_question(retrieval, caller, caplog):
    caplog.set_level('INFO')
    retrieval([{'slug': 'hr'}], [_HIT], {'returned': 1})
    response = client.post(
        '/v1/search', json={'query': 'Kundennummer 4711'}, headers={**caller, 'X-Request-Id': 'forged'}
    )
    request_id = response.headers['X-Request-Id']
    assert request_id != 'forged'
    assert response.json()['trace']['request_id'] == request_id
    (line,) = [r.getMessage() for r in caplog.records if r.name == 'app.api.search']
    assert f'request_id={request_id} results=1 ' in line
    assert '4711' not in caplog.text.replace(request_id, '') and 'search-caller' not in line


def test_request_id_is_on_refusals_too():
    unauthenticated = client.post('/v1/search', json={'query': 'x'})
    too_large = client.post('/v1/search', content=b'x', headers={'content-length': str(10**9)})
    assert (unauthenticated.status_code, too_large.status_code) == (401, 413)
    ids = {response.headers['X-Request-Id'] for response in (unauthenticated, too_large)}
    assert len(ids) == 2


@pytest.mark.parametrize(('body', 'retrieval_status', 'authenticated', 'status'), [
    ({}, 200, False, 401), ({'top_k': 0}, 200, True, 422), ({}, 400, True, 422), ({}, 500, True, 502),
])
def test_every_failed_search_of_a_person_is_in_the_log_by_its_id(
    caller, monkeypatch, caplog, body, retrieval_status, authenticated, status
):
    def handle(request):
        if request.method == 'GET':
            return httpx.Response(200, json=[{'slug': 'hr'}])
        return httpx.Response(retrieval_status, json={'detail': 'x'})

    caplog.set_level('INFO')
    monkeypatch.setattr(
        retrieval_client, '_client',
        lambda: httpx.Client(base_url='http://retrieval.test', transport=httpx.MockTransport(handle)),
    )
    response = client.post(
        '/v1/search', json={'query': 'Kundennummer 4711', **body}, headers=caller if authenticated else {}
    )
    assert response.status_code == status
    assert [r.getMessage() for r in caplog.records if r.name == 'app.core.request_id'] == [
        f"request failed: request_id={response.headers['X-Request-Id']} route=POST /v1/search status={status}"
    ]
    assert 'Kundennummer' not in caplog.text


def test_the_log_line_of_an_unknown_path_does_not_repeat_it(caplog):
    caplog.set_level('INFO', logger='app')
    response = client.get('/v1/%0Aforged')
    (line,) = [r.getMessage() for r in caplog.records if r.name == 'app.core.request_id']
    assert line == f"request failed: request_id={response.headers['X-Request-Id']} route=None status=404"


def test_the_openapi_schema_describes_errors_headers_and_what_is_always_there():
    schema = app.openapi()
    search = schema['paths']['/v1/search']['post']['responses']
    assert set(search) == {'200', '401', '403', '422', '429', '502', '503'}
    budget = {'X-RateLimit-Limit', 'X-RateLimit-Remaining', 'X-RateLimit-Reset'}
    assert set(search['200']['headers']) == {'X-Request-Id'} | budget
    assert set(search['429']['headers']) == {'X-Request-Id', 'Retry-After'} | budget
    assert search['422']['content']['application/json']['schema'] == {'$ref': '#/components/schemas/HTTPValidationError'}
    assert set(schema['paths']['/v1/search/statistics']['get']['responses']) == {'200', '401', '403', '404', '422', '429', '503'}
    feedback = schema['paths']['/v1/search/{request_id}/feedback']['put']['responses']
    assert set(feedback) == {'204', '401', '403', '404', '422', '429', '503'}
    for name in ('SearchResponse', 'SearchTrace', 'SearchHit', 'SearchScores', 'SearchSource', 'SearchFigures'):
        model = schema['components']['schemas'][name]
        assert set(model['required']) == set(model['properties']), name
    # What a caller may leave out stays optional.
    assert schema['components']['schemas']['SearchRequest']['required'] == ['query']
    assert 'required' not in schema['components']['schemas']['SearchFilters']
