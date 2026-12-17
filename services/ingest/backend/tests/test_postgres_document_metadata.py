"""The document metadata outbox on real PostgreSQL: its INSERT ... ON CONFLICT
(SQLite has its own dialect construct), the claim and clear statements, and
the locks that keep a new version from missing a classification set at the
same moment and two such changes from deadlocking (SQLite ignores FOR
UPDATE)."""

import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.models import Job, JobStatus, KnowledgeMetadataUpdate
from app.services import document_freshness
from app.workers import publication_tasks

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture
def sessions(postgres_url):
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(cfg, '0081_technical_identity_scopes')
    engine = create_engine(postgres_url, future=True)
    with engine.begin() as conn:
        for job_id, lineage, version in (('v1', 'v1', 1), ('v2', 'v1', 2), ('gone', 'gone', 1), ('draft', 'draft', 1)):
            conn.execute(text(
                'INSERT INTO jobs (id, original_filename, upload_path, status, lineage_id, document_version, created_at, updated_at)'
                " VALUES (:id, 'a', 'a', 'FINISHED', :lineage, :version, now(), now())"
            ), {'id': job_id, 'lineage': lineage, 'version': version})
            if job_id != 'draft':
                conn.execute(text(
                    'INSERT INTO document_releases'
                    ' (id, job_id, created_at, updated_at, markdown_snapshot, markdown_sha256, payload, status)'
                    " VALUES (:id, :id, now(), now(), '#', 'x', '{}', 'sent')"
                ), {'id': job_id})
        conn.execute(text(
            "INSERT INTO knowledge_withdrawals (job_id, status, attempts, created_at) VALUES ('gone', 'sent', 1, now())"
        ))
    command.upgrade(cfg, 'head')
    yield sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    engine.dispose()


def test_outbox_statements(sessions, monkeypatch):
    sent: list[dict] = []

    def change_during_delivery(_url, payload, _secret, _hosts):
        sent.append(payload)
        if len(sent) == 1:
            with sessions() as db:
                document_freshness.set_classification(db, db.get(Job, 'v2'), 'confidential')
                db.commit()
        return 200, None

    monkeypatch.setattr(publication_tasks, 'SessionLocal', sessions)
    monkeypatch.setattr(publication_tasks, 'send_knowledge_event', change_during_delivery)
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'https://knowledge.example')
    monkeypatch.setattr(settings, 'portal_knowledge_webhook_secret', 'secret')
    with sessions() as db:
        assert db.scalars(select(KnowledgeMetadataUpdate.job_id)).all() == ['v2']  # migration 0082
        document_freshness.set_classification(db, db.get(Job, 'v2'), 'public')
        db.commit()
        # The delivered older version as well, never the withdrawn one.
        assert set(db.scalars(select(KnowledgeMetadataUpdate.job_id))) == {'v1', 'v2'}
    publication_tasks.deliver_document_metadata.run('v2')
    publication_tasks.deliver_document_metadata.run('v2')
    publication_tasks.deliver_document_metadata.run('v1')
    assert [(event['job_id'], event['classification']) for event in sent] == [
        ('v2', 'public'), ('v2', 'confidential'), ('v1', 'confidential'),
    ]
    with sessions() as db:
        assert db.scalars(select(KnowledgeMetadataUpdate)).all() == []


def test_a_version_added_at_the_same_time_gets_the_classification(sessions):
    """The new version read NULL from its predecessor but is not committed
    yet: the change of the lineage waits for it instead of missing it."""
    with sessions() as adding:
        adding.add(Job(
            id='v3', original_filename='a', upload_path='a', status=JobStatus.FINISHED, previous_job_id='v2',
            document_version=3, created_at=datetime.now(timezone.utc),
        ))
        adding.flush()
        done = threading.Event()

        def classify():
            with sessions() as db:
                document_freshness.set_classification(db, db.get(Job, 'v2'), 'confidential')
                db.commit()
            done.set()

        thread = threading.Thread(target=classify)
        thread.start()
        assert not done.wait(0.5)
        adding.commit()
        thread.join(10)
        assert done.is_set()
    with sessions() as db:
        rows = db.execute(select(Job.id, Job.classification).where(Job.lineage_id == 'v1')).all()
        assert dict(tuple(row) for row in rows) == dict.fromkeys(('v1', 'v2', 'v3'), 'confidential')


def test_two_changes_around_a_new_version_do_not_deadlock(sessions):
    """The first change locked v2 and v1, then v3 is committed and its UPDATE
    reaches that as well. A second change, which already sees v3, must not
    hold it while it waits for v2."""
    errors: list[Exception] = []

    def classify(value):
        try:
            with sessions() as db:
                document_freshness.set_classification(db, db.get(Job, 'v1'), value)
                db.commit()
        except Exception as exc:  # reported by the assert below
            errors.append(exc)

    def waiting(count):
        with sessions() as db:
            for _ in range(100):
                # Of this test's database only: advisory and row locks.
                if db.scalar(text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )) >= count:
                    return True
                db.rollback()
                time.sleep(0.05)
        return False

    first = threading.Thread(target=classify, args=('confidential',))
    second = threading.Thread(target=classify, args=('public',))
    started: list[bool] = []

    def before_update(_conn, _cursor, statement, *_args):
        if statement.startswith('UPDATE jobs') and not started:
            started.append(True)
            second.start()
            started.append(waiting(1))

    engine = sessions.kw['bind']
    with sessions() as adding:
        adding.add(Job(
            id='v3', original_filename='a', upload_path='a', status=JobStatus.FINISHED, previous_job_id='v2',
            document_version=3, created_at=datetime.now(timezone.utc),
        ))
        adding.flush()
        event.listen(engine, 'before_cursor_execute', before_update)
        first.start()
        assert waiting(1)
        adding.commit()
        first.join(30)
        second.join(30)
    assert started == [True, True] and errors == []
    with sessions() as db:
        assert set(db.scalars(select(Job.classification).where(Job.lineage_id == 'v1'))) == {'public'}
