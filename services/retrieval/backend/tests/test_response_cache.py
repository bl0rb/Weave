"""app/services/response_cache.py through the real POST /api/v1/search: what is
answered from memory, and above all what must not be."""

import time
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from app.core.config import settings
from app.core.db import get_db
from app.main import app
from app.models.models import Chunk, Collection, Document, DocumentStatus
from app.schemas.search import SearchRequest
from app.services import embeddings, response_cache
from app.services import search as search_service
from app.services.embeddings import EmbeddingProviderError, FakeEmbeddingProvider
from app.services.reranker import RerankError
from tests.conftest import AUTH_HEADERS, TestingSessionLocal, client, make_chunk, make_collection, make_document

_TEXT = 'Beitrag der Tierversicherung'
_NOW = datetime.now(timezone.utc)
# What the gateway always sends.
_REQUEST = {'query': _TEXT, 'allowed_collections': ['space'], 'cache': True}


@pytest.fixture
def db():
    session = TestingSessionLocal()
    session.add(make_collection(slug='space', classification='internal', synced_at=_NOW))
    session.commit()
    try:
        yield session
    finally:
        session.rollback()
        for model in (Chunk, Document, Collection):
            session.query(model).delete()
        session.commit()
        session.close()


def _add(db, name: str = 'doc', **fields) -> Document:
    document = make_document(
        source_job_id=name, status=DocumentStatus.INDEXED, **{'indexed_at': _NOW, 'collection_slug': 'space', **fields}
    )
    db.add(document)
    db.flush()
    db.add(make_chunk(
        document, text=_TEXT, embedding=FakeEmbeddingProvider().embed_query(_TEXT),
        embedding_model=settings.embedding_model,
    ))
    db.commit()
    return document


def _search(**fields) -> dict:
    response = client.post('/api/v1/search', json={**_REQUEST, **fields}, headers=AUTH_HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _cached(**fields) -> bool:
    return _search(**fields)['trace']['cached']


def _warm(**fields) -> dict:
    """A search that is in the cache now, which the second one proves."""
    first = _search(**fields)
    assert not first['trace']['cached']
    assert _cached(**fields)
    return first


def test_the_same_search_again_is_answered_from_memory(db, monkeypatch):
    _add(db)
    first = _search()
    monkeypatch.setattr('app.api.search.run_search', None)  # must not be called
    second = _search()
    assert second['results'] == first['results'] and len(first['results']) == 1
    assert second['trace'] == {
        **first['trace'], 'cached': True, 'timings_ms': dict.fromkeys(first['trace']['timings_ms'], 0.0),
    }
    assert _search() == second


def test_no_hits_are_an_answer_too(db):
    assert _warm()['results'] == []


def test_without_the_field_nothing_is_remembered_or_answered_from_memory(db):
    _add(db)
    assert not _cached(cache=False)
    assert not _cached()
    assert not _cached(cache=False)
    body = {name: value for name, value in _REQUEST.items() if name != 'cache'}
    trace = client.post('/api/v1/search', json=body, headers=AUTH_HEADERS).json()['trace']
    assert trace['cached'] is False


@pytest.mark.parametrize('changed', [
    {'query': 'Beitrag'}, {'allowed_collections': ['space', 'other']}, {'allowed_collections': []},
    {'allowed_collections': None}, {'allowed_teams': ['t']}, {'allowed_teams': []}, {'top_k': 3}, {'final_k': 2},
    {'rerank': False}, {'min_score': 0.01, 'score_basis': 'rrf'}, {'mode': 'semantic'}, {'mode': 'lexical'},
    {'semantic_weight': 0.4}, {'language': 'de'}, {'dedupe': 'document'}, {'max_chars_per_hit': 60}, {'snippet': True},
    {'filters': {'max_classification': 'internal'}}, {'filters': {'valid_at': '2026-01-01'}},
    {'filters': {'tags': ['x']}}, {'filters': {'document_ids': []}},
])
def test_a_request_that_differs_is_another_search(db, changed):
    _add(db)
    _warm()
    assert not _cached(**changed)


def test_another_time_limit_is_the_same_search(db):
    _add(db)
    _warm()
    assert _cached(timeout_ms=5000)


def test_an_answer_is_kept_for_a_few_seconds_only(db, monkeypatch):
    _add(db)
    now = [100.0]
    monkeypatch.setattr(response_cache, '_now', lambda: now[0])
    _warm()
    now[0] += response_cache._TTL_SECONDS
    assert not _cached()


def test_the_number_of_answers_is_bounded(db, monkeypatch):
    monkeypatch.setattr(response_cache, '_MAX_ENTRIES', 3)
    for number in range(6):
        _search(query=f'Frage {number}')
    assert len(response_cache._entries) == 3
    assert _cached(query='Frage 5') and not _cached(query='Frage 0')


# --- what ends it at once ---------------------------------------------------------


def test_a_released_a_replaced_and_a_withdrawn_document_end_it(db):
    first = _add(db)
    _warm()
    second = _add(db, 'second')
    assert {hit['source_job_id'] for hit in _search()['results']} == {'doc', 'second'}
    assert _cached()
    second.status = DocumentStatus.SUPERSEDED
    db.commit()
    assert {hit['source_job_id'] for hit in _search()['results']} == {'doc'}
    assert _cached()
    db.query(Chunk).filter_by(document_id=first.id).delete()
    db.delete(first)
    db.commit()
    assert _search()['results'] == []


def _silently(db, document: Document, **values) -> None:
    """Without a new `updated_at`, so that the index version does not show it."""
    db.query(Document).filter_by(id=document.id).update({**values, 'updated_at': document.updated_at})
    db.commit()


@pytest.mark.parametrize('values', [
    {'classification': 'confidential'}, {'classification': 'public'}, {'review_due_at': _NOW - timedelta(days=1)},
    {'review_due_at': _NOW + timedelta(days=1)}, {'last_reviewed_at': _NOW}, {'valid_from': _NOW},
    {'valid_until': _NOW + timedelta(days=9)},
])
def test_changed_metadata_of_a_hit_end_it(db, values):
    document = _add(db)
    _warm()
    _silently(db, document, **values)
    (hit,) = _search()['results']
    for name, value in values.items():
        assert hit[name] == value or datetime.fromisoformat(hit[name]) == value
    assert _cached()


def test_a_hit_the_filters_now_exclude_is_not_served(db):
    document = _add(db)
    filters = {'max_classification': 'internal'}
    _warm(filters=filters)
    _silently(db, document, classification='confidential')
    assert _search(filters=filters)['results'] == []


def test_a_document_moved_out_of_the_space_is_not_served(db):
    document = _add(db)
    _add(db, 'other', collection_slug='other')
    _warm()
    _silently(db, document, collection_slug='other')
    assert _search()['results'] == []


def test_a_space_classified_differently_ends_it(db):
    _add(db)
    filters = {'max_classification': 'public'}
    assert _warm(filters=filters)['results'] == []
    # As Weave-Knowledge's sync does it: the document is not touched.
    space = db.query(Collection).filter_by(slug='space').one()
    space.classification, space.synced_at = 'public', _NOW + timedelta(seconds=1)
    db.commit()
    assert len(_search(filters=filters)['results']) == 1
    space.classification = 'confidential'
    db.commit()
    assert _search(filters=filters)['results'] == []


def test_a_review_date_that_passes_ends_it(db, monkeypatch):
    _add(db, review_due_at=_NOW + timedelta(hours=1))
    assert _warm()['results'][0]['review_state'] == 'approved'

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(hours=2)

    monkeypatch.setattr(search_service, 'datetime', Later)
    assert _search()['results'][0]['review_state'] == 'review_due'


def _at(monkeypatch, *days: date) -> None:
    """The cache's clock: one day per look at it, the last one from then on."""
    left = list(days)

    class Clock:
        @staticmethod
        def now(tz=None):
            return datetime.combine(left.pop(0) if len(left) > 1 else left[0], datetime.min.time(), tz)

    monkeypatch.setattr(response_cache, 'datetime', Clock)


def test_a_new_day_ends_it_and_a_search_over_midnight_is_not_kept(db, monkeypatch):
    _add(db)
    monday, tuesday = date(2026, 1, 5), date(2026, 1, 6)
    _at(monkeypatch, monday)
    _warm()
    _at(monkeypatch, tuesday)
    _warm()
    response_cache.clear()
    _at(monkeypatch, monday, tuesday)
    assert not _cached()
    _at(monkeypatch, monday)
    assert not _cached()


@pytest.mark.parametrize(('name', 'value'), [
    ('rerank_provider', 'fake'), ('semantic_weight', 0.9), ('rrf_k', 10), ('search_final_k', 1),
    ('embedding_model', 'another'),
])
def test_a_changed_setting_ends_it(db, monkeypatch, name, value):
    _add(db)
    _warm()
    monkeypatch.setattr(settings, name, value)
    assert not _cached()


def test_settings_that_change_during_the_search_keep_the_answer_out(db, monkeypatch):
    _add(db)
    search = search_service.search

    def changes_settings(*args, **kwargs):
        monkeypatch.setattr(settings, 'rrf_k', settings.rrf_k + 1)
        return search(*args, **kwargs)

    monkeypatch.setattr('app.api.search.run_search', changes_settings)
    _search()
    assert not response_cache._entries


def test_a_document_indexed_during_the_search_is_found_by_the_next_one(db, monkeypatch):
    """The version read afterwards would already contain it."""
    _add(db)
    search = search_service.search

    def indexed_meanwhile(*args, **kwargs):
        answer = search(*args, **kwargs)
        _add(db, 'meanwhile')
        return answer

    monkeypatch.setattr('app.api.search.run_search', indexed_meanwhile)
    first = _search()
    assert len(first['results']) == 1
    monkeypatch.setattr('app.api.search.run_search', search)
    second = _search()
    assert len(second['results']) == 2
    assert first['trace']['index_version'] != second['trace']['index_version']


# --- incomplete answers -----------------------------------------------------------


def _fails(error):
    def fail(*_args, **_kwargs):
        raise error
    return fail


def test_an_answer_without_embedding_is_not_kept(db, monkeypatch):
    _add(db)
    monkeypatch.setattr(search_service, 'embed_query', _fails(EmbeddingProviderError('down')))
    assert _search()['trace']['embedding_error']
    assert not _cached()


def test_an_answer_without_the_reranker_is_not_kept(db, monkeypatch):
    _add(db)
    monkeypatch.setattr(settings, 'rerank_provider', 'api')
    monkeypatch.setattr(
        search_service, 'get_reranker', lambda **_: type('Down', (), {'rerank': staticmethod(_fails(RerankError('x')))})
    )
    assert _search()['trace']['rerank_error']
    assert not _cached()


def test_an_answer_that_needs_a_reranker_nobody_configured_is_not_kept(db):
    _add(db)
    assert _search(min_score=0.5)['results'] == []
    assert not _cached(min_score=0.5)


def test_an_answer_that_was_late_is_not_kept(db, monkeypatch):
    _add(db)
    monkeypatch.setattr(search_service, 'fulltext_search', _fails(TimeoutError()))
    assert _search(timeout_ms=5000)['trace']['timed_out'] == ['fulltext']
    assert not _cached(timeout_ms=5000)


@pytest.mark.parametrize('backend', ['s3vectors-error', 'pgvector-fallback'])
def test_an_answer_without_the_vector_index_is_not_kept(db, monkeypatch, backend):
    _add(db)
    monkeypatch.setattr(search_service, 'vector_search_traced', lambda *_args: ([], backend))
    _search()
    assert not _cached()


def test_an_answer_with_unreadable_metadata_is_not_kept_nor_confirmed(db, monkeypatch):
    _add(db)
    readable = search_service._document_metadata
    monkeypatch.setattr(search_service, '_document_metadata', lambda *_args: {})
    assert _search()['trace']['metadata_unavailable']
    assert not response_cache._entries
    monkeypatch.setattr(search_service, '_document_metadata', readable)
    _warm()
    monkeypatch.setattr(search_service, '_document_metadata', lambda *_args: {})
    assert not _cached()


def test_an_unreadable_index_state_means_a_normal_search(db, monkeypatch):
    _add(db)
    monkeypatch.setattr(response_cache, 'index_state', lambda *_args: (None, None))
    for _ in range(2):
        answer = _search()
        assert len(answer['results']) == 1
        assert not answer['trace']['cached'] and answer['trace']['index_version']


def test_a_short_deadline_is_not_shortened_again(db, monkeypatch):
    # The time for sending the answer is the route's to keep back. Taken off here
    # as well, the cache could never answer a search with a short timeout_ms.
    _add(db)
    request = SearchRequest(**_REQUEST)
    share = search_service.SEND_RESERVE_SECONDS / response_cache._MAX_SHARE_OF_TIME
    now = time.monotonic()
    monkeypatch.setattr(time, 'monotonic', lambda: now)
    assert response_cache.look_up(db, request, now + share) is not None


def test_without_a_free_connection_the_search_fails_as_fast_as_without_the_cache(monkeypatch):
    engine = create_engine('sqlite://', poolclass=QueuePool, pool_size=1, max_overflow=0, pool_timeout=0.5)
    held = engine.connect()
    with Session(bind=engine) as session:
        monkeypatch.setitem(app.dependency_overrides, get_db, lambda: session)
        failing = TestClient(app, raise_server_exceptions=False)
        started = time.monotonic()
        assert failing.post('/api/v1/search', json=_REQUEST, headers=AUTH_HEADERS).status_code == 500
        # One wait for a connection, not three.
        assert time.monotonic() - started < 1
    held.close()


def test_a_failed_search_is_not_kept(db, monkeypatch):
    _add(db)
    monkeypatch.setattr('app.api.search.run_search', _fails(OperationalError('x', {}, Exception('x'))))
    with pytest.raises(OperationalError):
        _search()
    assert not response_cache._entries


def test_the_question_is_embedded_once_per_search_not_per_answer(db, monkeypatch):
    _add(db)
    monkeypatch.setattr(settings, 'embedding_query_cache_size', 0)
    asked = []
    embed = embeddings.FakeEmbeddingProvider.embed_query
    monkeypatch.setattr(
        embeddings.FakeEmbeddingProvider, 'embed_query', lambda self, text: asked.append(text) or embed(self, text)
    )
    _warm()
    assert asked == [_TEXT]
