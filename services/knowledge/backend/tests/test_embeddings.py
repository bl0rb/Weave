"""Tests for app.services.embeddings: FakeEmbeddingProvider,
OpenAICompatibleProvider (with httpx.post mocked -- no real HTTP calls),
get_provider(), and embed_chunks().
"""

import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import httpx
import pytest

from app.core.config import settings
from app.models.models import Chunk, Document
from app.services import embeddings as embeddings_module
from app.services.embeddings import (
    EmbeddingProviderError,
    FakeEmbeddingProvider,
    OpenAICompatibleProvider,
    embed_chunks,
    get_provider,
)
from tests.conftest import TestingSessionLocal


# --- FakeEmbeddingProvider ----------------------------------------------------

def test_fake_provider_is_deterministic():
    provider = FakeEmbeddingProvider()
    first = provider.embed_batch(['hello world'])[0]
    second = provider.embed_batch(['hello world'])[0]
    assert first == second
    # A fresh instance must agree too -- determinism comes from the text's
    # own sha256, not from any per-instance state.
    assert FakeEmbeddingProvider().embed_batch(['hello world'])[0] == first


def test_fake_provider_differs_by_text():
    provider = FakeEmbeddingProvider()
    vector_a, vector_b = provider.embed_batch(['text one', 'text two'])
    assert vector_a != vector_b


def test_fake_provider_vectors_are_normalized():
    provider = FakeEmbeddingProvider()
    for vector in provider.embed_batch(['a', 'bb', 'ccc']):
        norm = sum(component * component for component in vector) ** 0.5
        assert norm == pytest.approx(1.0, abs=1e-9)


def test_fake_provider_dimension_defaults_from_settings():
    provider = FakeEmbeddingProvider()
    assert provider.dimension == settings.embedding_dimension
    assert len(provider.embed_batch(['x'])[0]) == settings.embedding_dimension


def test_fake_provider_dimension_override():
    provider = FakeEmbeddingProvider(dimension=8)
    assert provider.dimension == 8
    assert len(provider.embed_batch(['x'])[0]) == 8


def test_fake_provider_model_name_defaults_to_settings():
    assert FakeEmbeddingProvider().model_name == settings.embedding_model


def test_fake_provider_model_name_override():
    assert FakeEmbeddingProvider(model_name='custom-fake').model_name == 'custom-fake'


def test_fake_provider_empty_batch():
    assert FakeEmbeddingProvider().embed_batch([]) == []


# --- OpenAICompatibleProvider --------------------------------------------------

class _FakeResponse:
    """Just enough of an httpx.Response to exercise the provider's own
    parsing -- status_code, .json(), .text, and (incident 2026-09-22) a
    Retry-After header for the embeddings service's own busy-503 response."""

    def __init__(
        self, status_code: int, json_data: dict | None = None, text: str = '', headers: dict | None = None,
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.text = text
        self.headers = headers or {}

    def json(self) -> dict:
        if self._json_data is None:
            raise ValueError('no json body on this fake response')
        return self._json_data


def _embeddings_payload(vectors_by_index: dict[int, list[float]]) -> dict:
    return {'data': [{'index': index, 'embedding': vector} for index, vector in vectors_by_index.items()]}


def _provider(**overrides) -> OpenAICompatibleProvider:
    defaults = dict(base_url='https://embed.example.com', api_key='sk-test', model='test-model')
    defaults.update(overrides)
    return OpenAICompatibleProvider(**defaults)


@pytest.fixture
def one_dimension(monkeypatch):
    monkeypatch.setattr(settings, 'embedding_dimension', 1)


def test_openai_provider_batches_at_batch_size(monkeypatch):
    monkeypatch.setattr(settings, 'embedding_dimension', 2)
    provider = _provider(batch_size=2)
    responses = [
        _FakeResponse(200, _embeddings_payload({0: [1.0, 0.0], 1: [0.0, 1.0]})),
        _FakeResponse(200, _embeddings_payload({0: [1.0, 1.0], 1: [2.0, 2.0]})),
        _FakeResponse(200, _embeddings_payload({0: [3.0, 3.0]})),
    ]

    with patch('app.services.embeddings.httpx.post', side_effect=responses) as mock_post:
        vectors = provider.embed_batch(['a', 'b', 'c', 'd', 'e'])

    assert vectors == [[1.0, 0.0], [0.0, 1.0], [1.0, 1.0], [2.0, 2.0], [3.0, 3.0]]
    assert mock_post.call_count == 3
    sent_inputs = [call.kwargs['json']['input'] for call in mock_post.call_args_list]
    assert sent_inputs == [['a', 'b'], ['c', 'd'], ['e']]
    assert mock_post.call_args_list[0].args[0] == 'https://embed.example.com/v1/embeddings'
    assert mock_post.call_args_list[0].kwargs['headers']['Authorization'] == 'Bearer sk-test'
    assert mock_post.call_args_list[0].kwargs['json']['model'] == 'test-model'


@pytest.mark.usefixtures('one_dimension')
def test_openai_provider_reorders_by_index_field():
    """The response's `data` array arrives out of order -- the provider must
    place each embedding at its `index`, not at its position in the array.
    """
    provider = _provider(batch_size=10)
    payload = {
        'data': [
            {'index': 2, 'embedding': [3.0]},
            {'index': 0, 'embedding': [1.0]},
            {'index': 1, 'embedding': [2.0]},
        ]
    }
    with patch('app.services.embeddings.httpx.post', return_value=_FakeResponse(200, payload)):
        vectors = provider.embed_batch(['a', 'b', 'c'])
    assert vectors == [[1.0], [2.0], [3.0]]


@pytest.mark.usefixtures('one_dimension')
def test_openai_provider_retries_429_then_succeeds(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr('app.services.embeddings.time.sleep', lambda seconds: sleeps.append(seconds))

    provider = _provider()
    responses = [_FakeResponse(429, text='rate limited'), _FakeResponse(200, _embeddings_payload({0: [9.0]}))]

    with patch('app.services.embeddings.httpx.post', side_effect=responses) as mock_post:
        vectors = provider.embed_batch(['only'])

    assert vectors == [[9.0]]
    assert mock_post.call_count == 2
    assert len(sleeps) == 1


@pytest.mark.usefixtures('one_dimension')
def test_openai_provider_retries_5xx_then_succeeds(monkeypatch):
    monkeypatch.setattr('app.services.embeddings.time.sleep', lambda seconds: None)
    provider = _provider()
    responses = [_FakeResponse(503, text='unavailable'), _FakeResponse(200, _embeddings_payload({0: [1.0]}))]

    with patch('app.services.embeddings.httpx.post', side_effect=responses) as mock_post:
        vectors = provider.embed_batch(['only'])

    assert vectors == [[1.0]]
    assert mock_post.call_count == 2


@pytest.mark.usefixtures('one_dimension')
def test_openai_provider_retries_transport_error_then_succeeds(monkeypatch):
    monkeypatch.setattr('app.services.embeddings.time.sleep', lambda seconds: None)
    provider = _provider()
    queue = [httpx.ConnectError('connection refused'), _FakeResponse(200, _embeddings_payload({0: [5.0]}))]

    def _side_effect(*args, **kwargs):
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    with patch('app.services.embeddings.httpx.post', side_effect=_side_effect) as mock_post:
        vectors = provider.embed_batch(['only'])

    assert vectors == [[5.0]]
    assert mock_post.call_count == 2


def test_openai_provider_400_raises_without_retry():
    provider = _provider()
    with patch('app.services.embeddings.httpx.post', return_value=_FakeResponse(400, text='bad request')) as mock_post:
        with pytest.raises(EmbeddingProviderError):
            provider.embed_batch(['only'])
    assert mock_post.call_count == 1


@pytest.mark.parametrize('vector, message', [
    ([1.0] * 1536, 'expected 384 dimensions, got 1536'),
    ([float('nan')] * 384, 'non-finite'),
    (['x'] * 384, 'non-numeric'),
])
def test_openai_provider_refuses_vectors_the_index_cannot_hold(monkeypatch, vector, message):
    monkeypatch.setattr(settings, 'embedding_dimension', 384)
    with patch(
        'app.services.embeddings.httpx.post', return_value=_FakeResponse(200, _embeddings_payload({0: vector})),
    ):
        with pytest.raises(EmbeddingProviderError, match=message) as raised:
            _provider().embed_batch(['only'])
    assert raised.value.transient is False


@pytest.mark.usefixtures('one_dimension')
def test_openai_provider_halves_a_batch_the_server_refuses_as_too_large():
    sent: list[int] = []

    def _limited(url, *, headers, json, timeout):
        sent.append(len(json['input']))
        if len(json['input']) > 2:
            return _FakeResponse(413, text='too many inputs')
        return _FakeResponse(200, _embeddings_payload({i: [float(text)] for i, text in enumerate(json['input'])}))

    with patch('app.services.embeddings.httpx.post', side_effect=_limited):
        vectors = _provider(batch_size=7).embed_batch([str(number) for number in range(7)])
    assert vectors == [[float(number)] for number in range(7)]
    assert sent == [7, 3, 1, 2, 4, 2, 2]


def test_openai_provider_413_for_a_single_text_is_a_non_transient_error():
    with patch('app.services.embeddings.httpx.post', return_value=_FakeResponse(413, text='too long')) as mock_post:
        with pytest.raises(EmbeddingProviderError, match='HTTP 413') as raised:
            _provider().embed_batch(['only'])
    assert mock_post.call_count == 1
    assert raised.value.transient is False


def test_openai_provider_401_raises_without_retry():
    provider = _provider()
    with patch('app.services.embeddings.httpx.post', return_value=_FakeResponse(401, text='bad api key')) as mock_post:
        with pytest.raises(EmbeddingProviderError):
            provider.embed_batch(['only'])
    assert mock_post.call_count == 1


def test_openai_provider_exhausts_retries_and_raises(monkeypatch):
    monkeypatch.setattr('app.services.embeddings.time.sleep', lambda seconds: None)
    provider = _provider(max_attempts=3)
    with patch('app.services.embeddings.httpx.post', return_value=_FakeResponse(429, text='still limited')) as mock_post:
        with pytest.raises(EmbeddingProviderError):
            provider.embed_batch(['only'])
    assert mock_post.call_count == 3


# --- Incident 2026-09-22: transient flag + busy-503 Retry-After -----------------

def test_openai_provider_exhausted_5xx_raises_transient_error(monkeypatch):
    """A 5xx that outlasts the quick in-process retries is worth a scheduled
    retry one layer up (app/workers/tasks.py's embedding-failure backoff
    table), not an immediate permanent failure."""
    monkeypatch.setattr('app.services.embeddings.time.sleep', lambda seconds: None)
    provider = _provider(max_attempts=2)
    with patch('app.services.embeddings.httpx.post', return_value=_FakeResponse(503, text='unavailable')):
        with pytest.raises(EmbeddingProviderError) as exc_info:
            provider.embed_batch(['only'])
    assert exc_info.value.transient is True


def test_openai_provider_exhausted_transport_error_raises_transient_error(monkeypatch):
    monkeypatch.setattr('app.services.embeddings.time.sleep', lambda seconds: None)
    provider = _provider(max_attempts=2)
    with patch('app.services.embeddings.httpx.post', side_effect=httpx.ConnectError('refused')):
        with pytest.raises(EmbeddingProviderError) as exc_info:
            provider.embed_batch(['only'])
    assert exc_info.value.transient is True


def test_openai_provider_400_raises_non_transient_error():
    """A non-retryable 4xx (bad request/config) is not worth a Celery-level
    scheduled retry either -- it would fail identically every time."""
    provider = _provider()
    with patch('app.services.embeddings.httpx.post', return_value=_FakeResponse(400, text='bad request')):
        with pytest.raises(EmbeddingProviderError) as exc_info:
            provider.embed_batch(['only'])
    assert exc_info.value.transient is False


@pytest.mark.usefixtures('one_dimension')
def test_openai_provider_honours_retry_after_header_on_busy_503(monkeypatch):
    """The embeddings service answers its own concurrency-gate busy state
    with `503` + `Retry-After: 5` -- honour it instead of the provider's own
    exponential backoff."""
    sleeps: list[float] = []
    monkeypatch.setattr('app.services.embeddings.time.sleep', lambda seconds: sleeps.append(seconds))
    provider = _provider()
    responses = [
        _FakeResponse(503, text='embeddings busy', headers={'retry-after': '5'}),
        _FakeResponse(200, _embeddings_payload({0: [1.0]})),
    ]
    with patch('app.services.embeddings.httpx.post', side_effect=responses):
        vectors = provider.embed_batch(['only'])
    assert vectors == [[1.0]]
    assert sleeps == [5.0]


@pytest.mark.usefixtures('one_dimension')
def test_openai_provider_falls_back_to_backoff_without_retry_after_header(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr('app.services.embeddings.time.sleep', lambda seconds: sleeps.append(seconds))
    provider = _provider()
    responses = [_FakeResponse(503, text='unavailable'), _FakeResponse(200, _embeddings_payload({0: [1.0]}))]
    with patch('app.services.embeddings.httpx.post', side_effect=responses):
        provider.embed_batch(['only'])
    assert sleeps == [embeddings_module._backoff_seconds(1)]


def test_get_provider_openai_threads_request_timeout_from_settings(monkeypatch):
    """Incident 2026-09-22: the client read timeout must comfortably exceed
    the embeddings service's own EMBEDDINGS_QUEUE_TIMEOUT_SECONDS (default
    90s), so it's threaded from settings rather than the class's own
    30s-tuned-for-tests default."""
    monkeypatch.setattr(settings, 'embedding_provider', 'openai')
    monkeypatch.setattr(settings, 'embedding_request_timeout_seconds', 180.0)
    provider = get_provider()
    assert provider._timeout == 180.0


def test_openai_provider_dimension_reads_settings(monkeypatch):
    monkeypatch.setattr(settings, 'embedding_dimension', 42)
    assert _provider().dimension == 42


@pytest.mark.usefixtures('one_dimension')
def test_openai_provider_sends_passage_input_type():
    """Indexing always embeds chunk text, never a search query -- see the
    module docstring above _embed_one_batch for why this rides along as its
    own field (input_type) rather than a second model name."""
    provider = _provider()
    with patch(
        'app.services.embeddings.httpx.post', return_value=_FakeResponse(200, _embeddings_payload({0: [1.0]}))
    ) as mock_post:
        provider.embed_batch(['only'])
    assert mock_post.call_args.kwargs['json']['input_type'] == 'passage'


@pytest.mark.usefixtures('one_dimension')
def test_openai_provider_model_name_identical_in_request_and_response_path():
    """The model name must never be renamed for the query/passage distinction
    -- input_type carries that instead (see _embed_one_batch's docstring).
    Same name goes out on the wire and comes back as provider.model_name,
    which is what embed_chunks() below persists onto the chunk/document."""
    provider = _provider(model='intfloat/multilingual-e5-small')
    with patch(
        'app.services.embeddings.httpx.post', return_value=_FakeResponse(200, _embeddings_payload({0: [1.0]}))
    ) as mock_post:
        provider.embed_batch(['only'])
    sent_model = mock_post.call_args.kwargs['json']['model']
    assert sent_model == 'intfloat/multilingual-e5-small'
    assert sent_model == provider.model_name


# --- get_provider() -------------------------------------------------------------

def test_get_provider_fake(monkeypatch):
    monkeypatch.setattr(settings, 'embedding_provider', 'fake')
    assert isinstance(get_provider(), FakeEmbeddingProvider)


def test_get_provider_openai(monkeypatch):
    monkeypatch.setattr(settings, 'embedding_provider', 'openai')
    assert isinstance(get_provider(), OpenAICompatibleProvider)


def test_get_provider_is_case_insensitive(monkeypatch):
    monkeypatch.setattr(settings, 'embedding_provider', 'OpenAI')
    assert isinstance(get_provider(), OpenAICompatibleProvider)


def test_get_provider_unknown_raises(monkeypatch):
    monkeypatch.setattr(settings, 'embedding_provider', 'bogus')
    with pytest.raises(ValueError):
        get_provider()


# --- control plane ---------------------------------------------------

_CONTROL_PLANE = {
    'embedding_provider': 'openai', 'embedding_base_url': 'https://emb.local', 'embedding_model': 'e5-large',
    'embedding_dimension': 1024, 'embedding_batch_size': 16, 'embedding_api_key': 'k-1',
    'rerank_provider': 'fake',
}


@pytest.fixture
def _cold_control_plane(monkeypatch):
    monkeypatch.setattr(settings, 'chat_config_base_url', 'https://ingest.local')
    monkeypatch.setattr(settings, 'weave_ingest_api_token', 'svc')
    monkeypatch.setattr(embeddings_module, '_control_plane_loaded', False)
    for name in ('embedding_provider', 'embedding_base_url', 'embedding_model', 'embedding_dimension',
                 'embedding_batch_size', 'embedding_api_key'):
        monkeypatch.setattr(settings, name, getattr(settings, name))
    monkeypatch.setattr(settings, 'embedding_provider', 'fake')
    monkeypatch.setattr(settings, 'embedding_model', 'fake-embed')


def _answer(status_code=200, body=None):
    return _FakeResponse(status_code, dict(_CONTROL_PLANE) if body is None else body)


@pytest.mark.parametrize('failure', [
    httpx.ConnectError('down'), _answer(503), _answer(200, {'embedding_provider': 'openai'}),
])
def test_cold_control_plane_failure_is_transient_and_logged(_cold_control_plane, caplog, failure):
    get = {'side_effect': failure} if isinstance(failure, Exception) else {'return_value': failure}
    with patch('app.services.embeddings.httpx.get', **get), pytest.raises(EmbeddingProviderError) as exc_info:
        get_provider()
    assert exc_info.value.transient is True
    assert settings.embedding_model == 'fake-embed'
    assert 'none loaded yet' in caplog.text


def test_control_plane_values_are_applied_and_kept_after_a_later_failure(_cold_control_plane, caplog):
    with patch('app.services.embeddings.httpx.get', return_value=_answer()):
        provider = get_provider()
    assert isinstance(provider, OpenAICompatibleProvider)
    applied = (settings.embedding_model, settings.embedding_dimension, settings.embedding_api_key)
    assert applied == ('e5-large', 1024, 'k-1')

    with patch('app.services.embeddings.httpx.get', side_effect=httpx.ConnectError('down')):
        assert isinstance(get_provider(), OpenAICompatibleProvider)
    assert settings.embedding_model == 'e5-large'
    assert 'keeping the last loaded values' in caplog.text


@pytest.mark.parametrize('field, value', [
    ('embedding_provider', 'bogus'), ('embedding_model', ''), ('embedding_dimension', '1024'),
    ('embedding_dimension', 0), ('embedding_batch_size', True), ('embedding_base_url', None),
    ('embedding_api_key', 42),
])
def test_invalid_control_plane_values_change_nothing(_cold_control_plane, field, value):
    body = {**_CONTROL_PLANE, field: value}
    with patch('app.services.embeddings.httpx.get', return_value=_answer(200, body)):
        assert embeddings_module.refresh_control_plane() is False
    assert (settings.embedding_provider, settings.embedding_model) == ('fake', 'fake-embed')


def test_control_plane_null_api_key_means_no_key(_cold_control_plane):
    answer = _answer(200, {**_CONTROL_PLANE, 'embedding_api_key': None})
    with patch('app.services.embeddings.httpx.get', return_value=answer):
        assert embeddings_module.refresh_control_plane() is True
    assert settings.embedding_api_key == ''


# --- embed_chunks() -------------------------------------------------------------

def _make_document(db, **overrides) -> Document:
    defaults = dict(
        source_job_id=str(uuid.uuid4()), lineage_id=str(uuid.uuid4()),
        content_sha256='f' * 64,
        engine='paddleocr',
        frontmatter={},
        tags=[],
        processed_at=datetime.now(timezone.utc),
    )
    defaults.update(overrides)
    document = Document(**defaults)
    db.add(document)
    db.commit()
    db.refresh(document)
    return document


def test_embed_chunks_writes_vectors_and_model_name():
    db = TestingSessionLocal()
    try:
        document = _make_document(db)
        chunk1 = Chunk(document_id=document.id, chunk_index=0, text='alpha', heading_path=[], char_count=5, meta={})
        chunk2 = Chunk(
            document_id=document.id, chunk_index=1, text='beta', heading_path=['Intro'], char_count=4, meta={}
        )
        db.add_all([chunk1, chunk2])
        db.commit()

        provider = FakeEmbeddingProvider()
        embed_chunks(db, document, [chunk1, chunk2], provider)
        db.commit()

        db.expire_all()
        refreshed_document = db.get(Document, document.id)
        assert refreshed_document.embedding_model == provider.model_name

        for chunk in (chunk1, chunk2):
            db.refresh(chunk)
            assert chunk.embedding is not None
            assert len(chunk.embedding) == provider.dimension
            assert chunk.embedding_model == provider.model_name
    finally:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
        db.close()


def test_embed_chunks_heading_path_changes_the_embedded_text():
    """Exercises the local _embedding_input fallback (app.services.enrichment
    doesn't exist in this checkout yet -- see embeddings.py's module
    docstring): two chunks with identical text but different heading_path
    must embed to different vectors, proving the heading breadcrumb is
    actually part of what gets embedded."""
    db = TestingSessionLocal()
    try:
        document = _make_document(db)
        with_heading = Chunk(
            document_id=document.id, chunk_index=0, text='same text',
            heading_path=['Section'], char_count=9, meta={},
        )
        without_heading = Chunk(
            document_id=document.id, chunk_index=1, text='same text',
            heading_path=[], char_count=9, meta={},
        )
        db.add_all([with_heading, without_heading])
        db.commit()

        embed_chunks(db, document, [with_heading, without_heading], FakeEmbeddingProvider())
        db.commit()

        assert with_heading.embedding != without_heading.embedding
    finally:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
        db.close()


def test_embed_chunks_empty_list_is_a_noop():
    db = TestingSessionLocal()
    try:
        document = _make_document(db)
        embed_chunks(db, document, [], FakeEmbeddingProvider())
        assert document.embedding_model is None
    finally:
        db.query(Document).delete()
        db.commit()
        db.close()


def test_embed_chunks_raises_on_provider_count_mismatch():
    class _BadProvider(FakeEmbeddingProvider):
        def embed_batch(self, texts):
            return super().embed_batch(texts)[:-1] if texts else []

    db = TestingSessionLocal()
    try:
        document = _make_document(db)
        chunk = Chunk(document_id=document.id, chunk_index=0, text='only', heading_path=[], char_count=4, meta={})
        db.add(chunk)
        db.commit()

        with pytest.raises(EmbeddingProviderError):
            embed_chunks(db, document, [chunk], _BadProvider())
    finally:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
        db.close()


@pytest.mark.usefixtures('one_dimension')
def test_embed_chunks_model_name_matches_request_sent_over_http():
    """End-to-end through embed_chunks(): the model name stored on the chunk
    and document must be exactly what was sent in the HTTP request's
    `model` field -- input_type is the only thing that varies with
    query-vs-passage, never the model name itself (see
    OpenAICompatibleProvider._embed_one_batch's docstring)."""
    db = TestingSessionLocal()
    try:
        document = _make_document(db)
        chunk = Chunk(document_id=document.id, chunk_index=0, text='only', heading_path=[], char_count=4, meta={})
        db.add(chunk)
        db.commit()

        provider = _provider(model='intfloat/multilingual-e5-small', batch_size=10)
        with patch(
            'app.services.embeddings.httpx.post',
            return_value=_FakeResponse(200, _embeddings_payload({0: [1.0]})),
        ) as mock_post:
            embed_chunks(db, document, [chunk], provider)
        db.commit()

        sent_model = mock_post.call_args.kwargs['json']['model']
        assert sent_model == 'intfloat/multilingual-e5-small'
        assert chunk.embedding_model == sent_model
        assert document.embedding_model == sent_model
    finally:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
        db.close()


def test_embedding_input_uses_heading_path_as_breadcrumb():
    """embed_chunks() calls _embedding_input(chunk, document.frontmatter) --
    this is app.services.enrichment.embedding_input in this checkout (that
    module now exists), which prefers a Confluence `confluence_path` over
    the chunk's own ATX heading_path, falling back to heading_path when
    there is none."""
    chunk = Chunk(document_id=uuid.uuid4(), chunk_index=0, text='body text', heading_path=['A', 'B'], char_count=9, meta={})
    assert embeddings_module._embedding_input(chunk, {}) == 'A > B\n\nbody text'

    chunk_no_heading = Chunk(
        document_id=uuid.uuid4(), chunk_index=0, text='body text', heading_path=[], char_count=9, meta={}
    )
    assert embeddings_module._embedding_input(chunk_no_heading, {}) == 'body text'

    chunk_with_confluence_path = Chunk(
        document_id=uuid.uuid4(), chunk_index=0, text='body text', heading_path=['Ignored'], char_count=9, meta={}
    )
    frontmatter = {'confluence_path': ['Space Root', 'Parent Page']}
    assert (
        embeddings_module._embedding_input(chunk_with_confluence_path, frontmatter)
        == 'Space Root > Parent Page\n\nbody text'
    )
