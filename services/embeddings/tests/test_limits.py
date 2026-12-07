"""EMBEDDINGS_MAX_INPUTS enforcement: exceeding it is a 413 (a size limit
on the request), not a 400/422 (a malformed request)."""

from app.core.config import settings
from tests.conftest import AUTH_HEADERS, FAKE_MODEL_NAME, client, install_fake_embedder


def test_input_within_limit_succeeds(monkeypatch):
    monkeypatch.setattr(settings, 'embeddings_max_inputs', 3)
    install_fake_embedder()
    resp = client.post('/v1/embeddings', headers=AUTH_HEADERS, json={'model': FAKE_MODEL_NAME, 'input': ['a', 'b', 'c']})
    assert resp.status_code == 200


def test_input_exceeding_limit_returns_413(monkeypatch):
    monkeypatch.setattr(settings, 'embeddings_max_inputs', 3)
    install_fake_embedder()
    resp = client.post(
        '/v1/embeddings', headers=AUTH_HEADERS, json={'model': FAKE_MODEL_NAME, 'input': ['a', 'b', 'c', 'd']}
    )
    assert resp.status_code == 413


def test_single_string_input_never_hits_the_list_limit(monkeypatch):
    monkeypatch.setattr(settings, 'embeddings_max_inputs', 1)
    install_fake_embedder()
    resp = client.post('/v1/embeddings', headers=AUTH_HEADERS, json={'model': FAKE_MODEL_NAME, 'input': 'a single string'})
    assert resp.status_code == 200


# --- request budgets ---------------------------------------------


def _raw_post(path, headers):
    """One request straight through the ASGI stack with a receive() that
    fails the test if anything reads the body -- proves a declared
    oversized body is refused before any route, auth or JSON parsing."""
    import asyncio

    from app.main import app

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
        '/v1/embeddings',
        [(b'content-type', b'application/json'), (b'content-length', str(50 * 1024 * 1024).encode())],
    )
    assert sent[0]['status'] == 413
    assert sent[1]['body'] == b'{"detail":"Request body too large"}'


def test_chunked_oversized_body_without_auth_is_413():
    from app.core.body_limit import MAX_REQUEST_BODY_BYTES

    def _chunks():
        for _ in range(MAX_REQUEST_BODY_BYTES // (1024 * 1024) + 1):
            yield b' ' * (1024 * 1024)

    resp = client.post('/v1/embeddings', content=_chunks(), headers={'content-type': 'application/json'})
    assert 'content-length' not in resp.request.headers
    assert resp.status_code == 413
    assert resp.json() == {'detail': 'Request body too large'}


def test_body_within_limit_still_reaches_auth():
    resp = client.post('/v1/embeddings', json={'model': FAKE_MODEL_NAME, 'input': 'a'})
    assert resp.status_code == 401


def test_body_limit_fits_a_full_batch_of_real_chunks():
    # Weave-Knowledge's default chunk_max_chars is 3 000; worst-case JSON
    # escaping is 6 bytes (\uXXXX) per char.
    from app.core.body_limit import MAX_REQUEST_BODY_BYTES

    assert MAX_REQUEST_BODY_BYTES >= settings.embeddings_max_inputs * 3_000 * 6 + 1024


def test_overlong_single_text_is_422():
    install_fake_embedder()
    resp = client.post('/v1/embeddings', headers=AUTH_HEADERS, json={'model': FAKE_MODEL_NAME, 'input': 'x' * 64_001})
    assert resp.status_code == 422


def test_overlong_list_item_is_422():
    install_fake_embedder()
    resp = client.post(
        '/v1/embeddings', headers=AUTH_HEADERS, json={'model': FAKE_MODEL_NAME, 'input': ['ok', 'x' * 64_001]}
    )
    assert resp.status_code == 422


def test_text_at_the_length_limit_is_accepted():
    install_fake_embedder()
    resp = client.post(
        '/v1/embeddings', headers=AUTH_HEADERS, json={'model': FAKE_MODEL_NAME, 'input': ['x' * 64_000]}
    )
    assert resp.status_code == 200
