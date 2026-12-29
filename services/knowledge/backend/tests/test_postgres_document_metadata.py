"""Migration 0015 and the `document.metadata` event on real PostgreSQL: the
backfill reads the `json` column as text, and a document held by an index run
must be refused at once (SQLite ignores FOR UPDATE)."""

import json
import time
import uuid
from datetime import datetime, timezone

import pytest
from alembic import command
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.api import events as events_module
from app.models.models import Document
from tests.test_postgres_migrations import _config

pytestmark = pytest.mark.postgres

_UTC = timezone.utc


def _add(conn, frontmatter) -> str:
    job_id = str(uuid.uuid4())
    conn.execute(text(
        'INSERT INTO documents (id, source_job_id, lineage_id, document_version, status, content_sha256, engine, '
        'frontmatter, tags, processed_at, created_at, updated_at) '
        "VALUES (gen_random_uuid(), :id, :id, 1, 'INDEXED', 'x', 'docling', :frontmatter, '[]', now(), now(), now())"
    ), {'id': job_id, 'frontmatter': json.dumps(frontmatter)})
    return job_id


def test_validity_backfill_and_metadata_event(postgres_url):
    cfg = _config()
    engine = create_engine(postgres_url, future=True)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    try:
        command.upgrade(cfg, '0014_retrieval_read_grants')
        with engine.begin() as conn:
            job_id = _add(conn, {'valid_from': '2026-01-01', 'valid_to': '9999-12-31'})
            broken = _add(conn, {'valid_from': 'sofort', 'valid_until': ['2026-12-31']})
            plain = _add(conn, ['valid_from'])
            conn.execute(text(
                'INSERT INTO collections (slug, name, read_teams, read_users, synced_at) '
                "VALUES ('s', 'S', '[]', '[]', now())"
            ))
        command.upgrade(cfg, 'head')

        with sessions() as db:
            assert db.scalar(text('SELECT classification FROM collections')) == 'internal'
            # Ahead of UTC an end on 9999-12-31 would lie in year 10000.
            db.execute(text("SET TIME ZONE 'Pacific/Kiritimati'"))
            rows = {row.source_job_id: row for row in db.query(Document)}
            updated_at = rows[job_id].updated_at
        assert rows[job_id].valid_from == datetime(2026, 1, 1, tzinfo=_UTC)
        assert rows[job_id].valid_until == datetime(9999, 12, 30, tzinfo=_UTC)
        assert {(rows[i].valid_from, rows[i].valid_until) for i in (broken, plain)} == {(None, None)}

        payload = {
            'event': 'document.metadata', 'job_id': job_id, 'classification': 'confidential',
            'last_reviewed_at': '2026-12-16T09:30:00+01:00', 'review_due_at': None,
        }
        # What an index run holds across embedding.
        with engine.connect() as indexing, sessions() as db:
            indexing.execute(text('SELECT 1 FROM documents WHERE source_job_id = :id FOR UPDATE'), {'id': job_id})
            started = time.monotonic()
            with pytest.raises(HTTPException) as refused:
                events_module._handle_metadata(db, payload)
            assert refused.value.status_code == 503
            assert time.monotonic() - started < 2
        # What inserting a chunk or a card takes on its document.
        with engine.connect() as inserting, sessions() as db:
            inserting.execute(text('SELECT 1 FROM documents WHERE source_job_id = :id FOR KEY SHARE'), {'id': job_id})
            assert events_module._handle_metadata(db, payload).status_code == 200

        with sessions() as db:
            document = db.query(Document).filter_by(source_job_id=job_id).one()
            assert (document.classification, document.review_due_at) == ('confidential', None)
            assert document.last_reviewed_at == datetime(2026, 12, 16, 8, 30, tzinfo=_UTC)
            assert document.updated_at == updated_at
    finally:
        engine.dispose()


def test_metadata_event_sets_live_tags_in_document_and_chunks(postgres_url):
    """Migration 0017 leaves existing rows without a live value; the event
    then rewrites `chunks.meta` (a `json` column) next to the document,
    also while a chunk insert holds its FOR KEY SHARE."""
    cfg = _config()
    engine = create_engine(postgres_url, future=True)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    try:
        command.upgrade(cfg, '0016_chunks_fts_languages')
        with engine.begin() as conn:
            job_id = _add(conn, {'tags': ['alt']})
            conn.execute(text(
                'INSERT INTO chunks (document_id, chunk_index, text, heading_path, char_count, meta) '
                "SELECT id, n, 'Text', '[]', 4, CAST(:meta AS json) FROM documents, generate_series(0, 1) AS n "
                'WHERE source_job_id = :id'
            ), {'id': job_id, 'meta': json.dumps({'team': 't', 'tags': ['alt']})})
        command.upgrade(cfg, 'head')
        with sessions() as db:
            assert db.scalar(text('SELECT live_tags IS NULL FROM documents WHERE source_job_id = :id'), {'id': job_id})
            updated_at = db.query(Document).filter_by(source_job_id=job_id).one().updated_at

        payload = {
            'event': 'document.metadata', 'job_id': job_id, 'classification': None,
            'last_reviewed_at': None, 'review_due_at': None, 'tags': ['Handbuch', 'neu'],
        }
        with engine.connect() as inserting, sessions() as db:
            inserting.execute(text('SELECT 1 FROM documents WHERE source_job_id = :id FOR KEY SHARE'), {'id': job_id})
            assert events_module._handle_metadata(db, payload).status_code == 200

        def state():
            with sessions() as db:
                document = db.query(Document).filter_by(source_job_id=job_id).one()
                metas = db.execute(text(
                    'SELECT meta::text FROM chunks WHERE document_id = :id ORDER BY chunk_index'
                ), {'id': document.id}).scalars().all()
                return document.tags, document.live_tags, document.updated_at, [json.loads(m) for m in metas]

        assert state() == (
            ['Handbuch', 'neu'], ['Handbuch', 'neu'], updated_at, [{'team': 't', 'tags': ['Handbuch', 'neu']}] * 2,
        )
        with sessions() as db:
            assert events_module._handle_metadata(db, {**payload, 'tags': []}).status_code == 200
        assert state() == ([], [], updated_at, [{'team': 't'}] * 2)
    finally:
        engine.dispose()


def test_withdrawal_gives_up_while_an_index_run_holds_the_document(postgres_url, monkeypatch):
    monkeypatch.setattr(events_module, '_WITHDRAWAL_LOCK_TIMEOUT_SECONDS', 1)
    cfg = _config()
    engine = create_engine(postgres_url, future=True)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    try:
        command.upgrade(cfg, 'head')
        with engine.begin() as conn:
            job_id = _add(conn, {})
        payload = {'event': 'document.withdrawn', 'job_id': job_id}

        def refused(db):
            started = time.monotonic()
            with pytest.raises(HTTPException) as raised:
                events_module._handle_withdrawal(db, payload, b'{}')
            assert raised.value.status_code == 503
            assert time.monotonic() - started < 4

        with engine.connect() as indexing, sessions() as db:
            indexing.execute(text('SELECT 1 FROM documents WHERE source_job_id = :id FOR UPDATE'), {'id': job_id})
            refused(db)
        with sessions() as other, sessions() as db:
            events_module._lock_source_job(other, job_id)
            refused(db)

        with sessions() as db:
            default_timeout = db.scalar(text('SHOW lock_timeout'))
            assert events_module._handle_withdrawal(db, payload, b'{}').status_code == 200
            assert db.scalar(text('SHOW lock_timeout')) == default_timeout
        with sessions() as db:
            assert db.query(Document).filter_by(source_job_id=job_id).one_or_none() is None
    finally:
        engine.dispose()
