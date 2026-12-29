"""End-to-end tests for app/workers/tasks.py:index_document, with
app.services.ingest_client mocked at the seam so no real Weave-Ingest HTTP
call happens, and the real chunker/enrichment/FakeEmbeddingProvider stack
otherwise -- see contracts/events/document.processed.md for the envelope
this mirrors (frontmatter + `<!-- page:N/M -->` markers).

index_document is called directly (not via .delay()/.apply_async()) for the
same reason Weave-Ingest's own tests/test_webhook_tasks.py calls
deliver_webhook(delivery_id) directly: a Celery bound task's `self.app` is
available on a plain direct call, so the self-re-enqueue retry path
(self.app.send_task(...)) is fully exercisable and mockable without any
broker/worker at all.
"""

import hashlib
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
import yaml

from app.core.config import settings
from app.models.models import Chunk, Document, DocumentStatus, KnowledgeCard
from app.services import embeddings as embeddings_module
from app.services import ingest_client
from app.services.embeddings import FakeEmbeddingProvider
from app.workers import tasks as tasks_module
from app.workers.tasks import index_document
from tests.conftest import TestingSessionLocal

SAMPLE_FRONTMATTER = {
    'source': 'v1.pdf',
    'original_filename': 'Handbuch.pdf',
    'pages': 2,
    'profile': 'PP-OCRv6 small det + rec',
    'profile_id': 'ppocrv6_small',
    'mode': 'single',
    'job_id': 'job-v1',
    'document_version': 1,
    'content_sha256': 'a' * 64,
    'processed_at': '2026-08-31T14:23:45Z',
    'engine': 'paddleocr',
    'team': 'Kundenservice',
    'department': 'Support',
    'tags': ['important'],
}


def _sample_markdown(frontmatter: dict) -> str:
    dumped = yaml.safe_dump(frontmatter, default_flow_style=False, allow_unicode=True, sort_keys=False)
    return (
        f'---\n{dumped}---\n\n'
        '<!-- page:1/2 -->\n\n'
        '# Handbuch\n\n'
        'Erster Absatz mit Inhalt.\n\n'
        '## Installation\n\n'
        'Schritt eins.\n\n'
        '<!-- page:2/2 -->\n\n'
        '## Konfiguration\n\n'
        'Schritt zwei mit mehr Text.\n'
    )


@pytest.fixture(autouse=True)
def _use_test_session(monkeypatch):
    monkeypatch.setattr(tasks_module, 'SessionLocal', TestingSessionLocal)


@pytest.fixture(autouse=True)
def _cleanup_tables():
    yield
    db = TestingSessionLocal()
    try:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
    finally:
        db.close()


def _make_document(db, **overrides) -> Document:
    defaults = dict(
        source_job_id=str(uuid.uuid4()), lineage_id=str(uuid.uuid4()),
        content_sha256='a' * 64,
        engine='paddleocr',
        frontmatter={},
        tags=[],
        processed_at=datetime.now(timezone.utc),
        markdown_url=f'{settings.weave_ingest_base_url}/api/v1/jobs/x/download',
        status=DocumentStatus.PENDING,
    )
    defaults.update(overrides)
    stored_frontmatter = dict(defaults['frontmatter'])
    stored_frontmatter.setdefault('_weave_release_id', str(uuid.uuid4()))
    stored_frontmatter.setdefault('_weave_markdown_sha256', 'b' * 64)
    defaults['frontmatter'] = stored_frontmatter
    document = Document(**defaults)
    db.add(document)
    db.commit()
    db.refresh(document)
    return document


# --- Happy path: end-to-end fetch -> chunk -> embed -> persist -----------------


def test_index_document_end_to_end_success():
    db = TestingSessionLocal()
    try:
        document = _make_document(
            db, source_job_id='job-v1', frontmatter=SAMPLE_FRONTMATTER,
            team='Kundenservice', department='Support', tags=['important'],
        )
    finally:
        db.close()

    markdown = _sample_markdown(SAMPLE_FRONTMATTER)
    with patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown) as mock_fetch:
        index_document(str(document.id))

    # FINDING 3: the fetch is keyed off source_job_id, never markdown_url --
    # see test_index_document_never_fetches_the_stored_markdown_url_uses_job_id
    # below for an end-to-end test of why.
    mock_fetch.assert_called_once_with(
        document.frontmatter['_weave_release_id'], document.frontmatter['_weave_markdown_sha256']
    )

    provider = FakeEmbeddingProvider()
    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.INDEXED
        assert refreshed.markdown_body == markdown
        assert refreshed.indexed_at is not None
        assert refreshed.error is None
        assert refreshed.index_attempts == 0
        assert refreshed.embedding_attempts == 0
        assert refreshed.embedding_model == provider.model_name

        chunks = db.query(Chunk).filter_by(document_id=document.id).order_by(Chunk.chunk_index).all()
        assert len(chunks) == 3
        assert refreshed.chunk_count == 3

        for chunk in chunks:
            assert chunk.embedding is not None
            assert len(chunk.embedding) == provider.dimension
            assert chunk.embedding_model == provider.model_name
            # Denormalized straight off the (freshly parsed) frontmatter.
            assert chunk.meta.get('team') == 'Kundenservice'
            assert chunk.meta.get('department') == 'Support'

        assert chunks[0].heading_path == ['Handbuch']
        assert chunks[0].page_start == 1
        assert chunks[0].page_end == 1
        assert chunks[-1].heading_path == ['Handbuch', 'Konfiguration']
        assert chunks[-1].page_start == 2
        assert chunks[-1].page_end == 2
    finally:
        db.close()


def test_index_document_success_resets_embedding_attempts_from_a_prior_retry():
    """A document that survived an earlier transient embedding retry
    (embedding_attempts>0) must have that counter cleared back to 0 once
    it finishes indexing successfully -- otherwise collection_sync_tasks'
    stalled-reindex redrive pass (status=INDEXED, counter=embedding_attempts)
    cannot tell this perfectly healthy document apart from a genuinely
    stalled reindex retry and would keep re-triggering spurious full
    reindexes for it forever (2026-09-22 incident)."""
    db = TestingSessionLocal()
    try:
        document = _make_document(
            db, source_job_id='job-v1', frontmatter=SAMPLE_FRONTMATTER,
            team='Kundenservice', department='Support', tags=['important'],
            embedding_attempts=1,
        )
    finally:
        db.close()

    markdown = _sample_markdown(SAMPLE_FRONTMATTER)
    with patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown):
        index_document(str(document.id))

    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.INDEXED
        assert refreshed.embedding_attempts == 0
    finally:
        db.close()


def test_index_document_reruns_cleanly_without_duplicate_chunks():
    """A redelivered task (acks_late) that reaches the pipeline a second
    time must not violate the (document_id, chunk_index) unique
    constraint -- the old chunk set is wiped before the new one is written.
    """
    db = TestingSessionLocal()
    try:
        document = _make_document(db, source_job_id='job-rerun', frontmatter=SAMPLE_FRONTMATTER)
    finally:
        db.close()

    markdown = _sample_markdown(SAMPLE_FRONTMATTER)
    with patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown) as mock_fetch:
        index_document(str(document.id))
        index_document(str(document.id))

    mock_fetch.assert_called_once()

    db = TestingSessionLocal()
    try:
        chunks = db.query(Chunk).filter_by(document_id=document.id).all()
        assert len(chunks) == 3
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.INDEXED
        assert refreshed.chunk_count == 3
    finally:
        db.close()


def test_index_document_cannot_copy_foreign_release_keys_from_snapshot():
    db = TestingSessionLocal()
    try:
        document = _make_document(db, frontmatter=SAMPLE_FRONTMATTER)
        release_id = document.frontmatter['_weave_release_id']
        release_sha256 = document.frontmatter['_weave_markdown_sha256']
    finally:
        db.close()

    downloaded_frontmatter = {
        **SAMPLE_FRONTMATTER,
        '_weave_release_id': str(uuid.uuid4()),
        '_weave_markdown_sha256': '0' * 64,
    }
    markdown = _sample_markdown(downloaded_frontmatter)
    with patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown):
        index_document(str(document.id))

    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.frontmatter['_weave_release_id'] == release_id
        assert refreshed.frontmatter['_weave_markdown_sha256'] == release_sha256
        chunk = db.query(Chunk).filter_by(document_id=document.id).order_by(Chunk.chunk_index).first()
        assert chunk.meta['_weave_release_id'] == release_id
        assert chunk.meta['_weave_markdown_sha256'] == release_sha256
    finally:
        db.close()

# --- Supersede ------------------------------------------------------------------


def test_index_document_supersedes_previous_version_in_same_transaction():
    db = TestingSessionLocal()
    try:
        v1 = _make_document(
            db, source_job_id='job-v1', lineage_id='lineage-1', frontmatter=SAMPLE_FRONTMATTER,
            status=DocumentStatus.INDEXED, chunk_count=2, indexed_at=datetime.now(timezone.utc),
        )
        db.add(Chunk(document_id=v1.id, chunk_index=0, text='old chunk 0', heading_path=[], char_count=11, meta={}))
        db.add(Chunk(document_id=v1.id, chunk_index=1, text='old chunk 1', heading_path=[], char_count=11, meta={}))
        db.commit()

        v2 = _make_document(
            db, source_job_id='job-v2', previous_job_id='job-v1', lineage_id='lineage-1', document_version=2,
            frontmatter=SAMPLE_FRONTMATTER,
        )
        v1_id, v2_id = v1.id, v2.id
    finally:
        db.close()

    markdown = _sample_markdown(SAMPLE_FRONTMATTER)
    with patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown):
        index_document(str(v2_id))

    db = TestingSessionLocal()
    try:
        refreshed_v1 = db.get(Document, v1_id)
        assert refreshed_v1.status == DocumentStatus.SUPERSEDED
        assert refreshed_v1.chunk_count == 0
        assert db.query(Chunk).filter_by(document_id=v1_id).count() == 0

        refreshed_v2 = db.get(Document, v2_id)
        assert refreshed_v2.status == DocumentStatus.INDEXED
        assert db.query(Chunk).filter_by(document_id=v2_id).count() == 3
    finally:
        db.close()

    # A queued task for the retired lineage version may arrive after the new
    # version committed. It must not fetch or republish the old snapshot.
    with patch('app.workers.tasks.ingest_client.fetch_released_markdown') as mock_fetch:
        index_document(str(v1_id))
    mock_fetch.assert_not_called()

    db = TestingSessionLocal()
    try:
        retired = db.get(Document, v1_id)
        assert retired.status == DocumentStatus.SUPERSEDED
        assert db.query(Chunk).filter_by(document_id=v1_id).count() == 0
    finally:
        db.close()


def test_index_document_never_supersedes_a_previous_version_in_another_space():
    db = TestingSessionLocal()
    try:
        previous = _make_document(
            db, source_job_id='job-s2', lineage_id='lineage-s', collection_slug='space-two',
            frontmatter={**SAMPLE_FRONTMATTER, 'collection': 'space-two'},
            status=DocumentStatus.INDEXED, chunk_count=1, indexed_at=datetime.now(timezone.utc),
        )
        db.add(Chunk(document_id=previous.id, chunk_index=0, text='s2 chunk', heading_path=[], char_count=8, meta={}))
        db.commit()
        current = _make_document(
            db, source_job_id='job-s1', previous_job_id='job-s2', lineage_id='lineage-s', document_version=2,
            collection_slug='space-one', frontmatter={**SAMPLE_FRONTMATTER, 'collection': 'space-one'},
        )
        previous_id, current_id = previous.id, current.id
    finally:
        db.close()

    markdown = _sample_markdown({**SAMPLE_FRONTMATTER, 'collection': 'space-one'})
    with patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown):
        index_document(str(current_id))

    db = TestingSessionLocal()
    try:
        assert db.get(Document, current_id).status == DocumentStatus.INDEXED
        assert db.get(Document, previous_id).status == DocumentStatus.INDEXED
        assert db.query(Chunk).filter_by(document_id=previous_id).count() == 1
    finally:
        db.close()


def test_index_document_supersedes_by_lineage_across_a_gap_in_the_received_chain():
    """v2 was never released to this service (withdrawn or never
    approved), so v3's previous_job_id resolves to nothing here. The lineage
    identity still retires v1 -- before, both stayed searchable."""
    db = TestingSessionLocal()
    try:
        v1 = _make_document(
            db, source_job_id='job-v1', lineage_id='lineage-gap', frontmatter=SAMPLE_FRONTMATTER,
            status=DocumentStatus.INDEXED, chunk_count=1, indexed_at=datetime.now(timezone.utc),
        )
        db.add(Chunk(document_id=v1.id, chunk_index=0, text='v1', heading_path=[], char_count=2, meta={}))
        db.commit()
        v3 = _make_document(
            db, source_job_id='job-v3', previous_job_id='no-such-job', lineage_id='lineage-gap',
            document_version=3, frontmatter=SAMPLE_FRONTMATTER,
        )
        v1_id, v3_id = v1.id, v3.id
    finally:
        db.close()

    markdown = _sample_markdown(SAMPLE_FRONTMATTER)
    with patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown):
        index_document(str(v3_id))

    db = TestingSessionLocal()
    try:
        assert db.get(Document, v3_id).status == DocumentStatus.INDEXED
        assert db.get(Document, v1_id).status == DocumentStatus.SUPERSEDED
        assert db.query(Chunk).filter_by(document_id=v1_id).count() == 0
    finally:
        db.close()


def test_late_older_version_never_becomes_live_next_to_a_newer_one():
    """Out-of-order delivery: v2 is already live when v1's index task runs.
    v1 is retired without fetching; exactly one version stays searchable."""
    db = TestingSessionLocal()
    try:
        v2 = _make_document(
            db, source_job_id='job-v2', lineage_id='lineage-late', document_version=2,
            frontmatter=SAMPLE_FRONTMATTER, status=DocumentStatus.INDEXED, chunk_count=1,
            indexed_at=datetime.now(timezone.utc),
        )
        v1 = _make_document(db, source_job_id='job-v1', lineage_id='lineage-late', frontmatter=SAMPLE_FRONTMATTER)
        v1_id, v2_id = v1.id, v2.id
    finally:
        db.close()

    with patch('app.workers.tasks.ingest_client.fetch_released_markdown') as mock_fetch:
        index_document(str(v1_id))
    mock_fetch.assert_not_called()

    db = TestingSessionLocal()
    try:
        assert db.get(Document, v1_id).status == DocumentStatus.SUPERSEDED
        assert db.get(Document, v2_id).status == DocumentStatus.INDEXED
    finally:
        db.close()


def test_worker_refuses_a_blocked_document_even_with_reindex():
    db = TestingSessionLocal()
    try:
        document = _make_document(db, frontmatter=SAMPLE_FRONTMATTER, status=DocumentStatus.BLOCKED)
    finally:
        db.close()

    with patch('app.workers.tasks.ingest_client.fetch_released_markdown') as mock_fetch:
        index_document(str(document.id), reindex=True)
    mock_fetch.assert_not_called()
    db = TestingSessionLocal()
    try:
        assert db.get(Document, document.id).status == DocumentStatus.BLOCKED
    finally:
        db.close()


def test_snapshot_metadata_wins_and_a_foreign_space_is_refused():
    """team/department/tags come from the hash-checked snapshot;
    a snapshot naming another knowledge space than the event is refused."""
    db = TestingSessionLocal()
    try:
        matching = _make_document(
            db, frontmatter=SAMPLE_FRONTMATTER, team='Fremd', department='Fremd', tags=['fremd'],
        )
        foreign = _make_document(db, frontmatter=SAMPLE_FRONTMATTER, collection_slug='space-one')
    finally:
        db.close()

    with patch('app.workers.tasks.ingest_client.fetch_released_markdown',
               return_value=_sample_markdown(SAMPLE_FRONTMATTER)):
        index_document(str(matching.id))
    with patch('app.workers.tasks.ingest_client.fetch_released_markdown',
               return_value=_sample_markdown({**SAMPLE_FRONTMATTER, 'collection': 'space-two'})):
        index_document(str(foreign.id))

    db = TestingSessionLocal()
    try:
        indexed = db.get(Document, matching.id)
        assert indexed.status == DocumentStatus.INDEXED
        assert (indexed.team, indexed.department, indexed.tags) == ('Kundenservice', 'Support', ['important'])
        # Without a live value from Weave-Ingest the snapshot's tags reach the chunks too.
        assert indexed.live_tags is None
        chunks = db.query(Chunk).filter_by(document_id=matching.id).all()
        assert chunks and all(chunk.meta['tags'] == ['important'] for chunk in chunks)
        refused = db.get(Document, foreign.id)
        assert refused.status == DocumentStatus.FAILED
        assert refused.collection_slug == 'space-one'
        assert db.query(Chunk).filter_by(document_id=foreign.id).count() == 0
    finally:
        db.close()


def test_index_run_sets_the_validity_and_keeps_classification_and_review_dates():
    """Only the validity comes from the snapshot; a `classification` in it
    means nothing, Weave-Ingest sends that value with its events."""
    reviewed = datetime(2026, 12, 1, tzinfo=timezone.utc)
    db = TestingSessionLocal()
    try:
        document = _make_document(
            db, frontmatter=SAMPLE_FRONTMATTER, classification='confidential', last_reviewed_at=reviewed,
            valid_from=reviewed, valid_until=reviewed,
        )
    finally:
        db.close()

    snapshot = _sample_markdown({**SAMPLE_FRONTMATTER, 'valid_until': '2027-06-30', 'classification': 'public'})
    with patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=snapshot):
        index_document(str(document.id))

    db = TestingSessionLocal()
    try:
        indexed = db.get(Document, document.id)
        assert indexed.status == DocumentStatus.INDEXED
        assert (indexed.classification, indexed.review_due_at) == ('confidential', None)
        assert indexed.last_reviewed_at == reviewed.replace(tzinfo=None)
        assert indexed.valid_from is None
        assert indexed.valid_until == datetime(2027, 6, 30, 23, 59, 59, 999999)
    finally:
        db.close()


@pytest.mark.parametrize('live_tags', [['Handbuch', 'neu'], []])
def test_live_tags_survive_the_index_run(live_tags):
    """Weave-Ingest's live tags (document.metadata) win over the snapshot's
    in the document and in the chunks Weave-Retrieval filters on; an empty
    live value leaves the chunks without tags."""
    db = TestingSessionLocal()
    try:
        document = _make_document(db, frontmatter=SAMPLE_FRONTMATTER, tags=live_tags, live_tags=live_tags)
    finally:
        db.close()

    with patch('app.workers.tasks.ingest_client.fetch_released_markdown',
               return_value=_sample_markdown(SAMPLE_FRONTMATTER)):
        index_document(str(document.id))

    db = TestingSessionLocal()
    try:
        indexed = db.get(Document, document.id)
        assert indexed.status == DocumentStatus.INDEXED
        assert (indexed.tags, indexed.live_tags) == (live_tags, live_tags)
        # The stored frontmatter stays the snapshot's.
        assert indexed.frontmatter['tags'] == ['important']
        chunks = db.query(Chunk).filter_by(document_id=document.id).all()
        assert chunks
        assert all(chunk.meta.get('tags') == (live_tags or None) for chunk in chunks)
        assert all(chunk.meta['team'] == 'Kundenservice' for chunk in chunks)
    finally:
        db.close()


def test_failed_release_fetch_leaves_previous_version_active():
    db = TestingSessionLocal()
    try:
        previous = _make_document(
            db, source_job_id=str(uuid.uuid4()), lineage_id='lineage-fail', status=DocumentStatus.INDEXED,
            chunk_count=1, indexed_at=datetime.now(timezone.utc),
        )
        db.add(Chunk(
            document_id=previous.id, chunk_index=0, text='previous', heading_path=[], char_count=8, meta={},
        ))
        current = _make_document(
            db, source_job_id=str(uuid.uuid4()), previous_job_id=previous.source_job_id,
            lineage_id='lineage-fail', document_version=2,
        )
        previous_id, current_id = previous.id, current.id
        db.commit()
    finally:
        db.close()

    with patch(
        'app.workers.tasks.ingest_client.fetch_released_markdown',
        side_effect=ingest_client.PermanentFetchError('snapshot unavailable'),
    ):
        index_document(str(current_id))

    db = TestingSessionLocal()
    try:
        assert db.get(Document, previous_id).status == DocumentStatus.INDEXED
        assert db.query(Chunk).filter_by(document_id=previous_id).count() == 1
        assert db.get(Document, current_id).status == DocumentStatus.FAILED
    finally:
        db.close()

# --- FINDING 3: fetch is keyed off source_job_id, never the stored markdown_url --


class _FakeIngestResponse:
    def __init__(self, status_code: int, text: str = '') -> None:
        self.status_code = status_code
        self.text = text


def test_index_document_never_fetches_the_stored_markdown_url_uses_job_id(monkeypatch):
    """A Document's markdown_url column is stored purely for audit/display
    (see app/models/models.py's docstring) -- even if it somehow ended up
    containing a foreign host or a path-traversal segment (e.g. a
    pre-FINDING-2 event, or any future bug upstream), index_document must
    still only ever fetch the URL THIS service builds itself (see
    app/services/ingest_client.py's build_released_markdown_url), never the
    stored markdown_url value. This mocks httpx.get directly so it observes
    which URL gets requested."""
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    job_id = str(uuid.uuid4())
    markdown = _sample_markdown(SAMPLE_FRONTMATTER)

    release_frontmatter = dict(SAMPLE_FRONTMATTER)
    release_frontmatter['_weave_markdown_sha256'] = hashlib.sha256(markdown.encode('utf-8')).hexdigest()
    db = TestingSessionLocal()
    try:
        document = _make_document(
            db, source_job_id=job_id, frontmatter=release_frontmatter,
            markdown_url=f'https://weave.local/api/v1/jobs/{job_id}/download/../../../admin',
        )
    finally:
        db.close()

    with patch(
        'app.services.ingest_client.httpx.get', return_value=_FakeIngestResponse(200, markdown)
    ) as mock_get:
        index_document(str(document.id))

    mock_get.assert_called_once()
    requested_url = mock_get.call_args[0][0]
    assert requested_url == f'https://weave.local/api/v1/portal/releases/{document.frontmatter["_weave_release_id"]}/download'
    assert '..' not in requested_url

    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.INDEXED
        assert refreshed.markdown_body == markdown
    finally:
        db.close()


def test_index_document_legacy_without_release_metadata_is_a_noop(monkeypatch):
    """A stale legacy task cannot publish content after the release cutover."""
    db = TestingSessionLocal()
    try:
        document = Document(
            source_job_id=str(uuid.uuid4()), lineage_id=str(uuid.uuid4()), content_sha256='a' * 64, engine='paddleocr',
            frontmatter={}, tags=[], processed_at=datetime.now(timezone.utc),
            status=DocumentStatus.INDEXED,
        )
        db.add(document)
        db.commit()
        db.refresh(document)
    finally:
        db.close()

    with patch('app.services.ingest_client.httpx.get') as mock_get, patch(
        'app.workers.tasks.ingest_client.fetch_released_markdown'
    ) as mock_fetch:
        index_document(str(document.id))
    mock_get.assert_not_called()
    mock_fetch.assert_not_called()

    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.INDEXED
        assert db.query(Chunk).filter_by(document_id=document.id).count() == 0
    finally:
        db.close()


# --- Transient fetch error: retry with backoff ----------------------------------


def test_transient_fetch_error_reenqueues_with_backoff_and_bumps_attempts():
    db = TestingSessionLocal()
    try:
        document = _make_document(db)
    finally:
        db.close()

    with (
        patch(
            'app.workers.tasks.ingest_client.fetch_released_markdown',
            side_effect=ingest_client.TransientFetchError('boom'),
        ) as mock_fetch,
        patch.object(tasks_module.celery_app, 'send_task') as mock_send_task,
    ):
        index_document(str(document.id))

    mock_fetch.assert_called_once()
    mock_send_task.assert_called_once()
    args, kwargs = mock_send_task.call_args
    assert args[0] == tasks_module.INDEX_TASK_NAME
    assert kwargs['args'] == [str(document.id)]
    assert kwargs['countdown'] == tasks_module._BACKOFF_SECONDS[0]

    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.PENDING
        assert refreshed.index_attempts == 1
        assert refreshed.chunk_count == 0
    finally:
        db.close()


def test_transient_fetch_error_send_task_failure_leaves_document_retry_eligible():
    """SH-03: a broker hiccup on the retry re-enqueue must not fall through
    to the outer unexpected-failure handler and mark the document FAILED --
    it must stay PENDING (attempts already incremented/committed) so the
    periodic stalled-retry sweep can pick it up later."""
    db = TestingSessionLocal()
    try:
        document = _make_document(db)
    finally:
        db.close()

    with (
        patch(
            'app.workers.tasks.ingest_client.fetch_released_markdown',
            side_effect=ingest_client.TransientFetchError('boom'),
        ),
        patch.object(tasks_module.celery_app, 'send_task', side_effect=Exception('broker hiccup')) as mock_send_task,
    ):
        index_document(str(document.id))

    mock_send_task.assert_called_once()

    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.PENDING
        assert refreshed.index_attempts == 1
        assert refreshed.error is None
    finally:
        db.close()


def test_transient_fetch_error_backoff_grows_on_later_attempts():
    db = TestingSessionLocal()
    try:
        document = _make_document(db, index_attempts=1)
    finally:
        db.close()

    with (
        patch('app.workers.tasks.ingest_client.fetch_released_markdown', side_effect=ingest_client.TransientFetchError('boom')),
        patch.object(tasks_module.celery_app, 'send_task') as mock_send_task,
    ):
        index_document(str(document.id))

    args, kwargs = mock_send_task.call_args
    assert kwargs['countdown'] == tasks_module._BACKOFF_SECONDS[1]

    db = TestingSessionLocal()
    try:
        assert db.get(Document, document.id).index_attempts == 2
    finally:
        db.close()


def test_transient_fetch_error_exhausts_retries_and_marks_failed():
    db = TestingSessionLocal()
    try:
        document = _make_document(db, index_attempts=tasks_module._MAX_ATTEMPTS - 1)
    finally:
        db.close()

    with (
        patch(
            'app.workers.tasks.ingest_client.fetch_released_markdown',
            side_effect=ingest_client.TransientFetchError('still down'),
        ),
        patch.object(tasks_module.celery_app, 'send_task') as mock_send_task,
    ):
        index_document(str(document.id))

    mock_send_task.assert_not_called()

    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.FAILED
        assert refreshed.index_attempts == tasks_module._MAX_ATTEMPTS
        assert 'still down' in refreshed.error
    finally:
        db.close()


# --- Permanent fetch error: no retry ---------------------------------------------


def test_permanent_fetch_error_marks_failed_immediately_no_retry():
    db = TestingSessionLocal()
    try:
        document = _make_document(db)
    finally:
        db.close()

    with (
        patch(
            'app.workers.tasks.ingest_client.fetch_released_markdown',
            side_effect=ingest_client.PermanentFetchError('bad token'),
        ),
        patch.object(tasks_module.celery_app, 'send_task') as mock_send_task,
    ):
        index_document(str(document.id))

    mock_send_task.assert_not_called()

    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.FAILED
        assert 'bad token' in refreshed.error
    finally:
        db.close()


def test_unexpected_failure_does_not_overwrite_concurrent_indexed_status():
    db = TestingSessionLocal()
    try:
        document = _make_document(db)
        document_id = document.id

        concurrent_db = TestingSessionLocal()
        try:
            concurrent = concurrent_db.get(Document, document_id)
            concurrent.status = DocumentStatus.INDEXED
            concurrent_db.commit()
        finally:
            concurrent_db.close()

        tasks_module._mark_unexpected_failure(db, str(document_id), 'late worker error')
        db.expire_all()
        assert db.get(Document, document_id).status == DocumentStatus.INDEXED
    finally:
        db.close()


# --- Defensive: unknown document id ----------------------------------------------


def test_index_document_missing_document_is_a_noop():
    index_document(str(uuid.uuid4()))  # must not raise


# --- Incident 2026-09-22: transient embedding error retries like a fetch error ---


def test_transient_embedding_error_reenqueues_with_backoff_and_bumps_embedding_attempts():
    db = TestingSessionLocal()
    try:
        document = _make_document(db, frontmatter=SAMPLE_FRONTMATTER)
    finally:
        db.close()

    markdown = _sample_markdown(SAMPLE_FRONTMATTER)
    with (
        patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown),
        patch(
            'app.workers.tasks.embed_chunks',
            side_effect=embeddings_module.EmbeddingProviderError('embedding request to x failed', transient=True),
        ),
        patch.object(tasks_module.celery_app, 'send_task') as mock_send_task,
    ):
        index_document(str(document.id))

    mock_send_task.assert_called_once()
    args, kwargs = mock_send_task.call_args
    assert args[0] == tasks_module.INDEX_TASK_NAME
    assert kwargs['args'] == [str(document.id)]
    assert kwargs['kwargs'] == {'reindex': False}
    assert kwargs['countdown'] == tasks_module._EMBEDDING_BACKOFF_SECONDS[0]

    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.PENDING
        assert refreshed.embedding_attempts == 1
        assert refreshed.index_attempts == 0
        # No half-embedded chunk set was left behind by the rollback.
        assert db.query(Chunk).filter_by(document_id=document.id).count() == 0
    finally:
        db.close()


def test_unloaded_control_plane_retries_instead_of_indexing_with_env_defaults(monkeypatch):
    """A cold worker whose control-plane fetch fails must not
    embed with (and label chunks as) the environment's fake model."""
    import httpx

    monkeypatch.setattr(settings, 'chat_config_base_url', 'https://ingest.local')
    monkeypatch.setattr(settings, 'weave_ingest_api_token', 'svc')
    monkeypatch.setattr(embeddings_module, '_control_plane_loaded', False)
    db = TestingSessionLocal()
    try:
        document = _make_document(db, frontmatter=SAMPLE_FRONTMATTER)
    finally:
        db.close()

    with (
        patch(
            'app.workers.tasks.ingest_client.fetch_released_markdown',
            return_value=_sample_markdown(SAMPLE_FRONTMATTER),
        ),
        patch('app.services.embeddings.httpx.get', side_effect=httpx.ConnectError('down')),
        patch.object(tasks_module.celery_app, 'send_task') as mock_send_task,
    ):
        index_document(str(document.id))

    mock_send_task.assert_called_once()
    assert mock_send_task.call_args.kwargs['countdown'] == tasks_module._EMBEDDING_BACKOFF_SECONDS[0]
    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.PENDING
        assert refreshed.embedding_attempts == 1
        assert db.query(Chunk).filter_by(document_id=document.id).count() == 0
    finally:
        db.close()


def test_transient_embedding_error_exhausts_retries_and_marks_failed():
    db = TestingSessionLocal()
    try:
        document = _make_document(
            db, frontmatter=SAMPLE_FRONTMATTER, embedding_attempts=settings.embedding_max_attempts - 1,
        )
    finally:
        db.close()

    markdown = _sample_markdown(SAMPLE_FRONTMATTER)
    with (
        patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown),
        patch(
            'app.workers.tasks.embed_chunks',
            side_effect=embeddings_module.EmbeddingProviderError('embedding request to x failed', transient=True),
        ),
        patch.object(tasks_module.celery_app, 'send_task') as mock_send_task,
    ):
        index_document(str(document.id))

    mock_send_task.assert_not_called()

    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.FAILED
        assert refreshed.embedding_attempts == settings.embedding_max_attempts
        assert 'embedding request' in refreshed.error
    finally:
        db.close()


def test_non_transient_embedding_error_marks_failed_immediately_no_retry():
    db = TestingSessionLocal()
    try:
        document = _make_document(db, frontmatter=SAMPLE_FRONTMATTER)
    finally:
        db.close()

    markdown = _sample_markdown(SAMPLE_FRONTMATTER)
    with (
        patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown),
        patch(
            'app.workers.tasks.embed_chunks',
            side_effect=embeddings_module.EmbeddingProviderError('embedding request to x: HTTP 400', transient=False),
        ),
        patch.object(tasks_module.celery_app, 'send_task') as mock_send_task,
    ):
        index_document(str(document.id))

    mock_send_task.assert_not_called()

    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.FAILED
        assert refreshed.embedding_attempts == 0
    finally:
        db.close()


# --- Incident 2026-09-22: "Neu indizieren" -- reindex=True re-indexes an --------
# --- already-INDEXED document, replacing its chunks atomically -----------------


def test_reindex_flag_reprocesses_an_already_indexed_document():
    db = TestingSessionLocal()
    try:
        document = _make_document(
            db, frontmatter=SAMPLE_FRONTMATTER, status=DocumentStatus.INDEXED,
            chunk_count=1, indexed_at=datetime.now(timezone.utc),
        )
        db.add(Chunk(document_id=document.id, chunk_index=0, text='stale chunk', heading_path=[], char_count=11, meta={}))
        db.commit()
    finally:
        db.close()

    markdown = _sample_markdown(SAMPLE_FRONTMATTER)
    with patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown) as mock_fetch:
        index_document(str(document.id), reindex=True)

    mock_fetch.assert_called_once()
    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.INDEXED
        chunks = db.query(Chunk).filter_by(document_id=document.id).all()
        assert len(chunks) == 3
        assert all(chunk.text != 'stale chunk' for chunk in chunks)
    finally:
        db.close()


def test_reindex_flag_re_embeds_the_documents_cards():
    """"Neu indizieren" after a model change: the cards follow the chunks to
    the current model, or Retrieval (filtering on it) stops serving them."""
    db = TestingSessionLocal()
    try:
        document = _make_document(
            db, frontmatter=SAMPLE_FRONTMATTER, status=DocumentStatus.INDEXED,
            chunk_count=1, indexed_at=datetime.now(timezone.utc),
        )
        db.add(KnowledgeCard(
            collection_slug='raum', document_id=document.id, source_document_ids=[str(document.id)],
            card_sha256='d' * 64, question='F?', answer='A.', keywords=[], embedding_model='alt-modell',
        ))
        db.commit()
    finally:
        db.close()

    markdown = _sample_markdown(SAMPLE_FRONTMATTER)
    try:
        with patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown):
            index_document(str(document.id), reindex=True)

        db = TestingSessionLocal()
        try:
            [card] = db.query(KnowledgeCard).filter_by(document_id=document.id).all()
            assert card.embedding_model == FakeEmbeddingProvider().model_name
            assert card.embedding is not None
        finally:
            db.close()
    finally:
        db = TestingSessionLocal()
        db.query(KnowledgeCard).delete()
        db.commit()
        db.close()


@pytest.mark.parametrize('fetch_error, embed_error, attempts', [
    (ingest_client.PermanentFetchError('fetching x returned HTTP 404'), None, {}),
    (ingest_client.TransientFetchError('fetching x returned HTTP 503'), None,
     {'index_attempts': tasks_module._MAX_ATTEMPTS - 1}),
    (None, embeddings_module.EmbeddingProviderError('embedding request to x returned HTTP 401'), {}),
    (None, embeddings_module.EmbeddingProviderError('embedding request to x returned HTTP 503', transient=True),
     {'embedding_attempts': settings.embedding_max_attempts - 1}),
])
def test_failed_reindex_keeps_the_index_and_records_the_error(fetch_error, embed_error, attempts):
    db = TestingSessionLocal()
    try:
        document = _make_document(
            db, frontmatter=SAMPLE_FRONTMATTER, status=DocumentStatus.INDEXED,
            chunk_count=1, indexed_at=datetime.now(timezone.utc), **attempts,
        )
        db.add(Chunk(document_id=document.id, chunk_index=0, text='kept chunk', heading_path=[], char_count=10, meta={}))
        db.commit()
    finally:
        db.close()

    markdown = _sample_markdown(SAMPLE_FRONTMATTER)
    with (
        patch('app.workers.tasks.ingest_client.fetch_released_markdown', side_effect=fetch_error, return_value=markdown),
        patch('app.workers.tasks.embed_chunks', side_effect=embed_error),
        patch.object(tasks_module.celery_app, 'send_task') as mock_send_task,
    ):
        index_document(str(document.id), reindex=True)

    mock_send_task.assert_not_called()
    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.INDEXED
        assert refreshed.error == str(fetch_error or embed_error)
        assert (refreshed.index_attempts, refreshed.embedding_attempts) == (0, 0)
        assert [chunk.text for chunk in db.query(Chunk).filter_by(document_id=document.id)] == ['kept chunk']
    finally:
        db.close()

    with patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown):
        index_document(str(document.id), reindex=True)
    db = TestingSessionLocal()
    try:
        assert db.get(Document, document.id).error is None
    finally:
        db.close()


def test_reindex_refuses_a_snapshot_of_another_space_even_with_a_live_index():
    db = TestingSessionLocal()
    try:
        document = _make_document(
            db, frontmatter=SAMPLE_FRONTMATTER, status=DocumentStatus.INDEXED, collection_slug='raum',
            chunk_count=1, indexed_at=datetime.now(timezone.utc),
        )
    finally:
        db.close()

    markdown = _sample_markdown({**SAMPLE_FRONTMATTER, 'collection': 'anderer-raum'})
    with patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown):
        index_document(str(document.id), reindex=True)

    db = TestingSessionLocal()
    try:
        assert db.get(Document, document.id).status == DocumentStatus.FAILED
    finally:
        db.close()


def test_without_reindex_flag_an_already_indexed_document_is_left_untouched():
    db = TestingSessionLocal()
    try:
        document = _make_document(
            db, frontmatter=SAMPLE_FRONTMATTER, status=DocumentStatus.INDEXED,
            chunk_count=1, indexed_at=datetime.now(timezone.utc),
        )
        db.add(Chunk(document_id=document.id, chunk_index=0, text='stale chunk', heading_path=[], char_count=11, meta={}))
        db.commit()
    finally:
        db.close()

    with patch('app.workers.tasks.ingest_client.fetch_released_markdown') as mock_fetch:
        index_document(str(document.id))  # reindex defaults to False

    mock_fetch.assert_not_called()
    db = TestingSessionLocal()
    try:
        chunks = db.query(Chunk).filter_by(document_id=document.id).all()
        assert len(chunks) == 1
        assert chunks[0].text == 'stale chunk'
    finally:
        db.close()


def test_successful_index_marks_the_collection_memory_for_a_rebuild(monkeypatch):
    """ADR-0009: every newly indexed or re-indexed document triggers a
    (debounced) rebuild of its collection's knowledge memory."""
    from app.models.models import KnowledgeMemory

    monkeypatch.setattr(settings, 'knowledge_memory_mode', 'extractive')
    db = TestingSessionLocal()
    try:
        frontmatter = {**SAMPLE_FRONTMATTER, 'collection': 'handbuecher'}
        document = _make_document(db, frontmatter=frontmatter, collection_slug='handbuecher')
    finally:
        db.close()
    with patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=_sample_markdown(frontmatter)):
        index_document(str(document.id))
    db = TestingSessionLocal()
    try:
        state = db.query(KnowledgeMemory).filter_by(kind='collection', collection_slug='handbuecher').one()
        assert state.dirty_since is not None
        db.delete(state)
        db.commit()
    finally:
        db.close()


# --- Soft time limit -------------------------------------------------------


def test_soft_time_limit_marks_first_index_failed_with_reason():
    from celery.exceptions import SoftTimeLimitExceeded

    db = TestingSessionLocal()
    try:
        document = _make_document(db, frontmatter=SAMPLE_FRONTMATTER)
    finally:
        db.close()

    markdown = _sample_markdown(SAMPLE_FRONTMATTER)
    with (
        patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown),
        patch('app.workers.tasks.embed_chunks', side_effect=SoftTimeLimitExceeded()),
        patch.object(tasks_module.celery_app, 'send_task') as mock_send_task,
    ):
        index_document(str(document.id))

    mock_send_task.assert_not_called()
    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.FAILED
        assert f'{settings.index_task_soft_time_limit_seconds} s' in refreshed.error
        assert 'time limit' in refreshed.error
        assert db.query(Chunk).filter_by(document_id=document.id).count() == 0
    finally:
        db.close()


def test_soft_time_limit_during_reindex_keeps_previous_index():
    from celery.exceptions import SoftTimeLimitExceeded

    db = TestingSessionLocal()
    try:
        document = _make_document(
            db, frontmatter=SAMPLE_FRONTMATTER, status=DocumentStatus.INDEXED,
            chunk_count=1, indexed_at=datetime.now(timezone.utc),
        )
        db.add(Chunk(document_id=document.id, chunk_index=0, text='kept chunk', heading_path=[], char_count=10, meta={}))
        db.commit()
    finally:
        db.close()

    markdown = _sample_markdown(SAMPLE_FRONTMATTER)
    with (
        patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown),
        patch('app.workers.tasks.embed_chunks', side_effect=SoftTimeLimitExceeded()),
    ):
        index_document(str(document.id), reindex=True)

    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.INDEXED
        assert [chunk.text for chunk in db.query(Chunk).filter_by(document_id=document.id)] == ['kept chunk']
    finally:
        db.close()


def test_soft_time_limit_during_a_stalled_reindex_resets_its_retry_counters():
    """A reindex that keeps running into the limit must not be re-sent by
    the stalled-retry redrive forever: the counters go back to 0."""
    from celery.exceptions import SoftTimeLimitExceeded

    db = TestingSessionLocal()
    try:
        document = _make_document(
            db, frontmatter=SAMPLE_FRONTMATTER, status=DocumentStatus.INDEXED,
            chunk_count=1, indexed_at=datetime.now(timezone.utc),
        )
        document.embedding_attempts = 1
        db.commit()
    finally:
        db.close()

    markdown = _sample_markdown(SAMPLE_FRONTMATTER)
    with (
        patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown),
        patch('app.workers.tasks.embed_chunks', side_effect=SoftTimeLimitExceeded()),
    ):
        index_document(str(document.id), reindex=True)

    db = TestingSessionLocal()
    try:
        refreshed = db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.INDEXED
        assert (refreshed.embedding_attempts, refreshed.index_attempts) == (0, 0)
    finally:
        db.close()
