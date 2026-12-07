"""Parallel indexing of two versions of one lineage on real PostgreSQL.

Two workers (separate sessions; the in-process lock is replaced by a fresh
lock per call, as with separate worker processes) index v1 and v2 of the same
lineage at the same moment. The lineage advisory lock serializes them: v2 is
the only live version whatever the order, and v1 never keeps its chunks.
"""

import threading
import time
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from alembic import command
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.models import Chunk, Document, DocumentStatus
from app.workers import tasks as tasks_module
from tests.test_postgres_migrations import _config

pytestmark = pytest.mark.postgres

MARKDOWN = '---\ntitle: Handbuch\n---\n\n# Handbuch\n\nErster Absatz.\n\n## Zwei\n\nZweiter Absatz.\n'


@pytest.mark.parametrize('first', ['v1', 'v2'])
def test_parallel_indexing_of_two_versions_leaves_only_the_newest_live(postgres_url, monkeypatch, first):
    command.upgrade(_config(), 'head')
    engine = create_engine(postgres_url, future=True)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(tasks_module, 'SessionLocal', sessions)
    monkeypatch.setattr(tasks_module, '_document_lock', lambda _key: threading.Lock())
    lineage = str(uuid.uuid4())
    try:
        with sessions() as db:
            documents = {}
            for version in (1, 2):
                document = Document(
                    source_job_id=lineage if version == 1 else str(uuid.uuid4()), lineage_id=lineage,
                    document_version=version, content_sha256='a' * 64, engine='paddleocr', tags=[],
                    frontmatter={'_weave_release_id': str(uuid.uuid4()), '_weave_markdown_sha256': 'b' * 64},
                    processed_at=datetime.now(timezone.utc), status=DocumentStatus.PENDING,
                )
                db.add(document)
                documents[f'v{version}'] = document
            db.commit()
            ids = {name: str(document.id) for name, document in documents.items()}

        barrier = threading.Barrier(2)
        errors = []

        def slow_fetch(*_args):
            time.sleep(0.3)  # both runs overlap unless the lineage lock serializes them
            return MARKDOWN

        def run(name: str) -> None:
            try:
                barrier.wait(timeout=10)
                if name != first:
                    time.sleep(0.05)
                tasks_module.index_document(ids[name])
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        with patch('app.workers.tasks.ingest_client.fetch_released_markdown', side_effect=slow_fetch):
            threads = [threading.Thread(target=run, args=(name,)) for name in ('v1', 'v2')]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
        assert not errors

        with sessions() as db:
            v1, v2 = db.get(Document, uuid.UUID(ids['v1'])), db.get(Document, uuid.UUID(ids['v2']))
            assert (v1.status, v2.status) == (DocumentStatus.SUPERSEDED, DocumentStatus.INDEXED)
            assert db.query(Chunk).filter_by(document_id=v1.id).count() == 0
            assert db.query(Chunk).filter_by(document_id=v2.id).count() == v2.chunk_count > 0
    finally:
        engine.dispose()


def test_overlapping_registry_syncs_never_restore_a_revoked_grant(postgres_url, monkeypatch):
    """On real PostgreSQL: sync A fetches the registry while team
    `support` still may read, but its answer is slow; the grant is revoked,
    sync B starts, fetches and commits. A applies last and must be
    discarded -- the mirror keeps the revocation."""
    from app.core.config import settings
    from app.models.models import Collection
    from app.services import collection_sync

    command.upgrade(_config(), 'head')
    engine = create_engine(postgres_url, future=True)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    before = {'items': [{'slug': 'handbuch', 'name': 'Handbuch', 'visibility': 'restricted', 'read_teams': ['support']}]}
    after = {'items': [{'slug': 'handbuch', 'name': 'Handbuch', 'visibility': 'restricted', 'read_teams': []}]}
    a_fetching = threading.Event()
    b_done = threading.Event()

    class _Response:
        status_code = 200

        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    def fake_get(*_args, **_kwargs):
        if threading.current_thread().name == 'sync-a':
            a_fetching.set()
            assert b_done.wait(10)  # A's answer (pre-revocation) arrives after B committed
            return _Response(before)
        return _Response(after)

    errors = []

    def run_a() -> None:
        try:
            with sessions() as db:
                collection_sync.sync_collections(db)
        except Exception as exc:  # noqa: BLE001 -- asserted below
            errors.append(exc)

    try:
        with patch('app.services.collection_sync.httpx.get', side_effect=fake_get):
            thread = threading.Thread(target=run_a, name='sync-a')
            thread.start()
            assert a_fetching.wait(10)
            with sessions() as db:
                collection_sync.sync_collections(db)
            b_done.set()
            thread.join(10)
        assert errors == []
        with sessions() as db:
            assert db.get(Collection, 'handbuch').read_teams == []
    finally:
        engine.dispose()
