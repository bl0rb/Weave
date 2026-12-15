"""Lost PENDING documents on real PostgreSQL: the redrive claim waits at most 2 s for a row
that a running index_document holds locked, so the collection-sync tick
never hangs behind a long index run."""

import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from alembic import command
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.models.models import Document, DocumentStatus
from app.workers import collection_sync_tasks
from app.workers.celery_app import celery_app
from tests.test_postgres_migrations import _config

pytestmark = pytest.mark.postgres


def test_redrive_claim_gives_up_on_a_locked_row_after_the_lock_timeout(postgres_url, monkeypatch):
    command.upgrade(_config(), 'head')
    engine = create_engine(postgres_url, future=True)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(collection_sync_tasks, 'SessionLocal', sessions)
    monkeypatch.setattr(collection_sync_tasks, '_index_queue_backlog', lambda: 0)
    sent = []
    monkeypatch.setattr(celery_app, 'send_task', lambda name, args=None, **kw: sent.append(list(args or [])))
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    try:
        with sessions() as db:
            locked = Document(
                source_job_id=str(uuid.uuid4()), lineage_id=str(uuid.uuid4()), content_sha256='a' * 64,
                engine='paddleocr', tags=[], processed_at=old, status=DocumentStatus.PENDING, updated_at=old,
            )
            free = Document(
                source_job_id=str(uuid.uuid4()), lineage_id=str(uuid.uuid4()), content_sha256='a' * 64,
                engine='paddleocr', tags=[], processed_at=old, status=DocumentStatus.PENDING,
                updated_at=old + timedelta(seconds=1),
            )
            db.add_all([locked, free])
            db.commit()
            locked_id, free_id = locked.id, free.id

        holder = sessions()
        try:
            # A running index_document holds the row until its commit.
            holder.execute(select(Document).where(Document.id == locked_id).with_for_update()).scalar_one()
            started = time.monotonic()
            assert collection_sync_tasks._redrive_lost_pending() == 1
            elapsed = time.monotonic() - started
        finally:
            holder.rollback()
            holder.close()

        assert elapsed < 6
        assert sent == [[str(free_id)]]
        # The locked one stays a candidate for the next tick.
        with sessions() as db:
            assert db.get(Document, locked_id).updated_at.astimezone(timezone.utc) == old
    finally:
        engine.dispose()
