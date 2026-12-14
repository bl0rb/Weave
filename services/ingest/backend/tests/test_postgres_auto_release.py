"""P3-06: the auto-release sweep's candidate query on real PostgreSQL.

It reads JSON as text (a JSON true is 'true' on PostgreSQL, '1' on SQLite)
and compares execution.finished_at as ISO 8601 text; the SQLite suite in
test_portal.py cannot vouch for the PostgreSQL side.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.models import DocumentRelease, ImportRun, ImportRunStatus, Job, JobStatus, KnowledgeWithdrawal, User, UserRole
from app.workers import publication_tasks

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parent.parent


def test_auto_release_candidates_on_postgres(postgres_url):
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(cfg, 'head')
    engine = create_engine(postgres_url, future=True)
    Session = sessionmaker(bind=engine, future=True, autoflush=False, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    try:
        with Session() as db:
            user = User(username='owner', email='owner@example.com', password_hash='x', role=UserRole.USER, is_active=True)
            db.add(user)
            db.flush()

            def run(*, finished_ago, auto=True):
                value = ImportRun(
                    owner_id=user.id, kind='confluence', scope_type='page', scope_value='p', root_page_title='',
                    status=ImportRunStatus.FINISHED, options={'auto_release': True} if auto else {}, state={},
                    finished_at=now - finished_ago,
                )
                db.add(value)
                db.flush()
                return value

            def job(run_, info=None, previous=None):
                value = Job(
                    original_filename='a.pdf', upload_path='/tmp/a.pdf', status=JobStatus.FINISHED, owner_id=user.id,
                    import_run_id=run_.id, processing_info=info or {}, content_sha256='0' * 64,
                    previous_job_id=previous.id if previous else None,
                    document_version=previous.document_version + 1 if previous else 1,
                )
                db.add(value)
                db.flush()
                return value

            recent, stale, manual = run(finished_ago=timedelta(minutes=10)), run(finished_ago=timedelta(hours=3)), run(finished_ago=timedelta(minutes=10), auto=False)
            expected = {
                job(recent).id,
                job(recent, {'settings': {'import': {'forced_reimport': False}}}).id,
                job(recent, {'portal_review': {'decision': 'released-later'}}).id,
                job(stale, {'execution': {'finished_at': (now - timedelta(minutes=10)).isoformat()}}).id,
            }
            excluded = {
                job(recent, {'settings': {'import': {'forced_reimport': True}}}).id,
                job(recent, {'portal_review': {'decision': 'Parked'}}).id,
                job(recent, {'execution': {'quality_gate': {'grade': 'c'}}}).id,
                job(recent, {'execution': {'quality_gate': {'grade': 'A', 'recommendation': 'BLOCK'}}}).id,
                job(recent, {'execution': {'finished_at': (now - timedelta(minutes=2)).isoformat()}}).id,
                job(stale, {'execution': {'finished_at': (now - timedelta(hours=2)).isoformat()}}).id,
                job(stale).id,
                job(manual).id,
                job(stale, {'execution': {'finished_at': (now - timedelta(minutes=10)).isoformat(), 'adopted_from_comparison': 'c'}}).id,
            }
            withdrawn = job(recent)
            db.add(KnowledgeWithdrawal(job_id=withdrawn.id, status='sent'))
            superseded = job(recent)
            newer = job(manual, previous=superseded)
            excluded |= {withdrawn.id, superseded.id, newer.id}
            released = job(recent)
            db.add(DocumentRelease(job_id=released.id, owner_id=user.id, markdown_snapshot='#', markdown_sha256='0' * 64, payload={}, status='sent'))
            edited = job(recent, previous=released)
            excluded |= {released.id, edited.id}
            db.commit()

        with Session() as db:
            found = {job_id for _, job_id in publication_tasks._auto_release_candidates(db, now)}
        assert found == expected
        assert not found & excluded
    finally:
        engine.dispose()
