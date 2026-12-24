"""Workers wait for the database schema instead of failing documents
(app/workers/schema_guard.py, tasks._wait_for_schema).

Regression for 0.7.38 on a stalled backend rollout: the 0.7.38 workers ran
against a database still at 0071 (the 0.7.37 head) and every document failed
with "column users.advanced_options_enabled does not exist".
"""

import pytest
from celery.exceptions import Retry
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.models.models import Job, JobStatus
from app.workers import schema_guard, tasks
from conftest import TestingSessionLocal, stored_upload

APPLIED = '0071_session_reauthentication'
EXPECTED = '0072_user_advanced_options'


@pytest.fixture(autouse=True)
def _fresh_guard(monkeypatch):
    schema_guard.reset_cache()
    yield
    schema_guard.reset_cache()


def _versioned_session(revision: str | None):
    """A session on its own in-memory database with an alembic_version table
    (the shared test database has none, like any create_all database)."""
    engine = create_engine('sqlite://')
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)'))
        if revision is not None:
            connection.execute(text('INSERT INTO alembic_version VALUES (:rev)'), {'rev': revision})
    return sessionmaker(bind=engine)()


@pytest.mark.parametrize(('applied', 'expected', 'lag'), [
    (APPLIED, EXPECTED, (APPLIED, EXPECTED)),
    (EXPECTED, EXPECTED, None),
    ('0075_mcp_client_certificates', EXPECTED, None),  # database ahead: an older worker
    (None, EXPECTED, None),  # empty table: unknown
    ('custom', EXPECTED, None),  # not NNNN_-named: unknown
])
def test_schema_lag_blocks_only_a_database_behind_the_code(monkeypatch, applied, expected, lag):
    monkeypatch.setattr(schema_guard, 'code_db_head', lambda: expected)
    with _versioned_session(applied) as db:
        assert schema_guard.schema_lag(db) == lag


def test_schema_lag_is_unknown_without_alembic_or_migrations(monkeypatch):
    monkeypatch.setattr(schema_guard, 'code_db_head', lambda: EXPECTED)
    with TestingSessionLocal() as db:
        # No alembic_version table: no block, and the session is still usable.
        assert schema_guard.schema_lag(db) is None
        assert db.execute(text('SELECT 1')).scalar() == 1
    monkeypatch.setattr(schema_guard, 'code_db_head', lambda: None)
    with _versioned_session(APPLIED) as db:
        assert schema_guard.schema_lag(db) is None


def test_schema_lag_stops_querying_once_the_schema_is_current(monkeypatch):
    monkeypatch.setattr(schema_guard, 'code_db_head', lambda: EXPECTED)
    with _versioned_session(EXPECTED) as db:
        assert schema_guard.schema_lag(db) is None
    with _versioned_session(APPLIED) as db:
        # Cached: the schema never moves back for this image.
        assert schema_guard.schema_lag(db) is None
    schema_guard.reset_cache()
    with _versioned_session(APPLIED) as db:
        assert schema_guard.schema_lag(db) == (APPLIED, EXPECTED)


def test_ships_the_backend_migrations_head(monkeypatch):
    # The worker image copies alembic/ (worker.Dockerfile) for exactly this.
    assert schema_guard.code_db_head() is not None


def _add_pending(job_id: str) -> None:
    upload_object_id = stored_upload(b'%PDF-1.4 schema guard')
    with TestingSessionLocal() as db:
        db.query(Job).filter(Job.id == job_id).delete()
        db.commit()
        db.add(Job(
            id=job_id,
            original_filename=f'{job_id}.pdf',
            upload_path=f'{job_id}.pdf',
            upload_object_id=upload_object_id,
            upload_mime_type='application/pdf',
            upload_size_bytes=21,
            status=JobStatus.PENDING,
            processing_info={'settings': {'profile_id': 'ppocrv6_tiny'}, 'execution': {'status': 'queued'}},
        ))
        db.commit()


@pytest.mark.parametrize('retries', [0, 3, 50])
def test_process_job_waits_while_the_schema_is_behind(monkeypatch, retries):
    _add_pending('schema-wait')
    monkeypatch.setattr(tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(schema_guard, 'schema_lag', lambda db: (APPLIED, EXPECTED))
    converted: list[str] = []
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: converted.append('x') or ('# x', {}))
    sent: list[dict] = []
    monkeypatch.setattr(tasks.celery_app, 'send_task', lambda name, *a, **k: sent.append({'name': name, **k}))
    monkeypatch.setattr(
        tasks.process_job, 'apply_async', lambda *a, **k: sent.append({'name': 'process_job', **k}),
    )

    tasks.process_job.push_request(
        id='task-wait', called_directly=False, retries=retries, args=['schema-wait'], kwargs={},
        delivery_info={'routing_key': 'weave.ingest.ocr'},
    )
    try:
        with pytest.raises(Retry):
            tasks.process_job.run('schema-wait')
    finally:
        tasks.process_job.pop_request()

    [message] = sent
    assert message['name'] == 'process_job'
    assert message['countdown'] == schema_guard.WAIT_SECONDS
    assert message['retries'] == retries + 1
    assert converted == []
    with TestingSessionLocal() as db:
        job = db.get(Job, 'schema-wait')
        # Not claimed, not failed, not counted as a lost attempt.
        assert job.status == JobStatus.PENDING
        assert job.claim_token is None
        assert job.recovery_count == 0
        assert job.error_message is None
        assert job.processing_info['settings'] == {'profile_id': 'ppocrv6_tiny'}
        assert job.processing_info['execution']['status'] == 'waiting_for_schema'
        assert EXPECTED in job.processing_info['execution']['detail']


def test_note_waiting_leaves_a_job_that_is_no_longer_pending_alone():
    _add_pending('schema-running')
    with TestingSessionLocal() as db:
        db.get(Job, 'schema-running').status = JobStatus.RUNNING
        db.commit()
        schema_guard.note_waiting(db, 'schema-running', APPLIED, EXPECTED)
        db.expire_all()
        assert db.get(Job, 'schema-running').processing_info['execution'] == {'status': 'queued'}
