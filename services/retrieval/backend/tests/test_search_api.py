"""HTTP-level tests for POST /api/v1/search: auth gating (require_service_token,
app/core/auth.py -- unchanged behaviour now that the route does real work
instead of a 501 placeholder), request validation, and end-to-end round trips
proving app/services/search.py is actually wired in behind the endpoint, not
just importable.

The deeper hybrid-search pipeline behaviour (RRF fusion internals, per-leg
scoring, filter edge cases) is tests/test_search_service.py's job -- this
file only proves the HTTP shell (auth, validation, response envelope) around
it. The reranking tests near the end of this file are the one exception:
they specifically need a real HTTP round trip (not a direct search()
call) to prove settings.rerank_provider is read fresh per-request from the
same process-wide `settings` object every other test in this file mutates
via monkeypatch, and that a reranker outage degrades a live request to 200 +
RRF order rather than propagating as a 500.
"""

from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.models.models import Chunk, Document, DocumentStatus
from app.services.embeddings import FakeEmbeddingProvider
from tests.conftest import AUTH_HEADERS, RUNTIME_HEADERS, TOOLS_HEADERS, TestingSessionLocal, client, make_chunk, make_document

_BODY = {'query': 'hello'}


def _cleanup() -> None:
    db = TestingSessionLocal()
    try:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
    finally:
        db.close()


# --- auth gating --------------------------------------------------------------


def test_search_without_token_is_401():
    resp = client.post('/api/v1/search', json=_BODY)
    assert resp.status_code == 401


def test_search_with_malformed_authorization_header_is_401():
    resp = client.post('/api/v1/search', json=_BODY, headers={'Authorization': 'not-bearer-at-all'})
    assert resp.status_code == 401


def test_search_with_wrong_token_is_401():
    resp = client.post('/api/v1/search', json=_BODY, headers={'Authorization': 'Bearer wrong-token'})
    assert resp.status_code == 401


@pytest.mark.parametrize('token', ['t\u00f6k\u00e9n', '\u20ac' * 32, 'wrong-\u4e2d\u6587'])
def test_search_with_non_ascii_token_is_401_not_500(token):
    # compare_digest raises TypeError on non-ASCII str; the guard compares
    # bytes, so such a bearer is a plain mismatch.
    resp = client.post('/api/v1/search', json=_BODY, headers={'Authorization': f'Bearer {token}'.encode('utf-8')})
    assert resp.status_code == 401


def test_search_with_empty_configured_token_is_503(monkeypatch):
    # A misconfigured deployment (RETRIEVAL_API_TOKEN unset) must refuse
    # every request with 503, even one carrying what *was* a valid token a
    # moment ago -- never fall back to "auth disabled".
    for name in ('retrieval_api_token', 'runtime_retrieval_token', 'tools_retrieval_token'):
        monkeypatch.setattr(settings, name, '')
    resp = client.post('/api/v1/search', json=_BODY, headers=AUTH_HEADERS)
    assert resp.status_code == 503


def test_an_unset_caller_token_never_matches_and_never_locks_out_another_caller(monkeypatch):
    monkeypatch.setattr(settings, 'tools_retrieval_token', '')
    assert client.post('/api/v1/search', json=_BODY, headers={'Authorization': 'Bearer '}).status_code == 401
    assert client.post('/api/v1/search', json=_BODY, headers=RUNTIME_HEADERS).status_code == 200


# Each caller's token opens only the routes that caller needs.
_ROUTES = {
    'search': ('POST', '/api/v1/search', _BODY),
    'collections': ('GET', '/api/v1/collections', None),
    'memory': ('POST', '/api/v1/memory', {'query': 'x', 'allowed_collections': []}),
    'passage': ('POST', '/api/v1/passage', {'document_id': '00000000-0000-0000-0000-000000000000', 'chunk_id': 1}),
    'release': ('GET', '/api/v1/releases/unknown-release/collection', None),
    'health': ('GET', '/api/v1/health/providers', None),
}


def _call(route: str, headers: dict) -> int:
    method, url, body = _ROUTES[route]
    return client.request(method, url, json=body, headers=headers).status_code


def test_each_caller_token_opens_exactly_its_own_routes():
    allowed = {
        'api': ({'search', 'collections', 'passage', 'release', 'health'}, AUTH_HEADERS),
        'runtime': ({'search', 'collections', 'memory'}, RUNTIME_HEADERS),
        'tools': ({'search', 'collections'}, TOOLS_HEADERS),
    }
    for caller, (routes, headers) in allowed.items():
        for route in _ROUTES:
            status_code = _call(route, headers)
            if route in routes:
                assert status_code not in (401, 503), (caller, route, status_code)
            else:
                assert status_code == 401, (caller, route, status_code)


# --- request validation --------------------------------------------------------


def test_search_rejects_empty_query_with_valid_token():
    resp = client.post('/api/v1/search', json={'query': ''}, headers=AUTH_HEADERS)
    assert resp.status_code == 422


def test_search_rejects_final_k_greater_than_top_k():
    resp = client.post(
        '/api/v1/search', json={'query': 'hello', 'top_k': 3, 'final_k': 5}, headers=AUTH_HEADERS
    )
    assert resp.status_code == 400


def test_search_accepts_final_k_equal_to_top_k():
    _cleanup()
    resp = client.post(
        '/api/v1/search', json={'query': 'hello', 'top_k': 5, 'final_k': 5}, headers=AUTH_HEADERS
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body['query'] == 'hello'
    assert body['results'] == []
    assert body['trace']['vector_candidates'] == 0
    assert body['trace']['fulltext_candidates'] == 0
    assert body['trace']['reranked'] == 0


def test_search_uses_configured_defaults_when_top_k_and_final_k_are_omitted():
    # settings.search_final_k (5) <= settings.search_top_k (20) by default --
    # this must pass the same final_k > top_k guard the explicit-value tests
    # above exercise, without either field ever being sent.
    _cleanup()
    resp = client.post('/api/v1/search', json={'query': 'hello'}, headers=AUTH_HEADERS)
    assert resp.status_code == 200


def test_search_with_only_small_top_k_clamps_default_final_k():
    # Regression: top_k=3 alone used to 400 because the default final_k (5)
    # exceeded it. The omitted final_k is now clamped to the effective top_k.
    _cleanup()
    resp = client.post('/api/v1/search', json={'query': 'hello', 'top_k': 3}, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    trace = resp.json()['trace']
    assert trace['top_k'] == 3
    assert trace['final_k'] == 3
    assert trace['returned'] == 0


def test_search_with_only_final_k_above_lowered_default_top_k_raises_candidates(monkeypatch):
    # A caller that sends only final_k (e.g. a bot without its own top_k) gets
    # the central top_k raised to that final_k instead of a 400.
    _cleanup()
    monkeypatch.setattr(settings, 'search_top_k', 5)
    resp = client.post('/api/v1/search', json={'query': 'hello', 'final_k': 10}, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert resp.json()['trace']['top_k'] == 10
    assert resp.json()['trace']['final_k'] == 10


def test_search_with_explicit_final_k_above_top_k_is_still_rejected(monkeypatch):
    _cleanup()
    monkeypatch.setattr(settings, 'search_top_k', 50)
    resp = client.post('/api/v1/search', json={'query': 'hello', 'top_k': 5, 'final_k': 10}, headers=AUTH_HEADERS)
    assert resp.status_code == 400
    assert 'must not exceed top_k (5)' in resp.json()['detail']


@pytest.mark.parametrize(('central_top_k', 'final_k', 'expected_top_k'), [(50, 30, 50), (5, 10, 10)])
def test_search_uses_freshly_refreshed_central_top_k(monkeypatch, central_top_k, final_k, expected_top_k):
    # The effective top_k must come from the central top_k fetched for THIS
    # request (raised to a larger final_k), not whatever an earlier refresh
    # left in this process (20 here).
    import app.services.search as search_module

    class _Response:
        status_code = 200

        def json(self) -> dict:
            return {'search_top_k': central_top_k}

    _cleanup()
    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest')
    monkeypatch.setattr(settings, 'ingest_api_token', 'token')
    monkeypatch.setattr(settings, 'search_top_k', 20)
    monkeypatch.setattr(search_module.httpx, 'get', lambda *a, **k: _Response())
    resp = client.post('/api/v1/search', json={'query': 'hello', 'final_k': final_k}, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert resp.json()['trace']['top_k'] == expected_top_k


# --- end-to-end round trip ------------------------------------------------------


def test_search_end_to_end_returns_seeded_result_and_enforces_allowed_teams():
    db = TestingSessionLocal()
    try:
        provider = FakeEmbeddingProvider()
        text = 'Kundennummer 4711 steht oben rechts auf der Rechnung.'

        doc = make_document(team='Kundenservice', department='Support', status=DocumentStatus.INDEXED)
        db.add(doc)
        db.flush()
        chunk = make_chunk(
            doc, chunk_index=0, text=text, embedding=provider.embed_query(text),
            embedding_model=settings.embedding_model, meta={'team': doc.team, 'department': doc.department},
        )

        other_team_doc = make_document(team='OtherTeam', department='Other', status=DocumentStatus.INDEXED)
        db.add(other_team_doc)
        db.flush()
        other_chunk = make_chunk(
            other_team_doc, chunk_index=0, text=text, embedding=provider.embed_query(text),
            embedding_model=settings.embedding_model, meta={'team': other_team_doc.team},
        )

        db.add_all([chunk, other_chunk])
        db.commit()
        db.refresh(chunk)
        db.refresh(other_chunk)

        resp = client.post(
            '/api/v1/search',
            json={'query': text, 'allowed_teams': ['Kundenservice']},
            headers=AUTH_HEADERS,
        )
        assert resp.status_code == 200
        body = resp.json()

        chunk_ids = [r['chunk_id'] for r in body['results']]
        assert chunk.id in chunk_ids
        # Byte-identical content from a different team -- the allowed_teams
        # boundary must hold end-to-end through the real HTTP endpoint, not
        # just when the service function is called directly.
        assert other_chunk.id not in chunk_ids

        hit = next(r for r in body['results'] if r['chunk_id'] == chunk.id)
        assert hit['scores']['vector'] == pytest.approx(1.0, abs=1e-6)
        assert hit['scores']['rerank'] is None
        assert hit['team'] == 'Kundenservice'
        # settings.rerank_provider defaults to 'none' (NoopReranker): the one
        # in-scope candidate still passes through the reranking stage
        # (reranked == the RRF top_k pool size, see SearchTrace's own
        # docstring) with score=None, and no error occurred.
        assert body['trace']['reranked'] == 1
        assert body['trace']['rerank_error'] is False
        trace = body['trace']
        assert trace['top_k'] == settings.search_top_k
        assert trace['final_k'] == settings.search_final_k
        assert trace['returned'] == len(body['results'])
        assert trace['rrf_k'] == settings.rrf_k
        assert trace['rerank_requested'] is True
        assert trace['rerank_provider'] is None
        assert trace['rerank_model'] is None
        assert trace['embedding_model'] == settings.embedding_model
        assert hit['rank'] == 1
        assert hit['chunk_index'] == 0
        assert hit['char_count'] == 20
    finally:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
        db.close()


# --- reranking: settings.rerank_provider == 'fake' end-to-end -------------------


def test_search_with_fake_reranker_reorders_and_trims_to_final_k(monkeypatch):
    """Three chunks, deliberately constructed so RRF fusion and FakeReranker
    (settings.rerank_provider == 'fake', app/services/reranker.py) disagree
    on their order:

    - `chunk_vector`: its embedding is set to the query's OWN embedding
      (cosine similarity 1.0, guaranteed vector-leg rank 1), but its text
      shares only 2 of the query's 3 words -- a middling fulltext score.
    - `chunk_fulltext`: its embedding is the query embedding's exact
      NEGATION (cosine similarity -1.0, the worst possible -- guaranteed
      last place in the vector leg), but its text shares all 3 of the
      query's words -- the best possible fulltext score.
    - `chunk_noise`: an unrelated embedding (whatever FakeEmbeddingProvider
      produces for unrelated text -- provably neither exactly 1.0 nor
      exactly -1.0, so it always lands strictly between the other two in
      the vector leg) and zero textual overlap with the query at all, so
      fulltext_search() excludes it outright.

    Both `chunk_vector` and `chunk_fulltext` are therefore present in BOTH
    legs (`chunk_noise` only in the vector leg), which makes RRF fusion rank
    `chunk_vector` first (vector rank 1 + fulltext rank 2 beats vector rank
    3 + fulltext rank 1 -- see rrf_fuse()'s own module -- because being
    ahead in one leg by two ranks outweighs being ahead in the other by one).
    FakeReranker, in contrast, only ever looks at each candidate's raw
    query/text token overlap -- 3 shared words beats 2 -- and ranks
    `chunk_fulltext` first. This is what proves the API's final response
    order actually reflects the reranker's own scores, not just the RRF
    order search() computed before reranking ran.

    `final_k=2` additionally drops `chunk_noise` (never fulltext-matched,
    so it has no way to compete with either of the other two once a real
    reranker -- as opposed to the RRF-order-preserving Noop default --
    is scoring every candidate) from the final response, proving
    `final_k` trims by REranked order, not by the pre-rerank RRF order.
    """
    monkeypatch.setattr(settings, 'rerank_provider', 'fake')
    monkeypatch.setattr(settings, 'rerank_model', 'some-api-model')

    db = TestingSessionLocal()
    try:
        # No candidates -> the reranker is never invoked, so the trace names none.
        resp = client.post('/api/v1/search', json={'query': 'nichts'}, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()['trace']['rerank_provider'] is None

        query = 'produkt information sofort'
        provider = FakeEmbeddingProvider()
        query_vec = provider.embed_query(query)

        doc = make_document(status=DocumentStatus.INDEXED)
        db.add(doc)
        db.flush()

        chunk_vector = make_chunk(
            doc, chunk_index=0, text='Das Produkt Information ist bereits erhältlich.',
            embedding=query_vec, embedding_model=settings.embedding_model, meta={'team': doc.team},
        )
        chunk_fulltext = make_chunk(
            doc, chunk_index=1, text='Produkt Information sofort lieferbar.',
            embedding=[-x for x in query_vec], embedding_model=settings.embedding_model, meta={'team': doc.team},
        )
        chunk_noise = make_chunk(
            doc, chunk_index=2, text='Der Kaffee in der Küche ist heute leider alle.',
            embedding=provider.embed_query('ein völlig anderes Thema ohne jeden Bezug'),
            embedding_model=settings.embedding_model, meta={'team': doc.team},
        )
        db.add_all([chunk_vector, chunk_fulltext, chunk_noise])
        db.commit()
        for chunk in (chunk_vector, chunk_fulltext, chunk_noise):
            db.refresh(chunk)

        resp = client.post(
            '/api/v1/search',
            json={'query': query, 'top_k': 3, 'final_k': 2},
            headers=AUTH_HEADERS,
        )
        assert resp.status_code == 200
        body = resp.json()

        # FakeReranker order (by raw query/text token overlap: 3 > 2),
        # trimmed to final_k=2 -- chunk_noise (0 overlap) never makes it in,
        # even though RRF fusion would have ranked chunk_vector first.
        assert [r['chunk_id'] for r in body['results']] == [chunk_fulltext.id, chunk_vector.id]
        assert [r['scores']['rerank'] for r in body['results']] == [3.0, 2.0]
        assert body['trace']['reranked'] == 3
        assert body['trace']['rerank_error'] is False
        assert [r['rank'] for r in body['results']] == [1, 2]
        assert body['trace']['rerank_provider'] == 'fake'
        # rerank_model is only used (and reported) by the 'api' provider.
        assert body['trace']['rerank_model'] is None
        assert body['trace']['rerank_requested'] is True
        assert body['trace']['final_k'] == 2
        assert body['trace']['returned'] == 2

        # A bot that switches reranking off keeps the RRF order, unscored.
        resp = client.post(
            '/api/v1/search',
            json={'query': query, 'top_k': 3, 'final_k': 2, 'rerank': False},
            headers=AUTH_HEADERS,
        )
        assert resp.status_code == 200
        unranked = resp.json()['results']
        assert [r['scores']['rerank'] for r in unranked] == [None, None]
        assert resp.json()['trace']['rerank_requested'] is False
        assert resp.json()['trace']['rerank_provider'] is None
        assert [r['chunk_id'] for r in unranked] != [chunk_fulltext.id, chunk_vector.id]
    finally:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
        db.close()


# --- reranking: a provider failure falls back to RRF order, never a 5xx ---------


def test_search_falls_back_to_rrf_order_when_reranker_fails(monkeypatch):
    """settings.rerank_provider == 'api' (HttpReranker), with httpx.post
    mocked to return a persistent 500 -- HttpReranker exhausts its retries
    and raises RerankError (see tests/test_reranker.py for that behaviour in
    isolation). The search request must still succeed (200), returning the
    untouched RRF order with every `scores.rerank` at `None` -- exactly the
    same shape a NoopReranker would have produced -- plus
    `trace.rerank_error = True` so a caller/operator can tell the difference
    from "no reranker configured" (see SearchTrace's own docstring). A
    reranker outage must never fail the whole search request.
    """
    monkeypatch.setattr(settings, 'rerank_provider', 'api')
    monkeypatch.setattr(settings, 'rerank_base_url', 'https://rerank.example.com')
    monkeypatch.setattr(settings, 'rerank_api_key', 'sk-test')
    monkeypatch.setattr('app.services.reranker.time.sleep', lambda seconds: None)

    class _AlwaysFailsResponse:
        status_code = 500
        text = 'internal error'

    db = TestingSessionLocal()
    try:
        provider = FakeEmbeddingProvider()
        text = 'Der Drucker im dritten Stock hat keine Tinte mehr.'

        doc = make_document(status=DocumentStatus.INDEXED)
        db.add(doc)
        db.flush()
        chunk = make_chunk(
            doc, chunk_index=0, text=text, embedding=provider.embed_query(text),
            embedding_model=settings.embedding_model, meta={'team': doc.team},
        )
        db.add(chunk)
        db.commit()
        db.refresh(chunk)

        with patch('app.services.reranker.post_json_within', return_value=_AlwaysFailsResponse()):
            resp = client.post('/api/v1/search', json={'query': text}, headers=AUTH_HEADERS)

        assert resp.status_code == 200
        body = resp.json()

        chunk_ids = [r['chunk_id'] for r in body['results']]
        assert chunk.id in chunk_ids
        assert all(r['scores']['rerank'] is None for r in body['results'])
        assert body['trace']['rerank_error'] is True
        assert body['trace']['reranked'] == len(body['results'])
    finally:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
        db.close()


def test_search_answers_from_the_fulltext_leg_when_the_query_embedding_fails(monkeypatch):
    """An embedding-provider outage used to fail the whole search (500)
    although the fulltext leg could answer: it now costs only the vector
    leg, flagged as trace.embedding_error (like rerank_error)."""
    from app.services import embeddings as embeddings_module
    from app.services.embeddings import EmbeddingProviderError

    class _DownProvider:
        def embed_query(self, text):
            raise EmbeddingProviderError('provider down')

    monkeypatch.setattr(embeddings_module, 'get_provider', lambda: _DownProvider())
    db = TestingSessionLocal()
    try:
        text = 'Der Drucker im dritten Stock hat keine Tinte mehr.'
        doc = make_document(status=DocumentStatus.INDEXED)
        db.add(doc)
        db.flush()
        chunk = make_chunk(
            doc, text=text, embedding=FakeEmbeddingProvider().embed_query(text),
            embedding_model=settings.embedding_model, meta={'team': doc.team},
        )
        db.add(chunk)
        db.commit()

        resp = client.post('/api/v1/search', json={'query': 'Drucker Tinte'}, headers=AUTH_HEADERS)

        assert resp.status_code == 200
        body = resp.json()
        assert [r['chunk_id'] for r in body['results']] == [chunk.id]
        assert body['results'][0]['scores']['vector'] is None
        assert body['trace']['embedding_error'] is True
        assert body['trace']['vector_candidates'] == 0
        assert body['trace']['vector_backend'] is None
    finally:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
        db.close()


def test_non_positive_top_k_and_final_k_are_rejected():
    # Regression: negative limits used to slip past the final_k > top_k
    # guard and turn into silently wrong slices on the SQLite fallback.
    for body in (
        {'query': 'x', 'top_k': -1, 'final_k': -1},
        {'query': 'x', 'top_k': 0},
        {'query': 'x', 'final_k': 0},
    ):
        resp = client.post('/api/v1/search', json=body, headers=AUTH_HEADERS)
        assert resp.status_code == 422, body


# --- result metadata ---------------------------------------------------------------


def test_search_result_carries_document_and_chunk_metadata():
    db = TestingSessionLocal()
    try:
        text = 'Rückgabefrist beträgt dreißig Tage.'
        doc = make_document(
            status=DocumentStatus.INDEXED,
            frontmatter={'source': 'x.pdf', 'title': 'Rückgabe-Richtlinie', 'document_type': 'policy', 'language': 'en'},
            tags=['retoure', 'policy'],
            quality_grade='A',
            document_version=3,
        )
        db.add(doc)
        db.flush()
        chunk = make_chunk(
            doc, chunk_index=4, text=text, char_count=len(text), heading_path=['Richtlinie', 'Fristen'],
            embedding=FakeEmbeddingProvider().embed_query(text), embedding_model=settings.embedding_model,
            meta={'team': doc.team, 'language': 'de', 'space': 'SUP', 'confluence_path': ['Home', 'Retouren']},
        )
        db.add(chunk)
        db.commit()

        resp = client.post('/api/v1/search', json={'query': text}, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        hit = resp.json()['results'][0]
        assert hit['rank'] == 1
        assert hit['chunk_index'] == 4
        assert hit['char_count'] == len(text)
        assert hit['heading_path'] == ['Richtlinie', 'Fristen']
        assert hit['document_version'] == 3
        assert hit['title'] == 'Rückgabe-Richtlinie'
        assert hit['document_type'] == 'policy'
        # chunk meta wins over the document frontmatter
        assert hit['language'] == 'de'
        assert hit['tags'] == ['retoure', 'policy']
        assert hit['quality_grade'] == 'A'
        assert hit['space'] == 'SUP'
        assert hit['confluence_path'] == ['Home', 'Retouren']
    finally:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
        db.close()


# --- request budgets --------------------------------------------------


def test_oversized_body_is_413_before_auth():
    from app.main import MAX_REQUEST_BODY_BYTES

    body = b'{"query": "' + b'x' * MAX_REQUEST_BODY_BYTES + b'"}'
    # Declared Content-Length: refused up front, even without a token.
    resp = client.post('/api/v1/search', content=body, headers={'Content-Type': 'application/json'})
    assert resp.status_code == 413
    assert resp.json() == {'detail': 'Request body too large'}

    # Chunked body without Content-Length: counted while it is read.
    def chunks():
        for start in range(0, len(body), 64 * 1024):
            yield body[start:start + 64 * 1024]

    resp = client.post('/api/v1/search', content=chunks(), headers={**AUTH_HEADERS, 'Content-Type': 'application/json'})
    assert resp.status_code == 413
    assert resp.json() == {'detail': 'Request body too large'}


def test_query_and_scope_lists_are_length_capped():
    from app.schemas.search import MAX_LIST_ITEMS, MAX_QUERY_CHARS, SearchRequest

    too_long = {'query': 'x' * (MAX_QUERY_CHARS + 1)}
    too_many = [f'space-{i}' for i in range(MAX_LIST_ITEMS + 1)]
    for body in (
        too_long,
        {'query': 'hello', 'allowed_collections': too_many},
        {'query': 'hello', 'allowed_teams': too_many},
        {'query': 'hello', 'filters': {'document_ids': too_many}},
        {'query': 'hello', 'filters': {'tags': too_many}},
    ):
        assert client.post('/api/v1/search', json=body, headers=AUTH_HEADERS).status_code == 422
    for body in (too_long, {'query': 'hello', 'allowed_collections': too_many}):
        resp = client.post('/api/v1/memory', json={'allowed_collections': [], **body}, headers=RUNTIME_HEADERS)
        assert resp.status_code == 422
    assert client.post(
        '/api/v1/passage', json={'document_id': 'x', 'chunk_id': 1, 'allowed_teams': too_many}, headers=AUTH_HEADERS
    ).status_code == 422

    # The maximum itself is still a valid request.
    SearchRequest(query='x' * MAX_QUERY_CHARS, allowed_collections=too_many[:MAX_LIST_ITEMS])


def test_postgres_engine_sets_statement_timeout_sqlite_does_not():
    from app.core.db import STATEMENT_TIMEOUT_MS, _engine_kwargs

    kwargs = _engine_kwargs('postgresql+psycopg://reader@db/weave_knowledge')
    assert kwargs['connect_args'] == {
        # Nor does it plan a repeated statement without its values.
        'options': f'-c statement_timeout={STATEMENT_TIMEOUT_MS}', 'prepare_threshold': None,
    }
    assert 'connect_args' not in _engine_kwargs('sqlite:///./x.db')


@pytest.mark.parametrize('url', ['sqlite://', 'postgresql+psycopg://reader@db/weave_knowledge'])
def test_a_database_error_does_not_repeat_the_question(url):
    from app.core.db import _engine_kwargs

    hidden = _engine_kwargs(url)['hide_parameters']
    with create_engine('sqlite://', hide_parameters=hidden).connect() as connection:
        with pytest.raises(OperationalError) as error:
            connection.execute(text('SELECT 1 FROM nowhere WHERE x = :q'), {'q': 'Kundennummer 4711'})
    assert 'nowhere' in str(error.value) and 'Kundennummer' not in str(error.value)


# --- result assembly ---------------------------------------------------


@pytest.mark.parametrize('bad_source', [1, ['x.pdf'], {'name': 'x.pdf'}, ''])
def test_non_string_source_in_chunk_meta_does_not_fail_the_search(bad_source):
    """Editable frontmatter can put any YAML type into `source`; Knowledge
    copies it into chunks.meta unchanged. It used to reach SearchResult.source
    (str | None) unchecked and turn every search hitting the chunk into 500."""
    db = TestingSessionLocal()
    try:
        text = 'Kundennummer 4711 steht oben rechts.'
        doc = make_document(status=DocumentStatus.INDEXED)
        db.add(doc)
        db.flush()
        db.add(make_chunk(
            doc, text=text, embedding=FakeEmbeddingProvider().embed_query(text),
            embedding_model=settings.embedding_model, meta={'team': doc.team, 'source': bad_source},
        ))
        db.commit()

        resp = client.post('/api/v1/search', json={'query': text}, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()['results'][0]['source'] is None
    finally:
        _cleanup()
