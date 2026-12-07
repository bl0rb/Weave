"""The re-embedding run after a model change: the lock and progress row
(app/services/reindex_runs.py), POST /api/v1/internal/reindex claiming it,
app.cli.reindex taking and advancing it, and the counts in
GET /api/v1/internal/reindex/status that tell the admin UI when every chunk
and card is on the configured model."""

import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.cli import reindex
from app.core.config import settings
from app.models.models import Chunk, Document, DocumentStatus, KnowledgeCard, ReindexState
from app.services import reindex_runs
from app.services.embeddings import FakeEmbeddingProvider
from app.workers.tasks import reindex_all
from tests.conftest import TestingSessionLocal, client

SECRET = 'reindex-runs-secret'
HEADERS = {'Authorization': f'Bearer {SECRET}'}
NEW = FakeEmbeddingProvider().model_name


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(settings, 'knowledge_admin_token', SECRET)
    monkeypatch.setattr('app.cli.SessionLocal', TestingSessionLocal)
    yield
    with TestingSessionLocal() as db:
        db.query(KnowledgeCard).delete()
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.query(ReindexState).delete()
        db.commit()


@pytest.fixture
def enqueued(monkeypatch):
    """The run as the worker reads it from the message headers."""
    calls = []

    def _apply_async(args=None, kwargs=None, headers=None, **options):
        assert not args and not kwargs  # an older worker's reindex_all() takes none
        calls.append({'run_id': headers['weave_run_id'], 'only_stale': headers['weave_only_stale']})
        return SimpleNamespace(id=f'task-{len(calls)}')

    monkeypatch.setattr('app.api.reindex.reindex_all.apply_async', _apply_async)
    return calls


def _document(db, *, model='alt', status=DocumentStatus.INDEXED, slug='raum') -> Document:
    document = Document(
        source_job_id=str(uuid.uuid4()), lineage_id=str(uuid.uuid4()), content_sha256='e' * 64, engine='paddleocr', frontmatter={}, tags=[],
        processed_at=datetime.now(timezone.utc), status=status, embedding_model=model, collection_slug=slug,
    )
    db.add(document)
    db.flush()
    db.add(Chunk(
        document_id=document.id, chunk_index=0, text='Text', heading_path=[], char_count=4, meta={},
        embedding=[0.1, 0.2], embedding_model=model,
    ))
    db.commit()
    return document


def _card(db, document, *, model='alt', sha='d') -> None:
    db.add(KnowledgeCard(
        collection_slug=document.collection_slug, document_id=document.id, source_document_ids=[str(document.id)],
        card_sha256=sha * 64, question='F?', answer='A.', keywords=[], embedding=[0.1, 0.2], embedding_model=model,
    ))
    db.commit()


def _age_heartbeat(db) -> None:
    row = reindex_runs.state(db)
    row.heartbeat_at = datetime.now(timezone.utc) - timedelta(seconds=settings.reindex_stale_seconds + 60)
    db.commit()


def _status() -> dict:
    response = client.get('/api/v1/internal/reindex/status', headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def test_status_counts_chunks_and_cards_on_the_configured_model():
    with TestingSessionLocal() as db:
        old = _document(db)
        _card(db, old)
        fresh = _document(db, model=NEW)
        _card(db, fresh, model=NEW, sha='e')
        _document(db, status=DocumentStatus.FAILED)  # not searchable: not counted

    body = _status()
    assert body['model'] == NEW
    assert (body['chunks_total'], body['chunks_current']) == (2, 1)
    assert (body['cards_total'], body['cards_current']) == (2, 1)
    assert body['documents_stale'] == 1
    assert body['cards_stale_by_collection'] == {'raum': 1}
    assert body['run']['phase'] == 'idle'
    assert body['total'] == 3 and body['by_status']['indexed'] == 2  # older fields stay


def test_a_second_start_is_refused_while_a_run_is_queued(enqueued):
    first = client.post('/api/v1/internal/reindex', headers=HEADERS)
    assert first.status_code == 200, first.text
    assert enqueued == [{'run_id': first.json()['run_id'], 'only_stale': False}]

    second = client.post('/api/v1/internal/reindex', headers=HEADERS, json={'only_stale': True})
    assert second.status_code == 409
    assert len(enqueued) == 1
    assert _status()['run']['phase'] == 'queued'


def test_a_failed_enqueue_frees_the_claim(monkeypatch):
    def _broker_down(*args, **kwargs):
        raise ConnectionError('redis down')

    monkeypatch.setattr('app.api.reindex.reindex_all.apply_async', _broker_down)
    assert client.post('/api/v1/internal/reindex', headers=HEADERS).status_code == 503
    assert _status()['run']['phase'] == 'idle'


def test_the_run_re_embeds_and_reports_until_done(enqueued):
    with TestingSessionLocal() as db:
        document = _document(db)
        _card(db, document)

    run_id = client.post('/api/v1/internal/reindex', headers=HEADERS).json()['run_id']
    assert reindex(run_id=run_id) == 0

    body = _status()
    assert body['run']['phase'] == 'done'
    assert (body['run']['total'], body['run']['processed'], body['run']['failed']) == (1, 1, 0)
    assert body['run']['model'] == NEW
    assert body['chunks_current'] == body['chunks_total'] == 1
    assert body['cards_current'] == body['cards_total'] == 1
    assert body['documents_stale'] == 0
    # Finished: the next start is allowed again.
    assert client.post('/api/v1/internal/reindex', headers=HEADERS).status_code == 200


def test_a_redelivery_while_the_heartbeat_is_fresh_is_retried_not_dropped(enqueued, monkeypatch):
    """A live worker and one that just died look the same; dropping the
    redelivery would lose a crashed run, so the task retries after the stale
    window instead."""
    with TestingSessionLocal() as db:
        _document(db)
        run_id = reindex_runs.claim(db, only_stale=False)
        assert reindex_runs.start(db, run_id, model=NEW, total=1)  # the first worker

    embedded = []
    monkeypatch.setattr('app.cli._reindex_one', lambda db, document, provider: embedded.append(document.id))
    with pytest.raises(reindex_runs.RunBusy):
        reindex(run_id=run_id)
    assert embedded == []

    retries = []

    def _retry(**kwargs):
        retries.append(kwargs)
        return RuntimeError('retry')

    monkeypatch.setattr(reindex_all, 'retry', _retry)
    with pytest.raises(RuntimeError):
        reindex_all.run(run_id=run_id)
    assert retries[0]['countdown'] == settings.reindex_stale_seconds and retries[0]['max_retries'] is None


def test_a_crashed_run_is_resumed_by_its_redelivery_once_orphaned(enqueued):
    with TestingSessionLocal() as db:
        _document(db)
        run_id = reindex_runs.claim(db, only_stale=False)
        assert reindex_runs.start(db, run_id, model=NEW, total=1)
        _age_heartbeat(db)

    assert reindex(run_id=run_id) == 0
    assert _status()['run']['phase'] == 'done'


def test_a_finished_run_is_not_run_again(enqueued, monkeypatch):
    run_id = client.post('/api/v1/internal/reindex', headers=HEADERS).json()['run_id']
    reindex(run_id=run_id)
    monkeypatch.setattr('app.cli._reindex_one', lambda *args: pytest.fail('ran twice'))
    assert reindex(run_id=run_id) == 0


def test_the_heartbeat_thread_keeps_a_slow_run_alive(monkeypatch):
    monkeypatch.setattr(settings, 'reindex_heartbeat_seconds', 0.05)
    with TestingSessionLocal() as db:
        run_id = reindex_runs.claim(db, only_stale=False)
        assert reindex_runs.start(db, run_id, model=NEW, total=1)
        _age_heartbeat(db)
    with reindex_runs.Heartbeat(TestingSessionLocal, run_id) as heartbeat:
        time.sleep(0.3)
    assert not heartbeat.taken_over
    assert _status()['run']['phase'] == 'running'

    with TestingSessionLocal() as db:  # superseded: the thread notices
        reindex_runs.state(db).run_id = 'other'
        db.commit()
    with reindex_runs.Heartbeat(TestingSessionLocal, run_id) as heartbeat:
        time.sleep(0.3)
    assert heartbeat.taken_over


def test_the_worker_reads_the_run_from_headers_or_arguments(monkeypatch):
    calls = []
    monkeypatch.setattr('app.cli.reindex', lambda **kwargs: calls.append(kwargs) or 0)
    reindex_all.push_request(weave_run_id='run-1', weave_only_stale=True)
    try:
        reindex_all.run()
    finally:
        reindex_all.pop_request()
    reindex_all.run(run_id='run-2')
    reindex_all.run()  # an older Ingest/API: no run, unlocked as before
    assert calls == [
        {'run_id': 'run-1', 'only_stale': True}, {'run_id': 'run-2', 'only_stale': False},
        {'run_id': None, 'only_stale': False},
    ]


def test_a_new_model_supersedes_a_run_on_the_old_one(enqueued, monkeypatch):
    with TestingSessionLocal() as db:
        old_run = reindex_runs.claim(db, only_stale=False)
        assert reindex_runs.start(db, old_run, model='alt', total=10)

    response = client.post('/api/v1/internal/reindex', headers=HEADERS)
    assert response.status_code == 200, response.text
    with TestingSessionLocal() as db:
        assert reindex_runs.beat(db, old_run, processed=1, failed=0) is False  # the old worker stops

    # A run on the configured model is not superseded.
    with TestingSessionLocal() as db:
        assert reindex_runs.start(db, response.json()['run_id'], model=NEW, total=1)
    assert client.post('/api/v1/internal/reindex', headers=HEADERS).status_code == 409


def test_an_orphaned_run_can_be_claimed_again(enqueued):
    with TestingSessionLocal() as db:
        run_id = reindex_runs.claim(db, only_stale=False)
        assert reindex_runs.start(db, run_id, model=NEW, total=1)
        _age_heartbeat(db)

    assert _status()['run']['phase'] == 'stalled'
    assert client.post('/api/v1/internal/reindex', headers=HEADERS).status_code == 200
    # The old worker, should it wake up, stops at its next heartbeat.
    with TestingSessionLocal() as db:
        assert reindex_runs.beat(db, run_id, processed=1, failed=0) is False


def test_retry_only_touches_documents_not_on_the_model(enqueued, monkeypatch):
    with TestingSessionLocal() as db:
        done = _document(db, model=NEW)
        failed_chunks = _document(db)
        failed_card = _document(db, model=NEW)
        _card(db, failed_card)

    embedded = []
    monkeypatch.setattr('app.cli._reindex_one', lambda db, document, provider: embedded.append(document.id))
    run_id = client.post('/api/v1/internal/reindex', headers=HEADERS, json={'only_stale': True}).json()['run_id']
    assert enqueued[-1] == {'run_id': run_id, 'only_stale': True}
    reindex(run_id=run_id, only_stale=True)

    assert set(embedded) == {failed_chunks.id, failed_card.id}
    assert done.id not in embedded


def test_failed_documents_stay_visible_after_the_run(enqueued, monkeypatch):
    with TestingSessionLocal() as db:
        _document(db)

    def _fail(db, document, provider):
        raise RuntimeError('provider down')

    monkeypatch.setattr('app.cli._reindex_one', _fail)
    run_id = client.post('/api/v1/internal/reindex', headers=HEADERS).json()['run_id']
    assert reindex(run_id=run_id) == 1

    body = _status()
    assert body['run']['phase'] == 'done' and body['run']['failed'] == 1
    assert body['documents_stale'] == 1


def test_a_retry_includes_failures_that_carry_the_model_name(enqueued, monkeypatch):
    """Provider changed under the same model name: a failed document still
    reads as on the model, so the retry takes it from the failed ids."""
    with TestingSessionLocal() as db:
        failing = _document(db, model=NEW)
        fine = _document(db, model=NEW)

    def _flaky(db, document, provider):
        if document.id == failing.id:
            raise RuntimeError('timeout')
        return True

    monkeypatch.setattr('app.cli._reindex_one', _flaky)
    run_id = client.post('/api/v1/internal/reindex', headers=HEADERS).json()['run_id']
    assert reindex(run_id=run_id) == 1
    assert _status()['documents_stale'] == 0  # invisible in the rows

    embedded = []
    monkeypatch.setattr('app.cli._reindex_one', lambda db, document, provider: embedded.append(document.id) or True)
    run_id = client.post('/api/v1/internal/reindex', headers=HEADERS, json={'only_stale': True}).json()['run_id']
    assert reindex(run_id=run_id, only_stale=True) == 0
    assert embedded == [failing.id] and fine.id not in embedded
    assert _status()['run']['failed'] == 0


def test_a_card_failure_counts_the_document_as_failed(enqueued, monkeypatch):
    with TestingSessionLocal() as db:
        document = _document(db, model=NEW)
    monkeypatch.setattr('app.cli._reindex_one', lambda db, document, provider: False)
    run_id = client.post('/api/v1/internal/reindex', headers=HEADERS).json()['run_id']
    assert reindex(run_id=run_id) == 1
    with TestingSessionLocal() as db:
        assert reindex_runs.state(db).failed_ids == [str(document.id)]


def test_full_run_current_tracks_the_provider_not_only_the_model_name(enqueued, monkeypatch):
    assert _status()['full_run_current'] is None  # nothing recorded yet

    run_id = client.post('/api/v1/internal/reindex', headers=HEADERS).json()['run_id']
    reindex(run_id=run_id)
    assert _status()['full_run_current'] is True

    params = {'provider': 'openai', 'base_url': 'http://neu:8000', 'model': NEW}
    body = client.get('/api/v1/internal/reindex/status', headers=HEADERS, params=params).json()
    assert body['full_run_current'] is False  # same model name, other endpoint

    # An only-stale run does not re-embed everything: it does not count.
    monkeypatch.setattr(settings, 'embedding_base_url', 'http://neu:8000')
    run_id = client.post('/api/v1/internal/reindex', headers=HEADERS, json={'only_stale': True}).json()['run_id']
    reindex(run_id=run_id, only_stale=True)
    assert _status()['full_run_current'] is False


def test_status_uses_the_configuration_ingest_passes():
    with TestingSessionLocal() as db:
        _document(db, model='ingest-modell')
    body = client.get('/api/v1/internal/reindex/status', headers=HEADERS, params={'model': 'ingest-modell'}).json()
    assert body['model'] == 'ingest-modell'
    assert (body['chunks_total'], body['chunks_current'], body['documents_stale']) == (1, 1, 0)


def test_an_unusable_provider_ends_the_run_with_its_error(enqueued, monkeypatch):
    def _broken():
        raise ValueError('unknown provider')

    monkeypatch.setattr('app.cli.get_provider', _broken)
    run_id = client.post('/api/v1/internal/reindex', headers=HEADERS).json()['run_id']
    with pytest.raises(ValueError):
        reindex(run_id=run_id)
    run = _status()['run']
    assert run['phase'] == 'done' and run['error'] == 'ValueError: unknown provider'


def test_an_unexpected_error_mid_run_is_recorded(enqueued, monkeypatch):
    with TestingSessionLocal() as db:
        _document(db)

    def _db_gone(*args, **kwargs):
        raise OSError('database connection lost')

    monkeypatch.setattr('app.cli.reindex_runs.beat', _db_gone)
    run_id = client.post('/api/v1/internal/reindex', headers=HEADERS).json()['run_id']
    with pytest.raises(OSError):
        reindex(run_id=run_id)
    run = _status()['run']
    assert run['phase'] == 'done' and run['error'] == 'OSError: database connection lost'
