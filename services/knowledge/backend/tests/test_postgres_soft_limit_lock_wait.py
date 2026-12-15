"""Soft time limit on real PostgreSQL: the soft time limit of index_document fires
while it waits for the lineage lock. psycopg leaves that connection
mid-query, so a rollback on it fails; the document must still end FAILED
with the readable reason."""

import signal
import threading
import uuid
from datetime import datetime, timezone

import pytest
from alembic import command
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.models.models import Document, DocumentStatus
from app.workers import tasks as tasks_module
from tests.test_postgres_migrations import _config

pytestmark = pytest.mark.postgres


def test_soft_limit_while_waiting_for_the_lineage_lock_marks_failed(postgres_url, monkeypatch):
    command.upgrade(_config(), 'head')
    engine = create_engine(postgres_url, future=True)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(tasks_module, 'SessionLocal', sessions)
    monkeypatch.setattr(tasks_module, '_document_lock', lambda _key: threading.Lock())
    lineage = str(uuid.uuid4())
    try:
        with sessions() as db:
            document = Document(
                source_job_id=lineage, lineage_id=lineage, document_version=1, content_sha256='a' * 64,
                engine='paddleocr', tags=[], processed_at=datetime.now(timezone.utc), status=DocumentStatus.PENDING,
                frontmatter={'_weave_release_id': str(uuid.uuid4()), '_weave_markdown_sha256': 'b' * 64},
            )
            db.add(document)
            db.commit()
            document_id = str(document.id)

        key = int.from_bytes(tasks_module.hashlib.sha256(f'lineage:{lineage}'.encode()).digest()[:8], signed=True)
        holder = engine.connect()
        holder.execute(text('SELECT pg_advisory_lock(:key)'), {'key': key})

        def fire(signum, frame):
            raise SoftTimeLimitExceeded()

        previous = signal.signal(signal.SIGALRM, fire)
        signal.setitimer(signal.ITIMER_REAL, 1.0)
        try:
            tasks_module.index_document(document_id)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
            holder.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': key})
            holder.close()

        with sessions() as db:
            refreshed = db.get(Document, uuid.UUID(document_id))
            assert refreshed.status == DocumentStatus.FAILED
            assert 'exceeded the time limit' in refreshed.error
    finally:
        engine.dispose()
