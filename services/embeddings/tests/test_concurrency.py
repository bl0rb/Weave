"""EMBEDDINGS_MAX_CONCURRENT_REQUESTS / EMBEDDINGS_QUEUE_TIMEOUT_SECONDS
enforcement (2026-09-22 OOM incident): at most N encodes run at once, and a
request that can't get a slot within the queue timeout gets a 503 with
Retry-After rather than piling up behind an already-saturated encoder.

Uses `with TestClient(app) as test_client:` (like test_startup.py), not the
bare module-level `client` from conftest -- concurrency across real OS
threads needs the requests to share a single event loop (the portal that
context entry sets up), which the bare client's per-call portal doesn't
give: asyncio.Semaphore is bound to whichever loop first acquires it, so a
fresh loop per request would make it useless as a cross-request bound,
exactly like the real single-loop uvicorn process this guards. The real
`build_embedder` is monkeypatched (like test_startup.py) to hand back our
slow fake directly, so entering the context never touches the network.
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

import app.main as main_module
from app.core.config import settings
from app.services.encoder import EncodeResult
from tests.conftest import AUTH_HEADERS, FAKE_MODEL_NAME, reset_encoder_state


class _SlowFakeEmbedder:
    """Deterministic fake whose encode() sleeps and tracks peak concurrency
    -- safe to sleep here since encode() runs inside run_in_threadpool's
    worker thread, never the event loop."""

    model_name = FAKE_MODEL_NAME
    dimension = 8
    threads = 1

    def __init__(self, delay: float) -> None:
        self.delay = delay
        # Per input_type override (the query lane tests make a query fast and
        # a passage batch slow).
        self.delays: dict[str, float] = {}
        # Set on entering encode(), per input_type: tests wait for these
        # instead of guessing with sleeps which request holds a slot.
        self.started = {'passage': threading.Event(), 'query': threading.Event()}
        self._lock = threading.Lock()
        self._current = 0
        self.peak_concurrency = 0

    def encode(self, texts: list[str], *, input_type: str) -> EncodeResult:
        with self._lock:
            self._current += 1
            self.peak_concurrency = max(self.peak_concurrency, self._current)
        if input_type in self.started:
            self.started[input_type].set()
        try:
            time.sleep(self.delays.get(input_type, self.delay))
            return EncodeResult(vectors=[[0.0] * self.dimension for _ in texts], token_counts=[1 for _ in texts])
        finally:
            with self._lock:
                self._current -= 1


def _post(test_client: TestClient):
    return test_client.post('/v1/embeddings', headers=AUTH_HEADERS, json={'model': FAKE_MODEL_NAME, 'input': ['a']})


def _run_with_slow_embedder(monkeypatch, delay: float) -> tuple[TestClient, _SlowFakeEmbedder]:
    """Boots the app with a monkeypatched build_embedder so lifespan's
    background loader installs our slow fake instead of downloading the
    real model, then waits for it to go warm."""
    reset_encoder_state()
    monkeypatch.setattr(main_module, '_encode_semaphore', None)  # force a limiter bound to this test's own loop
    monkeypatch.setattr(main_module, '_query_semaphore', None)
    fake = _SlowFakeEmbedder(delay)
    monkeypatch.setattr(main_module.encoder_module, 'build_embedder', lambda settings: fake)

    test_client = TestClient(main_module.app)
    test_client.__enter__()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not test_client.get('/health').json()['warm']:
        time.sleep(0.02)
    return test_client, fake


def test_concurrent_requests_never_overlap_encoder_beyond_limit(monkeypatch):
    monkeypatch.setattr(settings, 'embeddings_max_concurrent_requests', 2)
    monkeypatch.setattr(settings, 'embeddings_queue_timeout_seconds', 10)
    test_client, fake = _run_with_slow_embedder(monkeypatch, delay=0.2)
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(lambda _: _post(test_client), range(4)))
    finally:
        test_client.__exit__(None, None, None)
        reset_encoder_state()

    assert all(resp.status_code == 200 for resp in responses)
    assert fake.peak_concurrency <= 2


def test_queue_timeout_returns_503_with_retry_after(monkeypatch):
    monkeypatch.setattr(settings, 'embeddings_max_concurrent_requests', 1)
    monkeypatch.setattr(settings, 'embeddings_queue_timeout_seconds', 0.05)
    test_client, _fake = _run_with_slow_embedder(monkeypatch, delay=0.5)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(_post, test_client) for _ in range(2)]
            responses = [future.result() for future in futures]
    finally:
        test_client.__exit__(None, None, None)
        reset_encoder_state()

    statuses = sorted(resp.status_code for resp in responses)
    assert statuses == [200, 503]
    overflow = next(resp for resp in responses if resp.status_code == 503)
    assert overflow.headers.get('Retry-After') == '5'
    assert 'embeddings busy' in overflow.json()['detail']


def test_health_stays_responsive_while_encoder_is_busy(monkeypatch):
    monkeypatch.setattr(settings, 'embeddings_max_concurrent_requests', 1)
    monkeypatch.setattr(settings, 'embeddings_queue_timeout_seconds', 10)
    test_client, _fake = _run_with_slow_embedder(monkeypatch, delay=0.3)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_post, test_client)
            time.sleep(0.05)  # let the busy request grab the only slot
            health_resp = test_client.get('/health')
            future.result()
    finally:
        test_client.__exit__(None, None, None)
        reset_encoder_state()

    assert health_resp.status_code == 200


# --- reserved query lane (P3-17) ---------------------------------------------


def _post_typed(test_client: TestClient, input_type: str | None, count: int = 1):
    body = {'model': FAKE_MODEL_NAME, 'input': ['q'] * count}
    if input_type is not None:
        body['input_type'] = input_type
    started = time.monotonic()
    resp = test_client.post('/v1/embeddings', headers=AUTH_HEADERS, json=body)
    return resp, time.monotonic() - started


def _lane_client(monkeypatch, *, passage_delay=0.6, query_delay=0.05, query_timeout=1.0, lane=1):
    monkeypatch.setattr(settings, 'embeddings_max_concurrent_requests', 1)
    monkeypatch.setattr(settings, 'embeddings_queue_timeout_seconds', 10)
    monkeypatch.setattr(settings, 'embeddings_query_max_concurrent', lane)
    monkeypatch.setattr(settings, 'embeddings_query_lane_max_inputs', 8)
    monkeypatch.setattr(settings, 'embeddings_query_queue_timeout_seconds', query_timeout)
    test_client, fake = _run_with_slow_embedder(monkeypatch, delay=passage_delay)
    fake.delays = {'passage': passage_delay, 'query': query_delay}
    return test_client, fake


def _while_passage_runs(test_client, fake, call):
    """Start a slow passage batch (holding the one shared slot), then run
    `call` while it is still encoding."""
    with ThreadPoolExecutor(max_workers=4) as pool:
        passage = pool.submit(_post_typed, test_client, 'passage', 32)
        assert fake.started['passage'].wait(5)
        result = call(pool)
        passage_resp, _ = passage.result()
    return passage_resp, result


def test_query_lane_is_served_while_a_passage_batch_holds_the_shared_slot(monkeypatch):
    test_client, fake = _lane_client(monkeypatch)
    try:
        passage_resp, (query_resp, query_seconds) = _while_passage_runs(
            test_client, fake, lambda pool: _post_typed(test_client, 'query', 8),
        )
    finally:
        test_client.__exit__(None, None, None)
        reset_encoder_state()

    assert passage_resp.status_code == 200
    assert query_resp.status_code == 200
    # Did not wait for the passage batch (0.6 s): the query ran beside it.
    assert query_seconds < 0.35
    assert fake.peak_concurrency == 2


def test_large_query_batch_and_disabled_lane_use_the_shared_queue(monkeypatch):
    test_client, fake = _lane_client(monkeypatch)
    try:
        _, (large_resp, large_seconds) = _while_passage_runs(
            test_client, fake, lambda pool: _post_typed(test_client, 'query', 9),
        )
    finally:
        test_client.__exit__(None, None, None)
        reset_encoder_state()
    assert large_resp.status_code == 200
    assert large_seconds >= 0.35  # queued behind the passage batch
    assert fake.peak_concurrency == 1

    test_client, fake = _lane_client(monkeypatch, lane=0)
    try:
        _, (query_resp, query_seconds) = _while_passage_runs(
            test_client, fake, lambda pool: _post_typed(test_client, 'query', 1),
        )
    finally:
        test_client.__exit__(None, None, None)
        reset_encoder_state()
    assert query_resp.status_code == 200
    assert query_seconds >= 0.35
    assert fake.peak_concurrency == 1


def test_query_lane_times_out_with_503_after_its_own_short_wait(monkeypatch):
    test_client, fake = _lane_client(monkeypatch, query_delay=0.6, query_timeout=0.1)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(_post_typed, test_client, 'query', 1)
            assert fake.started['query'].wait(5)
            second_resp, second_seconds = _post_typed(test_client, 'query', 1)
            first_resp, _ = first.result()
    finally:
        test_client.__exit__(None, None, None)
        reset_encoder_state()

    assert first_resp.status_code == 200
    assert second_resp.status_code == 503
    assert second_resp.headers.get('Retry-After') == '1'
    # Its own short wait, not the shared queue's 10 s.
    assert second_seconds < 0.5


def test_missing_input_type_uses_shared_lane(monkeypatch):
    test_client, fake = _lane_client(monkeypatch)
    try:
        _, (resp, seconds) = _while_passage_runs(test_client, fake, lambda pool: _post_typed(test_client, None, 1))
    finally:
        test_client.__exit__(None, None, None)
        reset_encoder_state()

    assert resp.status_code == 200
    assert seconds >= 0.35
    assert fake.peak_concurrency == 1


def test_query_lane_settings_reject_values_that_would_break_it():
    import pytest
    from pydantic import ValidationError

    from app.core.config import Settings

    for field, value in (
        ('embeddings_query_queue_timeout_seconds', 0),
        ('embeddings_query_lane_max_inputs', 0),
        ('embeddings_query_max_concurrent', -1),
    ):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{field: value})
    assert Settings(_env_file=None, embeddings_query_max_concurrent=0).embeddings_query_max_concurrent == 0


# --- per-request timing (P4-03) ----------------------------------------------


def _server_timing(response) -> dict[str, float]:
    """`Server-Timing: queue;dur=1.2, encode;dur=30.0` -> {'queue': 1.2, ...}."""
    metrics = {}
    for part in response.headers['Server-Timing'].split(','):
        name, _, dur = part.strip().partition(';dur=')
        metrics[name] = float(dur)
    return metrics


def test_server_timing_reports_queue_and_encode(monkeypatch, caplog):
    monkeypatch.setattr(settings, 'embeddings_max_concurrent_requests', 1)
    monkeypatch.setattr(settings, 'embeddings_queue_timeout_seconds', 10)
    test_client, _fake = _run_with_slow_embedder(monkeypatch, delay=0.3)
    try:
        with caplog.at_level('INFO', logger='app.main'), ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(_post, test_client)
            _fake.started['passage'].wait(5)
            second = pool.submit(_post, test_client)  # waits behind the first for the one slot
            responses = [first.result(), second.result()]
    finally:
        test_client.__exit__(None, None, None)
        reset_encoder_state()

    assert [response.status_code for response in responses] == [200, 200]
    timings = [_server_timing(response) for response in responses]
    assert all(set(timing) == {'queue', 'encode'} for timing in timings)
    assert all(timing['encode'] >= 250 for timing in timings)
    # The second request queued behind the first one's encode; its encode
    # time does not include that wait.
    assert timings[0]['queue'] < 100 <= timings[1]['queue']
    assert abs(timings[0]['encode'] - timings[1]['encode']) < 150

    lines = [record.getMessage() for record in caplog.records if 'encode_ms=' in record.getMessage()]
    assert len(lines) == 2
    assert all(record.levelname == 'INFO' for record in caplog.records if 'encode_ms=' in record.getMessage())
    assert all('queue_ms=' in line and 'lane=shared' in line and 'inputs=1' in line for line in lines)


def test_query_lane_requests_are_logged_with_their_lane(monkeypatch, caplog):
    test_client, _fake = _lane_client(monkeypatch)
    try:
        with caplog.at_level('INFO', logger='app.main'):
            response, _elapsed = _post_typed(test_client, 'query')
    finally:
        test_client.__exit__(None, None, None)
        reset_encoder_state()

    assert response.status_code == 200
    assert set(_server_timing(response)) == {'queue', 'encode'}
    assert any('lane=query' in record.getMessage() and 'encode_ms=' in record.getMessage() for record in caplog.records)


def test_busy_rejection_logs_queue_wait(monkeypatch, caplog):
    monkeypatch.setattr(settings, 'embeddings_max_concurrent_requests', 1)
    monkeypatch.setattr(settings, 'embeddings_queue_timeout_seconds', 0.1)
    test_client, _fake = _run_with_slow_embedder(monkeypatch, delay=0.5)
    try:
        with caplog.at_level('INFO', logger='app.main'), ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(_post, test_client)
            _fake.started['passage'].wait(5)
            rejected = pool.submit(_post, test_client).result()
            first.result()
    finally:
        test_client.__exit__(None, None, None)
        reset_encoder_state()

    assert rejected.status_code == 503
    warnings = [record for record in caplog.records if record.levelname == 'WARNING' and 'queue_ms=' in record.getMessage()]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert 'busy' in message and 'lane=shared' in message
    queue_ms = float(message.split('queue_ms=')[1].split()[0])
    assert queue_ms >= 90
