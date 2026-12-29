"""Contract tests for POST /rerank against app.schemas.rerank's shape --
every field checked here is checked against the EXACT form Weave-
Retrieval's HttpReranker (backend/app/services/reranker.py in that repo)
sends and parses; see README.md for the full field-by-field trace.

reranker_model.score() is monkeypatched in every test below (the `client`
fixture from conftest.py only marks the model warm, never loads it) -- no
real model runs in this file. tests/test_rerank_content.py is the one file
that runs the actual ONNX reranker model.
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

import app.api.rerank as rerank_module
import app.main as main_module
from app.core.config import settings
from app.main import app
from app.services.model import reranker_model
from tests.conftest import AUTH_HEADERS

# --- response shape / sorting / top_n --------------------------------------

def test_health_reports_expected_fields(client):
    response = client.get('/health')
    assert response.status_code == 200
    assert set(response.json().keys()) == {'status', 'model', 'threads', 'warm', 'max_documents', 'version'}


def test_health_and_ready_report_the_image_version(client, monkeypatch):
    # Weave-Ingest's admin system status compares this across components.
    monkeypatch.delenv('WEAVE_VERSION', raising=False)
    assert client.get('/health').json()['version'] is None
    assert client.get('/ready').json() == {'status': 'ready', 'version': None}

    monkeypatch.setenv('WEAVE_VERSION', '0.7.39')
    assert client.get('/health').json()['version'] == '0.7.39'
    assert client.get('/ready').json() == {'status': 'ready', 'version': '0.7.39'}


def test_ready_reports_the_image_version_while_loading(monkeypatch):
    monkeypatch.setenv('WEAVE_VERSION', '0.7.39')
    monkeypatch.setattr(reranker_model, 'load_error', None)
    was_warm = reranker_model.warm
    reranker_model._ready.clear()
    try:
        response = TestClient(app).get('/ready')
    finally:
        if was_warm:
            reranker_model._ready.set()
    assert response.status_code == 503
    assert response.json() == {'status': 'starting', 'version': '0.7.39'}


def test_health_does_not_require_auth(client):
    # No Authorization header at all -- GET /health is exempt on purpose,
    # see app/main.py.
    response = client.get('/health')
    assert response.status_code == 200


def test_rerank_response_shape(client, monkeypatch):
    monkeypatch.setattr(reranker_model, 'score', lambda query, documents: [0.1, 0.9, 0.5])
    response = client.post(
        '/rerank',
        json={'model': 'BAAI/bge-reranker-v2-m3', 'query': 'q', 'documents': ['a', 'b', 'c']},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200
    body = response.json()
    assert set(body.keys()) == {'results'}
    for item in body['results']:
        assert set(item.keys()) == {'index', 'relevance_score'}


def test_rerank_sorts_descending_by_score(client, monkeypatch):
    monkeypatch.setattr(reranker_model, 'score', lambda query, documents: [0.1, 0.9, 0.5])
    response = client.post('/rerank', json={'query': 'q', 'documents': ['a', 'b', 'c']}, headers=AUTH_HEADERS)
    body = response.json()
    assert [r['index'] for r in body['results']] == [1, 2, 0]
    assert [r['relevance_score'] for r in body['results']] == [0.9, 0.5, 0.1]


def test_rerank_respects_top_n(client, monkeypatch):
    monkeypatch.setattr(reranker_model, 'score', lambda query, documents: [0.1, 0.9, 0.5])
    response = client.post(
        '/rerank', json={'query': 'q', 'documents': ['a', 'b', 'c'], 'top_n': 2}, headers=AUTH_HEADERS
    )
    body = response.json()
    assert len(body['results']) == 2
    assert [r['index'] for r in body['results']] == [1, 2]


def test_rerank_default_top_n_returns_every_document(client, monkeypatch):
    # HttpReranker (Weave-Retrieval) always sends top_n=len(documents)
    # explicitly and requires exactly that many results back -- but a
    # direct Cohere-style caller may omit top_n entirely, which must
    # behave the same way (rank ALL documents, drop none).
    monkeypatch.setattr(reranker_model, 'score', lambda query, documents: [0.1, 0.9, 0.5, 0.2])
    response = client.post('/rerank', json={'query': 'q', 'documents': ['a', 'b', 'c', 'd']}, headers=AUTH_HEADERS)
    assert len(response.json()['results']) == 4


def test_rerank_top_n_larger_than_documents_is_clamped(client, monkeypatch):
    monkeypatch.setattr(reranker_model, 'score', lambda query, documents: [0.3, 0.7])
    response = client.post(
        '/rerank', json={'query': 'q', 'documents': ['a', 'b'], 'top_n': 50}, headers=AUTH_HEADERS
    )
    assert response.status_code == 200
    assert len(response.json()['results']) == 2


def test_rerank_unknown_model_field_is_logged_not_rejected(client, monkeypatch, caplog):
    monkeypatch.setattr(reranker_model, 'score', lambda query, documents: [0.5])
    with caplog.at_level('WARNING', logger='app.api.rerank'):
        response = client.post(
            '/rerank', json={'model': 'some-other-model', 'query': 'q', 'documents': ['a']}, headers=AUTH_HEADERS
        )
    assert response.status_code == 200
    assert any('some-other-model' in record.getMessage() for record in caplog.records)


# --- guardrails -------------------------------------------------------------

def test_rerank_over_max_documents_returns_413(client, monkeypatch):
    monkeypatch.setattr(settings, 'reranker_max_documents', 5)
    monkeypatch.setattr(reranker_model, 'score', lambda query, documents: [0.0] * len(documents))
    response = client.post('/rerank', json={'query': 'q', 'documents': ['x'] * 6}, headers=AUTH_HEADERS)
    assert response.status_code == 413


def test_rerank_at_max_documents_is_allowed(client, monkeypatch):
    monkeypatch.setattr(settings, 'reranker_max_documents', 5)
    monkeypatch.setattr(reranker_model, 'score', lambda query, documents: [0.0] * len(documents))
    response = client.post('/rerank', json={'query': 'q', 'documents': ['x'] * 5}, headers=AUTH_HEADERS)
    assert response.status_code == 200


def test_rerank_empty_documents_returns_422(client):
    response = client.post('/rerank', json={'query': 'q', 'documents': []}, headers=AUTH_HEADERS)
    assert response.status_code == 422


def test_rerank_empty_query_returns_422(client):
    response = client.post('/rerank', json={'query': '', 'documents': ['a']}, headers=AUTH_HEADERS)
    assert response.status_code == 422


def test_rerank_missing_documents_field_returns_422(client):
    response = client.post('/rerank', json={'query': 'q'}, headers=AUTH_HEADERS)
    assert response.status_code == 422


# --- auth ---------------------------------------------------------------

def test_rerank_missing_auth_header_returns_401(client):
    response = client.post('/rerank', json={'query': 'q', 'documents': ['a']})
    assert response.status_code == 401


def test_rerank_wrong_token_returns_401(client):
    response = client.post(
        '/rerank', json={'query': 'q', 'documents': ['a']}, headers={'Authorization': 'Bearer wrong'}
    )
    assert response.status_code == 401


def test_rerank_malformed_auth_header_returns_401(client):
    response = client.post(
        '/rerank', json={'query': 'q', 'documents': ['a']}, headers={'Authorization': 'test-token'}
    )
    assert response.status_code == 401


def test_rerank_unconfigured_token_returns_503(monkeypatch):
    # Deliberately does NOT use the `client` fixture -- that fixture sets a
    # token; this test needs the opposite (the fail-closed default with no
    # RERANKER_API_TOKEN configured at all), so it builds its own
    # TestClient directly.
    monkeypatch.setattr(settings, 'reranker_api_token', '')
    was_warm = reranker_model.warm
    reranker_model._ready.set()
    try:
        response = TestClient(app).post(
            '/rerank', json={'query': 'q', 'documents': ['a']}, headers=AUTH_HEADERS
        )
    finally:
        if not was_warm:
            reranker_model._ready.clear()
    assert response.status_code == 503


def test_rerank_unconfigured_token_takes_precedence_over_bad_auth_header(monkeypatch):
    # Even a request with NO Authorization header at all still gets the
    # "service unconfigured" 503, not a 401 -- 401 would wrongly suggest
    # that presenting SOME credential could ever succeed here.
    monkeypatch.setattr(settings, 'reranker_api_token', '')
    response = TestClient(app).post('/rerank', json={'query': 'q', 'documents': ['a']})
    assert response.status_code == 503


# --- model still loading --------------------------------------------------

def test_rerank_returns_503_while_model_still_loading(monkeypatch):
    # `warm` is a read-only property backed by `_ready` (a threading.Event)
    # -- clearing that event is how a test (or a real not-yet-loaded
    # process) makes `warm` false, since the property itself has no
    # setter to monkeypatch directly.
    monkeypatch.setattr(settings, 'reranker_api_token', 'test-token')
    was_warm = reranker_model.warm
    reranker_model._ready.clear()
    monkeypatch.setattr(reranker_model, 'wait_until_warm', lambda timeout: False)
    try:
        response = TestClient(app).post('/rerank', json={'query': 'q', 'documents': ['a']}, headers=AUTH_HEADERS)
    finally:
        if was_warm:
            reranker_model._ready.set()
    assert response.status_code == 503


def test_health_reports_warm_false_while_loading(monkeypatch):
    was_warm = reranker_model.warm
    reranker_model._ready.clear()
    try:
        response = TestClient(app).get('/health')
    finally:
        if was_warm:
            reranker_model._ready.set()
    assert response.json()['warm'] is False


def test_failed_model_load_reports_error_and_is_never_ready(monkeypatch):
    """A load() that raises on the loader thread is recorded and
    surfaced -- /health says "error" (still 200: liveness), /ready stays 503."""
    stop = threading.Event()

    def broken_load():
        stop.set()
        raise OSError('weights download failed')

    monkeypatch.setattr(reranker_model, 'load_error', None)
    monkeypatch.setattr(reranker_model, 'load', broken_load)
    monkeypatch.delenv('WEAVE_VERSION', raising=False)
    was_warm = reranker_model.warm
    reranker_model._ready.clear()
    try:
        main_module._load_model_in_background(stop)
        test_client = TestClient(app)
        health = test_client.get('/health')
        ready = test_client.get('/ready')
    finally:
        if was_warm:
            reranker_model._ready.set()

    assert reranker_model.load_error == 'weights download failed'
    assert health.status_code == 200 and health.json()['status'] == 'error'
    assert ready.status_code == 503 and ready.json() == {'status': 'error', 'version': None}


def test_model_load_is_retried_with_a_growing_pause_until_it_succeeds(monkeypatch):
    outcomes = [OSError('hub unreachable'), OSError('hub still unreachable'), None]
    pauses, errors_while_waiting = [], []

    def flaky_load():
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome
        reranker_model._ready.set()

    class _Stop(threading.Event):
        def wait(self, timeout=None):
            pauses.append(timeout)
            errors_while_waiting.append(reranker_model.load_error)
            return False

    monkeypatch.setattr(reranker_model, 'load_error', None)
    monkeypatch.setattr(reranker_model, 'load', flaky_load)
    was_warm = reranker_model.warm
    reranker_model._ready.clear()
    try:
        main_module._load_model_in_background(_Stop())
        health = TestClient(app).get('/health').json()
    finally:
        if not was_warm:
            reranker_model._ready.clear()

    assert errors_while_waiting == ['hub unreachable', 'hub still unreachable']
    assert pauses == [10.0, 20.0]
    assert health['status'] == 'ok' and health['warm'] is True


def test_ready_is_503_while_loading_and_200_once_warm():
    was_warm = reranker_model.warm
    reranker_model._ready.clear()
    try:
        test_client = TestClient(app)
        loading_ready, loading_health = test_client.get('/ready'), test_client.get('/health')
        reranker_model._ready.set()
        warm_ready, warm_health = test_client.get('/ready'), test_client.get('/health')
    finally:
        if not was_warm:
            reranker_model._ready.clear()

    assert loading_ready.status_code == 503 and loading_health.json()['status'] == 'starting'
    assert warm_ready.status_code == 200 and warm_health.json()['status'] == 'ok'


# --- concurrency bound -----------------------------------------


def test_concurrent_reranks_are_serialized_and_overflow_gets_503_retry_after(monkeypatch):
    """At most one scoring at a time; a request that cannot get the slot
    within the queue wait gets 503 + Retry-After instead of piling up.
    `with TestClient(app)` gives all requests one event loop, like uvicorn."""
    monkeypatch.setattr(settings, 'reranker_api_token', 'test-token')
    monkeypatch.setattr(rerank_module, '_rerank_semaphore', None)
    monkeypatch.setattr(settings, 'reranker_queue_wait_seconds', 0.05)
    # Lifespan starts the loader thread: never touch the real model here.
    monkeypatch.setattr(reranker_model, 'load', reranker_model._ready.set)
    lock, current, peak = threading.Lock(), [0], [0]

    def slow_score(query, documents):
        with lock:
            current[0] += 1
            peak[0] = max(peak[0], current[0])
        try:
            time.sleep(0.5)
            return [0.5 for _ in documents]
        finally:
            with lock:
                current[0] -= 1

    monkeypatch.setattr(reranker_model, 'score', slow_score)
    was_warm = reranker_model.warm
    try:
        with TestClient(app) as test_client, ThreadPoolExecutor(max_workers=2) as pool:
            assert reranker_model.wait_until_warm(timeout=5)
            futures = [
                pool.submit(test_client.post, '/rerank', json={'query': 'q', 'documents': ['a']}, headers=AUTH_HEADERS)
                for _ in range(2)
            ]
            responses = [future.result() for future in futures]
    finally:
        if not was_warm:
            reranker_model._ready.clear()

    assert sorted(response.status_code for response in responses) == [200, 503]
    overflow = next(response for response in responses if response.status_code == 503)
    assert overflow.headers.get('Retry-After') == '5'
    assert overflow.json()['detail'] == 'reranker busy'
    assert peak[0] == 1


def test_default_queue_wait_leaves_retrievals_retry_window():
    """Weave-Retrieval's HttpReranker has 3.5 s for the whole call and
    retries a 503 once after 0.2 s, if at least 1.0 s is left for it
    (services/retrieval/backend/app/services/reranker.py). A busy first
    attempt must answer early enough for that retry; one slot by default."""
    from app.core.config import Settings

    defaults = Settings(_env_file=None)
    retrieval_budget, retry_backoff, min_attempt = 3.5, 0.2, 1.0
    assert defaults.reranker_queue_wait_seconds + retry_backoff + min_attempt <= retrieval_budget
    assert defaults.reranker_max_concurrent == 1


def test_expired_request_is_not_scored(monkeypatch, caplog):
    """A request that got the slot only after its caller's wait is spent
    (here: a slow model warm-up) frees it again at once with 503 instead of
    scoring for nobody."""
    caplog.set_level('INFO', logger='app.api.rerank')
    monkeypatch.setattr(settings, 'reranker_api_token', 'test-token')
    monkeypatch.setattr(settings, 'reranker_queue_wait_seconds', 0.05)
    monkeypatch.setattr(rerank_module, '_rerank_semaphore', None)
    monkeypatch.setattr(rerank_module, '_SCORING_RESERVE_SECONDS', 0.05)
    scored = []
    monkeypatch.setattr(reranker_model, 'score', lambda query, documents: scored.append(query) or [0.5])

    def slow_warm(timeout):
        time.sleep(0.3)
        return True

    was_warm = reranker_model.warm
    reranker_model._ready.clear()
    monkeypatch.setattr(reranker_model, 'wait_until_warm', slow_warm)
    try:
        test_client = TestClient(app)
        response = test_client.post('/rerank', json={'query': 'q', 'documents': ['a']}, headers=AUTH_HEADERS)
    finally:
        if was_warm:
            reranker_model._ready.set()

    assert response.status_code == 503
    assert response.headers.get('Retry-After') == '5'
    assert scored == []
    expired = [record.getMessage() for record in caplog.records if 'not scored' in record.getMessage()]
    assert len(expired) == 1 and 'queue_ms=' in expired[0]
    # The slot was released: the next request (model warm now) is scored.
    reranker_model._ready.set()
    try:
        assert test_client.post('/rerank', json={'query': 'q2', 'documents': ['a']}, headers=AUTH_HEADERS).status_code == 200
    finally:
        if not was_warm:
            reranker_model._ready.clear()
    assert scored == ['q2']


def test_a_request_whose_caller_has_gone_is_not_scored(monkeypatch):
    """Weave-Retrieval closes the connection when a search's `timeout_ms` is
    over. Over a real server: the TestClient never disconnects."""
    monkeypatch.setattr(settings, 'reranker_api_token', 'test-token')
    monkeypatch.setattr(rerank_module, '_rerank_semaphore', None)
    monkeypatch.setattr(reranker_model, 'load', reranker_model._ready.set)
    scoring, release, scored = threading.Event(), threading.Event(), []

    def score(query, documents):
        scored.append(query)
        scoring.set()
        release.wait(timeout=5)
        return [0.5 for _ in documents]

    monkeypatch.setattr(reranker_model, 'score', score)
    was_warm = reranker_model.warm
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=0, log_level='warning'))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        url = f'http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/rerank'

        def rerank(query, timeout=5.0):
            return httpx.post(url, json={'query': query, 'documents': ['a']}, headers=AUTH_HEADERS, timeout=timeout)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(rerank, 'first')
            assert scoring.wait(timeout=5)
            with pytest.raises(httpx.ReadTimeout):
                rerank('gave up in the queue', timeout=0.2)
            waiting = pool.submit(rerank, 'still waiting')
            time.sleep(0.2)
            release.set()
            assert (first.result().status_code, waiting.result().status_code) == (200, 200)
    finally:
        release.set()
        server.should_exit = True
        thread.join(timeout=5)
        if not was_warm:
            reranker_model._ready.clear()
    assert scored == ['first', 'still waiting']


# --- per-request timing ----------------------------------------------


def _server_timing(response) -> dict[str, float]:
    """`Server-Timing: queue;dur=0.1, score;dur=20.0` -> {'queue': 0.1, ...}."""
    metrics = {}
    for part in response.headers['Server-Timing'].split(','):
        name, _, dur = part.strip().partition(';dur=')
        metrics[name] = float(dur)
    return metrics


def test_rerank_server_timing_header(client, monkeypatch, caplog):
    def slow_score(query, documents):
        time.sleep(0.1)
        return [0.5 for _ in documents]

    monkeypatch.setattr(rerank_module, '_rerank_semaphore', None)
    monkeypatch.setattr(reranker_model, 'score', slow_score)
    with caplog.at_level('INFO', logger='app.api.rerank'):
        response = client.post('/rerank', json={'query': 'q', 'documents': ['a', 'b']}, headers=AUTH_HEADERS)

    assert response.status_code == 200
    timing = _server_timing(response)
    assert set(timing) == {'queue', 'score'}
    assert timing['score'] >= 90
    assert 0 <= timing['queue'] < 90
    lines = [record for record in caplog.records if 'score_ms=' in record.getMessage()]
    assert len(lines) == 1
    assert lines[0].levelname == 'INFO'
    assert 'queue_ms=' in lines[0].getMessage() and 'documents=2' in lines[0].getMessage()


def test_rerank_queue_wait_excludes_the_model_warm_wait(monkeypatch):
    """queue_ms is the wait for the scoring slot; time spent waiting for a
    still-loading model before that is not queueing."""
    monkeypatch.setattr(settings, 'reranker_api_token', 'test-token')
    monkeypatch.setattr(rerank_module, '_rerank_semaphore', None)
    monkeypatch.setattr(reranker_model, 'score', lambda query, documents: [0.5])

    def slow_warm(timeout):
        time.sleep(0.2)
        return True

    was_warm = reranker_model.warm
    reranker_model._ready.clear()
    monkeypatch.setattr(reranker_model, 'wait_until_warm', slow_warm)
    try:
        response = TestClient(app).post('/rerank', json={'query': 'q', 'documents': ['a']}, headers=AUTH_HEADERS)
    finally:
        if was_warm:
            reranker_model._ready.set()

    assert response.status_code == 200
    assert _server_timing(response)['queue'] < 100


def test_rerank_score_ms_excludes_the_queue_wait(monkeypatch):
    """Two requests for the one slot: the second waits for the first one's
    scoring, and that wait is queue_ms, not score_ms."""
    monkeypatch.setattr(settings, 'reranker_api_token', 'test-token')
    monkeypatch.setattr(rerank_module, '_rerank_semaphore', None)
    monkeypatch.setattr(reranker_model, 'load', reranker_model._ready.set)
    started = threading.Event()

    def slow_score(query, documents):
        started.set()
        time.sleep(0.3)
        return [0.5 for _ in documents]

    monkeypatch.setattr(reranker_model, 'score', slow_score)
    was_warm = reranker_model.warm
    try:
        with TestClient(app) as test_client, ThreadPoolExecutor(max_workers=2) as pool:
            assert reranker_model.wait_until_warm(timeout=5)
            first = pool.submit(test_client.post, '/rerank', json={'query': 'q', 'documents': ['a']}, headers=AUTH_HEADERS)
            assert started.wait(5)
            second = test_client.post('/rerank', json={'query': 'q', 'documents': ['a']}, headers=AUTH_HEADERS)
            responses = [first.result(), second]
    finally:
        if not was_warm:
            reranker_model._ready.clear()

    assert [response.status_code for response in responses] == [200, 200]
    timings = [_server_timing(response) for response in responses]
    assert timings[0]['queue'] < 100 <= timings[1]['queue']
    assert abs(timings[0]['score'] - timings[1]['score']) < 150


def test_rerank_busy_rejection_logs_queue_wait(monkeypatch, caplog):
    monkeypatch.setattr(settings, 'reranker_api_token', 'test-token')
    monkeypatch.setattr(rerank_module, '_rerank_semaphore', None)
    monkeypatch.setattr(settings, 'reranker_queue_wait_seconds', 0.1)
    monkeypatch.setattr(reranker_model, 'load', reranker_model._ready.set)
    started = threading.Event()

    def slow_score(query, documents):
        started.set()
        time.sleep(0.5)
        return [0.5 for _ in documents]

    monkeypatch.setattr(reranker_model, 'score', slow_score)
    was_warm = reranker_model.warm
    try:
        with caplog.at_level('INFO', logger='app.api.rerank'), TestClient(app) as test_client, \
                ThreadPoolExecutor(max_workers=2) as pool:
            assert reranker_model.wait_until_warm(timeout=5)
            first = pool.submit(test_client.post, '/rerank', json={'query': 'q', 'documents': ['a']}, headers=AUTH_HEADERS)
            assert started.wait(5)
            rejected = test_client.post('/rerank', json={'query': 'q', 'documents': ['a']}, headers=AUTH_HEADERS)
            first.result()
    finally:
        if not was_warm:
            reranker_model._ready.clear()

    assert rejected.status_code == 503
    warnings = [record for record in caplog.records if record.levelname == 'WARNING' and 'queue_ms=' in record.getMessage()]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert 'busy' in message
    assert float(message.split('queue_ms=')[1].split()[0]) >= 90


def test_bearer_comparison_is_constant_time():
    # Regression: a plain `!=` short-circuits at the first differing byte,
    # leaking through response latency how much of a guess was correct.
    import inspect

    from app.api import deps

    source = inspect.getsource(deps.require_service_token)
    assert 'compare_digest' in source
    # Ignore comment lines: the comment above the check explains the very
    # `!=` pattern being avoided, so a naive substring search finds it there.
    code = '\n'.join(
        line for line in source.splitlines() if not line.lstrip().startswith('#')
    )
    assert '!=' not in code


# --- request budgets ---------------------------------------------

def _raw_post(path, headers):
    """One request straight through the ASGI stack with a receive() that
    fails the test if anything reads the body -- proves a declared
    oversized body is refused before any route, auth or JSON parsing."""
    import asyncio

    sent = []

    async def receive():
        raise AssertionError('body must not be read')

    async def send(message):
        sent.append(message)

    scope = {
        'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'POST',
        'scheme': 'http', 'path': path, 'raw_path': path.encode(), 'query_string': b'',
        'headers': headers, 'client': ('test', 1), 'server': ('test', 80),
    }
    asyncio.run(app(scope, receive, send))
    return sent


def test_declared_oversized_body_without_auth_is_413_before_reading():
    sent = _raw_post(
        '/rerank', [(b'content-type', b'application/json'), (b'content-length', str(50 * 1024 * 1024).encode())]
    )
    assert sent[0]['status'] == 413
    assert sent[1]['body'] == b'{"detail":"Request body too large"}'


def test_chunked_oversized_body_without_auth_is_413(client):
    from app.core.body_limit import MAX_REQUEST_BODY_BYTES

    def _chunks():
        for _ in range(MAX_REQUEST_BODY_BYTES // (1024 * 1024) + 1):
            yield b' ' * (1024 * 1024)

    response = client.post('/rerank', content=_chunks(), headers={'content-type': 'application/json'})
    assert 'content-length' not in response.request.headers
    assert response.status_code == 413
    assert response.json() == {'detail': 'Request body too large'}


def test_body_limit_fits_max_documents_of_real_chunks():
    # Weave-Knowledge's default chunk_max_chars is 3 000; worst-case JSON
    # escaping is 6 bytes (\uXXXX) per char.
    from app.core.body_limit import MAX_REQUEST_BODY_BYTES

    assert MAX_REQUEST_BODY_BYTES >= (settings.reranker_max_documents + 1) * 3_000 * 6 + 1024


def test_rerank_overlong_query_returns_422(client, monkeypatch):
    monkeypatch.setattr(reranker_model, 'score', lambda query, documents: [0.5])
    response = client.post('/rerank', json={'query': 'x' * 64_001, 'documents': ['a']}, headers=AUTH_HEADERS)
    assert response.status_code == 422


def test_rerank_overlong_document_returns_422(client, monkeypatch):
    monkeypatch.setattr(reranker_model, 'score', lambda query, documents: [0.5, 0.5])
    response = client.post(
        '/rerank', json={'query': 'q', 'documents': ['a', 'x' * 64_001]}, headers=AUTH_HEADERS
    )
    assert response.status_code == 422


def test_rerank_texts_at_the_length_limit_are_accepted(client, monkeypatch):
    monkeypatch.setattr(reranker_model, 'score', lambda query, documents: [0.5])
    response = client.post(
        '/rerank', json={'query': 'x' * 64_000, 'documents': ['y' * 64_000]}, headers=AUTH_HEADERS
    )
    assert response.status_code == 200


def test_api_docs_are_not_served(client):
    # Internal service: Swagger UI, ReDoc and the OpenAPI schema are off.
    for path in ('/docs', '/redoc', '/openapi.json'):
        assert client.get(path).status_code == 404, path


# --- Hugging Face revision pinning -----------------------------------------


def _download_revisions(monkeypatch):
    """Run RerankerModel.load() up to (not including) tokenizer loading and
    return the `revision` each hf_hub_download call received."""
    import huggingface_hub
    import tokenizers

    from app.services.model import RerankerModel

    calls = []

    def _fake_download(**kwargs):
        calls.append(kwargs)
        return '/nonexistent'

    class _Stop(Exception):
        pass

    def _stop(path):
        raise _Stop

    monkeypatch.setattr(huggingface_hub, 'hf_hub_download', _fake_download)
    monkeypatch.setattr(tokenizers.Tokenizer, 'from_file', _stop)
    with pytest.raises(_Stop):
        RerankerModel().load()
    assert [call['filename'] for call in calls] == ['tokenizer.json', settings.reranker_onnx_file]
    return [call['revision'] for call in calls]


def test_default_model_is_pinned_to_its_commit_sha(monkeypatch):
    from app.core.config import DEFAULT_RERANKER_MODEL, DEFAULT_RERANKER_MODEL_REVISION

    monkeypatch.setattr(settings, 'reranker_model', DEFAULT_RERANKER_MODEL)
    monkeypatch.setattr(settings, 'reranker_model_revision', '')
    assert _download_revisions(monkeypatch) == [DEFAULT_RERANKER_MODEL_REVISION] * 2
    assert len(DEFAULT_RERANKER_MODEL_REVISION) == 40


def test_overridden_model_does_not_inherit_the_default_sha(monkeypatch):
    monkeypatch.setattr(settings, 'reranker_model', 'onnx-community/bge-reranker-v2-m3-ONNX')
    monkeypatch.setattr(settings, 'reranker_model_revision', '')
    assert _download_revisions(monkeypatch) == [None, None]


def test_explicit_revision_wins(monkeypatch):
    monkeypatch.setattr(settings, 'reranker_model', 'onnx-community/bge-reranker-v2-m3-ONNX')
    monkeypatch.setattr(settings, 'reranker_model_revision', 'abc123')
    assert _download_revisions(monkeypatch) == ['abc123', 'abc123']
