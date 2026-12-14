"""Webhook staging rides in the transaction that writes a job's (or an
import run's) terminal status. On PostgreSQL a failed statement aborts the
whole transaction, so the staging runs in a savepoint: a webhook problem
costs the delivery, never the job's result. SQLite does not abort a
transaction on a failed statement, so only this file can show it.
"""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.models import (
    Collection,
    ImportRun,
    ImportRunStatus,
    Job,
    JobStatus,
    User,
    UserRole,
    WebhookConnection,
    WebhookDelivery,
)
from app.workers import tasks, webhook_tasks

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parent.parent


def _broken_pending_count(db, owner_id):
    # A failing statement inside the staging, like a lock_timeout on the
    # FOR KEY SHARE lock or a statement_timeout on the count.
    db.execute(text('SELECT 1 / 0'))


def test_a_failing_webhook_stage_never_undoes_the_terminal_status(postgres_url, monkeypatch):
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(cfg, 'head')
    monkeypatch.setattr(settings, 'webhooks_enabled', True)
    monkeypatch.setattr(webhook_tasks, '_pending_delivery_count', _broken_pending_count)
    engine = create_engine(postgres_url, future=True)
    Session = sessionmaker(bind=engine, future=True, autoflush=False, expire_on_commit=False)
    try:
        with Session() as db:
            user = User(username='owner', email='owner@example.com', password_hash='x', role=UserRole.USER, is_active=True)
            db.add(user)
            db.flush()
            connection = WebhookConnection(
                owner_id=user.id, name='n8n', url='https://n8n.example.com/hook',
                events=['job.finished', 'import_run.finished'], enabled=True,
            )
            db.add(connection)
            db.flush()
            job = Job(
                original_filename='a.pdf', upload_path='/tmp/a.pdf', status=JobStatus.RUNNING, owner_id=user.id,
                processing_info={'settings': {'webhook_connection_id': connection.id}}, content_sha256='0' * 64,
            )
            run = ImportRun(
                owner_id=user.id, kind='confluence', scope_type='page', scope_value='p', root_page_title='',
                status=ImportRunStatus.RUNNING, options={'webhook_connection_id': connection.id}, state={},
            )
            admin = User(username='admin', email='admin@example.com', password_hash='x', role=UserRole.ADMIN, is_active=True)
            db.add(admin)
            db.flush()
            db.add(WebhookConnection(
                owner_id=admin.id, name='reviews', url='https://n8n.example.com/reviews',
                events=['document.review_due'], enabled=True,
            ))
            collection = Collection(slug='space', name='Space')
            db.add_all([job, run, collection])
            db.commit()
            job_id, run_id, collection_id = job.id, run.id, collection.id

        # process_job's success path: terminal status, staging, one commit.
        with Session() as db:
            job = db.get(Job, job_id)
            job.status = JobStatus.FINISHED
            assert tasks._stage_webhooks(db, job, 'job.finished') == []
            db.commit()

        # import_tasks._finalize_run: the same pattern for a run.
        with Session() as db:
            run = db.get(ImportRun, run_id)
            run.status = ImportRunStatus.FINISHED
            with pytest.raises(Exception):
                webhook_tasks.stage_run_event(db, run)
            db.commit()

        # freshness_tasks: the review reminder fan-out, committed with the
        # review task's own write.
        with Session() as db:
            job = db.get(Job, job_id)
            job.original_filename = 'reviewed.pdf'
            with pytest.raises(Exception):
                webhook_tasks.stage_review_due_event(db, job, db.get(Collection, collection_id))
            db.commit()

        with Session() as db:
            assert db.get(Job, job_id).original_filename == 'reviewed.pdf'
            assert db.get(Job, job_id).status == JobStatus.FINISHED
            assert db.get(ImportRun, run_id).status == ImportRunStatus.FINISHED
            assert db.scalars(select(WebhookDelivery)).all() == []
    finally:
        engine.dispose()
