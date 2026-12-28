"""SearchRequest.timeout_ms: the answer comes in time, with what is there by
then. Measured in wall-clock time through the HTTP route, against real HTTP
servers that are too slow (`slow_provider` in conftest.py).

Postgres's own part (statement_timeout, the savepoint) has no SQLite
counterpart, so a slow leg is a patched function here."""

import threading
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from app.core.config import settings
from app.models.models import Chunk, Document, DocumentStatus
from app.schemas.memory import MemoryRequest
from app.schemas.search import SearchRequest
from app.services import embeddings, memory, vector_index
from app.services import search as search_service
from app.services.reranker import RerankCandidate
from tests.conftest import AUTH_HEADERS, TEST_DB, TestingSessionLocal, client, make_chunk, make_document

# Scheduling and the TestClient itself; far below every delay used here.
_TOLERANCE_SECONDS = 0.15
_QUERY = 'Kundennummer angeben'
_TEXTS = ('Bitte die Kundennummer angeben.', 'Kundennummer angeben, dann den Namen angeben.', 'Kaffee ist alle.')


@pytest.fixture(autouse=True)
def corpus():
    db = TestingSessionLocal()
    provider = embeddings.FakeEmbeddingProvider()
    for text in _TEXTS:
        document = make_document(status=DocumentStatus.INDEXED)
        db.add(document)
        db.flush()
        db.add(make_chunk(
            document, text=text, embedding=provider.embed_query(text), embedding_model=settings.embedding_model,
        ))
    db.commit()
    try:
        yield
    finally:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
        db.close()


@pytest.fixture
def blocked():
    """Blocks whoever calls it until the test is over, like a service that
    does not answer."""
    release = threading.Event()

    def wait(*args, **kwargs):
        release.wait(timeout=10)
        raise RuntimeError('released')

    yield wait
    release.set()


def _search(**fields):
    started = time.monotonic()
    response = client.post('/api/v1/search', json={'query': _QUERY, **fields}, headers=AUTH_HEADERS)
    elapsed = time.monotonic() - started
    assert response.status_code == 200
    return response.json(), elapsed


def _in_time(timeout_ms, **fields):
    body, elapsed = _search(timeout_ms=timeout_ms, **fields)
    assert elapsed < timeout_ms / 1000 + _TOLERANCE_SECONDS
    return body


def _visible(body):
    body['trace'].pop('timings_ms')
    return body


# --- the reranker ------------------------------------------------------------------


@pytest.fixture
def slow_reranker(slow_provider, monkeypatch):
    server, url, requests = slow_provider
    monkeypatch.setattr(settings, 'rerank_provider', 'api')
    monkeypatch.setattr(settings, 'rerank_base_url', url)
    monkeypatch.setattr(settings, 'rerank_api_key', 'test-key')
    return server, requests


@pytest.mark.parametrize('kind', ['drip', 'stall'])
def test_a_slow_reranker_costs_the_order_not_the_answer(slow_reranker, kind):
    server, requests = slow_reranker
    unranked, _ = _search(rerank=False)
    server.mode = kind

    body = _in_time(300)

    assert requests == ['/rerank']
    assert [hit['chunk_id'] for hit in body['results']] == [hit['chunk_id'] for hit in unranked['results']]
    assert body['results'] and all(hit['scores']['rerank'] is None for hit in body['results'])
    assert (body['trace']['timed_out'], body['trace']['rerank_error']) == (['rerank'], False)


def test_unrated_hits_never_pass_a_min_score_on_the_rerank_score(slow_reranker):
    slow_reranker[0].mode = 'stall'
    body = _in_time(300, min_score=0.0)
    assert body['results'] == []
    assert body['trace']['timed_out'] == ['rerank']
    assert body['trace']['filtered_below_min_score'] == body['trace']['reranked'] > 0

    assert _in_time(300, min_score=0.0, score_basis='rrf')['results']


def test_the_reranker_is_not_asked_when_it_could_not_answer_in_time(slow_reranker):
    _, requests = slow_reranker
    body = _in_time(100)
    assert body['results'] and body['trace']['timed_out'] == ['rerank']
    assert requests == []


def test_a_reranker_that_fails_in_time_is_still_an_error(monkeypatch):
    monkeypatch.setattr(settings, 'rerank_provider', 'api')
    monkeypatch.setattr(settings, 'rerank_base_url', 'http://127.0.0.1:1')
    monkeypatch.setattr(settings, 'rerank_api_key', 'test-key')
    trace = _in_time(1000)['trace']
    assert (trace['timed_out'], trace['rerank_error']) == ([], True)


def test_without_a_reranker_nothing_was_skipped():
    assert _in_time(100)['trace']['timed_out'] == []


# --- the embedding -----------------------------------------------------------------


@pytest.fixture
def slow_embedding(slow_provider, monkeypatch):
    server, url, requests = slow_provider
    server.mode = 'stall'
    monkeypatch.setattr(settings, 'embedding_provider', 'openai')
    monkeypatch.setattr(settings, 'embedding_base_url', url)
    monkeypatch.setattr(settings, 'embedding_api_key', 'test-key')
    return requests


@pytest.mark.parametrize('parallel', [True, False])
@pytest.mark.parametrize('mode', ['hybrid', 'semantic'])
def test_a_slow_embedding_leaves_the_fulltext_hits(slow_embedding, monkeypatch, mode, parallel):
    monkeypatch.setattr(settings, 'search_parallel_legs', parallel)
    body = _in_time(300, mode=mode)

    assert slow_embedding == ['/v1/embeddings']
    assert len(body['results']) == 2
    assert all(hit['scores']['rrf'] > 0 and hit['scores']['vector'] is None for hit in body['results'])
    assert (body['trace']['timed_out'], body['trace']['embedding_error']) == (['embedding'], False)


def test_a_short_deadline_starts_no_cooldown_for_the_other_callers(slow_embedding):
    _in_time(100)
    assert embeddings.query_vector_at_hand(_QUERY) is None
    _in_time(100)
    assert len(slow_embedding) == 2  # asked again, not skipped


def test_a_late_embedding_still_serves_the_next_request(monkeypatch):
    """The call nobody waited for fills the query cache."""
    real = embeddings.FakeEmbeddingProvider.embed_query
    calls = []

    def _slow(self, text):
        calls.append(text)
        time.sleep(0.3)
        return real(self, text)

    monkeypatch.setattr(embeddings.FakeEmbeddingProvider, 'embed_query', _slow)
    assert _in_time(100)['trace']['timed_out'] == ['embedding']
    time.sleep(0.4)
    assert _in_time(100)['trace']['timed_out'] == []
    assert len(calls) == 1


# --- the two legs ------------------------------------------------------------------


@pytest.fixture
def slow_fulltext(monkeypatch, blocked):
    started = threading.Event()
    real_vector = search_service.vector_search_traced

    def _stuck_leg(*args):
        started.set()
        blocked()

    def _vector_after_worker_start(*args):
        # A job no worker has started yet is run on the request session instead.
        started.wait(timeout=5)
        return real_vector(*args)

    monkeypatch.setattr(search_service, '_fulltext_leg_own_session', _stuck_leg)
    monkeypatch.setattr(search_service, 'vector_search_traced', _vector_after_worker_start)


@pytest.mark.parametrize('semantic_weight', [None, 0.0])
def test_a_slow_fulltext_leg_leaves_the_semantic_hits(slow_fulltext, semantic_weight):
    body = _in_time(200, semantic_weight=semantic_weight)
    assert body['results'] and all(hit['scores']['rrf'] > 0 for hit in body['results'])
    assert body['trace']['timed_out'] == ['fulltext']


def test_a_semantic_search_never_waits_for_the_fulltext_leg(slow_fulltext):
    body, elapsed = _search(timeout_ms=2000, mode='semantic')
    assert elapsed < 1
    assert body['results']
    assert body['trace']['timed_out'] == []
    assert (body['trace']['fulltext_candidates'], body['trace']['timings_ms']['fulltext_search']) == (0, 0.0)


@pytest.mark.parametrize('mode', ['hybrid', 'semantic'])
def test_nothing_in_time_is_an_empty_answer(slow_fulltext, slow_embedding, mode):
    body = _in_time(200, mode=mode)
    assert body['results'] == []
    assert body['trace']['timed_out'] == ['embedding', 'fulltext']


@pytest.mark.parametrize('parallel', [True, False])
@pytest.mark.parametrize('mode, hits', [('hybrid', 3), ('lexical', 0)])
def test_a_fulltext_query_ended_by_postgres_is_late_not_an_error(monkeypatch, mode, hits, parallel):
    def _canceled(*args):
        raise TimeoutError  # _statement_limit()

    monkeypatch.setattr(settings, 'search_parallel_legs', parallel)
    monkeypatch.setattr(search_service, 'fulltext_search', _canceled)
    body = _in_time(500, mode=mode)
    assert (len(body['results']), body['trace']['timed_out']) == (hits, ['fulltext'])


def test_a_slow_vector_index_is_left_out_without_cooldown_or_fallback(monkeypatch, blocked):
    monkeypatch.setattr(settings, 'vector_backend', 's3vectors')
    monkeypatch.setattr(settings, 's3vectors_bucket', 'bucket')
    monkeypatch.setattr(vector_index, '_query', blocked)
    monkeypatch.setattr(vector_index, '_cooldown_until', 0.0)
    monkeypatch.setattr(search_service, '_vector_search_db', lambda *args: pytest.fail('no time for the fallback'))

    body = _in_time(200)

    assert len(body['results']) == 2
    assert (body['trace']['timed_out'], body['trace']['vector_backend']) == (['vector'], None)
    assert vector_index._cooldown_until == 0.0


# --- calls left behind --------------------------------------------------------------


def test_calls_left_behind_by_one_stage_do_not_block_another(monkeypatch, blocked):
    """A full pool makes its own stage late, in time, and nothing piles up in
    its queue; the other stages keep their workers."""
    pool = search_service._stage_pools['embedding']
    stuck = [pool.submit(blocked) for _ in range(pool._max_workers + 5)]
    submitted = []
    real_wait = search_service._wait
    monkeypatch.setattr(
        search_service, '_wait', lambda future, deadline: submitted.append(future) or real_wait(future, deadline),
    )
    monkeypatch.setattr(settings, 'rerank_provider', 'fake')
    try:
        body = _in_time(200)
        assert body['trace']['timed_out'][0] == 'embedding'
        assert len(body['results']) == 2
        assert any(future.cancelled() for future in submitted)

        lexical = _in_time(300, mode='lexical')
        assert lexical['trace']['timed_out'] == []
        assert all(hit['scores']['rerank'] is not None for hit in lexical['results'])
    finally:
        for future in stuck:
            future.cancel()


@pytest.mark.parametrize('outage', [False, True])
def test_an_answer_that_needs_no_provider_needs_no_free_worker(monkeypatch, blocked, outage):
    if outage:
        embeddings._cooldown = (embeddings._provider_identity(), embeddings._now() + 10)
    else:
        _search()  # fills the cache
    pool = search_service._stage_pools['embedding']
    stuck = [pool.submit(blocked) for _ in range(pool._max_workers)]
    monkeypatch.setattr(settings, 'rerank_provider', 'fake')
    try:
        body = _in_time(300)
    finally:
        for future in stuck:
            future.cancel()
    assert (body['trace']['timed_out'], body['trace']['embedding_error']) == ([], outage)
    assert body['trace']['vector_candidates'] == (0 if outage else 3)
    assert all(hit['scores']['rerank'] is not None for hit in body['results'])


def test_parallel_requests_with_slow_services_are_all_in_time(slow_embedding, slow_reranker):
    """slow_provider answers neither: 20 callers at once, each in time."""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=20) as callers:
        bodies = list(callers.map(lambda _: _search(timeout_ms=400), range(20)))
    assert all(len(body['results']) == 2 for body, _ in bodies)
    assert max(elapsed for _, elapsed in bodies) < 0.4 + 2 * _TOLERANCE_SECONDS


# --- the database connection ---------------------------------------------------------


@pytest.fixture
def small_pool():
    """A pool of ONE connection, so whoever keeps it blocks everybody else."""
    engine = create_engine(TEST_DB, poolclass=QueuePool, pool_size=1, max_overflow=0, pool_timeout=5)
    yield engine
    engine.dispose()


@pytest.fixture
def held(monkeypatch, small_pool):
    """The connections checked out whenever another service is asked."""
    held = []

    class Reranker:
        def rerank(self, query: str, candidates: list[RerankCandidate]):
            held.append(('rerank', small_pool.pool.checkedout()))
            return [(candidate, 1.0) for candidate in candidates]

    def embed(text):
        time.sleep(0.2)  # meanwhile the fulltext leg of a request with a deadline runs
        held.append(('embedding', small_pool.pool.checkedout()))
        return embeddings.FakeEmbeddingProvider().embed_query(text)

    monkeypatch.setattr(settings, 'search_parallel_legs', False)  # as with an exhausted pool
    monkeypatch.setattr(search_service, 'get_reranker', lambda **_: Reranker())
    monkeypatch.setattr(search_service, 'embed_query', embed)
    monkeypatch.setattr(memory, 'embed_query', embed)
    return held


@pytest.mark.parametrize('timeout_ms', [None, 3000])
def test_a_search_holds_no_connection_while_it_waits_for_a_service(small_pool, held, timeout_ms):
    deadline = None if timeout_ms is None else time.monotonic() + timeout_ms / 1000
    request = SearchRequest(query=_QUERY, timeout_ms=timeout_ms)
    with Session(small_pool, expire_on_commit=False) as db:
        results, trace = search_service.search(db, request, deadline=deadline)
    assert (len(results), trace.timed_out) == (3, [])
    assert held == [('embedding', 0), ('rerank', 0)]


def test_a_memory_request_holds_no_connection_while_it_waits_for_a_service(small_pool, held):
    with Session(small_pool, expire_on_commit=False) as db:
        request = MemoryRequest(query=_QUERY, allowed_collections=['__none__'], include_chunks=True)
        response = memory.memory_search(db, request)
    assert len(response.search.results) == 3
    assert {service for service, _ in held} == {'embedding', 'rerank'}
    assert {connections for _, connections in held} == {0}


def test_no_statement_is_run_once_the_wait_for_a_connection_took_too_long(small_pool):
    other = small_pool.connect()
    threading.Timer(0.3, other.close).start()
    with Session(small_pool) as db, pytest.raises(TimeoutError):
        with search_service._statement_limit(db, time.monotonic() + 0.1):
            pytest.fail('nobody waits for this statement any longer')


# --- the control plane --------------------------------------------------------------


class _Central:
    status_code = 200

    def json(self):
        return {'search_top_k': 2}


@pytest.fixture
def central(monkeypatch):
    """Weave-Ingest's central settings; returns the delay of its answer."""
    delay = [0.0]

    def _get(*args, **kwargs):
        time.sleep(delay[0])
        return _Central()

    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest')
    monkeypatch.setattr(settings, 'ingest_api_token', 'token')
    monkeypatch.setattr(settings, 'search_top_k', 20)
    monkeypatch.setattr(search_service.httpx, 'get', _get)
    yield delay
    # The worker is done before monkeypatch restores `settings`.
    search_service._stage_pools['refresh'].submit(lambda: None).result(timeout=5)


def test_the_first_request_of_a_process_runs_with_the_central_settings(central):
    assert _in_time(1000)['trace']['top_k'] == 2


def test_a_slow_first_refresh_takes_at_most_half_the_time(central):
    central[0] = 0.5
    body = _in_time(200)
    assert (body['trace']['top_k'], len(body['results'])) == (20, 3)


def test_a_later_refresh_is_not_waited_for(central):
    search_service.refresh_control_plane()
    settings.search_top_k = 20
    search_service._last_refresh -= search_service._CONTROL_PLANE_REFRESH_SECONDS
    central[0] = 0.5
    body, elapsed = _search(timeout_ms=2000)
    assert elapsed < 0.4
    assert body['trace']['top_k'] == 20


# --- the field -----------------------------------------------------------------------


@pytest.mark.parametrize('mode', ['hybrid', 'semantic', 'lexical'])
@pytest.mark.parametrize('parallel', [True, False])
def test_with_enough_time_the_answer_is_the_same(monkeypatch, mode, parallel):
    monkeypatch.setattr(settings, 'search_parallel_legs', parallel)
    monkeypatch.setattr(settings, 'rerank_provider', 'fake')
    expected, _ = _search(mode=mode)
    body, _ = _search(mode=mode, timeout_ms=5000)
    assert _visible(body) == _visible(expected)
    assert body['trace']['timed_out'] == []


@pytest.mark.parametrize('timeout_ms', [0, -1, 10_001])
def test_timeout_ms_has_bounds(timeout_ms):
    response = client.post('/api/v1/search', json={'query': 'x', 'timeout_ms': timeout_ms}, headers=AUTH_HEADERS)
    assert response.status_code == 422
